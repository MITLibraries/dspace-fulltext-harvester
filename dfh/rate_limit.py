import logging
import threading
import time

from dfh.exceptions import DSpaceRateLimitExhaustedError

logger = logging.getLogger(__name__)

# upper bound on a single condition wait, so blocked threads periodically re-check state;
# a safety net that keeps the 'max_blocked_seconds' check running, and prevents waiting
# forever on a probe thread that never calls record() (e.g. interrupted mid-request)
MAX_WAIT_SLICE_SECONDS = 5.0


class RateLimitGate:
    """Shared pause for all worker threads while DSpace is rate limiting requests.

    DSpace sits behind a CloudFront WAF that intermittently responds with HTTP 429 when
    the server is under heavy load from external traffic.  Observed blocks have lifted
    after roughly 5-25 minutes, despite a fixed 'Retry-After: 900' header, and the WAF
    notes that continued requests keep the protection active.

    Behavior:
        - any rate limited response closes the gate, and all threads block before sending
          further requests
        - after 'pause_seconds', a single thread is let through as a probe
        - if the probe succeeds the gate re-opens for all threads; if it is rate limited
          the pause doubles, up to 'max_pause_seconds'
        - if blocked continuously for longer than 'max_blocked_seconds', waiting threads
          raise DSpaceRateLimitExhaustedError
    """

    def __init__(
        self,
        *,
        pause_seconds: float = 180.0,
        max_pause_seconds: float = 900.0,
        max_blocked_seconds: float = 3600.0,
    ) -> None:
        self.pause_seconds = pause_seconds
        self.max_pause_seconds = max_pause_seconds
        self.max_blocked_seconds = max_blocked_seconds

        self._condition = threading.Condition()
        self._blocked_since: float | None = None
        self._resume_at = 0.0
        self._current_pause = pause_seconds
        self._probe_thread: int | None = None

        self.pause_count = 0
        self.total_blocked_seconds = 0.0

    @property
    def is_open(self) -> bool:
        return self._blocked_since is None

    def wait(self) -> None:
        """Block until this thread may send a request.

        If the gate is open, this returns immediately.  If closed, the thread loops until
        the gate re-opens, it is chosen as the probe, or it gives up.  There is no fixed
        wait time: a thread stays blocked for as long as DSpace is rate limiting, up to
        'max_blocked_seconds'.

        self._condition is a threading.Condition, which is a lock plus the ability to
        sleep until woken:
            - 'with self._condition' acquires the lock, so only one thread at a time reads
              or changes the gate state
            - 'self._condition.wait(timeout)' releases the lock and sleeps until another
              thread calls notify_all() (done at the end of record()) or the timeout
              passes, then re-acquires the lock before continuing

        Each pass through the loop, a blocked thread does one of three things:
            1. raises DSpaceRateLimitExhaustedError if the gate has been closed longer
               than 'max_blocked_seconds'
            2. returns as the probe, if no probe is in flight and the pause has elapsed
            3. otherwise sleeps, then loops to re-check

        The sleep 'timeout' is only how long until the next re-check, not how long the
        thread is blocked overall.  It is capped at MAX_WAIT_SLICE_SECONDS, and is
        shortened to end exactly when the pause elapses if that comes sooner.  When a
        probe is in flight, threads are normally woken early by the probe's record().

        Raises:
            DSpaceRateLimitExhaustedError: if blocked longer than 'max_blocked_seconds'
        """
        with self._condition:
            while self._blocked_since is not None:
                now = time.monotonic()

                # 1. give up if blocked too long overall
                blocked_seconds = now - self._blocked_since
                if blocked_seconds > self.max_blocked_seconds:
                    raise DSpaceRateLimitExhaustedError(
                        f"DSpace has been rate limiting requests for "
                        f"{blocked_seconds:.0f}s, exceeding the max of "
                        f"{self.max_blocked_seconds:.0f}s"
                    )

                # 2. pause has elapsed and no probe in flight: this thread is the probe
                if self._probe_thread is None and now >= self._resume_at:
                    self._probe_thread = threading.get_ident()
                    logger.info("Sending probe request to check if rate limiting lifted")
                    return

                # 3. sleep until the next re-check; if no probe is in flight, wake no
                # later than when the pause elapses so a probe can be sent promptly
                timeout = MAX_WAIT_SLICE_SECONDS
                if self._probe_thread is None:
                    timeout = min(self._resume_at - now, timeout)
                self._condition.wait(timeout=timeout)

    def record(self, *, rate_limited: bool | None) -> None:
        """Record the outcome of a request sent after wait().

        Args:
            rate_limited: True if rate limited, False if not, None if inconclusive (e.g.
                a connection error) which releases the probe without changing state
        """
        with self._condition:
            now = time.monotonic()
            is_probe = self._probe_thread == threading.get_ident()

            if rate_limited:
                if self._blocked_since is None:
                    self._blocked_since = now
                    self._current_pause = self.pause_seconds
                    self.pause_count += 1
                    logger.warning(
                        "DSpace is rate limiting requests; pausing all requests for "
                        f"{self._current_pause:.0f}s"
                    )
                elif is_probe:
                    self._current_pause = min(
                        self._current_pause * 2, self.max_pause_seconds
                    )
                    logger.warning(
                        "DSpace still rate limiting requests; pausing all requests for "
                        f"{self._current_pause:.0f}s"
                    )
                else:
                    # in-flight request sent before the pause began; don't extend it
                    return
                self._resume_at = now + self._current_pause
                self._probe_thread = None

            elif is_probe:
                if rate_limited is False and self._blocked_since is not None:
                    blocked_seconds = now - self._blocked_since
                    self.total_blocked_seconds += blocked_seconds
                    self._blocked_since = None
                    logger.info(
                        f"DSpace rate limiting lifted after {blocked_seconds:.0f}s; "
                        "resuming requests"
                    )
                self._probe_thread = None

            self._condition.notify_all()
