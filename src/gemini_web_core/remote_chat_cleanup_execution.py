"""Execution, lease, and failure-recording helpers for RemoteChatCleanupManager."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .domain import CleanupObservation, CleanupState, is_valid_remote_chat_id, new_diagnostic_id
from .infrastructure.account_identity import account_matches

if TYPE_CHECKING:
    import threading
    from .infrastructure.cleanup_store import CleanupStore
    from .infrastructure.operation_store import OperationStore
    from .remote_chat_cleanup_manager import CleanupTask

    class _ExecutionHost:
        _lock: threading.Lock
        _pending_cleanup: dict[str, CleanupTask]
        _cleanup_observations: dict[str, CleanupObservation]
        _completed_cleanup: dict[str, CleanupObservation]
        _recent_rate_limit_keys: dict[tuple[str, str], float]
        _recent_auth_error_keys: dict[tuple[str, str], float]
        _store: CleanupStore
        _client_provider: Callable[[], Any] | None
        _account_key_provider: Callable[[], str | None]
        _cleanup_guard: Callable[[str], bool]
        _active_account: str | None

        def _account(self) -> str | None: ...
        def _get_operation_store(self) -> OperationStore: ...
        def _defer_if_protected(
            self, account: str, cid: str, *, source: str, token: str | None = None
        ) -> CleanupObservation | None: ...
        def _record_failure(
            self, cid: str, *, attempts: int, source: str, error: BaseException, account: str | None = None
        ) -> CleanupObservation: ...
        def _is_known_task(self, account: str, cid: str, source: str) -> bool: ...
        async def _task_is_present(self, client: Any, account: str, cid: str) -> bool: ...
        async def _wait_task_absent(self, client: Any, account: str, cid: str) -> bool: ...
        def _check_cleanup_lease(
            self, account: str, cid: str, token: str, source: str
        ) -> CleanupObservation | None: ...
        @staticmethod
        def _is_rate_limit_error(error: BaseException) -> bool: ...
        @staticmethod
        def _is_auth_error(error: BaseException) -> bool: ...
else:
    _ExecutionHost = object

logger = logging.getLogger(__name__)
_TASK_DELETE_READBACK_DELAYS: tuple[float, ...] = (0.5, 1.0, 1.5)


class _RemoteChatCleanupExecutionMixin(_ExecutionHost):
    """Execution, lease, recheck, failure recording, and rate-limit helpers."""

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
            self._recent_auth_error_keys.pop((account, cid), None)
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
            from .client_manager import ClientAuthenticationRequired
            from .client_manager_health import _explicitly_unauthenticated

            if _explicitly_unauthenticated(client):
                raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")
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
            elif self._is_auth_error(error):
                with self._lock:
                    if len(self._recent_auth_error_keys) >= 128:
                        self._recent_auth_error_keys.clear()
                    self._recent_auth_error_keys[(account, cid)] = time.monotonic()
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
                    from .remote_chat_cleanup_manager import CleanupTask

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
