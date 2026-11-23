"""会话只读文本投影：归档稿 / LLM history / 索引正文 / context excerpt。"""

from __future__ import annotations

from collections.abc import Iterable

from app.engine.sandbox.result_text import format_workspace_outputs
from app.engine.visible_text import strip_protocol_markup

# 写入/改写知识库或会话附件的工具：其 sources/attachments 才算「本轮产出」
_TURN_OUTPUT_TOOLS = frozenset(
    {
        "write_doc",
        "write_kb_file",
        "generate_image",
        "summarize_conversation",
        "publish_from_sandbox",
        "move_entry",
        "edit_doc",
    }
)

# 执行结束时探测过 /workspace 新写文件的沙箱工具（结果带 workspace_outputs）
_SANDBOX_OUTPUT_TOOLS = frozenset({"sandbox_run", "sandbox_stop"})
# 每次命令最多 20 条，一轮多次命令合并后仍要限长，否则每轮 history 都背着长清单
_SANDBOX_OUTPUTS_MAX = 30
# 最近几条带附件的用户消息把附件交给物化层（按模型能力送图或写路径）；更早的只留路径，
# 否则长会话每次请求都要重发全部图片
_LIVE_ATTACHMENT_MESSAGES = 3


class ConversationTranscript:
    """从 conv dict 投影文本视图（不碰 SQLite）。"""

    @classmethod
    def _message_transcript_line(cls, msg: dict) -> str:
        role = msg.get("role")
        if role == "user":
            text = (msg.get("text") or "").strip()
            return f"【用户】{text}" if text else ""
        if role == "assistant":
            parts: list[str] = []
            text = cls.assistant_content(msg)
            if text:
                parts.append(f"【助手】{text}")
            parts.extend(cls.iter_kb_web_sources(msg))
            return "\n".join(parts)
        return ""

    @classmethod
    def iter_segments(cls, conv: dict, *, max_chars: int) -> Iterable[dict]:
        batch: list[dict] = []
        used = 0
        for msg in conv.get("messages", []):
            if msg.get("role") not in ("user", "assistant"):
                continue
            piece = cls._message_transcript_line(msg)
            if not piece:
                continue
            plen = len(piece)
            if batch and used + plen > max_chars:
                yield {
                    "messages": batch,
                    "first_message_id": batch[0]["id"],
                    "last_message_id": batch[-1]["id"],
                    "text": "\n\n".join(cls._message_transcript_line(m) for m in batch),
                }
                batch, used = [], 0
            batch.append(msg)
            used += plen + 2
        if batch:
            yield {
                "messages": batch,
                "first_message_id": batch[0]["id"],
                "last_message_id": batch[-1]["id"],
                "text": "\n\n".join(cls._message_transcript_line(m) for m in batch),
            }

    @classmethod
    def full(cls, conv: dict, *, max_chars: int = 60000) -> str:
        """整段会话稿：用于归档总结（通读全文，不做轮次截断，仅总长兜底）。"""
        lines: list[str] = []
        for msg in conv.get("messages", []):
            role = msg.get("role")
            if role == "user":
                text = (msg.get("text") or "").strip()
                if text:
                    lines.append(f"【用户】{text}")
            elif role == "assistant":
                text = cls.assistant_content(msg)
                if text:
                    lines.append(f"【助手】{text}")
                for src in cls.iter_kb_web_sources(msg):
                    lines.append(src)
        text = "\n\n".join(lines)
        if len(text) > max_chars:
            text = text[-max_chars:]
        return text

    @classmethod
    def indexable_text(cls, conv: dict, *, max_chars: int = 20000) -> str:
        """会话可检索正文（喂给全文索引）：仅用户与助手文字，去掉工具噪声。"""
        lines: list[str] = []
        for msg in conv.get("messages", []):
            role = msg.get("role")
            if role == "user":
                text = (msg.get("text") or "").strip()
                if text:
                    lines.append(text)
            elif role == "assistant":
                text = cls.assistant_content(msg)
                if text:
                    lines.append(text)
        text = "\n\n".join(lines)
        return text[:max_chars] if len(text) > max_chars else text

    @staticmethod
    def iter_kb_web_sources(msg: dict) -> list[str]:
        out: list[str] = []
        for src in msg.get("sources") or []:
            st = src.get("type")
            if st == "web" or st == "search":
                title = src.get("title") or src.get("url") or ""
                snippet = (src.get("snippet") or "").strip()
                if title:
                    out.append(f"（来源：{title}）{snippet}".strip())
            elif st == "kb":
                path = src.get("path")
                if path:
                    out.append(f"（本地：{path}）")
        return out

    @staticmethod
    def assistant_content(msg: dict) -> str:
        if msg.get("text"):
            return strip_protocol_markup(str(msg["text"]).strip())
        parts: list[str] = []
        for block in msg.get("timeline") or []:
            if block.get("type") == "text" and block.get("content"):
                part = strip_protocol_markup(str(block["content"]).strip())
                if part:
                    parts.append(part)
        return "\n\n".join(parts)

    @classmethod
    def turn_output_paths(cls, msg: dict) -> list[str]:
        """本轮写入/改写的 KB 相对路径（去重保序）；不含检索命中。"""
        out: list[str] = []
        seen: set[str] = set()

        def add_path(path: object) -> None:
            if not isinstance(path, str):
                return
            p = path.replace("\\", "/").lstrip("/").strip()
            if not p or p in seen:
                return
            seen.add(p)
            out.append(p)

        # 消息级 attachments：finalize 后的权威列表（生图/SVG 等）
        for p in msg.get("attachments") or []:
            add_path(p)

        def walk_write_tools(blocks: object) -> None:
            if not isinstance(blocks, list):
                return
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "parallel":
                    walk_write_tools(block.get("children"))
                    continue
                if block.get("type") != "tool":
                    continue
                if block.get("tool") not in _TURN_OUTPUT_TOOLS:
                    continue
                if block.get("status") != "done":
                    continue
                for p in block.get("attachments") or []:
                    add_path(p)
                for src in block.get("sources") or []:
                    if isinstance(src, dict) and src.get("type") == "kb":
                        add_path(src.get("path"))
                add_path(block.get("path"))
                add_path(block.get("rel_path"))

        walk_write_tools(msg.get("timeline"))
        return out

    @classmethod
    def turn_sandbox_outputs(cls, msg: dict) -> dict:
        """本轮沙箱命令在 /workspace 新写或改写、尚未入库的文件（按路径去重，保留最新大小）。"""
        sizes: dict[str, int] = {}
        truncated = False

        def walk(blocks: object) -> None:
            nonlocal truncated
            if not isinstance(blocks, list):
                return
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "parallel":
                    walk(block.get("children"))
                    continue
                if block.get("type") != "tool" or block.get("tool") not in _SANDBOX_OUTPUT_TOOLS:
                    continue
                outputs = block.get("workspace_outputs")
                if not isinstance(outputs, dict):
                    continue
                truncated = truncated or bool(outputs.get("truncated"))
                for f in outputs.get("files") or []:
                    if isinstance(f, dict) and isinstance(f.get("path"), str) and f["path"]:
                        sizes[f["path"]] = f.get("size")

        walk(msg.get("timeline"))
        files = [{"path": p, "size": s} for p, s in sizes.items()]
        if len(files) > _SANDBOX_OUTPUTS_MAX:
            files, truncated = files[:_SANDBOX_OUTPUTS_MAX], True
        return {"files": files, "truncated": truncated}

    @classmethod
    def format_turn_outputs(
        cls, paths: list[str], sandbox_outputs: dict | None = None
    ) -> str:
        sections: list[str] = []
        if paths:
            sections.append("\n".join(f"- {p}" for p in paths))
        sandbox_section = format_workspace_outputs(sandbox_outputs)
        if sandbox_section:
            sections.append(sandbox_section)
        if not sections:
            return ""
        return "【本轮产出】\n" + "\n".join(sections)

    @classmethod
    def solicitation_for_history(cls, msg: dict) -> str:
        """ask_user / 沙箱确认投影进下一轮 history；正文可能为空，不能丢征询。"""
        notes: list[str] = []

        def walk(blocks: object) -> None:
            if not isinstance(blocks, list):
                return
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "parallel":
                    walk(block.get("children"))
                    continue
                if block.get("type") != "tool":
                    continue
                tool = block.get("tool")
                is_ask = tool == "ask_user"
                is_sandbox_q = tool == "sandbox_run" and (
                    block.get("question") or block.get("question_id")
                )
                if not (is_ask or is_sandbox_q):
                    continue
                question = str(block.get("question") or "").strip()
                if not question:
                    continue
                lines = [f"已通过 ask_user 向用户提问：{question}"]
                labels: list[str] = []
                for option in block.get("options") or []:
                    if isinstance(option, dict):
                        label = str(option.get("label") or "").strip()
                        if label:
                            labels.append(label)
                if labels:
                    lines.append("可选：" + "；".join(labels))
                chosen = str(block.get("choice_resolved") or "").strip()
                if chosen:
                    lines.append(f"已选择：{chosen}")
                notes.append("\n".join(lines))

        walk(msg.get("timeline"))
        return "\n\n".join(notes)

    @classmethod
    def llm_assistant_content(cls, msg: dict) -> str:
        """喂给下一轮 LLM 的助手内容：正文 + 征询 + 确定性本轮产出路径。"""
        text = cls.assistant_content(msg)
        ask = cls.solicitation_for_history(msg)
        footer = cls.format_turn_outputs(
            cls.turn_output_paths(msg), cls.turn_sandbox_outputs(msg)
        )
        parts = [p for p in (text, ask, footer) if p]
        return "\n\n".join(parts)

    @classmethod
    def last_tool_blocks(cls, conv: dict) -> list[dict]:
        """最近一条带工具时间线的助手消息的工具块（并行批次已拍平）。

        供 read_last_tool_results 按需取回上一轮工具/检索原文；
        历史注入本身只带正文摘要，不含这些块。
        """
        for msg in reversed(conv.get("messages", [])):
            if msg.get("role") != "assistant":
                continue
            blocks: list[dict] = []

            def walk(items, out: list[dict]) -> None:
                for b in items or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "parallel":
                        walk(b.get("children"), out)
                        continue
                    if b.get("type") == "tool":
                        out.append(b)

            walk(msg.get("timeline"), blocks)
            if blocks:
                return blocks
        return []

    @classmethod
    def llm_history(
        cls,
        conv: dict,
        *,
        max_turns: int = 20,
        max_chars: int = 32000,
        responding_role_id: str | None = None,
    ) -> list[dict]:
        """将已保存的对话转为 LLM 多轮 messages（不含本轮尚未保存的用户消息）。

        按应者重映射：同伴入站包成 user；应者自己的 assistant 仍是 assistant。
        用户消息的附件跟着消息走（`attachments`），由物化层按模型能力决定送图还是写路径。
        """
        from app.engine.rooms.types import format_peer_message

        responding = (responding_role_id or conv.get("responding_role_id") or "").strip()
        candidates: list[dict] = []
        for msg in conv.get("messages", []):
            role = msg.get("role")
            speaker_kind = (msg.get("speaker_kind") or "").strip()
            speaker_id = (msg.get("speaker_id") or "").strip()
            if role == "assistant":
                text = cls.llm_assistant_content(msg)
                if text:
                    candidates.append({"role": "assistant", "content": text})
            elif role == "user":
                text = (msg.get("text") or "").strip()
                attachments = (
                    []
                    if speaker_kind in ("role", "system")
                    else cls._message_attachments(msg)
                )
                if not text and not attachments:
                    continue
                if speaker_kind == "role":
                    if responding and speaker_id == responding:
                        candidates.append({"role": "assistant", "content": text})
                    else:
                        candidates.append(
                            {
                                "role": "user",
                                "content": format_peer_message(
                                    from_name=msg.get("speaker_name") or speaker_id,
                                    from_role_id=speaker_id,
                                    text=text,
                                ),
                            }
                        )
                elif speaker_kind == "system":
                    candidates.append(
                        {"role": "user", "content": f"【系统通知】\n\n{text}"}
                    )
                else:
                    item: dict = {"role": "user", "content": text}
                    if attachments:
                        item["attachments"] = attachments
                    candidates.append(item)

        user_indices = [i for i, m in enumerate(candidates) if m["role"] == "user"]
        if len(user_indices) > max_turns:
            candidates = candidates[user_indices[-max_turns] :]
        cls._retire_old_attachments(candidates)

        while candidates:
            total = sum(len(m["content"]) for m in candidates)
            if total <= max_chars:
                break
            candidates.pop(0)
        return candidates

    @staticmethod
    def _message_attachments(msg: dict) -> list[str]:
        return [
            p
            for p in msg.get("attachments") or []
            if isinstance(p, str) and p.strip()
        ]

    @staticmethod
    def _retire_old_attachments(messages: list[dict]) -> None:
        """超出最近几条的附件折成路径写进正文：模型仍知道发过什么，只是不再随请求重发。"""
        live = 0
        for m in reversed(messages):
            paths = m.get("attachments")
            if not paths:
                continue
            if live < _LIVE_ATTACHMENT_MESSAGES:
                live += 1
                continue
            del m["attachments"]
            note = "（较早的附件，只保留路径：" + "、".join(paths) + "）"
            m["content"] = "\n\n".join(p for p in (note, m["content"]) if p)

    @classmethod
    def render_history_blocks(cls, messages: list[dict]) -> str:
        """检查器用：把多轮 role 展开成【用户】/【助手】。

        发给模型的仍是消息 role，不把这两枚标签写进 content。
        已自带【系统通知】/【同伴消息】的正文不再套一层。
        """
        parts: list[str] = []
        for msg in messages:
            content = str(msg.get("content") or "").strip()
            if not content:
                continue
            if content.startswith("【系统通知】") or content.startswith("【同伴消息】"):
                parts.append(content)
                continue
            role = msg.get("role")
            if role == "assistant":
                title = "【助手】"
            elif role == "user":
                title = "【用户】"
            else:
                title = "【消息】"
            parts.append(f"{title}\n\n{content}")
        return "\n\n".join(parts)

    @classmethod
    def context_excerpt(cls, conv: dict, *, max_chars: int = 4000) -> str:
        lines: list[str] = []
        for msg in conv.get("messages", [])[-8:]:
            role = msg.get("role")
            if role == "user" and msg.get("text"):
                lines.append(f"用户：{msg['text']}")
            elif role == "assistant":
                text = cls.assistant_content(msg)
                if text:
                    lines.append(f"助手：{text[:800]}")
                elif msg.get("timeline"):
                    for block in msg["timeline"]:
                        if block.get("type") == "tool" and block.get("tool") in (
                            "ask_user",
                            "sandbox_run",
                        ):
                            q = block.get("question") or block.get("summary") or ""
                            if q:
                                lines.append(f"助手征询：{q}")
        text = "\n".join(lines)
        return text[:max_chars] if len(text) > max_chars else text


__all__ = ["ConversationTranscript"]
