"""쓰기 카드 글 LLM으로
- 확인 카드 글/바로 실행 글 : 고정 글을 초안으로 LLM이 다시 쓴 글을 저장
- 빈 글/장애(None)/값 대조 실패면 한 번 더 쓰게, 그래도/시간 초과면 카드 요약 줄만
- 반복 쓰기 확인 글은 LLM을 부르지 않음. 턴 기록 태그는 고정 초안 기준"""

import asyncio

import pytest

from app.chat import clients, rules, service, turnlog
from app.chat.schemas import ActionCard
from app.core.config import get_settings
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_action import action_result, send
from tests.chat.test_action_multi import HEALTH, WEIGHT_RAW, done_of
from tests.chat.test_agent_continue import KEY
from tests.chat.test_messages import MessageJava, deltas, events
from tests.chat.test_read_tools import FakeToolReader, use_reader
from tests.chat.test_register import CHOCO, TODAY
from tests.chat.test_repeat_write import _saved_once
from tests.chat.test_tools import room_of, use_agent

RUN_SAID = "초코 오늘 8시 반 체중 4.2kg 기록해 줘"
ASK_SAID = "초코 오늘 8시 반 체중 4.2kg"
LEAD = "네, 초코 체중을 정리했어요.\n"


class RewriteAgent(FakeToolAgent):
    """초안을 rewrite로 바꿔 돌려주는 가짜 카드 글 LLM"""

    def __init__(self, rewrite, tool: str = HEALTH, raw: dict | None = None) -> None:
        super().__init__(tool, raw or WEIGHT_RAW)
        self.rewrite = rewrite

    async def card_text(self, messages, draft, cards, run, note=None):
        # note : 삭제가 아닌 확인 카드 글 지시 등
        self.card_texts.append((draft, cards, run))
        self.card_notes.append(note)
        return self.rewrite(draft)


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


def test_바로_실행_턴은_LLM이_다시_쓴_글을_저장해야_한다(client, java):
    agent = RewriteAgent(lambda draft: LEAD + draft)

    done, saved = _turn(client, java, agent, RUN_SAID)

    assert done["execute"] is True
    [(draft, cards, run)] = agent.card_texts
    assert run is True
    assert [card["tool"] for card in cards] == [HEALTH]
    assert saved == LEAD + draft
    assert done["message"]["cnvrsCn"] == saved


def test_확인_카드_턴은_LLM이_다시_쓴_글을_저장해야_한다(client, java):
    agent = RewriteAgent(lambda draft: LEAD + draft)

    done, saved = _turn(client, java, agent, ASK_SAID)

    assert not done.get("execute")
    assert done["action"]["tool"] == HEALTH
    [(draft, _, run)] = agent.card_texts
    assert run is False
    assert draft.startswith("초코 건강 일지 기록 — 체중")
    assert "할까요" not in draft
    assert saved == LEAD + draft


def test_LLM_글이_없으면_한_번_더_쓰고_그래도_없으면_카드_요약_줄만_저장해야_한다(client, java):
    # 고정 글 대신 다시 쓰기 1회, 그래도 없으면 요약 줄만 남김
    agent = FakeToolAgent(HEALTH, WEIGHT_RAW, card_echo=False)

    done, saved = _turn(client, java, agent, ASK_SAID)

    [(draft, _, _), _] = agent.card_texts
    assert saved == draft.splitlines()[0]
    assert done["action"]["tool"] == HEALTH


def test_LLM_글이_빈_글이면_한_번_더_쓰고_그래도_비면_카드_요약_줄만_저장해야_한다(client, java):
    agent = FakeToolAgent(HEALTH, WEIGHT_RAW, card_reply="")

    _, saved = _turn(client, java, agent, ASK_SAID)

    [(draft, _, _), _] = agent.card_texts
    assert saved == draft.splitlines()[0]


def test_실행_결과_글은_LLM을_부르지_않아야_한다(client, java):
    agent = RewriteAgent(lambda draft: LEAD + draft)
    use_agent(client, agent)
    room = room_of(client, java, pet_sn=CHOCO)
    card = done_of(send(client, room, RUN_SAID))["action"]

    response = action_result(client, room, card["tool"], "DONE", card["input"])

    assert response.status_code == 201
    assert java.rooms[room]["messages"][-1]["cnvrsCn"].startswith("✔ ")
    assert len(agent.card_texts) == 1


def test_초안의_숫자가_빠진_LLM_글이_두_번이면_카드_요약_줄만_저장해야_한다(client, java):
    agent = RewriteAgent(lambda draft: "초코 체중을 기록할게요.")

    _, saved = _turn(client, java, agent, RUN_SAID)

    [(draft, _, _), _] = agent.card_texts
    assert "4.2" in draft
    assert saved == draft.splitlines()[0]
    assert "할게요" not in saved


def test_확인_말이_빠진_확인_카드_글도_삭제가_아니면_LLM_글을_저장해야_한다(client, java):
    # 따옴표 확인 말 강제는 삭제 카드만 적용
    agent = RewriteAgent(lambda draft: draft.replace("'등록해 줘'라고 말해", "말해"))

    _, saved = _turn(client, java, agent, ASK_SAID)

    [(draft, _, _)] = agent.card_texts
    assert "'등록해 줘'" in draft
    assert saved != draft
    assert "'등록해 줘'" not in saved


def test_이렇게_할까요_틀_문장으로_쓴_확인_카드_글이_두_번이면_카드_요약_줄만_저장해야_한다(
    client, java
):
    # LLM 글도 틀 문장이면 다시 쓰게
    # 그래도 틀 문장이면 요약 줄만 남김
    agent = RewriteAgent(lambda draft: "까미 일정을 이렇게 등록할까요?\n" + draft)

    _, saved = _turn(client, java, agent, ASK_SAID)

    [(draft, _, _), _] = agent.card_texts
    assert saved == draft.splitlines()[0]
    assert "할까요" not in saved


def test_같은_쓰기_반복_확인_글도_LLM이_다시_써야_한다(client, java, monkeypatch):
    # 반복 안내 글도 고정 글 대신 LLM 글
    monkeypatch.setenv("AGENT_STATE_KEY", KEY)
    get_settings.cache_clear()
    room = _saved_once(client, java)
    agent = RewriteAgent(lambda draft: LEAD + draft)
    use_agent(client, agent)

    done = done_of(send(client, room, RUN_SAID))

    assert not done.get("execute")
    [(draft, _, run)] = agent.card_texts
    assert draft.startswith("방금 같은 기록을 저장했어요.")
    assert run is False
    assert done["message"]["cnvrsCn"] == LEAD + draft


def _card(client, java) -> ActionCard:
    # 실제 턴이 만든 확인 카드 하나
    done, _ = _turn(client, java, FakeToolAgent(HEALTH, WEIGHT_RAW), ASK_SAID)
    return ActionCard.model_validate(done["action"])


def test_시간_안에_글이_안_오면_다시_쓰지_않고_카드_요약_줄이어야_한다(client, java):
    card = _card(client, java)
    agent = FakeToolAgent(card_reply="다시 쓴 글", card_delay=0.5)

    text = asyncio.run(service.card_message(agent, [], "초안 3", [card], True, 0.01))

    assert text == service.action_summary(card)
    assert len(agent.card_texts) == 1


def test_카드_글_함수가_없는_agent면_고정_글이어야_한다(client, java):
    card = _card(client, java)

    text = asyncio.run(service.card_message(object(), [], "초안", [card], True, 1))

    assert text == "초안"


def test_LLM_글이어도_턴_기록_태그는_고정_초안으로_찍어야_한다(client, java):
    card = _card(client, java)
    draft = service.ACTION_ASK_MISSING.format(names="시각이")
    agent = FakeToolAgent(card_reply="시각이 비어 있어요")
    record = turnlog.start(1, "q", None)

    text = asyncio.run(service.card_message(agent, [], draft, [card], True, 1))

    assert text == "시각이 비어 있어요"
    assert "missing_fields" in record.tags


# 값 대조는 한국어 날짜/시각도 같은 값
# READ 뒤 카드 글은 모자라면 고정 글 덧붙임
DEL_DRAFT = "초코 건강 일지 삭제 — 11-25(수) 09:13 · 체중 · 4.9kg\n삭제할게요."


def test_날짜_시각을_한국어로_쓴_글도_값_대조를_통과해야_한다():
    text = "초코의 11월 25일 오전 9시 13분 체중 기록(4.9kg)을 삭제할게요."

    assert service._card_text_keeps(DEL_DRAFT, text, [], True)


def test_한국어_날짜라도_다른_날이면_값_대조에_실패해야_한다():
    text = "초코의 11월 26일 09:13 체중 기록(4.9kg)을 삭제할게요."

    assert not service._card_text_keeps(DEL_DRAFT, text, [], True)


@pytest.mark.parametrize(
    ("token", "form"), [("15:00", "오후3시"), ("08:30", "8시반"), ("09:13", "9시13분")]
)
def test_시각은_시_분_꼴도_같은_값이어야_한다(token, form):
    assert form in service._number_forms(token)


def _care_turn(client, java, chunks: tuple[str, ...]) -> tuple[dict, str, str]:
    agent = FakeToolAgent(
        "list_care_items",
        {},
        answer_chunks=chunks,
        follow_tool="draft_care_completion",
        follow_raw={"care_artcl_sn": 7},
    )
    use_agent(client, agent)
    use_reader(client, FakeToolReader([{"careArtclSn": 7, "careArtclNm": "산책"}]))
    room = room_of(client, java, pet_sn=CHOCO)
    evs = events(send(client, room, CARE_SAID))
    saved = service.hide_card_lines(java.rooms[room]["messages"][-1]["cnvrsCn"])
    return evs[-1][1], deltas(evs), saved


CARE_SAID = "오늘 산책 완료 체크할까?"


def test_READ_뒤_카드_글에_값이_빠지면_고정_카드_글을_덧붙여야_한다(client, java):
    done, streamed, saved = _care_turn(client, java, ("산책 기록을 찾았어요.",))

    draft = service.action_ask_message(ActionCard.model_validate(done["action"]), CARE_SAID)
    assert streamed == "산책 기록을 찾았어요.\n\n" + draft
    assert saved == streamed


def test_READ_뒤_카드_글이_값을_담으면_덧붙이지_않아야_한다(client, java):
    first, _, _ = _care_turn(client, java, ("x",))
    draft = service.action_ask_message(ActionCard.model_validate(first["action"]), CARE_SAID)
    reply = "산책 항목을 찾았어요. " + draft

    _, streamed, saved = _care_turn(client, java, (reply,))

    assert streamed == reply
    assert saved == reply


def test_카드라는_말이_든_확인_카드_글이_두_번이면_카드_요약_줄만_저장해야_한다(client, java):
    # 회원은 "카드"를 모름, 초안에 없는 "카드"가 들면 다시 쓰게
    agent = RewriteAgent(lambda draft: draft + "\n알려 주시면 확인 카드로 보여 드릴게요.")

    _, saved = _turn(client, java, agent, ASK_SAID)

    [(draft, _, _), _] = agent.card_texts
    assert saved == draft.splitlines()[0]
    assert "카드" not in saved


# '이대로 …할까요?'도 틀 물음, 확인 카드 글의 '…할게요'도 막음


@pytest.mark.parametrize(
    "lead", ["이대로 기록할까요?\n", "이 내용으로 저장해 둘까요?\n", "체중을 기록할게요.\n"]
)
def test_할까요_물음이나_할게요_약속으로_쓴_확인_카드_글이_두_번이면_카드_요약_줄만_저장해야_한다(
    client, java, lead
):
    agent = RewriteAgent(lambda draft: lead + draft)

    _, saved = _turn(client, java, agent, ASK_SAID)

    [(draft, _, _), _] = agent.card_texts
    assert saved == draft.splitlines()[0]


def test_바로_실행_글의_할게요는_막지_않아야_한다():
    assert service._card_text_keeps(
        DEL_DRAFT, DEL_DRAFT.replace("삭제할게요.", "지울게요."), [], True
    )


def test_바로_실행_글에_확인해_달라는_말이_있으면_다시_써야_한다():
    text = DEL_DRAFT + " 아래 내용을 확인해 주세요."

    assert not service._card_text_keeps(DEL_DRAFT, text, [], True)


def test_카드_글_지시에_할까요_예시가_없어야_한다():
    for note in (clients.CARD_TEXT_SYSTEM, clients.CARD_ASK_FREE_NOTE):
        assert "이대로 등록할까요" not in note
        assert "할까요?'로 묻지 않" in note or "물음을 쓰지 않는다" in note
