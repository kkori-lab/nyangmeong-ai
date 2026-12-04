"""빈 칸 카드 글의 값을 묻는 말
- 요약 줄만 쓰고 빈 칸 값을 묻는 말이 빠지면 다시 쓰게, 물음표로 물으면 그대로"""

import pytest

from app.chat import rules, service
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


def test_빈_칸_카드_글에_값을_묻는_말이_빠지면_다시_쓰게_해야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = LIST + ASK
    text = LIST.rstrip()

    problem = service._card_text_problem(draft, text, cards, False)

    assert problem is not None
    assert "묻는" in problem


def test_빈_칸_카드_글이_물음표로_값을_물으면_그대로_둬야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = LIST + ASK
    text = LIST + "봄이, 누리의 체중은 몇 kg인가요?"

    assert service._card_text_problem(draft, text, cards, False) is None
