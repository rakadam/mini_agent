"""Async-safe request, token, and wall-clock budget tracking for the LLM proxy."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional


def estimate_tokens(data: str | bytes | None) -> int:
    """Conservative fallback token estimate (~4 chars/bytes per token)."""
    if not data:
        return 0
    length = len(data)
    return max(1, math.ceil(length / 4))


@dataclass(frozen=True)
class BudgetLimits:
    """Optional hard limits enforced across an entire VM run."""

    max_requests: Optional[int] = None
    max_input_tokens: Optional[int] = None
    max_output_tokens: Optional[int] = None
    timeout_seconds: Optional[float] = None

    def __post_init__(self) -> None:
        if self.max_requests is not None and self.max_requests < 0:
            raise ValueError("max_requests must be >= 0")
        if self.max_input_tokens is not None and self.max_input_tokens < 0:
            raise ValueError("max_input_tokens must be >= 0")
        if self.max_output_tokens is not None and self.max_output_tokens < 0:
            raise ValueError("max_output_tokens must be >= 0")
        if self.timeout_seconds is not None and self.timeout_seconds < 0:
            raise ValueError("timeout_seconds must be >= 0")


class BudgetTracker:
    """Tracks cumulative LLM usage and enforces hard limits across concurrent requests."""

    def __init__(
        self,
        limits: Optional[BudgetLimits] = None,
        *,  # keyword-only
        clock: Any = time.monotonic,
    ) -> None:
        self.limits = limits or BudgetLimits()
        self._clock = clock
        self._started_monotonic: float = float(self._clock())
        self.started_at_iso: str = datetime.now(timezone.utc).isoformat()
        self._lock = asyncio.Lock()

        self.requests_used: int = 0
        self.in_flight_requests: int = 0
        self.input_tokens_used: int = 0
        self.output_tokens_used: int = 0
        self.estimated_usage_requests: int = 0

    def elapsed_seconds(self) -> float:
        return max(0.0, float(self._clock()) - self._started_monotonic)

    def remaining_timeout(self) -> Optional[float]:
        if self.limits.timeout_seconds is None:
            return None
        return max(0.0, self.limits.timeout_seconds - self.elapsed_seconds())

    def _exhaustion_reasons_unlocked(self) -> list[str]:
        reasons: list[str] = []
        rem_time = self.remaining_timeout()
        if rem_time is not None and rem_time <= 0.0:
            reasons.append("timeout_exceeded")
        if (
            self.limits.max_requests is not None
            and self.requests_used >= self.limits.max_requests
        ):
            reasons.append("max_requests_exceeded")
        if (
            self.limits.max_input_tokens is not None
            and self.input_tokens_used >= self.limits.max_input_tokens
        ):
            reasons.append("max_input_tokens_exceeded")
        if (
            self.limits.max_output_tokens is not None
            and self.output_tokens_used >= self.limits.max_output_tokens
        ):
            reasons.append("max_output_tokens_exceeded")
        return reasons

    def _snapshot_unlocked(self) -> dict[str, Any]:
        elapsed = self.elapsed_seconds()
        rem_time = self.remaining_timeout()
        rem_requests = (
            max(0, self.limits.max_requests - self.requests_used)
            if self.limits.max_requests is not None
            else None
        )
        rem_input = (
            max(0, self.limits.max_input_tokens - self.input_tokens_used)
            if self.limits.max_input_tokens is not None
            else None
        )
        rem_output = (
            max(0, self.limits.max_output_tokens - self.output_tokens_used)
            if self.limits.max_output_tokens is not None
            else None
        )
        reasons = self._exhaustion_reasons_unlocked()
        return {
            "limits": {
                "max_requests": self.limits.max_requests,
                "max_input_tokens": self.limits.max_input_tokens,
                "max_output_tokens": self.limits.max_output_tokens,
                "timeout_seconds": self.limits.timeout_seconds,
            },
            "used": {
                "requests": self.requests_used,
                "in_flight_requests": self.in_flight_requests,
                "input_tokens": self.input_tokens_used,
                "output_tokens": self.output_tokens_used,
                "total_tokens": self.input_tokens_used + self.output_tokens_used,
                "estimated_usage_requests": self.estimated_usage_requests,
                "elapsed_seconds": round(elapsed, 3),
            },
            "remaining": {
                "requests": rem_requests,
                "input_tokens": rem_input,
                "output_tokens": rem_output,
                "timeout_seconds": round(rem_time, 3) if rem_time is not None else None,
            },
            "exhausted": bool(reasons),
            "exhausted_reasons": reasons,
            "started_at": self.started_at_iso,
        }

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable view of budget limits, usage, and remaining headroom."""
        return self._snapshot_unlocked()

    async def reserve_request(
        self,
    ) -> tuple[bool, Optional[int], list[str], dict[str, Any]]:
        """Atomically check limits and reserve a request slot.

        Returns:
            (allowed, max_output_allowance, exhausted_reasons, snapshot)
        """
        async with self._lock:
            reasons = self._exhaustion_reasons_unlocked()
            if reasons:
                return False, None, reasons, self._snapshot_unlocked()
            self.requests_used += 1
            self.in_flight_requests += 1
            max_output_allowance = (
                max(0, self.limits.max_output_tokens - self.output_tokens_used)
                if self.limits.max_output_tokens is not None
                else None
            )
            return True, max_output_allowance, [], self._snapshot_unlocked()

    async def record_usage(
        self,
        input_tokens: int,
        output_tokens: int,
        *,
        estimated: bool = False,
    ) -> dict[str, Any]:
        """Commit token counts for a reserved request and release its in-flight slot."""
        async with self._lock:
            self.in_flight_requests = max(0, self.in_flight_requests - 1)
            self.input_tokens_used += max(0, int(input_tokens))
            self.output_tokens_used += max(0, int(output_tokens))
            if estimated:
                self.estimated_usage_requests += 1
            return self._snapshot_unlocked()
