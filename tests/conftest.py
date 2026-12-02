import base64
import json
import time
from pathlib import Path
from unittest import mock

import pytest
import requests
from click.testing import CliRunner
from timdex_dataset_api import TIMDEXDataset

from dfh.dspace import DSpaceClient
from dfh.rate_limit import RateLimitGate
from dfh.timdex_dataset import TIMDEXThesesRecords

DSPACE_API_URL = "https://dspace.example.edu/server/api"


@pytest.fixture(autouse=True)
def _test_env(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "None")
    monkeypatch.setenv("WORKSPACE", "test")


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def dspace_mets_fixture_dir():
    return Path(__file__).parent / "fixtures" / "dspace" / "mets"


@pytest.fixture
def timdex_fixture_dir():
    return Path(__file__).parent / "fixtures" / "timdex"


@pytest.fixture
def dspace_mets_source_record(dspace_mets_fixture_dir):
    with open(dspace_mets_fixture_dir / "1721.1-139336.xml", "rb") as file:
        return file.read()


@pytest.fixture
def dspace_mets_missing_text_filegrp_source_record(dspace_mets_fixture_dir):
    with open(
        dspace_mets_fixture_dir / "1721.1-139336-missing-text-filegrp.xml",
        "rb",
    ) as file:
        return file.read()


@pytest.fixture
def dspace_mets_text_filegrp_missing_file_source_record(dspace_mets_fixture_dir):
    with open(
        dspace_mets_fixture_dir / "1721.1-139336-text-filegrp-missing-file.xml",
        "rb",
    ) as file:
        return file.read()


@pytest.fixture
def dspace_mets_text_file_missing_flocat_source_record(dspace_mets_fixture_dir):
    with open(
        dspace_mets_fixture_dir / "1721.1-139336-text-file-missing-flocat.xml",
        "rb",
    ) as file:
        return file.read()


@pytest.fixture
def dspace_mets_text_flocat_missing_href_source_record(dspace_mets_fixture_dir):
    with open(
        dspace_mets_fixture_dir / "1721.1-139336-text-flocat-missing-href.xml",
        "rb",
    ) as file:
        return file.read()


@pytest.fixture
def timdex_dspace_thesis_record(timdex_fixture_dir):
    with open(timdex_fixture_dir / "dspace-1721.1-139336.json", "rb") as file:
        return json.loads(file.read())


@pytest.fixture
def dspace_mets_text_bitstream_info():
    bitstream_uuid = "07b3dc83-dc11-4c6d-9ba5-771f0bb141d8"
    return {
        "uuid": bitstream_uuid,
        "href": f"https://dspace.mit.edu/bitstreams/{bitstream_uuid}/download",
        "size": 110_423,
        "checksum": "c6716e0e5ba7b572948dac054633a665",
        "checksum_type": "MD5",
        "mimetype": "text/plain",
    }


@pytest.fixture
def timdex_dataset(tmp_path):
    return TIMDEXDataset(str(tmp_path))


@pytest.fixture
def timdex_theses_records(timdex_dataset):
    return TIMDEXThesesRecords(timdex_dataset=timdex_dataset)


@pytest.fixture
def make_response():
    def _make_response(status_code=200, json_body=None, headers=None, text=""):
        response = requests.Response()
        response.status_code = status_code
        if json_body is not None:
            response.headers["Content-Type"] = "application/json"
            response._content = json.dumps(json_body).encode()  # noqa: SLF001
        else:
            response._content = text.encode()  # noqa: SLF001
        response.headers.update(headers or {})
        return response

    return _make_response


@pytest.fixture
def bearer_token():
    payload = json.dumps({"exp": int(time.time()) + 1800}).encode()
    encoded_payload = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"Bearer header.{encoded_payload}.signature"


@pytest.fixture
def mock_dspace_api(make_response, bearer_token):
    """Patch requests.Session.request to route requests to queued fake responses.

    Routes map (method, path) to a list of responses; responses are returned in order,
    with the last one repeated.  Authentication routes succeed by default.
    """
    routes = {
        ("GET", "/security/csrf"): [
            make_response(204, headers={"DSPACE-XSRF-TOKEN": "csrf-token"})
        ],
        ("POST", "/authn/login"): [
            make_response(200, headers={"Authorization": bearer_token})
        ],
    }
    calls = []

    def fake_request(session, method, url, **kwargs):
        path = url.removeprefix(DSPACE_API_URL)
        calls.append({"method": method, "path": path, "session": session, **kwargs})
        queue = routes[(method, path)]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    with mock.patch.object(
        requests.Session, "request", autospec=True, side_effect=fake_request
    ):
        yield routes, calls


@pytest.fixture
def dspace_client():
    return DSpaceClient(
        url=f"{DSPACE_API_URL}/",
        user="test-user",
        password="test-password",  # noqa: S106
        gate=RateLimitGate(pause_seconds=0.01),
    )
