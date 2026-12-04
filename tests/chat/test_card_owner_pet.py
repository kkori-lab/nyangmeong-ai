"""이름 없이 고른 쓰기 카드의 반려동물
- 번호 칸 값이 이 턴 마리별 READ의 한 아이 행에만 있으면 그 아이
- 공동양육자 이름만 말하기("두부아빠")에서 재현"""

import pytest

from app.chat import rules, tools
from app.chat.repository import PetInfo
from app.chat.service import _ReadPets, action_card
from tests.chat.test_action import send
from tests.chat.test_action_update_follow import ChainAgent
from tests.chat.test_messages import MessageJava, events
from tests.chat.test_read_tools import FakeToolReader, use_reader
from tests.chat.test_register import CHOCO, MUNG, TODAY
from tests.chat.test_tools import room_of, use_agent

UNLINK = "unlink_caregiver"
CHOCO_ROWS = [{"brupRelSn": 7, "nickNm": "두부아빠"}]
MUNG_ROWS = [{"brupRelSn": 8, "nickNm": "두부아빠"}]


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def caregivers(choco: list, mung: list) -> FakeToolReader:
    return FakeToolReader(
        by_path={f"/api/pets/{CHOCO}/caregivers": choco, f"/api/pets/{MUNG}/caregivers": mung}
    )


def unlink_card(client, java, reader, rel_sn: int, text: str, pet_sn: int | None = None):
    use_agent(
        client,
        ChainAgent("list_caregivers", [(UNLINK, {"brup_rel_sn": rel_sn})], ("확인해 주세요.",)),
    )
    use_reader(client, reader)
    room = room_of(client, java, pet_sn=pet_sn)
    return events(send(client, room, text))[-1][1]["action"]


def test_이름_없이_고른_카드는_번호가_나온_아이로_정해야_한다(client, java):
    reader = caregivers(CHOCO_ROWS, MUNG_ROWS)

    action = unlink_card(client, java, reader, 7, "두부아빠")

    assert len(reader.calls) == 2
    assert action["tool"] == UNLINK
    assert action["input"] == {"brupRelSn": 7, "petSn": CHOCO}
    assert action["missing"] == []
    assert action["petChoices"] == []


def test_같은_번호가_두_아이_행에_다_있으면_칩으로_물어야_한다(client, java):
    shared = [{"brupRelSn": 7, "nickNm": "두부아빠"}]
    reader = caregivers(shared, shared)

    action = unlink_card(client, java, reader, 7, "두부아빠")

    assert "petSn" not in action["input"]
    assert action["missing"] == ["petSn"]
    assert {c["petSn"] for c in action["petChoices"]} == {CHOCO, MUNG}


def test_문장에_다른_아이_이름이_있으면_그_이름이_이겨야_한다():
    # 이 턴 READ가 초코 행에서 번호 7을 봤어도 문장 속 이름(뭉치)이 먼저
    pets = [PetInfo(CHOCO, "초코"), PetInfo(MUNG, "뭉치")]
    read = _ReadPets("뭉치 두부아빠", None)
    read.note_owner("brupRelSn", 7, CHOCO)
    owner = read.owner_of({"brupRelSn": 7})

    card = action_card(
        tools.card_entry(UNLINK), {"brupRelSn": 7}, pets, read.named(pets), owner, None
    )

    assert owner == CHOCO
    assert card.values["petSn"] == MUNG


def test_방_태그보다_번호가_나온_아이가_먼저여야_한다():
    # 초코 태그 방이어도 이 턴 READ에서 번호 8이 뭉치 행에만 나왔으면 뭉치
    pets = [PetInfo(CHOCO, "초코"), PetInfo(MUNG, "뭉치")]
    read = _ReadPets("두부아빠", None)
    read.note_owner("brupRelSn", 7, CHOCO)
    read.note_owner("brupRelSn", 8, MUNG)
    owner = read.owner_of({"brupRelSn": 8})

    card = action_card(tools.card_entry(UNLINK), {"brupRelSn": 8}, pets, [], owner, CHOCO)

    assert card.values == {"brupRelSn": 8, "petSn": MUNG}
    assert card.missing == []


def test_번호_칸이_아니거나_여러_아이에_나온_번호면_주인을_정하지_않아야_한다():
    read = _ReadPets("두부아빠", None)
    read.note_owner("brupRelSn", 7, CHOCO)
    read.note_owner("brupRelSn", 7, MUNG)
    read.note_owner("schdlSn", 31, CHOCO)

    assert read.owner_of({"brupRelSn": 7, "schdlSn": 31}) is None
    assert read.owner_of({"schdlSn": 31, "memo": 31}) == CHOCO
    assert read.owner_of({"schdlSn": [31]}) is None
    assert read.owner_of({}) is None
