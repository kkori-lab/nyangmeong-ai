"""카드 글 고정 문구 없애기
- 빈 칸이 있는 확인 카드 글은 확인 대신 빈 칸을 묻는 지시
- LLM 글이 비거나 값 대조에 실패하면 이유를 붙여 한 번 더 쓰게 함
- 그래도 실패하면 카드 요약 줄만, 카드 없는 안내 글은 일시 오류. 시간 초과면 다시 쓰지 않음"""

import asyncio

import pytest

from app.chat import rules, service
from app.chat.clients import CARD_ASK_FREE_NOTE, CARD_ASK_MISSING_NOTE, CARD_RETRY_NOTE
from app.chat.schemas import ActionCard
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_action import send
from tests.chat.test_action_multi import HEALTH, WEIGHT_RAW, done_of
from tests.chat.test_messages import MessageJava, events
from tests.chat.test_register import CHOCO, TODAY
from tests.chat.test_tools import room_of, use_agent

ASK_SAID = "초코 오늘 8시 반 체중 4.2kg"
LEAD = "네, 초코 체중을 정리했어요.\n"


class StepAgent(FakeToolAgent):
    """부를 때마다 차례로 초안을 바꿔 돌려주는 가짜 카드 글 LLM"""

    def __init__(self, *steps, tool: str = HEALTH, raw: dict | None = None) -> None:
        super().__init__(tool, raw or WEIGHT_RAW)
        self.steps = list(steps)

    async def card_text(self, messages, draft, cards, run, note=None):
        self.card_texts.append((draft, cards, run))
        self.card_notes.append(note)
        return self.steps.pop(0)(draft)


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def _turn(client, java, agent: FakeToolAgent, said: str) -> tuple[dict, str]:
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)
    done = done_of(send(client, room, said))
    return done, service.hide_card_lines(java.rooms[room]["messages"][-1]["cnvrsCn"])


def test_빈_칸이_있는_확인_카드_글은_빈_칸을_묻는_지시여야_한다(client, java):
    raw = {key: value for key, value in WEIGHT_RAW.items() if key != "rcd_nvl"}
    agent = FakeToolAgent(HEALTH, raw)

    done, _ = _turn(client, java, agent, "초코 오늘 8시 반 체중")

    assert done["action"]["missing"]
    assert agent.card_notes == [CARD_ASK_MISSING_NOTE]


def test_빈_칸이_없는_확인_카드_글은_지금_지시여야_한다(client, java):
    agent = FakeToolAgent(HEALTH, WEIGHT_RAW)

    done, _ = _turn(client, java, agent, ASK_SAID)

    assert done["action"]["missing"] == []
    assert agent.card_notes == [CARD_ASK_FREE_NOTE]


def test_첫_글이_값을_빠뜨리면_이유를_붙여_다시_쓴_글을_저장해야_한다(client, java):
    agent = StepAgent(lambda draft: "초코 체중을 정리했어요.", lambda draft: LEAD + draft)

    _, saved = _turn(client, java, agent, ASK_SAID)

    [(draft, _, _), _] = agent.card_texts
    assert saved == LEAD + draft
    first, second = agent.card_notes
    assert first == CARD_ASK_FREE_NOTE
    assert second.startswith(CARD_ASK_FREE_NOTE + "\n")
    assert "4.2" in second
    assert CARD_RETRY_NOTE.split("{problem}")[1] in second


def test_두_번_다_틀리면_카드_요약_줄만_저장하고_카드는_그대로_보내야_한다(client, java):
    agent = StepAgent(lambda draft: "정리했어요.", lambda draft: "정리했어요.")

    done, saved = _turn(client, java, agent, ASK_SAID)

    card = ActionCard.model_validate(done["action"])
    assert saved == service.action_summary(card)
    assert done["action"]["tool"] == HEALTH
    assert done["message"]["cnvrsCn"] == saved


def test_카드_없는_안내_글을_두_번_다_못_쓰면_일시_오류여야_한다(client, java):
    raw = {"schdl_sn": 31, "schdl_nm": "검진"}
    agent = use_agent(client, FakeToolAgent("draft_schedule_update", raw, card_echo=False))
    room = room_of(client, java, pet_sn=CHOCO)

    evs = events(send(client, room, "병원 일정 이름 검진으로 바꿔 줘"))

    assert len(agent.card_texts) == 2
    assert evs[-1][0] == "error"
    assert evs[-1][1]["code"] == "EXTERNAL_API_ERROR"
    assert java.ai_messages(room) == []


def test_시간_초과면_다시_쓰지_않고_카드_요약_줄이어야_한다(client, java):
    done, _ = _turn(client, java, FakeToolAgent(HEALTH, WEIGHT_RAW), ASK_SAID)
    card = ActionCard.model_validate(done["action"])
    agent = FakeToolAgent(card_reply="다시 쓴 글", card_delay=0.5)

    text = asyncio.run(service.card_message(agent, [], "초안 3", [card], False, 0.01))

    assert text == service.action_summary(card)
    assert len(agent.card_texts) == 1


def test_빈_칸_되물음_글이_드릴게요로_끝나면_이유를_붙여_다시_쓴_글을_저장해야_한다(client, java):
    # "말씀해 주시면 채워 드릴게요."로 끝난 글은 값을 묻지 않음
    raw = {key: value for key, value in WEIGHT_RAW.items() if key != "rcd_nvl"}
    agent = StepAgent(
        lambda draft: draft + "\n말씀해 주시면 채워 드릴게요.",
        lambda draft: draft,
        raw=raw,
    )

    done, saved = _turn(client, java, agent, "초코 오늘 8시 반 체중")

    assert done["action"]["missing"]
    [(draft, _, _), _] = agent.card_texts
    assert saved == draft
    first, second = agent.card_notes
    assert first == CARD_ASK_MISSING_NOTE
    assert second.startswith(CARD_ASK_MISSING_NOTE + "\n")
    assert "대신 하겠다는 말로 끝냈다" in second


def test_빈_칸_없는_확인_카드_글의_할게요_끝은_다시_쓰지_않는다():
    # 빈 칸 검사는 빈 칸 카드만 : 바로 실행 글 끝 "등록할게요."는 그대로
    assert service._CARD_PROMISE_END.search("등록할게요.")
    assert service._card_text_problem("초안", "초안 등록할게요.", [], True) is None
