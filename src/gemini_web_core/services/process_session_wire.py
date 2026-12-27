"""Wire-framing and reconnection state helpers for processSession transport."""

from __future__ import annotations

from dataclasses import dataclass, field


MAX_CONSECUTIVE_POLL_FAILURES = 8
GET_STREAM_IDLE_TIMEOUT_SECONDS = 75.0
GET_STREAM_MAX_DURATION_SECONDS = 180.0
RETRYABLE_HTTP_STATUS_CODES = frozenset({500, 502, 503, 504})


def encode_length_prefixed_batch(payload: str) -> bytes:
    """Encode a WebChannel JSON batch with its UTF-8 byte-length prefix."""
    encoded = payload.encode("utf-8")
    return f"{len(encoded)}\n{payload}\n".encode("utf-8")


def compute_reconnect_backoff(
    attempt: int,
    *,
    server_delay: float | None = None,
    base: float = 0.5,
    cap: float = 8.0,
) -> float:
    """Compute bounded exponential backoff honoring any server Retry-After hint."""
    delay = min(cap, base * (2 ** max(0, attempt)))
    if server_delay is not None and server_delay > 0:
        return max(delay, min(cap, server_delay))
    return delay


@dataclass
class ReconnectState:
    """Tracks poll retry counters, last acked AID, and account ownership."""

    account_key: str
    last_aid: int = 0
    consecutive_poll_failures: int = 0
    reconnect_count: int = 0
    seen_ids: set[str] = field(default_factory=set)

    def record_poll_failure(self) -> bool:
        """Increment failure counter; return True if retry budget remains."""
        self.consecutive_poll_failures += 1
        self.reconnect_count += 1
        return self.consecutive_poll_failures <= MAX_CONSECUTIVE_POLL_FAILURES

    def record_poll_success(self, aid: int | None = None) -> None:
        """Reset consecutive poll failure counter and advance AID if higher."""
        self.consecutive_poll_failures = 0
        if aid is not None and aid > self.last_aid:
            self.last_aid = aid

    def owner_matches(self, current_account_key: str | None) -> bool:
        """Verify that the active account still matches the session owner."""
        return (current_account_key or "default") == self.account_key
