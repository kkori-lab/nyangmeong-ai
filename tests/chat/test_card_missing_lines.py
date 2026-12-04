"""빈 칸 되물음 글 후속
- 번호 요약 줄이 없는 글(앞 카드 되살린 턴)의 고정 줄은 번호 대신 카드 이름, 없으면 번호 없이
- 다시 쓴 글이 번호 목록 뒤 문장에 '아래'를 쓰면 다시 쓰게"""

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


def test_번호_요약_줄이_있으면_표시_이름_없는_빈_칸은_번호로_물어야_한다():
    line = service._unnamed_line(2, "건강 일지 기록", True)

    assert line == "아래 2번 내용에 빈 칸이 있어요. 말로 알려 주세요."


def test_번호_요약_줄이_없으면_표시_이름_없는_빈_칸은_카드_이름으로_물어야_한다():
    line = service._unnamed_line(2, "건강 일지 기록", False)

    assert line == "아래 건강 일지 기록 내용에 빈 칸이 있어요. 말로 알려 주세요."


def test_번호_요약_줄이_없고_카드_이름도_없으면_번호_없이_물어야_한다():
    line = service._unnamed_line(2, "", False)

    assert line == service.ACTION_ASK_MISSING_UNNAMED


@pytest.mark.parametrize(
    ("who", "numbered", "expected"),
    [
        ("", True, "아직 1번의 날짜가 비어 있어요."),
        ("투약", False, "아직 투약의 날짜가 비어 있어요."),
        ("", False, "아직 날짜가 비어 있어요."),
    ],
)
def test_남은_빈_칸_줄은_번호_요약_줄이_있을_때만_번호를_써야_한다(who, numbered, expected):
    line = service._rest_line(1, who, numbered, ["날짜"])

    assert line == expected


def test_번호_요약_줄이_없는_같은_이름_카드_되물음에는_번이_없어야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    for card in cards:
        card.pet_nm = "봄이"

    lines = service._missing_lines(cards, numbered=False)

    assert lines
    assert all("번" not in line for line in lines)


def test_번호_목록_뒤_문장에_아래를_쓰면_다시_쓰게_해야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = LIST + ASK
    text = LIST + "아래 내용에서 봄이, 누리의 체중이 비어 있어요. 말로 알려 주세요."

    problem = service._card_text_problem(draft, text, cards, False)

    assert problem is not None
    assert "아래" in problem


def test_번호_목록_앞_문장의_아래는_그대로_둬야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = LIST + ASK
    text = "아래 내용으로 준비했어요.\n" + LIST + ASK

    assert service._card_text_problem(draft, text, cards, False) is None


def test_초안에도_목록_뒤_아래가_있으면_그대로_둬야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = LIST + "아래 2번 내용에 빈 칸이 있어요. 말로 알려 주세요."

    assert service._card_text_problem(draft, draft, cards, False) is None
