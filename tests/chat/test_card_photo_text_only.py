"""사진을 기다리는 카드에 도구 고르기 LLM이 글만 답한 턴
- files []로 돌려받은 사진 칸 카드에 "수정해 줘" -> LLM이 run_card 없이
  "아래에서 사진을 올려 주세요" 같은 글만 답해도 카드는 그대로 남김(실행은 하지 않음)"""

import pytest

from app.chat import rules
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_card_photo_profile import PROFILE, confirm_profile
from tests.chat.test_lesion_ongoing import NOW
from tests.chat.test_messages import MessageJava, use

TEXT = ("아직 사진이 붙지 않았어요. ", "아래에서 사진을 올려 주세요.")


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


@pytest.fixture(autouse=True)
def now(monkeypatch):
    monkeypatch.setattr(rules, "now_kst", lambda: NOW)


def test_사진을_안_붙인_카드에_글만_답해도_카드를_남긴다(client, java):
    use(client, FakeToolAgent(texts=TEXT))

    done = confirm_profile(client, java, [])

    assert not done.get("execute")
    assert done["action"]["tool"] == PROFILE
    assert [card["tool"] for card in done["actions"]] == [PROFILE]


def test_사진을_붙인_카드는_글만_답하면_카드를_남기지_않는다(client, java):
    use(client, FakeToolAgent(texts=TEXT))

    assert confirm_profile(client, java, ["profilePhoto"]).get("action") is None


def test_files가_없는_옛_요청도_빈_사진_칸_카드는_글만_답해도_남긴다(client, java):
    # files 없는 "수정해 줘"에 글만 답해 카드가 사라짐
    use(client, FakeToolAgent(texts=TEXT))

    done = confirm_profile(client, java, None)

    assert not done.get("execute")
    assert done["action"]["tool"] == PROFILE
