"""대기 중 카드 서버 저장
- 카드를 준 AI 메시지 끝 숨은 줄에 카드, action-result 글 끝 숨은 줄에 결과 표시
- 대화 상세 pendingActions : 가장 최근 묶음의 대기 카드(도구 목록으로 다시 만듦)
- 숨은 줄은 응답 글/대화 상세 글/LLM 맥락에 없음"""

from datetime import datetime

import pytest

from app.chat import rules, service
from app.chat.schemas import ROLE_AI, ROLE_USER, ActionCard, ConversationMessage
from tests.chat.conftest import AJAX
from tests.chat.test_action import action_result, send, weight_agent
from tests.chat.test_action_multi import done_of
from tests.chat.test_messages import MessageJava
from tests.chat.test_pet_values_cards import COCO, HEALTH, NURI, OneResponseAgent, pet, raw
from tests.chat.test_register import TODAY
from tests.chat.test_tools import room_of, use_agent

ASK = "누리 오늘 아침 8시 반 체중 4.2kg 기록할까?"
TWO_ASK = "오늘 아침 8시 누리랑 코코 체중 각각 4.5, 5.6으로 기록할까?"


@pytest.fixture
def java() -> MessageJava:
    java = MessageJava()
    java.pets = [pet(NURI, "누리"), pet(COCO, "코코")]
    return java


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(rules, "today_kst", lambda: TODAY)


def detail(client, room: int) -> dict:
    return client.get(f"/ai/conversations/{room}", headers=AJAX).json()["data"]


def stored(java: MessageJava, room: int) -> list[str]:
    return [m["cnvrsCn"] for m in java.ai_messages(room)]


def message(sn: int, role: str, text: str) -> ConversationMessage:
    return ConversationMessage.model_validate(
        {
            "aiCnvrsMsgSn": sn,
            "roleCd": role,
            "cnvrsCn": text,
            "msgSeq": sn,
            "regDt": datetime(2026, 12, 1, 10, 0),
        }
    )


def card_text(*inputs: dict) -> str:
    cards = [
        ActionCard.model_validate(
            {"tool": HEALTH, "domain": "health", "call": {"method": "POST", "path": "/x"}}
            | {"params": {}, "input": values}
        )
        for values in inputs
    ]
    return service.with_card_line("체중 기록할까요?", cards)


# 저장


def test_확인_카드_턴은_저장_글에만_카드_숨은_줄이_붙는다(client, java):
    use_agent(client, weight_agent(rcd_tm="08:30"))
    room = room_of(client, java)

    done = done_of(send(client, room, ASK))

    assert done["execute"] is False
    [saved] = stored(java, room)
    assert "\n\n<!--cards:" in saved
    assert "<!--" not in done["message"]["cnvrsCn"]
    assert done["message"]["cnvrsCn"] == service.hide_card_lines(saved)
    assert all("<!--" not in m["cnvrsCn"] for m in detail(client, room)["messages"])


def test_바로_실행_턴은_카드_숨은_줄이_없고_되살릴_카드도_없다(client, java):
    use_agent(client, weight_agent(rcd_tm="08:30"))
    room = room_of(client, java)

    done = done_of(send(client, room, "누리 오늘 아침 8시 반 체중 4.2kg 기록해 줘"))

    assert done["execute"] is True
    assert all("<!--cards:" not in text for text in stored(java, room))
    assert detail(client, room)["pendingActions"] is None


def test_Java_상한을_넘는_글이면_숨은_줄을_빼고_저장한다():
    long_text = "가" * (service.SAVED_TEXT_MAX - 10)
    card = ActionCard.model_validate(
        {"tool": HEALTH, "domain": "health", "call": {"method": "POST", "path": "/x"}}
        | {"params": {}, "input": {"rcdNvl": 4.2}}
    )

    assert service.with_card_line(long_text, [card]) == long_text
    assert service.with_card_line("짧은 글", [card]).startswith("짧은 글\n\n<!--cards:")


# 되살리기 조회


def test_대화_상세에_처리_전_카드를_도구_목록으로_다시_만들어_싣는다(client, java):
    use_agent(client, weight_agent(rcd_tm="08:30"))
    room = room_of(client, java)
    done = done_of(send(client, room, ASK))

    pending = detail(client, room)["pendingActions"]

    assert pending["aiCnvrsMsgSn"] == done["message"]["aiCnvrsMsgSn"]
    [card] = pending["actions"]
    sent = done["action"]
    for key in ("tool", "domain", "label", "call", "params", "rules", "input", "missing", "petNm"):
        assert card[key] == sent[key], key
    assert card["input"]["rcdNvl"] == 4.2


def test_같은_도구_두_장_중_하나를_처리하면_남은_한_장만_되살린다(client, java):
    use_agent(client, OneResponseAgent((HEALTH, raw(4.5, "누리")), (HEALTH, raw(5.6, "코코"))))
    room = room_of(client, java)
    done = done_of(send(client, room, TWO_ASK))
    nuri, coco = done["actions"]
    assert (nuri["input"]["petSn"], coco["input"]["petSn"]) == (NURI, COCO)

    res = action_result(client, room, HEALTH, "DONE", coco["input"])

    assert res.status_code == 201
    assert "<!--" not in res.json()["data"]["cnvrsCn"]
    assert stored(java, room)[-1].endswith(f"<!--card-done:{done['message']['aiCnvrsMsgSn']}#1-->")
    [left] = detail(client, room)["pendingActions"]["actions"]
    assert (left["input"]["petSn"], left["input"]["rcdNvl"]) == (NURI, 4.5)

    action_result(client, room, HEALTH, "CANCELED", nuri["input"])

    assert detail(client, room)["pendingActions"] is None


def test_빈_칸을_채운_결과도_그_카드로_처리_표시한다(client, java):
    use_agent(client, weight_agent(rcd_ymd="2026-09-27"))
    room = room_of(client, java)
    done = done_of(send(client, room, "누리 그저께 체중 4.2kg 기록할까?"))
    card = done["action"]
    assert card["missing"] == ["rcdDt"]
    filled = card["input"] | {"rcdDt": "2026-09-27T08:30:00"}

    action_result(client, room, HEALTH, "DONE", filled)

    assert detail(client, room)["pendingActions"] is None


def test_카드_없이_답한_AI_메시지가_뒤에_있으면_되살리지_않는다():
    messages = [
        message(1, ROLE_USER, "체중 기록할까?"),
        message(2, ROLE_AI, card_text({"petSn": 1, "rcdNvl": 4.2})),
        message(3, ROLE_USER, "포도 먹어도 돼?"),
        message(4, ROLE_AI, "포도는 위험해요."),
    ]

    assert service.pending_actions(messages) is None
    assert service.pending_actions(messages[:3]) is not None


def test_숨은_줄이_깨졌거나_모르는_도구면_그_카드를_되살리지_않는다():
    broken = message(2, ROLE_AI, "체중 기록할까요?\n\n<!--cards:[{tool-->")
    unknown = message(2, ROLE_AI, '기록할까요?\n\n<!--cards:[{"tool":"no_such"}]-->')

    assert service.pending_actions([broken]) is None
    assert service.pending_actions([unknown]) is None


def test_처리_표시는_그_메시지_번호의_카드만_뺀다():
    messages = [
        message(2, ROLE_AI, card_text({"petSn": 1, "rcdNvl": 4.2}, {"petSn": 2, "rcdNvl": 5.6})),
        message(3, ROLE_AI, "✔ 건강 일지 기록\n\n<!--card-done:2#0-->"),
        message(4, ROLE_AI, "✔ 건강 일지 기록\n\n<!--card-done:99#1-->"),
    ]

    pending = service.pending_actions(messages)

    assert pending is not None and pending.ai_cnvrs_msg_sn == 2
    assert [card.values["petSn"] for card in pending.actions] == [2]


# LLM 맥락


def test_다음_턴_LLM_맥락에는_카드_숨은_줄이_없다(client, java):
    agent = weight_agent(rcd_tm="08:30")
    use_agent(client, agent)
    room = room_of(client, java)
    send(client, room, ASK)

    send(client, room, "아침 8시 반 체중 4.3kg으로 기록할까?")

    contexts = [str(messages) for messages, _ in agent.decides]
    assert len(contexts) >= 2
    assert all("<!--" not in text for text in contexts)
