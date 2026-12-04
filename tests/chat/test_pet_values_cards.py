"""반려동물마다 다른 값
- 같은 쓰기 도구를 반려동물마다 pet_name 하나씩 따로 부르면 카드도 아이마다 그 값으로 한 장씩
- 한 번에 이름 둘이면 지금처럼 이름마다 같은 값
- 같은 아이/같은 값으로 두 번 부르면 한 장"""

import pytest

from app.chat import catalog, rules, tools
from app.chat.clients import ToolDecision
from tests.chat.fakes import FakeToolAgent, judged_raw
from tests.chat.test_action import WEIGHT, send
from tests.chat.test_action_multi import SequenceAgent, done_of
from tests.chat.test_messages import MessageJava
from tests.chat.test_register import TODAY
from tests.chat.test_tools import room_of, use_agent

HEALTH = "draft_daily_health_record"
NURI, COCO = 22, 23
TWO_VALUES = "오늘 아침 8시 누리랑 코코 체중 각각 4.5, 5.6으로 기록해 줘"


def raw(value: float, pet_name: str) -> dict:
    return {
        "daily_rcd_idct_cd": WEIGHT,
        "rcd_ymd": TODAY.isoformat(),
        "rcd_tm": "08:00",
        "rcd_nvl": value,
        catalog.PET_NAME: pet_name,
    }


def pet(sn: int, nm: str) -> dict:
    return {"petSn": sn, "petNm": nm, "careArtclNms": [], "petSeNm": "고양이", "vrtyNm": "코숏"}


class OneResponseAgent(FakeToolAgent):
    """한 응답에 쓰기 도구 여럿(동시 도구)"""

    def __init__(self, *picks: tuple[str, dict]) -> None:
        super().__init__()
        self.picks = picks

    async def decide(self, messages, max_tokens, today) -> ToolDecision:
        self.decides.append((messages, today))
        if len(self.decides) > 1:
            return ToolDecision()
        calls, uses = [], []
        for no, (name, value) in enumerate(self.picks, start=1):
            given = judged_raw(name, value, messages)
            calls.append(tools.parse(name, given, f"toolu_{no}"))
            uses.append({"type": "tool_use", "id": f"toolu_{no}", "name": name, "input": given})
        return ToolDecision(call=calls[0], content=tuple(uses), calls=tuple(calls))


@pytest.fixture
def java() -> MessageJava:
    java = MessageJava()
    java.pets = [pet(NURI, "누리"), pet(COCO, "코코")]
    return java


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def values_of(done: dict) -> list[tuple[int, float]]:
    return [(card["input"]["petSn"], card["input"]["rcdNvl"]) for card in done["actions"]]


def test_한_응답에_반려동물마다_따로_부르면_카드마다_그_아이_값이어야_한다(client, java):
    # Arrange
    use_agent(client, OneResponseAgent((HEALTH, raw(4.5, "누리")), (HEALTH, raw(5.6, "코코"))))
    room = room_of(client, java)

    # Act
    done = done_of(send(client, room, TWO_VALUES))

    # Assert
    assert values_of(done) == [(NURI, 4.5), (COCO, 5.6)]
    lines = done["message"]["cnvrsCn"].split("\n")
    assert lines[0].startswith("1. 누리 건강 일지 기록 — ")
    assert lines[1].startswith("2. 코코 건강 일지 기록 — ")


def test_이어_고르기로_반려동물마다_따로_부르면_카드마다_그_아이_값이어야_한다(client, java):
    # Arrange : 쓰기 동사는 하나지만 아이가 달라 두 번째 호출도 받음
    use_agent(client, SequenceAgent((HEALTH, raw(4.5, "누리")), (HEALTH, raw(5.6, "코코"))))
    room = room_of(client, java)

    # Act
    done = done_of(send(client, room, TWO_VALUES))

    # Assert
    assert values_of(done) == [(NURI, 4.5), (COCO, 5.6)]


def test_반려동물마다_같은_값으로_따로_불러도_아이마다_한_장이어야_한다(client, java):
    # Arrange
    use_agent(client, OneResponseAgent((HEALTH, raw(4.5, "누리")), (HEALTH, raw(4.5, "코코"))))
    room = room_of(client, java)

    # Act
    done = done_of(send(client, room, "오늘 아침 8시 누리랑 코코 체중 4.5 기록해 줘"))

    # Assert
    assert values_of(done) == [(NURI, 4.5), (COCO, 4.5)]


def test_한_번에_이름_둘이면_이름마다_같은_값의_카드여야_한다(client, java):
    # Arrange
    use_agent(client, FakeToolAgent(HEALTH, raw(4.5, "누리, 코코")))
    room = room_of(client, java)

    # Act
    done = done_of(send(client, room, "오늘 아침 8시 누리랑 코코 체중 4.5 기록해 줘"))

    # Assert
    assert values_of(done) == [(NURI, 4.5), (COCO, 4.5)]


def test_같은_아이_같은_값으로_두_번_부르면_한_장이어야_한다(client, java):
    # Arrange
    use_agent(client, OneResponseAgent((HEALTH, raw(4.5, "누리")), (HEALTH, raw(4.5, "누리"))))
    room = room_of(client, java)

    # Act
    done = done_of(send(client, room, "오늘 아침 8시 누리 체중 4.5, 기록해 줘"))

    # Assert
    assert values_of(done) == [(NURI, 4.5)]


def test_같은_아이를_값만_달리_두_번_부르면_쓰기_동사_수만큼이어야_한다(client, java):
    # Arrange : 아이가 겹치면 지금 규칙(쓰기 동사 수) 그대로
    use_agent(client, OneResponseAgent((HEALTH, raw(4.5, "누리")), (HEALTH, raw(5.6, "누리"))))
    room = room_of(client, java)

    # Act
    done = done_of(send(client, room, "오늘 아침 8시 누리 체중 4.5, 5.6 기록해 줘"))

    # Assert
    assert values_of(done) == [(NURI, 4.5)]
