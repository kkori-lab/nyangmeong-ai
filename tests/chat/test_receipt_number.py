"""인식 실패 영수증 번호 숨은 줄
- receipt-result/receipt-card가 FAILED + recptSn이면 저장 글 끝에 "(영수증 번호 N)"
  응답/방 조회에는 없음
- 다음 턴 draft_receipt_checkup은 대화 속 그 번호를 경로 번호로 씀(대화에 없는 번호는 비움)"""

import json

import httpx2
import pytest

from app.chat import rules
from tests.chat.conftest import AJAX, as_member
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_action import send
from tests.chat.test_messages import MessageJava, events
from tests.chat.test_receipt_card import FakeChecker, use_checker
from tests.chat.test_register import TODAY
from tests.chat.test_tools import use_agent

RECPT = 621
HIDDEN = f"(영수증 번호 {RECPT})"
FAILED_TEXT = "영수증 분석 — 영수증을 읽지 못했어요"
CHECKUP_TOOL = "draft_receipt_checkup"


class SummaryJava(MessageJava):
    """방 조회에 요약 칸(smryCn/smryEndMsgSeq)을 더하는 가짜 Java"""

    def __init__(self) -> None:
        super().__init__()
        self.summary_end: int | None = None

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        res = super().__call__(request)
        if request.method != "GET" or self.summary_end is None or res.status_code != 200:
            return res
        body = json.loads(res.content)
        data = body.get("data")
        if isinstance(data, dict) and "messages" in data:
            data |= {"smryCn": "영수증을 읽지 못했음", "smryEndMsgSeq": self.summary_end}
            return httpx2.Response(200, json=body)
        return res


@pytest.fixture
def java() -> SummaryJava:
    return SummaryJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def new_room(client, java) -> int:
    as_member(client, 1)
    return java.add_room(1, "제목", cn="안녕")


def ai_texts(java: MessageJava, room: int) -> list[str]:
    return [m["cnvrsCn"] for m in java.ai_messages(room)]


def detail_texts(client, room: int) -> list[str]:
    data = client.get(f"/ai/conversations/{room}", headers=AJAX).json()["data"]
    return [m["cnvrsCn"] for m in data["messages"]]


def post_result(client, room: int, body: dict):
    return client.post(f"/ai/conversations/{room}/receipt-result", json=body, headers=AJAX)


def test_인식_실패와_영수증_번호면_저장_글에만_숨은_줄이_붙는다(client, java):
    room = new_room(client, java)

    res = post_result(client, room, {"result": "FAILED", "recptSn": RECPT})

    assert res.status_code == 201
    assert ai_texts(java, room) == [f"{FAILED_TEXT}\n\n{HIDDEN}"]
    assert [m["cnvrsCn"] for m in res.json()["data"]] == [FAILED_TEXT]
    assert detail_texts(client, room)[-1] == FAILED_TEXT


@pytest.mark.parametrize("result", ["RECOGNIZED", "ERROR", "CANCELED"])
def test_인식_실패가_아니면_번호가_와도_숨은_줄이_없다(client, java, result):
    room = new_room(client, java)

    post_result(client, room, {"result": result, "recptSn": RECPT})

    assert "영수증 번호" not in ai_texts(java, room)[-1]


@pytest.mark.parametrize("sn", [0, -1, "abc"])
def test_영수증_번호가_1_미만이면_400이고_저장하지_않는다(client, java, sn):
    room = new_room(client, java)

    res = post_result(client, room, {"result": "FAILED", "recptSn": sn})

    assert res.status_code == 400
    assert ai_texts(java, room) == []


def test_receipt_card도_인식_실패와_번호면_숨은_줄을_붙이고_응답에서는_뗀다(client, java):
    use_checker(client, FakeChecker())
    room = new_room(client, java)

    res = client.post(
        f"/ai/conversations/{room}/receipt-card",
        json={"result": "FAILED", "recptSn": RECPT},
        headers=AJAX,
    )

    assert res.status_code == 201
    assert ai_texts(java, room) == [f"{FAILED_TEXT}\n\n{HIDDEN}"]
    assert [m["cnvrsCn"] for m in res.json()["data"]["messages"]] == [FAILED_TEXT]


def test_다음_턴_검진기록_카드는_대화_속_실패_영수증_번호를_쓴다(client, java):
    room = new_room(client, java)
    post_result(client, room, {"result": "FAILED", "recptSn": RECPT})
    use_agent(client, FakeToolAgent(CHECKUP_TOOL, {"recpt_sn": RECPT}))

    done = events(send(client, room, "그 영수증으로 검진기록 만들어 줘"))[-1][1]

    action = done["action"]
    assert action["tool"] == CHECKUP_TOOL
    assert action["input"]["recptSn"] == RECPT
    assert action["missing"]
    assert done.get("execute") is not True


def test_대화에_없는_영수증_번호는_비운다(client, java):
    room = new_room(client, java)
    post_result(client, room, {"result": "FAILED", "recptSn": RECPT})
    use_agent(client, FakeToolAgent(CHECKUP_TOOL, {"recpt_sn": RECPT + 1}))

    done = events(send(client, room, "그 영수증으로 검진기록 만들어 줘"))[-1][1]

    action = done.get("action")
    assert action is None or action["input"].get("recptSn") is None


def test_요약_경계선_앞으로_밀린_번호는_쓰지_않는다(client, java):
    room = new_room(client, java)
    post_result(client, room, {"result": "FAILED", "recptSn": RECPT})
    java.summary_end = java.rooms[room]["messages"][-1]["msgSeq"]
    use_agent(client, FakeToolAgent(CHECKUP_TOOL, {"recpt_sn": RECPT}))

    done = events(send(client, room, "그 영수증으로 검진기록 만들어 줘"))[-1][1]

    action = done.get("action")
    assert action is None or action["input"].get("recptSn") is None
