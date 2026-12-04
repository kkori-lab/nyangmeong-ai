"""여러 카드 빈 칸 되물음 글
- 반려동물이 정해진 카드는 화면에 없는 번호 대신 이름, 묻는 말은 끝에 한 번
- 칸 이름은 짧은 표시 이름("수치", 지표가 정해지면 "체중")
- 번호를 쓴 글은 번호 요약 줄을 글자 그대로 남김"""

import asyncio
import re

import pytest

from app.chat import rules, service
from app.chat.schemas import ActionCard
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_action import WEIGHT, send
from tests.chat.test_action_multi import HEALTH, done_of
from tests.chat.test_messages import MessageJava
from tests.chat.test_register import TODAY
from tests.chat.test_same_name_pets import pet
from tests.chat.test_tools import room_of, use_agent

NO_VALUE = {"daily_rcd_idct_cd": WEIGHT, "rcd_ymd": TODAY.isoformat(), "rcd_tm": "08:00"}


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def two_pet_cards(client, java) -> tuple[str, list[ActionCard]]:
    java.pets = [pet(21, "봄이", "강아지", "푸들"), pet(22, "누리", "강아지", "말티즈")]
    use_agent(client, FakeToolAgent(HEALTH, NO_VALUE))
    room = room_of(client, java)
    done = done_of(send(client, room, "오늘 아침 8시 봄이랑 누리 체중 기록해줘"))
    cards = [ActionCard.model_validate(card) for card in done["actions"]]
    return done["message"]["cnvrsCn"], cards


def test_두_아이_카드의_빈_칸은_번호_없이_이름으로_한_번만_물어야_한다(client, java):
    text, cards = two_pet_cards(client, java)

    assert len(cards) == 2
    assert text.endswith("아직 봄이, 누리의 체중이 비어 있어요. 말로 알려 주세요.")
    assert "1번의" not in text
    assert "2번의" not in text
    assert text.count("말로 알려 주세요") == 1
    assert "체중·식사량" not in text


def test_같은_이름_같은_빈_칸_카드는_번호로_물어야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    for card in cards:
        card.pet_nm = "봄이"

    lines = service._missing_lines(cards)

    assert lines == ["아직 1번, 2번의 체중이 비어 있어요. 말로 알려 주세요."]


def test_번호_요약_줄이_없는_글이면_번호를_쓰지_않아야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    for card in cards:
        card.pet_nm = "봄이"

    lines = service._missing_lines(cards, numbered=False)

    assert all("번" not in line for line in lines)


def test_지표가_없는_일지_수치_칸은_짧은_이름이어야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    card = cards[0]
    indicator = next(name for name, p in card.params.items() if p.type == "code")
    values = {k: v for k, v in card.values.items() if k != indicator}

    names = service._field_names(card.tool, card.missing, values)

    assert names == ["수치"]


def test_지표가_정해진_일지_수치_칸은_지표_이름이어야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    card = cards[0]

    names = service._field_names(card.tool, card.missing, card.values)

    assert names == ["체중"]


def test_빈_칸_묻는_말을_초안보다_많이_쓰면_다시_쓰게_해야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = "아직 봄이, 누리의 체중이 비어 있어요. 말로 알려 주세요."
    text = "봄이랑 누리 체중을 알려 주세요.\n" + draft

    problem = service._card_text_problem(draft, text, cards, False)

    assert problem is not None
    assert "한 번만" in problem


def test_빈_칸_묻는_말이_한_번이면_그대로_둔다(client, java):
    _, cards = two_pet_cards(client, java)
    draft = "아직 봄이, 누리의 체중이 비어 있어요. 말로 알려 주세요."
    text = "봄이와 누리의 체중이 아직 비어 있어요. 몇 kg인지 알려 주세요."

    assert service._card_text_problem(draft, text, cards, False) is None


class _DropLines:
    # 번호 요약 줄의 번호를 떼고 쓴 글만 돌려주는 카드 글 LLM(값은 그대로)
    def __init__(self) -> None:
        self.notes: list[str | None] = []

    async def card_text(self, context, draft, shown, run, note=None):
        self.notes.append(note)
        return re.sub(r"(?m)^\d+\. ", "· ", draft)


def test_번호를_쓴_글에서_번호_요약_줄을_빼면_다시_쓰게_해야_한다(client, java):
    _, cards = two_pet_cards(client, java)
    for card in cards:
        card.pet_nm = "봄이"
    draft = service.action_ask_message(cards)
    agent = _DropLines()

    text = asyncio.run(service.card_message(agent, [], draft, cards, False, 5.0))

    assert len(agent.notes) == 2
    assert "글자 그대로 둘 줄" in (agent.notes[1] or "")
    assert text.startswith("1. ")
    assert "· 봄이" not in text
