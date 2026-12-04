"""카드 글 시간 한도 설정 CARD_TEXT_TIMEOUT_SEC
- 받은 한도와 설정 중 작은 것 : 설정이 작으면 LLM이 늦을 때 다시 쓰지 않고 카드 요약 줄만"""

import asyncio

import pytest

from app.chat import rules, service
from app.chat.schemas import ActionCard
from app.core.config import get_settings
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_action import send
from tests.chat.test_action_multi import HEALTH, WEIGHT_RAW, done_of
from tests.chat.test_messages import MessageJava
from tests.chat.test_register import CHOCO, TODAY
from tests.chat.test_tools import room_of, use_agent


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def _card(client, java) -> ActionCard:
    use_agent(client, FakeToolAgent(HEALTH, WEIGHT_RAW))
    room = room_of(client, java, pet_sn=CHOCO)
    done = done_of(send(client, room, "초코 오늘 8시 반 체중 4.2kg"))
    return ActionCard.model_validate(done["action"])


def test_설정_한도가_작으면_LLM이_늦을_때_카드_요약_줄이어야_한다(client, java, monkeypatch):
    card = _card(client, java)
    monkeypatch.setenv("CARD_TEXT_TIMEOUT_SEC", "0.01")
    get_settings.cache_clear()
    agent = FakeToolAgent(card_reply="다시 쓴 글 4.2", card_delay=0.3)

    text = asyncio.run(service.card_message(agent, [], "초안 4.2", [card], False, 5))

    assert text == service.action_summary(card)
    assert len(agent.card_texts) == 1


def test_설정_한도가_넉넉하면_받은_한도_안에서_LLM_글이어야_한다(client, java, monkeypatch):
    card = _card(client, java)
    monkeypatch.setenv("CARD_TEXT_TIMEOUT_SEC", "5")
    get_settings.cache_clear()
    agent = FakeToolAgent(card_reply="다시 쓴 글 4.2", card_delay=0.01)

    text = asyncio.run(service.card_message(agent, [], "초안 4.2", [card], False, 5))

    assert text == "다시 쓴 글 4.2"
