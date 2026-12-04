"""카드 없는 안내 글의 일시 오류 화면 경로
- 화면 확인 입력 : 목록에 없는 반려동물 이름의 쓰기("구름이 오늘 8시 반 체중 4.2kg 기록해 줘")는
  도구 LLM이 READ를 거치지 않고 고정 안내 초안(judged.fixed)으로 가므로,
  CARD_TEXT_TIMEOUT_SEC가 작으면 안내 글을 못 써 일시 오류(EXTERNAL_API_ERROR),
  AI 메시지는 없음"""

import asyncio

import pytest

from app.chat import rules
from app.core.config import get_settings
from tests.chat.test_action import send
from tests.chat.test_action_multi import HEALTH, WEIGHT_RAW, SequenceAgent
from tests.chat.test_messages import MessageJava, events
from tests.chat.test_register import TODAY
from tests.chat.test_tools import room_of, use_agent


class SlowCardAgent(SequenceAgent):
    async def card_text(self, messages, draft, cards, run, note=None):
        self.card_texts.append((draft, cards, run))
        await asyncio.sleep(0.3)
        return "늦은 글"


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def test_없는_반려동물_쓰기_안내를_시간_안에_못_쓰면_일시_오류여야_한다(client, java, monkeypatch):
    monkeypatch.setenv("CARD_TEXT_TIMEOUT_SEC", "0.01")
    get_settings.cache_clear()
    agent = SlowCardAgent((HEALTH, WEIGHT_RAW | {"pet_name": "구름이"}))
    use_agent(client, agent)
    room = room_of(client, java)

    evs = events(send(client, room, "구름이 오늘 8시 반 체중 4.2kg 기록해 줘"))

    assert len(agent.card_texts) == 1
    assert evs[-1][0] == "error"
    assert evs[-1][1]["code"] == "EXTERNAL_API_ERROR"
    assert java.ai_messages(room) == []
