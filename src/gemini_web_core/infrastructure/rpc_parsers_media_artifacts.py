"""Candidate source attribution and animated GIF artifact parsers for Gemini Web RPCs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .rpc_parsers_chat import _nested, extract_rpc_bodies


@dataclass(frozen=True, slots=True)
class CandidateSourceEvidence:
    """Source record with transient text-span evidence, never serialized to callers."""

    url: str
    title: str | None
    snippet: str
    spans: tuple[tuple[int, int], ...]


def attribution_matches_answer(evidence: CandidateSourceEvidence, answer: str) -> bool:
    """Check every observed span against the answer in code points or UTF-16 units."""
    if not evidence.snippet or not evidence.spans or not isinstance(answer, str):
        return False
    encoded = answer.encode("utf-16-le")
    for start, end in evidence.spans:
        codepoint_match = 0 <= start <= end <= len(answer) and answer[start:end] == evidence.snippet
        utf16_match = False
        if 0 <= start <= end <= len(encoded) // 2:
            try:
                utf16_match = encoded[start * 2 : end * 2].decode("utf-16-le") == evidence.snippet
            except UnicodeDecodeError:
                pass
        if not (codepoint_match or utf16_match):
            return False
    return True


def parse_candidate_attribution_sources(candidate: Any) -> tuple[CandidateSourceEvidence, ...]:
    """Extract only source records linked to the observed candidate attribution block."""
    groups = _nested(candidate, [2, 1])
    if not isinstance(groups, list):
        return ()
    found: list[CandidateSourceEvidence] = []
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, list) or len(group) < 3:
            continue
        snippet, records = group[0], group[2]
        if not isinstance(snippet, list) or not snippet or not isinstance(snippet[0], str):
            continue
        if not snippet[0].strip() or not isinstance(records, list):
            continue
        raw_spans = snippet[3] if len(snippet) > 3 else None
        spans: tuple[tuple[int, int], ...] = ()
        if (
            isinstance(raw_spans, list)
            and raw_spans
            and all(
                isinstance(pair, list)
                and len(pair) == 2
                and all(isinstance(value, int) and not isinstance(value, bool) for value in pair)
                for pair in raw_spans
            )
        ):
            spans = tuple((pair[0], pair[1]) for pair in raw_spans)
        for record in records:
            if not isinstance(record, list) or len(record) < 5:
                continue
            url, title, favicon, _, associations = record[:5]
            if not isinstance(url, str) or not isinstance(title, str):
                continue
            if not isinstance(favicon, str) or not isinstance(associations, list):
                continue
            if snippet not in associations:
                continue
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
                continue
            if parsed.path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".ico")):
                continue
            if "favicon" in parsed.path.lower() or url in seen:
                continue
            seen.add(url)
            found.append(CandidateSourceEvidence(url, title.strip() or None, snippet[0], spans))
    return tuple(found)


@dataclass(frozen=True, slots=True)
class AnimatedGifArtifact:
    """Observed Cypress animated GIF (models/omni_1p5_gif) extracted from turn or candidate payloads."""

    url: str
    image_id: str
    title: str = "animated_image.gif"


def _is_google_gif_url(value: Any) -> bool:
    if not isinstance(value, str) or not value.startswith("https://"):
        return False
    try:
        host = (urlsplit(value).hostname or "").lower()
    except ValueError:
        return False
    return host == "googleusercontent.com" or host.endswith(".googleusercontent.com")


def extract_animated_gif_artifacts(node: Any) -> tuple[AnimatedGifArtifact, ...]:
    """Extract observed Cypress animated GIFs (`image/gif` + googleusercontent URL) from RPC payloads."""
    found: list[AnimatedGifArtifact] = []
    seen_urls: set[str] = set()

    def _walk(obj: Any, current_image_id: str | None = None) -> None:
        if not isinstance(obj, list):
            return
        local_id = current_image_id
        if (
            len(obj) > 2
            and isinstance(obj[2], list)
            and obj[2]
            and isinstance(obj[2][0], str)
            and "generated_animated_image" in obj[2][0]
        ):
            local_id = obj[2][0]
        if len(obj) > 11 and obj[11] == "image/gif" and _is_google_gif_url(obj[3]):
            url = obj[3]
            if url not in seen_urls:
                seen_urls.add(url)
                title = obj[2].strip() if isinstance(obj[2], str) and obj[2].strip() else "animated_image.gif"
                image_id = local_id or f"http://googleusercontent.com/generated_animated_image/{len(found)}"
                found.append(AnimatedGifArtifact(url=url, image_id=image_id, title=title))
            return
        for item in obj:
            if isinstance(item, list):
                _walk(item, local_id)

    _walk(node)
    return tuple(found)


def extract_turn_animated_gifs_from_rpc(response_text: str, rpc_id: str) -> dict[str, tuple[AnimatedGifArtifact, ...]]:
    """Map turn reply IDs (`r_...`) to animated GIFs found in ``LIST_CONVERSATION_TURNS`` responses."""
    by_rid: dict[str, tuple[AnimatedGifArtifact, ...]] = {}
    for body in extract_rpc_bodies(response_text, rpc_id):
        if not isinstance(body, list) or not body:
            continue
        turns = body[0]
        if not isinstance(turns, list):
            continue
        for conv_turn in turns:
            if not isinstance(conv_turn, list) or len(conv_turn) <= 3:
                continue
            rid = _nested(conv_turn, [0, 1])
            if not isinstance(rid, str) or not rid.startswith("r_"):
                continue
            gifs = extract_animated_gif_artifacts(conv_turn[3])
            if gifs:
                by_rid[rid] = gifs
        if not by_rid and len(body) > 3:
            top_gifs = extract_animated_gif_artifacts(body[3])
            if top_gifs and len(turns) == 1:
                rid = _nested(turns[0], [0, 1])
                if isinstance(rid, str) and rid.startswith("r_"):
                    by_rid[rid] = top_gifs
    return by_rid
