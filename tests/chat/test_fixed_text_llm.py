"""고정 안내 글을 LLM 글로
- A 떠 있는 카드에 확인/취소 말 : 실행/취소/삭제 확인 안내 글
- B 대상 못 찾음/없는 반려동물 이름 안내(SEARCH)
- D 분석 카드 글 : 줄 항목("- …")을 고치면 고정 글
- LLM 글이 따옴표 확인 말/숫자를 빠뜨리거나 비면 고정 글(C 반복 글은 test_card_llm_text)"""

import pytest

from app.chat import rules, tools
from app.chat.clients import CARD_ASK_FREE_NOTE, CARD_GUIDE_NOTE
from app.chat.service import ACTION_DELETE_CONFIRM
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_action import send
from tests.chat.test_action_delete import done_of
from tests.chat.test_action_multi import HEALTH, WEIGHT_RAW
from tests.chat.test_card_reply import REPRESENT
from tests.chat.test_messages import MessageJava, deltas, events
from tests.chat.test_receipt_card import FakeChecker, use_checker
from tests.chat.test_receipt_card import post as post_receipt
from tests.chat.test_receipt_card import recognized as receipt_body
from tests.chat.test_register import CHOCO, TODAY
from tests.chat.test_tools import room_of, use_agent

DELETE = {
    "tool": "delete_daily_health_record",
    "input": {"petSn": CHOCO, "dailyHlthRcdSn": 51},
    "targetText": "09-28(월) 08:30 · 체중 · 4.2kg",
}


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def test_확인_말에_실행_지시_글은_LLM_글이어야_한다(client, java):
    reply = "대표 반려동물로 바로 지정할게요."
    agent = use_agent(client, FakeToolAgent(tools.RUN_CARD, card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "응", REPRESENT))

    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == reply
    [(draft, cards, run)] = agent.card_texts
    assert draft.endswith("할게요.")
    assert cards[0]["tool"] == "set_representative_pet"
    assert run is True


def test_취소_말의_글은_안내_지시로_LLM이_다시_써야_한다(client, java):
    reply = "알겠어요, 대표 반려동물은 그대로 둘게요."
    agent = use_agent(client, FakeToolAgent(tools.DROP_CARD, card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "아니 취소", REPRESENT))

    assert done.get("execute") is not True
    # 말 취소 글 뒤에 버튼 취소와 같은 '취소됨 —' 결과 줄
    first, *dropped = done["message"]["cnvrsCn"].split("\n")
    assert first == reply
    assert dropped and all(line.startswith("취소됨 — ") for line in dropped)
    assert agent.card_notes == [CARD_GUIDE_NOTE]


@pytest.mark.parametrize(
    ("reply", "kept"),
    [
        ("이 기록을 지우시려면 '삭제해 줘'라고 말씀해 주세요.", True),
        # 따옴표 확인 말이 빠짐 : 다시 쓰기 1회 뒤에도 빠지면 카드 요약 줄만 표시
        ("지우시려면 다시 말해 주세요.", False),
    ],
)
def test_삭제_카드의_응에_다시_묻는_글은_확인_말을_지켜야_한다(client, java, reply, kept):
    use_agent(client, FakeToolAgent(tools.RUN_CARD, card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "응", DELETE))

    assert done["execute"] is False
    text = done["message"]["cnvrsCn"]
    if kept:
        assert text == reply
    else:
        assert text.startswith("초코 건강 일지 삭제 — ")
        assert ACTION_DELETE_CONFIRM not in text


def test_대상을_못_찾은_안내도_LLM_글이어야_한다(client, java):
    reply = "바꿀 일정을 아직 찾지 못했어요. 일정 이름이나 날짜를 같이 알려 주세요."
    raw = {"schdl_sn": 31, "schdl_nm": "검진"}
    agent = use_agent(client, FakeToolAgent("draft_schedule_update", raw, card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    evs = events(send(client, room, "병원 일정 이름 검진으로 바꿔 줘"))

    assert evs[0][1]["kind"] == "SEARCH"
    assert deltas(evs) == reply
    assert [m["cnvrsCn"] for m in java.ai_messages(room)] == [reply]
    [(draft, cards, _)] = agent.card_texts
    assert draft == "바꿀 일정을 찾지 못했어요. 이름이나 날짜를 넣어 다시 말해 주세요."
    assert cards == []
    assert agent.card_notes == [CARD_GUIDE_NOTE]


def test_분석_카드_글이_줄_항목을_고치면_머리_줄과_줄_항목만이어야_한다(client, java):
    use_checker(client, FakeChecker())
    reply = (
        "- 초코 44,000원, 약 1건\n처방약 1건은 건강 일지에 넣어 주세요. 검진 종류를 알려 주세요."
    )
    use_agent(client, FakeToolAgent(card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    res = post_receipt(client, room, receipt_body())

    text = res.json()["data"]["messages"][-1]["cnvrsCn"]
    assert text.endswith("\n- 초코 · 44,000원 · 약 1건")
    assert "처방약 1건은 건강 일지에서 직접 입력해 주세요." not in text


def test_삭제가_아닌_확인_카드_글은_따옴표_확인_말_없이_묻는_지시여야_한다(client, java):
    # 확인은 run_card LLM이 판단하므로 따옴표 확인 말 없이 자유롭게
    # 단 '…할까요?' 물음은 틀 문장이라 쓰지 않음(test_card_llm_text)
    reply = "초코 09-29(화) 08:30 체중 4.2kg이에요. 맞으면 말로 알려 주시고, 바꿀 건 말해 주세요."
    agent = use_agent(client, FakeToolAgent(HEALTH, WEIGHT_RAW, card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "초코 오늘 8시 반 체중 4.2kg"))

    assert done.get("execute") is not True
    assert agent.card_notes == [CARD_ASK_FREE_NOTE]
    assert done["message"]["cnvrsCn"] == reply
