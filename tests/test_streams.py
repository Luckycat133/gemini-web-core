"""Unit tests for StreamTextAccumulator cumulative/delta normalization."""

from __future__ import annotations

from types import SimpleNamespace

from gemini_web_core.domain import StreamChunkSemantics
from gemini_web_core.services.streams import StreamTextAccumulator


def test_cumulative_stream_avoids_prefix_duplication_on_midstream_revision() -> None:
    acc = StreamTextAccumulator()
    p1 = acc.consume(SimpleNamespace(text="Checking provider configs for crouter: alpha"))
    p2 = acc.consume(SimpleNamespace(text="Checking provider configs for crouter: beta"))
    p3 = acc.consume(SimpleNamespace(text="Checking provider configs for crouter: beta and gamma"))

    assert p1 == "Checking provider configs for crouter: alpha"
    assert p2 == "beta"
    assert p3 == " and gamma"
    assert acc.metadata.chunk_semantics == StreamChunkSemantics.CUMULATIVE


def test_unlabelled_delta_stream_still_appends_distinct_chunks() -> None:
    acc = StreamTextAccumulator()
    assert acc.consume(SimpleNamespace(text="Hello")) == "Hello"
    assert acc.consume(SimpleNamespace(text=" world")) == " world"
    assert acc.consume(SimpleNamespace(text="!")) == "!"
    assert acc.text == "Hello world!"
    assert acc.metadata.chunk_semantics == StreamChunkSemantics.MIXED


def test_cumulative_stream_ignores_shorter_prefix_regression() -> None:
    acc = StreamTextAccumulator()
    assert acc.consume(SimpleNamespace(text="Hello world")) == "Hello world"
    assert acc.consume(SimpleNamespace(text="Hello")) == ""
    assert acc.consume(SimpleNamespace(text="Hello world!")) == "!"
    assert acc.text == "Hello world!"
    assert acc.metadata.chunk_semantics == StreamChunkSemantics.CUMULATIVE
