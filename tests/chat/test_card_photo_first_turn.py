"""첫 턴 사진이 필요한 카드의 바로 실행
- 돌려받은 카드가 없는 첫 턴은 사진이 이번 메시지([사진] 턴)로만 들어감
- [사진] 턴이 아니면 바로 실행하지 않고 카드 글에 "사진은 아래에서 올려 주세요." """

from app.chat import service
from app.chat.schemas import ActionCard


def profile_card(values: dict | None = None) -> ActionCard:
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
            "input": values or {},
        }
    )


def test_사진_없는_첫_턴의_프로필_사진_카드는_바로_실행하지_않는다():
    assert service.runs_now([profile_card()], "프로필 사진 바꿔 줘", True) is False


def test_사진을_붙인_첫_턴은_바로_실행한다():
    assert service.runs_now([profile_card()], "[사진] 프로필 사진 이걸로 바꿔 줘", True) is True


def test_기본_이미지로_되돌리는_첫_턴은_사진_없이_바로_실행한다():
    card = profile_card({"profilePhotoReset": True})

    assert service.runs_now([card], "프로필 사진 기본 이미지로 돌려 줘", True) is True


def test_사진_없는_첫_턴_카드_글은_사진을_올려_달라고_한다():
    text = service.action_ask_message([profile_card()], "프로필 사진 바꿔 줘")

    assert service.ACTION_ASK_PHOTO in text
