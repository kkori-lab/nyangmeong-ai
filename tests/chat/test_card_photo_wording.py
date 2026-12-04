"""사진 줄은 고정 글이 아님
- 사진 안내/"사진과 함께 …" 줄은 LLM이 자기 말로 씀, 서버는 뜻이 빠졌을 때만 다시 쓰게 함"""

from app.chat import service
from tests.chat.test_card_photo_first_turn import profile_card


def ask_problem(text: str, line: str = service.ACTION_ASK_PHOTO) -> str | None:
    draft = "프로필 사진 수정\n" + line
    return service._card_text_problem(draft, text, [profile_card()], False, lines=[line])


def test_사진을_올려_달라는_말을_자기_말로_쓰면_통과한다():
    assert ask_problem("프로필 사진 수정\n바꿀 사진을 아래에 첨부해 주세요.") is None
    assert ask_problem("프로필 사진 수정\n새로 쓸 사진은 아래에서 업로드해 주세요.") is None


def test_사진을_올려_달라는_말이_없으면_다시_쓰게_한다():
    problem = ask_problem("프로필 사진 수정")

    assert problem is not None
    assert "사진을 올려 달라는 말" in problem


def test_번호_사진_줄은_그_번호를_말해야_한다():
    line = service.ACTION_ASK_PHOTO_NO.format(no=2)

    assert ask_problem("사진을 아래에 올려 주세요.", line) is not None
    assert ask_problem("2번에 쓸 사진을 아래에 올려 주세요.", line) is None


def test_사진과_함께_실행_글은_자기_말로_써도_사진만_말하면_통과한다():
    line = "사진을 올려 주시면 수정할게요."
    text = "새 사진을 첨부해 주시면 프로필 사진을 바꿀게요."

    assert service._card_text_problem(line, text, [], True, lines=[line]) is None


def test_사진과_함께_실행_글에서_사진_말이_빠지면_다시_쓰게_한다():
    line = "사진을 올려 주시면 수정할게요."

    problem = service._card_text_problem(line, "프로필을 수정할게요.", [], True, lines=[line])

    assert problem is not None
    assert "사진" in problem
