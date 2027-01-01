"""Reply text classifiers for Gemini refusal, generation-error, and tool-unavailable fallbacks."""

from __future__ import annotations

import re

GEMINI_GENERIC_FAILURE_REPLY = (
    "I'm having a hard time fulfilling your request. Can I help you with something else instead?"
)
_GEMINI_GENERATION_FAILURE_REPLIES = frozenset(
    {
        GEMINI_GENERIC_FAILURE_REPLY,
        "I encountered an error doing what you asked. Could you try again?",
        "I seem to be encountering an error. Can I try something else for you?",
        "Sorry, something went wrong. Please try your request again.",
        "我只是一个文本 AI，在这方面没法帮到你。",
        "由于程序代码的局限，我无法提供这方面的帮助。",
    }
)
_REPEATED_GENERATION_FAILURE_RE = re.compile(
    r"\A(?:\s*(?:"
    + "|".join(re.escape(phrase) for phrase in sorted(_GEMINI_GENERATION_FAILURE_REPLIES, key=len, reverse=True))
    + r")\s*)+\Z",
    re.IGNORECASE,
)
_MUSIC_TOOL_UNAVAILABLE = re.compile(
    r"\A(?:I (?:can['’]t|cannot) (?:directly )?(?:generate|render|output|create)"
    r"(?: or (?:output|render|stream))? (?:an? |the )?(?:playable )?(?:audio|music|sound) "
    r"(?:files?|tracks?)(?: directly)?(?: here| right now)?(?:, as| because) "
    r"the (?:music|audio)[ -]generation tool (?:is(?: currently)? unavailable|"
    r"isn['’]t available(?: in this session| to run in this turn)?)\.(?:\s|$)|"
    r"I['’]?m unable to (?:directly )?(?:generate|render|output|create)(?: or (?:output|render|stream))? "
    r"(?:an? |the )?(?:playable )?(?:audio|music|sound) (?:files?|tracks?)(?: directly)?(?: in this (?:interface|session))?"
    r",? because I don['’]t have access to (?:an? )?(?:music|audio)[ -]generation tool[^.]*(?:\.|\s|$)|"
    r"I don['’]t have access to (?:an? )?(?:music|audio)[ -]generation tool"
    r"(?: right now| in this session)?(?:[.,]|\s|$)|"
    r"I don['’]t have (?:a built-in |an active )?music[ -]generation tool"
    r"(?: available(?: right now| in this session)?)?"
    r"(?: to (?:render|output|generate) (?:an? |playable )?(?:audio|sound|music) (?:file|track) directly)?(?:[.,]|\s|$)|"
    r"No (?:audio|music)[ -]generation tool is (?:currently )?(?:active|available)(?: in this session)?"
    r"(?:, so I (?:can['’]t|cannot) (?:render|generate|output) (?:a )?(?:playable )?(?:audio|music) (?:track|file) directly)?(?:[.,]|\s|$))",
    re.IGNORECASE,
)
_MUSIC_SCORE_FALLBACK = re.compile(
    r"\A(?:I can['’]t generate an audio track directly right now, but here is an original,|"
    r"Since direct (?:audio|music) generation isn['’]t available right now\b)(?:\s|,|$)",
    re.IGNORECASE,
)
_MUSIC_CHINESE_SCORE_FALLBACK = re.compile(
    r"\A(?:我已经为你创作了一段舒缓的钢琴纯音乐。\s*"
    r"由于当前系统工具调用受限，暂时无法直接为你生成并导出音频文件，\s*但我为你编写了|"
    r"(?:由于)?(?:目前|当前)(?:系统)?(?:无法直接|暂时无法)(?:为你)?生成(?:并导出)?(?:音频|音乐))",
)
_MUSIC_TEXT_BLUEPRINT = re.compile(
    r"(?:\bSuggested Track Blueprint\b|\bAI Music Generator Prompt\b|"
    r"\bMIDI chord voicings\b|Suno,\s*Udio,\s*or\s*Stable Audio)",
    re.IGNORECASE,
)
_RESEARCH_REFUSAL_REPLIES = frozenset(
    {
        "我是一个语言模型，这超出了我的设计用途。",
        "我没法提供这方面的帮助，因为我只是一个语言模型。",
        "我没法提供帮助。我只是一个语言模型，无法处理和理解这个问题。",
        "我是一个语言模型，在这方面帮不上忙。",
        "我是一个文本 AI，在这方面爱莫能助。",
        "请恕我爱莫能助，我只是一个语言模型，不能理解或回复你的这个问题。",
        "I'm a text-based AI and can't assist with that.",
        "I'm just a language model, so I can't help you with that.",
        "I cannot assist with that as I am only a language model.",
    }
)
_RESEARCH_REFUSAL_PATTERN = re.compile(
    r"\A(?:我只?是一个(?:语言模型|文本\s*AI)|"
    r"我没法提供(?:这方面的)?帮助|"
    r"请恕我爱莫能助|"
    r"I(?:'m| am) (?:just )?a (?:language model|text-based AI)|"
    r"I (?:can['’]t|cannot) assist with that)\b",
    re.IGNORECASE,
)
_IMAGE_TOOL_UNAVAILABLE = re.compile(
    r"\A(?:I don['’]t have an (?:active )?image[- ]generation tool available in this (?:session|interface)|"
    r"I don['’]t have access to an image[- ]generation tool in this (?:session|interface)|"
    r"I cannot generate images directly in this (?:session|interface)|"
    r"I can['’]t generate (?:or output )?images directly (?:right now|in this (?:session|interface)))(?:[\s.,—–:-]|$)",
    re.IGNORECASE,
)
_MEDIA_GENERATION_ERROR = re.compile(
    r"\A(?:I seem to be encountering an error\.|"
    r"I can['’]t make (?:that type of video|videos?\b[^.?!]{0,200})\.)(?:\s|$)",
    re.IGNORECASE,
)
_MARKDOWN_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_ABC_FIELD = re.compile(r"([A-Za-z]):[ \t]*(.*)")
_ABC_HEADERS = {
    "X": re.compile(r"[0-9]+"),
    "M": re.compile(
        r"(?:C\|?|none|(?:[1-9][0-9]*|\([1-9][0-9]*(?:[ \t]*\+[ \t]*[1-9][0-9]*)+\))"
        r"\s*/\s*[1-9][0-9]*)",
        re.IGNORECASE,
    ),
    "L": re.compile(r"[1-9][0-9]*\s*/\s*[1-9][0-9]*"),
    "K": re.compile(
        r"(?:[A-G](?:#|b)?(?:maj(?:or)?|m(?:in(?:or)?)?|dor(?:ian)?|mix(?:olydian)?|"
        r"phr(?:ygian)?|lyd(?:ian)?|loc(?:rian)?|aeo(?:lian)?|ion(?:ian)?)?(?:[ \t].*)?|none|HP)",
        re.IGNORECASE,
    ),
}
_ABC_INLINE_ANNOTATION = re.compile(r'"(?:[^"\\]|\\.)*"|![^!]*!|\+[^+]*\+|\[[A-Za-z]:[^\]]*\]')
_ABC_MUSIC_SYMBOLS = re.compile(r"[A-Ga-gzZxX0-9|:()\[\]{}^_=,/'<>.&+*~\\ \t-]+")
_ABC_NOTE = re.compile(r"[A-Ga-g]")


def is_music_tool_unavailable_reply(text: object) -> bool:
    """Match finite observed NoTool/score-fallback prefixes, never quoted instructions."""
    if not isinstance(text, str):
        return False
    normalized = " ".join(text.split())
    return bool(
        _MUSIC_TOOL_UNAVAILABLE.match(normalized)
        or _MUSIC_SCORE_FALLBACK.match(normalized)
        or _MUSIC_CHINESE_SCORE_FALLBACK.match(normalized)
    )


def is_music_text_blueprint_reply(text: object) -> bool:
    """Recognize text-only DAW/MIDI prompt blueprints returned when music synthesis skipped."""
    if not isinstance(text, str):
        return False
    normalized = " ".join(text.split())
    return bool(_MUSIC_TEXT_BLUEPRINT.search(normalized))


def is_image_tool_unavailable_reply(text: object) -> bool:
    """Match finite observed text-only image-tool-unavailable refusal prefixes."""
    if not isinstance(text, str):
        return False
    normalized = " ".join(text.split())
    return bool(_IMAGE_TOOL_UNAVAILABLE.match(normalized))


def _abc_score_has_notes(lines: list[str]) -> bool:
    headers: set[str] = set()
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("%"):
            continue
        field = _ABC_FIELD.fullmatch(line)
        if "K" in headers and (field is None or field[1] != "X"):
            if field is None:
                notation = _ABC_INLINE_ANNOTATION.sub("", line).partition("%")[0].strip()
                if _ABC_MUSIC_SYMBOLS.fullmatch(notation) and _ABC_NOTE.search(notation):
                    return True
            continue
        if field is None or not headers and field[1] != "X":
            return False
        name, value = field[1], field[2].partition("%")[0].strip()
        if name == "X":
            headers.clear()
        if name in _ABC_HEADERS:
            if not _ABC_HEADERS[name].fullmatch(value) or name == "K" and not {"X", "M", "L"} <= headers:
                return False
            headers.add(name)
    return False


def is_music_notation_reply(text: object) -> bool:
    """Recognize a complete fenced ABC score as text evidence only."""
    if not isinstance(text, str):
        return False
    fence = ""
    score: list[str] | None = None
    for line in text.splitlines():
        boundary = _MARKDOWN_FENCE.fullmatch(line)
        if boundary is not None:
            marker, info = boundary[1], boundary[2].strip()
            if not fence and (marker[0] == "~" or "`" not in info):
                fence = marker
                score = [] if info.lower() == "abc" else None
                continue
            if fence and marker[0] == fence[0] and len(marker) >= len(fence) and not info:
                if score is not None and _abc_score_has_notes(score):
                    return True
                fence, score = "", None
                continue
        if score is not None:
            score.append(line)
    return False


def is_media_generation_error_reply(text: object) -> bool:
    """Recognize the observed generic error sentence at the start of a reply."""
    return isinstance(text, str) and bool(_MEDIA_GENERATION_ERROR.match(" ".join(text.split())))


def is_generation_failure_reply(text: object) -> bool:
    """Recognize the full observed Gemini failure notice (including repeated frames and browser whitespace)."""
    if not isinstance(text, str):
        return False
    normalized = " ".join(text.split())
    if not normalized:
        return False
    return (
        normalized in _GEMINI_GENERATION_FAILURE_REPLIES
        or bool(_REPEATED_GENERATION_FAILURE_RE.match(normalized))
        or is_media_generation_error_reply(text)
    )


def is_research_refusal_reply(text: object) -> bool:
    """Recognize canned LLM refusals when Deep Research or plan generation is rejected."""
    if not isinstance(text, str):
        return False
    normalized = " ".join(text.split())
    return (
        is_generation_failure_reply(normalized)
        or normalized in _RESEARCH_REFUSAL_REPLIES
        or (len(normalized) <= 120 and bool(_RESEARCH_REFUSAL_PATTERN.match(normalized)))
    )
