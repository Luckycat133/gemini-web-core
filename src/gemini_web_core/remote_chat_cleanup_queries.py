"""Query and due-drain helpers for RemoteChatCleanupManager."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .domain import CleanupObservation, CleanupState, is_valid_remote_chat_id
from .infrastructure.account_identity import account_matches

if TYPE_CHECKING:
    import threading
    from .infrastructure.cleanup_store import CleanupStore
    from .remote_chat_cleanup_manager import CleanupTask

    class _QueryHost:
        _lock: threading.Lock
        _cleanup_observations: dict[str, CleanupObservation]
        _recent_rate_limit_keys: dict[tuple[str, str], float]
        _recent_auth_error_keys: dict[tuple[str, str], float]
        _store: CleanupStore
        _client_provider: Callable[[], Any] | None
        _account_key_provider: Callable[[], str | None]

        def _account(self) -> str | None: ...
        def list_pending_cleanup(self) -> dict[str, CleanupTask]: ...
        def _is_known_task(self, account: str, cid: str, source: str) -> bool: ...
        def _defer_if_protected(
            self, account: str, cid: str, *, source: str, token: str | None = None
        ) -> CleanupObservation | None: ...
        async def delete_chat_result(
            self,
            cid: str | None,
            client: Any = None,
            client_initializer: Callable[[], Any] | None = None,
            *,
            _expected_account: str | None = None,
            _force: bool = False,
        ) -> CleanupObservation: ...
        @staticmethod
        def _is_rate_limit_error(error: BaseException) -> bool: ...
        def _observation_is_rate_limited(self, account: str, cid: str) -> bool: ...
        @staticmethod
        def _is_auth_error(error: BaseException) -> bool: ...
        def _observation_is_auth_error(self, account: str, cid: str) -> bool: ...
else:
    _QueryHost = object

logger = logging.getLogger(__name__)


class _RemoteChatCleanupQueryMixin(_QueryHost):
    """Due-chat draining and observation query methods."""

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

    async def batch_delete_conversations(
        self,
        chat_ids: list[str],
        *,
        client: Any = None,
        chunk_size: int = 25,
        _expected_account: str | None = None,
    ) -> tuple[CleanupObservation, ...]:
        """Batch-delete eligible regular conversations via BU8M4c with per-chat fallback."""
        account = self._account()
        if not account:
            return ()
        if _expected_account is not None and not account_matches(_expected_account, account):
            return tuple(
                CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
                for cid in chat_ids
                if is_valid_remote_chat_id(cid)
            )
        valid_cids: list[str] = []
        seen: set[str] = set()
        for cid in chat_ids:
            if is_valid_remote_chat_id(cid) and cid not in seen:
                seen.add(cid)
                valid_cids.append(cid)
        if not valid_cids:
            return ()
        if client is None and self._client_provider is not None:
            client = self._client_provider()
        if client is None or self._client_is_unauthenticated(client):
            return ()

        from .infrastructure.extended_rpcs import batch_delete_conversations_rpc
        from .thinking_client import mutation_scope

        bounded_chunk = max(1, min(int(chunk_size), 50))
        results: list[CleanupObservation] = []
        for offset in range(0, len(valid_cids), bounded_chunk):
            if not account_matches(self._account_key_provider(), account):
                break
            if self._client_is_unauthenticated(client):
                break
            chunk = valid_cids[offset : offset + bounded_chunk]
            claimed: list[tuple[str, str, str, int]] = []
            fallback_cids: list[str] = []
            for cid in chunk:
                record = self._store.get(account, cid)
                source = (record["source"] or "") if record is not None else ""
                if record and record["state"] in {"retained", "completed"}:
                    state = CleanupState.RETAINED if record["state"] == "retained" else CleanupState.ALREADY_COMPLETED
                    results.append(
                        CleanupObservation(state=state, upstream_chat_id=cid, idempotent=True, source=source)
                    )
                    continue
                if self._is_known_task(account, cid, source):
                    fallback_cids.append(cid)
                    continue
                deferred = self._defer_if_protected(account, cid, source=source)
                if deferred is not None:
                    results.append(deferred)
                    continue
                if record is None:
                    self._store.schedule(account, cid, time.time(), source, retain=False)
                token = self._store.claim(account, cid, force=True)
                if token is None:
                    fallback_cids.append(cid)
                    continue
                fresh = self._store.get(account, cid)
                attempts = fresh["attempts"] if fresh is not None else 1
                claimed.append((cid, token, source, attempts))

            if claimed:
                claimed_cids = [item[0] for item in claimed]
                try:
                    with mutation_scope(owner=account, account_key_provider=self._account_key_provider):
                        await batch_delete_conversations_rpc(client, claimed_cids)
                except Exception as error:
                    logger.warning(
                        "BU8M4c batch delete failed; falling back to per-chat delete count=%d error_type=%s",
                        len(claimed_cids),
                        type(error).__name__,
                    )
                    for cid, token, _source, _attempts in claimed:
                        self._store.finish(account, cid, token, verified=False, diagnostic_id=None)
                    fallback_cids.extend(claimed_cids)
                else:
                    for cid, token, source, attempts in claimed:
                        self._store.finish(account, cid, token, verified=True, diagnostic_id=None)
                        obs = CleanupObservation(
                            state=CleanupState.COMPLETED,
                            upstream_chat_id=cid,
                            attempts=attempts,
                            source=source,
                        )
                        with self._lock:
                            self._pending_cleanup.pop(cid, None)
                            self._completed_cleanup[cid] = obs
                            self._cleanup_observations[cid] = obs
                        results.append(obs)

            for cid in fallback_cids:
                if not account_matches(self._account_key_provider(), account):
                    break
                obs = await self.delete_chat_result(cid, client=client, _expected_account=account)
                results.append(obs)
                if obs.state is CleanupState.FAILED and (
                    self._observation_is_rate_limited(account, cid) or self._observation_is_auth_error(account, cid)
                ):
                    return tuple(results)

        if any(result.state is CleanupState.COMPLETED for result in results):
            await asyncio.to_thread(self._store.prune_completed)
        return tuple(results)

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
                client_provider = getattr(self, "_client_provider", None)
                if callable(client_provider):
                    candidate = client_provider()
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
                    if self._is_auth_error(error):
                        logger.warning(
                            "Deferring due remote chat cleanup while session is unauthenticated due=%d error_type=%s",
                            len(due_cids),
                            type(error).__name__,
                        )
                        return ()
                    raise
            elif self._client_provider is not None:
                client = self._client_provider()

        if client is not None and self._client_is_unauthenticated(client):
            logger.warning(
                "Deferring due remote chat cleanup because client session is UNAUTHENTICATED due=%d",
                len(due_cids),
            )
            return ()

        started = time.monotonic()
        results: list[CleanupObservation] = []
        target_cids = due_cids[:max_items] if (max_items is not None and max_items > 0) else due_cids
        batch_eligible: list[str] = []
        per_chat_cids: list[str] = []
        can_batch = client is not None and inspect.iscoroutinefunction(getattr(client, "_batch_execute", None))
        if can_batch and len(target_cids) >= 2:
            for cid in target_cids:
                source = pending[cid].source if cid in pending else ""
                if self._is_known_task(account, cid, source):
                    per_chat_cids.append(cid)
                else:
                    batch_eligible.append(cid)
            if len(batch_eligible) >= 2:
                batch_results = await self.batch_delete_conversations(
                    batch_eligible,
                    client=client,
                    _expected_account=account,
                )
                results.extend(batch_results)
                if any(
                    obs.state is CleanupState.FAILED
                    and obs.upstream_chat_id is not None
                    and (
                        self._observation_is_rate_limited(account, obs.upstream_chat_id)
                        or self._observation_is_auth_error(account, obs.upstream_chat_id)
                    )
                    for obs in batch_results
                ):
                    return tuple(results)
            else:
                per_chat_cids = target_cids
        else:
            per_chat_cids = target_cids

        for idx, cid in enumerate(per_chat_cids):
            if idx > 0 or results:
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
            if client is not None and self._client_is_unauthenticated(client):
                logger.warning(
                    "Stopping due remote chat cleanup batch after client became UNAUTHENTICATED remaining=%d",
                    len(per_chat_cids) - idx,
                )
                break
            observation = await self.delete_chat_result(cid, client=client, _expected_account=account)
            results.append(observation)
            if observation.state is CleanupState.FAILED and (
                self._observation_is_rate_limited(account, cid) or self._observation_is_auth_error(account, cid)
            ):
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

    @staticmethod
    def _is_auth_error(error: BaseException) -> bool:
        from .client_manager import ClientAuthenticationRequired
        from .domain.results import classify_exception

        if isinstance(error, ClientAuthenticationRequired):
            return True
        if type(error).__name__ == "AuthError":
            return True
        if classify_exception(error).error_code in {"AUTH_REQUIRED", "AUTH_EXPIRED"}:
            return True
        msg = str(error).lower()
        return "unauthenticated" in msg or "permission denied or unauthenticated" in msg

    @staticmethod
    def _client_is_unauthenticated(client: Any) -> bool:
        from .client_manager_health import _explicitly_unauthenticated

        return _explicitly_unauthenticated(client)

    def _observation_is_auth_error(self, account: str, cid: str) -> bool:
        with self._lock:
            if (account, cid) in self._recent_auth_error_keys:
                self._recent_auth_error_keys.pop((account, cid), None)
                return True
        return False

    def list_pending_cleanup(self) -> dict[str, CleanupTask]:
        """返回待自动删除的远端 chat。"""
        from .remote_chat_cleanup_manager import CleanupTask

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
