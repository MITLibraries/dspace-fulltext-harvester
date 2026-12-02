from unittest import mock

import pytest
import requests
from timdex_dataset_api.data_types import DatasetFulltext

from dfh.exceptions import (
    DSpaceAccessDeniedError,
    DSpaceAuthenticationError,
    DSpaceRateLimitExhaustedError,
)
from dfh.harvest import _get_record_with_fulltext, record_and_fulltext_iter
from dfh.rate_limit import RateLimitGate

RECORD_COUNT = 3
RETRY_ATTEMPTS = 2


@pytest.fixture
def record():
    return {
        "timdex_record_id": "dspace:123",
        "run_id": "run-1",
        "run_record_offset": 42,
        "fulltext_bitstream": {"uuid": "abc123"},
    }


@pytest.fixture
def signed_url():
    return "https://cdn.example.com/abc123?Signature=xyz"


@pytest.fixture
def mock_dspace_client(signed_url):
    client = mock.Mock(gate=RateLimitGate())
    client.get_signed_url.return_value = signed_url
    return client


@pytest.fixture
def successful_fulltext_response():
    response = mock.Mock(content=b"fulltext content")
    response.raise_for_status.return_value = None
    return response


def test_record_and_fulltext_iter_yields_fulltext_dataset_row(
    record,
    mock_dspace_client,
    successful_fulltext_response,
):
    records = iter([record] * RECORD_COUNT)

    with mock.patch(
        "dfh.harvest.requests.get",
        return_value=successful_fulltext_response,
    ):
        results = list(
            record_and_fulltext_iter(records, mock_dspace_client, max_workers=1)
        )

    assert len(results) == RECORD_COUNT

    result = results[0]
    assert isinstance(result, DatasetFulltext)
    assert result.timdex_record_id == record["timdex_record_id"]
    assert result.run_id == record["run_id"]
    assert result.run_record_offset == record["run_record_offset"]
    assert result.fulltext == b"fulltext content"


def test_record_and_fulltext_iter_bails_after_failure_rate_threshold(
    record, mock_dspace_client
):
    records = iter([record] * RECORD_COUNT)
    failed_result = DatasetFulltext(
        timdex_record_id=record["timdex_record_id"],
        run_id=record["run_id"],
        run_record_offset=record["run_record_offset"],
        fulltext=None,
    )

    with (
        # mock errors on every record
        mock.patch(
            "dfh.harvest._get_record_with_fulltext",
            return_value=failed_result,
        ),
        # assert this run termination when failure threshold met
        pytest.raises(
            RuntimeError,
            match="Terminating harvest after 2 processed records",
        ),
    ):
        list(
            record_and_fulltext_iter(
                records,
                mock_dspace_client,
                max_workers=1,
                # set threshold low, so 3/3 failures will trigger
                min_completed_records_threshold=2,
            )
        )


def test_record_and_fulltext_iter_pauses_all_workers_when_rate_limited(
    record,
    dspace_client,
    mock_dspace_api,
    make_response,
    successful_fulltext_response,
):
    routes, calls = mock_dspace_api
    signedurl_route = ("GET", "/core/bitstreams/abc123/signedurl")
    routes[signedurl_route] = [
        make_response(200, json_body={"presignedUrl": "https://cdn.example.com/1"}),
        make_response(429, headers={"Retry-After": "900"}),
        make_response(200, json_body={"presignedUrl": "https://cdn.example.com/2"}),
    ]
    record_count = 20

    with mock.patch(
        "dfh.harvest.requests.get",
        return_value=successful_fulltext_response,
    ):
        results = list(
            record_and_fulltext_iter(
                iter([record] * record_count), dspace_client, max_workers=4
            )
        )

    assert len(results) == record_count
    assert all(result.fulltext == b"fulltext content" for result in results)
    assert dspace_client.gate.pause_count == 1
    # one rate limited request, plus one successful request per record
    signedurl_calls = [call for call in calls if call["path"] == signedurl_route[1]]
    assert len(signedurl_calls) == record_count + 1
    # authentication shared across all worker threads
    assert len([call for call in calls if call["path"] == "/authn/login"]) == 1


def test_get_record_with_fulltext_does_not_retry_access_denied(
    record,
    mock_dspace_client,
):
    mock_dspace_client.get_signed_url.side_effect = DSpaceAccessDeniedError("denied")

    with mock.patch("dfh.harvest.time.sleep") as sleep:
        result = _get_record_with_fulltext(record, mock_dspace_client)

    assert result.fulltext is None
    mock_dspace_client.get_signed_url.assert_called_once()
    sleep.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        DSpaceAuthenticationError("bad credentials"),
        DSpaceRateLimitExhaustedError("blocked too long"),
    ],
)
def test_get_record_with_fulltext_raises_harvest_ending_errors(
    record,
    mock_dspace_client,
    error,
):
    mock_dspace_client.get_signed_url.side_effect = error

    with pytest.raises(type(error)):
        _get_record_with_fulltext(record, mock_dspace_client)


def test_get_record_with_fulltext_retries_download_500(
    record,
    mock_dspace_client,
    successful_fulltext_response,
):
    failed_response = mock.Mock()
    failed_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
        "500 Server Error"
    )

    with (
        mock.patch(
            "dfh.harvest.requests.get",
            side_effect=[
                failed_response,  # first request fails
                successful_fulltext_response,  # second is success
            ],
        ) as download_get,
        mock.patch("dfh.harvest.time.sleep") as sleep,
    ):
        result = _get_record_with_fulltext(
            record,
            mock_dspace_client,
            retry_attempts=RETRY_ATTEMPTS,
            initial_backoff_seconds=0,
        )

    assert result.fulltext == b"fulltext content"
    assert mock_dspace_client.get_signed_url.call_count == RETRY_ATTEMPTS
    assert download_get.call_count == RETRY_ATTEMPTS
    sleep.assert_called_once_with(0)
