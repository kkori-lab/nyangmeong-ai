"""확인 카드를 모달 대신 채팅으로 확인
- 카드 턴 : 카드 요약 글을 AI 메시지로 저장(done.message), 카드는 done.action 그대로
- 다음 턴 : 돌려받은 카드 + 확인 말이면 LLM 없이 done.execute, 취소 말이면 카드 없이 끝냄"""

import pytest

from app.chat import rules
from app.chat.service import (
    ACTION_DROP_MESSAGE,
    ACTION_EXECUTE_MESSAGE,
    hide_card_lines,
)
from tests.chat.fakes import FakeCardReplyAgent, FakeToolAgent
from tests.chat.test_action import send
from tests.chat.test_messages import MessageJava, events
from tests.chat.test_register import CHOCO, TODAY
from tests.chat.test_tools import room_of, use_agent

HEALTH = "draft_daily_health_record"
WEIGHT = "HLTC0014"
FULL = {
    "petSn": CHOCO,
    "dailyRcdIdctCd": WEIGHT,
    "rcdDt": "2026-09-29T08:30:00",
    "rcdNvl": 4.2,
}


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def done_of(response) -> dict:
    evs = events(response)
    assert evs[-1][0] == "done"
    return evs[-1][1]


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("등록해 줘", rules.ACTION_CONFIRM),
        ("응", rules.ACTION_CONFIRM),
        ("네 저장해주세요!", rules.ACTION_CONFIRM),
        ("그래 등록해", rules.ACTION_CONFIRM),
        ("ㅇㅇ", rules.ACTION_CONFIRM),
        ("좋아요~", rules.ACTION_CONFIRM),
        ("아니", rules.ACTION_CANCEL),
        ("취소해 줘", rules.ACTION_CANCEL),
        ("등록하지 마", rules.ACTION_CANCEL),
        ("아니 취소해", rules.ACTION_CANCEL),
        ("4.5로 바꿔줘", None),
        ("응 근데 4.5로 바꿔줘", None),
        ("수정해 줘", rules.ACTION_CONFIRM),
        ("", None),
    ],
)
def test_확인_취소_말을_가린다(text, kind):
    assert rules.action_reply_kind(text) == kind


def test_카드_턴은_요약과_확인_말_안내를_저장한다(client, java):
    use_agent(
        client,
        FakeToolAgent(
            HEALTH,
            {"daily_rcd_idct_cd": WEIGHT, "rcd_ymd": TODAY.isoformat(), "rcd_tm": "08:30"}
            | {"rcd_nvl": 4.2},
        ),
    )
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "초코 오늘 8시 반 체중 4.2kg 기록할까?"))

    text = done["message"]["cnvrsCn"]
    assert text.startswith("초코 건강 일지 기록 — 체중 · 09-29(화) 08:30 · 4.2")
    assert "'등록해 줘'" in text
    assert done["action"]["tool"] == HEALTH
    assert done["execute"] is False
    assert hide_card_lines(java.ai_messages(room)[-1]["cnvrsCn"]) == text


def test_빈_칸이_있는_카드_턴은_빈_칸을_말로_묻는다(client, java):
    use_agent(client, FakeToolAgent(HEALTH, {"daily_rcd_idct_cd": WEIGHT, "rcd_nvl": 4.2}))
    room = room_of(client, java, pet_sn=CHOCO)

    # 날짜 말이 없으면 오늘로 채워지므로 다른 날/시간 없음으로 빈 칸 생성
    done = done_of(send(client, room, "초코 그저께 체중 4.2kg 기록해줘"))

    assert done["action"]["missing"] == ["rcdDt"]
    assert "아직 기록 날짜가 비어 있어요" in done["message"]["cnvrsCn"]


def test_확인_말은_LLM_없이_실행을_지시한다(client, java):
    agent = FakeCardReplyAgent()
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "등록해 줘", action={"tool": HEALTH, "input": FULL}))

    assert len(agent.decides) == 1
    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == ACTION_EXECUTE_MESSAGE
    assert done["action"]["input"] == FULL
    assert done["action"]["missing"] == []
    assert done["action"]["call"]["method"]


def test_빈_칸이_남은_카드에_확인_말이면_실행하지_않고_빈_칸을_묻는다(client, java):
    use_agent(client, FakeCardReplyAgent())
    room = room_of(client, java, pet_sn=CHOCO)
    prior = {"tool": HEALTH, "input": {k: v for k, v in FULL.items() if k != "rcdDt"}}

    done = done_of(send(client, room, "응", action=prior))

    assert done["execute"] is False
    assert done["action"]["missing"] == ["rcdDt"]
    assert done["message"]["cnvrsCn"].startswith("아직 기록 날짜")


def test_취소_말은_카드_없이_끝낸다(client, java):
    agent = FakeCardReplyAgent()
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "아니 취소해", action={"tool": HEALTH, "input": FULL}))

    assert len(agent.decides) == 1
    assert done["action"] is None
    assert done["execute"] is False
    # 말 취소 글 뒤에 버튼 취소와 같은 '취소됨 —' 결과 줄
    first, *dropped = done["message"]["cnvrsCn"].split("\n")
    assert first == ACTION_DROP_MESSAGE
    assert dropped and all(line.startswith("취소됨 — ") for line in dropped)


def test_돌려받은_카드가_없으면_확인_말도_지금_흐름이다(client, java):
    agent = FakeToolAgent(texts=["무엇을 등록할까요?"])
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "등록해 줘"))

    assert len(agent.decides) == 1
    assert done["execute"] is False


def test_칸을_고치는_말은_지금처럼_도구_흐름으로_간다(client, java):
    agent = FakeToolAgent(HEALTH, {"daily_rcd_idct_cd": WEIGHT, "rcd_nvl": 4.5})
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "4.5로 바꿔줘", action={"tool": HEALTH, "input": FULL}))

    assert len(agent.decides) == 1
    assert done["action"]["input"]["rcdNvl"] == 4.5
    assert done["execute"] is False
    assert "4.5" in done["message"]["cnvrsCn"]


# 수정 카드 확인 말 : 실행/취소 글도 "수정"

PET_UPDATE = "draft_pet_update"
PET_FULL = {"petSn": CHOCO, "goalBdwg": 4}


def test_수정_카드에_수정해_줘면_실행을_지시하고_수정할게요를_저장한다(client, java):
    agent = FakeCardReplyAgent()
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "수정해 줘", action={"tool": PET_UPDATE, "input": PET_FULL}))

    assert len(agent.decides) == 1
    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == "수정할게요."


def test_수정_카드에_취소_말이면_수정하지_않았어요를_저장한다(client, java):
    use_agent(client, FakeCardReplyAgent())
    room = room_of(client, java, pet_sn=CHOCO)

    done = done_of(send(client, room, "아니", action={"tool": PET_UPDATE, "input": PET_FULL}))

    # 말 취소 글 뒤에 버튼 취소와 같은 '취소됨 —' 결과 줄
    first, *dropped = done["message"]["cnvrsCn"].split("\n")
    assert first == "수정하지 않았어요."
    assert dropped and all(line.startswith("취소됨 — ") for line in dropped)
