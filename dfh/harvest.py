import logging
import time
from collections.abc import Iterator

import requests
from joblib import Parallel, delayed
from timdex_dataset_api.data_types import DatasetFulltext

from dfh.dspace import DSpaceClient
from dfh.exceptions import (
    DSpaceAccessDeniedError,
    DSpaceAuthenticationError,
    DSpaceRateLimitExhaustedError,
)

logger = logging.getLogger(__name__)


def record_and_fulltext_iter(
    records: Iterator[dict],
    dspace_client: DSpaceClient,
    max_workers: int = 10,
    log_progress_interval: int = 100,
    min_completed_records_threshold: int = 25,
    max_failed_record_percent: float = 0.9,
) -> Iterator[DatasetFulltext]:
    """Yield records with fulltext fetched in parallel.

    Uses a threaded worker to generate signed URLs and download bitstream content in
    parallel.  The worker function _get_record_with_fulltext() has built-in retries.

    A single DSpaceClient is shared across all threads, sharing authentication and a
    RateLimitGate that pauses all threads while DSpace is rate limiting requests.

    This method has a built-in circuit breaker for cascading failures using the args
    'min_completed_records_threshold' and 'max_failed_record_percent'.  If we've hit a
    minimum threshold of records seen (min_completed_records_threshold) and the percentage
    of failures is high (max_failed_record_percent), terminate the job immediately to
    avoid ongoing failures.  Defaults are 90% failure of 25+ records.  Records paused by
    rate limiting are not failures; they are retried once rate limiting lifts.
    """
    parallel_client = Parallel(
        n_jobs=max_workers,
        prefer="threads",
        return_as="generator_unordered",
    )
    worker_func = delayed(_get_record_with_fulltext)

    results = parallel_client(worker_func(record, dspace_client) for record in records)

    # log results
    count = 0
    failed_count = 0
    for result in results:
        count += 1
        if result.fulltext is None:
            logger.debug(f"Failure for record: {result}")
            failed_count += 1
            failure_percent = failed_count / count
            if (
                count >= min_completed_records_threshold
                and failure_percent >= max_failed_record_percent
            ):
                msg = (
                    f"Terminating harvest after {count} processed records, hit max "
                    f"failure percentage: {max_failed_record_percent}."
                )
                logger.error(msg)
                raise RuntimeError(msg)
        if count % log_progress_interval == 0:
            logger.info(f"Total records processed: {count}, {failed_count} failures.")
        yield result
    logger.info(f"Extraction complete for {count} records, {failed_count} failures.")

    gate = dspace_client.gate
    logger.info(
        f"DSpace rate limiting paused harvest {gate.pause_count} time(s), "
        f"for {gate.total_blocked_seconds:.0f}s total."
    )


def _get_record_with_fulltext(
    record: dict,
    dspace_client: DSpaceClient,
    *,
    retry_attempts: int = 4,
    initial_backoff_seconds: float = 1.0,
    backoff_factor: float = 2.0,
    timeout_seconds: int = 60,
) -> DatasetFulltext:
    """Return a TIMDEX fulltext record for one source record.

    The primary work here is two network requests:
        1. Hit DSpace API for a signed URL for a bitstream UUID
        2. Use signed URL to download content

    This function is a worker function designed to be parallelized across threads.

    Retries and backoffs:
        - rate limiting by DSpace is handled by the DSpaceClient, which pauses and retries
          without consuming any retry attempts here
        - access denied (403) is permanent for the record, and is not retried
        - authentication failures and exhausted rate limit waits end the harvest
        - all other exceptions are logged and retried with backoff
    """
    bitstream_uuid = record["fulltext_bitstream"]["uuid"]
    record_label = (
        f"timdex_record_id '{record['timdex_record_id']}', bitstream '{bitstream_uuid}'"
    )

    fulltext = None
    for attempt in range(1, retry_attempts + 1):
        try:
            signed_url = dspace_client.get_signed_url(bitstream_uuid)

            response = requests.get(signed_url, timeout=timeout_seconds)
            response.raise_for_status()
            fulltext = response.content

            # break out of retries loop if successful
            break

        except (DSpaceAuthenticationError, DSpaceRateLimitExhaustedError):
            raise

        except DSpaceAccessDeniedError:
            logger.warning(f"Access denied, skipping: {record_label}")
            break

        except Exception as exc:
            if attempt == retry_attempts:
                logger.exception(
                    f"Max retries of {retry_attempts} encountered, failed to download. "
                    f"{record_label}"
                )
                break

            sleep_seconds = initial_backoff_seconds * (backoff_factor ** (attempt - 1))
            logger.warning(
                f"Retrying download for {record_label} after attempt "
                f"{attempt}/{retry_attempts} failed; sleeping {sleep_seconds:.1f} "
                f"seconds. Cause: {exc}"
            )
            time.sleep(sleep_seconds)

    return DatasetFulltext(
        timdex_record_id=record["timdex_record_id"],
        run_id=record["run_id"],
        run_record_offset=record["run_record_offset"],
        fulltext=fulltext,
    )
