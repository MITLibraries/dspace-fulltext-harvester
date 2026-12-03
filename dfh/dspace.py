import base64
import json
import logging
import threading
import time

import requests

from dfh.config import get_dspace_credentials
from dfh.exceptions import DSpaceAccessDeniedError, DSpaceAuthenticationError
from dfh.rate_limit import RateLimitGate

logger = logging.getLogger(__name__)

HTTP_OK = 200
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_TOO_MANY_REQUESTS = 429

CSRF_RESPONSE_HEADER = "DSPACE-XSRF-TOKEN"
CSRF_REQUEST_HEADER = "X-XSRF-TOKEN"
WAF_ACTION_HEADER = "X-Amzn-Waf-Action"

# DSpace bearer token lifetime; used only if the expiration cannot be read from the token
DSPACE_TOKEN_DURATION = 30 * 60  # 30 minutes

# subtracted from the token expiration, to re-authenticate before the token expires
DSPACE_TOKEN_REFRESH_MARGIN = 2 * 60  # 2 minutes


class DSpaceClient:
    """Thin, thread-safe DSpace REST API client supporting only what this app needs.

    Authentication follows the DSpace 8.x REST contract: fetch a CSRF token, then POST
    credentials to receive a bearer token.  The bearer token is shared across threads and
    refreshed shortly before expiration, or on a received 401 by any thread.

    All requests pass through a custom API request wrapper RateLimitGate, which pauses
    every thread while DSpace is rate limiting and transparently retries the rate limited
    request after.

    Each thread gets its own requests.Session, as sessions are not guaranteed thread-safe.
    """

    def __init__(
        self,
        url: str,
        user: str,
        password: str,
        *,
        headers: dict | None = None,
        gate: RateLimitGate | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.api_url = url.rstrip("/")
        self.user = user
        self.password = password
        self.headers = headers or {}
        self.gate = gate or RateLimitGate()
        self.timeout = timeout

        self._auth_lock = threading.RLock()
        self._token: str | None = None
        self._token_refresh_at = 0.0
        self._thread_local = threading.local()

    @classmethod
    def from_credentials(
        cls,
        credentials: dict | None = None,
        **kwargs: object,
    ) -> "DSpaceClient":
        """Instantiate from a credentials dictionary, defaulting to env var credentials.

        Credentials dictionary keys:
            - url: str
            - user: str
            - password: str
            - headers: optional JSON string of headers to send with every request, used
                for non-production instances
        """
        if not credentials:
            credentials = get_dspace_credentials()

        headers = credentials.get("headers")
        if isinstance(headers, str):
            headers = json.loads(headers)

        return cls(
            url=credentials["url"],
            user=credentials["user"],
            password=credentials["password"],
            headers=headers,
            **kwargs,  # type: ignore[arg-type]
        )

    def authenticate(self) -> None:
        """Authenticate with DSpace and store a bearer token for future requests.

        Logging in to DSpace is a two-step handshake:
            1. Ask DSpace for a CSRF token.  DSpace returns it in a response header and
               also sets a matching cookie on the session.
            2. Send the username and password, along with the CSRF token as a request
               header.  DSpace checks that the header matches the cookie, and if the
               credentials are valid, returns a bearer token in the 'Authorization'
               response header.

        Both steps use a fresh, dedicated session so the CSRF cookie and token always
        belong together, regardless of what any worker thread's session is doing.

        The bearer token is saved on the client and shared by all threads.  We also read
        when the token expires and schedule a refresh a couple of minutes before then,
        so requests do not fail with an expired token mid-harvest.

        A lock ensures only one thread authenticates at a time.  It is a re-entrant lock
        (RLock) because _get_token() already holds it when calling this method, and a
        plain Lock would deadlock.  Like any other request, both steps wait if DSpace is
        currently rate limiting.

        Raises:
            DSpaceAuthenticationError: if no CSRF token is returned, or the login is
                rejected (e.g. invalid credentials)
        """
        with self._auth_lock:
            # dedicated session so the CSRF cookie pairs with the CSRF token
            session = self._new_session()

            response = self._send(session, "GET", f"{self.api_url}/security/csrf")
            csrf_token = response.headers.get(CSRF_RESPONSE_HEADER)
            if not csrf_token:
                raise DSpaceAuthenticationError(
                    f"No CSRF token from /security/csrf: {response.status_code}"
                )

            response = self._send(
                session,
                "POST",
                f"{self.api_url}/authn/login",
                data={"user": self.user, "password": self.password},
                headers={CSRF_REQUEST_HEADER: csrf_token},
            )
            token = response.headers.get("Authorization")
            if response.status_code != HTTP_OK or not token:
                raise DSpaceAuthenticationError(
                    f"DSpace login failed for user '{self.user}': "
                    f"{response.status_code} {response.text[:500]}"
                )

            self._token = token
            self._token_refresh_at = (
                _get_token_expiration(token) - DSPACE_TOKEN_REFRESH_MARGIN
            )
            logger.debug(f"Authenticated with DSpace as '{self.user}'")

    def get(self, path: str) -> requests.Response:
        """Perform an authenticated GET request."""
        url = f"{self.api_url}/{path.lstrip('/')}"
        token = self._get_token()
        response = self._send(self._session, "GET", url, headers={"Authorization": token})

        if response.status_code == HTTP_UNAUTHORIZED:
            logger.debug("DSpace returned 401; re-authenticating")
            token = self._get_token(stale_token=token)
            response = self._send(
                self._session, "GET", url, headers={"Authorization": token}
            )

        return response

    def get_signed_url(self, bitstream_uuid: str) -> str:
        """Get a short-lived, signed download URL for a bitstream.

        The returned URL is a CloudFront signed URL, valid for approximately two minutes.

        A 403 is handled differently depending on where it comes from:
            - from DSpace (JSON body): the user cannot access this bitstream, which is
              permanent, so raise DSpaceAccessDeniedError and do not retry
            - from CloudFront / AWS WAF (HTML or text body): a block in front of DSpace,
              not about the bitstream, so raise an HTTPError that the caller retries
        """
        response = self.get(f"core/bitstreams/{bitstream_uuid}/signedurl")

        # only DSpace returns JSON errors; a non-JSON 403 is CloudFront / WAF
        if response.status_code == HTTP_FORBIDDEN and _is_json(response):
            raise DSpaceAccessDeniedError(
                f"Access denied to bitstream '{bitstream_uuid}': {response.text[:500]}"
            )
        response.raise_for_status()

        signed_url = response.json().get("presignedUrl")

        if not signed_url:
            raise ValueError(f"No signed URL found for bitstream '{bitstream_uuid}'")

        return signed_url

    @property
    def _session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = self._new_session()
            self._thread_local.session = session
        return session

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({"Accept": "application/json", **self.headers})
        return session

    def _get_token(self, stale_token: str | None = None) -> str:
        """Return a valid bearer token, authenticating first if needed."""
        with self._auth_lock:
            if (
                self._token is None
                or self._token == stale_token
                or time.time() >= self._token_refresh_at
            ):
                self.authenticate()
            return self._token  # type: ignore[return-value]

    def _send(
        self,
        session: requests.Session,
        method: str,
        url: str,
        *,
        data: dict | None = None,
        headers: dict | None = None,
    ) -> requests.Response:
        """Custom wrapper to submit API requests, handling DSpace 429 rate limiting.

        Every gate.wait() must be followed by a gate.record(), including on errors, so the
        gate always learns the outcome of a probe request and can release other threads.
        """
        while True:
            self.gate.wait()
            try:
                response = session.request(
                    method, url, data=data, headers=headers, timeout=self.timeout
                )
            except Exception:
                self.gate.record(rate_limited=None)
                raise

            rate_limited = _is_rate_limited(response)
            if rate_limited:
                logger.warning(
                    f"Rate limited by DSpace: {method} {url} -> {response.status_code}, "
                    f"X-Amz-Cf-Id: {response.headers.get('X-Amz-Cf-Id')}"
                )
            self.gate.record(rate_limited=rate_limited)
            if not rate_limited:
                return response


def _is_rate_limited(response: requests.Response) -> bool:
    """Return True if the response is a 429 or a WAF action (e.g. a 202 challenge)."""
    return (
        response.status_code == HTTP_TOO_MANY_REQUESTS
        or WAF_ACTION_HEADER in response.headers
    )


def _is_json(response: requests.Response) -> bool:
    return "json" in response.headers.get("Content-Type", "")


def _get_token_expiration(token: str) -> float:
    """Return the epoch expiration of a JWT bearer token, without verifying it."""
    try:
        payload = token.removeprefix("Bearer ").split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:  # noqa: BLE001
        logger.warning("Could not read expiration from DSpace token; using default")
        return time.time() + DSPACE_TOKEN_DURATION
