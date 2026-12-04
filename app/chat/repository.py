from dataclasses import dataclass
from typing import Annotated, Protocol

import httpx2
from fastapi import Depends, Request
from pydantic import BaseModel, Field, ValidationError

from app.chat.schemas import (
    ConversationDetail,
    ConversationMessage,
    ConversationSummary,
    RouteItem,
)
from app.core.auth import REQUESTED_WITH
from app.core.backend import (
    call_backend,
    external_error,
    fetch_backend_file,
    get_backend_client,
)
from app.core.config import Settings, get_settings

# Java 대화 내부 API (저장, 암호화, 본인 대화 판정은 Java)
CONVERSATIONS_PATH = "/internal/ai/conversations"
# Java 등록 맥락 내부 API (반려동물 결정, 같은 이름 케어 항목 안내)
REGISTER_CONTEXT_PATH = "/internal/ai/register-context"
# FN-ADM-080-04 : Java 라우팅 매핑표 내부 API, 관리자 수정은 다음 호출부터 반영
ROUTES_PATH = "/internal/ai/routes"
REQUESTED_WITH_HEADER = "X-Requested-With"


class ConversationContext(ConversationDetail):
    # 컨텍스트 요약 (Java 내부 응답에만, React 응답에는 안 실음)
    smry_cn: str | None = None
    # 요약 경계선 : 이 msgSeq까지 요약에 들어감
    smry_end_msg_seq: int | None = None


class ConversationRepository(Protocol):
    async def create_room(
        self, pet_sn: int | None, title: str, first_cn: str
    ) -> ConversationSummary: ...

    async def list_rooms(self, pet_sn: int | None) -> list[ConversationSummary]: ...

    async def get_room(self, room_sn: int) -> ConversationContext: ...

    async def delete_room(self, room_sn: int) -> None: ...

    async def update_title(self, room_sn: int, title: str) -> ConversationSummary: ...

    async def add_message(
        self, room_sn: int, role_cd: str, cn: str, cmptn_yn: bool = True
    ) -> ConversationMessage: ...

    async def save_summary(self, room_sn: int, cn: str, end_msg_seq: int) -> None: ...


class JavaConversationRepository:
    # 회원 판정은 Java(브라우저 Cookie), 인증 오류와 404는 Java 응답 그대로 전달
    def __init__(self, client: httpx2.AsyncClient, settings: Settings, cookie: str | None) -> None:
        self._client = client
        self._settings = settings
        # Java RequestedWithFilter가 /internal/**의 POST/PUT/PATCH/DELETE에도 적용
        self._headers = {REQUESTED_WITH_HEADER: REQUESTED_WITH}
        if cookie:
            self._headers["Cookie"] = cookie

    async def create_room(
        self, pet_sn: int | None, title: str, first_cn: str
    ) -> ConversationSummary:
        body = {"petSn": pet_sn, "cnvrsTtl": title, "cnvrsCn": first_cn}
        data = await self._call("POST", CONVERSATIONS_PATH, json=body)
        return _parse(ConversationSummary, data)

    async def list_rooms(self, pet_sn: int | None) -> list[ConversationSummary]:
        params = {} if pet_sn is None else {"petSn": pet_sn}
        data = await self._call("GET", CONVERSATIONS_PATH, params=params)
        if not isinstance(data, list):
            raise external_error()
        return [_parse(ConversationSummary, item) for item in data]

    async def get_room(self, room_sn: int) -> ConversationContext:
        data = await self._call("GET", f"{CONVERSATIONS_PATH}/{room_sn}")
        return _parse(ConversationContext, data)

    async def delete_room(self, room_sn: int) -> None:
        await self._call("DELETE", f"{CONVERSATIONS_PATH}/{room_sn}")

    async def update_title(self, room_sn: int, title: str) -> ConversationSummary:
        # 첫 답변 요약 제목, 암호화는 Java
        body = {"cnvrsTtl": title}
        data = await self._call("PATCH", f"{CONVERSATIONS_PATH}/{room_sn}", json=body)
        return _parse(ConversationSummary, data)

    async def add_message(
        self, room_sn: int, role_cd: str, cn: str, cmptn_yn: bool = True
    ) -> ConversationMessage:
        # FN-AIM-002-07 : 미완료 답변만 cmptnYn 전송 (Java 기본값 true), msgSeq는 Java 채번
        body = {"roleCd": role_cd, "cnvrsCn": cn}
        if not cmptn_yn:
            body["cmptnYn"] = False
        data = await self._call("POST", f"{CONVERSATIONS_PATH}/{room_sn}/messages", json=body)
        return _parse(ConversationMessage, data)

    async def save_summary(self, room_sn: int, cn: str, end_msg_seq: int) -> None:
        # 방당 1행 덮어쓰기, 경계선이 더 클 때만 바꿈, 암호화는 Java
        body = {"smryCn": cn, "smryEndMsgSeq": end_msg_seq}
        await self._call("PUT", f"{CONVERSATIONS_PATH}/{room_sn}/summary", json=body)

    async def _call(self, method: str, path: str, **kwargs):
        return await call_backend(
            self._client, self._settings, method, path, headers=self._headers, **kwargs
        )


def _parse[T: BaseModel](model: type[T], data) -> T:
    # Java 응답 모양 불일치 시 502 : 받은 값을 React에 그대로 넘기지 않음
    try:
        return model.model_validate(data)
    except ValidationError:
        raise external_error() from None


def get_conversation_repository(
    request: Request,
    client: Annotated[httpx2.AsyncClient, Depends(get_backend_client)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ConversationRepository:
    return JavaConversationRepository(client, settings, request.headers.get("cookie"))


@dataclass(frozen=True)
class AiSettings:
    # FN-AIM-002-02 : SYS_STNG_AI_TKN_UPLMT_CNT 답변 최대 생성 토큰
    max_tokens: int = 4500
    # FN-AIM-011-15 : SYS_STNG_AI_CNVRS_TURN_CNT 컨텍스트 턴 수, 15턴마다 요약
    context_turns: int = 15


def get_ai_settings() -> AiSettings:
    # 가짜 : 명세 기본값, Java 설정값 조회 내부 API가 생기면 교체
    return AiSettings()


@dataclass(frozen=True)
class PetInfo:
    pet_sn: int
    pet_nm: str
    # FN-AIM-012-08 : 이 반려동물의 케어 항목 이름
    care_artcl_nms: tuple[str, ...] = ()
    # FN-AIM-012-04 : 같은 이름 반려동물 구별(종 이름, 품종 이름), LLM에 안 보냄
    pet_se_nm: str | None = None
    vrty_nm: str | None = None


class RegisterContextRepository(Protocol):
    # 쿠키 회원이 양육하는 반려동물
    async def get_pets(self) -> list[PetInfo]: ...


class RegisterContextItem(BaseModel):
    # Java GET /internal/ai/register-context 응답 원소
    pet_sn: int = Field(alias="petSn")
    pet_nm: str = Field(alias="petNm")
    care_artcl_nms: list[str] = Field(default_factory=list, alias="careArtclNms")
    # 백엔드 배포 전에는 없을 수 있음
    pet_se_nm: str | None = Field(default=None, alias="petSeNm")
    vrty_nm: str | None = Field(default=None, alias="vrtyNm")


class JavaRegisterContextRepository:
    # 회원 판정은 Java(브라우저 Cookie). careArtclNms는 케어 항목 API가 생길 때까지 빈 배열
    def __init__(self, client: httpx2.AsyncClient, settings: Settings, cookie: str | None) -> None:
        self._client = client
        self._settings = settings
        self._headers = {REQUESTED_WITH_HEADER: REQUESTED_WITH}
        if cookie:
            self._headers["Cookie"] = cookie

    async def get_pets(self) -> list[PetInfo]:
        data = await call_backend(
            self._client, self._settings, "GET", REGISTER_CONTEXT_PATH, headers=self._headers
        )
        if not isinstance(data, list):
            raise external_error()
        items = [_parse(RegisterContextItem, item) for item in data]
        return [
            PetInfo(i.pet_sn, i.pet_nm, tuple(i.care_artcl_nms), i.pet_se_nm, i.vrty_nm)
            for i in items
        ]


def get_register_context_repository(
    request: Request,
    client: Annotated[httpx2.AsyncClient, Depends(get_backend_client)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> RegisterContextRepository:
    return JavaRegisterContextRepository(client, settings, request.headers.get("cookie"))


class ToolReader(Protocol):
    # 도구 흐름 READ : Java 공개 API GET의 ApiResponse data (4xx, 5xx는 BackendError, AppError)
    # body : 저장 안 하는 POST READ(저장 전 중복 확인 등)의 JSON 본문, 있으면 POST
    async def read(self, path: str, params: dict, body: dict | None = None) -> object: ...

    # 파일 응답 READ(response: "file") : (Content-Type, 바이트), 4xx/5xx는 read와 같음
    async def read_file(self, path: str, params: dict) -> tuple[str, bytes]: ...


class JavaToolReader:
    """[READ 도구 실행]
    - 회원 판정과 소유 검사는 Java 공개 API 그대로 (브라우저 Cookie 전달, mbrSn 미전달)
    """

    def __init__(self, client: httpx2.AsyncClient, settings: Settings, cookie: str | None) -> None:
        self._client = client
        self._settings = settings
        self._headers = {REQUESTED_WITH_HEADER: REQUESTED_WITH}
        if cookie:
            self._headers["Cookie"] = cookie

    async def read(self, path: str, params: dict, body: dict | None = None) -> object:
        if body is not None:
            return await call_backend(
                self._client,
                self._settings,
                "POST",
                path,
                params=params,
                json=body,
                headers=self._headers,
            )
        return await call_backend(
            self._client, self._settings, "GET", path, params=params, headers=self._headers
        )

    async def read_file(self, path: str, params: dict) -> tuple[str, bytes]:
        return await fetch_backend_file(
            self._client, self._settings, path, params=params, headers=self._headers
        )


def get_tool_reader(
    request: Request,
    client: Annotated[httpx2.AsyncClient, Depends(get_backend_client)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ToolReader:
    return JavaToolReader(client, settings, request.headers.get("cookie"))


class ReceiptSaveChecker(Protocol):
    # 영수증 저장 전 확인(가계부 중복, 가까운 예정 일정) : Java 공개 API POST, data 그대로
    async def check(self, recpt_sn: int, body: dict) -> object: ...


RECEIPT_SAVE_CHECK_PATH = "/api/receipts/{recptSn}/save-check"


class JavaReceiptSaveChecker:
    """[영수증 저장 전 확인] 저장은 하지 않는 POST
    - 회원 판정과 소유 검사는 Java (브라우저 Cookie 전달)
    """

    def __init__(self, client: httpx2.AsyncClient, settings: Settings, cookie: str | None) -> None:
        self._client = client
        self._settings = settings
        self._headers = {REQUESTED_WITH_HEADER: REQUESTED_WITH}
        if cookie:
            self._headers["Cookie"] = cookie

    async def check(self, recpt_sn: int, body: dict) -> object:
        path = RECEIPT_SAVE_CHECK_PATH.format(recptSn=recpt_sn)
        return await call_backend(
            self._client, self._settings, "POST", path, json=body, headers=self._headers
        )


def get_receipt_save_checker(
    request: Request,
    client: Annotated[httpx2.AsyncClient, Depends(get_backend_client)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ReceiptSaveChecker:
    return JavaReceiptSaveChecker(client, settings, request.headers.get("cookie"))


class RouteRepository(Protocol):
    # FN-AIM-004-09 : 관리자가 고치는 라우팅 매핑표
    async def get_routes(self) -> list[RouteItem]: ...


class JavaRouteRepository:
    # 회원 판정은 Java(브라우저 Cookie) : 로그인 회원이면 같은 표
    def __init__(self, client: httpx2.AsyncClient, settings: Settings, cookie: str | None) -> None:
        self._client = client
        self._settings = settings
        self._headers = {REQUESTED_WITH_HEADER: REQUESTED_WITH}
        if cookie:
            self._headers["Cookie"] = cookie

    async def get_routes(self) -> list[RouteItem]:
        data = await call_backend(
            self._client, self._settings, "GET", ROUTES_PATH, headers=self._headers
        )
        if not isinstance(data, list):
            raise external_error()
        return [_parse(RouteItem, item) for item in data]


def get_route_repository(
    request: Request,
    client: Annotated[httpx2.AsyncClient, Depends(get_backend_client)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> RouteRepository:
    return JavaRouteRepository(client, settings, request.headers.get("cookie"))
