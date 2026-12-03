"""Execute each durable ZRent Run once in its bound OpenCode session."""
import asyncio
from dataclasses import dataclass

from app.business.contracts import NextAction, RequestAction, WaitReason
from app.business.service import CallerContext, DomainError, ZRentService
from app.runtime.opencode import OpenCodeClient, OpenCodeError, Reply


@dataclass(frozen=True)
class ActiveRun:
    task: asyncio.Task[dict]
    stop: asyncio.Event


class ConversationRuntime:
    def __init__(self, service: ZRentService, runtime: OpenCodeClient) -> None:
        self._service = service
        self._runtime = runtime
        self._running: dict[str, ActiveRun] = {}

    @staticmethod
    def session_id(conversation_id: str) -> str:
        return "ses_zrent_" + conversation_id.removeprefix("conv_")

    async def create_conversation(self, caller: CallerContext) -> dict:
        conversation_id = self._service.new_conversation_id()
        session_id = self.session_id(conversation_id)
        try:
            await self._runtime.create_session(session_id)
        except OpenCodeError as exc:
            raise DomainError(
                503, "runtime_unavailable", "暂时无法建立 Agent 会话。",
                retryable=True, next_action=NextAction.wait_service,
            ) from exc
        return self._service.create_conversation(
            user_id=caller.user_id, runtime_session_id=session_id, conversation_id=conversation_id,
        )

    def start(self, caller: CallerContext, run: dict, text: str) -> asyncio.Task[dict]:
        run_id = run["runId"]
        active = self._running.get(run_id)
        if active is not None:
            return active.task
        stop = asyncio.Event()
        task = asyncio.create_task(self._execute(caller, run, text, stop))
        self._running[run_id] = ActiveRun(task, stop)
        return task

    async def cancel(self, caller: CallerContext, conversation_id: str, run_id: str) -> dict:
        run = self._service.get_run(caller=caller, conversation_id=conversation_id, run_id=run_id)
        if run["status"] != "running":
            return run
        active = self._running.get(run_id)
        if active is None:
            task = asyncio.create_task(self._stop_recovered_run(caller, conversation_id, run_id))
            active = ActiveRun(task, asyncio.Event())
            self._running[run_id] = active
        active.stop.set()
        return await asyncio.shield(active.task)

    async def _stop_recovered_run(self, caller: CallerContext, conversation_id: str, run_id: str) -> dict:
        try:
            session_id = self._service.conversation_runtime_session(caller, conversation_id)
            if session_id == self.session_id(conversation_id):
                await self._runtime.interrupt(session_id)
            recovered = self._recover_facility_draft(caller, run_id)
            if recovered is not None:
                return recovered
            return self._service.complete_run(run_id=run_id, status="cancelled")
        except OpenCodeError:
            return self._service.complete_run(run_id=run_id, status="failed", error_code="runtime_unavailable")
        finally:
            self._running.pop(run_id, None)

    async def _execute(self, caller: CallerContext, run: dict, text: str, stop: asyncio.Event) -> dict:
        run_id = run["runId"]
        conversation_id = run["conversationId"]
        session_id = self.session_id(conversation_id)
        message_id = "msg_zrent_" + run_id.removeprefix("run_")
        timeout = self._service.settings.zrent_run_timeout_seconds
        if self._service.settings.zrent_enable_facilities:
            timeout = min(timeout, 30)
        submitted = False
        interrupt_attempted = False
        reply_task = None
        stop_task = None
        try:
            if stop.is_set():
                return self._service.complete_run(run_id=run_id, status="cancelled")
            recovered = self._recover_facility_draft(caller, run_id)
            if recovered is not None:
                return recovered
            async with asyncio.timeout(timeout):
                bound = self._service.conversation_runtime_session(caller, conversation_id)
                if bound != session_id:
                    await self._runtime.create_session(session_id)
                    self._service.bind_runtime_session(caller, conversation_id, session_id)
                if not stop.is_set():
                    submitted = True
                    await self._runtime.send_message(session_id, message_id, text)
                    reply_task = asyncio.create_task(self._runtime.wait_for_reply(session_id, message_id, timeout))
                    stop_task = asyncio.create_task(stop.wait())
                    await asyncio.wait((reply_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
                if not stop.is_set() and reply_task is not None:
                    return self._finish(caller, run_id, reply_task.result())
            if submitted:
                interrupt_attempted = True
                await self._runtime.interrupt(session_id)
            recovered = self._recover_facility_draft(caller, run_id)
            if recovered is not None:
                return recovered
            return self._service.complete_run(run_id=run_id, status="cancelled")
        except (TimeoutError, OpenCodeError, DomainError) as exc:
            if submitted and not interrupt_attempted:
                try:
                    if self._service.settings.zrent_enable_facilities:
                        await asyncio.wait_for(self._runtime.interrupt(session_id), timeout=0.25)
                    else:
                        await self._runtime.interrupt(session_id)
                except (OpenCodeError, TimeoutError):
                    pass  # Preserve the original execution failure.
            recovered = self._recover_facility_draft(caller, run_id)
            if recovered is not None:
                return recovered
            code = "runtime_timeout" if isinstance(exc, TimeoutError) else "runtime_unavailable"
            return self._service.complete_run(run_id=run_id, status="failed", error_code=code)
        finally:
            pending = [task for task in (reply_task, stop_task) if task is not None]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._running.pop(run_id, None)

    def _recover_facility_draft(self, caller: CallerContext, run_id: str, *, settled: bool = False) -> dict | None:
        if not self._service.settings.zrent_enable_facilities:
            return None
        try:
            started, request_id = self._service.run_facility_draft(caller, run_id)
        except DomainError:
            started, request_id = True, None  # An authorized lookup may be temporarily unavailable.
        if not started:
            return None
        if request_id is not None:
            request = self._service.get_request(caller=caller, request_id=request_id)
            card = request.model_dump(exclude={"ok", "data", "contractVersion"}, mode="json")
            return self._service.complete_run(
                run_id=run_id, status="waiting" if request.waitReason != WaitReason.none else "completed",
                wait_reason=request.waitReason, reconcile_facility=settled,
                result={"text": "请打开确认卡核对设施和预约时段。", "cards": [card]},
            )
        if not settled:
            return self._service.complete_run(
                run_id=run_id, status="waiting", wait_reason=WaitReason.waiting_service,
                result={"text": "", "cards": [], "nextAction": NextAction.check_operation.value},
                error_code="operation_outcome_unknown",
            )
        return None

    def read_run(self, caller: CallerContext, conversation_id: str, run_id: str) -> dict:
        run = self._service.get_run(caller=caller, conversation_id=conversation_id, run_id=run_id)
        if run["status"] == "waiting" and run.get("errorCode") == "operation_outcome_unknown":
            return self._recover_facility_draft(caller, run_id, settled=True) or run
        return run

    def _finish(self, caller: CallerContext, run_id: str, reply: Reply) -> dict:
        recovered = self._recover_facility_draft(caller, run_id)
        if recovered is not None:
            return recovered
        cards = []
        wait_reason = WaitReason.none
        for request_id in reply.request_ids:
            try:
                request = self._service.get_request(caller=caller, request_id=request_id)
            except DomainError as exc:
                if exc.status_code == 404:
                    continue
                raise
            cards.append(request.model_dump(exclude={"ok", "data", "contractVersion"}, mode="json"))
            if request.waitReason != WaitReason.none:
                wait_reason = request.waitReason

        text = reply.text
        if wait_reason == WaitReason.waiting_user and any(
            card["nextAction"] == NextAction.open_confirm_card.value for card in cards
        ):
            text = (
                "请打开确认卡核对设施和预约时段。"
                if any(card["action"] == RequestAction.facility_booking.value for card in cards)
                else "请在确认卡核对房源和用途，确认后在钱包中完成出证。"
            )
        if reply.failed and not cards:
            return self._service.complete_run(run_id=run_id, status="failed", error_code="runtime_reply_failed")
        return self._service.complete_run(
            run_id=run_id,
            status="waiting" if wait_reason != WaitReason.none else "completed",
            wait_reason=wait_reason,
            result={"text": text, "cards": cards},
        )
