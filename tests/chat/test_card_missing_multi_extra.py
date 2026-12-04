"""여러 카드 빈 칸 되물음 글 보강
- 반려동물 이름이 없는 카드 둘 : 번호와 번호 요약 줄
- 실행 실패 글의 칸 이름도 짧은 표시 이름"""

import pytest

from app.chat import rules, service, tools
from app.chat.schemas import ActionStatus
from tests.chat.test_card_missing_multi import two_pet_cards
from tests.chat.test_messages import MessageJava
from tests.chat.test_register import TODAY


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def test_반려동물이_없는_카드_둘이면_번호와_번호_요약_줄로_물어야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    for card in cards:
        card.pet_nm = None

    text = service.action_ask_message(cards)

    lines = text.split("\n")
    assert lines[0].startswith("1. ")
    assert lines[1].startswith("2. ")
    assert lines[-1] == "아직 1번, 2번의 체중이 비어 있어요. 말로 알려 주세요."


def test_실행_실패_글의_칸_이름은_짧은_이름이어야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    card = cards[0]
    entry = tools.card_entry(card.tool)
    assert entry is not None

    text = service._result_text(ActionStatus.FAILED, entry, card.values, [], card.missing)

    assert "체중을 다시 확인해 주세요." in text
    assert "식사량" not in text
