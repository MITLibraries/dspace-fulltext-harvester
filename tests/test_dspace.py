import json
import time

import pytest
import requests

from dfh.dspace import (
    DSPACE_TOKEN_DURATION,
    DSPACE_TOKEN_REFRESH_MARGIN,
    DSpaceClient,
)
from dfh.exceptions import DSpaceAccessDeniedError, DSpaceAuthenticationError

SIGNED_URL_PATH = "/core/bitstreams/abc123/signedurl"
SIGNED_URL = "https://cdn.example.com/abc123?Signature=xyz"


def _login_calls(calls):
    return [call for call in calls if call["path"] == "/authn/login"]


def test_from_credentials_parses_env_var_credentials(monkeypatch):
    monkeypatch.setenv(
        "DSPACE_CREDS_JSON",
        json.dumps(
            {
                "url": "https://dspace.example.edu/server/api/",
                "user": "test",
                "password": "test",
                "headers": json.dumps({"access": "abc123"}),
            }
        ),
    )
    client = DSpaceClient.from_credentials()

    assert client.api_url == "https://dspace.example.edu/server/api"
    assert client.user == "test"
    assert client.password == "test"  # noqa: S105
    assert client.headers == {"access": "abc123"}


def test_authenticate_sends_csrf_token_and_stores_bearer_token(
    dspace_client, mock_dspace_api, bearer_token
):
    _, calls = mock_dspace_api
    dspace_client.authenticate()

    login_call = _login_calls(calls)[0]
    assert login_call["headers"] == {"X-XSRF-TOKEN": "csrf-token"}
    assert login_call["data"] == {"user": "test-user", "password": "test-password"}
    # csrf and login share a session, so the CSRF cookie pairs with the token
    assert calls[0]["session"] is login_call["session"]
    assert dspace_client._token == bearer_token  # noqa: SLF001


def test_authenticate_invalid_credentials_raises_error(
    dspace_client, mock_dspace_api, make_response
):
    routes, _ = mock_dspace_api
    routes[("POST", "/authn/login")] = [make_response(401, text="Unauthorized")]

    with pytest.raises(DSpaceAuthenticationError, match="login failed"):
        dspace_client.authenticate()


def test_client_injects_headers_into_sessions(mock_dspace_api, dspace_client):
    _, calls = mock_dspace_api
    dspace_client.headers = {"access": "abc123"}
    dspace_client.authenticate()

    assert calls[0]["session"].headers["access"] == "abc123"


def test_get_signed_url_authenticates_lazily_and_returns_url(
    dspace_client, mock_dspace_api, make_response, bearer_token
):
    routes, calls = mock_dspace_api
    routes[("GET", SIGNED_URL_PATH)] = [
        make_response(200, json_body={"presignedUrl": SIGNED_URL})
    ]

    assert dspace_client.get_signed_url("abc123") == SIGNED_URL
    assert calls[-1]["headers"] == {"Authorization": bearer_token}
    assert len(_login_calls(calls)) == 1


def test_get_signed_url_access_denied_raises_error(
    dspace_client, mock_dspace_api, make_response
):
    routes, _ = mock_dspace_api
    routes[("GET", SIGNED_URL_PATH)] = [
        make_response(403, json_body={"status": 403, "message": "Access is denied"})
    ]

    with pytest.raises(DSpaceAccessDeniedError, match="abc123"):
        dspace_client.get_signed_url("abc123")


def test_get_signed_url_non_json_403_raises_http_error(
    dspace_client, mock_dspace_api, make_response
):
    routes, _ = mock_dspace_api
    # non-JSON 403 is from CloudFront / WAF, not DSpace, so it is retryable
    routes[("GET", SIGNED_URL_PATH)] = [
        make_response(403, text="403 ERROR The request could not be satisfied")
    ]

    with pytest.raises(requests.HTTPError):
        dspace_client.get_signed_url("abc123")


@pytest.mark.parametrize(
    ("status_code", "headers"),
    [
        (429, {"Retry-After": "900"}),
        (202, {"X-Amzn-Waf-Action": "challenge"}),
    ],
)
def test_get_signed_url_waits_and_retries_when_rate_limited(
    dspace_client, mock_dspace_api, make_response, status_code, headers
):
    routes, calls = mock_dspace_api
    routes[("GET", SIGNED_URL_PATH)] = [
        make_response(status_code, headers=headers),
        make_response(200, json_body={"presignedUrl": SIGNED_URL}),
    ]

    assert dspace_client.get_signed_url("abc123") == SIGNED_URL
    assert len([call for call in calls if call["path"] == SIGNED_URL_PATH]) == 2  # noqa: PLR2004
    assert dspace_client.gate.pause_count == 1
    assert dspace_client.gate.is_open


def test_get_reauthenticates_once_on_401(dspace_client, mock_dspace_api, make_response):
    routes, calls = mock_dspace_api
    routes[("GET", SIGNED_URL_PATH)] = [
        make_response(401, json_body={"message": "Authentication is required"}),
        make_response(200, json_body={"presignedUrl": SIGNED_URL}),
    ]

    assert dspace_client.get_signed_url("abc123") == SIGNED_URL
    assert len(_login_calls(calls)) == 2  # noqa: PLR2004


def test_get_reauthenticates_when_token_near_expiration(
    dspace_client, mock_dspace_api, make_response
):
    routes, calls = mock_dspace_api
    routes[("GET", SIGNED_URL_PATH)] = [
        make_response(200, json_body={"presignedUrl": SIGNED_URL})
    ]
    dspace_client.authenticate()
    dspace_client._token_refresh_at = time.time() - 1  # noqa: SLF001

    dspace_client.get_signed_url("abc123")

    assert len(_login_calls(calls)) == 2  # noqa: PLR2004


def test_unreadable_token_expiration_uses_default_lifetime(
    dspace_client, mock_dspace_api, make_response
):
    routes, _ = mock_dspace_api
    routes[("POST", "/authn/login")] = [
        make_response(200, headers={"Authorization": "Bearer not-a-jwt"})
    ]
    dspace_client.authenticate()

    expected_refresh_at = (
        time.time() + DSPACE_TOKEN_DURATION - DSPACE_TOKEN_REFRESH_MARGIN
    )
    assert dspace_client._token_refresh_at == pytest.approx(expected_refresh_at, abs=5)  # noqa: SLF001
