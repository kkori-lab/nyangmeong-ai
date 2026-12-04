"""분석 카드 글을 LLM 글로
- receipt/checkup/expense/lesion 카드 : 머리 줄(요약)/사실 줄은 고정, 그 뒤는 LLM이 다시 씀
- LLM 글이 비거나 값(숫자)/빈 칸 이름을 빠뜨리면 한 번 더 쓰게,
  그래도 틀리거나 시간 초과면 머리 줄과 줄 항목만 남김
- 카드가 없으면 LLM을 부르지 않음"""

import pytest

from app.chat import service
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_checkup_card import CHECKUPS, RECORD
from tests.chat.test_checkup_card import post as post_checkup
from tests.chat.test_checkup_card import recognized as checkup_body
from tests.chat.test_lesion_card import NOTICE, analyzed
from tests.chat.test_lesion_card import post as post_lesion
from tests.chat.test_messages import MessageJava
from tests.chat.test_read_tools import FakeToolReader, use_reader
from tests.chat.test_receipt_card import FakeChecker, use_checker
from tests.chat.test_receipt_card import post as post_receipt
from tests.chat.test_receipt_card import recognized as receipt_body
from tests.chat.test_register import CHOCO
from tests.chat.test_tools import room_of, use_agent

RECEIPT_HEAD = "영수증 분석 — 메이 동물병원, 9월 28일, 44,000원"
RECEIPT_LLM = (
    "- 초코 · 44,000원 · 약 1건\n"
    "처방약 1건은 건강 일지에서 따로 넣어 주세요. 검진 종류만 말로 알려 주시면 돼요."
)


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture
def checker(client) -> FakeChecker:
    return use_checker(client, FakeChecker())


def _text(res) -> str:
    return res.json()["data"]["messages"][-1]["cnvrsCn"]


def test_영수증_카드_글은_머리_줄_뒤를_LLM_글로_저장한다(client, java, checker):
    agent = use_agent(client, FakeToolAgent(card_reply=RECEIPT_LLM))
    room = room_of(client, java, pet_sn=CHOCO)

    res = post_receipt(client, room, receipt_body())

    assert res.status_code == 201
    assert _text(res) == f"{RECEIPT_HEAD}\n{RECEIPT_LLM}"
    draft, cards, run = agent.card_texts[0]
    assert draft.startswith("- 초코 · 44,000원 · 약 1건")
    assert RECEIPT_HEAD not in draft
    assert cards[0]["tool"] == "draft_receipt_save"
    assert run is False


@pytest.mark.parametrize(
    "reply",
    [
        None,
        "",
        # 금액이 빠짐
        "- 초코 영수증이에요. 처방약 1건은 건강 일지에. 검진 종류를 알려 주세요.",
        # 빈 칸 이름이 빠짐
        "- 초코 · 44,000원 · 약 1건이에요. 처방약 1건은 건강 일지에 넣어 주세요.",
    ],
)
def test_LLM_글이_비거나_값을_빠뜨리면_머리_줄과_줄_항목만이어야_한다(client, java, checker, reply):
    # 다시 쓰기 1회 뒤에도 틀리면 사실 줄만 남김
    agent = use_agent(client, FakeToolAgent(card_reply=reply, card_echo=False))
    room = room_of(client, java, pet_sn=CHOCO)

    text = _text(post_receipt(client, room, receipt_body()))

    assert text == f"{RECEIPT_HEAD}\n- 초코 · 44,000원 · 약 1건"
    assert len(agent.card_texts) == 2


def test_LLM_글이_늦으면_머리_줄과_줄_항목만이어야_한다(client, java, checker, monkeypatch):
    monkeypatch.setattr(service, "ANALYSIS_TEXT_SEC", 0.01)
    use_agent(client, FakeToolAgent(card_reply=RECEIPT_LLM, card_delay=0.2))
    room = room_of(client, java, pet_sn=CHOCO)

    text = _text(post_receipt(client, room, receipt_body()))

    assert text == f"{RECEIPT_HEAD}\n- 초코 · 44,000원 · 약 1건"


def test_카드가_없으면_LLM을_부르지_않아야_한다(client, java, checker):
    agent = use_agent(client, FakeToolAgent(card_reply=RECEIPT_LLM))
    room = room_of(client, java, pet_sn=CHOCO)

    res = post_receipt(client, room, {"result": "FAILED"})

    assert res.status_code == 201
    assert _text(res) == "영수증 분석 — 영수증을 읽지 못했어요"
    assert agent.card_texts == []


def test_검사결과지_카드_글은_이름_든_머리_줄을_두고_LLM_글이어야_한다(client, java):
    use_reader(client, FakeToolReader(by_path={CHECKUPS: {"content": [RECORD]}}))
    reply = (
        "- WBC 12.3 10^3/uL (참고 6~17)\n- SDMA 14 ug/dL\n"
        "단위를 못 읽은 1항목은 빼 두었어요. 10-20(화) 메이 동물병원 정기검진 기록에 넣을게요. "
        "맞으면 '등록해 줘'라고 말해 주세요."
    )
    agent = use_agent(client, FakeToolAgent(card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    text = _text(post_checkup(client, room, checkup_body()))

    assert text == f"검사결과지 분석 — 초코 혈액검사 3항목\n{reply}"
    assert agent.card_texts[0][0].startswith("- WBC 12.3")


def test_병변_카드_글은_병변_줄과_고지를_두고_카드_안내만_LLM_글이어야_한다(client, java):
    reply = (
        "초코의 지속 관찰 항목으로 남겨 두면 분석한 사진도 함께 저장돼요. 관찰 부위를 말해 주세요."
    )
    agent = use_agent(client, FakeToolAgent(card_reply=reply))
    room = room_of(client, java, pet_sn=CHOCO)

    text = _text(post_lesion(client, room, analyzed()))

    assert text.startswith("피부 분석 — 진료 권장\n- 탈모 (확신도 높음)\n- 비듬 (확신도 보통)\n")
    assert NOTICE in text
    assert text.endswith(f"{NOTICE}\n{reply}")
    assert NOTICE not in agent.card_texts[0][0]
