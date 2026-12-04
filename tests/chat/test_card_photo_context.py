"""사진 칸 카드의 LLM 맥락/글
- 돌려받은 카드에 사진이 붙었으면(files) 도구 고르기 맥락의 카드 목록에 알림
- 첫 턴 카드 글에서 LLM이 사진 안내 줄을 빼면 대체 글에도 그 줄을 남김"""

import asyncio

from app.chat import service
from app.chat.schemas import ActionDraft
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_card_photo_first_turn import profile_card

PROFILE = "draft_member_profile_update"


def context_of(files: list[str] | None) -> str:
    draft = ActionDraft.model_validate({"tool": PROFILE, "input": {}, "files": files})
    context = [{"role": "user", "content": "수정해 줘"}]
    return service.with_cards(context, [draft])[-1]["content"]


def test_사진을_붙인_카드는_맥락에_사진이_붙었다고_알린다():
    assert "회원이 사진을 붙임" in context_of(["profilePhoto"])


def test_사진이_없거나_모르는_카드는_맥락에_알리지_않는다():
    assert "회원이 사진을 붙임" not in context_of([])
    assert "회원이 사진을 붙임" not in context_of(None)


def test_첫_턴_카드_글이_사진_안내_줄을_빼면_대체_글에_남긴다():
    card = profile_card()
    draft = service.action_ask_message([card], "프로필 사진 바꿔 줘")
    agent = FakeToolAgent(card_reply=["프로필 사진 수정", "프로필 사진 수정"])

    text = asyncio.run(
        service.card_message(
            agent, [], draft, [card], False, 5.0, lines=service._photo_lines([card])
        )
    )

    assert service.ACTION_ASK_PHOTO in text.splitlines()


def test_사진이_붙은_카드의_실행_글_지시는_사진이_없다고_말하지_말라고_한다():
    assert "사진이나 값이 없다고 말하지 않는다" in service.CARD_RUN_PHOTO_NOTE
