"""쓰기 대상 번호 없음 뒤 목록 READ -> 카드"""

import pytest

from app.chat import rules
from app.chat.clients import ReadMore, ToolFailed
from app.chat.service import ACTION_SHOWN
from tests.chat.test_action_update_follow import SCHEDULES
from tests.chat.test_agent_retry import CHECKUPS, RetryAgent
from tests.chat.test_messages import MessageJava, events, send
from tests.chat.test_read_tools import FakeToolReader, use_reader
from tests.chat.test_register import CHOCO
from tests.chat.test_tools import room_of, use_agent


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


def test_읽지_않은_대상_번호로_쓰기를_고르면_목록을_읽은_뒤_카드가_나와야_한다(client, java):
    update = ("draft_schedule_update", {"schdl_sn": 31, "schdl_ymd": "2026-10-03"})
    agent = RetryAgent(
        "list_checkups", {}, follows=(update, ("list_my_care_schedules", {}), update)
    )
    use_agent(client, agent)
    reader = use_reader(
        client, FakeToolReader(SCHEDULES, by_path={"/api/pets/1/checkups": CHECKUPS})
    )
    room = room_of(client, java, pet_sn=CHOCO)

    evs = events(send(client, room, "검진 보고 미용 예약 일정 모레로 미뤄 줘"))

    failed, listed, shown = agent.results[1:4]
    assert isinstance(failed, ToolFailed)
    assert failed.startswith(rules.TARGET_RETRY)
    assert isinstance(listed, ReadMore)
    assert shown.startswith(ACTION_SHOWN.split("{summary}")[0])
    assert len(reader.calls) == 2
    action = evs[-1][1]["action"]
    assert action["tool"] == "draft_schedule_update"
    assert action["input"]["schdlSn"] == 31
