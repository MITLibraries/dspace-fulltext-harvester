import threading
import time

import pytest

from dfh.exceptions import DSpaceRateLimitExhaustedError
from dfh.rate_limit import RateLimitGate

PAUSE_SECONDS = 0.05


def _wait_in_thread(gate):
    thread = threading.Thread(target=gate.wait, daemon=True)
    thread.start()
    return thread


def test_gate_open_does_not_block():
    gate = RateLimitGate()

    start = time.monotonic()
    gate.wait()

    assert gate.is_open
    assert time.monotonic() - start < PAUSE_SECONDS


def test_gate_pauses_then_lets_single_probe_through():
    gate = RateLimitGate(pause_seconds=PAUSE_SECONDS)
    gate.record(rate_limited=True)
    assert not gate.is_open

    # this thread becomes the probe after the pause
    start = time.monotonic()
    gate.wait()
    assert time.monotonic() - start >= PAUSE_SECONDS

    # other threads block while the probe is in flight
    other_thread = _wait_in_thread(gate)
    other_thread.join(timeout=PAUSE_SECONDS * 2)
    assert other_thread.is_alive()

    # successful probe re-opens the gate for everyone
    gate.record(rate_limited=False)
    other_thread.join(timeout=1)
    assert not other_thread.is_alive()
    assert gate.is_open
    assert gate.pause_count == 1
    assert gate.total_blocked_seconds >= PAUSE_SECONDS


def test_gate_doubles_pause_when_probe_rate_limited_up_to_max():
    gate = RateLimitGate(pause_seconds=0.01, max_pause_seconds=0.03)
    gate.record(rate_limited=True)

    gate.wait()
    gate.record(rate_limited=True)
    assert gate._current_pause == 0.02  # noqa: PLR2004, SLF001

    gate.wait()
    gate.record(rate_limited=True)
    assert gate._current_pause == 0.03  # noqa: PLR2004, SLF001

    # a single pause episode, despite multiple failed probes
    assert gate.pause_count == 1


def test_gate_ignores_rate_limited_request_sent_before_pause():
    gate = RateLimitGate(pause_seconds=10)
    gate.record(rate_limited=True)
    resume_at = gate._resume_at  # noqa: SLF001

    # not the probe, so must be a request already in flight when the pause began
    gate.record(rate_limited=True)

    assert gate._resume_at == resume_at  # noqa: SLF001


def test_gate_inconclusive_probe_lets_another_thread_probe():
    gate = RateLimitGate(pause_seconds=0.01)
    gate.record(rate_limited=True)
    gate.wait()

    gate.record(rate_limited=None)
    assert not gate.is_open

    other_thread = _wait_in_thread(gate)
    other_thread.join(timeout=1)
    assert not other_thread.is_alive()


def test_gate_raises_when_blocked_longer_than_max():
    gate = RateLimitGate(pause_seconds=PAUSE_SECONDS, max_blocked_seconds=0.01)
    gate.record(rate_limited=True)

    with pytest.raises(DSpaceRateLimitExhaustedError, match="exceeding the max"):
        gate.wait()
