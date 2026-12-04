"""사진 칸 빈 카드 실행 글의 대체 글, "지금 바로"
- LLM이 두 번 다 둘 줄을 고치면 대체 글(카드 요약 줄)에도 "사진과 함께 …할게요." 줄을 남김
- 사진 칸이 빈 카드의 실행 글에 초안에 없는 "지금 바로"는 다시 쓰게"""

import asyncio

from app.chat import service
from app.chat.schemas import ActionCard
from tests.chat.fakes import FakeToolAgent

PHOTO_LINE = "사진을 올려 주시면 수정할게요."


def profile_card() -> ActionCard:
    return ActionCard.model_validate(
        {
            "tool": "draft_member_profile_update",
            "domain": "member",
            "label": "프로필 사진 수정",
            "call": {"method": "PATCH", "path": "/api/members/me"},
            "params": {
                "profilePhoto": {"in": "body", "type": "file"},
                "profilePhotoReset": {"in": "body", "type": "boolean"},
            },
            "input": {},
        }
    )


def test_LLM이_둘_줄을_두_번_다_고치면_대체_글에_그_줄을_남긴다():
    agent = FakeToolAgent(card_reply=["지금 바로 진행할게요.", "지금 바로 진행할게요."])
    card = profile_card()

    text = asyncio.run(
        service.card_message(agent, [], PHOTO_LINE, [card], True, 5.0, lines=[PHOTO_LINE])
    )

    assert text.splitlines()[-1] == PHOTO_LINE
    assert "지금 바로" not in text


def test_빈_사진_칸_카드의_실행_글에_초안에_없는_지금_바로는_다시_쓰게_한다():
    card = profile_card()

    problem = service._card_text_problem("수정할게요.", "지금 바로 수정할게요.", [card], True)

    assert problem is not None
    assert "지금 바로" in problem


def test_사진_칸이_없는_카드의_실행_글은_지금_바로를_막지_않는다():
    problem = service._card_text_problem("등록할게요.", "지금 바로 등록할게요.", [], True)

    assert problem is None
