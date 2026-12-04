"""카드 다시 쓴 글의 영어 메타 글 막기
- "Oops, I must not mention the English field name." 같은 글은 대조 실패로 한 번 더 쓰게"""

import pytest

from app.chat import rules
from app.chat.service import hide_card_lines
from tests.chat.test_action import send
from tests.chat.test_action_multi import HEALTH, WEIGHT_RAW, done_of
from tests.chat.test_card_text_retry import ASK_SAID, LEAD, StepAgent
from tests.chat.test_messages import MessageJava
from tests.chat.test_register import CHOCO, TODAY
from tests.chat.test_tools import room_of, use_agent


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def test_영어_메타_글이_든_글은_다시_쓰게_해야_한다(client, java):
    agent = StepAgent(
        lambda draft: "Oops, I must not mention the English field name. Correct version:\n" + draft,
        lambda draft: LEAD + draft,
    )
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)

    done_of(send(client, room, ASK_SAID))

    [(draft, _, _), _] = agent.card_texts
    assert hide_card_lines(java.rooms[room]["messages"][-1]["cnvrsCn"]) == LEAD + draft
    assert "영어" in agent.card_notes[1]


def test_초안에_있는_영어는_그대로_써도_된다(client, java):
    agent = StepAgent(lambda draft: LEAD + draft, tool=HEALTH, raw=WEIGHT_RAW)
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)

    done_of(send(client, room, ASK_SAID))

    assert len(agent.card_texts) == 1
