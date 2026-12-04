import base64
import io

import pytest
from PIL import Image

from app.chat import catalog, rules, tools
from app.chat.clients import ReadImage, ReadMore, ToolFailed, with_result
from app.core.backend import external_error
from app.core.response import AppError
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_messages import MessageJava, events, send
from tests.chat.test_read_tools import FakeToolReader, use_reader
from tests.chat.test_register import CHOCO
from tests.chat.test_tools import room_of, use_agent

ITEMS = f"/api/pets/{CHOCO}/observation-items"
CYCLES = f"/api/pets/{CHOCO}/observation-cycles"


@pytest.fixture
def java() -> MessageJava:
    return MessageJava()


def photo_path(cycle: int) -> str:
    return f"{CYCLES}/{cycle}/photo"


def png(width: int = 40, height: int = 30) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 80, 80)).save(out, "PNG")
    return out.getvalue()


class FakeFileReader(FakeToolReader):
    """[가짜 READ 실행 + 파일 응답]
    - files : 경로별 (Content-Type, 바이트). 없는 경로는 404(BackendError 대신 AppError 4xx)
    - 받은 파일 경로(file_calls) 기록"""

    def __init__(self, files: dict[str, tuple[str, bytes]], **kwargs) -> None:
        super().__init__(**kwargs)
        self.files = files
        self.file_calls: list[tuple[str, dict]] = []

    async def read_file(self, path: str, params: dict) -> tuple[str, bytes]:
        self.file_calls.append((path, params))
        if path not in self.files:
            raise AppError("NOT_FOUND", 404, "사진이 없습니다.")
        return self.files[path]


def observation_reader(files: dict[str, tuple[str, bytes]]) -> FakeFileReader:
    return FakeFileReader(
        files,
        by_path={
            ITEMS: [{"obsrvArtclSn": 5, "obsrvArtclNm": "등 혹"}],
            CYCLES: [
                {"obsrvCyclSn": 11, "obsrvSz": 10, "obsrvChgCd": "HLTC0001"},
                {"obsrvCyclSn": 12, "obsrvSz": 12, "obsrvChgCd": "HLTC0002"},
            ],
        },
    )


def photo_agent(*cycles: int) -> FakeToolAgent:
    follows = (
        ("list_observation_cycles", {"obsrv_artcl_sn": 5}),
        *(("get_observation_photo", {"obsrv_cycl_sn": cycle}) for cycle in cycles),
    )
    return FakeToolAgent("list_observation_items", {}, follows=follows)


# 카탈로그


def test_파일_응답_도구는_response_file로_싣고_JSON_도구는_None이어야_한다():
    photo = tools.read_entry("get_observation_photo")
    assert photo is not None
    assert photo.response == catalog.RESPONSE_FILE
    assert tools.read_entry("list_observation_cycles").response is None


def test_받은_공동양육_초대_목록_도구를_실어야_한다():
    entry = tools.read_entry("list_received_caregiver_invitations")
    assert entry is not None
    assert entry.call.path == "/api/caregiver-invitations/received"
    assert entry.response is None


# 실행 흐름


def test_관찰_사진은_JSON으로_읽지_않고_image_블록으로_LLM에_넘겨야_한다(client, java):
    agent = use_agent(client, photo_agent(11, 12))
    reader = use_reader(
        client,
        observation_reader(
            {photo_path(11): ("image/png", png()), photo_path(12): ("image/jpeg", png())}
        ),
    )
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 지난번 관찰 사진이랑 비교해 줘"))

    assert [path for path, _ in reader.file_calls] == [photo_path(11), photo_path(12)]
    assert photo_path(11) not in [path for path, _ in reader.calls]
    photos = agent.results[-2:]
    assert all(isinstance(result, ReadImage) for result in photos)
    kind, data = photos[0].images[0]
    assert kind == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(data))) as opened:
        assert opened.format == "JPEG"
    # 턴 로그/진행 기록에 남는 글에는 바이트가 없음
    assert data not in str(photos[0])


def test_사진이_없는_회차는_실패_글로_이어_가야_한다(client, java):
    agent = use_agent(client, photo_agent(11))
    use_reader(client, observation_reader({}))
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 관찰 사진 보여 줘"))

    assert agent.results[-1] == rules.READ_FAILED
    assert not isinstance(agent.results[-1], ReadImage)


def test_이미지가_아닌_응답은_실패_글이어야_한다(client, java):
    agent = use_agent(client, photo_agent(11))
    use_reader(client, observation_reader({photo_path(11): ("application/json", b"{}")}))
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 관찰 사진 보여 줘"))

    assert agent.results[-1] == rules.READ_FAILED


def test_열_수_없는_사진은_실패_글이어야_한다(client, java):
    agent = use_agent(client, photo_agent(11))
    use_reader(client, observation_reader({photo_path(11): ("image/png", b"not image")}))
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 관찰 사진 보여 줘"))

    assert agent.results[-1] == rules.READ_FAILED


def test_앞_결과에_없는_회차_번호면_Java를_부르지_않아야_한다(client, java):
    agent = use_agent(client, FakeToolAgent("get_observation_photo", {"obsrv_cycl_sn": 99}))
    reader = use_reader(client, observation_reader({photo_path(99): ("image/png", png())}))
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 관찰 사진 보여 줘"))

    assert reader.file_calls == []
    assert isinstance(agent.results[0], ToolFailed)


def test_큰_사진은_긴_변_1568px로_줄여야_한다(client, java):
    agent = use_agent(client, photo_agent(11))
    use_reader(client, observation_reader({photo_path(11): ("image/png", png(3000, 1000))}))
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 관찰 사진 보여 줘"))

    _, data = agent.results[-1].images[0]
    with Image.open(io.BytesIO(base64.b64decode(data))) as opened:
        assert max(opened.size) == 1568


def test_JSON_READ_도구는_지금처럼_read로_불러야_한다(client, java):
    use_agent(client, FakeToolAgent("list_observation_items", {}))
    reader = use_reader(client, observation_reader({}))
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 관찰 항목 뭐 있어?"))

    assert [path for path, _ in reader.calls] == [ITEMS]
    assert reader.file_calls == []


def test_Java_502면_실패_글이어야_한다(client, java):
    agent = use_agent(client, photo_agent(11))
    reader = observation_reader({})

    async def broken(path: str, params: dict) -> tuple[str, bytes]:
        raise external_error()

    reader.read_file = broken
    use_reader(client, reader)
    room = room_of(client, java, pet_sn=CHOCO)

    events(send(client, room, "초코 관찰 사진 보여 줘"))

    assert agent.results[-1] == rules.READ_FAILED


# tool_result 모양


def test_사진_결과는_tool_result에_image와_text_블록으로_들어가야_한다():
    result = ReadImage("관찰 사진 1장", [("image/jpeg", "QUJD")])
    use = {"type": "tool_use", "id": "toolu_1", "name": "get_observation_photo", "input": {}}
    call = tools.parse("get_observation_photo", {}, "toolu_1")

    messages = with_result([], (use,), call, result)

    block = messages[-1]["content"][0]
    assert block["tool_use_id"] == "toolu_1"
    assert block["content"] == [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}},
        {"type": "text", "text": "관찰 사진 1장"},
    ]
    assert "is_error" not in block
    assert isinstance(result, ReadMore)


def test_글_결과는_tool_result_content가_지금처럼_글이어야_한다():
    use = {"type": "tool_use", "id": "toolu_1", "name": "list_pets", "input": {}}
    call = tools.parse("list_pets", {}, "toolu_1")

    messages = with_result([], (use,), call, "결과")

    assert messages[-1]["content"][0]["content"] == "결과"
