"""빈 칸 카드 글의 확인해 달라는 말
- 빈 칸이 있으면 "아래 내용을 확인해 주세요" 없이 빈 칸만 묻게, 빈 칸이 없으면 그대로"""

import pytest

from app.chat import clients, rules, service
from tests.chat.test_card_missing_multi import two_pet_cards
from tests.chat.test_messages import MessageJava
from tests.chat.test_register import TODAY

LIST = "1. 봄이 건강 일지 기록 — 체중\n2. 누리 건강 일지 기록 — 체중\n"
ASK = "아직 봄이, 누리의 체중이 비어 있어요. 말로 알려 주세요."


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def test_빈_칸_카드_글에_아래_내용을_확인해_달라는_말이_있으면_다시_쓰게_해야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = LIST + ASK
    text = "체중 기록을 준비했어요. 아래 내용을 확인해 주세요.\n" + LIST + ASK

    problem = service._card_text_problem(draft, text, cards, False)

    assert problem is not None
    assert "확인" in problem


def test_빈_칸_카드_글에_확인해_달라는_말이_없으면_그대로_둬야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = LIST + ASK

    assert service._card_text_problem(draft, draft, cards, False) is None


def test_빈_칸_없는_카드_글의_아래_내용을_확인해_달라는_말은_그대로_둬야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    for card in cards:
        card.missing = []
    draft = LIST + service.ACTION_ASK_CONFIRM
    text = "아래 내용을 확인해 주세요.\n" + LIST + "맞으면 말로 알려 주세요."

    assert service._card_text_problem(draft, text, cards, False) is None


def test_빈_칸_카드_글_지시에_확인해_달라는_말을_쓰지_말라는_줄이_있어야_한다():
    assert "확인해 주세요" in clients.CARD_ASK_MISSING_NOTE
