"""사진 칸 빈 카드 확인 말과 실행 글 모순, 지시문 샘
- 돌려받은 카드 files(사진을 붙인 파일 칸) : 붙었으면 실행/사진 말 없음
  안 붙었으면 실행 없이 사진 안내
- files가 없으면(옛 프론트) 지금처럼 실행 지시와 "사진과 함께 …할게요."
- 카드 글에 섞인 글 지시 말("…꼴로")은 다시 쓰게"""

import pytest

from app.chat import rules, service
from tests.chat.test_action import send
from tests.chat.test_lesion_ongoing import NOW, lesion_action
from tests.chat.test_messages import MessageJava, events
from tests.chat.test_register import CHOCO
from tests.chat.test_tools import room_of


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def now(monkeypatch):
    monkeypatch.setattr(rules, "now_kst", lambda: NOW)


def confirm(client, java, files: list[str] | None) -> dict:
    room = room_of(client, java, pet_sn=CHOCO)
    action = lesion_action()
    if files is not None:
        action["files"] = files
    return events(send(client, room, "등록해 줘", action))[-1][1]


def test_사진을_붙인_칸이_files에_있으면_사진_말_없이_실행한다(client, java):
    done = confirm(client, java, ["file"])

    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == "등록할게요."


def test_files가_빈_목록이면_실행하지_않고_사진을_올려_달라고_한다(client, java):
    done = confirm(client, java, [])

    assert not done.get("execute")
    assert done["action"]["missing"] == ["file"]
    assert service.ACTION_ASK_PHOTO in done["message"]["cnvrsCn"]
    assert "할게요" not in done["message"]["cnvrsCn"]


def test_files가_없으면_지금처럼_사진과_함께_실행한다(client, java):
    done = confirm(client, java, None)

    assert done["execute"] is True
    assert done["message"]["cnvrsCn"] == "사진을 올려 주시면 등록할게요."


def test_다른_파일_칸만_files에_있으면_붙지_않은_것으로_본다(client, java):
    done = confirm(client, java, ["profilePhoto"])

    assert not done.get("execute")
    assert service.ACTION_ASK_PHOTO in done["message"]["cnvrsCn"]


def test_files는_10개를_넘으면_받지_않는다(client, java):
    room = room_of(client, java, pet_sn=CHOCO)
    action = lesion_action() | {"files": [f"f{n}" for n in range(11)]}

    response = send(client, room, "등록해 줘", action)

    assert response.status_code == 400


def test_실행_글에_글_지시_말이_섞이면_다시_쓰게_한다():
    draft = "사진을 올려 주시면 수정할게요."
    text = "앞 대화 흐름에 맞춰 '…할게요'꼴로 쓰면, 지금 바로 진행할게요."

    problem = service._card_text_problem(draft, text, [], True)

    assert problem is not None
    assert "꼴로" in problem


def test_실행_글이_사진과_함께_줄을_바꾸면_다시_쓰게_한다():
    draft = "사진을 올려 주시면 수정할게요."

    problem = service._card_text_problem(draft, "지금 바로 진행할게요.", [], True, lines=[draft])

    assert problem is not None
    # 글자 그대로가 아니라 사진과 함께 한다는 뜻을 봄
    assert "사진" in problem


def test_지시_말이_없는_실행_글은_그대로_둔다():
    draft = "사진을 올려 주시면 수정할게요."

    assert service._card_text_problem(draft, draft, [], True, lines=[draft]) is None
