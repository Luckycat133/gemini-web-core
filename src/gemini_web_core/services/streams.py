"""Normalize text returned by Gemini Web's upstream streaming APIs."""

from __future__ import annotations

from typing import Any

from ..domain import (
    StreamChunkSemantics,
    StreamCollectionMetadata,
    StreamDelivery,
)


class StreamTextAccumulator:
    """Collect delta, cumulative, and mixed upstream chunks without duplication."""

    _CUMULATIVE_REVISION_MIN_PREFIX = 16

    def __init__(self) -> None:
        self._text = ""
        self._last_cumulative = ""
        self._chunk_count = 0
        self._emitted_piece_count = 0
        self._duplicate_chunk_count = 0
        self._observed_semantics: set[StreamChunkSemantics] = set()

    @property
    def text(self) -> str:
        return self._text

    @property
    def metadata(self) -> StreamCollectionMetadata:
        semantics = StreamChunkSemantics.EMPTY
        if len(self._observed_semantics) > 1:
            semantics = StreamChunkSemantics.MIXED
        elif self._observed_semantics:
            semantics = next(iter(self._observed_semantics))
        return StreamCollectionMetadata(
            delivery=StreamDelivery.COLLECTED,
            chunk_semantics=semantics,
            chunk_count=self._chunk_count,
            emitted_piece_count=self._emitted_piece_count,
            duplicate_chunk_count=self._duplicate_chunk_count,
            text_length=len(self._text),
        )

    def consume(self, response: Any) -> str:
        """Consume one upstream response and return only newly observed text."""
        self._chunk_count += 1
        delta = self._text_value(response, "text_delta")
        full_text = self._text_value(response, "text")

        if delta:
            piece = self._consume_explicit_delta(delta, full_text)
        elif full_text:
            piece = self._consume_unlabelled_text(
                full_text,
                is_cumulative=bool(getattr(response, "is_cumulative", False)),
            )
        else:
            piece = ""

        if piece:
            self._text += piece
            self._emitted_piece_count += 1
        else:
            self._duplicate_chunk_count += 1
        return piece

    def _consume_explicit_delta(self, delta: str, full_text: str) -> str:
        if full_text and full_text == self._text and full_text != delta:
            self._observe(StreamChunkSemantics.CUMULATIVE)
            self._observe(StreamChunkSemantics.DELTA)
            return ""
        if full_text and full_text.startswith(self._text):
            cumulative_suffix = full_text[len(self._text) :]
            if cumulative_suffix and cumulative_suffix != delta:
                self._observe(StreamChunkSemantics.CUMULATIVE)
                self._observe(StreamChunkSemantics.DELTA)
                return cumulative_suffix

        self._observe(StreamChunkSemantics.DELTA)
        return delta

    def _consume_unlabelled_text(self, value: str, *, is_cumulative: bool = False) -> str:
        if not self._text:
            self._observe(StreamChunkSemantics.CUMULATIVE)
            self._last_cumulative = value
            return value
        baseline = self._last_cumulative or self._text
        if value == baseline:
            self._observe(StreamChunkSemantics.CUMULATIVE)
            return ""
        if value.startswith(baseline):
            self._observe(StreamChunkSemantics.CUMULATIVE)
            self._last_cumulative = value
            return value[len(baseline) :]
        if baseline.startswith(value):
            self._observe(StreamChunkSemantics.CUMULATIVE)
            return ""
        if (
            StreamChunkSemantics.CUMULATIVE in self._observed_semantics
            and StreamChunkSemantics.DELTA not in self._observed_semantics
            and len(baseline) >= self._CUMULATIVE_REVISION_MIN_PREFIX
        ):
            lcp = self._common_prefix_len(baseline, value)
            if lcp >= self._CUMULATIVE_REVISION_MIN_PREFIX:
                self._observe(StreamChunkSemantics.CUMULATIVE)
                self._last_cumulative = value
                return value[lcp:]

        if is_cumulative:
            # Cumulative transports (e.g. /v1/processSession) replace the full buffer on
            # upstream error/revision frames; never flip to DELTA mode, or subsequent
            # identical frames would concatenate the same replacement text N times.
            self._observe(StreamChunkSemantics.CUMULATIVE)
            self._last_cumulative = value
            return value

        self._last_cumulative = ""
        self._observe(StreamChunkSemantics.DELTA)
        return value

    @staticmethod
    def _common_prefix_len(left: str, right: str) -> int:
        limit = min(len(left), len(right))
        idx = 0
        while idx < limit and left[idx] == right[idx]:
            idx += 1
        return idx

    def _observe(self, semantics: StreamChunkSemantics) -> None:
        self._observed_semantics.add(semantics)

    @staticmethod
    def _text_value(response: Any, attribute: str) -> str:
        value = getattr(response, attribute, "")
        return value if isinstance(value, str) else ""
