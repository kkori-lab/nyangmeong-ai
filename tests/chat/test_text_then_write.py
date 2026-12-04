"""글 뒤 쓰기 도구

읽기 결과 뒤 LLM이 "맨 위 기록을 지우겠습니다." 글을 먼저 쓰고 삭제 도구를 부르면
쓰기 도구는 follow로 카드를 만들고, 읽기 도구는 버림
가짜 Anthropic만 사용
"""

import asyncio

from app.chat import tools
from app.chat.clients import AnthropicToolAgent, ToolDecision
from tests.chat.test_llm_clients import MODEL
from tests.chat.test_ptc import blocks_sse, scripted
from tests.chat.test_register import TODAY
from tests.chat.test_tools import CONTEXT

DELETE = "delete_daily_health_record"
READ_USE = {"type": "tool_use", "id": "toolu_1", "name": "list_daily_health_records", "input": {}}
PROMISE = "맨 위 기록을 지우겠습니다."


class FollowRecorder:
    def __init__(self) -> None:
        self.calls: list[tools.ToolCall] = []

    async def __call__(self, call: tools.ToolCall) -> str:
        self.calls.append(call)
        return "카드"


def _answer(body: bytes) -> tuple[list[str], FollowRecorder]:
    decision = ToolDecision(
        call=tools.parse("list_daily_health_records", {}, "toolu_1"), content=(READ_USE,)
    )
    fake = scripted(body)
    follow = FollowRecorder()

    async def run():
        agent = AnthropicToolAgent(fake.client(), MODEL)
        stream = agent.answer(CONTEXT, decision, "체중 기록 3건", 4500, TODAY, follow)
        return [text async for text in stream]

    return asyncio.run(run()), follow


def test_글_뒤_쓰기_도구는_글을_흘린_뒤_follow로_카드를_만들어야_한다():
    use = {
        "type": "tool_use",
        "id": "toolu_2",
        "name": DELETE,
        "input": {"pet_sn": 1, "daily_hlth_rcd_sn": 55600, "run_now": True},
    }
    texts, follow = _answer(blocks_sse([{"type": "text", "text": PROMISE}, use], "tool_use", None))

    assert texts == [PROMISE]
    assert [call.name for call in follow.calls] == [DELETE]
    assert follow.calls[0].said.run_now


def test_글_뒤_읽기_도구는_지금처럼_버려야_한다():
    use = {"type": "tool_use", "id": "toolu_2", "name": "list_daily_health_records", "input": {}}
    texts, follow = _answer(
        blocks_sse([{"type": "text", "text": "더 볼게요."}, use], "tool_use", None)
    )

    assert texts == ["더 볼게요."]
    assert follow.calls == []
