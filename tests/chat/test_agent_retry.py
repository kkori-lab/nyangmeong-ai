"""에이전트 루프 : 실패도 결과로 돌려주고 이어 가기
- READ 필수 칸 없음/쓰기 대상 번호 없음 -> ToolFailed(is_error tool_result), LLM이 한 번 더 고름
- 새 읽기 결과 없이 같은 도구/같은 인자 실패면 끊음(agent_retry_repeat), 실패도 TOOL_LIMIT에 셈"""

import asyncio
import re
from collections.abc import AsyncIterator

import pytest

from app.chat import rules, tools, turnlog
from app.chat.clients import FOLLOW_ROUNDS, TOOL_LIMIT, AnthropicToolAgent, ReadMore, ToolFailed
from tests.chat.fakes import FakeToolAgent, judged_raw
from tests.chat.test_action_update_follow import _read_decision
from tests.chat.test_llm_clients import MODEL, FakeAnthropic, sse
from tests.chat.test_messages import MessageJava, events, send
from tests.chat.test_read_tools import FakeToolReader, use_reader
from tests.chat.test_register import CHOCO, TODAY
from tests.chat.test_tools import CONTEXT, room_of, sse_response, tool_sse, use_agent

TURN_LOGGER = "app.chat.turnlog"
CHECKUPS = [{"ckupRcdSn": 7}]


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


class RetryAgent(FakeToolAgent):
    """실제 루프처럼 결과가 ReadMore/ToolFailed일 때 다음 도구를 고르는 가짜"""

    async def answer(
        self, messages, decision, result, max_tokens, today, follow=None
    ) -> AsyncIterator[str]:
        self.results.append(result)
        if follow is not None:
            for round_no, (name, raw) in enumerate(self.follows[:FOLLOW_ROUNDS], start=2):
                raw = judged_raw(name, raw, messages)
                second = await follow(tools.parse(name, raw, f"toolu_{round_no}"))
                self.results.append(second)
                if not isinstance(second, (ReadMore, ToolFailed)):
                    break
        for chunk in self.answer_chunks:
            yield chunk


def _turn_tags(caplog) -> list[str]:
    lines = [
        dict(re.findall(r"(\w+)=(\S+)", r.getMessage()))
        for r in caplog.records
        if r.name == TURN_LOGGER and r.getMessage().startswith("턴 ")
    ]
    assert len(lines) == 1
    return lines[0]["tags"].split(",")


def _run(client, java, agent, text, reader):
    use_agent(client, agent)
    use_reader(client, reader)
    room = room_of(client, java, pet_sn=CHOCO)
    return events(send(client, room, text))


# 서비스 : 실패를 이어 가기


def test_결과_뒤_READ_필수_칸이_비면_빠진_칸_이름을_주고_다시_고를_수_있어야_한다(client, java):
    agent = RetryAgent(
        "list_checkups",
        {},
        follows=(("get_checkup", {"ckup_rcd_sn": 99}), ("get_checkup", {"ckup_rcd_sn": 7})),
    )
    reader = FakeToolReader(CHECKUPS)

    _run(client, java, agent, "마지막 검진 자세히 알려 줘", reader)

    failed, read = agent.results[1], agent.results[2]
    assert isinstance(failed, ToolFailed)
    assert failed == rules.READ_MISSING_ARGS.format(fields="ckup_rcd_sn")
    assert isinstance(read, ReadMore)
    assert len(reader.calls) == 2


def test_첫_도구_READ가_실패해도_목록을_읽은_뒤_같은_인자로_다시_부를_수_있어야_한다(client, java):
    agent = RetryAgent(
        "get_checkup",
        {"ckup_rcd_sn": 7},
        follows=(("list_checkups", {}), ("get_checkup", {"ckup_rcd_sn": 7})),
    )
    reader = FakeToolReader(CHECKUPS)

    _run(client, java, agent, "7번 검진 알려 줘", reader)

    assert isinstance(agent.results[0], ToolFailed)
    assert isinstance(agent.results[1], ReadMore)
    assert isinstance(agent.results[2], ReadMore)
    assert len(reader.calls) == 2


def test_새_결과_없이_같은_도구_같은_인자로_다시_실패하면_끊어야_한다(client, java, caplog):
    caplog.set_level("INFO")
    agent = RetryAgent(
        "list_checkups",
        {},
        follows=(
            ("get_checkup", {"ckup_rcd_sn": 99}),
            ("get_checkup", {"ckup_rcd_sn": 99}),
            ("list_checkups", {}),
        ),
    )
    reader = FakeToolReader(CHECKUPS)

    _run(client, java, agent, "마지막 검진 자세히 알려 줘", reader)

    assert isinstance(agent.results[1], ToolFailed)
    assert agent.results[2] == rules.READ_FAILED
    assert not isinstance(agent.results[2], ToolFailed)
    assert len(agent.results) == 3
    assert turnlog.AGENT_RETRY_REPEAT in _turn_tags(caplog)


def test_실패만_되풀이해도_한_턴_도구_상한에서_멈춰야_한다(client, java):
    follows = tuple(("get_checkup", {"ckup_rcd_sn": 100 + no}) for no in range(FOLLOW_ROUNDS))
    agent = RetryAgent("list_checkups", {}, follows=follows)
    reader = FakeToolReader(CHECKUPS)

    _run(client, java, agent, "검진 다 알려 줘", reader)

    assert all(isinstance(result, ToolFailed) for result in agent.results[1:TOOL_LIMIT])
    assert agent.results[TOOL_LIMIT] == rules.TOOL_LIMIT_REACHED
    assert len(reader.calls) == 1


def test_읽지_않은_대상_번호로_쓰기를_고르면_목록부터_읽으라고_이어_가야_한다(client, java):
    agent = RetryAgent("list_checkups", {}, follows=(("draft_schedule_update", {"schdl_sn": 31}),))
    reader = FakeToolReader(CHECKUPS)

    _run(client, java, agent, "검진 보고 내일 일정 7시로 바꿔 줘", reader)

    result = agent.results[1]
    assert isinstance(result, ToolFailed)
    assert result.startswith(rules.TARGET_RETRY)


# Anthropic 요청 : ToolFailed면 is_error로 돌려주고 한 번 더 고름


def test_follow가_ToolFailed를_주면_is_error로_돌려주고_한_번_더_고를_수_있어야_한다():
    bodies = [
        tool_sse("get_checkup", {"ckup_rcd_sn": 99}),
        tool_sse("list_checkups", {}),
        sse(["답이에요."]),
    ]
    fake = FakeAnthropic(lambda _: sse_response(bodies[len(fake.requests) - 1]))
    outs = [ToolFailed("필수 칸 비어 있음"), "카드 띄움"]

    async def follow(call: tools.ToolCall) -> str | None:
        return outs.pop(0)

    async def run():
        agent = AnthropicToolAgent(fake.client(), MODEL)
        stream = agent.answer(CONTEXT, _read_decision(), "첫 목록", 4500, TODAY, follow)
        return [t async for t in stream]

    assert asyncio.run(run()) == ["답이에요."]
    first, second, third = fake.requests
    assert second["tool_choice"]["type"] == "auto"
    assert third["tool_choice"] == {"type": "none"}
    failed = second["messages"][-1]["content"][0]
    assert failed["is_error"] is True
    assert failed["content"] == "필수 칸 비어 있음"
    assert "is_error" not in third["messages"][-1]["content"][0]


def test_첫_결과가_ToolFailed면_첫_tool_result에_is_error가_있어야_한다():
    fake = FakeAnthropic(lambda _: sse_response(sse(["답이에요."])))

    async def follow(call: tools.ToolCall) -> str | None:
        return None

    async def run():
        agent = AnthropicToolAgent(fake.client(), MODEL)
        result = ToolFailed("필수 칸 비어 있음")
        stream = agent.answer(CONTEXT, _read_decision(), result, 4500, TODAY, follow)
        return [t async for t in stream]

    assert asyncio.run(run()) == ["답이에요."]
    block = fake.requests[0]["messages"][-1]["content"][0]
    assert block["is_error"] is True
