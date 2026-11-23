"""read 读到图片时把原图交给模型看。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.engine.agent.prompt_parts import PARTS_KEY
from app.engine.agent.prompts import MODE_API
from app.engine.agent.tool_catalog import select_tools
from app.engine.agent.tool_loop import AgentToolLoop
from app.models.llm import FakeLLMClient, OpenAILLMClient, ToolCall
from app.models.router import NoCandidateAvailable
from tests.helpers import text_then_vision_chain

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


def test_read_image_hands_image_to_model(cv_env):
    cv_env.repo.write_bytes("媒体/上传/shot.png", PNG, commit_msg="t")
    out = cv_env.tools.read({"uri": "媒体/上传/shot.png"})
    assert out["view_images"] == ["媒体/上传/shot.png"]
    assert out["kind"] == "binary"
    assert out["mime"] == "image/png"
    assert "【查看图片】" in out["summary"]


def test_read_svg_is_not_viewed_as_image(cv_env):
    cv_env.repo.write_bytes("媒体/生成/a.svg", b"<svg/>", commit_msg="t")
    out = cv_env.tools.read({"uri": "媒体/生成/a.svg"})
    assert "view_images" not in out


def test_read_many_lifts_view_images_to_top(cv_env):
    cv_env.repo.write_bytes("img/a.png", PNG, commit_msg="t")
    cv_env.repo.write_bytes("scripts/run.sh", b"echo hi\n", commit_msg="t")
    out = cv_env.tools.read({"uris": ["img/a.png", "scripts/run.sh"]})
    assert out["view_images"] == ["img/a.png"]
    assert all("view_images" not in item for item in out["items"])


def test_conversation_read_lists_attachments(cv_env):
    cid = cv_env.conv.create(role_id="default")
    turn = cv_env.conv.begin_turn(
        cid,
        user_text="看这张",
        client_message_id="u1",
        attachments=["媒体/上传/shot.png"],
    )
    cv_env.conv.finalize_turn(
        cid,
        turn["turn_id"],
        assistant={"text": "好", "timeline": [], "sources": [], "status": "complete"},
    )
    out = cv_env.tools.read(
        {"uri": f"lore://conversations/dm/default/{cid}/"}, conversation_id=cid
    )
    first = out["messages"][0]
    assert first["attachments"] == ["媒体/上传/shot.png"]
    assert "attachments" not in out["messages"][1]


@pytest.mark.asyncio
async def test_tool_loop_attaches_viewed_image_after_tool_results(cv_env, tmp_path):
    cv_env.repo.write_bytes("媒体/上传/shot.png", PNG, commit_msg="t")

    async def execute(name, args, *, active_doc_path=None, conversation_id=None):
        assert name == "read"
        return cv_env.tools.read(args, conversation_id=conversation_id)

    llm = FakeLLMClient(
        tool_responses=[
            {
                "content": None,
                "tool_calls": [
                    ToolCall(id="1", name="read", arguments={"uri": "媒体/上传/shot.png"})
                ],
            },
            {"content": "看到了", "tool_calls": []},
        ],
        embed_dim=8,
    )
    loop = AgentToolLoop(
        Settings(kb_path=tmp_path / "knowledge"),
        llm,
        SimpleNamespace(execute=execute, conversations=None),
    )
    cid = cv_env.conv.create(role_id="default")
    async for _ in loop.stream(
        [{"role": "user", "content": "重画那张图"}],
        tools_for_run=select_tools(MODE_API, web_enabled=False),
        conversation_id=cid,
        active_doc_path=None,
    ):
        pass
    second_round = llm.calls[1]["messages"]
    tool_msg, view_msg = second_round[-2], second_round[-1]
    assert tool_msg["role"] == "tool"
    assert view_msg["role"] == "user"
    assert view_msg["attachments"] == ["媒体/上传/shot.png"]
    assert view_msg["content"].startswith("【查看图片】")
    assert view_msg[PARTS_KEY][0]["kind"] == "tool_result"


def _viewing_messages(kb: Path) -> list[dict]:
    (kb / "img").mkdir(parents=True, exist_ok=True)
    (kb / "img" / "a.png").write_bytes(PNG)
    return [
        {"role": "user", "content": "看看那张图"},
        AgentToolLoop._media_view_message(["img/a.png"]),
    ]


def test_viewed_image_prefers_vision_model(tmp_path):
    client = OpenAILLMClient(text_then_vision_chain(tmp_path, with_vision=True))
    assert client._select(big=True, messages=_viewing_messages(tmp_path)).candidate.id == "vision"


def test_viewed_image_does_not_block_text_only_chain(tmp_path):
    client = OpenAILLMClient(text_then_vision_chain(tmp_path, with_vision=False))
    messages = _viewing_messages(tmp_path)
    try:
        sel = client._select(big=True, messages=messages)
    except NoCandidateAvailable:
        pytest.fail("工具取回的图片不应成为硬要求")
    assert sel.candidate.id == "text-only"
    api, _ = client._materialize(messages, sel.candidate)
    assert "图片附件未能送入模型：img/a.png" in api[-1]["content"]
