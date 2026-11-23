"""历史里的用户附件跟着消息走：投影、按请求分配上限、选模偏好。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings
from app.engine.agent.message_builder import build_agent_messages
from app.engine.conversation.transcript import ConversationTranscript
from app.models.candidate import ModelCandidate
from app.models.llm import OpenAILLMClient
from app.models.router import NoCandidateAvailable
from tests.helpers import text_then_vision_chain

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


def _png(kb: Path, rel: str) -> str:
    p = kb / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(PNG)
    return rel


def _vision(**kw) -> ModelCandidate:
    return ModelCandidate(
        id=kw.pop("id", "v"),
        model="gpt-4o",
        api_key="k",
        base_url="https://example.com/v1",
        image=True,
        video=False,
        **kw,
    )


def _next_turn(conv: dict, user_text: str, attachments: list[str] | None = None):
    return build_agent_messages(
        user_text,
        mode="default",
        web_enabled=False,
        system_layer_text="层",
        user_memory="",
        history=ConversationTranscript.llm_history(conv),
        active_doc_path=None,
        active_doc_paths=None,
        primary_doc_path=None,
        attachments=attachments,
    )


def _image_parts(api_msg: dict) -> int:
    content = api_msg.get("content")
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if p.get("type") == "image_url")


def test_image_survives_ask_user_round_trip(tmp_path: Path):
    """上传图片 → 助手征询 → 用户选项续跑：下一轮请求里那张图仍在。"""
    rel = _png(tmp_path, "媒体/上传/2026-11/shot.png")
    conv = {
        "messages": [
            {"role": "user", "text": "你用svg重画这张图片", "attachments": [rel]},
            {
                "role": "assistant",
                "timeline": [
                    {
                        "type": "tool",
                        "tool": "ask_user",
                        "question": "要哪种精度？",
                        "options": [{"id": "a", "label": "结构级还原"}],
                        "choice_resolved": "结构级还原",
                    }
                ],
            },
        ]
    }
    messages = _next_turn(conv, "结构级还原")
    llm = OpenAILLMClient(Settings(kb_path=tmp_path))
    api, ann = llm._materialize(messages, _vision())
    history_user = next(
        (m, a) for m, a in zip(api, ann) if m["role"] == "user" and _image_parts(m)
    )
    assert history_user[1]["attachments"] == [rel]
    text = next(p["text"] for p in history_user[0]["content"] if p["type"] == "text")
    assert text == "你用svg重画这张图片"


def test_attachment_only_user_message_is_kept():
    conv = {
        "messages": [
            {"role": "user", "text": "", "attachments": ["媒体/上传/a.png"]},
            {"role": "assistant", "text": "这是一张截图。"},
        ]
    }
    history = ConversationTranscript.llm_history(conv)
    assert history[0] == {
        "role": "user",
        "content": "",
        "attachments": ["媒体/上传/a.png"],
    }


def test_only_recent_attachment_messages_stay_live():
    messages = []
    for i in range(5):
        messages.append(
            {"role": "user", "text": f"图{i}", "attachments": [f"媒体/上传/{i}.png"]}
        )
        messages.append({"role": "assistant", "text": f"收到{i}"})
    history = ConversationTranscript.llm_history({"messages": messages})
    users = [m for m in history if m["role"] == "user"]
    assert [bool(m.get("attachments")) for m in users] == [False, False, True, True, True]
    assert users[0]["content"] == "（较早的附件，只保留路径：媒体/上传/0.png）\n\n图0"
    assert users[4]["content"] == "图4"


def test_peer_and_system_messages_do_not_carry_attachments():
    conv = {
        "messages": [
            {
                "role": "user",
                "text": "同伴发来的",
                "speaker_kind": "role",
                "speaker_id": "r2",
                "attachments": ["媒体/x.png"],
            },
            {
                "role": "user",
                "text": "",
                "speaker_kind": "system",
                "attachments": ["媒体/y.png"],
            },
        ]
    }
    history = ConversationTranscript.llm_history(conv, responding_role_id="r1")
    assert len(history) == 1
    assert "attachments" not in history[0]


def test_model_image_limit_counts_whole_request_newest_first(tmp_path: Path):
    old = _png(tmp_path, "媒体/上传/old.png")
    new = _png(tmp_path, "媒体/上传/new.png")
    conv = {
        "messages": [
            {"role": "user", "text": "旧图", "attachments": [old]},
            {"role": "assistant", "text": "看过了"},
        ]
    }
    messages = _next_turn(conv, "新图", attachments=[new])
    llm = OpenAILLMClient(Settings(kb_path=tmp_path))
    api, _ = llm._materialize(messages, _vision(max_images=1))
    users = [m for m in api if m["role"] == "user"]
    assert _image_parts(users[-1]) == 1
    assert _image_parts(users[0]) == 0
    assert "超出本次请求上限" in users[0]["content"]
    assert old in users[0]["content"]


def test_missing_history_image_leaves_path(tmp_path: Path):
    conv = {
        "messages": [
            {"role": "user", "text": "", "attachments": ["媒体/上传/gone.png"]},
            {"role": "assistant", "text": "好"},
        ]
    }
    messages = _next_turn(conv, "继续")
    llm = OpenAILLMClient(Settings(kb_path=tmp_path))
    api, _ = llm._materialize(messages, _vision())
    first_user = next(m for m in api if m["role"] == "user")
    assert first_user["content"] == "（附件已不存在：媒体/上传/gone.png）"


def _history_image_turn(kb: Path) -> list[dict]:
    rel = _png(kb, "媒体/上传/shot.png")
    conv = {
        "messages": [
            {"role": "user", "text": "看图", "attachments": [rel]},
            {"role": "assistant", "text": "看到了"},
        ]
    }
    return _next_turn(conv, "接着改")


def test_history_image_prefers_vision_model(tmp_path: Path):
    client = OpenAILLMClient(text_then_vision_chain(tmp_path, with_vision=True))
    sel = client._select(big=True, messages=_history_image_turn(tmp_path))
    assert sel.candidate.id == "vision"
    assert sel.failover is False


def test_history_image_falls_back_when_no_vision_model(tmp_path: Path):
    client = OpenAILLMClient(text_then_vision_chain(tmp_path, with_vision=False))
    sel = client._select(big=True, messages=_history_image_turn(tmp_path))
    assert sel.candidate.id == "text-only"


def test_current_turn_image_still_requires_vision(tmp_path: Path):
    rel = _png(tmp_path, "媒体/上传/now.png")
    client = OpenAILLMClient(text_then_vision_chain(tmp_path, with_vision=False))
    messages = _next_turn({"messages": []}, "看这张", attachments=[rel])
    with pytest.raises(NoCandidateAvailable):
        client._select(big=True, messages=messages)
