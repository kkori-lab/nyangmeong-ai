"""사진이 안 붙은 "사진과 함께 …" 실행 글의 "바로"
- files 없는 옛 프론트 : 사진 칸이 빈 카드는 카드에서 사진부터 받으므로 "바로 진행"은 모순"""

from app.chat import service
from tests.chat.test_card_photo_first_turn import profile_card

DRAFT = "사진을 올려 주시면 수정할게요."


def problem(text: str, draft: str = DRAFT) -> str | None:
    lines = service._photo_kept(draft)
    return service._card_text_problem(draft, text, [profile_card()], True, lines=lines)


def test_사진과_함께_실행_글에_바로가_있으면_다시_쓰게_한다():
    found = problem("사진을 올려 주시면 바로 진행할게요.")

    assert found is not None
    assert "바로" in found


def test_사진과_함께_실행_글은_바로_없이_쓰면_통과한다():
    assert problem("새 사진을 올려 주시면 프로필 사진을 바꿀게요.") is None


def test_사진이_붙은_실행_글은_바로를_막지_않는다():
    assert problem("바로 프로필 사진을 바꿀게요.", "수정할게요.") is None
