"""
远程聊天清理管理器 - 负责远端 Gemini chat 的自动删除调度和执行
"""

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from pathlib import Path

from .constants import DEFAULT_CHAT_RETENTION_SECONDS
from .infrastructure.cleanup_store import CleanupStore
from .infrastructure.account_identity import account_matches, current_account_key

if TYPE_CHECKING:
    from .infrastructure.operation_store import OperationStore
from .domain import (
    CleanupObservation,
    CleanupState,
    is_valid_remote_chat_id,
    new_diagnostic_id,
)
from .utils import extract_remote_chat_id

logger = logging.getLogger(__name__)
_TASK_DELETE_READBACK_DELAYS: tuple[float, ...] = (0.5, 1.0, 1.5)


def default_account_key() -> str | None:
    return current_account_key()


def default_cleanup_guard(cid: str, *, account_key: str | None = None) -> bool:
    """Protected long operations must keep their remote chat until released."""
    from .infrastructure.operation_store import OperationStore
    from .session_manager import session_cleanup_protected

    return session_cleanup_protected(cid, account_key=account_key) or OperationStore().is_cleanup_protected(cid)


@dataclass
class CleanupTask:
    """清理任务数据结构"""

    delete_at: float
    source: str = ""
    attempts: int = 0
    last_diagnostic_id: str | None = None


class RemoteChatCleanupManager:
    """远程聊天清理管理器 - 线程安全的清理任务调度"""

    def __init__(
        self,
        default_retention_seconds: int = DEFAULT_CHAT_RETENTION_SECONDS,
        client_provider: Callable[[], Any] | None = None,
        retention_provider: Callable[[], int] | None = None,
        store_path: Path | str | None = None,
        account_key_provider: Callable[[], str | None] | None = None,
        cleanup_guard: Callable[[str], bool] | None = None,
    ):
        self._pending_cleanup: dict[str, CleanupTask] = {}
        self._cleanup_observations: dict[str, CleanupObservation] = {}
        self._completed_cleanup: dict[str, CleanupObservation] = {}
        self._inflight_cleanup: dict[tuple[Any, ...], asyncio.Task[CleanupObservation]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._scheduled_timers: dict[tuple[str | None, str], tuple[int, asyncio.Task[Any]]] = {}
        self._timer_generation = 0
        self._recent_rate_limit_keys: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()
        self._default_retention = default_retention_seconds
        self._client_provider = client_provider
        self._retention_provider = retention_provider
        self._store = CleanupStore(store_path)
        self._operation_store: OperationStore | None = None
        self._operation_store_path: Path | None = None
        self._account_key_provider = account_key_provider or default_account_key
        self._cleanup_guard = cleanup_guard or (
            lambda cid: default_cleanup_guard(
                cid,
                account_key=self._account_key_provider(),
            )
        )
        self._active_account: str | None = None

    def _get_operation_store(self) -> "OperationStore":
        from .infrastructure.operation_store import OperationStore
        from .infrastructure.operation_schema import default_operation_db_path

        path = default_operation_db_path()
        if self._operation_store is None or self._operation_store_path != path:
            self._operation_store = OperationStore(path)
            self._operation_store_path = path
        return self._operation_store

    def _cancel_scheduled_timers_locked(self) -> None:
        for _gen, timer in self._scheduled_timers.values():
            if not timer.done():
                timer.cancel()
        self._scheduled_timers.clear()

    def _account(self) -> str | None:
        account = self._account_key_provider()
        with self._lock:
            if account is None or not account_matches(account, self._active_account):
                self._pending_cleanup.clear()
                self._cleanup_observations.clear()
                self._completed_cleanup.clear()
                self._inflight_cleanup.clear()
                self._cancel_scheduled_timers_locked()
                self._active_account = account
        return account

    def record_explicit_verified_absence(self, cid: str, *, expected_account: str | None = None) -> None:
        """Record an explicit deletion only for a previously owned queue entry."""
        account = self._account()
        if not account or (expected_account is not None and not account_matches(expected_account, account)):
            return
        if not self._store.record_explicit_verified_absence(account, cid):
            return
        observation = CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=cid)
        with self._lock:
            if account_matches(self._account_key_provider(), account):
                self._pending_cleanup.pop(cid, None)
                self._cleanup_observations[cid] = observation
                self._completed_cleanup[cid] = observation

    def schedule_cleanup_from_response(
        self,
        response: Any,
        retain_chat: bool = False,
        delete_after_seconds: int | None = None,
        source: str = "",
    ) -> str | None:
        """登记 response 产生的远端 chat，默认稍后自动删除。"""
        cid = extract_remote_chat_id(response)
        if cid:
            self.schedule_cleanup(
                cid,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source=source,
            )
        return cid

    def schedule_cleanup_result_from_response(
        self,
        response: Any,
        retain_chat: bool = False,
        delete_after_seconds: int | None = None,
        source: str = "",
    ) -> CleanupObservation:
        """Schedule from a response and return the observable policy result."""
        cid = extract_remote_chat_id(response)
        return self.schedule_cleanup_result(
            cid,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=source,
        )

    def schedule_cleanup(
        self,
        cid: str | None,
        retain_chat: bool = False,
        delete_after_seconds: int | None = None,
        source: str = "",
    ) -> None:
        """登记远端 Gemini chat 的自动删除任务。"""
        self.schedule_cleanup_result(
            cid,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=source,
        )

    def schedule_cleanup_result(
        self,
        cid: str | None,
        retain_chat: bool = False,
        delete_after_seconds: int | None = None,
        source: str = "",
        dispatch: bool = True,
        reschedule_pending: bool = False,
        _owner_account: str | None = None,
    ) -> CleanupObservation:
        """Register one idempotent cleanup decision and expose its state."""
        if cid is None:
            return CleanupObservation(source=source)
        if not is_valid_remote_chat_id(cid):
            return CleanupObservation(
                state=CleanupState.INVALID_ID,
                source=source,
            )

        active_account = self._account()
        account = _owner_account or active_account
        if account_matches(account, active_account):
            account = active_account
        if not account:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)

        delete_at = 0.0
        if not retain_chat:
            if delete_after_seconds is None and self._retention_provider is not None:
                delete_after_seconds = self._retention_provider()
            ttl = self._default_retention if delete_after_seconds is None else max(0, delete_after_seconds)
            delete_at = time.time() + ttl

        self._store.schedule(
            account,
            cid,
            delete_at,
            source,
            retain=retain_chat,
            override_retained=not retain_chat,
            reschedule_pending=reschedule_pending,
        )
        record = self._store.get(account, cid)
        if record and record["state"] == "completed":
            return CleanupObservation(state=CleanupState.ALREADY_COMPLETED, upstream_chat_id=cid, idempotent=True)
        if not account_matches(account, active_account):
            # A late frame still belongs to the account that started its
            # request. Persist metadata for that account without touching the
            # newly active account's caches or dispatching a delete with it.
            state = CleanupState.RETAINED if record and record["state"] == "retained" else CleanupState.PENDING
            return CleanupObservation(
                state=state, upstream_chat_id=cid, source=source, delete_at=record["delete_at"] if record else delete_at
            )
        if retain_chat and record and record["state"] == "pending":
            # Another worker has already claimed deletion; an in-flight remote
            # request cannot safely be represented as a retained conversation.
            return CleanupObservation(
                state=CleanupState.FAILED,
                upstream_chat_id=cid,
                source=source,
                diagnostic_id=new_diagnostic_id(),
            )
        if record and record["state"] == "retained":
            with self._lock:
                self._pending_cleanup.pop(cid, None)
                old_entry = self._scheduled_timers.pop((account, cid), None)
                if old_entry is not None and not old_entry[1].done():
                    old_entry[1].cancel()
                observation = CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=cid, source=source)
                self._cleanup_observations[cid] = observation
            return observation
        if record:
            delete_at = record["delete_at"]

        with self._lock:
            if retain_chat:
                self._pending_cleanup.pop(cid, None)
                old_entry = self._scheduled_timers.pop((account, cid), None)
                if old_entry is not None and not old_entry[1].done():
                    old_entry[1].cancel()
                observation = CleanupObservation(
                    state=CleanupState.RETAINED,
                    upstream_chat_id=cid,
                    source=source,
                )
                self._cleanup_observations[cid] = observation
                return observation

            pending = self._pending_cleanup.get(cid)
            if pending is not None and pending.delete_at != delete_at:
                # Invalidate the old timer when an explicit policy changes the deadline.
                self._pending_cleanup.pop(cid, None)
                old_entry = self._scheduled_timers.pop((account, cid), None)
                if old_entry is not None and not old_entry[1].done():
                    old_entry[1].cancel()
                pending = None
            if pending is not None:
                previous = self._cleanup_observations.get(cid)
                if previous is not None and previous.state is CleanupState.FAILED:
                    observation = replace(previous, idempotent=True)
                else:
                    observation = CleanupObservation(
                        state=CleanupState.PENDING,
                        upstream_chat_id=cid,
                        attempts=pending.attempts,
                        diagnostic_id=pending.last_diagnostic_id,
                        idempotent=True,
                        source=pending.source,
                        delete_at=pending.delete_at,
                    )
                self._cleanup_observations[cid] = observation
                return observation

            task = CleanupTask(
                delete_at=delete_at,
                source=source,
            )
            self._pending_cleanup[cid] = task
            observation = CleanupObservation(
                state=CleanupState.PENDING,
                upstream_chat_id=cid,
                source=source,
                delete_at=delete_at,
            )
            self._cleanup_observations[cid] = observation

        if not dispatch:
            return observation
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return observation
        timer_key = (account, cid)
        with self._lock:
            self._timer_generation += 1
            generation = self._timer_generation
            timer_task = loop.create_task(
                self._delete_after_delay(cid, delete_at, account=account, generation=generation)
            )
            old_entry = self._scheduled_timers.get(timer_key)
            if old_entry is not None:
                _old_gen, old_timer = old_entry
                if old_timer is not timer_task and not old_timer.done():
                    old_timer.cancel()
            self._scheduled_timers[timer_key] = (generation, timer_task)
            self._background_tasks.add(timer_task)

        def _on_timer_done(done_task: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(done_task)
            with self._lock:
                entry = self._scheduled_timers.get(timer_key)
                if entry is not None and entry[1] is done_task:
                    self._scheduled_timers.pop(timer_key, None)

        timer_task.add_done_callback(_on_timer_done)
        return observation

    async def _delete_after_delay(
        self, cid: str, delete_at: float, *, account: str | None = None, generation: int = 0
    ) -> None:
        """延迟删除任务"""
        try:
            remaining = max(0.0, delete_at - time.time())
            deadline = time.monotonic() + remaining
            while True:
                now_mono = time.monotonic()
                if now_mono >= deadline:
                    break
                await asyncio.sleep(min(remaining, deadline - now_mono))
                remaining = max(0.0, delete_at - time.time())
                if remaining <= 0:
                    break
                deadline = time.monotonic() + remaining
        except asyncio.CancelledError:
            return

        with self._lock:
            entry = self._scheduled_timers.get((account, cid))
            if generation and (entry is None or entry[0] != generation):
                return
            pending = self._pending_cleanup.get(cid)
            if not pending or pending.delete_at != delete_at:
                return

        if account is not None and not account_matches(self._account_key_provider(), account):
            return
        await self.delete_chat_result(cid, _expected_account=account)

    async def delete_chat(
        self,
        cid: str | None,
        client: Any = None,
        client_initializer: Callable[[], Any] | None = None,
    ) -> bool:
        """立即删除远端 Gemini chat；重复成功删除视为幂等成功。"""
        observation = await self.delete_chat_result(
            cid,
            client=client,
            client_initializer=client_initializer,
        )
        return observation.state in {
            CleanupState.COMPLETED,
            CleanupState.ALREADY_COMPLETED,
        }

    async def delete_chat_result(
        self,
        cid: str | None,
        client: Any = None,
        client_initializer: Callable[[], Any] | None = None,
        *,
        _expected_account: str | None = None,
        _force: bool = False,
    ) -> CleanupObservation:
        """Delete once per upstream ID and return public-safe cleanup evidence."""
        if cid is None:
            return CleanupObservation()
        if not is_valid_remote_chat_id(cid):
            return CleanupObservation(state=CleanupState.INVALID_ID)

        account = self._account()
        if not account:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        if _expected_account is not None and not account_matches(_expected_account, account):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        force = _force or _expected_account is None
        if not force:
            record = self._store.get(account, cid)
            if record is None or record["state"] != "pending":
                state = {"completed": CleanupState.ALREADY_COMPLETED, "retained": CleanupState.RETAINED}.get(
                    record["state"] if record else "", CleanupState.NOT_APPLICABLE
                )
                return CleanupObservation(state=state, upstream_chat_id=cid, idempotent=True)

        inflight_key = (
            account,
            cid,
            force,
        )
        with self._lock:
            task = self._inflight_cleanup.get(inflight_key)
            joined_existing = task is not None
            if task is None:
                task = asyncio.create_task(
                    self._execute_delete(
                        cid,
                        client=client,
                        client_initializer=client_initializer,
                        account=account,
                        force=force,
                    )
                )
                self._inflight_cleanup[inflight_key] = task

        try:
            observation = await task
        finally:
            with self._lock:
                if self._inflight_cleanup.get(inflight_key) is task and task.done():
                    self._inflight_cleanup.pop(inflight_key, None)

        if joined_existing:
            if observation.state is CleanupState.COMPLETED:
                return replace(
                    observation,
                    state=CleanupState.ALREADY_COMPLETED,
                    idempotent=True,
                )
            return replace(observation, idempotent=True)
        return observation

    async def recheck_cleanup_result(self, cid: str, *, client: Any) -> CleanupObservation:
        """Freshly verify a known owned record; never select targets by title."""
        from .services.history import observe_chat_absence

        account = self._account()
        record = self._store.get(account, cid) if account else None
        if record is None:
            return CleanupObservation(state=CleanupState.NOT_APPLICABLE, upstream_chat_id=cid)
        if record["state"] == "retained":
            return CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=cid)
        assert account is not None
        deferred = self._defer_if_protected(account, cid, source=record["source"])
        if deferred is not None:
            return replace(deferred, state=CleanupState.PENDING)
        try:
            known_task = self._is_known_task(account, cid, record["source"])
            absent: bool | None
            if known_task and await self._task_is_present(client, account, cid):
                absent = False
            else:
                absent, _details = await observe_chat_absence(
                    client,
                    cid,
                    expected_account=account,
                    account_key_provider=self._account_key_provider,
                )
        except Exception:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        if not account_matches(self._account_key_provider(), account):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        deferred = self._defer_if_protected(account, cid, source=record["source"])
        if deferred is not None:
            return replace(deferred, state=CleanupState.PENDING)
        if absent is True:
            updated = self._store.record_verified_absence(account, cid)
            current = self._store.get(account, cid)
            if not updated or current is None or current["state"] != "completed":
                state = CleanupState.RETAINED if current and current["state"] == "retained" else CleanupState.PENDING
                return CleanupObservation(state=state, upstream_chat_id=cid)
            if not account_matches(self._account_key_provider(), account):
                return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
            observation = CleanupObservation(
                state=CleanupState.ALREADY_COMPLETED, upstream_chat_id=cid, idempotent=True
            )
            with self._lock:
                if account_matches(self._active_account, account):
                    self._completed_cleanup[cid] = observation
            return observation
        if absent is not False:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        if record["state"] == "completed":
            self._store.reopen_verified_present(account, cid)
            with self._lock:
                self._completed_cleanup.pop(cid, None)
                self._cleanup_observations.pop(cid, None)
        return await self.delete_chat_result(cid, client=client, _expected_account=account)

    def _is_known_task(self, account: str, cid: str, source: str) -> bool:
        return source.partition(":")[0] == "gemini_run_task" or self._get_operation_store().has_owned_task_chat(
            account, cid
        )

    async def _task_is_present(self, client: Any, account: str, cid: str) -> bool:
        from .services.web_context_transport import fetch_task_metadata

        if not account_matches(self._account_key_provider(), account):
            raise PermissionError("Cleanup account changed before Task read-back")
        task = await fetch_task_metadata(client, cid)
        if not account_matches(self._account_key_provider(), account):
            raise PermissionError("Cleanup account changed during Task read-back")
        if task is None:
            return False  # The transport accepts only strict GetRemyGoal NOT_FOUND.
        if not isinstance(task, dict) or task.get("chat_id") != cid:
            raise RuntimeError("Cleanup Task identity could not be verified")
        return True

    async def _wait_task_absent(self, client: Any, account: str, cid: str) -> bool:
        """Poll GetRemyGoal briefly to absorb DeleteRemyGoal eventual consistency."""
        if not await self._task_is_present(client, account, cid):
            return True
        for delay in _TASK_DELETE_READBACK_DELAYS:
            if delay > 0:
                await asyncio.sleep(delay)
            if not await self._task_is_present(client, account, cid):
                return True
        return False

    def _check_cleanup_lease(self, account: str, cid: str, token: str, source: str) -> CleanupObservation | None:
        record = self._store.get(account, cid)
        if (
            record
            and record["state"] == "pending"
            and record["lease_token"] == token
            and (record["lease_until"] or 0) > time.time()
        ):
            return None
        state = {"retained": CleanupState.RETAINED, "completed": CleanupState.ALREADY_COMPLETED}.get(
            record["state"] if record else "",
            CleanupState.PENDING,
        )
        return CleanupObservation(state=state, upstream_chat_id=cid, source=source)

    async def _execute_delete(
        self,
        cid: str,
        *,
        client: Any,
        client_initializer: Callable[[], Any] | None,
        account: str,
        force: bool = True,
    ) -> CleanupObservation:
        with self._lock:
            pending = self._pending_cleanup.get(cid)
            source = pending.source if pending is not None else ""
            attempts = (pending.attempts if pending is not None else 0) + 1

        record = self._store.get(account, cid)
        if not source and record is not None:
            source = record["source"] or ""
        if record and record["state"] in {"retained", "completed"}:
            state = CleanupState.RETAINED if record["state"] == "retained" else CleanupState.ALREADY_COMPLETED
            return CleanupObservation(state=state, upstream_chat_id=cid, idempotent=True, source=source)
        deferred = self._defer_if_protected(account, cid, source=source)
        if deferred is not None:
            return deferred
        if force:
            current = self._store.get(account, cid)
            if current and current["state"] == "retained":
                return CleanupObservation(
                    state=CleanupState.RETAINED,
                    upstream_chat_id=cid,
                    idempotent=True,
                    source=source,
                )
            if not self._store.schedule(account, cid, time.time(), source, retain=False):
                record = self._store.get(account, cid)
                state = {"completed": CleanupState.ALREADY_COMPLETED, "retained": CleanupState.RETAINED}.get(
                    record["state"] if record else "", CleanupState.PENDING
                )
                return CleanupObservation(state=state, upstream_chat_id=cid, idempotent=True, source=source)
            self._store.expedite_pending(account, cid)
        token = self._store.claim(account, cid, force=force)
        if token is None:
            record = self._store.get(account, cid)
            state = {"completed": CleanupState.ALREADY_COMPLETED, "retained": CleanupState.RETAINED}.get(
                record["state"] if record else "", CleanupState.PENDING
            )
            return CleanupObservation(state=state, upstream_chat_id=cid, idempotent=True, source=source)

        claimed = self._store.get(account, cid)
        if claimed is not None:
            attempts = claimed["attempts"]
            source = claimed["source"]

        if not account_matches(self._account_key_provider(), account):
            self._store.finish(account, cid, token, verified=False, diagnostic_id=None)
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)

        async def renew() -> None:
            while True:
                await asyncio.sleep(60)
                current_account = self._account_key_provider()
                if not account_matches(current_account, account):
                    logger.warning(
                        "Cleanup lease renewal stopped due to account mismatch cid=%s expected=%s actual=%s",
                        cid,
                        account,
                        current_account,
                    )
                    return
                if not self._store.renew(account, cid, token):
                    logger.warning("Cleanup lease renewal declined for cid=%s", cid)
                    return

        renew_task = asyncio.create_task(renew())
        with self._lock:
            self._recent_rate_limit_keys.pop((account, cid), None)
        try:
            if client is None:
                if client_initializer is not None:
                    client = client_initializer()
                    if inspect.isawaitable(client):
                        client = await client
                elif self._client_provider is not None:
                    client = self._client_provider()
            if client is None:
                raise RuntimeError("Cleanup client unavailable")
            if not account_matches(self._account_key_provider(), account):
                raise RuntimeError("Cleanup account changed before execution")
            lost_lease = self._check_cleanup_lease(account, cid, token, source)
            if lost_lease is not None:
                return lost_lease
            # Import lazily to avoid service/client-manager import cycles.
            from .services.history import delete_chat_result as delete_with_readback
            from .services.history import observe_chat_absence
            from .services.web_context_transport import delete_task_metadata, refresh_task_schedule_guard

            known_task = self._is_known_task(account, cid, source)
            if known_task:
                task_present = await self._task_is_present(client, account, cid)
            elif source.startswith("http_api:"):
                try:
                    task_present = await self._task_is_present(client, account, cid)
                except Exception:
                    task_present = False
            else:
                task_present = False
            schedules = await refresh_task_schedule_guard(client, cid) if task_present else []
            already_absent = False
            if not task_present and (known_task or attempts > 1):
                absent, _details = await observe_chat_absence(
                    client,
                    cid,
                    expected_account=account,
                    account_key_provider=self._account_key_provider,
                )
                if absent is None:
                    raise RuntimeError("Prior cleanup outcome cannot be verified")
                already_absent = absent
            # Revalidate the lease, retention and protection after fresh reads.
            lost_lease = self._check_cleanup_lease(account, cid, token, source)
            if lost_lease is not None:
                return lost_lease
            if not account_matches(self._account_key_provider(), account):
                raise RuntimeError("Cleanup account changed before execution")
            if schedules:
                self._store.defer_protected(account, cid, token=token)
                return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid, source=source)
            deferred = self._defer_if_protected(account, cid, source=source, token=token)
            if deferred is not None:
                return deferred
            if task_present:
                from .thinking_client import mutation_scope

                try:
                    with mutation_scope(owner=account, account_key_provider=self._account_key_provider):
                        await delete_task_metadata(client, cid)
                except (asyncio.CancelledError, KeyboardInterrupt):
                    raise
                except Exception as error:
                    logger.warning(
                        "delete_task_metadata failed before readback cid=%s error_type=%s",
                        cid,
                        type(error).__name__,
                    )
                    raise RuntimeError("Cleanup Task metadata deletion failed") from error
                if not await self._wait_task_absent(client, account, cid):
                    raise RuntimeError("Cleanup Task goal is still present")
                absent, _details = await observe_chat_absence(
                    client,
                    cid,
                    expected_account=account,
                    account_key_provider=self._account_key_provider,
                )
                if absent is False and source.startswith("http_api:"):
                    result = await delete_with_readback(
                        client,
                        cid,
                        expected_account=account,
                        account_key_provider=self._account_key_provider,
                    )
                    if result.meta.verification_status != "verified_absent":
                        raise RuntimeError("Cleanup Task conversation absence could not be verified")
                elif absent is not True:
                    raise RuntimeError("Cleanup Task conversation absence could not be verified")
            elif not already_absent:
                result = await delete_with_readback(
                    client, cid, expected_account=account, account_key_provider=self._account_key_provider
                )
                if result.meta.verification_status != "verified_absent":
                    raise RuntimeError("Cleanup deletion was not verified")
                if known_task and await self._task_is_present(client, account, cid):
                    raise RuntimeError("Cleanup Task goal is still present")
            if not account_matches(self._account_key_provider(), account):
                raise RuntimeError("Cleanup account changed during read-back")
        except asyncio.CancelledError:
            self._store.finish(account, cid, token, verified=False, diagnostic_id=None)
            raise
        except Exception as error:  # noqa: BLE001 - persist arbitrary upstream failure evidence
            if self._is_rate_limit_error(error):
                with self._lock:
                    if len(self._recent_rate_limit_keys) >= 128:
                        self._recent_rate_limit_keys.clear()
                    self._recent_rate_limit_keys[(account, cid)] = time.monotonic()
            failure = self._record_failure(
                cid,
                attempts=attempts,
                source=source,
                error=error,
                account=account,
            )
            self._store.finish(account, cid, token, verified=False, diagnostic_id=failure.diagnostic_id)
            return failure
        finally:
            renew_task.cancel()
            try:
                await renew_task
            except asyncio.CancelledError:
                pass

        if not account_matches(self._account_key_provider(), account):
            self._store.finish(account, cid, token, verified=False, diagnostic_id=None)
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        lost_lease = self._check_cleanup_lease(account, cid, token, source)
        if lost_lease is not None:
            return lost_lease
        self._store.finish(account, cid, token, verified=True, diagnostic_id=None)
        current = self._store.get(account, cid)
        if current is None or current["state"] != "completed":
            return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid, source=source)
        observation = CleanupObservation(
            state=CleanupState.COMPLETED,
            upstream_chat_id=cid,
            attempts=attempts,
            source=source,
        )
        with self._lock:
            if account_matches(self._active_account, account) and account_matches(
                self._account_key_provider(), account
            ):
                self._pending_cleanup.pop(cid, None)
                self._completed_cleanup[cid] = observation
                self._cleanup_observations[cid] = observation

        logger.info("已删除远端 Gemini 对话: %s", cid)
        return observation

    def _defer_if_protected(
        self,
        account: str,
        cid: str,
        *,
        source: str,
        token: str | None = None,
    ) -> CleanupObservation | None:
        try:
            protected = self._cleanup_guard(cid)
        except Exception as error:
            logger.warning("Cleanup protection could not be checked error_type=%s", type(error).__name__)
            protected = True
        if not protected:
            return None
        self._store.defer_protected(account, cid, token=token)
        record = self._store.get(account, cid)
        state = {"retained": CleanupState.RETAINED, "completed": CleanupState.ALREADY_COMPLETED}.get(
            record["state"] if record else "", CleanupState.PENDING
        )
        return CleanupObservation(
            state=state,
            upstream_chat_id=cid,
            source=source,
            attempts=record["attempts"] if record else 0,
            delete_at=record["delete_at"] if record else None,
        )

    def _record_failure(
        self,
        cid: str,
        *,
        attempts: int,
        source: str,
        error: BaseException,
        account: str | None = None,
    ) -> CleanupObservation:
        diagnostic_id = new_diagnostic_id()
        observation = CleanupObservation(
            state=CleanupState.FAILED,
            upstream_chat_id=cid,
            attempts=attempts,
            diagnostic_id=diagnostic_id,
            source=source,
        )
        with self._lock:
            if account_matches(self._active_account, account) and account_matches(
                self._account_key_provider(), account
            ):
                pending = self._pending_cleanup.get(cid)
                if pending is None:
                    pending = CleanupTask(delete_at=time.time(), source=source)
                    self._pending_cleanup[cid] = pending
                pending.attempts = attempts
                pending.last_diagnostic_id = diagnostic_id
                self._cleanup_observations[cid] = observation
        logger.warning(
            "删除远端 Gemini 对话失败 cid=%s diagnostic_id=%s error_type=%s",
            cid,
            diagnostic_id,
            type(error).__name__,
        )
        return observation

    def record_cleanup_failure(
        self,
        cid: str | None,
        error: BaseException,
        *,
        source: str = "",
        expected_account: str | None = None,
    ) -> CleanupObservation:
        """Persist a failure that occurred before the upstream delete call."""
        if cid is None:
            return CleanupObservation(source=source)
        if not is_valid_remote_chat_id(cid):
            return CleanupObservation(
                state=CleanupState.INVALID_ID,
                source=source,
            )
        account = self._account()
        if expected_account is not None and not account_matches(expected_account, account):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        with self._lock:
            pending = self._pending_cleanup.get(cid)
            attempts = (pending.attempts if pending is not None else 0) + 1
        failure = self._record_failure(
            cid,
            attempts=attempts,
            source=source,
            error=error,
            account=account,
        )
        if account:
            self._store.schedule(account, cid, time.time(), source, retain=False)
            assert failure.diagnostic_id is not None
            self._store.record_failure(account, cid, failure.diagnostic_id)
        return failure

    async def cleanup_due_chats(
        self,
        client: Any = None,
        client_initializer: Callable[[], Any] | None = None,
        *,
        max_items: int | None = None,
        time_budget_seconds: float | None = None,
        allow_init: bool = True,
    ) -> int:
        """清理已经到期的远端 Gemini chat。"""
        results = await self.cleanup_due_chat_results(
            client=client,
            client_initializer=client_initializer,
            max_items=max_items,
            time_budget_seconds=time_budget_seconds,
            allow_init=allow_init,
        )
        return sum(result.state is CleanupState.COMPLETED for result in results)

    async def cleanup_due_chat_results(
        self,
        client: Any = None,
        client_initializer: Callable[[], Any] | None = None,
        *,
        max_items: int | None = None,
        time_budget_seconds: float | None = None,
        allow_init: bool = True,
    ) -> tuple[CleanupObservation, ...]:
        """Clean due chats and retain a diagnosable result for every attempt."""
        account = self._account()
        if not account:
            return ()
        now = time.time()
        pending = self.list_pending_cleanup()
        due_items = sorted(
            ((cid, data) for cid, data in pending.items() if data.delete_at <= now),
            key=lambda item: (item[1].delete_at, item[0]),
        )
        due_cids = [cid for cid, _data in due_items]

        if not due_cids:
            return ()

        if client is None:
            if not allow_init:
                if self._client_provider is not None:
                    candidate = self._client_provider()
                    if candidate is not None and getattr(candidate, "_running", False):
                        client = candidate
                if client is None:
                    return ()
            elif client_initializer is not None:
                try:
                    client = client_initializer()
                    if inspect.isawaitable(client):
                        client = await client
                except Exception as error:
                    if self._is_rate_limit_error(error):
                        logger.warning(
                            "Deferring due remote chat cleanup during rate-limit cooldown due=%d error_type=%s",
                            len(due_cids),
                            type(error).__name__,
                        )
                        return ()
                    raise
            elif self._client_provider is not None:
                client = self._client_provider()

        started = time.monotonic()
        results = []
        for idx, cid in enumerate(due_cids):
            if idx > 0:
                if max_items is not None and max_items > 0 and len(results) >= max_items:
                    break
                if (
                    time_budget_seconds is not None
                    and time_budget_seconds > 0
                    and (time.monotonic() - started) >= time_budget_seconds
                ):
                    break
            if not account_matches(self._account_key_provider(), account):
                break
            observation = await self.delete_chat_result(cid, client=client, _expected_account=account)
            results.append(observation)
            if observation.state is CleanupState.FAILED and self._observation_is_rate_limited(account, cid):
                break
        if any(result.state is CleanupState.COMPLETED for result in results):
            await asyncio.to_thread(self._store.prune_completed)
        return tuple(results)

    @staticmethod
    def _is_rate_limit_error(error: BaseException) -> bool:
        from .client_manager import ClientRateLimited
        from .domain.results import classify_exception

        if isinstance(error, ClientRateLimited):
            return True
        if type(error).__name__ == "TemporarilyBlockedError":
            return True
        return classify_exception(error).error_code == "RATE_LIMITED"

    def _observation_is_rate_limited(self, account: str, cid: str) -> bool:
        with self._lock:
            if (account, cid) in self._recent_rate_limit_keys:
                self._recent_rate_limit_keys.pop((account, cid), None)
                return True
        return False

    def list_pending_cleanup(self) -> dict[str, CleanupTask]:
        """返回待自动删除的远端 chat。"""
        account = self._account()
        if not account:
            return {}
        return {
            row["chat_id"]: CleanupTask(
                delete_at=row["delete_at"],
                source=row["source"],
                attempts=row["attempts"],
                last_diagnostic_id=row["diagnostic_id"],
            )
            for row in self._store.pending(account)
        }

    def get_cleanup_observation(
        self,
        cid: str | None,
    ) -> CleanupObservation | None:
        """Return the latest observable result without exposing raw failures."""
        if not is_valid_remote_chat_id(cid):
            return None
        account = self._account()
        if not account:
            return None
        record = self._store.get(account, cid)
        if record:
            states = {
                "pending": CleanupState.FAILED if record["diagnostic_id"] else CleanupState.PENDING,
                "retained": CleanupState.RETAINED,
                "completed": CleanupState.COMPLETED,
            }
            return CleanupObservation(
                state=states[record["state"]],
                upstream_chat_id=cid,
                attempts=record["attempts"],
                diagnostic_id=record["diagnostic_id"],
                source=record["source"],
                delete_at=record["delete_at"],
            )
        with self._lock:
            return self._cleanup_observations.get(cid)

    def list_cleanup_observations(self) -> dict[str, CleanupObservation]:
        """Return a snapshot of pending, completed, retained, and failed states."""
        account = self._account()
        if not account:
            return {}
        result: dict[str, CleanupObservation] = {}
        for row in self._store.all_records(account):
            observation = self.get_cleanup_observation(row["chat_id"])
            if observation is not None:
                result[row["chat_id"]] = observation
        return result
