"""
Gemini 常量配置
"""

from enum import Enum
import re
from typing import TypedDict

from .reply_classifiers import (  # noqa: F401
    GEMINI_GENERIC_FAILURE_REPLY as GEMINI_GENERIC_FAILURE_REPLY,
    _ABC_FIELD as _ABC_FIELD,
    _ABC_HEADERS as _ABC_HEADERS,
    _ABC_INLINE_ANNOTATION as _ABC_INLINE_ANNOTATION,
    _ABC_MUSIC_SYMBOLS as _ABC_MUSIC_SYMBOLS,
    _ABC_NOTE as _ABC_NOTE,
    _GEMINI_GENERATION_FAILURE_REPLIES as _GEMINI_GENERATION_FAILURE_REPLIES,
    _IMAGE_TOOL_UNAVAILABLE as _IMAGE_TOOL_UNAVAILABLE,
    _MARKDOWN_FENCE as _MARKDOWN_FENCE,
    _MEDIA_GENERATION_ERROR as _MEDIA_GENERATION_ERROR,
    _MUSIC_CHINESE_SCORE_FALLBACK as _MUSIC_CHINESE_SCORE_FALLBACK,
    _MUSIC_SCORE_FALLBACK as _MUSIC_SCORE_FALLBACK,
    _MUSIC_TEXT_BLUEPRINT as _MUSIC_TEXT_BLUEPRINT,
    _MUSIC_TOOL_UNAVAILABLE as _MUSIC_TOOL_UNAVAILABLE,
    _REPEATED_GENERATION_FAILURE_RE as _REPEATED_GENERATION_FAILURE_RE,
    _RESEARCH_REFUSAL_PATTERN as _RESEARCH_REFUSAL_PATTERN,
    _RESEARCH_REFUSAL_REPLIES as _RESEARCH_REFUSAL_REPLIES,
    _abc_score_has_notes as _abc_score_has_notes,
    is_generation_failure_reply as is_generation_failure_reply,
    is_image_tool_unavailable_reply as is_image_tool_unavailable_reply,
    is_media_generation_error_reply as is_media_generation_error_reply,
    is_music_notation_reply as is_music_notation_reply,
    is_music_text_blueprint_reply as is_music_text_blueprint_reply,
    is_music_tool_unavailable_reply as is_music_tool_unavailable_reply,
    is_research_refusal_reply as is_research_refusal_reply,
)


class RPC(str, Enum):
    """Gemini Web RPC identifiers used by compatible tooling."""

    GENERATE = "GenerateContent"
    STREAM_GENERATE = "StreamGenerateContent"
    LIST_CHATS = "ListChats"
    FETCH_GEMS = "FetchGems"
    BATCH_DELETE_CONVERSATIONS = "BU8M4c"
    ABORT_GENERATION = "NkpXw"
    CREATE_BOT = "oMH3Zd"
    SEARCH_CONVERSATIONS = "qNCTkf"
    LIST_REGISTERED_DEVICES = "jhFLFf"
    LIST_CONTROLLING_DEVICES = "mQBswd"
    GET_STORAGE_QUOTA = "yrsZZd"
    LIST_ARTIFACT_VERSIONS = "VNbbrc"
    GET_ARTIFACT_VERSION = "vCj0tc"
    LIST_CUSTOM_MCP_SERVERS = "SFvMZb"


ENDPOINTS = {
    "base": "https://gemini.google.com",
    "batchexecute": "https://gemini.google.com/_/BardChatUi/data/batchexecute",
}

DEFAULT_CHAT_RETENTION_SECONDS = 0
DEFAULT_SESSION_MAX_AGE_SECONDS = 1800

OMNI_VIDEO_MODEL = "gemini-omni-1.2-flash"
OMNI_VIDEO_API_BACKEND = "Gemini API (Omni 1.2 Flash)"
DEPRECATED_MODEL_MIGRATIONS: dict[str, str] = {
    "argon": "carbon",
    "4 argon": "carbon",
    "gemini-argon": "gemini-4-carbon",
    "gemini-4-argon": "gemini-4-carbon",
    "hydrogen": "helium",
    "4 hydrogen": "helium",
    "gemini-hydrogen": "gemini-4-helium",
    "gemini-4-hydrogen": "gemini-4-helium",
    "氢": "helium",
    "gemini-氢": "gemini-4-helium",
}
NATIVE_MEDIA_BROWSER_BACKEND = "Gemini Web native browser"


class ModelConfig(TypedDict):
    name: str
    hex_id: str
    capacity_tail: int
    advanced_only: bool
    thinking_mode_id: int


MODEL_CONFIG: dict[str, ModelConfig] = {
    "flash-lite": {
        "name": "Flash-Lite",
        "hex_id": "8c46e95b1a07cecc",
        "capacity_tail": 1,
        "advanced_only": False,
        "thinking_mode_id": 6,
    },
    "lite": {
        "name": "Flash-Lite",
        "hex_id": "8c46e95b1a07cecc",
        "capacity_tail": 1,
        "advanced_only": False,
        "thinking_mode_id": 6,
    },
    "fast": {
        "name": "gemini-3-flash",
        "hex_id": "fbb127bbb056c959",
        "capacity_tail": 1,
        "advanced_only": False,
        "thinking_mode_id": 1,
    },
    "flash": {
        "name": "gemini-3-flash",
        "hex_id": "fbb127bbb056c959",
        "capacity_tail": 1,
        "advanced_only": False,
        "thinking_mode_id": 1,
    },
    "thinking": {
        "name": "gemini-3-flash-thinking",
        "hex_id": "5bf011840784117a",
        "capacity_tail": 1,
        "advanced_only": False,
        "thinking_mode_id": 1,
    },
    "pro": {
        "name": "gemini-3-pro",
        "hex_id": "9d8ca3786ebdfbea",
        "capacity_tail": 1,
        "advanced_only": True,
        "thinking_mode_id": 3,
    },
}

THINKING_LEVEL_IDS = {
    "low": 1,
    "medium": 4,
    "high": 2,
    "低": 1,
    "中": 4,
    "高": 2,
    "standard": 1,
    "extended": 2,
    "标准": 1,
    "扩展": 2,
}

THINKING_MODE_IDS = {
    "3.5 flash-lite": 6,
    "3.1 flash-lite": 6,
    "flash-lite": 6,
    "gemini-flash-lite": 6,
    "lite": 6,
    "8c46e95b1a07cecc": 6,
    "3.5 flash": 1,
    "3.8 flash": 1,
    "flash": 1,
    "fast": 1,
    "thinking": 1,
    "gemini-3-flash": 1,
    "gemini-flash": 1,
    "gemini-3-flash-thinking": 1,
    "fbb127bbb056c959": 1,
    "56fdd199312815e2": 1,
    "5bf011840784117a": 1,
    "e051ce1aa80aa576": 1,
    "3.1 pro": 3,
    "pro": 3,
    "gemini-3-pro": 3,
    "gemini-pro": 3,
    "9d8ca3786ebdfbea": 3,
    "e6fa609c3fa255c0": 3,
    "hydrogen": 1,
    "4 hydrogen": 1,
    "gemini-hydrogen": 1,
    "gemini-4-hydrogen": 1,
    "氢": 1,
    "gemini-氢": 1,
    "helium": 1,
    "4 helium": 1,
    "gemini-helium": 1,
    "gemini-4-helium": 1,
    "氦": 1,
    "gemini-氦": 1,
    "neon": 3,
    "4 neon": 3,
    "gemini-neon": 3,
    "797f3d0293f288ad": 3,
    "carbon": 8,
    "4 carbon": 8,
    "gemini-carbon": 8,
    "gemini-4-carbon": 8,
    "95a4c0abcba24364": 8,
    "auto": 6,
    "自动": 6,
    "gemini-auto": 6,
    "gemini-4-auto": 6,
    "gemini-自动": 6,
    "1d44b34bcaa1c04d": 6,
}


class LearningModeConfig(TypedDict, total=False):
    alias_for: str
    id: int
    x9b_field: str
    x9b_value: int
    prompt_prefix: str


LEARNING_MODE_CONFIG: dict[str, LearningModeConfig] = {
    "guided_learning": {
        "id": 11,
        "x9b_field": "LYd",
        "x9b_value": 2,
        "prompt_prefix": "",
    },
    "guided": {
        "alias_for": "guided_learning",
    },
    "canvas": {
        "id": 8,
        "x9b_field": "QLd",
        "x9b_value": 2,
        "prompt_prefix": "",
    },
    "interactive_quiz": {
        "id": 18,
        "x9b_field": "h5d",
        "x9b_value": 1,
        "prompt_prefix": "生成一份关于以下内容的互动式测验： ",
    },
    "quiz": {
        "alias_for": "interactive_quiz",
    },
    "flashcards": {
        "id": 19,
        "x9b_field": "h5d",
        "x9b_value": 2,
        "prompt_prefix": "为以下内容生成互动式抽认卡： ",
    },
    "practice_test": {
        "id": 20,
        "x9b_field": "h5d",
        "x9b_value": 3,
        "prompt_prefix": "创建模拟测试，考察主题是",
    },
    "study_guide": {
        "id": 21,
        "x9b_field": "h5d",
        "x9b_value": 4,
        "prompt_prefix": "帮我准备 ",
    },
    "exam_prep": {
        "alias_for": "study_guide",
    },
}


GEMINI_4_MODEL_NAMES = {
    "argon": "gemini-argon",
    "carbon": "gemini-carbon",
    "helium": "gemini-4-helium",
    "hydrogen": "gemini-4-helium",
    "neon": "gemini-neon",
}


def gemini_4_model_family(label: str) -> str | None:
    """Identify exact family names without guessing opaque model selectors."""
    normalized = re.sub(r"[\s_-]+", "-", label.strip().lower())
    if normalized in {"氦", "gemini-氦", "氢", "gemini-氢"}:
        return "helium"
    match = re.fullmatch(r"(?:gemini-)?(?:4-)?(argon|carbon|helium|hydrogen|neon)", normalized)
    if not match:
        return None
    family = match.group(1)
    return "helium" if family == "hydrogen" else family


def is_auto_model_name(label: str) -> bool:
    """Recognize Auto labels returned by English or Chinese Web catalogs."""
    normalized = re.sub(r"[\s_-]+", "-", label.strip().lower())
    return normalized in {
        "auto",
        "automatic",
        "自动",
        "gemini-auto",
        "gemini-4-auto",
        "gemini-automatic",
        "gemini-自动",
    }


def resolve_model_name(model: str | None) -> str:
    """Resolve MCP aliases while keeping runtime Gemini model names intact."""
    if model is None:
        return ""
    family = gemini_4_model_family(model)
    if family:
        return GEMINI_4_MODEL_NAMES[family]
    if is_auto_model_name(model):
        return "auto"
    current_web_names = {
        "3.5 flash-lite": "flash-lite",
        "3.8 flash": "flash",
        "3.1 pro": "pro",
    }
    alias = current_web_names.get(model.strip().lower(), model)
    config = MODEL_CONFIG.get(alias)
    return config["name"] if config else model


def normalize_model_alias(model: str | None) -> str:
    """Normalize incoming aliases to a stable MCP-facing model key."""
    if not model:
        return "flash"

    alias = model.strip().lower()
    if alias in {"3.1 flash-lite", "3.5 flash-lite", "flash-lite", "lite"}:
        return "flash-lite"
    if alias in {"3.5 flash", "3.8 flash", "flash", "fast"}:
        return "flash"
    if alias in {"3.1 pro", "pro"}:
        return "pro"
    family = gemini_4_model_family(alias)
    if family:
        return family
    if is_auto_model_name(alias):
        return "auto"
    if alias in {"thinking", "gemini-3-flash-thinking"}:
        return "thinking"
    return alias


def resolve_media_request(
    model: str | None,
    media_type: str,
    thinking_level: str | None = None,
) -> dict[str, str]:
    """Resolve Web selectors without asserting the hidden generator version."""
    omitted = model is None or not model.strip()
    alias = "helium" if omitted else normalize_model_alias(model)

    if media_type == "video" and alias == OMNI_VIDEO_MODEL:
        return {
            "requested_alias": alias,
            "effective_alias": alias,
            "request_model": OMNI_VIDEO_MODEL,
            "backend_label": OMNI_VIDEO_API_BACKEND,
            "note": "Explicit Gemini API video generation with GEMINI_API_KEY.",
        }

    if media_type == "image":
        return {
            "requested_alias": alias,
            "effective_alias": alias,
            "request_model": resolve_model_name(alias),
            "backend_label": "Gemini Web image mode",
            "note": (
                "使用网页图片生成入口；聊天模型选择器与图片生成后端分别记录，"
                "仅在上游返回可验证的模型版本时报告实际后端。"
            ),
        }

    if media_type == "music":
        return {
            "requested_alias": alias,
            "effective_alias": alias,
            "request_model": resolve_model_name(alias),
            "backend_label": "Gemini Web music mode",
            "note": (
                "使用网页音乐生成入口；聊天模型和 thinking_level 不代表音乐模型版本。"
                "仅在上游返回可验证的模型版本时报告实际后端。"
            ),
        }

    if media_type == "video":
        return {
            "requested_alias": alias,
            "effective_alias": alias,
            "request_model": resolve_model_name(alias),
            "backend_label": "Gemini Web video mode",
            "note": "使用已观测的视频专用请求模式；仅在实际视频文件及视频轨道验证通过后报告完成。",
        }

    return {
        "requested_alias": alias,
        "effective_alias": alias,
        "request_model": resolve_model_name(alias),
        "backend_label": "Gemini Web default",
        "note": "",
    }


def describe_model_name(model: str) -> str:
    """Return a stable model label for session/status output."""
    resolved = resolve_model_name(model)
    return resolved or "unspecified"


def resolve_thinking_mode_id(model: object) -> int | None:
    """Resolve the current Web UI thinking-level mode bucket for a model."""
    if isinstance(model, str):
        keys = [model, resolve_model_name(model)]
    else:
        keys = [
            getattr(model, "model_id", ""),
            getattr(model, "model_name", ""),
            getattr(model, "display_name", ""),
        ]

    for key in keys:
        if isinstance(key, str):
            mode_id = THINKING_MODE_IDS.get(key.strip().lower())
            if mode_id:
                return mode_id
    return None


def resolve_thinking_level_id(thinking_level: str | None) -> int | None:
    """Resolve low/medium/high and compatible standard/extended Web selectors."""
    if thinking_level is None:
        return None
    return THINKING_LEVEL_IDS.get(thinking_level.strip().lower())


def resolve_learning_mode_config(learning_mode: str | None) -> dict[str, object] | None:
    """Resolve Gemini Web guided-learning companion modes observed in the UI."""
    if not learning_mode:
        return None

    key = learning_mode.strip().lower().replace("-", "_")
    config = LEARNING_MODE_CONFIG.get(key)
    if not config:
        return None
    alias = config.get("alias_for")
    if isinstance(alias, str):
        config = LEARNING_MODE_CONFIG[alias]
    return dict(config)


def supported_learning_modes() -> str:
    """Return user-facing learning mode names."""
    return "guided_learning/guided, canvas, interactive_quiz/quiz, flashcards, practice_test, study_guide/exam_prep"
