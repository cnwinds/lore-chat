from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import asdict, is_dataclass

from app.config import Settings
from app.engine.agent.events import (
    assistant_visible_set,
    done,
    inject_deferred,
    model_selected,
    parallel_batch_end,
    parallel_batch_start,
    text_delta,
    think_delta,
    tool_progress,
    tool_start,
    user_inject,
)
from app.engine.agent.solicitation import parse_plaintext_solicitation
from app.engine.chat.turn_inject import PendingInject, TurnInjectBroker
from app.engine.agent.run_report import AgentRunReport
from app.engine.agent.tool_events import emit_tool_result_sse
from app.engine.agent.tools import (
    PARALLELIZABLE_TOOLS,
    resolve_tool_label,
    ToolRegistry,
    can_parallelize,
)
from app.engine.agent.tool_progress import ToolProgressExecutor
from app.engine.source_key import extend_sources
from app.engine.agent.prompt_parts import tag
from app.engine.usage.context import usage_context
from app.engine.usage.request_capture import request_capture_context
from app.engine.visible_text import VisibleTextStream, strip_protocol_markup
from app.logging_config import get_logger
from app.models.llm import ChatWithToolsResult, LLMClient, ToolCall

_log = get_logger("agent.tool_loop")

_LIMIT_MSG = "（已达工具调用上限，以上为目前能给出的结论。）"
_NON_SERIALIZABLE_KEYS = frozenset({"hits", "ingest_result"})


def _channel_instance_id(tools, conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    convs = getattr(tools, "conversations", None)
    if convs is None:
        return None
    try:
        row = convs.get(conversation_id)
    except (KeyError, AttributeError, TypeError):
        return None
    return (row or {}).get("channel_instance_id") or (row or {}).get("api_key_id")


def tool_awaits_user(out: dict) -> bool:
    """工具结果是否要求本轮停下来等用户（ask_user / sandbox_confirm）。"""
    if out.get("awaiting_user") or out.get("awaiting_confirm"):
        return True
    qid = out.get("question_id")
    options = out.get("options")
    return bool(qid) and isinstance(options, list) and len(options) > 0


def tool_not_offered_result(name: str) -> dict:
    return {
        "summary": f"本回合未提供该工具：{name}",
        "sources": [],
        "error": "tool_not_offered",
    }


def tool_stops_loop(out: dict) -> str | None:
    """工具结果是否结束本轮循环；返回 stop_reason，否则 None。"""
    if tool_awaits_user(out):
        return "awaiting_user"
    if out.get("end_turn"):
        return "handoff"
    return None


class AgentToolLoop:
    """LLM 多轮工具循环与 SSE 事件生成（deep module）；Orchestrator 只做会话上下文 adapter。"""

    def __init__(self, settings: Settings, llm: LLMClient, tools: ToolRegistry):
        self.settings = settings
        self.llm = llm
        self.tools = tools
        self._tool_progress = ToolProgressExecutor(tools.execute)

    async def stream(
        self,
        messages: list[dict],
        *,
        tools_for_run: list[dict],
        conversation_id: str | None,
        active_doc_path: str | None,
        started_at: float | None = None,
        turn_id: str | None = None,
        run_id: str | None = None,
        inject_broker: TurnInjectBroker | None = None,
        on_inject_applied=None,
    ) -> AsyncIterator[str]:
        start = started_at if started_at is not None else time.monotonic()
        run_id = run_id or uuid.uuid4().hex[:8]
        all_sources: list[dict] = []
        tool_call_count = 0
        llm_rounds = 0
        tool_active_doc_path = active_doc_path
        report = AgentRunReport(
            layer="agent",
            stop_reason="unknown",
            conversation_id=conversation_id,
            turn_id=turn_id,
            run_id=run_id,
            tool_limit=self.settings.agent_max_tool_calls,
        )
        offered_tool_names = frozenset(
            d["function"]["name"] for d in tools_for_run
        )
        _log.info(
            "agent run start cid=%s turn_id=%s run_id=%s tool_limit=%d",
            conversation_id or "-",
            turn_id or "-",
            run_id,
            self.settings.agent_max_tool_calls,
        )

        try:
            while tool_call_count < self.settings.agent_max_tool_calls:
                llm_rounds += 1
                result: ChatWithToolsResult | None = None
                text_out = VisibleTextStream()
                think_out = VisibleTextStream()
                with request_capture_context(
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    round=llm_rounds,
                ), usage_context(
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    channel_instance_id=_channel_instance_id(
                        self.tools, conversation_id
                    ),
                ):
                    stream_iter = iter(
                        self.llm.stream_chat_with_tools(
                            messages, tools_for_run, big=True
                        )
                    )
                    sentinel = object()
                    while True:
                        chunk = await asyncio.to_thread(next, stream_iter, sentinel)
                        if chunk is sentinel:
                            break
                        if (
                            chunk.model_name
                            and chunk.result is None
                            and not chunk.text_delta
                            and not chunk.think_delta
                        ):
                            yield model_selected(
                                chunk.model_name,
                                candidate_id=chunk.candidate_id,
                                failover=bool(chunk.failover),
                                skipped=chunk.skipped,
                            )
                        if chunk.think_delta:
                            for piece in think_out.push(chunk.think_delta):
                                yield think_delta(piece)
                        if chunk.text_delta:
                            for piece in text_out.push(chunk.text_delta):
                                yield text_delta(piece)
                        if chunk.result is not None:
                            result = chunk.result
                    for piece in think_out.flush():
                        yield think_delta(piece)
                    for piece in text_out.flush():
                        yield text_delta(piece)
                    if result is not None:
                        cleaned = strip_protocol_markup(result.content or "")
                        result = ChatWithToolsResult(
                            content=cleaned or None,
                            tool_calls=result.tool_calls,
                        )
                if result is None:
                    report.stop_reason = "llm_stream_incomplete"
                    report.detail = f"round={llm_rounds} no ChatWithToolsResult"
                    break
                if not result.content and not result.tool_calls:
                    _log.warning(
                        "agent llm round empty content=%r tool_calls=0 messages=%d round=%d",
                        result.content,
                        len(messages),
                        llm_rounds,
                    )
                result, stripped = self._promote_plaintext_solicitation(
                    result, offered_tool_names=offered_tool_names
                )
                if stripped is not None:
                    yield assistant_visible_set(stripped)
                if result.tool_calls:
                    report.last_tool_names = [tc.name for tc in result.tool_calls]
                    turn_outputs: list[tuple[ToolCall, dict, int]] = []
                    stop_reason = None
                    batches = self._split_batches(result.tool_calls)
                    for batch in batches:
                        names = [tc.name for tc in batch]
                        if (
                            len(batch) > 1
                            and self.settings.agent_parallel_tools
                            and can_parallelize(names)
                        ):
                            batch_outputs: list[tuple[ToolCall, dict, int]] = []
                            async for ev, entry in self._run_parallel_batch(
                                batch,
                                active_doc_path=tool_active_doc_path,
                                conversation_id=conversation_id,
                                offered_tool_names=offered_tool_names,
                            ):
                                yield ev
                                if entry is not None:
                                    batch_outputs.append(entry)
                                    turn_outputs.append(entry)
                                    extend_sources(
                                        all_sources, entry[1].get("sources", [])
                                    )
                            for _, out, _ in batch_outputs:
                                reason = tool_stops_loop(out)
                                if reason:
                                    stop_reason = reason
                                    break
                            if stop_reason:
                                break
                        else:
                            for tc in batch:
                                yield tool_start(
                                    tc.id,
                                    tc.name,
                                    resolve_tool_label(tc.name, tc.arguments),
                                    tc.arguments,
                                )
                                out = None
                                duration_ms = 0
                                async for kind, payload in self._execute_tool_stream(
                                    tc,
                                    active_doc_path=tool_active_doc_path,
                                    conversation_id=conversation_id,
                                    offered_tool_names=offered_tool_names,
                                ):
                                    if kind == "progress":
                                        yield tool_progress(
                                            tc.id,
                                            tc.name,
                                            payload.get("message", ""),
                                            **{
                                                k: v
                                                for k, v in payload.items()
                                                if k != "message"
                                            },
                                        )
                                    else:
                                        out, duration_ms = payload
                                assert out is not None
                                yield emit_tool_result_sse(tc, out, duration_ms)
                                turn_outputs.append((tc, out, duration_ms))
                                extend_sources(all_sources, out.get("sources", []))
                                reason = tool_stops_loop(out)
                                if reason:
                                    stop_reason = reason
                                    break
                        if stop_reason:
                            break

                    self._append_tool_turn(messages, result, turn_outputs)
                    tool_call_count += len(turn_outputs)
                    if stop_reason:
                        report.stop_reason = stop_reason
                        break
                    async for ev in self._drain_injects(
                        messages,
                        turn_id=turn_id,
                        inject_broker=inject_broker,
                        on_inject_applied=on_inject_applied,
                    ):
                        yield ev
                    continue

                report.stop_reason = (
                    "assistant_reply_empty"
                    if not (result.content or "").strip()
                    else "assistant_reply"
                )
                break
            else:
                report.stop_reason = "tool_call_limit"
                yield text_delta(_LIMIT_MSG)

            async for ev in self._defer_remaining_injects(
                turn_id=turn_id, inject_broker=inject_broker
            ):
                yield ev

            duration_ms = int((time.monotonic() - start) * 1000)
            report.done_emitted = True
            yield done(all_sources, duration_ms)
        except asyncio.CancelledError:
            report.stop_reason = "cancelled"
            report.detail = "asyncio.CancelledError during agent loop"
            raise
        except Exception as e:
            report.stop_reason = "error"
            report.detail = str(e)
            raise
        finally:
            report.llm_rounds = llm_rounds
            report.tool_calls_total = tool_call_count
            report.duration_ms = int((time.monotonic() - start) * 1000)
            if report.stop_reason == "unknown":
                if report.done_emitted:
                    report.stop_reason = "done_emitted"
                else:
                    report.stop_reason = "consumer_aborted"
                    report.detail = "SSE consumer closed before done event"
            level = (
                logging.WARNING
                if report.stop_reason
                in (
                    "cancelled",
                    "consumer_aborted",
                    "llm_stream_incomplete",
                    "error",
                    "assistant_reply_empty",
                )
                else logging.INFO
            )
            report.emit(_log, level=level)

    @staticmethod
    def _promote_plaintext_solicitation(
        result: ChatWithToolsResult,
        *,
        offered_tool_names: frozenset[str] | None = None,
    ) -> tuple[ChatWithToolsResult, str | None]:
        """If the model wrote a 征询 into prose, turn it into ask_user.

        Only when this round has no tool calls (or already called ask_user):
        mixed tool rounds keep their text so a later round can still ask.
        """
        parsed = parse_plaintext_solicitation(result.content or "")
        if parsed is None:
            return result, None
        if offered_tool_names is not None and "ask_user" not in offered_tool_names:
            return result, None
        has_ask = any(tc.name == "ask_user" for tc in result.tool_calls)
        if result.tool_calls and not has_ask:
            return result, None
        stripped = parsed.remainder
        if has_ask:
            _log.info(
                "stripped plaintext solicitation duplicated beside ask_user"
            )
            return (
                ChatWithToolsResult(
                    content=stripped or None,
                    tool_calls=result.tool_calls,
                ),
                stripped,
            )
        synth = ToolCall(
            id=f"ask-{uuid.uuid4().hex[:10]}",
            name="ask_user",
            arguments={
                "question": parsed.question,
                "options": parsed.options,
                "multi_select": parsed.multi_select,
            },
        )
        _log.info(
            "promoted plaintext solicitation to ask_user question=%s options=%d",
            parsed.question[:80],
            len(parsed.options),
        )
        return (
            ChatWithToolsResult(content=stripped or None, tool_calls=[synth]),
            stripped,
        )

    def _split_batches(self, tool_calls: list[ToolCall]) -> list[list[ToolCall]]:
        if not self.settings.agent_parallel_tools:
            return [[tc] for tc in tool_calls]

        batches: list[list[ToolCall]] = []
        parallel_group: list[ToolCall] = []
        max_parallel = self.settings.agent_max_parallel

        def flush_parallel() -> None:
            nonlocal parallel_group
            if not parallel_group:
                return
            for i in range(0, len(parallel_group), max_parallel):
                batches.append(parallel_group[i : i + max_parallel])
            parallel_group = []

        for tc in tool_calls:
            if tc.name in PARALLELIZABLE_TOOLS:
                parallel_group.append(tc)
            else:
                flush_parallel()
                batches.append([tc])
        flush_parallel()
        return batches

    async def _execute_tool(
        self,
        tc: ToolCall,
        *,
        active_doc_path: str | None = None,
        conversation_id: str | None = None,
        offered_tool_names: frozenset[str] | None = None,
    ) -> tuple[dict, int]:
        if offered_tool_names is not None and tc.name not in offered_tool_names:
            return tool_not_offered_result(tc.name), 0
        return await self._tool_progress.run(
            tc,
            active_doc_path=active_doc_path,
            conversation_id=conversation_id,
        )

    async def _execute_tool_stream(
        self,
        tc: ToolCall,
        *,
        active_doc_path: str | None = None,
        conversation_id: str | None = None,
        offered_tool_names: frozenset[str] | None = None,
    ) -> AsyncIterator[tuple[str, object]]:
        if offered_tool_names is not None and tc.name not in offered_tool_names:
            yield "result", (tool_not_offered_result(tc.name), 0)
            return
        async for item in self._tool_progress.stream(
            tc,
            active_doc_path=active_doc_path,
            conversation_id=conversation_id,
        ):
            yield item

    async def _run_parallel_batch(
        self,
        batch: list[ToolCall],
        *,
        active_doc_path: str | None = None,
        conversation_id: str | None = None,
        offered_tool_names: frozenset[str] | None = None,
    ) -> AsyncIterator[tuple[str, tuple[ToolCall, dict, int] | None]]:
        batch_id = uuid.uuid4().hex[:8]
        batch_start = time.monotonic()
        yield parallel_batch_start(batch_id, [tc.name for tc in batch]), None

        for tc in batch:
            yield tool_start(
                tc.id, tc.name, resolve_tool_label(tc.name, tc.arguments), tc.arguments
            ), None

        # 合并各工具 stream：进度按 tool_call_id 推送，完成即出 tool_result（不必等整批）
        merge_q: asyncio.Queue[
            tuple[ToolCall, str, object] | None
        ] = asyncio.Queue()

        async def run_one(tc: ToolCall) -> None:
            try:
                async for kind, payload in self._execute_tool_stream(
                    tc,
                    active_doc_path=active_doc_path,
                    conversation_id=conversation_id,
                    offered_tool_names=offered_tool_names,
                ):
                    await merge_q.put((tc, kind, payload))
            except asyncio.CancelledError:
                # CancelledError 不是 Exception；不投递 result 会让合并循环永远等剩余工具
                err = {
                    "summary": "工具已取消",
                    "sources": [],
                    "error": "cancelled",
                }
                merge_q.put_nowait((tc, "result", (err, 0)))
                raise
            except Exception as e:
                # 保证合并循环能收到结果，避免整批挂死
                err = {
                    "summary": f"工具执行失败：{e}",
                    "sources": [],
                    "error": str(e),
                }
                await merge_q.put((tc, "result", (err, 0)))

        tasks = [asyncio.create_task(run_one(tc)) for tc in batch]
        remaining = len(batch)
        try:
            while remaining > 0:
                item = await merge_q.get()
                if item is None:
                    continue
                tc, kind, payload = item
                if kind == "progress":
                    assert isinstance(payload, dict)
                    yield (
                        tool_progress(
                            tc.id,
                            tc.name,
                            payload.get("message", ""),
                            **{k: v for k, v in payload.items() if k != "message"},
                        ),
                        None,
                    )
                else:
                    out, duration_ms = payload  # type: ignore[misc]
                    yield emit_tool_result_sse(tc, out, duration_ms), (
                        tc,
                        out,
                        duration_ms,
                    )
                    remaining -= 1
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        batch_duration = int((time.monotonic() - batch_start) * 1000)
        yield parallel_batch_end(batch_id, batch_duration), None

    async def _drain_injects(
        self,
        messages: list[dict],
        *,
        turn_id: str | None,
        inject_broker: TurnInjectBroker | None,
        on_inject_applied,
    ) -> AsyncIterator[str]:
        if not turn_id or inject_broker is None:
            return
        pending = inject_broker.drain(turn_id)
        for item in pending:
            content = self._format_inject_content(item)
            msg: dict = {"role": "user", "content": content}
            tag(msg, "inject", label="插话", text=content)
            if item.attachments:
                from pathlib import Path

                from app.models.media import attachment_is_video
                from app.models.vision import attachment_is_image

                kb = Path(self.settings.kb_path)
                media_atts = [
                    p
                    for p in item.attachments
                    if attachment_is_image(p, kb_path=kb)
                    or attachment_is_video(p, kb_path=kb)
                ]
                if media_atts:
                    msg["attachments"] = media_atts
            messages.append(msg)
            message_id = None
            if on_inject_applied is not None:
                message_id = on_inject_applied(item)
            yield user_inject(
                item.inject_id,
                item.text,
                message_id=message_id,
                client_message_id=item.client_message_id,
                doc_context=item.doc_context,
                primary_doc=item.primary_doc,
                attachments=item.attachments,
            )

    async def _defer_remaining_injects(
        self,
        *,
        turn_id: str | None,
        inject_broker: TurnInjectBroker | None,
    ) -> AsyncIterator[str]:
        if not turn_id or inject_broker is None:
            return
        for item in inject_broker.drain(turn_id):
            yield inject_deferred(item.inject_id)

    def _format_inject_content(self, item: PendingInject) -> str:
        from pathlib import Path

        from app.models.media import attachment_is_video
        from app.models.vision import attachment_is_image

        parts: list[str] = []
        docs = item.doc_context or []
        if docs:
            labels = []
            for d in docs:
                if isinstance(d, dict):
                    labels.append(str(d.get("path") or d))
                else:
                    labels.append(str(d))
            parts.append("（补充文档上下文：" + "、".join(labels) + "）")
        if item.attachments:
            kb = Path(self.settings.kb_path)
            non_media = [
                p
                for p in item.attachments
                if not attachment_is_image(p, kb_path=kb)
                and not attachment_is_video(p, kb_path=kb)
            ]
            if non_media:
                parts.append("（附件：" + "、".join(non_media) + "）")
        parts.append(item.text)
        return "\n\n".join(parts)

    def _append_tool_turn(
        self,
        messages: list[dict],
        result: ChatWithToolsResult,
        outputs: list[tuple[ToolCall, dict, int]],
    ) -> None:
        # 仅写入已执行的 tool_calls（征询中途停下时可能只跑了部分）
        executed = [tc for tc, _, _ in outputs]
        names = "、".join(tc.name for tc in executed)
        assistant_msg: dict = {
            "role": "assistant",
            "content": result.content,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                    },
                }
                for tc in executed
            ],
        }
        tag(
            assistant_msg,
            "tool_call",
            label=f"调用 {names}",
            text=str(result.content or ""),
        )
        messages.append(assistant_msg)
        viewed: list[str] = []
        for tc, out, _ in outputs:
            body = self._serialize_tool_output(out)
            tool_msg: dict = {
                "role": "tool",
                "tool_call_id": tc.id,
                "content": body,
            }
            tag(tool_msg, "tool_result", label=f"结果 {tc.name}", text=body)
            messages.append(tool_msg)
            for p in out.get("view_images") or []:
                if isinstance(p, str) and p not in viewed:
                    viewed.append(p)
        if viewed:
            messages.append(self._media_view_message(viewed))

    @staticmethod
    def _media_view_message(paths: list[str]) -> dict:
        # tool 消息只能放文字，图片只能挂在随后的 user 消息上；须写明不是主人发言
        content = "【查看图片】工具取回的图片，不是主人发言：\n" + "\n".join(
            f"- {p}" for p in paths
        )
        msg: dict = {"role": "user", "content": content, "attachments": list(paths)}
        return tag(msg, "tool_result", label="查看图片", text=content)

    @staticmethod
    def _serialize_tool_output(out: dict) -> str:
        payload = {k: v for k, v in out.items() if k not in _NON_SERIALIZABLE_KEYS}
        return json.dumps(payload, ensure_ascii=False, default=_json_default)


def _json_default(obj: object) -> object:
    """兜底：dataclass（如遗漏的 Hit）转为 dict，避免整轮 agent 中断。"""
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")
