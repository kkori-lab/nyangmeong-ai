"""쓰기 요청 말의 바로 답 의료 고지
- LLM이 쓰기 도구를 안 고르고 글로만 답해도 쓰기 요청 말이면 고지를 붙이지 않음
- 건강 질문의 바로 답은 그대로 고지"""

import pytest

from app.chat import rules
from app.chat.service import DISCLAIMER
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_action import send
from tests.chat.test_messages import MessageJava, deltas, events
from tests.chat.test_tools import room_of, use_agent

REPLY = ("탄이와 까미의 체중을 각각 몇 kg인지 알려 주세요.",)


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("탄이랑 까미 체중 각각 기록해 줄래?", True),
        ("체중 4.2kg 등록해줘", True),
        ("병원 일정 잡아 주세요", True),
        ("체중 기록 알려줘", False),
        ("체중이 왜 줄었을까?", False),
    ],
)
def test_쓰기_부탁_말을_가려야_한다(text, expected):
    assert rules.asks_write(text) is expected


def test_쓰기_도구_없이_글로_답한_쓰기_요청_말에는_고지를_붙이지_않아야_한다(client, java):
    use_agent(client, FakeToolAgent(texts=REPLY))
    room = room_of(client, java)

    evs = events(send(client, room, "탄이랑 까미 체중 각각 기록해 줄래?"))

    assert DISCLAIMER not in deltas(evs)


def test_건강_질문의_바로_답에는_고지를_붙여야_한다(client, java):
    use_agent(client, FakeToolAgent(texts=("나이가 들면 줄 수 있어요.",)))
    room = room_of(client, java)

    evs = events(send(client, room, "체중이 왜 줄었을까?"))

    assert deltas(evs).endswith(DISCLAIMER)
