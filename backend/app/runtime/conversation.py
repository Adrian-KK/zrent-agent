"""Execute each durable ZRent Run once in its bound OpenCode session."""
import asyncio
from dataclasses import dataclass
import re
import logging

from app.business.contracts import NextAction, RequestAction, RequestEnvelope, WaitReason
from app.business.service import CallerContext, DomainError, ZRentService
from app.runtime.booking_lookup import lookup_intent, previous_lookup, schedule_reply
from app.runtime.opencode import OpenCodeClient, OpenCodeError, Reply


_ROOM_REFERENCE = r"`?[A-Z][0-9]{2}(?:-[0-9]+[A-Z])?`?"
_PRECHECK_PATTERNS = (
    re.compile(
        rf"(?:请|帮我|我想|我要|想)?\s*"
        rf"(?:(?:为|给|对)\s*({_ROOM_REFERENCE})\s*(?:做|发起|创建|开|起)(?:个|一次)?\s*(?:收入)?预检"
        rf"|(?:做|发起|创建|开|起)(?:个|一次)?\s*({_ROOM_REFERENCE})\s*(?:的)?\s*(?:收入)?预检"
        rf"|(?:做|发起|创建|开|起)(?:个|一次)?\s*(?:收入)?预检\s*(?:[:：]\s*)?({_ROOM_REFERENCE}))"
        rf"\s*(?:吧|一下)?[。！!\s]*",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:please\s+)?(?:start|create|run)\s+(?:(?:an?|the)\s+)?"
        rf"(?:income\s+)?pre[- ]?check\s+for\s+({_ROOM_REFERENCE})[.!\s]*",
        re.IGNORECASE,
    ),
)


def reply_language(message: str, interface_locale: str) -> str:
    # Ignore room codes when deciding whether a short message carries a language.
    words = re.sub(_ROOM_REFERENCE, " ", message, flags=re.IGNORECASE)
    # In mixed text, a room name or a short quoted label can be in the other language.
    han = re.findall(r"[\u3400-\u9fff]", words)
    english = re.findall(r"[A-Za-z]{2,}", words)
    if han and len(han) >= len(english):
        return "zh"
    if english:
        return "en"
    return interface_locale


def explicit_income_room(text: str) -> str | None:
    # Only route a standalone creation instruction. Questions, conditionals,
    # comparisons and shorthand references stay with the conversational agent.
    for pattern in _PRECHECK_PATTERNS:
        match = pattern.fullmatch(text.strip())
        if match:
            return next(reference for reference in match.groups() if reference).strip("`")
    return None


def _request_card(request: RequestEnvelope) -> dict:
    card = request.model_dump(exclude={"ok", "data", "contractVersion"}, mode="json")
    if request.action == RequestAction.income_precheck:
        card["roomId"] = request.data["roomId"]
    return card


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
        except (OpenCodeError, TimeoutError) as exc:
            if self._service.settings.zrent_enable_facilities:
                # A local chat can serve renter-owned schedule reads during a runtime outage.
                # A later model turn will bind its OpenCode session on demand.
                return self._service.create_conversation(user_id=caller.user_id, conversation_id=conversation_id)
            raise DomainError(
                503, "runtime_timeout" if isinstance(exc, TimeoutError) else "runtime_unavailable", "暂时无法建立 Agent 会话。",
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
        except (OpenCodeError, TimeoutError):
            return self._service.complete_run(run_id=run_id, status="failed", error_code="runtime_unavailable")
        finally:
            self._running.pop(run_id, None)

    async def _execute(self, caller: CallerContext, run: dict, text: str, stop: asyncio.Event) -> dict:
        run_id = run["runId"]
        conversation_id = run["conversationId"]
        session_id = self.session_id(conversation_id)
        message_id = "msg_zrent_" + run_id.removeprefix("run_")
        locale = run.get("replyLocale") or reply_language(text, "en")
        timeout = self._service.settings.zrent_run_timeout_seconds
        submitted = False
        interrupt_attempted = False
        reply_task = None
        stop_task = None
        try:
            if stop.is_set():
                return self._service.complete_run(run_id=run_id, status="cancelled")
            recovered = self._recover_facility_draft(caller, run_id, locale=locale)
            if recovered is not None:
                return recovered
            personal, facility = lookup_intent(text)
            if personal and self._service.settings.zrent_enable_facilities:
                content, ids = await asyncio.to_thread(schedule_reply, self._service, caller, facility, locale)
                cards = [_request_card(self._service.get_request(caller=caller, request_id=rid)) for rid in ids[:8]]
                return self._service.complete_run(run_id=run_id, status="completed", result={"text": content, "cards": cards, "bookingLookup": facility or "*"})
            room_reference = explicit_income_room(text)
            async with asyncio.timeout(timeout):
                bound = self._service.conversation_runtime_session(caller, conversation_id)
                if bound != session_id:
                    await self._runtime.create_session(session_id)
                    self._service.bind_runtime_session(caller, conversation_id, session_id)
                if not stop.is_set() and room_reference is None:
                    submitted = True
                    language = "English" if locale == "en" else "Simplified Chinese"
                    instructions = f"Reply in {language}."
                    last_facility = None
                    if self._service.settings.zrent_enable_facilities:
                        last_facility = previous_lookup(self._service, caller, conversation_id, run_id)
                    if self._service.settings.zrent_enable_facilities and (last_facility or re.search(
                        r"预约|预订|日历|booking|reservation|calendar", text, re.I
                    )):
                        instructions += (" The site schedule shows confirmed bookings immediately. External venue calendar "
                                         "sync is separate from the renter's calendar export. For a personal lookup, "
                                         "the renter can ask 'show my bookings' without a request ID.")
                        if last_facility or re.search(r"自己|我的|我订的|\bmy\b|\bmine\b", text, re.I):
                            summary, _ = await asyncio.to_thread(schedule_reply, self._service, caller, facility or (last_facility if last_facility != "*" else None), locale)
                            instructions += "\nCurrent renter's booking records:\n" + summary
                    await self._runtime.send_message(session_id, message_id, instructions + "\n\n" + text)
                    reply_task = asyncio.create_task(self._runtime.wait_for_reply(session_id, message_id, timeout))
                    stop_task = asyncio.create_task(stop.wait())
                    await asyncio.wait((reply_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
                if not stop.is_set() and reply_task is not None:
                    return self._finish(caller, run_id, reply_task.result(), locale)
            if not stop.is_set() and room_reference is not None:
                return await self._create_explicit_income_draft(caller, run_id, session_id, message_id, room_reference, locale)
            if submitted:
                interrupt_attempted = True
                await self._runtime.interrupt(session_id)
            recovered = self._recover_facility_draft(caller, run_id, locale=locale)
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
            recovered = self._recover_facility_draft(caller, run_id, locale=locale)
            if recovered is not None:
                return recovered
            code = exc.code if isinstance(exc, (DomainError, OpenCodeError)) else "runtime_unavailable"
            if isinstance(exc, TimeoutError):
                code = "runtime_timeout"
            logging.getLogger(__name__).warning("Agent run %s failed: %s (%s)", run_id, code, type(exc).__name__)
            return self._service.complete_run(run_id=run_id, status="failed", error_code=code)
        finally:
            pending = [task for task in (reply_task, stop_task) if task is not None]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._running.pop(run_id, None)

    async def _create_explicit_income_draft(
        self, caller: CallerContext, run_id: str, session_id: str, message_id: str, reference: str, locale: str,
    ) -> dict:
        room = self._service.catalog.resolve_room_reference(reference)
        if room is None:
            return self._service.complete_run(
                run_id=run_id, status="completed",
                result={"text": (f"Room {reference} was not found. Use the full room ID from the listings." if locale == "en"
                                 else f"目录中找不到房源 {reference}。请使用房源列表中的完整编号。"), "cards": []},
            )

        binding = self._service.resolve_runtime_session(session_id)
        if binding is None or binding["user_id"] != caller.user_id:
            return self._service.complete_run(run_id=run_id, status="failed", error_code="runtime_unavailable")
        agent = CallerContext(
            actor_type="agent", user_id=caller.user_id,
            principal=f"agent:{binding['agent_profile_id']}:user:{caller.user_id}",
            agent_profile_id=binding["agent_profile_id"], conversation_id=binding["conversation_id"],
            runtime_session_id=session_id, trace_id=caller.trace_id,
        )
        room_id = room["roomId"]
        try:
            _, request = await asyncio.to_thread(
                self._service.create_request, caller=agent, action=RequestAction.income_precheck,
                target={"roomId": room_id}, operation_id=f"income_{run_id}",
            )
        except DomainError as exc:
            return self._service.complete_run(
                run_id=run_id, status="failed", error_code=exc.code,
                result={"text": exc.message, "cards": []},
            )
        try:
            await self._runtime.remember_income_draft(session_id, message_id, room_id, request.requestId)
        except (OpenCodeError, TimeoutError):
            pass  # The verified session context is optional; the persisted draft and card are authoritative.
        if request.nextAction == NextAction.open_confirm_card:
            message = (f"Review room {room_id} on the confirmation card, then prove eligibility with your wallet."
                       if locale == "en" else f"请在确认卡上核对房源 {room_id}，确认后在钱包中完成出证。")
        else:
            message = (f"Check the request status for room {room_id}." if locale == "en"
                       else f"请查看房源 {room_id} 的申请状态。")
        waiting = request.waitReason != WaitReason.none
        return self._service.complete_run(
            run_id=run_id, status="waiting" if waiting else "completed", wait_reason=request.waitReason,
            result={
                "text": message,
                "cards": [_request_card(request)],
            },
        )

    def _recover_facility_draft(self, caller: CallerContext, run_id: str, *, settled: bool = False, locale: str | None = None) -> dict | None:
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
            if locale is None:
                with self._service.db.read() as conn:
                    row = conn.execute("SELECT reply_locale FROM conversation_runs WHERE run_id=? AND user_id=?",
                                       (run_id, caller.user_id)).fetchone()
                locale = row["reply_locale"] if row else None
            card = request.model_dump(exclude={"ok", "data", "contractVersion"}, mode="json")
            return self._service.complete_run(
                run_id=run_id, status="waiting" if request.waitReason != WaitReason.none else "completed",
                wait_reason=request.waitReason, reconcile_facility=settled,
                result={"text": ("Open the confirmation card to check the facility and time slot." if locale == "en"
                                 else "请打开确认卡核对设施和预约时段。"), "cards": [card]},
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

    def _finish(self, caller: CallerContext, run_id: str, reply: Reply, locale: str = "en") -> dict:
        recovered = self._recover_facility_draft(caller, run_id, locale=locale)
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
            cards.append(_request_card(request))
            if request.waitReason != WaitReason.none:
                wait_reason = request.waitReason

        text = reply.text
        if wait_reason == WaitReason.waiting_user and any(
            card["nextAction"] == NextAction.open_confirm_card.value for card in cards
        ):
            text = (
                ("Open the confirmation card to check the facility and time slot." if locale == "en"
                                 else "请打开确认卡核对设施和预约时段。")
                if any(card["action"] == RequestAction.facility_booking.value for card in cards)
                else ("Review the room and purpose on the confirmation card, then submit proof with your wallet."
                      if locale == "en" else "请在确认卡核对房源和用途，确认后在钱包中完成出证。")
            )
        if (reply.failed or not text.strip()) and not cards:
            return self._service.complete_run(run_id=run_id, status="failed", error_code="runtime_reply_failed")
        return self._service.complete_run(
            run_id=run_id,
            status="waiting" if wait_reason != WaitReason.none else "completed",
            wait_reason=wait_reason,
            result={"text": text, "cards": cards},
        )
