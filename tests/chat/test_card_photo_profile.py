"""프로필 사진 카드의 빈 사진 칸
- 실제 Java 도구 목록처럼 profilePhoto는 required false라 missing에 안 듦
  바꿀 값이 사진뿐이면 빈 칸으로 셈
- 사진이 붙은 실행 글에 사진을 올려 달라는 말은 다시 쓰게"""

import pytest

from app.chat import rules, service
from tests.chat.test_action import send
from tests.chat.test_lesion_ongoing import NOW
from tests.chat.test_messages import MessageJava, events
from tests.chat.test_register import CHOCO
from tests.chat.test_tools import room_of


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def now(monkeypatch):
    monkeypatch.setattr(rules, "now_kst", lambda: NOW)


PROFILE = "draft_member_profile_update"


def confirm_profile(client, java, files: list[str] | None, values: dict | None = None) -> dict:
    # 실제 Java 도구 목록처럼 profilePhoto는 required false
    room = room_of(client, java, pet_sn=CHOCO)
    action: dict = {"tool": PROFILE, "input": values or {}}
    if files is not None:
        action["files"] = files
    return events(send(client, room, "수정해 줘", action))[-1][1]


def test_프로필_사진_카드에_사진을_붙였으면_사진_말_없이_수정한다(client, java):
    done = confirm_profile(client, java, ["profilePhoto"])

    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == "수정할게요."


def test_프로필_사진_카드에_사진이_없으면_실행하지_않고_사진을_올려_달라고_한다(client, java):
    done = confirm_profile(client, java, [])

    assert not done.get("execute")
    assert done["action"]["tool"] == PROFILE
    assert service.ACTION_ASK_PHOTO in done["message"]["cnvrsCn"]
    assert "할게요" not in done["message"]["cnvrsCn"]


def test_프로필_사진_카드에_files가_없으면_사진과_함께_수정한다(client, java):
    done = confirm_profile(client, java, None)

    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == "사진을 올려 주시면 수정할게요."


def test_기본_이미지로_되돌리는_카드는_사진_없이_수정한다(client, java):
    done = confirm_profile(client, java, [], {"profilePhotoReset": True})

    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == "수정할게요."


def test_사진이_붙은_실행_글에_사진을_올려_달라는_말이_있으면_다시_쓰게_한다():
    text = "사진을 올려 주시면 그 사진으로 바꿔 드릴게요."

    assert service._card_text_problem("수정할게요.", text, [], True) is not None
