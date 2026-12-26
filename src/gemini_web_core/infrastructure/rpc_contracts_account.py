"""Account, notebook, task, and feature probe RPC contract registry."""

from __future__ import annotations

from collections.abc import Callable as Callable, Mapping
from types import MappingProxyType
from typing import Any, Literal as Literal

from .rpc_contracts_payloads import (  # noqa: F401
    RPCMode as RPCMode,
    RPCStability as RPCStability,
    PayloadBuilder as PayloadBuilder,
    RawRPCData as RawRPCData,
    RPCContract as RPCContract,
    GraphQLReadContract as GraphQLReadContract,
    GRAPHQL_READ_CONTRACTS as GRAPHQL_READ_CONTRACTS,
    _compact as _compact,
    _fixed as _fixed,
    _conversation_payload as _conversation_payload,
    _rename_chat_payload as _rename_chat_payload,
    _pin_chat_payload as _pin_chat_payload,
    _remy_goals_payload as _remy_goals_payload,
    _native_notebooks_payload as _native_notebooks_payload,
    _notebook_chats_payload as _notebook_chats_payload,
    _move_chat_payload as _move_chat_payload,
    _scheduled_get_payload as _scheduled_get_payload,
    _scheduled_daily_payload as _scheduled_daily_payload,
    _scheduled_delete_payload as _scheduled_delete_payload,
    _music_chat_payload as _music_chat_payload,
    _research_chat_payload as _research_chat_payload,
    _research_chat_plan_payload as _research_chat_plan_payload,
    _task_id_payload as _task_id_payload,
    _task_metadata_update_payload as _task_metadata_update_payload,
    _single_turn_payload as _single_turn_payload,
    _browser_identity as _browser_identity,
    _browser_offer_payload as _browser_offer_payload,
    _browser_ice_payload as _browser_ice_payload,
    _task_page_payload as _task_page_payload,
    _preference_list_payload as _preference_list_payload,
    _preference_update_payload as _preference_update_payload,
    _preference_catalog_payload as _preference_catalog_payload,
    _preference_revoke_payload as _preference_revoke_payload,
    _contract as _contract,
    _remy_proto as _remy_proto,
    _remy_id_payload as _remy_id_payload,
    _remy_encode_timestamp as _remy_encode_timestamp,
    _remy_encode_trigger as _remy_encode_trigger,
    build_remy_schedule_create as build_remy_schedule_create,
    build_remy_schedule_update as build_remy_schedule_update,
    _managed_skill_get_payload as _managed_skill_get_payload,
    _managed_skill_save_payload as _managed_skill_save_payload,
    _managed_skill_enable_payload as _managed_skill_enable_payload,
    _custom_gems_payload as _custom_gems_payload,
    _notebook_admin_create_payload as _notebook_admin_create_payload,
    _notebook_admin_get_payload as _notebook_admin_get_payload,
    _notebook_admin_source_create_payload as _notebook_admin_source_create_payload,
    _notebook_admin_source_url_create_payload as _notebook_admin_source_url_create_payload,
    _notebook_admin_source_file_create_payload as _notebook_admin_source_file_create_payload,
    _notebook_admin_source_delete_payload as _notebook_admin_source_delete_payload,
)

if TYPE_CHECKING:
    pass

RPCMode = Literal["read", "mutation"]
RPCStability = Literal["stable", "preview", "experimental"]
PayloadBuilder = Callable[..., str]


class RawRPCData:
    """Small payload object compatible with ``gemini-webapi`` batch RPCs."""

    def __init__(self, rpcid: str, payload: str, identifier: str = "generic"):
        self.rpcid = rpcid
        self.payload = payload
        self.identifier = identifier

    def serialize(self) -> list[Any]:
        return [self.rpcid, self.payload, None, self.identifier]


@dataclass(frozen=True, slots=True)
class RPCContract:
    """Evidence-backed description of one upstream RPC use."""

    key: str
    surface: str
    name: str
    rpc_id: str
    source_path: str
    mode: RPCMode
    payload_builder: PayloadBuilder
    parser: str
    observed: str
    stability: RPCStability = "experimental"
    verified_dependency: str = "gemini-webapi>=2.0.0"
    verification_strategy: str = "fixture_contract"

    def build_payload(self, **arguments: Any) -> str:
        return self.payload_builder(**arguments)

    def as_probe(self, **arguments: Any) -> dict[str, str]:
        return {
            "surface": self.surface,
            "name": self.name,
            "rpcid": self.rpc_id,
            "payload": self.build_payload(**arguments),
            "source_path": self.source_path,
            "observed": self.observed,
        }


@dataclass(frozen=True, slots=True)
class GraphQLReadContract:
    """A separately observed persisted query, never a synthetic batch RPC."""

    key: str
    endpoint: str
    query_signature: str
    parser: str
    observed: str


GRAPHQL_READ_CONTRACTS: Mapping[str, GraphQLReadContract] = MappingProxyType(
    {
        "notebooklm.picker": GraphQLReadContract(
            key="notebooklm.picker",
            endpoint="https://gemini.google.com/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery",
            query_signature="2//7i/6hNce8+k21vSBk6MXemEMhzGDBdQT11Mb+ykkII=",
            parser="notebooklm_picker",
            observed="2026-11-01 public NotebooksDialogContent query and authenticated metadata read",
        ),
    }
)


def _contract(
    key: str,
    surface: str,
    name: str,
    rpc_id: str,
    source_path: str,
    payload_builder: PayloadBuilder,
    parser: str,
    observed: str,
    *,
    mode: RPCMode = "read",
    stability: RPCStability = "experimental",
    verification_strategy: str = "fixture_contract",
) -> RPCContract:
    return RPCContract(
        key=key,
        surface=surface,
        name=name,
        rpc_id=rpc_id,
        source_path=source_path,
        mode=mode,
        payload_builder=payload_builder,
        parser=parser,
        observed=observed,
        stability=stability,
        verification_strategy=verification_strategy,
    )


def _managed_skill_get_payload(*, skill_id: str) -> str:
    from .managed_skills import get_payload

    return get_payload(skill_id=skill_id)


def _managed_skill_save_payload(*, skill_id: str | None, upload_handle: str, mode: int, enabled: bool) -> str:
    if (
        type(mode) is not int
        or mode not in (2, 3)
        or type(enabled) is not bool
        or not isinstance(upload_handle, str)
        or not upload_handle.strip()
        or len(upload_handle) > 65536
        or (mode == 3 and skill_id is not None)
    ):
        raise ValueError("Invalid native Skill save request.")
    if mode == 2:
        _managed_skill_get_payload(skill_id=skill_id or "")
    return _compact([upload_handle, skill_id, mode, enabled])


def _managed_skill_enable_payload(*, skill_id: str, enabled: bool) -> str:
    _managed_skill_get_payload(skill_id=skill_id)
    if type(enabled) is not bool:
        raise ValueError("Invalid Skill enabled state.")
    return _compact([skill_id, enabled])


def _notebook_admin_create_payload(**arguments: Any) -> str:
    from .notebook_admin import create_payload

    return create_payload(**arguments)


def _notebook_admin_get_payload(**arguments: Any) -> str:
    from .notebook_admin import get_payload

    return get_payload(**arguments)


def _notebook_admin_source_create_payload(**arguments: Any) -> str:
    from .notebook_admin import source_create_payload

    return source_create_payload(**arguments)


def _notebook_admin_source_url_create_payload(**arguments: Any) -> str:
    from .notebook_admin import source_url_create_payload

    return source_url_create_payload(**arguments)


def _notebook_admin_source_file_create_payload(**arguments: Any) -> str:
    from .notebook_admin import source_file_create_payload

    return source_file_create_payload(**arguments)


def _notebook_admin_source_delete_payload(**arguments: Any) -> str:
    from .notebook_admin import source_delete_payload

    return source_delete_payload(**arguments)


_CONTRACT_LIST = [
    _contract(
        "gems.custom_list",
        "gems",
        "custom_list",
        "CNgdBe",
        "/app",
        _custom_gems_payload,
        "custom_gems",
        "gemini-webapi 2.1.1 GemMixin.fetch_gems custom LIST_BOTS request",
    ),
    _contract(
        "notebook_admin.create",
        "notebook_admin",
        "create",
        "oMH3Zd",
        "/app",
        _notebook_admin_create_payload,
        "notebook_admin_created",
        "2026-11-01 public Byd/CreateBot personal Notebook metadata, exact returned project ID",
        mode="mutation",
        verification_strategy="independent_exact_notebook_readback",
    ),
    _contract(
        "notebook_admin.get",
        "notebook_admin",
        "get",
        "HcT8bb",
        "/app",
        _notebook_admin_get_payload,
        "notebook_admin_project",
        "2026-11-01 public GetBot and controlled synthetic project/source-map read",
    ),
    _contract(
        "notebook_admin.delete",
        "notebook_admin",
        "delete_and_conversations",
        "Nwkn9",
        "/app",
        _notebook_admin_get_payload,
        "mutation_ack",
        "2026-11-01 native Notebook UI DeleteBotAndConversations, exact observed project ID",
        mode="mutation",
        verification_strategy="independent_exact_notebook_absence",
    ),
    _contract(
        "notebook_admin.source_create",
        "notebook_admin",
        "add_text_source",
        "ko3zcd",
        "/app",
        _notebook_admin_source_create_payload,
        "mutation_ack",
        "2026-11-01 public CJ.E3/Bsf notebook text source oneof and partner surface [1,3]",
        mode="mutation",
        verification_strategy="independent_exact_source_readback",
    ),
    _contract(
        "notebook_admin.source_create_url",
        "notebook_admin",
        "add_url_source",
        "ko3zcd",
        "/app",
        _notebook_admin_source_url_create_payload,
        "notebook_admin_source_created",
        "2026-11-06 public lbYGFc bYe/OI.e5 URL source oneof field 4 and exact created source name",
        mode="mutation",
        stability="preview",
        verification_strategy="independent_exact_url_source_readback",
    ),
    _contract(
        "notebook_admin.source_create_file",
        "notebook_admin",
        "add_file_source",
        "ko3zcd",
        "/app",
        _notebook_admin_source_file_create_payload,
        "notebook_admin_source_created",
        "2026-10-18 indexed file source; 2026-11-06 public lbYGFc bYe/OI.e5 upload oneof field 5 and assigned name",
        mode="mutation",
        stability="preview",
        verification_strategy="independent_exact_file_source_readback",
    ),
    _contract(
        "notebook_admin.source_delete",
        "notebook_admin",
        "delete_source",
        "AptDmf",
        "/app",
        _notebook_admin_source_delete_payload,
        "mutation_ack",
        "2026-11-01 public native source deletion with exact observed resource key and partner surface [1,3]",
        mode="mutation",
        verification_strategy="independent_exact_source_absence",
    ),
    _contract(
        "managed_skills.list",
        "managed_skills",
        "list",
        "cCSu7",
        "/app",
        _fixed([]),
        "managed_skills_list",
        "2026-11-01 public Web ListManagedSkills request empty and response field 1 Skill rows",
    ),
    _contract(
        "managed_skills.get",
        "managed_skills",
        "get",
        "pvBRnd",
        "/app",
        _managed_skill_get_payload,
        "managed_skills_get",
        "2026-11-01 public Web GetManagedSkill request exact Skill ID field 1",
    ),
    _contract(
        "managed_skills.save",
        "managed_skills",
        "save",
        "SMuXte",
        "/app",
        _managed_skill_save_payload,
        "managed_skills_saved",
        "2026-11-01 lNX4ad SHA256 63560704 editor saves ZIP upload handle with mode 3 create or 2 update",
        mode="mutation",
        verification_strategy="independent_exact_skill_readback",
    ),
    _contract(
        "managed_skills.enable",
        "managed_skills",
        "enable",
        "pdelZc",
        "/app",
        _managed_skill_enable_payload,
        "mutation_ack",
        "2026-11-01 public core lyd sets exact Skill ID and enabled bool",
        mode="mutation",
        verification_strategy="independent_exact_skill_readback",
    ),
    _contract(
        "managed_skills.delete",
        "managed_skills",
        "delete",
        "SL49ud",
        "/app",
        _managed_skill_get_payload,
        "mutation_ack",
        "2026-11-01 public Web DeleteManagedSkill exact Skill ID field 1",
        mode="mutation",
        verification_strategy="independent_complete_skill_list_absence",
    ),
    _contract(
        "preferences.list",
        "preferences",
        "list_permissions",
        "eCfoKd",
        "/app",
        _preference_list_payload,
        "preference_list",
        "2026-11-01 public UcF00e ListPermissions scope wire 2; no pagination guarantee",
    ),
    _contract(
        "preferences.update",
        "preferences",
        "update_permission",
        "UKqEL",
        "/app",
        _preference_update_payload,
        "preference_update",
        "2026-11-01 public UcF00e Vdn and mRNCI MWb preserve native PermissionId",
        mode="mutation",
        verification_strategy="independent_exact_permission_read_back",
    ),
    _contract(
        "preferences.catalog",
        "preferences",
        "permission_action_catalog",
        "uPDUsc",
        "/app",
        _preference_catalog_payload,
        "preference_catalog",
        "2026-11-01 public qT.l0 fresh Web consent metadata; app field18 children and field23 permissions",
    ),
    _contract(
        "preferences.revoke",
        "preferences",
        "revoke_exact_global_permission",
        "kQnpyd",
        "/app",
        _preference_revoke_payload,
        "preference_revoke",
        "2026-11-01 public core ES.Aa RevokePermission: granted ID and wire scope 2; opaque ack only",
        mode="mutation",
        verification_strategy="independent_exact_grant_absence",
    ),
    _contract(
        "tasks.browser_credentials",
        "tasks",
        "browser_ice_credentials",
        "AUWn6c",
        "/app",
        _fixed([]),
        "task_browser_credentials",
        "Public fc09ca111cd6fb79 GetWebRtcCredentials; synthetic RFB connection",
    ),
    _contract(
        "tasks.browser_offer",
        "tasks",
        "browser_sdp_offer",
        "G1wmmd",
        "/app",
        _browser_offer_payload,
        "task_browser_answer",
        "Public SendWebRtcSdpOffer and synthetic data-channel RFB handshake",
        mode="mutation",
        verification_strategy="rfb_handshake",
    ),
    _contract(
        "tasks.browser_ice",
        "tasks",
        "browser_ice_candidates",
        "YjPFC",
        "/app",
        _browser_ice_payload,
        "mutation_ack",
        "Public AddWebRtcIceCandidate and synthetic TCP TURN RFB connection",
        mode="mutation",
        verification_strategy="rfb_handshake",
    ),
    _contract(
        "tasks.schedule_refs",
        "tasks",
        "associated_schedules",
        "mXV10b",
        "/app",
        _task_id_payload,
        "task_schedule_refs",
        "Public GetRemyGoal response field2 related schedules; exact Task-bound cleanup guard",
    ),
    _contract(
        "tasks.progress_turn",
        "tasks",
        "exact_turn_activity",
        "EqPOKe",
        "/app",
        _single_turn_payload,
        "task_progress_turn",
        "Public GetConversationTurn field1 turn; synthetic exact-turn readback",
    ),
    _contract(
        "tasks.progress_latest",
        "tasks",
        "latest_turn_activity",
        "hNvQHb",
        "/app",
        _research_chat_plan_payload,
        "task_progress_turn_list",
        "Public ListConversationTurns and synthetic Task activity field38",
    ),
    _contract(
        "task_schedules.list",
        "task_schedules",
        "list",
        "Ey90Ac",
        "/scheduled",
        _fixed([]),
        "remy_schedule_list",
        "Public ListRemySchedules",
    ),
    _contract(
        "task_schedules.read",
        "task_schedules",
        "read",
        "Mfr55e",
        "/scheduled",
        _remy_id_payload,
        "remy_schedule_reply",
        "Public ReadRemySchedule and synthetic readback",
    ),
    _contract(
        "task_schedules.create",
        "task_schedules",
        "create",
        "mDJkAd",
        "/scheduled",
        build_remy_schedule_create,
        "remy_schedule_reply",
        "Public CreateRemySchedule",
        mode="mutation",
        verification_strategy="read_back",
    ),
    _contract(
        "task_schedules.update",
        "task_schedules",
        "update",
        "xrJXie",
        "/scheduled",
        build_remy_schedule_update,
        "remy_schedule_reply",
        "Public UpdateRemySchedule",
        mode="mutation",
        verification_strategy="read_back",
    ),
    _contract(
        "task_schedules.delete",
        "task_schedules",
        "delete",
        "CK9lTc",
        "/scheduled",
        _remy_id_payload,
        "mutation_ack",
        "Public DeleteRemySchedule",
        mode="mutation",
        verification_strategy="read_back",
    ),
    _contract(
        "web_workflow.turn",
        "workflow",
        "exact_completed_reply",
        "hNvQHb",
        "/app",
        _research_chat_plan_payload,
        "workflow_turn",
        "2026-11-01 observed ReadChat exact RID/candidate and public candidate completion state",
    ),
    _contract(
        "notebooklm.list",
        "notebooklm",
        "notebook_source_picker",
        "NXpLKc",
        "/app",
        _fixed([]),
        "notebooklm_list",
        "2026-11-01 public HwBxOc ListNotebooks schema and controlled Web picker request",
    ),
    _contract(
        "tasks.get",
        "tasks",
        "task_goal_get",
        "mXV10b",
        "/app",
        _task_id_payload,
        "task_goal",
        "2026-11-01 public GetRemyGoal builder and independent synthetic Task read-back",
    ),
    _contract(
        "tasks.list",
        "tasks",
        "task_goal_list",
        "GS7W1",
        "/app",
        _task_page_payload,
        "task_goal_page",
        "Public ListRemyGoals metadata and authenticated 2026-11-06 empty final cursor",
    ),
    _contract(
        "tasks.update_metadata",
        "tasks",
        "task_goal_update_metadata",
        "Dxg8ke",
        "/app",
        _task_metadata_update_payload,
        "task_goal_update",
        "2026-11-06 public Web UpdateRemyGoal: goal fields 2/14/20, one description or pinned field mask",
        mode="mutation",
        verification_strategy="independent_exact_task_metadata_read_back",
    ),
    _contract(
        "tasks.delete",
        "tasks",
        "task_goal_delete",
        "w4yNDb",
        "/app",
        _task_id_payload,
        "mutation_ack",
        "2026-11-01 public DeleteRemyGoal builder; fresh GetRemyGoal required for verification",
        mode="mutation",
        verification_strategy="read_back_exact_task_absence",
    ),
    _contract(
        "research.chat_progress",
        "research",
        "research_chat_progress",
        "hNvQHb",
        "/app",
        _research_chat_payload,
        "research_chat_progress",
        "2026-10-31 synthetic research chat readback and gemini-webapi research document parser",
        stability="experimental",
    ),
    _contract(
        "research.chat_plan",
        "research",
        "research_chat_plan",
        "hNvQHb",
        "/app",
        _research_chat_plan_payload,
        "research_chat_plan",
        "2026-10-31 research plan from selected completed model turn in chat readback",
        stability="experimental",
    ),
    _contract(
        "media.music_chat",
        "media",
        "music_chat_readback",
        "hNvQHb",
        "/app",
        _music_chat_payload,
        "music_chat",
        "2026-09-26 gemini-webapi READ_CHAT response and maintainer music recovery",
        stability="preview",
    ),
    _contract(
        "history.recent",
        "remy",
        "conversation_history_recent",
        "MaZiqc",
        "/app",
        _fixed([13, None, [False, None, True]]),
        "conversation_page",
        "2026-07-04 Pro UI / Conversation history recent bucket",
        stability="preview",
    ),
    _contract(
        "history.pinned",
        "history",
        "conversation_history_pinned",
        "MaZiqc",
        "/app",
        _fixed([13, None, [True, None, True]]),
        "conversation_page",
        "2026-07-04 Pro UI / Conversation history pinned bucket",
        stability="preview",
    ),
    _contract(
        "history.page",
        "history",
        "conversation_history_page",
        "MaZiqc",
        "/app",
        _conversation_payload,
        "conversation_page",
        "2026-07-04 Pro UI / paginated conversation metadata",
        stability="preview",
    ),
    _contract(
        "history.metadata_page",
        "history",
        "chat_control_metadata_page",
        "MaZiqc",
        "/app",
        _conversation_payload,
        "chat_metadata_page",
        "2026-11-01 public ListConversations metadata; preserve unknown title and pin fields",
        stability="preview",
    ),
    _contract(
        "history.exact",
        "history",
        "conversation_presence",
        "hNvQHb",
        "/app",
        _research_chat_plan_payload,
        "conversation_presence",
        "2026-11-06 authenticated ListConversationTurns exact identity and bodyless NOT_FOUND read-back",
    ),
    _contract(
        "history.rename",
        "history",
        "rename_chat",
        "MUAZcd",
        "/app",
        _rename_chat_payload,
        "conversation_update",
        "2026-11-01 public UpdateConversation builder: title field mask, conversation fields 1/2",
        mode="mutation",
        stability="preview",
        verification_strategy="fresh_chat_metadata_readback",
    ),
    _contract(
        "history.pin",
        "history",
        "set_chat_pinned",
        "MUAZcd",
        "/app",
        _pin_chat_payload,
        "conversation_update",
        "2026-11-01 public UpdateConversation builder: pinned field mask, conversation fields 1/3",
        mode="mutation",
        stability="preview",
        verification_strategy="fresh_chat_metadata_readback",
    ),
    _contract(
        "history.remy_goals",
        "history",
        "remy_goals",
        "GS7W1",
        "/app",
        _remy_goals_payload,
        "remy_goals_page",
        "2026-07-04 Pro UI / Remy goals with conversation references",
    ),
    _contract(
        "library.index",
        "library",
        "library_index",
        "sJBwce",
        "/app/library",
        _fixed([[1, 2]]),
        "opaque",
        "2026-06-18 Pro UI / Library",
    ),
    _contract(
        "library.assets",
        "library",
        "library_assets",
        "VxUbXb",
        "/app/library",
        _fixed([]),
        "opaque",
        "2026-06-18 Pro UI / Library",
    ),
    _contract(
        "library.locale_capabilities",
        "library",
        "library_locale_capabilities",
        "cYRIkd",
        "/app/library",
        _fixed(["zh-CN"]),
        "library_capabilities",
        "2026-06-18 Pro UI / Library",
    ),
    _contract(
        "notebooks.list",
        "notebooks",
        "native_notebooks_list",
        "CNgdBe",
        "/notebooks/view",
        _native_notebooks_payload,
        "notebook_list",
        "2026-07-04 Pro UI / Native Gemini Notebooks",
        stability="preview",
    ),
    _contract(
        "notebooks.chats",
        "notebooks",
        "native_notebook_chats",
        "MaZiqc",
        "/notebook/{notebook_slug}",
        _notebook_chats_payload,
        "notebook_conversation_page",
        "2026-07-04 Native Notebook recent chats; 2026-11-06 verified empty project page",
        stability="preview",
    ),
    _contract(
        "notebooks.move_chat",
        "notebooks",
        "move_chat_to_notebook",
        "MUAZcd",
        "/app",
        _move_chat_payload,
        "notebook_move",
        "2026-07-04 Pro UI / UpdateConversation notebook assignment",
        mode="mutation",
        stability="preview",
        verification_strategy="read_back_notebook_chats",
    ),
    _contract(
        "sharing.public_links",
        "sharing",
        "public_links_index",
        "K4WWud",
        "/app/sharing",
        _fixed([[1], ["zh-CN"]]),
        "public_links",
        "2026-06-18 Pro UI / Your public links",
    ),
    _contract(
        "sharing.state",
        "sharing",
        "sharing_state",
        "GPRiHf",
        "/app/sharing",
        _fixed([]),
        "opaque",
        "2026-06-18 Pro UI / Your public links",
    ),
    _contract(
        "sharing.preferences",
        "sharing",
        "sharing_preferences",
        "maGuAc",
        "/app/sharing",
        _fixed([1]),
        "opaque",
        "2026-06-18 Pro UI / Your public links",
    ),
    _contract(
        "usage.quota",
        "usage",
        "usage_quota",
        "qpEbW",
        "/app/usage",
        _fixed([[[1, 11], [2, 11], [6, 11]]]),
        "usage_entries",
        "2026-06-18 Pro UI / Usage limits",
    ),
    _contract(
        "usage.model_state",
        "usage",
        "usage_model_state",
        "qpEbW",
        "/app/usage",
        _fixed([[[1, 4], [6, 6], [1, 15]]]),
        "usage_entries",
        "2026-06-18 Pro UI / Usage limits",
    ),
    _contract(
        "personalization.state",
        "personalization",
        "personalization_state",
        "GPRiHf",
        "/app/personalization-settings",
        _fixed([]),
        "opaque",
        "2026-06-18 Pro UI / Personalization settings",
    ),
    _contract(
        "personalization.preferences",
        "personalization",
        "personalization_preferences",
        "maGuAc",
        "/app/personalization-settings",
        _fixed([1]),
        "opaque",
        "2026-06-18 Pro UI / Personalization settings",
    ),
    _contract(
        "personalization.labels",
        "personalization",
        "personalization_labels",
        "Te6DCf",
        "/app/personalization-settings",
        _fixed([["zh-CN"], [1]]),
        "opaque",
        "2026-06-18 Pro UI / Personalization settings",
    ),
    _contract(
        "import.memory_state",
        "import",
        "memory_import_state",
        "Te6DCf",
        "/app/import",
        _fixed([["zh-CN"], [1]]),
        "opaque",
        "2026-06-18 Pro UI / Memory import",
    ),
    _contract(
        "scheduled.registry",
        "scheduled",
        "scheduled_actions_registry",
        "XPSWpd",
        "/scheduled",
        _fixed([]),
        "scheduled_registry",
        "2026-06-19 Pro UI / Scheduled actions registry",
        stability="preview",
    ),
    _contract(
        "scheduled.state",
        "scheduled",
        "scheduled_actions_state",
        "otAQ7b",
        "/scheduled",
        _fixed([]),
        "opaque",
        "2026-06-18 Pro UI / Scheduled actions",
    ),
    _contract(
        "scheduled.active",
        "scheduled",
        "scheduled_actions_active",
        "MaZiqc",
        "/scheduled",
        _fixed([13, None, [1, None, 1]]),
        "opaque",
        "2026-06-18 Pro UI / Scheduled actions",
    ),
    _contract(
        "scheduled.inactive",
        "scheduled",
        "scheduled_actions_inactive",
        "MaZiqc",
        "/scheduled",
        _fixed([13, None, [0, None, 1]]),
        "opaque",
        "2026-06-18 Pro UI / Scheduled actions",
    ),
    _contract(
        "scheduled.get",
        "scheduled",
        "scheduled_action_get",
        "kwDCne",
        "/scheduled",
        _scheduled_get_payload,
        "scheduled_get",
        "2026-06-20 Pro UI / Scheduled action get-by-id",
        stability="preview",
    ),
    _contract(
        "scheduled.create_daily",
        "scheduled",
        "scheduled_action_create_daily",
        "Jba3ib",
        "/scheduled",
        _scheduled_daily_payload,
        "scheduled_create",
        "2026-06-20 Pro UI / Scheduled action daily create",
        mode="mutation",
        stability="preview",
        verification_strategy="read_back_registry_and_get_by_id",
    ),
    _contract(
        "scheduled.delete",
        "scheduled",
        "scheduled_action_delete",
        "Q4Gw3c",
        "/scheduled",
        _scheduled_delete_payload,
        "mutation_ack",
        "2026-06-20 Pro UI / Scheduled action delete",
        mode="mutation",
        stability="preview",
        verification_strategy="read_back_registry_and_get_by_id",
    ),
    _contract(
        "tool_modes.status",
        "tool_modes",
        "tool_mode_status",
        "MyzX6c",
        "/app",
        _fixed([]),
        "tool_modes",
        "2026-06-19 Pro UI / Canvas and Guided Learning tool mode toggles",
    ),
]



RPC_CONTRACTS: Mapping[str, RPCContract] = MappingProxyType({contract.key: contract for contract in _CONTRACT_LIST})

# These are the read-only probes exposed by the existing account/capability
# tools.  Mutation and parameterized contracts stay registry-only.
WEB_FEATURE_PROBE_KEYS = (
    "history.recent",
    "history.pinned",
    "history.remy_goals",
    "library.index",
    "library.assets",
    "library.locale_capabilities",
    "notebooks.list",
    "sharing.public_links",
    "sharing.state",
    "sharing.preferences",
    "usage.quota",
    "usage.model_state",
    "personalization.state",
    "personalization.preferences",
    "personalization.labels",
    "import.memory_state",
    "scheduled.registry",
    "scheduled.state",
    "scheduled.active",
    "scheduled.inactive",
    "tool_modes.status",
)
WEB_FEATURE_PROBE_CONTRACTS: tuple[RPCContract, ...] = tuple(RPC_CONTRACTS[key] for key in WEB_FEATURE_PROBE_KEYS)
WEB_FEATURE_PROBES: tuple[dict[str, str], ...] = tuple(contract.as_probe() for contract in WEB_FEATURE_PROBE_CONTRACTS)


def get_contract(key: str) -> RPCContract:
    try:
        return RPC_CONTRACTS[key]
    except KeyError as exc:
        raise KeyError(f"Unknown Gemini Web RPC contract: {key}") from exc


def get_probe(surface: str, name: str) -> dict[str, str]:
    for probe in WEB_FEATURE_PROBES:
        if probe["surface"] == surface and probe["name"] == name:
            return dict(probe)
    raise KeyError(f"Unknown Gemini Web probe: {surface}.{name}")


async def execute_contract(
    client: Any,
    contract_key: str,
    *,
    source_path: str | None = None,
    retry_count: int | None = None,
    **payload_arguments: Any,
) -> Any:
    contract = get_contract(contract_key)
    resolved_path = source_path or contract.source_path
    options: dict[str, Any] = {"source_path": resolved_path, "close_on_error": False}
    if retry_count is not None:
        options["current_retry"] = retry_count
    return await client._batch_execute(
        [RawRPCData(contract.rpc_id, contract.build_payload(**payload_arguments))],
        **options,
    )
