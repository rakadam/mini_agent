from __future__ import annotations

import pytest

from mini_agent_runner.budget import BudgetLimits, BudgetTracker, estimate_tokens


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_estimate_tokens() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens(b"") == 0
    assert estimate_tokens("a") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


async def test_request_and_token_limits() -> None:
    clock = FakeClock()
    tracker = BudgetTracker(
        BudgetLimits(
            max_requests=2,
            max_input_tokens=100,
            max_output_tokens=50,
            timeout_seconds=60.0,
        ),
        clock=clock,
    )

    snap0 = tracker.snapshot()
    assert snap0["exhausted"] is False
    assert snap0["remaining"]["requests"] == 2
    assert snap0["remaining"]["input_tokens"] == 100
    assert snap0["remaining"]["output_tokens"] == 50

    ok, allowance, reasons, _ = await tracker.reserve_request()
    assert ok is True
    assert allowance == 50
    assert reasons == []

    snap1 = await tracker.record_usage(60, 20)
    assert snap1["used"]["requests"] == 1
    assert snap1["used"]["in_flight_requests"] == 0
    assert snap1["remaining"]["requests"] == 1
    assert snap1["remaining"]["input_tokens"] == 40
    assert snap1["remaining"]["output_tokens"] == 30

    ok2, allowance2, reasons2, _ = await tracker.reserve_request()
    assert ok2 is True
    assert allowance2 == 30
    assert reasons2 == []

    # Third concurrent request must be blocked immediately because 2 slots are used
    ok3, allowance3, reasons3, snap3 = await tracker.reserve_request()
    assert ok3 is False
    assert allowance3 is None
    assert "max_requests_exceeded" in reasons3
    assert snap3["exhausted"] is True

    await tracker.record_usage(10, 10)
    assert tracker.snapshot()["used"]["in_flight_requests"] == 0


async def test_output_and_input_token_exhaustion() -> None:
    tracker = BudgetTracker(BudgetLimits(max_input_tokens=50, max_output_tokens=20))
    ok, allowance, _, _ = await tracker.reserve_request()
    assert ok is True and allowance == 20
    await tracker.record_usage(50, 5)

    ok2, _, reasons, snap = await tracker.reserve_request()
    assert ok2 is False
    assert reasons == ["max_input_tokens_exceeded"]
    assert snap["remaining"]["input_tokens"] == 0
    assert snap["remaining"]["output_tokens"] == 15


async def test_timeout_exhaustion() -> None:
    clock = FakeClock(10.0)
    tracker = BudgetTracker(BudgetLimits(timeout_seconds=5.0), clock=clock)
    assert tracker.remaining_timeout() == pytest.approx(5.0)
    clock.advance(5.1)
    ok, _, reasons, snap = await tracker.reserve_request()
    assert ok is False
    assert reasons == ["timeout_exceeded"]
    assert snap["remaining"]["timeout_seconds"] == 0.0
