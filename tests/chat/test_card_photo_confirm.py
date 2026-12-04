"""사진 칸만 빈 카드 글의 확인 말
- 첫 턴 초안에 확인 말("맞으면 '수정해 줘'라고…") 없이 사진만 달라고
- 다시 쓴 글에 초안에 없는 "맞으면 말씀해 주세요"/"확인해 주세요"가 있으면 다시 쓰게
- 사진 칸이 빈 카드 글은 확인을 묻지 않는 지시(CARD_ASK_PHOTO_NOTE)로 씀"""

from app.chat import clients, service
from tests.chat.test_card_photo_first_turn import profile_card


def test_사진_칸만_빈_카드의_첫_턴_초안에는_확인_말이_없어야_한다():
    text = service.action_ask_message([profile_card()], "프로필 사진 바꿔 줘")

    assert service.ACTION_ASK_PHOTO in text
    assert "맞으면" not in text


def test_사진을_되돌리는_카드의_첫_턴_초안에는_확인_말이_있어야_한다():
    card = profile_card({"profilePhotoReset": True})

    text = service.action_ask_message([card], "프로필 사진 기본 이미지로 돌려 줘")

    assert "맞으면" in text


def test_사진_칸만_빈_카드_글에_맞으면_말해_달라는_말이_있으면_다시_쓰게_해야_한다():
    draft = "프로필 사진 수정\n" + service.ACTION_ASK_PHOTO
    text = "프로필 사진 수정\n사진을 올려 주세요. 아래 내용이 맞으면 말씀해 주세요."

    problem = service._card_text_problem(draft, text, [profile_card()], False)

    assert problem is not None
    assert "맞으면" in problem


def test_사진_칸만_빈_카드_글에_확인해_달라는_말이_있으면_다시_쓰게_해야_한다():
    draft = "프로필 사진 수정\n" + service.ACTION_ASK_PHOTO
    text = "프로필 사진 수정\n아래 내용을 확인해 주세요. 사진을 올려 주세요."

    assert service._card_text_problem(draft, text, [profile_card()], False) is not None


def test_사진_칸만_빈_카드_글이_사진만_달라고_하면_그대로_둬야_한다():
    draft = "프로필 사진 수정\n" + service.ACTION_ASK_PHOTO

    assert service._card_text_problem(draft, draft, [profile_card()], False) is None


def test_빈_칸_없는_카드_글의_맞으면_말해_달라는_말은_그대로_둬야_한다():
    card = profile_card({"profilePhotoReset": True})
    draft = "프로필 사진 기본 이미지로 되돌리기\n" + service.ACTION_ASK_CONFIRM
    text = "프로필 사진 기본 이미지로 되돌리기\n아래 내용이 맞으면 말씀해 주세요."

    assert service._card_text_problem(draft, text, [card], False) is None


def test_사진_칸_빈_카드_글_지시에_확인을_묻지_말라는_줄이_있어야_한다():
    assert "맞으면" in clients.CARD_ASK_PHOTO_NOTE
    assert "확인해 주세요" in clients.CARD_ASK_PHOTO_NOTE
