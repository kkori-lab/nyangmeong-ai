import asyncio
import base64
import io
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from collections.abc import Set as AbstractSet
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ValidationError
from pydantic.alias_generators import to_camel

from app.chat import agentstate, catalog, rules, tools, turnlog
from app.chat.clients import (
    CARD_ANALYSIS_NOTE,
    CARD_ASK_FREE_NOTE,
    CARD_ASK_MISSING_NOTE,
    CARD_ASK_NOTE,
    CARD_ASK_PHOTO_NOTE,
    CARD_GUIDE_NOTE,
    CARD_RETRY_NOTE,
    CARD_RUN_NOTE,
    NO_CARD_NOTE,
    PTC_CALL_LIMIT,
    TOOL_LIMIT,
    AnswerError,
    ClassifyError,
    ConversationSummarizer,
    ImageIntentError,
    ImageIntentJudge,
    ReadImage,
    ReadMore,
    RegisterExtractor,
    RunShown,
    ScopeVerdict,
    TitleGenerator,
    ToolAgent,
    ToolDecision,
    ToolFailed,
    with_notes,
    with_result,
)
from app.chat.repository import (
    AiSettings,
    ConversationRepository,
    PetInfo,
    ReceiptSaveChecker,
    RegisterContextRepository,
    RouteRepository,
    ToolReader,
)
from app.chat.schemas import (
    ROLE_AI,
    ROLE_USER,
    ActionCard,
    ActionDraft,
    ActionResultRequest,
    ActionStatus,
    AgentContinueRequest,
    AgentPending,
    AgentResult,
    AnswerDone,
    CardType,
    CheckupCardRequest,
    CheckupCardResult,
    CheckupLabItem,
    CheckupNoCardReason,
    CheckupResult,
    ConversationCreateRequest,
    ConversationDetail,
    ConversationMessage,
    ConversationSummary,
    ExpenseCardRequest,
    ExpenseCardResult,
    ExpenseNoCardReason,
    ImageIntentJudgement,
    ImageIntentKind,
    ImageIntentResult,
    Intent,
    IntentKind,
    LesionCardRequest,
    LesionCardResult,
    LesionKind,
    LesionResult,
    PendingActions,
    PetChoice,
    ReceiptCardRequest,
    ReceiptCardResult,
    ReceiptNoCardReason,
    ReceiptOcr,
    ReceiptOcrDrug,
    ReceiptResult,
    ReceiptResultRequest,
    RegisterCard,
    RegisterDraft,
    RegisterResult,
    RegisterResultRequest,
    StepEvent,
    StreamError,
)
from app.core.backend import BackendError, external_error, failure_reason
from app.core.config import get_settings
from app.core.image import to_jpeg, validate_upload
from app.core.pdf import is_pdf_name, validate_pdf
from app.core.response import AppError

logger = logging.getLogger(__name__)

# FN-AIM-004-09 : 매핑표를 다시 받는 간격
ROUTE_TTL_SEC = 10.0


class RouteCache:
    """[라우팅 매핑표 캐시]
    - 대화 요청 때 받은 지 10초가 지났으면 그 요청의 쿠키로 다시 받음(타이머 없음, 워커마다)
    - Java 실패면 마지막 성공본, 처음부터 실패면 스냅샷(rules.routing_table)"""

    def __init__(
        self, ttl_sec: float = ROUTE_TTL_SEC, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.ttl_sec = ttl_sec
        self.clock = clock
        self._checked_at: float | None = None

    def reset(self) -> None:
        self._checked_at = None
        rules.use_routes(None)

    async def refresh(self, routes: RouteRepository) -> None:
        now = self.clock()
        if self._checked_at is not None and now - self._checked_at < self.ttl_sec:
            return
        # 실패해도 다음 확인은 10초 뒤 : Java가 느릴 때 요청마다 기다리지 않게
        self._checked_at = now
        try:
            rows = rules.route_rows(await routes.get_routes())
        except (AppError, BackendError) as error:
            logger.warning("라우팅 매핑표 받기 실패: %s", type(error).__name__)
            return
        # 이동할 행이 없으면 navigate enum이 비어 LLM 요청이 깨짐 : 앞의 표 유지
        if not any(row.routable for row in rows):
            logger.warning("라우팅 매핑표에 이동할 행 없음: %d행", len(rows))
            return
        rules.use_routes(rows)


route_cache = RouteCache()

# FN-AIM-011-11 : 생성 제목 30자 이내
MAX_TITLE_LENGTH = 30
DEFAULT_TITLE = "새 대화"
# FN-AIM-005-02 : 고정 문구
FALLBACK_MESSAGE = "질문을 이해하지 못했어요. 다시 입력하거나 아래에서 선택해 주세요."
# 서비스 범위 밖 질문 안내
OUT_OF_SCOPE_MESSAGE = (
    "반려동물 케어와 관련된 질문만 도와드릴 수 있어요. "
    "반려동물이나 서비스 이용에 관해 물어봐 주세요."
)
# FN-AIM-002-03 : 의료 고지 문구, 본문 끝에 붙여 저장
DISCLAIMER = "\n\n※ 참고 정보이며 의료 진단이 아닙니다. 이상 징후가 있다면 수의사와 상담하세요."
# FN-AIM-002-07 : 안내 문구
ANSWER_ERROR_MESSAGE = "일시적으로 답변할 수 없어요"
# READ 도구 : 반려동물을 못 정하면 Java 미호출, 고정 문구로 되물음
READ_PET_ASK = "어느 아이의 기록을 볼까요? {names} 중에서 이름을 넣어 다시 물어봐 주세요."
READ_NO_PET = "등록된 반려동물이 없어요. 반려동물을 먼저 등록해 주세요."
# 문장에 쓴 이름이 반려동물 목록에 없음 : 카드/READ 없이 안내
PET_UNKNOWN = "'{names}'라는 아이는 등록돼 있지 않아요. {pets} 중에서 이름을 넣어 다시 말해 주세요."
# 여럿 중 일부만 없음(READ) : 있는 아이는 읽고, 없는 아이는 LLM이 답에서 알림
READ_PET_UNKNOWN_NOTE = (
    "'{names}'라는 아이는 등록돼 있지 않음(이 아이 기록은 없음). 답에서 그렇게 알린다."
)
# 결과 뒤 고른 쓰기 도구의 이름이 목록에 없음 : 카드를 만들지 않고 LLM이 안내
CARD_PET_UNKNOWN_NOTE = (
    "'{names}'라는 아이는 등록돼 있지 않아 카드를 만들지 않음. "
    "등록된 아이({pets}) 중에서 이름을 넣어 다시 말해 달라고 한다."
)
# READ 도구 : 한 번에 읽는 반려동물 상한과 Java 동시 호출 수
READ_MAX_PETS = 10
READ_CONCURRENCY = 4
# READ 결과 글의 마리별 머리줄 : LLM이 "선택된 반려동물 기준" 같은 말을 지어내지 않게
READ_PET_LABEL = "조회한 반려동물: {name}"
# 프로그래밍식 도구 호출 시험 : 코드에 돌려주는 tool_result 글(회원에게 안 보임)
# allowed_callers는 보안 경계가 아니라 서버가 막음(문서). 읽기 도구만 코드에서 허용
CODE_NOT_READ = (
    "이 도구는 코드에서 부를 수 없음. 읽기 도구만 코드에서 부르고 나머지는 코드 밖에서 부른다."
)
CODE_NO_FILE = "이 도구는 사진을 돌려줘 코드에서 부를 수 없음. 코드 밖에서 부른다."
CODE_LIMIT = "코드 안 도구 호출 상한({limit}번)을 넘어 실행하지 않음. 받은 결과로 답한다."
# READ 결과를 본 LLM이 쓰기 도구를 고른 경우의 tool_result : 카드는 done.action으로 전달
# 결과 뒤 navigate의 결과 글 : 화면은 옮기지 않고 답 아래 바로가기 버튼(done.shortcut)
ROUTE_SHOWN = (
    "화면을 옮기지 않음. 답 아래에 '{name}' 바로가기 버튼을 보여 줌. "
    "답 끝에 그 버튼으로 갈 수 있다고 한 문장으로 안내한다."
)
# 이동 먼저 고른 섞인 메시지에서 답변이 0자일 때 : 화면 바로가기 안내
ROUTE_EMPTY_MESSAGE = "'{name}' 바로가기를 눌러 주세요."
ACTION_SHOWN = (
    "확인 카드를 만듦(아직 저장 안 됨). 카드 내용: {summary}. "
    "회원이 대화로 '등록해 줘'라고 말해야 저장된다. 카드 내용을 그대로 보여 주고, "
    "맞으면 '등록해 줘'라고 말해 달라고 한두 문장으로 안내한다. "
    # 회원은 "카드"를 모름 (검증 1회차 실측 "삭제 확인 카드를 띄워 두었습니다")
    "회원에게 '카드'·'확인 카드'라는 말을 쓰지 않고 '아래 내용'이라고 한다."
)
# 동사형 명령 : READ 뒤 카드도 빈 칸이 없으면 확인 말 없이 이 턴에 실행 지시
ACTION_RUN_SHOWN = (
    "확인 카드를 만듦. 카드 내용: {summary}. 회원이 바로 하라고 했으므로 이 턴에 실행된다. "
    "확인을 묻지 말고 카드 내용을 짧게 보여 준 뒤 '등록할게요.'로 끝낸다. "
    "카드에서 확인하라거나 확인 말을 해 달라고 하지 않는다. "
    # 바로 실행 글에 "아래 내용을 확인해 주세요"
    "회원에게 '카드'·'확인 카드'라는 말과 '아래 내용을 확인해 달라'는 말을 쓰지 않는다."
)
# 확인 카드를 모달 대신 채팅으로 확인 : 카드 턴의 저장 글과 다음 턴의 확인/취소
ACTION_ASK_MISSING = "아직 {names} 비어 있어요. 말로 알려 주세요."
# FN-AIM-012-04 : 같은 이름 반려동물이라 못 정함(칩이 모두 같은 이름)
ACTION_ASK_SAME_PET = "{name} {count}. 칩에서 고르거나 '{hint} {pet}'처럼 알려 주세요."
ACTION_ASK_SAME_PET_CHIP = "{name} {count}. 칩에서 골라 주세요."
ACTION_ASK_MISSING_REST = "아직 {names} 비어 있어요."
# 빈 칸에 표시 이름(LLM 칸 설명)이 하나도 없을 때 : Java 칸 이름을 보이지 않음
# 회원은 "카드"를 모름, 화면 위치는 "아래 내용"으로 표현
ACTION_ASK_MISSING_UNNAMED = "아래 내용에 빈 칸이 있어요. 말로 알려 주세요."
ACTION_ASK_MISSING_UNNAMED_NO = "아래 {no}번 내용에 빈 칸이 있어요. 말로 알려 주세요."
# 빈 반려동물 칸의 이름(되물음 글)
PET_LABEL = "반려동물"
ACTION_ASK_CONFIRM = "맞으면 '등록해 줘'라고 말해 주세요. 바꿀 내용은 말로 알려 주시면 고칠게요."
ACTION_EXECUTE_MESSAGE = "등록할게요."
# 사진(file) 칸만 빈 카드의 확인 말 : 버튼을 말하지 않고 사진은 카드에서 받음
# lesion-card(React가 분석한 사진을 붙임)와 대화로 만든 관찰 카드(회원이 올림)에 같이 맞는 글
ACTION_EXECUTE_PHOTO_MESSAGE = "사진을 올려 주시면 등록할게요."
# 카드 턴 : 사진 칸이 빈 카드의 안내 줄(카드 여럿이면 번호)
ACTION_ASK_PHOTO = "사진을 올려 주세요."
ACTION_ASK_PHOTO_NO = "{no}번에 쓸 사진을 올려 주세요."
# 카드 턴 : 회원이 말한 수가 Java 소수 자리보다 길어 반올림했을 때
ACTION_ROUNDED = "소수 {place} 자리까지라 {value}로 적을게요."
DECIMAL_PLACES = {1: "첫째", 2: "둘째", 3: "셋째"}
# 카드 요약의 수치 단위 : 같은 카드의 코드 칸 이름으로(코드 값은 쓰지 않음)
# tool_prompts.yaml 답변 단위와 같음
VALUE_UNITS = {"체중": "kg", "식사량": "g", "음수량": "ml", "산책": "분"}
# 실행 실패(Java 400 칸 오류) : Java 칸 이름/Java 문구 대신 칸 표시 이름 사용
ACTION_FAILED_FIX = "{names} 다시 확인해 주세요."
ACTION_FAILED_FIX_UNNAMED = "입력값을 다시 확인해 주세요."
ACTION_DROP_MESSAGE = "등록하지 않았어요."
# 한 메시지 여러 명령 : 한 메시지 확인 카드 최대 수(에이전트에서 프론트 합의 뒤 8)
ACTION_MAX_CARDS = 3
# 에이전트 turnlog 태그 : 이미 실행한 쓰기를 다시 고름, done.pending을 줌
AGENT_REPEAT = "agent_repeat"
AGENT_PENDING = "agent_pending"
# 바로 실행된 턴 답에 확인 말 안내, 이력의 같은 쓰기 반복
RUN_CONFIRM_TEXT = "run_confirm_text"
WRITE_REPEAT = "write_repeat"
# 쓰기 카드 뒤 이어 주는 말이 있을 때 남은 쓰기 도구를 이어 고르는 tool_result
ACTION_CHAINED = (
    "확인 카드를 만듦(아직 저장 안 됨). 이 메시지에 다른 쓰기 요청(기록·등록·수정·삭제)이 남았으면 "
    "그 쓰기 도구를 부르고, 남은 것이 없으면 아무 글도 쓰지 않고 끝낸다."
)
# 카드가 둘 이상일 때 : 번호 붙은 요약 줄, 빈 칸은 카드 번호로 표시
ACTION_ASK_LINE = "{no}. {summary}"
ACTION_ASK_MISSING_NO = "아직 {no}번의 {names} 비어 있어요. 말로 알려 주세요."
# 카드 여럿에서 같은 이름 반려동물이라 못 정함 : 카드 하나일 때 문구에 번호, 남은 빈 칸은 이어서
ACTION_ASK_SAME_PET_NO = "{no}번: {line}"
ACTION_ASK_MISSING_REST_NO = "아직 {no}번의 {names} 비어 있어요."
# 번호 요약 줄이 없는 글(앞 카드 되살린 턴) : 번호 대신 카드 이름
ACTION_ASK_SAME_PET_WHO = "{who}: {line}"
ACTION_ASK_MISSING_REST_WHO = "아직 {who}의 {names} 비어 있어요."
ACTION_ASK_MISSING_UNNAMED_WHO = "아래 {who} 내용에 빈 칸이 있어요. 말로 알려 주세요."
# 수정 도구(경로 번호 칸) : 번호를 이 턴 READ 결과에서 못 정하면 카드 없이 안내
ACTION_TARGET_MISSING = (
    "바꿀 대상을 이 턴 읽기 결과에서 찾지 못해 카드를 띄우지 않음. "
    "어떤 것을 바꿀지 이름이나 날짜를 넣어 다시 말해 달라고 한두 문장으로 안내한다."
)
TARGET_MISSING_MESSAGE = "바꿀 {target}을 찾지 못했어요. 이름이나 날짜를 넣어 다시 말해 주세요."
# 등록 도구의 본문 필수 번호 칸(관찰 기록의 obsrvArtclSn)을 못 정함
ACTION_ADD_TARGET_MISSING = (
    "기록할 대상을 이 턴 읽기 결과에서 찾지 못해 카드를 띄우지 않음. "
    "어떤 것에 기록할지 이름을 넣어 다시 말해 달라고 한두 문장으로 안내한다."
)
ADD_TARGET_MISSING_MESSAGE = "기록할 {target}을 찾지 못했어요. 이름을 넣어 다시 말해 주세요."
# READ 답변이 오류 없이 0자로 끝남 : 오류 대신 안내 글
READ_EMPTY_CARD_MESSAGE = "아래 내용이 맞으면 '등록해 줘'라고 말해 주세요."
READ_EMPTY_MESSAGE = "요청을 처리하지 못했어요. 이름이나 날짜를 넣어 다시 말해 주세요."
# 확인 카드 문구의 동사 : 위 문구는 등록 기준. 카드가 모두 수정(PATCH)이면 "수정",
# 등록/수정이 섞이면 "진행" (수정 카드에 "'등록해 줘'"를 안내해 LLM이 앞 안내를 잘못이라고 함)
ACTION_VERB_ADD = "등록"
ACTION_VERB_UPDATE = "수정"
ACTION_VERB_MIXED = "진행"
# 삭제 도구 : 카드가 모두 DELETE면 "삭제"
ACTION_VERB_DELETE = "삭제"
DELETE = "DELETE"
# 삭제 카드는 고칠 칸이 없어 확인 말 안내만 표시
ACTION_ASK_DELETE = "맞으면 '삭제해 줘'라고 말해 주세요."
# 삭제류 카드가 자기 동사(해제 등)를 가질 때
ACTION_ASK_DELETE_VERB = "맞으면 '{verb}해 줘'라고 말해 주세요."
# 삭제 카드에 "응"/"네"만 : 실행하지 않고 다시 안내 (삭제 동사가 든 말만 실행)
ACTION_DELETE_CONFIRM = "지우려면 '삭제해 줘'라고 말해 주세요."
# 카드 턴 도구 고르기 : 마지막 회원 메시지 뒤에 떠 있는 카드를 알림
# 대화 기록만으로는 실행 글("해제할게요.") 뒤 같은 카드가 다시 떠 있는지 LLM이 모름
CARDS_NOTE = "\n\n(대화창에 아직 실행하지 않은 확인 카드가 떠 있음: {cards})"
# 카드 턴에 도구 고르기 장애 : 실행하지 않고 카드를 다시 줌
ACTION_RETRY_MESSAGE = "잠시 답을 정하지 못했어요. 아래 내용을 확인하고 다시 말해 주세요."
# 카드 없는 취소/확인 말 : 초안, LLM이 앞 대화에 맞게 다시 씀
NO_CARD_MESSAGE = "지금 확인을 기다리는 내용이 없어요."
ACTION_DELETE_TARGET_MISSING = (
    "지울 대상을 이 턴 읽기 결과에서 찾지 못해 카드를 띄우지 않음. "
    "어떤 것을 지울지 이름이나 날짜를 넣어 다시 말해 달라고 한두 문장으로 안내한다."
)
DELETE_TARGET_MISSING_MESSAGE = (
    "지울 {target}을 찾지 못했어요. 이름이나 날짜를 넣어 다시 말해 주세요."
)
# 도구별 동사 : tool_prompts.yaml verb(지정/구매/수락/거절/종료/진행), 없으면 메서드 사용
# 위 문구의 "등록"을 그 동사로 바꿈. 번호를 못 정했을 때 글도 그 동사로("진행"이면 동사 없이)
VERB_TARGET_MISSING_MESSAGE = "{verb}할 {target}을 찾지 못했어요. 이름을 넣어 다시 말해 주세요."
PROCEED_TARGET_MISSING_MESSAGE = "{target}을 찾지 못했어요. 이름을 넣어 다시 말해 주세요."
ACTION_VERB_TARGET_MISSING = (
    "{verb}할 대상을 이 턴 읽기 결과에서 찾지 못해 카드를 띄우지 않음. "
    "어떤 것을 {verb}할지 이름을 넣어 다시 말해 달라고 한두 문장으로 안내한다."
)


def _method_verb(method: str) -> str:
    upper = method.upper()
    if upper == "PATCH":
        return ACTION_VERB_UPDATE
    if upper == DELETE:
        return ACTION_VERB_DELETE
    return ACTION_VERB_ADD


def action_verb(methods: Sequence[str]) -> str:
    """카드 call.method 목록 -> 확인 문구 동사(등록/수정/삭제/진행)"""
    return _joined_verb([_method_verb(method) for method in methods])


def entry_verb(entry: "catalog.CatalogEntry") -> str:
    """도구 하나의 확인 문구 동사 : tool_prompts.yaml verb, 없으면 HTTP 메서드 사용"""
    return entry.verb or _method_verb(entry.call.method)


def _card_verb(card: ActionCard) -> str:
    entry = tools.card_entry(card.tool)
    if entry is not None and entry.verb:
        return entry.verb
    return _method_verb(card.call.method)


def _joined_verb(verbs: Sequence[str]) -> str:
    # 카드 여럿의 동사가 다르면 "진행"
    kinds = set(verbs)
    if len(kinds) == 1:
        return next(iter(kinds))
    return ACTION_VERB_MIXED if len(kinds) > 1 else ACTION_VERB_ADD


def is_delete(card: "ActionCard | catalog.CatalogEntry") -> bool:
    # DELETE이거나 동사가 "삭제"인 카드
    if card.call.method.upper() == DELETE:
        return True
    entry = card if isinstance(card, catalog.CatalogEntry) else tools.card_entry(card.tool)
    return entry is not None and entry.verb == ACTION_VERB_DELETE


def _own_verb(entry: "catalog.CatalogEntry") -> str | None:
    # 삭제류 도구의 자기 동사(해제 등) : "삭제"/"진행"/없음이면 None
    verb = entry.verb
    return verb if verb and verb not in (ACTION_VERB_DELETE, ACTION_VERB_MIXED) else None


def _delete_verb(cards: Sequence[ActionCard]) -> str | None:
    # 모두 삭제류 카드이고 자기 동사가 하나로 같으면 그 동사(해제 등), 아니면 None
    if not cards or not all(is_delete(card) for card in cards):
        return None
    verbs = {_own_verb(e) if (e := tools.card_entry(card.tool)) else None for card in cards}
    return verbs.pop() if len(verbs) == 1 else None


def _worded(message: str, cards: Sequence[ActionCard]) -> str:
    # 등록 기준 문구를 카드 종류의 동사로 교체
    verb = _joined_verb([_card_verb(card) for card in cards])
    return message.replace(ACTION_VERB_ADD, verb)


async def _fixed(text: str) -> AsyncIterator[str]:
    yield text


def _target_missing(entry: "catalog.CatalogEntry") -> str:
    # 대상 못 찾음 글 : 문구 틀은 "{target}을"로 쓰고 조사는 여기서 받침 보고 결정
    target = entry.target or entry.label or "대상"
    return _object_josa(_target_missing_text(entry, target), target)


def _target_missing_text(entry: "catalog.CatalogEntry", target: str) -> str:
    if is_delete(entry) and _own_verb(entry) is None:
        return DELETE_TARGET_MISSING_MESSAGE.format(target=target)
    if entry.verb == ACTION_VERB_MIXED:
        return PROCEED_TARGET_MISSING_MESSAGE.format(target=target)
    if entry.verb:
        return VERB_TARGET_MISSING_MESSAGE.format(verb=entry.verb, target=target)
    if entry.call.method == "PATCH":
        return TARGET_MISSING_MESSAGE.format(target=target)
    return ADD_TARGET_MISSING_MESSAGE.format(target=target)


def _object_josa(text: str, word: str) -> str:
    # "{word}을" -> 받침이 없으면 "{word}를" ("공동양육자를"/"관찰 항목을")
    return text.replace(word + "을", _names_object([word]), 1)


def _target_missing_note(entry: "catalog.CatalogEntry") -> str:
    # 읽기 결과를 본 LLM에 주는 tool_result 글
    if is_delete(entry) and _own_verb(entry) is None:
        return ACTION_DELETE_TARGET_MISSING
    if entry.verb and entry.verb != ACTION_VERB_MIXED:
        return ACTION_VERB_TARGET_MISSING.format(verb=entry.verb)
    return ACTION_TARGET_MISSING if entry.call.method == "PATCH" else ACTION_ADD_TARGET_MISSING


# SSE 이벤트 하나 : (이름, 내용)
Event = tuple[str, BaseModel | dict]
# 에이전트 루프 step 이벤트를 받는 곳 : 답변 스트림을 읽는 _search_answer가 정함
# 도구 고르기 중 코드 안 READ(프로그래밍식 도구 호출 시험)는 이 값이 없어 안 보냄
_STEP_SINK: ContextVar[Callable[[StepEvent], None] | None] = ContextVar("step_sink", default=None)


def _step(entry: "catalog.CatalogEntry", kind: str) -> None:
    sink = _STEP_SINK.get()
    if sink is not None:
        # 표시 이름이 없는 도구 : 영어 도구 이름 대신 "정보"(프론트 "○○ 확인 중이에요…")
        label = entry.label or "정보"
        sink(StepEvent(tool=entry.name, label=label, kind=kind))


async def create_conversation(
    repo: ConversationRepository, titles: TitleGenerator, request: ConversationCreateRequest
) -> ConversationSummary:
    # FN-AIM-011-11 : 제목은 첫 메시지로 1회 생성, 30자 제한은 서버에서 적용
    title = _cut_title(await titles.generate(request.cnvrs_cn)) or DEFAULT_TITLE
    # FN-AIM-011-07, FN-AIM-011-14 : 방과 첫 메시지 함께 저장 (Java 단일 트랜잭션)
    return await repo.create_room(request.pet_sn, title, request.cnvrs_cn)


def _cut_title(text: str) -> str:
    # 30자에서 자른 뒤 끝 공백 제거
    return text.strip()[:MAX_TITLE_LENGTH].rstrip()


async def list_conversations(
    repo: ConversationRepository, pet_sn: int | None
) -> list[ConversationSummary]:
    # FN-AIM-011-08, FN-AIM-011-09
    return await repo.list_rooms(pet_sn)


async def get_conversation(repo: ConversationRepository, room_sn: int) -> ConversationDetail:
    # FN-AIM-011-10 : 남의 방은 Java가 없는 방과 같은 404 응답
    # 요약 칸(내부용)은 React 응답에서 뺌
    room = await repo.get_room(room_sn)
    inner = room.model_dump(exclude={"smry_cn", "smry_end_msg_seq"})
    detail = ConversationDetail.model_validate(inner)
    # 인식 실패 영수증 번호와 결과 없는 카드 숨은 줄은 뗌
    shown = [_shown(m) for m in detail.messages]
    # FN-AIM-012-16 : 가장 최근 묶음의 결과 없는 카드, 다른 창/기기에서 되살림
    return detail.model_copy(
        update={"messages": shown, "pending_actions": pending_actions(detail.messages)}
    )


async def delete_conversation(repo: ConversationRepository, room_sn: int) -> None:
    # FN-AIM-011-13 : 물리 삭제
    await repo.delete_room(room_sn)


@dataclass(frozen=True)
class Judged:
    intent: Intent
    # SEARCH일 때 연관 바로가기
    shortcut: Intent | None = None
    # FALLBACK일 때 서비스 범위 밖 질문 여부 : 안내 문구만 다름
    out_of_scope: bool = False
    # 사용법 질문일 때 답변 근거로 쓸 안내서 청크 id (SEARCH로 응답)
    guide_ids: tuple[str, ...] = ()
    # 도구 흐름(tool calling 1단계) : 이미 시작한 답변 스트림, 등록 도구 인자
    stream: AsyncIterator[str] | None = None
    ai_values: dict | None = None
    # 고른 등록/쓰기 도구 이름 : 빈 칸을 Java 도구 목록 규칙으로 판정
    tool: str | None = None
    # ACTION : 검증한 확인 카드 input(Java 칸, petSn 제외)
    action: dict | None = None
    # ACTION : LLM 값이 규칙 밖이라 비운 칸(되물음)
    rejected: tuple[str, ...] = ()
    # SEARCH(READ) : 결과를 본 뒤 고른 쓰기 도구의 확인 카드, 답변 스트림이 채움
    cards: list[ActionCard] | None = None
    # FN-AIM-002-03 : 의료 고지 여부. 사용법 답변은 False
    notice: bool = True
    # SEARCH(READ) : 성공한 고지 READ(도구 notice) 이름, 답변 스트림이 채움. 하나라도 있을 때만 고지
    notice_reads: set[str] | None = None
    # SEARCH(READ) : 결과 뒤 고른 이동/사용법 도구의 바로가기, 답변 스트림이 채움. 앞이 우선
    follow_shortcuts: list[Intent] | None = None
    # ACTION : 이어 고른 쓰기 도구의 (도구, 검증한 input, 비운 칸, 그 호출의 pet_name 이름들).
    # 첫 카드는 tool/action/pet_names
    more: tuple[tuple[str, dict, tuple[str, ...], tuple[str, ...]], ...] = ()
    # ACTION : 첫 카드 호출의 pet_name 이름들. pet_names는 이어 고른 호출의 이름까지 모은 것
    first_pets: tuple[str, ...] = ()
    # ACTION 고치기 : 돌려받은 같은 도구 카드가 여럿(반려동물별로 나눈 카드)일 때
    # 그 카드마다 (목록 번호, 검증한 input, 비운 칸). 어느 카드를 고칠지는 _action_reply가 정함
    per_prior: tuple[tuple[int, dict, tuple[str, ...]], ...] = ()
    # ACTION : 도구 인자 pet_name. 목록에 없으면 안내 글로 대체
    pet_names: tuple[str, ...] = ()
    # 떠 있는 카드에 LLM이 run_card/drop_card를 고름 : ACTION_CONFIRM/ACTION_CANCEL
    reply: str | None = None
    # FALLBACK(decline)/ROUTE(navigate) : LLM이 도구 인자로 쓴 안내 글
    message: str | None = None
    # ACTION : 쓰기 도구를 고른 LLM의 바로 실행/이어 가기 판정
    # 카드 여럿이면 run_now는 모두 참일 때, then_more는 마지막 카드 값
    said: tools.Said = tools.Said()
    # SEARCH 고정 안내 글 : 답하기 전에 LLM이 다시 씀
    fixed: str | None = None
    # fixed를 다시 쓸 때 지시. 없으면 CARD_GUIDE_NOTE
    fixed_note: str | None = None


def _guide_shortcut(chunk_id: str) -> Intent | None:
    # FN-AIM-002-04 : 첫 청크 화면이 라우팅 대상이면 그 화면, 아니면 바로가기 없음
    chunk = rules.find_guide(chunk_id)
    row = rules.find_route(chunk.scr_id, chunk.param) if chunk and chunk.scr_id else None
    return row.to_intent() if row is not None else None


async def judge_tools(
    text: str,
    context: list[dict],
    agent: ToolAgent,
    max_tokens: int,
    today: date,
    first_token_sec: float,
    read: "ReadDeps | None" = None,
    prior: ActionDraft | None = None,
    now: datetime | None = None,
    priors: Sequence[ActionDraft] = (),
    carry: "AgentCarry | None" = None,
) -> Judged:
    """도구 흐름 판정
    - priors : 돌려받은 확인 카드 목록(여러 명령). 있으면 prior 대신 같은 도구 카드를 바탕으로 판정
    - carry : 에이전트 이어 가기(agent-continue). 원래 질문 + 진행 기록으로 다시 고름
    """
    if rules.is_placeholder(text):
        # LLM은 자리 표시 글에 글로 되물어 decline을 안 고름(실측)
        return Judged(Intent(kind=IntentKind.FALLBACK))
    row = None
    # FN-AIM-004-13 : 등록 요청은 라우팅 키워드보다 먼저, 칸은 도구 인자로 받음
    # 카드가 떠 있으면 행 이동 없음 : 장애 때 카드를 그대로 다시 줌
    if carry is None and not priors and not rules.is_register_request(text):
        # FN-AIM-002-10 : 도구 고르기 장애/시간 초과면 그 행으로 이동(LLM 장애와 무관)
        row = rules.match_route(text)
    context = with_cards(context, priors)
    # 프로그래밍식 도구 호출 시험 : 코드 안 READ와 그 뒤 READ 답변이 같은 반려동물/번호 칸을 씀
    follow = _ptc_follow(agent, text, read)
    started = time.monotonic()
    # 범위 판정 동시 시작 : 글로 답할지 모르므로 판정할 턴이면 고르기와 함께 띄움
    scoped = carry is None and not priors and not rules.is_small_talk(text)
    scope_task = asyncio.create_task(agent.scope(context)) if scoped else None
    try:
        async with asyncio.timeout(first_token_sec):
            if carry is not None:
                decision = await agent.resume(context, carry.notes, max_tokens, today)
            else:
                decision = await agent.decide(context, max_tokens, today, **_code_kw(agent, follow))
    except BaseException as error:
        _cancel(scope_task)
        if not isinstance(error, (ClassifyError, TimeoutError)):
            raise
        if isinstance(error, TimeoutError):
            # LLM 오류(ClassifyError)는 클라이언트가 로그, 시간 초과는 취소라 여기서 한 줄
            turnlog.tag(turnlog.TIMEOUT)
            logger.warning(
                "도구 고르기 시간 초과(%g초): %s",
                first_token_sec,
                "행 이동" if row is not None else "일시 오류",
            )
        if row is not None:
            return Judged(row.to_intent())
        raise ClassifyError("tool_decide") from None
    if carry is not None:
        # 이어 간 고르기 뒤 답변/이어 고르기도 같은 메시지(원래 질문 + 진행 기록)로 구성
        context = with_notes(context, carry.notes)
    if decision.call is not None:
        _cancel(scope_task)
        turnlog.picked(decision.call.name)
    elif decision.text is not None and scope_task is not None:
        left = first_token_sec - (time.monotonic() - started)
        out = await _scope_out(scope_task, decision.text, left)
        if out is not None:
            return out
    else:
        _cancel(scope_task)
    judged = _tool_judged(
        text, context, agent, decision, max_tokens, today, read, prior, now, priors, follow
    )
    several = len(decision.all_calls()) > 1
    chain = several or rules.chains_more(text)
    if judged.intent.kind is IntentKind.ACTION and judged.reply is None and chain:
        judged = await _chain_cards(
            text, context, agent, decision, judged, max_tokens, today, first_token_sec, now, priors
        )
    return judged


# 글 답이 도구 이름뿐인지 볼 앞부분 길이
_TOOL_NAME_PEEK = 40
# 도구 이름으로 읽힐 수 있는 글자(영어/밑줄, 따옴표/백틱/공백). 다른 글자가 나오면 바로 넘김
_TOOL_NAME_CHARS = re.compile(r"[A-Za-z_`'\"\s]*")


def _is_tool_name(word: str) -> bool:
    return (
        word in tools.BUILTIN_MODELS
        or tools.card_entry(word) is not None
        or tools.read_entry(word) is not None
    )


async def _peek_tool_name(
    stream: AsyncIterator[str],
) -> tuple[str | None, AsyncIterator[str] | None]:
    """글 답 스트림 앞 40자 안에서 글 전체가 도구 이름 하나뿐인지 봄
    - 도구 이름이면 (이름, None) : 스트림은 끝까지 읽음
    - 아니면 (None, 읽은 앞부분부터 다시 흘리는 스트림). 한글 등이 나오면 바로 멈춰 지연 없음
    """
    it = aiter(stream)
    head = ""
    ended = False
    while len(head) < _TOOL_NAME_PEEK:
        try:
            head += await anext(it)
        except StopAsyncIteration:
            ended = True
            break
        if not _TOOL_NAME_CHARS.fullmatch(head):
            break
    word = head.strip().strip("`'\"").strip()
    if ended and _is_tool_name(word):
        return word, None
    return None, _replay(head, it, ended)


async def _tool_name_guard(
    stream: AsyncIterator[str], agent: ToolAgent, context: list[dict]
) -> AsyncIterator[str]:
    """바로 답 글 스트림 : 글 전체가 도구 이름뿐이면 내보내지 않고 카드 없는 안내 글
    답변을 흘릴 때 읽으므로 첫 글자 오류/시간 초과는 그대로
    """
    name, replay = await _peek_tool_name(stream)
    if replay is not None:
        async for chunk in replay:
            yield chunk
        return
    logger.info("도구 이름만 쓴 글 답: %s", name)
    yield await card_message(
        agent, context, NO_CARD_MESSAGE, [], False, ANSWER_TEXT_SEC, note=NO_CARD_NOTE
    )


async def _replay(head: str, it: AsyncIterator[str], ended: bool) -> AsyncIterator[str]:
    try:
        if head:
            yield head
        if not ended:
            async for chunk in it:
                yield chunk
    finally:
        close = getattr(it, "aclose", None)
        if close is not None:
            await close()


def _card_reply_judged(name: str, priors: Sequence[ActionDraft]) -> Judged:
    """카드 실행/버리기(run_card/drop_card)를 고름
    - 떠 있는 카드가 있으면 확인/취소 말
    - 카드가 없으면 안내 글 : 앞 대화에서 이미 취소/실행했으면
    그렇게 LLM이 다시 씀(NO_CARD_NOTE), 고지 없음
    """
    if priors:
        reply = rules.ACTION_CONFIRM if name == tools.RUN_CARD else rules.ACTION_CANCEL
        return Judged(Intent(kind=IntentKind.ACTION), reply=reply)
    logger.info("카드 없이 카드 도구: %s", name)
    return Judged(
        Intent(kind=IntentKind.SEARCH),
        stream=_fixed(NO_CARD_MESSAGE),
        notice=False,
        fixed=NO_CARD_MESSAGE,
        fixed_note=NO_CARD_NOTE,
    )


def with_cards(context: list[dict], priors: Sequence[ActionDraft]) -> list[dict]:
    """돌려받은 카드가 있으면 마지막 회원 메시지 뒤에 카드 목록(표시 이름(도구) — 대상 글)"""
    if not priors or not context or context[-1].get("role") != "user":
        return context
    last = context[-1]
    if not isinstance(last.get("content"), str):
        return context
    cards = ", ".join(_card_note(draft) for draft in priors)
    note = CARDS_NOTE.format(cards=cards)
    return [*context[:-1], {**last, "content": last["content"] + note}]


def _card_note(draft: ActionDraft) -> str:
    entry = tools.card_entry(draft.tool)
    label = entry.label if entry is not None and entry.label else draft.tool
    head = f"{label}({draft.tool})"
    if draft.files:
        # 사진이 붙은 것을 모르면 "수정해 줘"에 run_card를 안 고름
        head += " — 회원이 사진을 붙임"
    elif draft.files is not None and entry is not None and _has_file_param(entry):
        # 사진이 없다고 보고 run_card 없이 글만 써서 카드를 잃음
        head += " — 회원이 아직 사진을 붙이지 않음(확인 말이면 run_card, 서버가 사진을 받음)"
    return f"{head} — {draft.target_text}" if draft.target_text else head


def _has_file_param(entry: catalog.CatalogEntry) -> bool:
    return any(param.type == catalog.FILE for param in entry.params.values())


async def _chain_cards(
    text: str,
    context: list[dict],
    agent: ToolAgent,
    decision: ToolDecision,
    judged: Judged,
    max_tokens: int,
    today: date,
    first_token_sec: float,
    now: datetime | None,
    priors: Sequence[ActionDraft],
) -> Judged:
    # 한 메시지 여러 명령 : 쓰기 카드 결과를 돌려주고 남은 쓰기 도구를 이어 고름(최대 3장)
    # 한 응답에 쓰기 도구 여럿이면 그 응답에서 먼저 모음
    # 같은 도구/쓰기 아닌 도구/글/장애면 거기서 멈추고 모은 카드만 사용
    # 이어 고르기 전체가 첫 글자 제한 안
    picked = [judged.tool]
    # 고른 카드 (도구, input) : 같은 도구를 값만 달리 다시 고를 때 비교 (에이전트)
    # pets : 그 호출의 pet_name 이름들
    chosen: list[dict] = [
        {"tool": judged.tool, "input": judged.action or {}, "pets": judged.pet_names}
    ]
    names = list(judged.pet_names)
    run_now, last = judged.said.run_now, judged.said
    more: list[tuple[str, dict, tuple[str, ...], tuple[str, ...]]] = []
    messages = context
    current = decision
    calls = list(decision.all_calls()[1:])
    used = [decision.call.use_id] if decision.call is not None else []
    try:
        async with asyncio.timeout(first_token_sec):
            while len(picked) < ACTION_MAX_CARDS:
                stop = False
                for call in calls:
                    if len(picked) >= ACTION_MAX_CARDS:
                        break
                    turnlog.picked(call.name)
                    nxt = _chained_card(text, call, picked, chosen, today, now, priors)
                    if nxt is None:
                        stop = True
                        break
                    picked.append(call.name)
                    chosen.append(
                        {"tool": call.name, "input": nxt.action or {}, "pets": nxt.pet_names}
                    )
                    names.extend(nxt.pet_names)
                    run_now, last = run_now and call.said.run_now, call.said
                    used.append(call.use_id)
                    more.append((call.name, nxt.action or {}, nxt.rejected, nxt.pet_names))
                if stop or len(picked) >= ACTION_MAX_CARDS or not rules.chains_more(text):
                    break
                messages = with_result(
                    [*messages, *current.history],
                    current.content,
                    current.call,
                    ACTION_CHAINED,
                    dict.fromkeys(used, ACTION_CHAINED),
                )
                current = await agent.decide(messages, max_tokens, today)
                calls = list(current.all_calls())
                used = []
                if not calls:
                    if current.text is not None:
                        await _drop_text(current.text)
                    break
    except (ClassifyError, TimeoutError) as error:
        logger.warning(
            "쓰기 이어 고르기 실패(%s): 카드 %d장으로", type(error).__name__, len(picked)
        )
    if more:
        logger.info("한 메시지 쓰기 카드 %d장: %s", len(picked), ", ".join(picked))
    said = tools.Said(run_now, last.then_more)
    return replace(
        judged,
        more=tuple(more),
        pet_names=tuple(dict.fromkeys(names)),
        first_pets=judged.pet_names,
        said=said,
    )


def _chained_card(
    text: str,
    call: tools.ToolCall,
    picked: list[str],
    chosen: Sequence[dict],
    today: date,
    now: datetime | None,
    priors: Sequence[ActionDraft],
) -> "Judged | None":
    # 이어 고른(또는 같은 응답의) 쓰기 도구 -> 카드 판정
    # 쓰기 아님/대상 번호 없음이면 None
    # 같은 도구는 새 명령(돌려받은 카드 없음)이고 쓰기 동사 수가 남았고 값이 다를 때만 (에이전트)
    # 반려동물마다 따로 부른 같은 도구 : pet_name이 앞서 고른 같은 도구 호출들과
    # 겹치지 않는 아이면 쓰기 동사 수/같은 값과 상관없이 받음("누리 4.5 코코 5.6 기록해 줘")
    card = tools.card_entry(call.name)
    if call.args is None or card is None:
        logger.info("이어 고른 도구 쓰기 아님: %s", call.name)
        return None
    again = call.name in picked
    per_pet = again and _other_pet(chosen, call)
    if again and (priors or (not per_pet and len(picked) >= rules.write_count(text))):
        logger.info("같은 쓰기 도구 두 번 버림: %s", call.name)
        return None
    nxt = _card_judged(text, call, card, today, None, now, priors)
    if nxt.intent.kind is not IntentKind.ACTION:
        logger.info("이어 고른 쓰기 도구 대상 번호 없음: %s", call.name)
        return None
    if per_pet:
        logger.info("반려동물마다 부른 같은 쓰기 도구: %s", call.name)
        return nxt
    if again and _repeats(chosen, call.name, nxt.action or {}):
        logger.info("같은 쓰기 도구 같은 값 버림: %s", call.name)
        return None
    return nxt


def _other_pet(chosen: Sequence[dict], call: tools.ToolCall) -> bool:
    """이 호출의 pet_name이 앞서 고른 같은 도구 호출들의 이름과 겹치지 않는 다른 아이인지
    앞 호출이 이름 없이 불렸으면(그 카드가 문장의 아이 모두를 맡음) 거짓"""
    own = {name for name in catalog.said_pet_names(call.raw or {})}
    if not own:
        return False
    before = [set(item.get("pets") or ()) for item in chosen if item.get("tool") == call.name]
    return all(names and names.isdisjoint(own) for names in before)


def _cancel(task: "asyncio.Task | None") -> None:
    # 범위 판정이 필요 없어진 턴(도구를 고름/고르기 장애) : 돌던 판정 요청을 끊음
    if task is not None and not task.done():
        task.cancel()


async def _scope_out(
    task: "asyncio.Task[ScopeVerdict | None]", stream: AsyncIterator[str], left: float
) -> "Judged | None":
    """바로 답 범위 판정 : 범위 밖이면 바로 답 글을 버리고 범위 밖 FALLBACK
    - task : 고르기와 함께 띄운 판정. 남은 시간 안에서 결과를 기다림
    판정 장애/시간 초과(첫 글자 제한의 남은 시간)면 None : 바로 답 그대로(막는 쪽 오류 방지)
    """
    if left <= 0:
        _cancel(task)
        logger.info("범위 판정 건너뜀: 첫 글자 제한 남은 시간 없음")
        return None
    try:
        async with asyncio.timeout(left):
            verdict = await task
    except TimeoutError:
        _cancel(task)
        logger.warning("범위 판정 시간 초과(%.2g초): 바로 답 그대로", left)
        return None
    if verdict is None or verdict.in_scope:
        return None
    if verdict.unclear:
        # 뜻 모를 입력 : 범위 밖 안내가 아닌 매칭 실패 폴백(다시 입력)
        logger.info("범위 판정: 바로 답을 뜻 모를 입력으로 바꿈")
        await _drop_text(stream)
        return Judged(Intent(kind=IntentKind.FALLBACK), message=verdict.message)
    logger.info("범위 판정: 바로 답을 범위 밖으로 바꿈")
    await _drop_text(stream)
    return Judged(Intent(kind=IntentKind.FALLBACK), out_of_scope=True, message=verdict.message)


async def _drop_text(stream: AsyncIterator[str]) -> None:
    # 이어 고르기에서 LLM이 글을 씀 : 첫 조각만 읽고 닫아 스트림을 끝냄
    try:
        async for _ in stream:
            break
    except AnswerError:
        pass
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()


async def _unknown_pet_judged(
    judged: Judged, text: str, contexts: RegisterContextRepository
) -> Judged:
    # 쓰기 카드의 pet_name이 목록에 없음 : 카드 없이 안내 글(SEARCH), 고지 없음
    pets = await contexts.get_pets()
    unknown = unknown_pets(judged.pet_names, pets, text)
    if not unknown:
        return judged
    logger.info("쓰기 카드 반려동물 이름 목록에 없음: %d개", len(unknown))
    turnlog.tag(PET_UNKNOWN_TAG)
    message = pet_unknown_text(PET_UNKNOWN, unknown, pets=_pet_names(pets)) if pets else READ_NO_PET
    return Judged(
        Intent(kind=IntentKind.SEARCH), stream=_fixed(message), notice=False, fixed=message
    )


def _prior_for(
    tool: str, prior: ActionDraft | None, priors: Sequence[ActionDraft]
) -> ActionDraft | None:
    # 돌려받은 카드 중 같은 도구 : 목록이 있으면 목록에서, 없으면 prior
    found = next((draft for draft in priors if draft.tool == tool), None)
    if found is not None or priors:
        return found
    return prior if prior is not None and prior.tool == tool else None


def _tool_judged(
    text: str,
    context: list[dict],
    agent: ToolAgent,
    decision: ToolDecision,
    max_tokens: int,
    today: date,
    read: "ReadDeps | None" = None,
    prior: ActionDraft | None = None,
    now: datetime | None = None,
    priors: Sequence[ActionDraft] = (),
    follow: "_Follow | None" = None,
) -> Judged:
    # 도구별 intent 값, CARD 도구는 ACTION(등록 카드 2개 포함)
    # follow : 프로그래밍식 도구 호출을 켰을 때 도구 고르기 중 코드 안 READ를 실행한 것
    call = decision.call
    if call is None:
        if decision.text is not None:
            # FN-AIM-002-03 : 인사/잡담에 대한 바로 답은 고지 없음,
            # 건강 말이 없는 바로 답("오늘 날씨 어때?")도 고지 없음
            # 코드 안에서 고지 READ가 성공했으면 고지
            talk = rules.is_small_talk(text)
            # 쓰기 도구를 안 고른 쓰기 요청 말의 바로 답은 고지 없음
            notice = not talk and rules.is_health_topic(text) and not rules.asks_write(text)
            if follow is not None and follow.notice_reads:
                notice = True
            # FN-AIM-002-04 : 질문 글이 룰 키워드에 걸리면 그 행을 바로가기로, 인사/잡담 제외
            shortcut = _keyword_shortcut(text) if not talk else None
            # 글이 도구 이름뿐이면 그 글 대신 카드 없는 안내
            stream = _tool_name_guard(decision.text, agent, context)
            return Judged(Intent(kind=IntentKind.SEARCH), shortcut, stream=stream, notice=notice)
        return Judged(Intent(kind=IntentKind.FALLBACK))
    if call.args is None:
        logger.info("도구 인자 거부: %s", call.name)
        turnlog.tag(turnlog.BAD_ARGS)
        return Judged(Intent(kind=IntentKind.FALLBACK))
    if call.name == tools.NAVIGATE:
        row = tools.route_row(call)
        if row is not None and read is not None and rules.chains_after_move(text):
            return _route_mixed(text, context, agent, decision, row, max_tokens, today, read)
        return Judged(row.to_intent(), message=call.args.message)
    if call.name == tools.DECLINE:
        return Judged(
            Intent(kind=IntentKind.FALLBACK),
            out_of_scope=not call.args.unclear,
            message=call.args.message,
        )
    if call.name in tools.CARD_REPLY_TOOLS:
        return _card_reply_judged(call.name, priors)
    card = tools.card_entry(call.name)
    if card is not None:
        trace = read.trace if read is not None else None
        seen = trace.seen0 if trace is not None else None
        judged = _card_judged(text, call, card, today, prior, now, priors, seen)
        if trace is not None and judged.action and _already_done(trace, call.name, judged.action):
            # 같은 쓰기 반복 막기(이어 가기) : 카드 없이 "이미 실행함"을 LLM에 돌려주고 글로 답
            logger.info("이미 실행한 쓰기 다시 고름: %s", call.name)
            turnlog.tag(AGENT_REPEAT)
            stream = agent.answer(context, decision, rules.AGENT_ALREADY_DONE, max_tokens, today)
            return Judged(Intent(kind=IntentKind.SEARCH), stream=stream, notice=False)
        return judged
    entry = tools.read_entry(call.name)
    if entry is not None:
        if read is None:
            logger.info("READ 도구 실행 불가: %s", call.name)
            turnlog.tag(turnlog.READ_UNAVAILABLE)
            return Judged(Intent(kind=IntentKind.FALLBACK))
        # Java 호출은 답변 스트림 안 : 첫 글자 제한이 Java 호출까지 덮음
        cards: list[ActionCard] = []
        notice_reads: set[str] = set()
        shortcuts: list[Intent] = []
        if follow is not None:
            cards, notice_reads, shortcuts = follow.cards, follow.notice_reads, follow.shortcuts
        stream = _read_answer(
            text,
            context,
            agent,
            decision,
            entry,
            max_tokens,
            today,
            read,
            cards,
            notice_reads,
            shortcuts,
            follow,
        )
        return Judged(
            Intent(kind=IntentKind.SEARCH),
            _read_shortcut(entry, text),
            stream=stream,
            cards=cards,
            notice_reads=notice_reads,
            follow_shortcuts=shortcuts,
        )
    ids = tuple(tools.guide_ids(call, text))
    if not ids:
        logger.info("사용법 안내: 안내서 청크 없음")
        return Judged(Intent(kind=IntentKind.FALLBACK), out_of_scope=True)
    logger.info("사용법 안내: 도구 %d개 %s", len(ids), ",".join(ids))
    shortcut = _guide_shortcut(ids[0])
    guide = guide_text(ids) or ""
    if read is None:
        stream = agent.answer(context, decision, guide, max_tokens, today)
        # FN-AIM-002-03 : 사용법 안내는 건강 관련 응답이 아님
        return Judged(
            Intent(kind=IntentKind.SEARCH), shortcut, guide_ids=ids, stream=stream, notice=False
        )
    # 사용법을 먼저 골라도 함께 물은 기록은 결과 뒤 도구로 읽음
    # 고지는 결과 뒤 고지 READ가 성공했을 때만(사용법만이면 notice_reads가 비어 고지 없음)
    cards: list[ActionCard] = []
    notice_reads: set[str] = set()
    shortcuts: list[Intent] = []
    follow = _Follow(text, read, cards, notice_reads, shortcuts)
    stream = agent.answer(
        context, decision, guide, max_tokens, today, follow, **_code_kw(agent, follow)
    )
    return Judged(
        Intent(kind=IntentKind.SEARCH),
        shortcut,
        guide_ids=ids,
        stream=stream,
        cards=cards,
        notice_reads=notice_reads,
        follow_shortcuts=shortcuts,
    )


def _card_judged(
    text: str,
    call: tools.ToolCall,
    card: "catalog.CatalogEntry",
    today: date,
    prior: ActionDraft | None,
    now: datetime | None,
    priors: Sequence[ActionDraft] = (),
    seen: dict[str, set[int]] | None = None,
) -> Judged:
    # 쓰기 도구 -> ACTION. 돌려받은 카드와 같은 도구면 그 input을 바탕으로 이 메시지 칸을 덮어씀
    # seen : 이어 가기에서 앞 단계 READ/실행 결과 번호(번호 칸은 이 값만), 없으면 번호 칸 비움
    match = _prior_for(call.name, prior, priors)
    base = match.values if match is not None else None
    args = call.args.model_dump(exclude_none=True) if call.args is not None else {}
    if now is not None and rules.mentions_now(text):
        # '방금/지금' : LLM이 비운 날짜/시각을 오늘/지금으로 채움
        args = catalog.fill_now(card, args, now)
    # LLM이 비운 날짜 : 문장의 날짜 말, 없으면 새 등록 기록 도구만 오늘
    args = catalog.fill_date(card, args, rules.said_dates(text, today), today)
    values, rejected = _card_values(text, card, args, base, today, now, seen)
    if catalog.missing_target_ids(card, values):
        # 경로/본문 필수 번호 칸은 카드에서 고를 수 없음 : 안내 글(SEARCH), 고지 없음
        logger.info("쓰기 도구 대상 번호 없음: %s", call.name)
        message = _target_missing(card)
        return Judged(
            Intent(kind=IntentKind.SEARCH), stream=_fixed(message), notice=False, fixed=message
        )
    # 반려동물별로 나눈 같은 도구 카드가 여럿이면 카드마다 그 input을 바탕으로 판정
    same = [no for no, draft in enumerate(priors) if draft.tool == call.name]
    per_prior = (
        tuple((no, *_card_values(text, card, args, priors[no].values, today, now)) for no in same)
        if len(same) > 1
        else ()
    )
    return Judged(
        Intent(kind=IntentKind.ACTION),
        tool=call.name,
        action=values,
        rejected=rejected,
        per_prior=per_prior,
        pet_names=tuple(catalog.said_pet_names(args)),
        said=call.said,
    )


def _card_values(
    text: str,
    card: "catalog.CatalogEntry",
    args: dict,
    base: dict | None,
    today: date,
    now: datetime | None,
    seen: dict[str, set[int]] | None = None,
) -> tuple[dict, tuple[str, ...]]:
    # 도구 인자 -> 검증한 카드 input과 비운 칸. base는 돌려받은 카드 input
    if base:
        # 날짜를 말하지 않았으면 돌려받은 카드의 날짜를 유지
        date_said = rules.mentions_date(text)
        args = catalog.keep_prior_dates(card, args, base, date_said, today)
    values = catalog.card_input(card, args, now, seen or {}, base)
    return values, tuple(_rejected(card, args, values))


def _route_mixed(
    text: str,
    context: list[dict],
    agent: ToolAgent,
    decision: ToolDecision,
    row: rules.RouteRow,
    max_tokens: int,
    today: date,
    read: "ReadDeps",
) -> Judged:
    # 이동 먼저 고른 섞인 메시지 : 이동 뒤에 다른 일을 이어 말하면 화면을 옮기지 않고
    # 바로가기를 붙인 답변으로, 함께 물은 기록/사용법은 결과 뒤 도구로 (사용법 경로와 같은 규칙)
    # 고지는 결과 뒤 고지 READ가 성공했을 때만. 바로가기는 고른 화면이 앞(결과 뒤 이동이면 그 화면)
    logger.info("이동 뒤 이어 말함: 바로가기 답변 %s", row.scr_id)
    intent = row.to_intent()
    cards: list[ActionCard] = []
    notice_reads: set[str] = set()
    shortcuts: list[Intent] = [intent]
    follow = _Follow(text, read, cards, notice_reads, shortcuts)
    answer = agent.answer(
        context,
        decision,
        ROUTE_SHOWN.format(name=row.name),
        max_tokens,
        today,
        follow,
        **_code_kw(agent, follow),
    )
    return Judged(
        Intent(kind=IntentKind.SEARCH),
        intent,
        stream=_or_fixed(answer, ROUTE_EMPTY_MESSAGE.format(name=row.name), cards),
        cards=cards,
        notice_reads=notice_reads,
        follow_shortcuts=shortcuts,
    )


async def _or_fixed(
    answer: AsyncIterator[str], empty: str, cards: list[ActionCard]
) -> AsyncIterator[str]:
    # 답변이 0자면 고정 글(카드가 있으면 카드 확인 안내)
    produced = False
    try:
        async for chunk in answer:
            if chunk:
                produced = True
            yield chunk
    finally:
        await answer.aclose()
    if not produced:
        logger.info("이동 섞인 답변 0자: 바로가기 안내로")
        yield _worded(READ_EMPTY_CARD_MESSAGE, cards) if cards else empty


@dataclass(frozen=True)
class ReadDeps:
    reader: ToolReader
    contexts: RegisterContextRepository
    # 대화의 펫 태그. null이면 "전체"
    room_pet: int | None = None
    # 쓰기 도구 datetime 칸 : 날짜만 오면 오늘은 이 시각
    now: datetime | None = None
    # 돌려받은 확인 카드 : READ 뒤 같은 쓰기 도구를 고르면 그 input을 바탕으로 판정
    priors: tuple[ActionDraft, ...] = ()
    # 에이전트 : 이 턴 진행(READ 결과 글/번호 칸/도구 수). 카드로 멈출 때 pending 토큰에 담음
    trace: "_Trace | None" = None


class _Trace:
    """[이 턴 에이전트 진행]
    - used : 이어 가기 전 단계에서 이미 쓴 도구 호출 수, seen0 : 그때까지의 번호 칸 값
    - done : 이 턴에서 실행이 끝난 카드 {tool, input} (같은 쓰기 반복 막기)
    - notes : 이번 단계 READ 결과 글, follow : 결과 답변의 도구 실행(있으면 seen/calls를 씀)
    """

    def __init__(
        self,
        used: int = 0,
        seen: dict[str, set[int]] | None = None,
        done: Sequence[dict] = (),
    ) -> None:
        self.used = used
        self.seen0 = seen or {}
        self.done = list(done)
        self.notes: list[str] = []
        self.follow: _Follow | None = None
        # 바로 실행 판정(_runs/_agent_allows)에 쓰는 이 턴과 이어 가기 키 : _run_turn이 채움
        self.turn: Turn | None = None
        self.key = ""
        # 이력(최근 턴) AI 메시지의 결과 글 체크 표시 줄 : 같은 쓰기 반복 막기
        self.done_before: list[str] = []
        # 결과 답변 중 고른 쓰기 카드의 LLM 판정 : _search_answer의 바로 실행/pending
        self.said = tools.Said()

    def note(self, tool: str, result: str) -> None:
        self.notes.append(rules.AGENT_READ_NOTE.format(tool=tool, result=result))

    def seen(self) -> dict[str, set[int]]:
        return self.follow.seen if self.follow is not None else self.seen0


def _same_value(left: object, right: object) -> bool:
    return json.dumps(left, ensure_ascii=False, default=str, sort_keys=True) == json.dumps(
        right, ensure_ascii=False, default=str, sort_keys=True
    )


def _already_done(trace: _Trace, tool: str, values: dict) -> bool:
    """이미 실행한 일 : 같은 도구/같은 값, 또는 이어 가기에서 원래 문장의 쓰기를
    다 실행했는데 실행한 카드와 같은 도구를 값만 바꿔 다시 고름(잘못 읽은 LLM의 중복 저장 막기)
    """
    if _repeats(trace.done, tool, values):
        return True
    turn = trace.turn
    if turn is None or turn.agent is None:
        return False
    if not any(card.get("tool") == tool for card in trace.done):
        return False
    return rules.write_count(turn.question.cnvrs_cn) <= len(trace.done)


# 결과 글 요약 칸의 시각 : 같은 날 같은 값이면 시각만 달라도 같은 기록으로 봄
_RESULT_CLOCK = re.compile(r"^(\d{2}-\d{2}\(.\)) \d{2}:\d{2}$")


def _result_key(text: str) -> tuple[str, set[str]]:
    """'<체크 표시> <label> — <칸> / <칸>'을 (label, 칸 집합)으로, 날짜 뒤 시각은 뗌"""
    label, _, rest = text.removeprefix("✔ ").partition(" — ")
    parts = {_RESULT_CLOCK.sub(r"\1", part) for part in rest.split(" · ") if part}
    return label, parts


def done_before(turn: "Turn", turns: int) -> list[str]:
    """이력(build_context와 같은 범위, 이번 질문 앞)의 AI 메시지 결과 글 체크 표시 줄"""
    context = build_context(turn.messages, turn.question.msg_seq, turns, None, turn.summary_end)
    return [
        line
        for message in context
        if message["role"] == "assistant"
        for line in str(message["content"]).splitlines()
        if line.startswith("✔ ")
    ]


def _repeated(trace: "_Trace | None", cards: Sequence[ActionCard]) -> bool:
    """같은 쓰기 반복 : 카드의 DONE 결과 글이 이력의 체크 표시 글과
    label이 같고 칸이 모두 들어 있으면(시각만 다름) 참, 삭제 카드/요약 칸 없는 카드는 보지 않음
    """
    if trace is None or not trace.done_before:
        return False
    before = [_result_key(line) for line in trace.done_before]
    for card in cards:
        entry = tools.card_entry(card.tool)
        if entry is None or is_delete(card):
            continue
        label, parts = _result_key(_result_text(ActionStatus.DONE, entry, card.values, ()))
        if parts and any(label == seen and parts <= given for seen, given in before):
            return True
    return False


def repeat_ask_message(cards: list[ActionCard], said: str = "") -> str:
    """반복 쓰기 확인 카드 턴의 저장 글 : 앞줄 반복 안내 + 카드 요약
    (확인 말 안내 줄은 앞줄이 대신)"""
    ask = action_ask_message(cards, said)
    confirm = _confirm_line(cards)
    if ask.endswith("\n" + confirm):
        ask = ask[: -len(confirm) - 1]
    return _worded(rules.WRITE_REPEAT_NOTICE, cards) + "\n" + ask


def _repeats(done: Sequence[dict], tool: str, values: dict) -> bool:
    """같은 쓰기 반복 : 이미 실행한 같은 도구 카드에 이번 값이 모두 같게 들어 있음
    - 칸 오류 고치기는 값이 달라지므로 대상 아님, 값이 비면 반복으로 보지 않음
    """
    if not values:
        return False
    for card in done:
        given = card.get("input") or {}
        if card.get("tool") == tool and all(
            key in given and _same_value(given[key], value) for key, value in values.items()
        ):
            return True
    return False


class _ReadPets:
    """한 턴 READ의 반려동물 : 목록은 처음 필요할 때 한 번만 받음"""

    def __init__(self, text: str, read: ReadDeps) -> None:
        self.compact = re.sub(r"\s+", "", text)
        self.read = read
        self._pets: list[PetInfo] | None = None
        # 앞 READ 결과의 번호 칸 값이 어느 반려동물 것인지 : (칸 이름, 값) -> petSn
        self.owner: dict[tuple[str, int], int] = {}
        # 두 아이 이상의 행에 나온 (칸 이름, 값) : 카드 반려동물을 정하지 않음
        self.shared: set[tuple[str, int]] = set()

    async def pets(self) -> list[PetInfo]:
        if self._pets is None:
            try:
                self._pets = await self.read.contexts.get_pets()
            except (AppError, BackendError) as error:
                # 답변 실패(read_pets)의 Java 쪽 이유 한 줄
                logger.warning("READ 반려동물 목록 실패: %s", failure_reason(error))
                raise AnswerError("read_pets") from None
        return self._pets

    def named(self, pets: list[PetInfo]) -> list[PetInfo]:
        return named_pets(pets, self.compact)

    def note_owner(self, key: str, value: int, pet_sn: int) -> None:
        held = self.owner.get((key, value))
        if held is not None and held != pet_sn:
            self.shared.add((key, value))
        self.owner[(key, value)] = pet_sn

    def owner_of(self, values: dict) -> int | None:
        """번호 칸 주인
        - 카드 번호 칸(petSn 빼고) 값이 이 턴 READ의 한 아이 행에서만 나왔으면 그 아이
        - 주인이 없거나 둘 이상이면 None
        """
        found = set()
        for name, value in values.items():
            if not catalog.is_id(name) or not isinstance(value, int) or isinstance(value, bool):
                continue
            key = (name, value)
            if key in self.shared:
                return None
            if key in self.owner:
                found.add(self.owner[key])
        return found.pop() if len(found) == 1 else None

    def targets(self, pets: list[PetInfo]) -> list[PetInfo]:
        """읽을 반려동물 : 문장 속 이름들 > 펫 태그 방의 그 아이 > 모든 아이"""
        named = self.named(pets)
        if named:
            return named
        tagged = [p for p in pets if p.pet_sn == self.read.room_pet]
        return tagged or pets


PET_UNKNOWN_TAG = "pet_unknown"


def unknown_pets(said: Sequence[str], pets: Sequence[PetInfo], text: str) -> list[str]:
    """문장에 쓴 이름 중 반려동물 목록에 없는 것
    - 문장에 없는 이름(LLM이 지어냄)은 버림. "탄이"/"탄"처럼 한쪽이 다른 쪽을 품으면 있는 이름
    """
    compact = re.sub(r"\s+", "", text)
    known = [re.sub(r"\s+", "", pet.pet_nm) for pet in pets if pet.pet_nm]
    found: list[str] = []
    for name in said:
        key = re.sub(r"\s+", "", name)
        if not key or key not in compact or key in found:
            continue
        if any(key in pet or pet in key for pet in known):
            continue
        # 문장에 쓴 형태 : "구름" + 문장 "구름이 …" -> "구름이" (받침 있는 이름만)
        if _batchim(key) and key + "이" in compact:
            key += "이"
        if key not in found:
            found.append(key)
    return found


def pet_unknown_text(template: str, unknown: Sequence[str], **values: str) -> str:
    # 없는 반려동물 안내 : 마지막 이름 받침이면 "'구름'라는" -> "'구름'이라는"
    text = template.format(names="', '".join(unknown), **values)
    if unknown and _batchim(unknown[-1]):
        text = text.replace("'라는", "'이라는", 1)
    return text


def _pet_names(pets: Sequence[PetInfo]) -> str:
    return ", ".join(dict.fromkeys(pet.pet_nm for pet in pets))


def _same_name_kind(pet: PetInfo, pets: list[PetInfo]) -> str:
    """같은 이름 반려동물 READ 구별 : 이름이 또 있는 아이만 "강아지/말티즈".
    종/품종이 없으면 빈 글자(이름만)
    """
    if not any(p.pet_nm == pet.pet_nm and p.pet_sn != pet.pet_sn for p in pets):
        return ""
    return "·".join(part for part in (pet.pet_se_nm, pet.vrty_nm) if part)


def _pet_list_name(pet: PetInfo, pets: list[PetInfo]) -> str:
    # 여러 아이 일정 이름표 : "연탄(petSn 1006, 강아지/말티즈)", 이름이 안 겹치면 번호만 표시
    kind = _same_name_kind(pet, pets)
    return f"{pet.pet_nm}(petSn {pet.pet_sn}{', ' + kind if kind else ''})"


@dataclass
class _ReadOutcome:
    # ask : Java 미호출 되물음 문구, result : tool_result 글
    ask: str | None = None
    result: str = ""


async def _read_once(
    entry: "catalog.CatalogEntry",
    call: tools.ToolCall | None,
    pets: _ReadPets,
    seen: dict[str, set[int]],
    notice_reads: set[str] | None = None,
    rows: "catalog.Rows | None" = None,
) -> _ReadOutcome:
    args = call.args if call is not None else None
    values = args.model_dump(exclude_none=True) if args is not None else {}
    today = pets.read.now.date() if pets.read.now is not None else rules.today_kst()
    values = catalog.fill_default_period(entry, values, today)
    targets: list[PetInfo | None] = [None]
    unknown: list[str] = []
    if catalog.PET_HOOKS & set(entry.hooks):
        # 문장에 쓴 이름이 목록에 없음 : 아는 이름이 하나도 없으면 Java 미호출 안내
        found = await pets.pets()
        unknown = unknown_pets(catalog.said_pet_names(values), found, pets.compact)
        if unknown and not pets.named(found):
            turnlog.tag(PET_UNKNOWN_TAG)
            return _ReadOutcome(ask=pet_unknown_text(PET_UNKNOWN, unknown, pets=_pet_names(found)))
    if "pet" in entry.hooks:
        # 읽을 반려동물 : 이름 > 펫 태그 > 모두. 상한을 넘으면 Java 미호출/이름 되물음
        found = await pets.pets()
        chosen = pets.targets(found)
        if not chosen or len(chosen) > READ_MAX_PETS:
            names = ", ".join(p.pet_nm for p in found)
            turnlog.tag("pet_ask" if found else "no_pet")
            return _ReadOutcome(ask=READ_PET_ASK.format(names=names) if found else READ_NO_PET)
        # 앞 결과의 번호로 상세를 읽을 때는 그 번호가 나온 아이만 대상
        owners = {
            pets.owner[(name, value)]
            for name, value in catalog.to_java(entry, values).items()
            if (name, value) in pets.owner
        }
        targets = [p for p in chosen if not owners or p.pet_sn in owners] or chosen
    elif "pet_filter" in entry.hooks:
        # 가계부 : 문장 속 이름이 하나면 그 반려동물, 아니면 전체
        named = pets.named(await pets.pets())
        targets = [named[0] if len(named) == 1 else None]
    pet_sns = None
    label = None
    if "pet_list" in entry.hooks:
        # 여러 아이 일정 : Java 1번 호출. 모두면 petSns를 비워 Java가 양육 중인 전체를 줌
        found = await pets.pets()
        if not found:
            turnlog.tag("no_pet")
            return _ReadOutcome(ask=READ_NO_PET)
        chosen = pets.targets(found)
        if len(chosen) < len(found):
            pet_sns = ",".join(str(p.pet_sn) for p in chosen)
        # 결과 행에는 petSn만 있어 이름표를 붙임
        names = ", ".join(_pet_list_name(p, found) for p in chosen)
        label = READ_PET_LABEL.format(name=names)
    requests = [
        catalog.read_request(entry, values, p.pet_sn if p else None, seen, pet_sns) for p in targets
    ]
    if any(request is None for request in requests):
        logger.info("READ 도구 필수 칸 없음: %s", entry.name)
        turnlog.tag(turnlog.READ_NO_ARGS)
        first = targets[0].pet_sn if targets[0] is not None else None
        fields = catalog.read_missing(entry, values, first, seen, pet_sns)
        text = rules.READ_MISSING_ARGS.format(fields=", ".join(fields) or "일부")
        return _ReadOutcome(result=ToolFailed(text))
    if entry.response == catalog.RESPONSE_FILE:
        return await _read_file(entry, requests, pets, notice_reads)
    gate = asyncio.Semaphore(READ_CONCURRENCY)

    async def fetch(request: tuple[str, dict]) -> object | None:
        async with gate:
            try:
                return await pets.read.reader.read(*request)
            except (AppError, BackendError) as error:
                logger.info("READ 도구 Java 실패: %s %s", entry.name, type(error).__name__)
                return None

    started = time.perf_counter()
    datas = await asyncio.gather(*(fetch(r) for r in requests if r is not None))
    turnlog.read(len(requests))
    if any(data is None for data in datas):
        turnlog.tag(turnlog.READ_FAILED)
    logger.info(
        "READ 도구 시간: %s Java %d번 %dms",
        entry.name,
        len(requests),
        (time.perf_counter() - started) * 1000,
    )
    if all(data is None for data in datas):
        return _ReadOutcome(result=rules.READ_FAILED)
    limit = rules.READ_RESULT_MAX_CHARS // len(targets)
    blocks = []
    for pet, data in zip(targets, datas, strict=True):
        if data is None:
            text = rules.READ_FAILED
        else:
            for key, ids in catalog.seen_ids(data).items():
                seen.setdefault(key, set()).update(ids)
                if pet is not None:
                    for value in ids:
                        pets.note_owner(key, value, pet.pet_sn)
            if rows is not None:
                catalog.seen_rows(data, rows)
            text = rules.read_result_text(catalog.drop_result_fields(entry, data), limit)
        if "pet" in entry.hooks and pet is not None:
            kind = _same_name_kind(pet, await pets.pets())
            name = f"{pet.pet_nm}({kind})" if kind else pet.pet_nm
            text = READ_PET_LABEL.format(name=name) + "\n" + text
        elif label is not None:
            text = label + "\n" + text
        blocks.append(text)
    if notice_reads is not None and entry.notice:
        notice_reads.add(entry.name)
    if unknown:
        blocks.insert(0, pet_unknown_text(READ_PET_UNKNOWN_NOTE, unknown))
    return _ReadOutcome(result="\n\n".join(blocks))


# 파일 응답 READ 사진 : 긴 변 1568px JPEG (Anthropic 이미지 권장 크기, 5MB 상한 안)
READ_IMAGE_LONG_EDGE = 1568
READ_IMAGE_TYPE = "image/jpeg"


async def _read_file(
    entry: "catalog.CatalogEntry",
    requests: list,
    pets: _ReadPets,
    notice_reads: set[str] | None,
) -> _ReadOutcome:
    """[파일 응답 READ] response: "file" 도구
    - 본문을 JSON으로 읽지 않고 사진으로 : 이미지가 아니거나 열 수 없으면 그 요청은 실패
    - 4xx/5xx는 JSON READ와 같이 실패 글(사진이 없는 회차 등)
    - 결과는 ReadImage : tool_result에 image 블록, 턴 로그/진행 기록에는 글만 기록
    """
    started = time.perf_counter()

    async def fetch(request: tuple) -> bytes | None:
        path, query = request[0], request[1]
        try:
            kind, data = await pets.read.reader.read_file(path, query)
        except (AppError, BackendError) as error:
            logger.info("READ 도구 Java 실패: %s %s", entry.name, type(error).__name__)
            return None
        if not kind.lower().startswith("image/"):
            logger.info("READ 파일 이미지 아님: %s", entry.name)
            return None
        try:
            return await asyncio.to_thread(to_jpeg, data, READ_IMAGE_LONG_EDGE)
        except AppError:
            logger.info("READ 파일 열 수 없음: %s", entry.name)
            return None

    photos = await asyncio.gather(*(fetch(r) for r in requests))
    turnlog.read(len(requests))
    if any(photo is None for photo in photos):
        turnlog.tag(turnlog.READ_FAILED)
    logger.info(
        "READ 도구 시간: %s Java %d번 %dms",
        entry.name,
        len(requests),
        (time.perf_counter() - started) * 1000,
    )
    images = [
        (READ_IMAGE_TYPE, base64.b64encode(photo).decode("ascii")) for photo in photos if photo
    ]
    if not images:
        return _ReadOutcome(result=rules.READ_FAILED)
    if notice_reads is not None and entry.notice:
        notice_reads.add(entry.name)
    text = rules.READ_IMAGE_NOTE.format(label=entry.label or entry.name, count=len(images))
    return _ReadOutcome(result=ReadImage(text, images))


async def _read_answer(
    text: str,
    context: list[dict],
    agent: ToolAgent,
    decision: ToolDecision,
    entry: "catalog.CatalogEntry",
    max_tokens: int,
    today: date,
    read: ReadDeps,
    cards: list[ActionCard] | None = None,
    notice_reads: set[str] | None = None,
    shortcuts: list[Intent] | None = None,
    follow: "_Follow | None" = None,
) -> AsyncIterator[str]:
    if follow is None:
        follow = _Follow(text, read, cards, notice_reads, shortcuts)
    # 되물음/실패만이거나 고지 READ가 아니면 notice_reads가 비어 고지 없음
    # 한 응답의 읽기 도구 여럿 : 첫 도구와 함께 한 턴 TOOL_LIMIT까지 동시에 실행
    # 같은 응답의 카드/이동은 실행하지 않고 결과를 본 뒤 다시 고르게(READ_LATER)
    rest = decision.all_calls()[1:]
    reads = [c for c in rest if tools.read_entry(c.name) is not None]
    extra = reads[: TOOL_LIMIT - 1]
    for call in extra:
        turnlog.picked(call.name)
    if len(reads) > len(extra):
        skipped = len(reads) - len(extra)
        logger.info("첫 응답 읽기 도구 상한(%d): %d개 실행 안 함", TOOL_LIMIT, skipped)
        turnlog.tag(turnlog.AGENT_LIMIT)
    if extra:
        logger.info("첫 응답 읽기 도구 %d개 동시 실행", len(extra) + 1)
    _step(entry, "READ")
    for call in extra:
        if call.args is not None:
            _step(tools.read_entry(call.name), "READ")
    outcomes = await asyncio.gather(
        _read_once(entry, decision.call, follow.pets, follow.seen, notice_reads, follow.rows),
        *(_extra_read(call, follow, notice_reads) for call in extra),
    )
    first = outcomes[0]
    if first.ask is not None:
        yield first.ask
        return
    if isinstance(first.result, ToolFailed):
        failed = follow.failure(decision.call, first.result, rules.READ_FAILED)
        first = replace(first, result=failed)
    follow.reads = 1 + len(extra)
    # 이어 가기면 앞 단계 도구 수(trace.used)부터 : _Follow가 1 + used로 시작
    follow.calls += len(extra)
    if read.trace is not None:
        read.trace.note(decision.call.name, first.result)
        for call, outcome in zip(extra, outcomes[1:], strict=True):
            if outcome.ask is None:
                read.trace.note(call.name, outcome.result)
    results: dict[str, str] = {}
    for call in rest:
        if tools.read_entry(call.name) is None:
            results[call.use_id] = rules.READ_LATER
    for call, outcome in zip(extra, outcomes[1:], strict=True):
        results[call.use_id] = outcome.result if outcome.ask is None else rules.READ_FAILED
    if results:
        decision = replace(decision, results=tuple(results.items()))

    answer = agent.answer(
        context, decision, first.result, max_tokens, today, follow, **_code_kw(agent, follow)
    )
    produced = False
    try:
        async for chunk in answer:
            if chunk:
                produced = True
            yield chunk
    finally:
        await answer.aclose()
    if not produced:
        logger.info("READ 답변 0자: 안내 글로")
        yield _worded(READ_EMPTY_CARD_MESSAGE, cards) if cards else READ_EMPTY_MESSAGE


async def _extra_read(
    call: tools.ToolCall, follow: "_Follow", notice_reads: set[str] | None
) -> "_ReadOutcome":
    # 첫 응답의 두 번째부터 읽기 도구 : 인자 거부면 불러오지 못함
    entry = tools.read_entry(call.name)
    if entry is None or call.args is None:
        logger.info("같이 고른 읽기 도구 인자 거부: %s", call.name)
        return _ReadOutcome(result=rules.READ_FAILED)
    return await _read_once(entry, call, follow.pets, follow.seen, notice_reads, follow.rows)


class _Follow:
    """결과 답변 중 LLM이 고른 도구 실행(FollowRead). READ 답변/사용법 답변이 같이 씀
    - 쓰기 도구 : 번호 칸은 이 턴 READ 결과 값만, 카드 1개로 끝냄(목록→완료 체크)
    - 이동/사용법 : 화면을 옮기지 않고 바로가기(한 메시지 여러 일)
    - 읽기 도구 : 반려동물을 못 정하면 불러오지 못함. 모든 도구 합쳐 한 턴 TOOL_LIMIT번까지 허용
    """

    def __init__(
        self,
        text: str,
        read: ReadDeps,
        cards: list[ActionCard] | None,
        notice_reads: set[str] | None,
        shortcuts: list[Intent] | None,
    ) -> None:
        self.text = text
        self.read = read
        self.pets = _ReadPets(text, read)
        # 번호 칸은 이 턴 READ 결과에 나온 값만 (catalog.read_request), 이어 가기면 앞 단계 값부터
        trace = read.trace
        self.seen: dict[str, set[int]] = (
            {key: set(ids) for key, ids in trace.seen0.items()} if trace is not None else {}
        )
        # 번호별 원래 행 : 수정 카드가 날짜만 바꿀 때 원래 시간을 씀
        self.rows: catalog.Rows = {}
        self.cards = cards
        self.notice_reads = notice_reads
        self.shortcuts = shortcuts
        self.reads = 0
        # 이 턴 도구 호출 수(첫 고르기 도구 포함, 이어 가기면 앞 단계 수부터) : TOOL_LIMIT까지 허용
        self.calls = 1 + (trace.used if trace is not None else 0)
        # 코드 실행 안 도구 호출 수 : TOOL_LIMIT과 따로 PTC_CALL_LIMIT까지 허용
        self.code_calls = 0
        # 이어 간 실패(도구/인자/그때 읽은 번호) : 새 결과 없이 같은 실패면 끊음
        self.failed: set[tuple[str, str, tuple]] = set()
        # 결과 뒤 고른 쓰기 카드의 LLM 판정
        self.said = tools.Said()
        if trace is not None:
            trace.follow = self

    async def __call__(self, call: tools.ToolCall) -> str | None:
        turnlog.picked(call.name)
        # 한 응답 읽기 여럿은 동시에 불리지만 첫 await 전에 세어 상한을 넘지 않음
        if self.calls >= TOOL_LIMIT:
            logger.info("한 턴 도구 상한(%d): %s 실행 안 함", TOOL_LIMIT, call.name)
            turnlog.tag(turnlog.AGENT_LIMIT)
            return rules.TOOL_LIMIT_REACHED
        self.calls += 1
        card = tools.card_entry(call.name)
        if card is not None and call.args is not None and self.cards is not None:
            if self.cards:
                logger.info("쓰기 도구 두 번째 실행 안 함: %s", call.name)
                return None
            _step(card, "CARD")
            found = await self.pets.pets() if _uses_pets(card) else []
            raw = call.args.model_dump(exclude_none=True)
            # 돌려받은 같은 도구 카드가 있으면 그 input에 이 턴 값을 덮어씀(검사 수치 카드 검진기록)
            prior = next((d for d in self.read.priors if d.tool == call.name), None)
            base = prior.values if prior is not None else None
            values = catalog.card_input(card, raw, self.read.now, self.seen, base, self.rows)
            if prior is None:
                values = _carry_lesion(card, values, self.read.priors)
            trace = self.read.trace
            if trace is not None and _already_done(trace, call.name, values):
                logger.info("이미 실행한 쓰기 다시 고름: %s", call.name)
                turnlog.tag(AGENT_REPEAT)
                return rules.AGENT_ALREADY_DONE
            missing_ids = catalog.missing_target_ids(card, values)
            if missing_ids:
                logger.info("쓰기 도구 대상 번호 없음: %s", call.name)
                turnlog.tag("target_missing")
                note = _target_missing_note(card)
                # 그 번호를 이 턴에 읽은 적이 없을 때만 목록부터 읽으라고 덧붙임
                unread = any(name not in self.seen for name in missing_ids)
                return self.failure(call, (rules.TARGET_RETRY if unread else "") + note, note)
            unknown = unknown_pets(catalog.said_pet_names(raw), found, self.text)
            if unknown and _uses_pets(card):
                logger.info("쓰기 도구 반려동물 이름 목록에 없음: %s", call.name)
                turnlog.tag(PET_UNKNOWN_TAG)
                return pet_unknown_text(CARD_PET_UNKNOWN_NOTE, unknown, pets=_pet_names(found))
            named = self.pets.named(found)
            rejected = _rejected(card, raw, values)
            draft_pet = base.get(catalog.PET_SN) if base else None
            if draft_pet is None:
                # 이름 없이 고른 카드 : 번호 칸 값이 나온 아이
                draft_pet = self.pets.owner_of(values)
            target = delete_target_text(card, values, self.rows) if is_delete(card) else None
            shown = action_card(
                card, values, found, named, draft_pet, self.read.room_pet, rejected, target
            )
            shown = await fill_current_values(shown, self.read.reader)
            self.cards.append(shown)
            self.said = call.said
            if self.read.trace is not None:
                self.read.trace.said = call.said
            shown_text = ACTION_SHOWN
            if self.runs_now():
                shown_text = rules.AGENT_RUN_SHOWN if self._continues() else ACTION_RUN_SHOWN
            elif self._would_run() and _repeated(self.read.trace, self.cards):
                # 이력에 같은 결과 글 -> 확인 카드, 반복이라고 먼저 알리게
                logger.info("같은 쓰기 반복, 확인 카드로: %s", call.name)
                turnlog.tag(WRITE_REPEAT)
                shown_text = f"{ACTION_SHOWN} {rules.WRITE_REPEAT_SHOWN}"
            text = _worded(shown_text, [shown]).format(summary=action_summary(shown))
            # 바로 실행 카드 표시 -> 이어 쓴 답 글에서 확인해 달라는 문장을 뺌
            return RunShown(text) if self.runs_now() else text
        if call.name in (tools.NAVIGATE, tools.SEARCH_GUIDE) and call.args is not None:
            return _follow_screen(call, self.text, self.shortcuts)
        entry = tools.read_entry(call.name)
        if entry is None or call.args is None:
            logger.info("결과 뒤 도구 실행 안 함: %s", call.name)
            return None
        self.reads += 1
        _step(entry, "READ")
        outcome = await _read_once(entry, call, self.pets, self.seen, self.notice_reads, self.rows)
        if outcome.ask is not None:
            return rules.READ_FAILED
        if isinstance(outcome.result, ToolFailed):
            return self.failure(call, outcome.result, rules.READ_FAILED)
        if self.read.trace is not None:
            self.read.trace.note(call.name, outcome.result)
        # READ 뒤에도 쓰기 카드는 한 번 고를 수 있게 (2단계, 목록 두 번 → 수정 카드)
        # 사진 READ(ReadImage)는 이미 ReadMore라 사진을 그대로 들고 감
        if isinstance(outcome.result, ReadMore):
            return outcome.result
        return ReadMore(outcome.result)

    def failure(self, call: tools.ToolCall, retry: str, stop: str) -> str:
        """이어 갈 실패 글(ToolFailed) : 새 읽기 결과 없이 같은 도구/인자 실패면 끊는 글(stop)"""
        raw = json.dumps(call.raw or {}, ensure_ascii=False, sort_keys=True, default=str)
        seen = tuple(sorted((key, tuple(sorted(ids))) for key, ids in self.seen.items()))
        key = (call.name, raw, seen)
        if key in self.failed:
            logger.info("같은 도구 실패 반복: %s", call.name)
            turnlog.tag(turnlog.AGENT_RETRY_REPEAT)
            return stop
        self.failed.add(key)
        return ToolFailed(retry)

    def runs_now(self) -> bool:
        # 돌려받은 카드가 없는 턴의 명령형 문장이고 카드에 빈 칸이 없음 (_search_answer와 같은 판정)
        # 이력에 같은 결과 글이 있는 쓰기는 바로 실행하지 않음
        return self._would_run() and not _repeated(self.read.trace, self.cards or [])

    def _would_run(self) -> bool:
        # 에이전트 : 이어 가기 키가 있으면 "기록하고 … 알려 줘" 꼴도, 이어 가기면 말한 쓰기만 실행
        trace = self.read.trace
        cards = self.cards or []
        if trace is not None and trace.turn is not None:
            turn = trace.turn
            return (
                not self.read.priors
                and _runs(turn, cards, self.said, trace.key)
                and _agent_allows(turn, cards)
            )
        return not self.read.priors and _runs_said(cards, self.text, self.said, "")

    def _continues(self) -> bool:
        # 바로 실행한 뒤 이어 가는 카드인지(_pending과 같은 판정) : 키 있음 + LLM then_more
        trace = self.read.trace
        return trace is not None and bool(trace.key) and self.said.then_more

    async def code(self, call: tools.ToolCall) -> str:
        """코드 실행 안에서 부른 도구
        - 읽기 도구만 실행(지금 READ와 같은 반려동물/번호 칸 규칙). 카드/이동/사용법/decline은 거부
        - 결과 글은 코드로 돌아감(회원에게 안 보임). 되물음 문구도 그대로 돌려줌
        """
        turnlog.code_call()
        self.code_calls += 1
        if self.code_calls > PTC_CALL_LIMIT:
            logger.info("코드 안 도구 상한: %s", call.name)
            turnlog.tag("code_limit")
            return CODE_LIMIT.format(limit=PTC_CALL_LIMIT)
        entry = tools.read_entry(call.name)
        if entry is None:
            logger.info("코드 안 도구 거부: %s", call.name)
            turnlog.tag("code_refused")
            return CODE_NOT_READ
        if call.args is None:
            logger.info("코드 안 도구 인자 거부: %s", call.name)
            turnlog.tag(turnlog.BAD_ARGS)
            return rules.READ_FAILED
        if entry.response == catalog.RESPONSE_FILE:
            # 사진은 코드 실행 결과(글)로 넘길 수 없음
            logger.info("코드 안 파일 도구 거부: %s", call.name)
            turnlog.tag("code_refused")
            return CODE_NO_FILE
        outcome = await _read_once(entry, call, self.pets, self.seen, self.notice_reads, self.rows)
        return outcome.ask if outcome.ask is not None else outcome.result


def _ptc_follow(agent: ToolAgent, text: str, read: "ReadDeps | None") -> "_Follow | None":
    # 프로그래밍식 도구 호출을 켠 에이전트(ptc)이고 READ를 할 수 있을 때만 켬
    if getattr(agent, "ptc", None) is None or read is None:
        return None
    return _Follow(text, read, [], set(), [])


def _code_kw(agent: ToolAgent, follow: "_Follow | None") -> dict:
    # ptc를 켠 에이전트에만 code를 넘김(가짜 에이전트/지금 방식은 인자 그대로)
    if follow is None or getattr(agent, "ptc", None) is None:
        return {}
    return {"code": follow.code}


def _follow_screen(call: tools.ToolCall, text: str, shortcuts: list[Intent] | None) -> str | None:
    # 결과 뒤 navigate : 그 화면 바로가기(안내서 화면보다 우선), search_guide : 안내서 글
    # 라운드가 남으면 이어서 도구를 고를 수 있게 ReadMore. READ 횟수에는 세지 않음
    if call.name == tools.NAVIGATE:
        row = tools.route_row(call)
        if row is None:
            logger.info("결과 뒤 이동 화면 없음: %s", call.name)
            return None
        if shortcuts is not None:
            shortcuts.insert(0, row.to_intent())
        logger.info("결과 뒤 이동은 바로가기로: %s", row.scr_id)
        return ReadMore(ROUTE_SHOWN.format(name=row.name))
    ids = tuple(tools.guide_ids(call, text))
    guide = guide_text(ids) if ids else None
    if guide is None:
        logger.info("결과 뒤 사용법 안내: 안내서 청크 없음")
        return None
    logger.info("결과 뒤 사용법 안내: 도구 %d개 %s", len(ids), ",".join(ids))
    shortcut = _guide_shortcut(ids[0])
    if shortcut is not None and shortcuts is not None:
        shortcuts.append(shortcut)
    return ReadMore(guide)


def guide_text(ids: tuple[str, ...]) -> str | None:
    chunks = [chunk for chunk in map(rules.find_guide, ids) if chunk is not None]
    return "\n\n".join(chunk.text for chunk in chunks) or None


def _keyword_shortcut(text: str) -> Intent | None:
    row = rules.match_route(text)
    return None if row is None else row.to_intent()


def _read_shortcut(entry: catalog.CatalogEntry, text: str) -> Intent | None:
    # FN-AIM-002-04 : 첫 READ 도구의 화면, 매핑표에 그 행이 없으면 질문 글 룰 키워드
    row = rules.find_route(entry.screen, None) if entry.screen else None
    return row.to_intent() if row is not None else _keyword_shortcut(text)


def route_message(scr_nm: str) -> str:
    # 받침(ㄹ 제외)이 있으면 '으로', 없으면 '로'
    last = scr_nm.rstrip()[-1:]
    jong = (ord(last) - 0xAC00) % 28 if "가" <= last <= "힣" else 0
    particle = "으로" if jong not in (0, 8) else "로"
    return f"{scr_nm}{particle} 이동할게요"


def route_reply(message: str | None, scr_nm: str) -> str:
    # LLM 이동 안내 글 : 화면명이 든 글만(다른 화면을 말하는 글 막기), 아니면 고정 글
    text = (message or "").strip()
    return text if text and scr_nm and scr_nm in text else route_message(scr_nm)


async def reply_fallback(
    repo: ConversationRepository,
    room_sn: int,
    out_of_scope: bool = False,
    message: str | None = None,
) -> ConversationMessage:
    # FN-AIM-005-02, FN-AIM-005-07 : 실패 사유는 안 묻고 부적절 입력도 같은 문구, AI 메시지로 저장
    # 서비스 범위 밖 질문만 범위 안내 문구
    # decline의 LLM 안내 글이 있으면 그 글. 고정 글 대조가 안 되니 태그는 여기서
    text = (message or "").strip()
    if text:
        turnlog.tag("out_of_scope" if out_of_scope else "fallback")
    else:
        text = OUT_OF_SCOPE_MESSAGE if out_of_scope else FALLBACK_MESSAGE
    return await repo.add_message(room_sn, ROLE_AI, text)


@dataclass(frozen=True)
class Turn:
    room_sn: int
    # 답할 사용자 메시지
    question: ConversationMessage
    messages: list[ConversationMessage]
    # 대화의 펫 태그. null이면 "전체"
    pet_sn: int | None = None
    # FN-AIM-012-05, FN-AIM-012-10 : React가 돌려보낸 가장 최근 카드
    draft: RegisterDraft | None = None
    # 2단계 쓰기 : React가 돌려보낸 가장 최근 확인 카드
    action: ActionDraft | None = None
    # 한 메시지 여러 명령 : React가 돌려보낸 확인 카드 목록. 있으면 action 대신
    actions: tuple[ActionDraft, ...] = ()
    # 방 요약과 경계선(이 msgSeq까지 요약됨)
    summary: str | None = None
    summary_end: int | None = None
    # 에이전트 : agent-continue로 이어 가는 턴(사용자 메시지 저장 없음). 없으면 보통 턴
    agent: "AgentCarry | None" = None

    def priors(self) -> list[ActionDraft]:
        if self.actions:
            return list(self.actions)
        return [self.action] if self.action is not None else []


@dataclass(frozen=True)
class AnswerLimits:
    # FN-AIM-002-07 : 첫 글자 제한/전체 제한(초)
    first_token_sec: float
    total_sec: float


async def prepare_turn(
    repo: ConversationRepository,
    room_sn: int,
    cn: str | None,
    draft: RegisterDraft | None = None,
    action: ActionDraft | None = None,
    actions: Sequence[ActionDraft] | None = None,
) -> Turn:
    # 사용자 메시지 선저장 : 실패 시(남의 방/없는 방 포함) LLM 미호출
    if cn is not None:
        await repo.add_message(room_sn, ROLE_USER, cn)
    room = await repo.get_room(room_sn)
    question = next((m for m in reversed(room.messages) if m.role_cd == ROLE_USER), None)
    if question is None:
        raise AppError("INVALID_REQUEST", 400, "답할 메시지가 없습니다.")
    return Turn(
        room_sn,
        _rule_question(question),
        _context_messages(room.messages),
        room.pet_sn,
        draft,
        action,
        tuple(actions or ()),
        getattr(room, "smry_cn", None),
        getattr(room, "smry_end_msg_seq", None),
    )


def _rule_question(question: ConversationMessage) -> ConversationMessage:
    # 사진 턴 표시를 뗀 답할 메시지 : 규칙/카드 판정용. 문맥은 turn.messages(표시 그대로)로 만듦
    text = question_text(question.cnvrs_cn)
    return question if text == question.cnvrs_cn else question.model_copy(update={"cnvrs_cn": text})


SUMMARY_PREFIX = "이전 대화 요약:\n"
SUMMARY_SUFFIX = "\n\n이어지는 메시지:\n"


def build_context(
    messages: list[ConversationMessage],
    question_seq: int,
    turns: int,
    summary: str | None = None,
    summary_end: int | None = None,
) -> list[dict]:
    # FN-AIM-002-11, FN-AIM-011-15 : 현재 대화의 답할 메시지까지, 미완료 답변 제외, 최근 turns턴
    # 요약 경계선 뒤만, 턴은 사용자 메시지로 셈
    # (카드/실행 결과는 AI 메시지만 저장돼 메시지 수 ÷ 2가 턴 수가 아님)
    usable = [
        m
        for m in messages
        if m.msg_seq <= question_seq
        and m.cmptn_yn
        and (summary_end is None or m.msg_seq > summary_end)
    ]
    # Messages API는 사용자 메시지로 시작 필수
    starts = [i for i, m in enumerate(usable) if m.role_cd == ROLE_USER]
    recent = usable[starts[max(0, len(starts) - turns)] :] if starts else []
    # 저장된 답변의 고지는 떼고 넘김 : 모델이 따라 써 고지가 두 번 붙는 것 방지
    context = [
        {"role": "user", "content": m.cnvrs_cn}
        if m.role_cd == ROLE_USER
        else {"role": "assistant", "content": m.cnvrs_cn.removesuffix(DISCLAIMER)}
        for m in recent
    ]
    if summary and context:
        # 요약은 첫 사용자 메시지 앞 : system에 두면 도구 고르기/답변 호출 모양이 바뀜
        first = context[0]["content"]
        context[0] = {"role": "user", "content": SUMMARY_PREFIX + summary + SUMMARY_SUFFIX + first}
    return context


class _SavedMessages:
    # 이번 턴에 저장한 메시지 기록 : 요약 경계선(방금 저장한 답변 msgSeq)용, 방 다시 조회 없음
    def __init__(self, repo: ConversationRepository) -> None:
        self._repo = repo
        self.saved: list[ConversationMessage] = []

    def __getattr__(self, name: str):
        return getattr(self._repo, name)

    async def add_message(
        self, room_sn: int, role_cd: str, cn: str, cmptn_yn: bool = True
    ) -> ConversationMessage:
        message = await self._repo.add_message(room_sn, role_cd, cn, cmptn_yn=cmptn_yn)
        self.saved.append(message)
        return message


def _transcript(messages: list[ConversationMessage]) -> str:
    # 날짜를 붙여 요약에 남김 : 오래된 방의 지난 일을 지금 일로 읽지 않게
    return "\n".join(
        f"[{m.reg_dt.month}월 {m.reg_dt.day}일] "
        f"{'회원' if m.role_cd == ROLE_USER else 'AI'}: "
        f"{hide_card_lines(m.cnvrs_cn).removesuffix(DISCLAIMER)}"
        for m in messages
    )


async def compact_summary(
    turn: Turn,
    saved: Sequence[ConversationMessage],
    repo: ConversationRepository,
    summarizer: ConversationSummarizer,
    turns: int,
) -> None:
    """경계선 뒤 사용자 메시지가 turns개 이상이면
    이전 요약 + 경계선 뒤 전부를 새 요약으로 저장
    - 앞선 요약이 실패했어도 빠지는 턴 없음
    - 실패는 경고 로그만(답변과 무관)
    """
    try:
        end = turn.summary_end or 0
        earlier = [m for m in turn.messages if m.msg_seq <= turn.question.msg_seq]
        after = sorted(
            (m for m in [*earlier, *saved] if m.msg_seq > end and m.cmptn_yn),
            key=lambda m: m.msg_seq,
        )
        if sum(m.role_cd == ROLE_USER for m in after) < turns:
            return
        if after[-1].role_cd == ROLE_USER:
            # 답변 저장 전 실패한 턴 : 다음 턴에 다시
            return
        summary = await summarizer.summarize(turn.summary, _transcript(after))
        if not summary:
            return
        await repo.save_summary(turn.room_sn, summary, after[-1].msg_seq)
        logger.info(
            "대화 요약 저장: room=%d 경계선 %d → %d (%d자)",
            turn.room_sn,
            end,
            after[-1].msg_seq,
            len(summary),
        )
    except Exception as error:
        logger.warning("대화 요약 실패: room=%d (%s)", turn.room_sn, type(error).__name__)


# 브라우저 연결이 끊겨도 답변 생성/저장을 끝까지 하도록 별도 작업으로 분리 (architecture.md)
_running: set[asyncio.Task] = set()


async def answer_turn(
    turn: Turn,
    repo: ConversationRepository,
    agent: ToolAgent,
    ai: AiSettings,
    limits: AnswerLimits,
    register: "RegisterDeps | None" = None,
    titles: TitleGenerator | None = None,
    reader: ToolReader | None = None,
    summarizer: ConversationSummarizer | None = None,
    agent_key: str = "",
) -> AsyncIterator[Event]:
    # agent_key : 에이전트 이어 가기 서명 키(라우터가 agentstate.key_of로 늘 줌)
    # 비면 done.pending 없음
    queue: asyncio.Queue[Event | None] = asyncio.Queue()
    task = asyncio.create_task(
        _run_and_compact(
            turn,
            repo,
            agent,
            ai,
            limits,
            queue.put_nowait,
            register,
            titles,
            reader,
            summarizer,
            agent_key,
        )
    )
    _running.add(task)
    task.add_done_callback(_running.discard)
    while (event := await queue.get()) is not None:
        yield event


async def _run_and_compact(
    turn: Turn,
    repo: ConversationRepository,
    agent: ToolAgent,
    ai: AiSettings,
    limits: AnswerLimits,
    emit: Callable[[Event | None], None],
    register: "RegisterDeps | None",
    titles: TitleGenerator | None,
    reader: ToolReader | None,
    summarizer: ConversationSummarizer | None,
    agent_key: str = "",
) -> None:
    # 요약은 스트림을 닫은(done 뒤) 다음 : 회원이 요약 LLM을 기다리지 않음
    saved = _SavedMessages(repo)
    await _run_turn(turn, saved, agent, ai, limits, emit, register, titles, reader, agent_key)  # type: ignore[arg-type]
    if summarizer is not None:
        await compact_summary(turn, saved.saved, repo, summarizer, ai.context_turns)


async def _run_turn(
    turn: Turn,
    repo: ConversationRepository,
    agent: ToolAgent,
    ai: AiSettings,
    limits: AnswerLimits,
    emit: Callable[[Event | None], None],
    register: "RegisterDeps | None" = None,
    titles: TitleGenerator | None = None,
    reader: ToolReader | None = None,
    agent_key: str = "",
) -> None:
    # 턴 기록 한 줄. 이벤트를 보며 종류/결과/고정 문구 태그를 모음
    record = turnlog.start(turn.room_sn, turn.question.cnvrs_cn, _previous_ai_text(turn))
    forward = emit
    emit = record.wrap(emit)
    try:
        text = turn.question.cnvrs_cn
        card = None
        # 쓰기 카드 글의 앞 대화 : 도구 고르기 흐름에서만 채워짐(ACTION은 그 흐름에서만 나옴)
        context: list[dict] = []
        turn_started = time.monotonic()

        def _left(since: float) -> float:
            # 쓰기 카드 글 제한 : 턴 전체 제한에서 남은 시간
            return max(limits.total_sec - (time.monotonic() - since), 0.01)

        priors = turn.priors()
        carry = turn.agent
        if carry is not None and carry.stop:
            # 이어 갈 일 없음(취소만/고칠 수 없는 실패만) : LLM 없이 짧은 글
            logger.info("에이전트 이어 가기 없음: 실행 완료·고칠 칸 없음")
            emit(("intent", Intent(kind=IntentKind.SEARCH)))
            today = register.today if register is not None else rules.today_kst()
            stopped = await _stopped_text(turn, agent, ai, limits, carry, today)
            saved = await _save(repo, turn.room_sn, stopped, True)
            emit(("done", AnswerDone(message=saved)))
            return
        trace = _trace_of(carry)
        trace.turn = turn
        trace.key = agent_key
        trace.done_before = done_before(turn, ai.context_turns)
        # 대화 속 인식 실패 영수증 번호 : 검진기록 카드 경로 번호로 쓸 수 있게
        numbers = receipt_numbers_before(turn, ai.context_turns)
        if numbers:
            trace.seen0.setdefault(RECEIPT_NUMBER_KEY, set()).update(numbers)
        if register is not None and turn.draft is not None:
            # FN-AIM-012-05, FN-AIM-012-10 : 초안이 있으면 이 메시지로 칸 채움/수정
            # 뽑힌 칸이 없으면 일반 판정
            card = await build_card(text, turn.pet_sn, turn.draft, register)
        if card is not None:
            judged = Judged(Intent(kind=IntentKind.REGISTER))
        else:
            # 항상 이 흐름 : 분류/목차 선택/등록 칸 추출을 도구 고르기 한 번으로 통합
            context = build_context(
                turn.messages,
                turn.question.msg_seq,
                ai.context_turns,
                turn.summary,
                turn.summary_end,
            )
            today = register.today if register is not None else rules.today_kst()
            now = datetime.combine(today, datetime.now(rules.KST).time())
            read = (
                ReadDeps(reader, register.contexts, turn.pet_sn, now, tuple(priors), trace)
                if reader is not None and register is not None
                else None
            )
            try:
                judged = await judge_tools(
                    text,
                    context,
                    agent,
                    ai.max_tokens,
                    today,
                    limits.first_token_sec,
                    read,
                    turn.action,
                    now,
                    priors,
                    carry,
                )
            except ClassifyError:
                if register is None or not priors:
                    raise
                # 카드 턴에 도구 고르기 장애 : 실행하지 않고 카드를 그대로 다시 줌
                await _keep_cards(turn, priors, repo, register, emit, agent, _left(turn_started))
                return
            if judged.reply is not None:
                if register is None:
                    judged = Judged(Intent(kind=IntentKind.FALLBACK))
                else:
                    # 떠 있는 카드 실행/버리기를 LLM이 고름
                    record.reply = judged.reply
                    await _action_answer(
                        judged.reply, turn, priors, repo, register, emit, agent, context
                    )
                    return
            if judged.intent.kind is IntentKind.ACTION and judged.pet_names:
                judged = await _unknown_pet_judged(judged, text, register.contexts)
        if judged.fixed is not None:
            # 고정 안내 글을 앞 대화에 맞게 LLM이 다시 씀(실패면 고정 글)
            worded = await card_message(
                agent,
                context,
                judged.fixed,
                [],
                False,
                _left(turn_started),
                note=judged.fixed_note or CARD_GUIDE_NOTE,
            )
            judged = replace(judged, stream=_fixed(worded))
        emit(("intent", judged.intent))
        kind = judged.intent.kind
        if kind is IntentKind.SEARCH:
            if judged.stream is None:
                # 도구 흐름의 SEARCH는 늘 답변 스트림을 줌 : 없으면 일시 오류
                raise RuntimeError("SEARCH 판정에 답변 스트림 없음")
            photo_cards = None
            if not judged.cards and register is not None:
                photo_cards = await _photo_waiting(turn, register)
            answer = await _search_answer(
                turn,
                repo,
                limits,
                judged.shortcut,
                emit,
                judged.stream,
                judged.cards,
                _notice(judged),
                judged.follow_shortcuts,
                trace,
                agent_key,
                photo_cards,
            )
            if answer is not None and titles is not None and _is_first_answer(turn):
                await _retitle(repo, titles, turn, answer)
        elif kind is IntentKind.FALLBACK:
            fallback = await reply_fallback(repo, turn.room_sn, judged.out_of_scope, judged.message)
            emit(("done", AnswerDone(message=fallback)))
        elif kind is IntentKind.ROUTE:
            # 이동은 React가 하므로 다시 열어도 답이 남게 이동 안내 저장
            move = route_reply(judged.message, judged.intent.scr_nm or "")
            emit(("done", AnswerDone(message=await _save(repo, turn.room_sn, move, True))))
        elif kind is IntentKind.REGISTER and register is not None:
            card = card or await build_card(
                text, turn.pet_sn, None, register, judged.ai_values, judged.tool
            )
            await _register_reply(repo, turn.room_sn, card, emit)
        elif kind is IntentKind.ACTION and register is not None:
            cards = await _action_reply(text, turn, judged, register)
            if reader is not None:
                cards = [await merge_pet_lists(card, text, reader) for card in cards]
                cards = [await fill_current_values(card, reader) for card in cards]
            runs = (
                _fills_only_blanks(turn.priors(), cards)
                and _runs(turn, cards, judged.said, agent_key)
                and _agent_allows(turn, cards)
            )
            if runs and _repeated(trace, cards):
                # 이력에 같은 결과 글이 있으면 바로 실행하지 않고 확인 카드로 전환
                logger.info("같은 쓰기 반복, 확인 카드로: %s", ", ".join(c.tool for c in cards))
                turnlog.tag(WRITE_REPEAT)
                # 반복 안내 글도 카드 글처럼 LLM이 다시 씀
                repeat_text = await card_message(
                    agent,
                    context,
                    repeat_ask_message(cards, text),
                    cards,
                    False,
                    _left(turn_started),
                )
                saved = await _save(repo, turn.room_sn, repeat_text, True, cards)
                emit(("done", AnswerDone(message=saved, action=cards[0], actions=cards)))
                return
            if runs:
                # 동사형 명령 : 빈 칸이 없으면 확인 말 없이 첫 턴에 실행 지시
                # 돌려받은 카드를 고치는 말("4.5로 바꿔 줘")은 지금처럼 확인 말을 기다림
                logger.info("명령 바로 실행 지시: %s", ", ".join(card.tool for card in cards))
                turnlog.tag(turnlog.RUN_NOW)
                run_text = await card_message(
                    agent,
                    context,
                    action_run_message(cards, text),
                    cards,
                    True,
                    _left(turn_started),
                    lines=_photo_kept(_execute_line(cards)),
                )
                saved = await _save(repo, turn.room_sn, run_text, True)
                # 에이전트 : 첫 고르기 1번 + 이어 고른 카드 수
                calls = trace.used + 1 + len(judged.more)
                pending = _pending(turn, agent_key, trace, cards, calls, judged.said)
                done = AnswerDone(
                    message=saved, action=cards[0], actions=cards, execute=True, pending=pending
                )
                emit(("done", done))
                return
            # 카드 요약을 글로 저장 : 모달 대신 채팅으로 확인, 다음 턴 맥락에도 남음
            # 사진 안내 줄의 뜻이 글에 남게 (LLM이 뺀 사례)
            ask_text = await card_message(
                agent,
                context,
                action_ask_message(cards, text),
                cards,
                False,
                _left(turn_started),
                lines=_photo_lines(cards),
            )
            saved = await _save(repo, turn.room_sn, ask_text, True, cards)
            emit(("done", AnswerDone(message=saved, action=cards[0], actions=cards)))
        else:
            # RECEIPT는 영수증 분석 흐름에서 이음
            emit(("done", AnswerDone()))
    except ClassifyError:
        # 분류 LLM 장애는 폴백이 아닌 일시 오류, 원인 로그는 분류기에서 기록
        emit(("error", StreamError(code="EXTERNAL_API_ERROR", message=ANSWER_ERROR_MESSAGE)))
    except CardTextError:
        # 카드 없는 안내 글을 LLM이 끝내 못 씀 : 고정 글 대신 일시 오류
        emit(("error", StreamError(code="EXTERNAL_API_ERROR", message=ANSWER_ERROR_MESSAGE)))
    except Exception:
        logger.exception("대화 응답 처리 실패")
        record.tag(turnlog.EXCEPTION)
        emit(("error", StreamError(code="EXTERNAL_API_ERROR", message=ANSWER_ERROR_MESSAGE)))
    finally:
        turnlog.finish(record)
        forward(None)


def _previous_ai_text(turn: Turn) -> str | None:
    # 이번 질문 바로 앞 AI 메시지 글 : 직전 실패 태그(재요청 후보)용, 로그에는 태그만 남김
    before = [m for m in turn.messages if m.msg_seq < turn.question.msg_seq]
    if not before or before[-1].role_cd != ROLE_AI:
        return None
    return before[-1].cnvrs_cn


async def _search_answer(
    turn: Turn,
    repo: ConversationRepository,
    limits: AnswerLimits,
    shortcut: Intent | None,
    emit: Callable[[Event | None], None],
    stream: AsyncIterator[str],
    cards: list[ActionCard] | None = None,
    notice: Callable[[], bool] = lambda: True,
    follow_shortcuts: list[Intent] | None = None,
    trace: "_Trace | None" = None,
    agent_key: str = "",
    photo_cards: list[ActionCard] | None = None,
) -> str | None:
    # FN-AIM-002-02, FN-AIM-002-07 : 완료면 고지 전 본문 반환(제목 요약용), 실패/미완료면 None
    # photo_cards : 글만 답한 턴에도 남길, 사진을 기다리는 돌려받은 카드
    # trace/agent_key : 에이전트, READ 뒤 카드를 바로 실행할 때 done.pending
    # follow_shortcuts : 결과 뒤 고른 이동/사용법 화면, 스트림이 끝난 뒤 첫 READ 화면보다 우선
    # stream : 도구 흐름이 이미 시작한 답변 스트림
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    deadline = started_at + limits.total_sec
    first_deadline = started_at + limits.first_token_sec
    # 첫 이벤트 제한 : step이 먼저 오면 첫 글자는 전체 제한까지만 허용
    waiting: list[asyncio.Timeout] = []
    stepped = False

    def on_step(event: StepEvent) -> None:
        nonlocal stepped
        emit(("step", event))
        stepped = True
        if waiting:
            waiting.pop().reschedule(deadline)

    sink = _STEP_SINK.set(on_step)
    try:
        # 첫 글자 전 실패 : 미저장/안내, 사용자 메시지는 남아 [다시 시도]로 재호출
        reason = "empty"
        try:
            async with asyncio.timeout_at(min(deadline, first_deadline)) as timer:
                waiting.append(timer)
                first = await anext(stream, None)
        except TimeoutError:
            first = None
            total = deadline <= first_deadline or stepped
            reason = "total_timeout" if total else "first_token_timeout"
        except AnswerError as error:
            first = None
            reason = error.reason
        finally:
            waiting.clear()
        if first is None:
            # 실패 이유 한 줄(원문 없음)
            if reason.endswith("timeout"):
                turnlog.tag(turnlog.TIMEOUT)
            logger.warning(
                "답변 실패: 첫 글자 전 %s room=%d (%.0fms)",
                reason,
                turn.room_sn,
                (loop.time() - started_at) * 1000,
            )
            emit(("error", StreamError(code="EXTERNAL_API_ERROR", message=ANSWER_ERROR_MESSAGE)))
            return None
        chunks = [first]
        emit(("delta", {"text": first}))
        complete = False
        try:
            async with asyncio.timeout_at(deadline):
                async for text in stream:
                    chunks.append(text)
                    emit(("delta", {"text": text}))
            complete = True
        except (TimeoutError, AnswerError) as error:
            # 전체 시간 초과/도중 오류 : 부분 답변을 미완료로 저장
            turnlog.tag(turnlog.INCOMPLETE)
            logger.warning(
                "답변 미완료: 도중 %s room=%d %d자 (%.0fms)",
                error.reason if isinstance(error, AnswerError) else "total_timeout",
                turn.room_sn,
                sum(len(c) for c in chunks),
                (loop.time() - started_at) * 1000,
            )
    finally:
        await stream.aclose()
        _STEP_SINK.reset(sink)
    body = "".join(chunks)
    action = cards[0] if cards else None
    said = trace.said if trace is not None else tools.Said()
    # 동사형 명령 : READ 뒤 카드도 빈 칸이 없으면 이 턴에 실행 지시(완료 답변만)
    execute = (
        complete
        and action is not None
        and _fills_only_blanks(turn.priors(), [action])
        and _runs(turn, [action], said, agent_key)
        and _agent_allows(turn, [action])
        and not _repeated(trace, [action])
    )
    if complete and action is not None:
        # 흘린 카드 글을 확인 카드 글과 같은 기준으로 대조, 모자라면 고정 요약
        extra = _read_card_extra(body, action, turn.question.cnvrs_cn, execute)
        if extra:
            emit(("delta", {"text": extra}))
            body += extra
    text = body
    if complete and notice():
        # FN-AIM-002-03 : 건강 관련 응답만 고지를 본문 끝에 포함해 저장, 미완료 답변 제외
        emit(("delta", {"text": DISCLAIMER}))
        text += DISCLAIMER
    pending_cards = [action] if action is not None and not execute else []
    if action is None and photo_cards:
        pending_cards = photo_cards
    message = await _save(repo, turn.room_sn, text, complete, pending_cards)
    if follow_shortcuts:
        shortcut = follow_shortcuts[0]
    # FN-AIM-002-04 : 확인 카드가 같이 나가는 턴은 바로가기 없음
    shortcut = None if action is not None else shortcut
    actions = [action] if action is not None else None
    if execute and rules.asks_confirm(body):
        # 바로 실행된 턴의 답이 확인 말을 안내함(글은 이미 흘림, 빈도만 남김)
        logger.info("바로 실행 턴 답에 확인 말 안내: %s", action.tool)
        turnlog.tag(RUN_CONFIRM_TEXT)
    pending = None
    if execute:
        logger.info("READ 뒤 카드 바로 실행 지시: %s", action.tool)
        turnlog.tag(turnlog.RUN_NOW)
        if trace is not None:
            calls = trace.follow.calls if trace.follow is not None else trace.used + 1
            pending = _pending(turn, agent_key, trace, [action], calls, said)
    if action is None and photo_cards:
        # 사진을 기다리는 카드는 글만 답해도 그대로 둠(카드가 사라지면 "아래에서 올려" 글과 모순)
        logger.info("글만 답한 턴: 사진 기다리는 카드 %d장 그대로", len(photo_cards))
        shortcut, action, actions = None, photo_cards[0], photo_cards
    done = AnswerDone(
        message=message,
        shortcut=shortcut,
        action=action,
        actions=actions,
        execute=execute,
        pending=pending,
    )
    emit(("done", done))
    return body if complete else None


async def _photo_waiting(turn: Turn, register: "RegisterDeps") -> list[ActionCard] | None:
    """돌려받은 카드 중 사진 칸이 비었고 사진이 붙었다고 하지 않은 카드가 있으면 그 카드 전부
    - 도구 고르기 LLM이 run_card 없이 글만 답한 턴 : 서버는 카드를 버리지 않고 남기기만 함
    """
    priors = turn.priors()
    if not priors:
        return None
    entries = [e for draft in priors if (e := tools.card_entry(draft.tool)) is not None]
    pets = await register.contexts.get_pets() if any(_uses_pets(e) for e in entries) else []
    pairs = [(card, draft) for draft in priors if (card := _prior_card(draft, pets, turn.pet_sn))]
    # files 없음(옛 프론트, 사진 유무 모름)도 빈 사진 칸이면 남김
    # "수정해 줘"에 글만 답해 카드가 사라지는 문제 방지, 사진이 붙었다고 알려 준 카드만 빼고
    if not any(_photo_missing(card) and not _photo_attached(card, draft) for card, draft in pairs):
        return None
    return [card for card, _ in pairs]


def _read_card_extra(body: str, card: ActionCard, said: str, run: bool) -> str:
    """READ 뒤 고른 카드 턴의 덧붙일 글
    - 흘린 글이 카드 값/확인 말을 담으면 빈 글, 아니면 고정 카드 글(바로 실행 글/확인 카드 글)
    - 턴 기록 태그는 고정 글 기준(확인 카드 턴과 같음)
    """
    draft = action_run_message([card], said) if run else action_ask_message(card, said)
    for tag in turnlog.text_tags(draft):
        turnlog.tag(tag)
    # 흘린 READ 답은 카드를 묻지 않을 수 있어 따옴표 확인 말까지 대조
    if _card_text_keeps(draft, body, [card], run, quotes=True):
        return ""
    logger.info("READ 뒤 카드 글: 값 대조 실패, 고정 글 덧붙임")
    return "\n\n" + draft


@dataclass
class AgentCarry:
    """[에이전트 이어 가기 한 번]
    - state : 검사한 토큰, notes_list : 앞 진행 기록 + 이번 실행 결과 줄, notes : LLM에 줄 글
    - fix_tools : 칸 오류를 이번에 한 번 고칠 도구, fixed : 칸 오류를 고친 적 있음
    - done : 이 턴에서 실행이 끝난 카드, seen : 번호 칸에 쓸 값(앞 READ + 실행 결과 data)
    - stop : 이어 갈 일 없음(취소만/고칠 수 없는 실패만)
    """

    state: agentstate.AgentState
    notes_list: list[str]
    notes: str
    fix_tools: frozenset[str]
    fixed: bool
    done: list[dict]
    seen: dict[str, set[int]]
    stop: bool


async def _stopped_text(
    turn: Turn,
    agent: ToolAgent,
    ai: AiSettings,
    limits: AnswerLimits,
    carry: AgentCarry,
    today: date,
) -> str:
    # 이어 갈 일 없음 : 진행 기록을 받은 LLM이 짧게 알림
    # 도구를 고르거나 글이 비거나 실패하면 고정 글. 응답은 지금처럼 delta 없이 done.message
    context = build_context(
        turn.messages, turn.question.msg_seq, ai.context_turns, turn.summary, turn.summary_end
    )
    notes = f"{carry.notes}\n{rules.AGENT_STOPPED_NOTE}"
    try:
        async with asyncio.timeout(limits.total_sec):
            decision = await agent.resume(context, notes, ai.max_tokens, today)
            if decision.text is None:
                logger.info("이어 가기 없음 글: LLM 글 없음, 고정 글")
                return rules.AGENT_STOPPED
            text = "".join([chunk async for chunk in decision.text]).strip()
    except (ClassifyError, AnswerError, TimeoutError) as error:
        logger.info("이어 가기 없음 글: %s, 고정 글", type(error).__name__)
        return rules.AGENT_STOPPED
    return text or rules.AGENT_STOPPED


def _trace_of(carry: AgentCarry | None) -> _Trace:
    if carry is None:
        return _Trace()
    return _Trace(TOOL_LIMIT - carry.state.left, carry.seen, carry.done)


def _runs(turn: Turn, cards: Sequence[ActionCard], said: tools.Said, key: str) -> bool:
    """바로 실행 판정 : 도구 고르기 LLM의 run_now + 서버 막기(_runs_said)"""
    return _runs_said(cards, turn.question.cnvrs_cn, said, key)


def _runs_said(cards: Sequence[ActionCard], text: str, said: tools.Said, key: str) -> bool:
    # 카드 뒤 남은 일(then_more)이 있는데 이어 가기 키가 없으면 남은 일을 못 하므로 확인 카드로 전환
    if said.then_more and not key:
        return False
    return runs_now(cards, text, said.run_now)


def _fills_only_blanks(priors: Sequence[ActionDraft], cards: Sequence[ActionCard]) -> bool:
    """돌려받은 카드가 있을 때 바로 실행해도 되는지
    - 돌려받은 카드가 없으면 참(첫 턴 동사형 명령 그대로)
    - 같은 도구 카드가 같은 수이고 돌려받은 칸 값을 하나도 바꾸지 않고 빈 칸만 채웠으면 참
    ("일반진료로 저장해 줘"). 있던 값을 바꾸는 말("4.5로 바꿔 줘")은 지금처럼 확인을 기다림
    """
    if not priors:
        return True
    if len(priors) != len(cards) or [p.tool for p in priors] != [c.tool for c in cards]:
        return False
    return all(_kept(p.values, c.values) for p, c in zip(priors, cards, strict=True))


def _kept(old: object, new: object) -> bool:
    # old의 빈 값이 아닌 칸이 new에 같은 값으로 남아 있는지(배열은 줄 수가 같고 줄마다)
    if isinstance(old, dict):
        return isinstance(new, dict) and all(
            key in new and _kept(value, new[key])
            for key, value in old.items()
            if value not in (None, "")
        )
    if isinstance(old, list):
        return (
            isinstance(new, list)
            and len(old) == len(new)
            and all(_kept(a, b) for a, b in zip(old, new, strict=True))
        )
    return old == new


def _agent_allows(turn: Turn, cards: Sequence[ActionCard]) -> bool:
    """이어 가기에서 고른 카드를 바로 실행해도 되는지
    - 보통 턴이면 늘 참(지금 판정 그대로)
    - 칸 오류를 고치는 같은 도구 카드면 참
    - 원래 문장의 쓰기 동사가 이미 실행한 카드 수보다 많을 때만 참 : 아니면 확인 카드로 멈춤
    """
    carry = turn.agent
    if carry is None:
        return True
    if all(card.tool in carry.fix_tools for card in cards):
        return True
    return rules.write_count(turn.question.cnvrs_cn) > len(carry.done)


def _card_json(card: ActionCard) -> dict:
    return {"tool": card.tool, "input": card.model_dump(mode="json", by_alias=True)["input"]}


def _pending(
    turn: Turn,
    key: str,
    trace: _Trace,
    cards: Sequence[ActionCard],
    calls: int,
    judged: tools.Said,
) -> AgentPending | None:
    """done.pending : 바로 실행하는 카드이고 LLM이 카드 뒤 남은 일이 있다고 했을 때만 발급
    - 키 없음/then_more 거짓(단순 명령)/도구 상한 다 씀/토큰 48KB 넘음이면 None(지금 흐름)
    - calls : 이 턴(이어 가기 포함) 지금까지 쓴 도구 호출 수
    """
    if not key or not cards or not judged.then_more:
        return None
    said = turn.question.cnvrs_cn
    left = TOOL_LIMIT - calls
    if left <= 0:
        logger.info("에이전트 도구 상한: pending 없음")
        turnlog.tag(turnlog.AGENT_LIMIT)
        return None
    carry = turn.agent
    state = agentstate.AgentState(
        room=turn.room_sn,
        q=turn.question.msg_seq,
        said=said,
        left=left,
        seen={name: sorted(ids) for name, ids in trace.seen().items()},
        notes=[*(carry.notes_list if carry is not None else []), *trace.notes],
        cards=[_card_json(card) for card in cards],
        done=list(trace.done),
        fixed=carry.fixed if carry is not None else False,
    )
    token = agentstate.sign(state, key, time.time())
    if token is None:
        logger.info("에이전트 토큰 크기 상한(%dB): pending 없음", agentstate.MAX_BYTES)
        return None
    turnlog.tag(AGENT_PENDING)
    return AgentPending(agent_token=token, cards=len(cards))


def _stale_read(note: str) -> str:
    # "읽기 X 결과:" -> "읽기 X 결과(쓰기 실행 전 …):" (이미 표시한 줄은 그대로)
    head, sep, rest = note.partition("\n")
    match = re.fullmatch(r"읽기 (\S+) 결과:", head)
    if match is None:
        return note
    return rules.AGENT_STALE_READ_NOTE.format(tool=match.group(1)) + sep + rest


def _result_cards(state: agentstate.AgentState, results: Sequence[AgentResult]) -> list[dict]:
    """결과마다 이 멈춤의 카드 : 같은 도구의 아직 안 쓴 카드를 차례로. 없으면 400"""
    used: set[int] = set()
    matched: list[dict] = []
    for result in results:
        no = next(
            (
                no
                for no, card in enumerate(state.cards)
                if no not in used and card.get("tool") == result.tool
            ),
            None,
        )
        if no is None:
            raise AppError("INVALID_REQUEST", 400, "이 카드의 결과가 아닙니다.")
        used.add(no)
        matched.append(state.cards[no])
    return matched


def agent_carry(state: agentstate.AgentState, results: Sequence[AgentResult]) -> AgentCarry:
    """실행 결과 -> 이어 가기 상태
    - DONE : 실행 완료 줄, data의 번호 칸(…Sn 정수)은 이 턴 번호 칸 값으로 사용
    - FAILED + errors : 칸 오류를 아직 안 고쳤으면 칸 표시 이름으로 한 번 고치게(Java 문구는 안 줌)
    - FAILED(두 번째/errors 없음)/CANCELED : 다시 하지 않음
    """
    cards = _result_cards(state, results)
    seen = {name: set(ids) for name, ids in state.seen.items()}
    done = list(state.done)
    lines: list[str] = []
    fix: set[str] = set()
    for result, card in zip(results, cards, strict=True):
        entry = tools.card_entry(result.tool)
        label = (entry.label if entry is not None else None) or result.tool
        given = json.dumps(card.get("input") or {}, ensure_ascii=False, default=str)
        if result.status is ActionStatus.DONE:
            line = rules.AGENT_DONE_NOTE.format(label=label, tool=result.tool, input=given)
            if result.data:
                data = json.dumps(result.data, ensure_ascii=False, default=str)
                line += rules.AGENT_DONE_DATA.format(data=data)
                for name, ids in catalog.seen_ids(result.data).items():
                    seen.setdefault(name, set()).update(ids)
            lines.append(line)
            done.append(card)
        elif result.status is ActionStatus.FAILED and result.errors and not state.fixed:
            fields = [error.field for error in result.errors]
            names = _field_names(result.tool, fields) or fields
            note = rules.AGENT_FIX_NOTE.format(
                label=label, tool=result.tool, input=given, names=", ".join(names)
            )
            lines.append(note)
            fix.add(result.tool)
        elif result.status is ActionStatus.FAILED:
            lines.append(rules.AGENT_FAILED_NOTE.format(label=label, tool=result.tool))
        else:
            lines.append(rules.AGENT_CANCELED_NOTE.format(label=label, tool=result.tool))
    # 실행한 일이 있으면 앞 READ 결과는 실행 전 것 : 그 값으로 답하지 않고 다시 읽게 표시
    before = (
        [_stale_read(note) for note in state.notes] if len(done) > len(state.done) else state.notes
    )
    notes_list = [*before, *lines]
    notes = "\n".join([rules.AGENT_NOTES_HEAD, *notes_list, rules.AGENT_NOTES_TAIL])
    stop = len(done) == len(state.done) and not fix
    return AgentCarry(
        state, notes_list, notes, frozenset(fix), state.fixed or bool(fix), done, seen, stop
    )


async def continue_turn(
    repo: ConversationRepository, room_sn: int, body: AgentContinueRequest, key: str
) -> Turn:
    """POST …/agent-continue : 토큰 검사 -> 방(소유는 Java) -> 이어 갈 턴. 사용자 메시지 저장 안 함
    - 400 INVALID_REQUEST : 키 없음/서명 틀림/만료/다른 방/버전 다름/토큰에 없는 tool
    - 404 : 남의 대화/없는 방(Java 그대로)
    """
    # 방 확인을 먼저 : 그 뒤 토큰 검사
    room = await repo.get_room(room_sn)
    if not key:
        raise AppError("INVALID_REQUEST", 400, "이어 갈 수 없는 요청입니다.")
    try:
        state = agentstate.verify(body.agent_token, key, room_sn, time.time())
    except agentstate.AgentStateError as error:
        logger.info("에이전트 토큰 거부: %s room=%d", error.reason, room_sn)
        raise AppError("INVALID_REQUEST", 400, "이어 갈 수 없는 요청입니다.") from None
    carry = agent_carry(state, body.results)
    question = next(
        (m for m in room.messages if m.msg_seq == state.q and m.role_cd == ROLE_USER), None
    )
    if question is None:
        raise AppError("INVALID_REQUEST", 400, "이어 갈 메시지가 없습니다.")
    return Turn(
        room_sn,
        _rule_question(question),
        _context_messages(room.messages),
        room.pet_sn,
        summary=getattr(room, "smry_cn", None),
        summary_end=getattr(room, "smry_end_msg_seq", None),
        agent=carry,
    )


def _notice(judged: Judged) -> Callable[[], bool]:
    # FN-AIM-002-03 : READ 답변은 스트림이 끝난 뒤 고지 READ가 하나라도 성공했는지로 판정
    # 일정/케어 항목/일지 등 기록만 읽어 주는 READ는 고지 없음
    def decide() -> bool:
        if not judged.notice:
            return False
        return judged.notice_reads is None or bool(judged.notice_reads)

    return decide


def _is_first_answer(turn: Turn) -> bool:
    # 의도 종류는 메시지에 없음 : 방의 첫 AI 메시지일 때만 (한 방에 1회)
    return not any(m.role_cd == ROLE_AI for m in turn.messages)


async def _retitle(
    repo: ConversationRepository, titles: TitleGenerator, turn: Turn, answer: str
) -> None:
    # 첫 SEARCH 답변 뒤 질문/답변 요약으로 제목 1회 교체
    # done 뒤 실행 : 실패해도 이미 보낸 답변 유지, 제목은 그대로 (error 이벤트 없음)
    try:
        summary = await titles.summarize(turn.question.cnvrs_cn, answer)
        title = _cut_title(summary)
        if title:
            await repo.update_title(turn.room_sn, title)
    except Exception as error:
        logger.warning("대화 제목 교체 실패: room=%d (%s)", turn.room_sn, type(error).__name__)


async def _save(
    repo: ConversationRepository,
    room_sn: int,
    text: str,
    complete: bool,
    cards: Sequence[ActionCard] = (),
) -> ConversationMessage | None:
    # 저장 실패해도 이미 보낸 답변 유지
    # FN-AIM-012-16 : 결과 없는 카드는 저장 글 끝 숨은 줄, 응답 글에서는 뗌
    saved_text = with_card_line(text, cards) if complete else text
    try:
        saved = await repo.add_message(room_sn, ROLE_AI, saved_text, cmptn_yn=complete)
    except (AppError, BackendError) as error:
        logger.warning(
            "AI 답변 저장 실패: %d자 cmptnYn=%s (%s)", len(text), complete, type(error).__name__
        )
        return None
    # 테스트 가짜 저장소는 None을 돌려줄 수 있음
    return _shown(saved) if saved is not None else None


@dataclass(frozen=True)
class RegisterDeps:
    contexts: RegisterContextRepository
    extractor: RegisterExtractor
    today: date


# 카드 종류별로 남기는 칸
_SCHEDULE_FIELDS = (
    "schdl_knd_cd",
    "schdl_ymd",
    "schdl_tm",
    "ckup_type_cd",
    "hsptl_nm",
    "schdl_nm",
    "memo_cn",
)
_CARE_FIELDS = ("care_artcl_nm", "care_zone_cd", "care_cycle_cd", "cycle_days", "last_cmptn_ymd")
_DRAFT_FIELDS = _SCHEDULE_FIELDS + _CARE_FIELDS
# FN-AIM-012-08 : 같은 이름 케어 항목 안내
DUPLICATE_NOTICE = "{pet}에게 '{name}' 항목이 이미 있어요. 그래도 새로 등록할까요?"
# FN-AIM-012-11 : 고정 문구
CANCELED_MESSAGE = "취소됨 — 등록하지 않았어요."
_CYCLE_LABELS = {
    rules.CYCLE_1W: "1주마다",
    rules.CYCLE_2W: "2주마다",
    rules.CYCLE_MONTH: "한달마다",
    rules.CYCLE_YEAR: "1년마다",
}


def _missing(values: dict) -> list[str]:
    # FN-AIM-012-05 : 필수 칸. 병원 = 검진유형/병원명, 그 외 = 일정명(FN-AIM-012-12와 같은 기준)
    if values.get("care_zone_cd"):
        required = ["care_artcl_nm"]
        if values["care_zone_cd"] == rules.ZONE_PERIODIC:
            required.append("care_cycle_cd")
            if values.get("care_cycle_cd") == rules.CYCLE_CUSTOM:
                required.append("cycle_days")
    else:
        required = ["schdl_knd_cd", "schdl_ymd"]
        if values.get("schdl_knd_cd") == rules.SCHEDULE_HOSPITAL:
            required += ["ckup_type_cd", "hsptl_nm"]
        elif values.get("schdl_knd_cd"):
            required.append("schdl_nm")
    return [name for name in required if not values.get(name)]


def _draft_values(draft: RegisterDraft) -> dict:
    return draft.model_dump(include=set(_DRAFT_FIELDS), exclude_none=True)


def _answer_fill(text: str, draft: RegisterDraft, pet_names: list[str]) -> dict:
    # 되물음에 답만 한 경우("발톱 깎기", "산책", "기타") : 물었던 이름 칸에 이 답 채움
    missing = _missing(_draft_values(draft))
    answer = rules.care_item_name(text, 0, pet_names)
    if not answer:
        return {}
    if "care_artcl_nm" in missing:
        return {"care_artcl_nm": answer}
    if "schdl_knd_cd" in missing and answer.startswith("기타"):
        return {"schdl_knd_cd": rules.SCHEDULE_ETC}
    if "schdl_nm" in missing:
        return {"schdl_nm": answer}
    return {}


# FN-AIM-012-04 : 같은 이름 반려동물을 좁히는 종 말. "개"는 "두 개"/"개월"과 겹쳐 쓰지 않음
SPECIES_WORDS = {"강아지": ("강아지", "댕댕이", "멍멍이"), "고양이": ("고양이", "냥이")}


def named_pets(pets: list[PetInfo], text: str) -> list[PetInfo]:
    """문장 속 이름에 걸린 반려동물, 같은 이름이 여럿이면 문장의 품종 이름 > 종 말로 좁힘
    다른 이름끼리 여럿("초코랑 까미")은 좁히지 않음
    """
    compact = re.sub(r"\s+", "", text)
    named = [pet for pet in pets if pet.pet_nm in compact]
    if len(named) < 2 or len({pet.pet_nm for pet in named}) > 1:
        return named
    by_vrty = [p for p in named if p.vrty_nm and re.sub(r"\s+", "", p.vrty_nm) in compact]
    named = by_vrty or named
    said = {se for se, words in SPECIES_WORDS.items() if any(word in compact for word in words)}
    by_se = [pet for pet in named if pet.pet_se_nm in said]
    return by_se or named


def pet_choices(pets: list[PetInfo], named: list[PetInfo]) -> list[PetChoice]:
    # 못 정했을 때 칩 : 이름이 여러 마리에 걸렸으면 그 아이들만, 아니면 양육 반려동물 전부
    shown = named if len(named) > 1 else pets
    return [
        PetChoice(pet_sn=p.pet_sn, pet_nm=p.pet_nm, pet_se_nm=p.pet_se_nm, vrty_nm=p.vrty_nm)
        for p in shown
    ]


def _pick_pet(
    pets: list[PetInfo], named: list[PetInfo], draft_pet: int | None, room_pet: int | None
) -> PetInfo | None:
    # FN-AIM-012-04 : 반려동물은 항상 서버 규칙으로 결정, None이면 이름 칩으로 되물음
    if len(named) == 1:
        return named[0]
    if named:
        # 같은 이름 여럿 : 그 안에 직전 카드 반려동물 > 펫 태그가 있으면 그 아이
        # 다른 이름끼리 여럿("초코랑 까미")은 두 마리를 말한 것이라 정하지 않음
        if len({pet.pet_nm for pet in named}) > 1:
            return None
        same = {pet.pet_sn: pet for pet in named}
        return same.get(draft_pet) or same.get(room_pet)
    by_sn = {pet.pet_sn: pet for pet in pets}
    if draft_pet in by_sn:
        return by_sn[draft_pet]
    if len(pets) == 1:
        return pets[0]
    return by_sn.get(room_pet)


async def build_card(
    text: str,
    room_pet: int | None,
    draft: RegisterDraft | None,
    deps: RegisterDeps,
    ai_values: dict | None = None,
    tool: str | None = None,
) -> RegisterCard | None:
    # FN-AIM-012-02 : 초안이 있는데 이 메시지에서 뽑힌 칸이 없으면 None(일반 판정으로)
    pets = await deps.contexts.get_pets()
    names = [pet.pet_nm for pet in pets]
    named = named_pets(pets, text)
    parsed = rules.parse_register(text, deps.today, names).values()
    if draft is None:
        values = parsed
    else:
        found = parsed or _answer_fill(text, draft, names)
        if not found and not named:
            return None
        values = _draft_values(draft) | found
    if _missing(values) and ai_values is not None:
        # 도구 흐름 : 도구 인자가 AI 보충 값(추출기 미호출)
        for name, value in ai_values.items():
            values.setdefault(name, value)
    elif _missing(values):
        # FN-AIM-012-03 : 빈 칸만 AI 보충, 반려동물 목록 제외
        try:
            raw = await deps.extractor.extract(text, deps.today)
        except Exception:
            logger.exception("등록 칸 추출 실패")
            raw = {}
        for name, value in rules.clean_ai_fields(raw).values().items():
            values.setdefault(name, value)
    if values.get("schdl_knd_cd") == rules.SCHEDULE_HOSPITAL:
        values.pop("schdl_nm", None)
    care = tool == tools.DRAFT_CARE_ITEM or bool(values.get("care_zone_cd"))
    keep = _CARE_FIELDS if care else _SCHEDULE_FIELDS
    values = {name: value for name, value in values.items() if name in keep}
    pet = _pick_pet(pets, named, draft.pet_sn if draft else None, room_pet)
    empty = tools.register_missing(tool, values)
    missing = (["pet_sn"] if pet is None else []) + (_missing(values) if empty is None else empty)
    card = RegisterCard(
        card_type=CardType.ASK if missing else CardType.CARE_ITEM if care else CardType.SCHEDULE,
        pet_sn=pet.pet_sn if pet else None,
        pet_nm=pet.pet_nm if pet else None,
        pet_choices=[] if pet else pet_choices(pets, named),
        missing=[to_camel(name) for name in missing],
        **values,
    )
    if care:
        last = card.last_cmptn_ymd or deps.today
        card.nxtm_prnmnt_ymd = rules.next_due(
            card.care_zone_cd, card.care_cycle_cd, card.cycle_days, last
        )
        if pet is not None and _same_name(card.care_artcl_nm, pet.care_artcl_nms):
            card.duplicate_name = True
            card.notice = DUPLICATE_NOTICE.format(pet=pet.pet_nm, name=card.care_artcl_nm)
    return card


def _same_name(name: str | None, existing: tuple[str, ...]) -> bool:
    # 띄어쓰기만 다른 이름도 같은 이름으로 봄 ("발톱깎기" = "발톱 깎기")
    if not name:
        return False
    return re.sub(r"\s+", "", name) in {re.sub(r"\s+", "", n) for n in existing}


def ask_message(card: RegisterCard) -> str:
    # FN-AIM-012-05 : 빈 칸만 물음
    missing = set(card.missing)
    parts = []
    if "petSn" in missing:
        target = "케어 항목" if card.care_zone_cd else "일정"
        parts.append(f"어느 아이의 {target}인가요? 아래에서 골라 주세요.")
    if "careArtclNm" in missing:
        parts.append("어떤 케어 항목인가요?")
    if "careZoneCd" in missing:
        parts.append("매일 하나요, 주기마다 하나요?")
    if missing & {"careCycleCd", "cycleDays"}:
        parts.append("얼마나 자주 하나요? (예: 매주, 2주마다, 한달마다)")
    if "schdlKndCd" in missing:
        parts.append("어떤 일정인가요? (병원 / 미용·목욕 / 케어·투약 / 기타)")
    if "schdlYmd" in missing:
        parts.append("날짜는 언제인가요?")
    if {"hsptlNm", "ckupTypeCd"} <= missing:
        parts.append("어느 병원인가요? 검진 종류도 알려 주세요. (예: 정기검진, 예방접종)")
    elif "hsptlNm" in missing:
        parts.append("어느 병원인가요?")
    elif "ckupTypeCd" in missing:
        parts.append("검진 종류를 알려 주세요. (예: 정기검진, 예방접종)")
    if "schdlNm" in missing:
        parts.append("일정 이름을 알려 주세요.")
    return " ".join(parts)


async def _register_reply(
    repo: ConversationRepository,
    room_sn: int,
    card: RegisterCard,
    emit: Callable[[Event | None], None],
) -> None:
    # FN-AIM-012-05, FN-AIM-012-06, FN-AIM-012-07 : 되물음은 저장, 미리보기 카드는 미저장
    # 결과만 텍스트 요약으로 저장
    message = None
    if card.card_type is CardType.ASK:
        message = await _save(repo, room_sn, ask_message(card), True)
    emit(("done", AnswerDone(message=message, card=card)))


def _md(day: date) -> str:
    return f"{day:%m-%d}({rules.WEEKDAYS[day.weekday()]})"


def result_message(request: RegisterResultRequest) -> str:
    # FN-AIM-012-16 : 카드 결과를 담은 텍스트 요약, 다시 열면 버튼 없이 이 글만 표시
    card = request.card
    if card.card_type is CardType.ASK or not card.pet_nm or _missing(_draft_values(card)):
        raise AppError("INVALID_REQUEST", 400, "등록 카드의 칸이 비어 있습니다.")
    if request.result is RegisterResult.CANCELED:
        return CANCELED_MESSAGE
    if card.card_type is CardType.SCHEDULE:
        hospital = card.schdl_knd_cd == rules.SCHEDULE_HOSPITAL
        label = rules.code_name(card.ckup_type_cd) if hospital else card.schdl_nm
        when = _md(card.schdl_ymd) + (f" {card.schdl_tm}" if card.schdl_tm else "")
        return f"✔ 등록됨 — {card.pet_nm} {label} · {when}"
    if card.care_zone_cd == rules.ZONE_DAILY:
        cycle = "매일"
    else:
        cycle = _CYCLE_LABELS.get(card.care_cycle_cd) or f"{card.cycle_days}일마다"
    text = f"✔ 등록됨 — {card.pet_nm} {card.care_artcl_nm} · {cycle}"
    if card.nxtm_prnmnt_ymd:
        text += f" · 다음 예정일 {_md(card.nxtm_prnmnt_ymd)}"
    return text


async def save_register_result(
    repo: ConversationRepository, room_sn: int, request: RegisterResultRequest
) -> ConversationMessage:
    # FN-AIM-012-11, FN-AIM-012-16 : 등록(React → Java)과 취소의 결과를 AI 메시지로 저장
    return await repo.add_message(room_sn, ROLE_AI, result_message(request))


RECEIPT_PREFIX = "영수증 분석 — "
RECEIPT_MESSAGES = {
    ReceiptResult.FAILED: "영수증을 읽지 못했어요",
    ReceiptResult.ERROR: "일시적인 오류로 분석하지 못했어요",
    ReceiptResult.CANCELED: "취소했어요",
}


# 인식 실패 영수증 번호 숨은 줄 : 저장 글 끝에 붙여 LLM 맥락에만 남기고
# 회원에게 주는 곳(방 조회/receipt-result/receipt-card 응답)에서는 뗌
RECEIPT_NUMBER_KEY = "recptSn"
_RECEIPT_NUMBER = re.compile(r"^\(영수증 번호 (\d+)\)$", re.M)
_RECEIPT_NUMBER_STRIP = re.compile(r"\n*^\(영수증 번호 \d+\)$", re.M)


def with_receipt_number(text: str, result: ReceiptResult, recpt_sn: int | None) -> str:
    # 추출 0건(FAILED)이고 번호가 있을 때만 사용
    if result is not ReceiptResult.FAILED or recpt_sn is None:
        return text
    # 회원에게 보이지 않는 줄이라 문구 상수(turnlog 표)로 두지 않음
    return f"{text}\n\n(영수증 번호 {recpt_sn})"


def hide_receipt_number(text: str) -> str:
    return _RECEIPT_NUMBER_STRIP.sub("", text)


# FN-AIM-012-16 : 결과 없는 카드 숨은 줄
# - 카드를 준 AI 메시지 끝 "<!--cards:[…]-->", 결과 메시지 끝 "<!--card-done:<msgSn>#<순번>-->"
# - call/params/rules는 되살릴 때 지금 도구 목록으로 다시 만듦
_CARDS_LINE = re.compile(r"\n*^<!--cards:(.*)-->$", re.M)
_CARD_DONE_LINE = re.compile(r"\n*^<!--card-done:(\d+)#(\d+)-->$", re.M)
# Java AI 메시지 cnvrsCn 상한(ConversationMessageCreateRequest)
SAVED_TEXT_MAX = 10_000
_CARD_KEEP = {"tool", "values", "missing", "pet_choices", "pet_nm", "notice", "target_text"}


def _one(card: ActionCard | None) -> list[ActionCard]:
    return [card] if card is not None else []


def with_card_line(text: str, cards: Sequence[ActionCard]) -> str:
    if not cards:
        return text
    items = [
        card.model_dump(mode="json", by_alias=True, include=_CARD_KEEP, exclude_defaults=True)
        for card in cards
    ]
    line = "<!--cards:" + json.dumps(items, ensure_ascii=False, separators=(",", ":")) + "-->"
    joined = f"{text}\n\n{line}"
    if len(joined) > SAVED_TEXT_MAX:
        # 상한을 넘으면 그 카드는 되살리지 않음(요약 글만)
        logger.warning("처리 전 카드 숨은 줄 생략: %d자 카드 %d장", len(joined), len(cards))
        return text
    return joined


def hide_card_lines(text: str) -> str:
    return _CARD_DONE_LINE.sub("", _CARDS_LINE.sub("", text))


def _context_messages(messages: list[ConversationMessage]) -> list[ConversationMessage]:
    # LLM 맥락/턴 로그용 : 카드 숨은 줄만 뗌(영수증 번호 줄은 맥락에 남김)
    return [
        m
        if (text := hide_card_lines(m.cnvrs_cn)) == m.cnvrs_cn
        else m.model_copy(update={"cnvrs_cn": text})
        for m in messages
    ]


@dataclass(frozen=True)
class _LatestCards:
    msg_sn: int
    items: list[dict]
    done: set[int]


def _latest_cards(messages: Sequence[ConversationMessage]) -> _LatestCards | None:
    """가장 최근 카드 메시지와 그 뒤 결과 표시 : 그 사이에 카드 없는 AI 답이 있으면 None"""
    done: set[tuple[int, int]] = set()
    for message in reversed(messages):
        if message.role_cd != ROLE_AI:
            continue
        marks = _CARD_DONE_LINE.findall(message.cnvrs_cn)
        if marks:
            done.update((int(sn), int(no)) for sn, no in marks)
            continue
        found = _CARDS_LINE.search(message.cnvrs_cn)
        if found is None:
            return None
        try:
            items = json.loads(found.group(1))
        except ValueError:
            items = None
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            logger.warning("처리 전 카드 숨은 줄 깨짐: msg=%d", message.ai_cnvrs_msg_sn)
            return None
        sn = message.ai_cnvrs_msg_sn
        return _LatestCards(sn, items, {no for msg, no in done if msg == sn})
    return None


def _restored_card(item: dict) -> ActionCard | None:
    entry = tools.card_entry(item.get("tool"))
    if entry is None:
        return None
    try:
        return ActionCard.model_validate(
            item
            | {
                "tool": entry.name,
                "domain": entry.domain,
                "label": entry.label,
                "call": entry.call.model_dump(exclude_none=True),
                "params": catalog.card_params(entry),
                "rules": catalog.card_rules(entry),
            }
        )
    except ValidationError:
        logger.warning("처리 전 카드 되살리기 실패: %s", entry.name)
        return None


def pending_actions(messages: Sequence[ConversationMessage]) -> PendingActions | None:
    latest = _latest_cards(messages)
    if latest is None:
        return None
    cards = [
        card
        for no, item in enumerate(latest.items)
        if no not in latest.done and (card := _restored_card(item)) is not None
    ]
    return PendingActions(ai_cnvrs_msg_sn=latest.msg_sn, actions=cards) if cards else None


def with_card_done(
    text: str, messages: Sequence[ConversationMessage], request: ActionResultRequest
) -> str:
    """결과 난 카드 표시 : 같은 도구에 저장된 input이 결과 input에 모두 같게 든 첫 결과 없는 카드
    - 그런 카드가 없으면 같은 도구의 첫 결과 없는 카드(꺼진 조건부 칸은 결과에서 빠짐)
    """
    latest = _latest_cards(messages)
    if latest is None:
        return text
    same = [
        no
        for no, item in enumerate(latest.items)
        if no not in latest.done and item.get("tool") == request.tool
    ]
    exact = [
        no
        for no in same
        if all(
            request.values.get(name) == value
            for name, value in (latest.items[no].get("input") or {}).items()
            if value is not None
        )
    ]
    picked = (exact or same or [None])[0]
    if picked is None:
        return text
    return f"{text}\n\n<!--card-done:{latest.msg_sn}#{picked}-->"


def _shown(message: ConversationMessage) -> ConversationMessage:
    text = hide_receipt_number(hide_card_lines(message.cnvrs_cn))
    return message if text == message.cnvrs_cn else message.model_copy(update={"cnvrs_cn": text})


def receipt_numbers_before(turn: "Turn", turns: int) -> set[int]:
    """이력(build_context와 같은 범위, 요약 앞은 뺌)의 AI 메시지 숨은 줄 영수증 번호"""
    context = build_context(turn.messages, turn.question.msg_seq, turns, None, turn.summary_end)
    return {
        int(match.group(1))
        for message in context
        if message["role"] == "assistant"
        for match in _RECEIPT_NUMBER.finditer(str(message["content"]))
    }


def receipt_result_message(request: ReceiptResultRequest) -> str:
    # FN-AIM-013-09 : 결과 요약 한 줄, 다시 열면 버튼 없이 이 글만 표시
    if request.result is not ReceiptResult.RECOGNIZED:
        return RECEIPT_PREFIX + RECEIPT_MESSAGES[request.result]
    parts = []
    if request.hsptl_nm:
        parts.append(request.hsptl_nm)
    if request.ckup_ymd:
        parts.append(f"{request.ckup_ymd.month}월 {request.ckup_ymd.day}일")
    if request.recpt_amt is not None:
        parts.append(f"{request.recpt_amt:,}원")
    return RECEIPT_PREFIX + (", ".join(parts) or "결과를 확인해 주세요")


async def save_receipt_result(
    repo: ConversationRepository, room_sn: int, request: ReceiptResultRequest
) -> list[ConversationMessage]:
    # FN-AIM-013-02 : 함께 보낸 텍스트는 의도 판정 없이 사용자 메시지로 저장 (분석에는 미사용)
    saved = []
    if request.cnvrs_cn is not None:
        saved.append(await repo.add_message(room_sn, ROLE_USER, request.cnvrs_cn))
    text = with_receipt_number(receipt_result_message(request), request.result, request.recpt_sn)
    saved.append(await repo.add_message(room_sn, ROLE_AI, text))
    return [_shown(message) for message in saved]


# 대화창 영수증 저장 카드
# React가 /ai/receipts 결과(recptSn/ocr)를 보내면 요약 글 저장 + 영수증 저장 확인 카드(ACTION)
# 카드 값은 본창 영수증 확인 모달과 같은 규칙 (프론트 receiptUtils.js)
RECEIPT_TOOL = "draft_receipt_save"
RECEIPT_ROWS = "pets"
RECEIPT_CONTENT_MAX = 500
RECEIPT_HOSPITAL_MAX = 50
RECEIPT_PLACE_MAX = 80
RECEIPT_DRUG_NAME_MAX = 40
# 처방 상태(Java HLTG06, 패턴 HLTC001[01]) : 프론트 checkupTypes.js DOSING/DOSE_ENDED와 같음
DRUG_DOSING = "HLTC0010"
DRUG_ENDED = "HLTC0011"
_PER_DAY = re.compile(r"(\d+)\s*회")
RECEIPT_NEEDS_FORM = "반려동물별로 나눌 줄이 있어 영수증 확인 화면에서 저장해 주세요."
RECEIPT_NO_TOOL = "영수증 확인 화면에서 저장할 수 있어요."
RECEIPT_DRUGS_SKIPPED = "처방약 {count}건은 건강 일지에서 직접 입력해 주세요."
RECEIPT_DUPLICATE = (
    "{pet}: 가계부에 같은 지출이 있어 가계부 기록은 빼 두었어요. 가계부에도 적으려면 말해 주세요."
)
RECEIPT_NEARBY = "{pet}: {day} {hospital} 병원 일정에 연결해요. 연결하지 않으려면 말해 주세요."
RECEIPT_CHECK_FAILED = "가계부 중복·가까운 일정은 확인하지 못했어요."


@dataclass
class _ReceiptRow:
    pet: PetInfo
    contents: list[str]
    amount: int | None
    drugs: list[dict]


def _compact_name(name: str) -> str:
    return re.sub(r"\s", "", name)


def _join_content(names: Sequence[str]) -> str:
    # 진료 품목명을 ", "로, 500자를 넘으면 잘라 "…" (receiptUtils joinContent)
    text = ", ".join(name for name in names if name)
    if len(text) > RECEIPT_CONTENT_MAX:
        return text[: RECEIPT_CONTENT_MAX - 1] + "…"
    return text


def split_discount(subtotals: Sequence[int | None], discount: int) -> list[int | None]:
    """하단 할인을 소계 비율로 나눠 뺌 : 원 단위 버림, 남는 금액은 마지막 줄
    소계가 None(인식 못 함)인 줄의 금액은 None (receiptUtils splitDiscount)
    """
    values = [subtotal or 0 for subtotal in subtotals]
    total = sum(values)
    discounts = [0] * len(values)
    if discount > 0 and total > 0 and values:
        discounts = [discount * value // total for value in values]
        discounts[-1] += discount - sum(discounts)
    return [
        None if subtotal is None else subtotal - cut
        for subtotal, cut in zip(subtotals, discounts, strict=True)
    ]


def _drug_row(drug: ReceiptOcrDrug, ckup_ymd: date | None, today: date) -> dict | None:
    # 칸을 다 채울 수 있는 약만 : 시작일 = 검진일, 종료일 = 검진일 + 일수 − 1, 용법의 "N회"
    name = (drug.mdcn_nm or "").strip()
    per_day = _PER_DAY.search(drug.mdcn_usage or "")
    days = drug.mdcn_days
    if not name or len(name) > RECEIPT_DRUG_NAME_MAX or ckup_ymd is None or not days or days < 1:
        return None
    if per_day is None or int(per_day.group(1)) < 1:
        return None
    end = ckup_ymd + timedelta(days=days - 1)
    return {
        "mdcnNm": name,
        "mdcnBgngYmd": ckup_ymd.isoformat(),
        "mdcnEndYmd": end.isoformat(),
        "dayMdcnNmtm": int(per_day.group(1)),
        "prscSttsCd": DRUG_ENDED if end < today else DRUG_DOSING,
    }


def receipt_rows(
    ocr: ReceiptOcr, pets: Sequence[PetInfo], pet_sn: int | None, today: date
) -> tuple[list[_ReceiptRow], int] | None:
    """인식 결과 -> 반려동물별 줄과 못 실은 약 수. 줄 배정이 필요하면 None(NEEDS_FORM)
    - 구역 없는 영수증 : pet_sn 한 줄에 전부, 하단 할인 + 구역 할인을 나눔
    - 구역 있는 영수증 : 구역 이름과 같은 반려동물(공백 무시), 같은 아이 여러 구역은 한 줄로"""
    sections = ocr.sections
    skipped = 0
    if all(section.section_nm is None for section in sections):
        pet = next((p for p in pets if p.pet_sn == pet_sn), None)
        if pet is None:
            return None
        amounts = [line.item_amt for section in sections for line in section.items] + [
            drug.mdcn_amt for section in sections for drug in section.drugs
        ]
        subtotal = sum(a or 0 for a in amounts) if amounts else None
        discount = (ocr.btm_dscnt_amt or 0) + sum(s.dscnt_amt or 0 for s in sections)
        drugs = [_drug_row(d, ocr.ckup_ymd, today) for s in sections for d in s.drugs]
        skipped = sum(d is None for d in drugs)
        names = [line.item_nm or "" for s in sections for line in s.items]
        row = _ReceiptRow(
            pet,
            [_join_content(names)],
            split_discount([subtotal], discount)[0],
            [d for d in drugs if d is not None],
        )
        return [row], skipped
    matched: list[PetInfo] = []
    for section in sections:
        name = _compact_name(section.section_nm or "")
        pet = next((p for p in pets if name and _compact_name(p.pet_nm) == name), None)
        if pet is None:
            return None
        matched.append(pet)
    subtotals = [
        None if s.sbttl_amt is None else s.sbttl_amt - (s.dscnt_amt or 0) for s in sections
    ]
    amounts = split_discount(subtotals, ocr.btm_dscnt_amt or 0)
    rows: dict[int, _ReceiptRow] = {}
    for pet, section, amount in zip(matched, sections, amounts, strict=True):
        drugs = [_drug_row(d, ocr.ckup_ymd, today) for d in section.drugs]
        skipped += sum(d is None for d in drugs)
        row = rows.setdefault(pet.pet_sn, _ReceiptRow(pet, [], None, []))
        row.contents.append(_join_content([line.item_nm or "" for line in section.items]))
        if amount is not None and amount >= 1:
            row.amount = (row.amount or 0) + amount
        row.drugs += [d for d in drugs if d is not None]
    return list(rows.values()), skipped


def _receipt_values(request: ReceiptCardRequest, rows: Sequence[_ReceiptRow]) -> dict:
    ocr = request.ocr
    assert ocr is not None
    values: dict = {"recptSn": request.recpt_sn}
    hospital = (ocr.hsptl_nm or "").strip()
    if hospital and len(hospital) <= RECEIPT_HOSPITAL_MAX:
        values["hsptlNm"] = hospital
        if len(hospital) <= RECEIPT_PLACE_MAX:
            values["expndPlcusNm"] = hospital
    if ocr.ckup_ymd is not None:
        values["ckupYmd"] = ocr.ckup_ymd.isoformat()
    lines = []
    for row in rows:
        line: dict = {catalog.PET_SN: row.pet.pet_sn}
        content = _join_content([text.strip() for text in row.contents])
        if content:
            line["ckupCn"] = content
        amount = row.amount if row.amount is not None and row.amount >= 1 else None
        if amount is not None:
            line["amt"] = amount
        line["expenseYn"] = amount is not None
        if row.drugs:
            line["drugs"] = row.drugs
        lines.append(line)
    values[RECEIPT_ROWS] = lines
    return values


async def _receipt_check(
    checker: ReceiptSaveChecker, recpt_sn: int, values: dict, rows: Sequence[_ReceiptRow]
) -> list[str]:
    """저장 전 확인(Java save-check) : 겹치는 지출 줄은 가계부 기록을 끄고, 가까운 일정은 연결
    - 실패하면 카드 그대로 두고 안내 한 줄"""
    lines = values[RECEIPT_ROWS]
    if "ckupYmd" not in values:
        return []
    body = {
        "ckupYmd": values["ckupYmd"],
        "pets": [
            {
                catalog.PET_SN: line[catalog.PET_SN],
                "amt": line.get("amt"),
                "expenseYn": line["expenseYn"],
            }
            for line in lines
        ],
    }
    try:
        data = await checker.check(recpt_sn, body)
    except (AppError, BackendError) as error:
        logger.info("영수증 저장 전 확인 실패: %s", type(error).__name__)
        return [RECEIPT_CHECK_FAILED]
    data = data if isinstance(data, dict) else {}
    names = {row.pet.pet_sn: row.pet.pet_nm for row in rows}
    notes: list[str] = []
    duplicated = {
        item.get(catalog.PET_SN)
        for item in data.get("duplicateExpenses") or []
        if isinstance(item, dict)
    }
    nearby = {
        item.get(catalog.PET_SN): item
        for item in data.get("nearbySchedules") or []
        if isinstance(item, dict) and item.get("schdlSn") is not None
    }
    for line in lines:
        pet_sn = line[catalog.PET_SN]
        pet = names.get(pet_sn, "")
        if pet_sn in duplicated and line["expenseYn"]:
            line["expenseYn"] = False
            notes.append(RECEIPT_DUPLICATE.format(pet=pet))
        schedule = nearby.get(pet_sn)
        if schedule is not None:
            line["schdlSn"] = schedule["schdlSn"]
            notes.append(
                RECEIPT_NEARBY.format(
                    pet=pet,
                    day=_schedule_day(schedule.get("schdlDt")),
                    hospital=schedule.get("hsptlNm") or "",
                ).replace("  ", " ")
            )
    return notes


def _schedule_day(value: object) -> str:
    try:
        day = datetime.fromisoformat(str(value))
    except ValueError:
        return ""
    return f"{day.month}월 {day.day}일"


def _receipt_line(line: dict, names: dict[int, str]) -> str:
    parts = [names.get(line[catalog.PET_SN], "")]
    if line.get("amt") is not None:
        parts.append(f"{line['amt']:,}원")
    if line.get("drugs"):
        parts.append(f"약 {len(line['drugs'])}건")
    return "- " + " · ".join(part for part in parts if part)


async def save_receipt_card(
    repo: ConversationRepository,
    contexts: RegisterContextRepository,
    checker: ReceiptSaveChecker,
    room_sn: int,
    request: ReceiptCardRequest,
    agent: ToolAgent | None = None,
) -> ReceiptCardResult:
    """영수증 분석 결과 요약 AI 메시지 + 영수증 저장 확인 카드(카드는 저장 글 숨은 줄)
    - 줄 배정이 필요하면(구역 이름 불일치/반려동물 없음) 카드 없이 NEEDS_FORM
    - 도구 목록에 없으면 NO_TOOL
    """
    ocr = request.ocr
    summary = receipt_result_message(
        ReceiptResultRequest(
            result=request.result,
            hsptl_nm=ocr.hsptl_nm if ocr else None,
            ckup_ymd=ocr.ckup_ymd if ocr else None,
            recpt_amt=ocr.recpt_amt if ocr else None,
        )
    )
    lines = [summary]
    card: ActionCard | None = None
    reason: ReceiptNoCardReason | None = None
    entry = tools.card_entry(RECEIPT_TOOL)
    if request.result is ReceiptResult.RECOGNIZED and ocr is not None:
        if entry is None:
            logger.info("영수증 저장 도구 없음: 카드 없이 안내")
            lines.append(RECEIPT_NO_TOOL)
            reason = ReceiptNoCardReason.NO_TOOL
        else:
            pets = await contexts.get_pets()
            built = receipt_rows(ocr, pets, request.pet_sn, rules.today_kst())
            if built is None:
                logger.info("영수증 저장 카드 없음: 줄 배정 필요")
                lines.append(RECEIPT_NEEDS_FORM)
                reason = ReceiptNoCardReason.NEEDS_FORM
            else:
                rows, skipped = built
                values = _receipt_values(request, rows)
                assert request.recpt_sn is not None
                notes = await _receipt_check(checker, request.recpt_sn, values, rows)
                card = action_card(entry, values, list(pets), [], None, None)
                names = {pet.pet_sn: pet.pet_nm for pet in pets}
                lines += [_receipt_line(line, names) for line in values[RECEIPT_ROWS]]
                if skipped:
                    lines.append(RECEIPT_DRUGS_SKIPPED.format(count=skipped))
                lines += notes
                lines += _missing_lines([card]) or [ACTION_ASK_CONFIRM]
                logger.info("영수증 저장 카드: %d줄 약 못 실음 %d", len(rows), skipped)
    text = await analysis_text(agent, lines[:1], lines[1:], card)
    text = with_card_line(with_receipt_number(text, request.result, request.recpt_sn), _one(card))
    saved: list[ConversationMessage] = []
    if request.cnvrs_cn is not None:
        saved.append(await repo.add_message(room_sn, ROLE_USER, request.cnvrs_cn))
    saved.append(await repo.add_message(room_sn, ROLE_AI, text))
    shown = [_shown(message) for message in saved]
    return ReceiptCardResult(messages=shown, action=card, no_card_reason=reason)


# 대화창 가계부 영수증 지출 등록 카드
# image-intent EXPENSE_RECEIPT -> /ai/receipts(가계부 AIMC0027) -> 요약 글 + 지출 등록 확인 카드
EXPENSE_TOOL = "draft_expense"
EXPENSE_PREFIX = "가계부 영수증 분석 — "
EXPENSE_NO_TOOL = "가계부에서 직접 등록할 수 있어요."
EXPENSE_DETAIL_MAX = 1000
EXPENSE_PLACE_MAX = 80
# 입력 방법 칸(MYPG06)과 영수증 인식 코드 이름
EXPENSE_METHOD = "expndInptMthCd"
EXPENSE_METHOD_OCR = "OCR"


def expense_result_message(request: ExpenseCardRequest) -> str:
    # 영수증 요약 한 줄과 같은 꼴 : 사용처, 결제일, 금액(없는 값은 뺌)
    if request.result is not ReceiptResult.RECOGNIZED:
        return EXPENSE_PREFIX + RECEIPT_MESSAGES[request.result]
    ocr = request.ocr
    assert ocr is not None
    parts = []
    place = ocr.expnd_plcus_nm or ocr.hsptl_nm
    if place:
        parts.append(place)
    if ocr.ckup_ymd:
        parts.append(f"{ocr.ckup_ymd.month}월 {ocr.ckup_ymd.day}일")
    if ocr.recpt_amt is not None:
        parts.append(f"{ocr.recpt_amt:,}원")
    return EXPENSE_PREFIX + (", ".join(parts) or "결과를 확인해 주세요")


def _expense_values(
    entry: "catalog.CatalogEntry", request: ExpenseCardRequest, pets: Sequence[PetInfo]
) -> dict:
    """인식 결과 -> draft_expense 카드 값 (Java 칸 이름). 못 채운 필수 칸은 카드 missing으로 표시"""
    ocr = request.ocr
    assert ocr is not None
    values: dict = {"recptSn": request.recpt_sn}
    if ocr.ckup_ymd is not None:
        values["expndYmd"] = ocr.ckup_ymd.isoformat()
    place = (ocr.expnd_plcus_nm or ocr.hsptl_nm or "").strip()
    if place and len(place) <= EXPENSE_PLACE_MAX:
        values["expndPlcusNm"] = place
    allowed = entry.codes.get("expnd_clsf_cd")
    if ocr.expnd_clsf_cd and (allowed is None or ocr.expnd_clsf_cd in allowed):
        values["expndClsfCd"] = ocr.expnd_clsf_cd
    names = [line.item_nm or "" for section in ocr.sections for line in section.items]
    names += [drug.mdcn_nm or "" for section in ocr.sections for drug in section.drugs]
    detail = ", ".join(name.strip() for name in names if name and name.strip())
    if len(detail) > EXPENSE_DETAIL_MAX:
        detail = detail[: EXPENSE_DETAIL_MAX - 1] + "…"
    if detail:
        values["dtlMttr"] = detail
    line: dict = {}
    # recptAmt는 이미 할인 뒤 최종 결제 금액 : 그대로
    if ocr.recpt_amt is not None and ocr.recpt_amt >= 1:
        line["expndAmt"] = ocr.recpt_amt
    if request.pet_sn is not None and any(p.pet_sn == request.pet_sn for p in pets):
        line[catalog.PET_SN] = request.pet_sn
    values["lines"] = [line]
    values = entry.fixed | values
    # 입력 방법 : 코드 목록에서 이름이 "OCR"인 코드, 없으면 도구의 고정 값 그대로
    ocr_code = _code_named(entry, EXPENSE_METHOD, EXPENSE_METHOD_OCR)
    if ocr_code is not None:
        values[EXPENSE_METHOD] = ocr_code
    return values


def _code_named(entry: "catalog.CatalogEntry", java: str, name: str) -> str | None:
    param = entry.params.get(java)
    codes = param.codes if param is not None else None
    return next((code.cd for code in codes or () if code.nm == name), None)


async def save_expense_card(
    repo: ConversationRepository,
    contexts: RegisterContextRepository,
    room_sn: int,
    request: ExpenseCardRequest,
    agent: ToolAgent | None = None,
) -> ExpenseCardResult:
    """가계부 영수증 분석 결과 요약 AI 메시지 + 지출 등록 확인 카드(카드는 저장 글 숨은 줄)
    - 인식 실패/오류/취소는 요약만, 도구 목록에 없으면 NO_TOOL
    """
    lines = [expense_result_message(request)]
    card: ActionCard | None = None
    reason: ExpenseNoCardReason | None = None
    if request.result is ReceiptResult.RECOGNIZED and request.ocr is not None:
        entry = tools.card_entry(EXPENSE_TOOL)
        if entry is None:
            logger.info("지출 등록 도구 없음: 카드 없이 안내")
            lines.append(EXPENSE_NO_TOOL)
            reason = ExpenseNoCardReason.NO_TOOL
        else:
            pets = await contexts.get_pets()
            values = _expense_values(entry, request, pets)
            card = action_card(entry, values, list(pets), [], None, None)
            lines += _missing_lines([card]) or [ACTION_ASK_CONFIRM]
            logger.info("지출 등록 카드: 빈 칸 %d", len(card.missing))
    text = await analysis_text(agent, lines[:1], lines[1:], card)
    saved: list[ConversationMessage] = []
    if request.cnvrs_cn is not None:
        saved.append(await repo.add_message(room_sn, ROLE_USER, request.cnvrs_cn))
    saved.append(await repo.add_message(room_sn, ROLE_AI, with_card_line(text, _one(card))))
    shown = [_shown(message) for message in saved]
    return ExpenseCardResult(messages=shown, action=card, no_card_reason=reason)


def _rejected(entry: "catalog.CatalogEntry", values: dict, card: dict) -> list[str]:
    # LLM 값이 Java 칸 규칙 밖이라 카드에서 비운 칸 : 되물음(배열/번호/날짜 hook 칸 제외)
    plain = {name: value for name, value in values.items() if name not in entry.hook_roles}
    found: list[str] = []
    for name, value in catalog.to_java(entry, plain).items():
        param = entry.params.get(name)
        skip = param is None or param.type == catalog.ARRAY or catalog.is_id(name)
        if skip or name == catalog.PET_SN:
            continue
        if value != "" and card.get(name) is None:
            found.append(name)
    return found


def action_card(
    entry: "catalog.CatalogEntry",
    values: dict,
    pets: list[PetInfo],
    named: list[PetInfo],
    draft_pet: int | None,
    room_pet: int | None,
    rejected: Sequence[str] = (),
    target_text: str | None = None,
) -> ActionCard:
    """확인 카드(2단계 쓰기) : Java 칸 그대로 + 검증한 input + 빈 필수 칸
    - target_text : 삭제 카드의 대상 글(READ 행 또는 돌려받은 카드). 삭제 카드가 아니면 버림"""
    values = dict(values)
    pet = None
    choices: list[PetChoice] = []
    if "line_pet" in entry.hooks and len(named) == 1:
        # 배열 첫 줄의 petSn(지출 등록) : 문장 속 이름이 하나면 그 번호, 아니면 그대로(비면 공용)
        for array in catalog.mapped_arrays(entry):
            rows = values.get(array) or [{}]
            values[array] = [rows[0] | {catalog.PET_SN: named[0].pet_sn}, *rows[1:]]
    if "pet" in entry.hooks:
        # FN-AIM-012-04 : 못 정하면 이름 칩
        pet = _pick_pet(pets, named, draft_pet, room_pet)
        if pet is not None:
            values[catalog.PET_SN] = pet.pet_sn
        else:
            choices = pet_choices(pets, named)
    elif "pet_optional" in entry.hooks:
        # 지출 조건 삭제 : 문장 속 이름이 하나면 그 아이, 아니면 모든 아이(돌려받은 카드 값 그대로)
        if len(named) == 1:
            pet = named[0]
            values[catalog.PET_SN] = pet.pet_sn
        elif draft_pet is not None:
            values[catalog.PET_SN] = draft_pet
            pet = next((p for p in pets if p.pet_sn == draft_pet), None)
    if is_delete(entry) and target_text is None and pet is not None and _pet_target(entry):
        # 반려동물 삭제 : 경로 번호가 petSn뿐이라 READ 행 대신 고른 아이 이름/종/품종
        target_text = " · ".join(p for p in (pet.pet_nm, pet.pet_se_nm, pet.vrty_nm) if p)
    notice = None
    name = values.get("careArtclNm")
    warn = "same_name_warning" in entry.hooks and pet is not None and isinstance(name, str)
    # FN-AIM-012-08 : 같은 반려동물에 같은 이름의 케어 항목이 있으면 안내
    if warn and _same_name(name, pet.care_artcl_nms):
        notice = DUPLICATE_NOTICE.format(pet=pet.pet_nm, name=name)
    same_name = pet is not None and values.get("petNm") == pet.pet_nm
    if entry.call.method.upper() == "PATCH" and same_name:
        # 수정 카드는 바꿀 칸만 : 지금 이름과 같은 새 이름은 뺌(요약 "탄이 … 수정 — 탄이" 막기)
        values.pop("petNm")
    missing = catalog.missing(entry, values)
    missing += [name for name in rejected if name not in missing]
    return ActionCard.model_validate(
        {
            "tool": entry.name,
            "domain": entry.domain,
            "label": entry.label,
            "call": entry.call.model_dump(exclude_none=True),
            "params": catalog.card_params(entry),
            "rules": catalog.card_rules(entry),
            "input": values,
            "missing": missing,
            "petChoices": choices,
            "petNm": pet.pet_nm if pet else None,
            "notice": notice,
            "targetText": target_text if is_delete(entry) else None,
        }
    )


# 반려동물 수정 카드의 목록 칸 : Java PATCH는 칸 전체를 바꿔 기존 항목이 지워진다
DRAFT_PET_UPDATE = "draft_pet_update"
PET_LIST_FIELDS = ("algyCn", "dssCn", "chrcCn")


async def merge_pet_lists(card: ActionCard, text: str, reader: ToolReader) -> ActionCard:
    """알레르기/질환/특징을 말했으면 지금 값(GET /api/pets/{petSn})을 읽어 더하기/빼기/바꾸기로 합침
    - 읽기 실패면 카드 그대로(말한 값만) : 로그만 남김
    """
    said = {name: card.values[name] for name in PET_LIST_FIELDS if card.values.get(name)}
    pet_sn = card.values.get(catalog.PET_SN)
    if card.tool != DRAFT_PET_UPDATE or not said or pet_sn is None:
        return card
    mode = rules.list_edit_mode(text)
    current: object = {}
    if mode != rules.LIST_REPLACE:
        try:
            current = await reader.read(f"/api/pets/{pet_sn}", {})
        except (AppError, BackendError) as error:
            logger.info("반려동물 목록 칸 합치기 읽기 실패: %s", type(error).__name__)
            return card
    now = current if isinstance(current, dict) else {}
    merged = {name: rules.merge_list(now.get(name), value, mode) for name, value in said.items()}
    return card.model_copy(update={"values": card.values | merged})


# 칸 전체를 보내는 PUT 카드 : 말하지 않은 칸은 지금 값(이 READ)으로 채움
CURRENT_VALUE_READS = {"draft_notification_settings": "get_notification_settings"}


async def fill_current_values(card: ActionCard, reader: ToolReader) -> ActionCard:
    """빈 칸을 지금 설정값으로 : 읽기 실패/도구 없음이면 카드 그대로(빈 칸은 되물음)"""
    entry = tools.card_entry(card.tool)
    read_name = CURRENT_VALUE_READS.get(card.tool)
    read = tools.read_entry(read_name) if read_name else None
    if entry is None or read is None:
        return card
    blank = [name for name in entry.params if card.values.get(name) is None]
    request = catalog.read_request(read, {}, None) if blank else None
    if request is None:
        return card
    try:
        current = await reader.read(*request)
    except (AppError, BackendError) as error:
        logger.info("지금 값 읽기 실패: %s %s", read.name, type(error).__name__)
        return card
    if not isinstance(current, dict):
        return card
    found = {name: current[name] for name in blank if current.get(name) is not None}
    wrong = set(catalog.invalid_input(entry, found))
    filled = {name: value for name, value in found.items() if name not in wrong}
    missing = [name for name in card.missing if name not in filled]
    return card.model_copy(update={"values": card.values | filled, "missing": missing})


async def _action_reply(
    text: str, turn: Turn, judged: Judged, register: RegisterDeps
) -> list[ActionCard]:
    # 카드는 저장 글 숨은 줄 : 결과는 action-result로 텍스트 요약 저장
    entry = tools.card_entry(judged.tool)
    if entry is None:
        raise AppError("INVALID_REQUEST", 400, "모르는 도구입니다.")
    first_pets = judged.first_pets if judged.more else judged.pet_names
    picked = [(entry, judged.action or {}, judged.rejected)]
    said_pets = [first_pets]
    for tool, values, rejected, pet_names in judged.more:
        more = tools.card_entry(tool)
        if more is not None:
            picked.append((more, values, rejected))
            said_pets.append(pet_names)
    priors = turn.priors()
    # 고치기(여러 명령) : 고른 도구가 모두 돌려받은 목록 안이면 나머지 카드는 그대로
    prior_tools = [draft.tool for draft in priors]
    keep = len(priors) > 1 and all(item.name in prior_tools for item, *_ in picked)
    used = [item for item, *_ in picked]
    if keep:
        used += [e for draft in priors if (e := tools.card_entry(draft.tool)) is not None]
    pets = await register.contexts.get_pets() if any(_uses_pets(e) for e in used) else []
    named = named_pets(pets, text)
    if keep:
        return _kept_cards(picked, judged, priors, pets, named, turn.pet_sn)
    # 두 마리 이상 이름 : 새 등록 카드를 이름마다 한 장씩. 넘치면 나누지 않음
    # 호출마다 그 pet_name의 아이만 : 반려동물마다 따로 부른 카드는 다시 나누지 않음
    owns = [_own_pets(named, names) for names in said_pets]
    groups = [_pet_groups(item, own) for (item, *_), own in zip(picked, owns, strict=True)]
    if sum(len(group) or 1 for group in groups) > ACTION_MAX_CARDS:
        groups = [[] for _ in picked]
    cards: list[ActionCard] = []
    for (item, values, rejected), group, own in zip(picked, groups, owns, strict=True):
        prior = next((draft for draft in priors if draft.tool == item.name), None)
        if prior is None:
            values = _carry_lesion(item, values, priors)
        draft_pet = prior.values.get(catalog.PET_SN) if prior is not None else None
        target = prior.target_text if prior is not None else None
        for pets_of in group or [own]:
            cards.append(
                action_card(item, values, pets, pets_of, draft_pet, turn.pet_sn, rejected, target)
            )
    if len(cards) > len(picked):
        logger.info("반려동물별 쓰기 카드 %d장", len(cards))
    return cards


# 분석 카드 뒤 이미 관찰 중인 항목에 더하기
# 돌려받은 관찰 항목 카드(lesion-card) -> 관찰 기록 카드 : LLM이 주지 않은 메모/관찰 일시를 옮김
OBSERVATION_CYCLE_TOOL = "draft_observation_cycle"
LESION_CARRY_FIELDS = ("memoCn", "obsrvDt")


def _carry_lesion(entry: "catalog.CatalogEntry", values: dict, priors: list[ActionDraft]) -> dict:
    if entry.name != OBSERVATION_CYCLE_TOOL:
        return values
    source = next((draft for draft in priors if draft.tool == OBSERVATION_TOOL), None)
    if source is None:
        return values
    carried = dict(values)
    for name in LESION_CARRY_FIELDS:
        value = source.values.get(name)
        if name in entry.params and carried.get(name) is None and value not in (None, ""):
            carried[name] = value
    return carried


def _own_pets(named: list[PetInfo], names: Sequence[str]) -> list[PetInfo]:
    """문장 속 이름에 걸린 아이 중 이 호출의 pet_name에 든 아이
    pet_name이 없거나 문장의 아이와 하나도 안 겹치면 문장의 아이 그대로
    """
    said = {re.sub(r"\s+", "", name) for name in names}
    own = [pet for pet in named if pet.pet_nm in said]
    return own or named


def _pet_groups(entry: "catalog.CatalogEntry", named: list[PetInfo]) -> list[list[PetInfo]]:
    # 문장 속 다른 이름이 둘 이상이면 이름별 반려동물 묶음(같은 이름 여럿은 한 묶음), 아니면 빈 목록
    # 반려동물 칸이 있는 새 등록 카드(POST)이고 번호 칸(…Sn, petSn 제외)이 없는 도구만 나눈다
    # 케어 완료 체크/관찰 기록처럼 번호가 그 아이의 기록을 가리키는 도구는 나누면 남의 번호가 됨
    if "pet" not in entry.hooks or entry.call.method.upper() != "POST":
        return []
    if any(catalog.is_id(name) for name in entry.params):
        return []
    by_name: dict[str, list[PetInfo]] = {}
    for pet in named:
        by_name.setdefault(pet.pet_nm, []).append(pet)
    return list(by_name.values()) if len(by_name) > 1 else []


def _kept_cards(
    picked: list[tuple["catalog.CatalogEntry", dict, tuple[str, ...]]],
    judged: Judged,
    priors: list[ActionDraft],
    pets: list[PetInfo],
    named: list[PetInfo],
    room_pet: int | None,
) -> list[ActionCard]:
    # 고치기(여러 명령) : 고른 도구의 카드만 바뀌고 나머지 카드는 그대로 목록으로 구성
    # 같은 도구 카드가 여럿이면(반려동물별) 이름이 나온 아이의 카드만, 없으면 모두
    per_prior = {no: (values, rejected) for no, values, rejected in judged.per_prior}
    named_sns = {pet.pet_sn for pet in named}
    targets = {no for no in per_prior if priors[no].values.get(catalog.PET_SN) in named_sns} or set(
        per_prior
    )
    built: dict[str, ActionCard] = {}
    merged: list[ActionCard] = []
    for no, draft in enumerate(priors):
        spec = next((item for item in picked if item[0].name == draft.tool), None)
        draft_pet = draft.values.get(catalog.PET_SN)
        if spec is None or (no in per_prior and no not in targets):
            found = _prior_card(draft, pets, room_pet)
        elif no in per_prior:
            values, rejected = per_prior[no]
            # 이름으로 고른 카드면 그 이름, 아니면 카드의 반려동물 그대로
            own = [pet for pet in named if pet.pet_sn == draft_pet] if named_sns else []
            found = action_card(
                spec[0], values, pets, own, draft_pet, room_pet, rejected, draft.target_text
            )
        else:
            if draft.tool not in built:
                entry, values, rejected = spec
                built[draft.tool] = action_card(
                    entry, values, pets, named, draft_pet, room_pet, rejected, draft.target_text
                )
            found = built[draft.tool]
        if found is not None:
            merged.append(found)
    return merged


def _prior_card(draft: ActionDraft, pets: list[PetInfo], room_pet: int | None) -> ActionCard | None:
    # 돌려받은 카드 input을 다시 검증한 카드(Java 규칙 밖 값/목록 밖 칸은 버림), 모르는 도구면 None
    entry = tools.card_entry(draft.tool)
    if entry is None:
        return None
    values = catalog.card_input(entry, {}, None, {}, draft.values)
    pet_sn = draft.values.get(catalog.PET_SN)
    return action_card(entry, values, pets, [], pet_sn, room_pet, (), draft.target_text)


def action_summary(card: ActionCard) -> str:
    """카드 input 요약 한 줄 : action-result 요약과 같은 글(번호/petSn/참거짓/파일 칸 빼고)"""
    entry = tools.card_entry(card.tool)
    label = card.label or card.tool
    if entry is None:
        return label
    values = {name: value for name, value in card.values.items() if value is not None}
    parts = _value_parts(entry, values)
    if card.target_text:
        # 삭제 카드 : 본문 칸이 없어 대상 글로 표시
        parts = [card.target_text, *parts]
    head = f"{card.pet_nm} " if card.pet_nm else ""
    return f"{head}{label}" + (f" — {' · '.join(parts)}" if parts else "")


def delete_target_text(
    entry: "catalog.CatalogEntry", values: dict, rows: "catalog.Rows"
) -> str | None:
    """삭제 카드의 대상 글 : 경로 번호(petSn 빼고)의 이 턴 READ 행에서 target_fields 칸
    - "칸:단위"는 값 뒤 단위, "번호칸>칸"은 그 번호의 다른 READ 행에서 칸을 읽음
    - 코드 칸은 이름(행의 …Nm 칸, 없으면 도구 목록 코드). 이름을 모르면 그 칸은 뺌
    - 일지 수치(rcdNvl)는 같은 행 항목 이름의 단위(체중 kg 등)
    """
    ids = [
        name
        for name, param in entry.params.items()
        if param.loc == "path" and catalog.is_id(name) and name != catalog.PET_SN
    ]
    if ids:
        row = rows.get((ids[0], values.get(ids[0])))
        return _target_row_text(entry, row, rows) if row is not None else None
    lists = [
        name for name, param in entry.params.items() if catalog.is_id_list(param) and param.required
    ]
    if lists:
        # 여러 건 삭제 : 번호마다 READ 행 글을 " / "로 이음
        key = catalog.id_list_key(lists[0])
        found = [rows.get((key, sn)) for sn in values.get(lists[0]) or []]
        texts = [_target_row_text(entry, row, rows) for row in found if row is not None]
        return " / ".join(text for text in texts if text) or None
    if _pet_target(entry):
        # 반려동물 삭제 : action_card가 고른 아이 이름으로 표시
        return None
    # 번호 없는 삭제(지출 조건 삭제) : 카드 값 요약 + 공용 + 지울 건수
    parts = _value_parts(entry, {k: v for k, v in values.items() if k != EXPECTED_COUNT})
    if values.get("common") is True:
        parts.append(COMMON_EXPENSE)
    if isinstance(values.get(EXPECTED_COUNT), int):
        parts.append(f"{values[EXPECTED_COUNT]:,}건")
    return " · ".join(parts) or None


# 지출 조건 삭제(delete_expenses_by_condition)의 지울 건수 칸/공용 지출 글
EXPECTED_COUNT = "expectedCnt"
COMMON_EXPENSE = "공용 지출"


def _pet_target(entry: "catalog.CatalogEntry") -> bool:
    # 경로 칸이 petSn 하나뿐인 도구(반려동물 삭제)
    path = [name for name, param in entry.params.items() if param.loc == "path"]
    return path == [catalog.PET_SN]


def _target_row_text(entry: "catalog.CatalogEntry", row: dict, rows: "catalog.Rows") -> str | None:
    parts: list[str] = []
    indicator = None
    for spec in entry.target_fields:
        field, _, unit = spec.partition(":")
        source: dict | None = row
        if ">" in field:
            sn_name, _, field = field.partition(">")
            source = rows.get((sn_name, row.get(sn_name)))
        if source is None:
            continue
        text = _row_value(source, field)
        if text is None:
            continue
        if field == "dailyRcdIdctCd":
            indicator = text
        if field == "rcdNvl" and indicator in VALUE_UNITS:
            unit = VALUE_UNITS[indicator]
        parts.append(f"{text}{unit}")
    return " · ".join(parts) or None


def _row_value(row: dict, field: str) -> str | None:
    # READ 행의 값 하나를 글로 : 날짜는 "11-24(월)", 일시는 시간까지(hrInptYn false면 날짜만)
    value = row.get(field)
    if value is None or value == "" or isinstance(value, bool):
        return None
    if field.endswith("Cd"):
        return row.get(f"{field}Nm") or _code_name(field, str(value))
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:g}"
    text = str(value)
    try:
        if "T" in text:
            moment = datetime.fromisoformat(text)
            if row.get(catalog.HR_INPUT) is False:
                return _md(moment.date())
            return f"{_md(moment.date())} {moment:%H:%M}"
        if len(text) == 10:
            return _md(date.fromisoformat(text))
    except ValueError:
        pass
    return text


def _code_name(field: str, value: str) -> str | None:
    # 도구 목록에서 같은 Java 칸 이름의 코드 값 이름(삭제 도구는 코드 칸이 없어 다른 도구에서 찾음)
    active = tools.active_catalog()
    for entry in active.entries.values() if active is not None else ():
        param = entry.params.get(field)
        if param is None or not param.codes:
            continue
        name = next((code.nm for code in param.codes if code.cd == value), None)
        if name is not None:
            return name
    return None


def _value_parts(entry: "catalog.CatalogEntry", values: dict) -> list[str]:
    # 카드/결과 요약의 값 글 : 번호/petSn/참거짓/파일/고정 칸 빼고, 수치(decimal)에는 단위
    clock = values.get(catalog.HR_INPUT) is not False
    unit = _value_unit(entry, values)
    parts: list[str] = []
    for name, param in entry.params.items():
        if name not in values or name in entry.fixed or not _summarized(name, param):
            continue
        text = _input_text(param, values[name], clock, _count_word(entry.name, name))
        if text and param.type == "decimal":
            text += unit or _param_unit(entry, name)
        if text:
            parts.append(text)
    return parts


def _value_unit(entry: "catalog.CatalogEntry", values: dict) -> str:
    # 같은 카드의 코드 칸 이름(체중/식사량 등) -> 수치 단위, 모르면 빈 글
    for name, param in entry.params.items():
        if param.type != "code" or values.get(name) is None:
            continue
        nm = next((code.nm for code in param.codes or () if code.cd == values[name]), None)
        if nm in VALUE_UNITS:
            return VALUE_UNITS[nm]
    return ""


_PARAM_UNIT = re.compile(r"(?<![A-Za-z])(kg|ml|cm)(?![A-Za-z])")


def _param_unit(entry: "catalog.CatalogEntry", java: str) -> str:
    # 코드 칸이 없는 수치 칸(등록 몸무게 petBdwg 등) : LLM 칸 설명의 단위("kg 숫자만")
    prompt = catalog.tool_prompts().get(entry.name)
    llm = next((name for name, to in entry.to_java_name.items() if to == java), None)
    if prompt is None or llm is None or llm not in prompt.params:
        return ""
    found = _PARAM_UNIT.search(prompt.params[llm].description)
    return found.group(1) if found else ""


def _photo_missing(card: ActionCard) -> bool:
    # 사진(file) 칸이 빈 카드 : React가 카드에 붙일 칸
    # 필수가 아닌 사진 칸도 카드에 바꿀 값이 그 칸뿐이면 빈 칸으로 셈(프로필 사진 profilePhoto는
    # required false라 missing에 안 듦). 되돌리기(profilePhotoReset)면 아님
    if any(m in card.params and card.params[m].type == catalog.FILE for m in card.missing):
        return True
    files = [name for name, param in card.params.items() if param.type == catalog.FILE]
    if not files or any(card.values.get(name) not in _EMPTY_VALUES for name in files):
        return False
    return all(
        card.values.get(name) in _EMPTY_VALUES
        for name, param in card.params.items()
        if param.loc == "body" and param.type != catalog.FILE
    )


# 카드에 고른 값이 없는 것으로 보는 값
_EMPTY_VALUES = (None, "", False, [], {})


def _photo_unattached(card: ActionCard, draft: ActionDraft) -> bool:
    # 돌려받은 카드의 빈 사진 칸에 사진이 안 붙었음을 프론트가 알려 줌
    # files가 없으면(옛 프론트) 모름 -> 거짓(지금처럼 실행 지시, 사진이 없으면 프론트가 기다림)
    if draft.files is None:
        return False
    if not _photo_missing(card):
        return False
    attached = set(draft.files)
    return any(
        param.type == catalog.FILE
        and card.values.get(name) in _EMPTY_VALUES
        and name not in attached
        for name, param in card.params.items()
    )


def _photo_attached(card: ActionCard, draft: ActionDraft) -> bool:
    # 빈 사진 칸이 모두 files에 들어 있음 : 실행 글에 사진 말을 하지 않음
    return draft.files is not None and _photo_missing(card) and not _photo_unattached(card, draft)


def _photo_lines(cards: list[ActionCard]) -> list[str]:
    if len(cards) == 1:
        return [ACTION_ASK_PHOTO] if _photo_missing(cards[0]) else []
    return [
        ACTION_ASK_PHOTO_NO.format(no=no)
        for no, item in enumerate(cards, start=1)
        if _photo_missing(item)
    ]


_SAID_DECIMAL = re.compile(r"\d+\.\d+")


def _rounded_lines(cards: list[ActionCard], said: str) -> list[str]:
    # 회원이 말한 수(4.567)가 Java 소수 자리(scale)보다 길어 카드 값(4.57)으로 반올림됐으면 알림
    numbers = [Decimal(n) for n in _SAID_DECIMAL.findall(said)]
    lines: list[str] = []
    for card in cards:
        entry = tools.card_entry(card.tool)
        if entry is None:
            continue
        unit = _value_unit(entry, card.values)
        for name, param in entry.params.items():
            value = card.values.get(name)
            scale = param.scale
            if param.type != "decimal" or scale is None or not isinstance(value, (int, float)):
                continue
            step = Decimal(1).scaleb(-scale)
            rounded = any(
                -n.as_tuple().exponent > scale
                and n.quantize(step, rounding=ROUND_HALF_UP) == Decimal(str(value))
                for n in numbers
            )
            if rounded and scale in DECIMAL_PLACES:
                shown = f"{value:g}{unit or _param_unit(entry, name)}"
                line = ACTION_ROUNDED.format(place=DECIMAL_PLACES[scale], value=shown)
                if line not in lines:
                    lines.append(line)
    return lines


def action_ask_message(card: ActionCard | list[ActionCard], said: str = "") -> str:
    """확인 카드 턴의 저장 글 : 요약 + 반올림/사진 안내 + 빈 칸 안내 또는 확인 말 안내
    - 카드가 둘 이상이면 번호 붙은 요약 줄, 빈 칸은 카드 번호로 (여러 명령)
    - said : 회원이 이 턴에 한 말(반올림 알림용)
    """
    cards = card if isinstance(card, list) else [card]
    summary = "\n".join(_summary_lines(cards))
    # "이렇게 할까요?" 첫 줄 없이 요약 줄부터 시작
    lines = [summary]
    lines += _rounded_lines(cards, said)
    photo = _photo_lines(cards)
    lines += photo
    missing = _missing_lines(cards)
    # 사진 칸이 빈 카드는 확인 말 없이 사진만(확인은 빈 칸 없을 때)
    lines.extend(missing or ([] if photo else [_confirm_line(cards)]))
    return "\n".join(lines)


def _summary_lines(cards: Sequence[ActionCard]) -> list[str]:
    # 카드 요약 줄 : 카드 하나면 요약, 여럿이면 번호 붙은 요약 줄 (여러 명령)
    if len(cards) == 1:
        return [action_summary(cards[0])]
    return [
        ACTION_ASK_LINE.format(no=no, summary=action_summary(item))
        for no, item in enumerate(cards, start=1)
    ]


def _confirm_line(cards: Sequence[ActionCard]) -> str:
    # 확인 말 안내 : 모두 삭제 카드면 고칠 칸이 없어 "삭제해 줘"만 안내
    if cards and all(is_delete(card) for card in cards):
        verb = _delete_verb(cards)
        return ACTION_ASK_DELETE_VERB.format(verb=verb) if verb else ACTION_ASK_DELETE
    return _worded(ACTION_ASK_CONFIRM, cards)


def _missing_lines(cards: list[ActionCard], numbered: bool = True) -> list[str]:
    # 빈 칸 되물음 줄 : 카드 하나면 지금 문구, 여럿이면 반려동물 이름(못 가르면 번호)으로 지칭
    # numbered : 글에 번호 요약 줄이 있음(없으면 번호를 쓰지 않음)
    if len(cards) == 1:
        if not _said_missing(cards[0]):
            return []
        names = _missing_names(cards[0])
        same = _same_pet_line(cards[0])
        if same is None:
            if not names:
                return [ACTION_ASK_MISSING_UNNAMED]
            return [ACTION_ASK_MISSING.format(names=_names_subject(names))]
        # 같은 이름이라 못 정함 : 어느 아이인지 먼저, 나머지 빈 칸은 이어서
        rest = [name for name in names if name != PET_LABEL]
        if not rest:
            return [same]
        return [same, ACTION_ASK_MISSING_REST.format(names=_names_subject(rest))]
    # 화면에 없는 번호 대신 반려동물 이름, 묻는 말은 끝에 한 번만 표시
    whos = _missing_whos(cards, numbered)
    lines: list[str] = []
    groups: dict[tuple[str, ...], list[str]] = {}
    for no, item in enumerate(cards, start=1):
        if not _said_missing(item):
            continue
        names = _missing_names(item)
        same = _same_pet_line(item)
        if same is None:
            if not names:
                lines.append(_unnamed_line(no, whos[no - 1], numbered))
                continue
            groups.setdefault(tuple(names), []).append(whos[no - 1])
            continue
        # 같은 이름이라 못 정함 : 카드 하나일 때처럼 어느 아이인지 먼저
        # 번호 요약 줄이 없는 글(앞 카드 되살린 턴)은 번호 대신 카드 이름, 그것도 없으면 붙이지 않음
        who = whos[no - 1]
        if numbered:
            lines.append(ACTION_ASK_SAME_PET_NO.format(no=no, line=same))
        else:
            lines.append(ACTION_ASK_SAME_PET_WHO.format(who=who, line=same) if who else same)
        rest = [name for name in names if name != PET_LABEL]
        if rest:
            lines.append(_rest_line(no, who, numbered, rest))
    # "탄이, 까미의 체중" : 빈 칸 이름이 같은 카드는 한 덩이로 묶음
    parts = [
        f"{', '.join(dict.fromkeys(who for who in owners if who))}의 {', '.join(names)}"
        if any(owners)
        else ", ".join(names)
        for names, owners in groups.items()
    ]
    if parts:
        lines.append(ACTION_ASK_MISSING.format(names=_names_subject(parts)))
    return lines


def _unnamed_line(no: int, who: str, numbered: bool) -> str:
    # 표시 이름 없는 빈 칸 : 번호 요약 줄이 있으면 번호, 없으면 카드 이름(없으면 번호 없는 글)
    if numbered:
        return ACTION_ASK_MISSING_UNNAMED_NO.format(no=no)
    if who:
        return ACTION_ASK_MISSING_UNNAMED_WHO.format(who=who)
    return ACTION_ASK_MISSING_UNNAMED


def _rest_line(no: int, who: str, numbered: bool, rest: list[str]) -> str:
    # 같은 이름 반려동물 줄 뒤 남은 빈 칸 : 번호 요약 줄이 없으면 번호 대신 카드 이름
    names = _names_subject(rest)
    if numbered:
        return ACTION_ASK_MISSING_REST_NO.format(no=no, names=names)
    if who:
        return ACTION_ASK_MISSING_REST_WHO.format(who=who, names=names)
    return ACTION_ASK_MISSING_REST.format(names=names)


def _missing_whos(cards: list[ActionCard], numbered: bool) -> list[str]:
    """빈 칸 되물음에서 카드를 가리키는 말 : 반려동물 이름, 이름으로 못 가르면 번호
    - 같은 이름/같은 빈 칸 카드가 또 있거나 반려동물이 안 정해졌으면 번호("1번")
    - numbered=False(번호 요약 줄이 없는 글)면 번호 대신 카드 이름, 그것도 겹치면 빈 글
    """
    keys = [(card.pet_nm, tuple(_missing_names(card))) for card in cards]
    whos: list[str] = []
    for no, (card, key) in enumerate(zip(cards, keys, strict=True), start=1):
        named = card.pet_nm and catalog.PET_SN not in card.missing and keys.count(key) == 1
        if named:
            whos.append(card.pet_nm or "")
        elif numbered:
            whos.append(f"{no}번")
        else:
            labels = [other.label for other in cards]
            whos.append(card.label if card.label and labels.count(card.label) == 1 else "")
    return whos


def _same_pet_line(card: ActionCard) -> str | None:
    # 반려동물 칸이 비었고 칩이 모두 같은 이름일 때 : 무엇으로 구별할지 예시
    if catalog.PET_SN not in card.missing:
        return None
    choices = card.pet_choices
    if len(choices) < 2 or len({choice.pet_nm for choice in choices}) > 1:
        return None
    pet = choices[0].pet_nm
    counts = {2: "둘이에요", 3: "셋이에요", 4: "넷이에요"}
    count = counts.get(len(choices), f"{len(choices)}마리예요")
    name = _names_subject([pet])
    hints = [
        [choice.pet_se_nm for choice in choices],
        [choice.vrty_nm for choice in choices],
    ]
    hint = next((h[0] for h in hints if all(h) and len(set(h)) == len(h)), None)
    if hint is None:
        return ACTION_ASK_SAME_PET_CHIP.format(name=name, count=count)
    return ACTION_ASK_SAME_PET.format(name=name, count=count, hint=hint, pet=pet)


def _said_missing(card: ActionCard) -> list[str]:
    # 말로 물을 빈 칸 : 사진(file) 칸은 React가 카드에 붙이므로 빼고, 실행 판정에서도 세지 않음
    # 카드 missing에는 그대로 둠
    params = card.params
    return [m for m in card.missing if m not in params or params[m].type != catalog.FILE]


def _missing_names(card: ActionCard) -> list[str]:
    return _field_names(card.tool, _said_missing(card), card.values)


def _field_names(tool: str, fields: Sequence[str], values: dict | None = None) -> list[str]:
    # Java 칸 -> 도구 설명의 LLM 칸 설명 앞부분("기록 날짜"). 설명이 없으면 이름을 빼고
    # Java 칸 이름은 보이지 않음. date hook이 만드는 칸(hrInptYn)은 날짜 칸 이름으로 합침
    entry = tools.card_entry(tool)
    prompt = catalog.tool_prompts().get(tool)
    by_java = {java: name for name, java in entry.to_java_name.items()} if entry else {}
    roles = entry.hook_roles if entry else {}
    ymd = next((name for name, role in roles.items() if role == "date:ymd"), None)
    names: list[str] = []
    for java in fields:
        if java == catalog.PET_SN:
            names.append(PET_LABEL)
            continue
        key = re.sub(r"\[\d+\]", "[]", java)
        llm = by_java.get(key)
        param = entry.params.get(java) if entry else None
        if llm is None and param is not None and param.type == "datetime":
            llm = ymd
        if llm is None and java in catalog.HOOKS["date"].makes:
            llm = ymd
        desc = prompt.params[llm].description if prompt and llm in prompt.params else ""
        # "기록 날짜 YYYY-MM-DD. …" -> "기록 날짜" : 형식 표기(영문/숫자)와 괄호/마침표 뒤는 뗌
        name = re.split(r"[.(:,]|\s+(?=[A-Z0-9])", desc, maxsplit=1)[0].strip()
        name = _short_name(name, entry, values or {})
        if name and name not in names:
            names.append(name)
    return names


def _short_name(name: str, entry: "catalog.CatalogEntry | None", values: dict) -> str:
    # "체중/식사량/음수량/산책의 수치" -> "수치", 같은 카드의 지표 코드가 정해졌으면 "체중"
    # 칸 설명 앞부분이 길어서
    head, sep, tail = name.rpartition("의 ")
    if not sep or "·" not in head or not tail:
        return name
    metric = _value_name(entry, values) if entry else None
    return metric or tail


def _value_name(entry: "catalog.CatalogEntry", values: dict) -> str | None:
    # 같은 카드의 코드 칸 값 이름 중 수치 지표(체중/식사량 등), 모르면 None
    for name, param in entry.params.items():
        if param.type != "code" or values.get(name) is None:
            continue
        nm = next((code.nm for code in param.codes or () if code.cd == values[name]), None)
        if nm in VALUE_UNITS:
            return nm
    return None


def _names_subject(names: list[str]) -> str:
    # "기록 날짜, 반려동물" + 이/가 (마지막 글자 받침 기준)
    joined = ", ".join(names)
    return joined + ("이" if _batchim(joined) else "가")


def _names_object(names: list[str]) -> str:
    # "수치" + 을/를
    joined = ", ".join(names)
    return joined + ("을" if _batchim(joined) else "를")


def _batchim(text: str) -> bool:
    last = text[-1] if text else ""
    return "가" <= last <= "힣" and (ord(last) - ord("가")) % 28 != 0


async def _action_answer(
    reply: str,
    turn: Turn,
    priors: list[ActionDraft],
    repo: ConversationRepository,
    register: RegisterDeps,
    emit: Callable[[Event | None], None],
    agent: ToolAgent | None = None,
    context: Sequence[dict] = (),
) -> None:
    # 확인 말 : 빈 칸이 없으면 React에 실행 지시(execute), 있으면 빈 칸 되물음. 취소 말 : 카드 버림
    # 저장 글은 고정 글을 초안으로 LLM이 다시 씀(실패면 고정 글)
    # 여러 명령 : 카드가 여럿이면 모두 빈 칸이 없을 때만 실행 지시, 취소 말은 모두 버림
    entries = [e for draft in priors if (e := tools.card_entry(draft.tool)) is not None]
    emit(("intent", Intent(kind=IntentKind.ACTION)))
    verb = _joined_verb([entry_verb(entry) for entry in entries])
    if reply == rules.ACTION_CANCEL or not entries:
        drop = ACTION_DROP_MESSAGE.replace(ACTION_VERB_ADD, verb)
        drop = await _worded_answer(agent, context, drop, [], False, CARD_GUIDE_NOTE)
        # 말 취소도 버튼 취소와 같은 '취소됨 —' 결과 줄을 남김
        # (프론트는 dropped만 표시하고 action-result를 부르지 않음 -> 다음 턴 맥락에 취소가 남게)
        drop = "\n".join([drop, *_dropped_lines(priors)])
        saved = await _save(repo, turn.room_sn, drop, True)
        emit(("done", AnswerDone(message=saved)))
        return
    pets = await register.contexts.get_pets() if any(_uses_pets(e) for e in entries) else []
    pairs = [(card, draft) for draft in priors if (card := _prior_card(draft, pets, turn.pet_sn))]
    cards = [card for card, _ in pairs]
    missing = _missing_lines(cards, numbered=False)
    # 사진이 안 붙은 빈 사진 칸 : 실행하지 않고 사진을 올려 달라고
    if any(_photo_unattached(card, draft) for card, draft in pairs):
        missing = [ACTION_ASK_PHOTO, *missing]
    if missing:
        kept = [ACTION_ASK_PHOTO] if ACTION_ASK_PHOTO in missing else []
        ask = await _worded_answer(agent, context, "\n".join(missing), cards, False, lines=kept)
        saved = await _save(repo, turn.room_sn, ask, True, cards)
        emit(("done", AnswerDone(message=saved, action=cards[0], actions=cards)))
        return
    # 자기 동사가 있는 삭제류 카드(해제 등)는 LLM이 확인으로 고르면 "응"도 실행
    confirmed = _delete_verb(cards) is not None or _delete_confirmed(cards, turn.question.cnvrs_cn)
    if not confirmed:
        # 삭제 카드는 "응"/"네"만으로 지우지 않음 : 삭제 동사(섞이면 "진행"도)가 든 말만 허용
        confirm = await _worded_answer(
            agent, context, ACTION_DELETE_CONFIRM, cards, False, CARD_GUIDE_NOTE
        )
        saved = await _save(repo, turn.room_sn, confirm, True, cards)
        emit(("done", AnswerDone(message=saved, action=cards[0], actions=cards)))
        return
    logger.info("확인 카드 실행 지시: %s", ", ".join(card.tool for card in cards))
    attached = {id(card) for card, draft in pairs if _photo_attached(card, draft)}
    line = _execute_line(cards, attached)
    # 사진이 붙은 카드 : 카드 input에 사진이 안 보여 "값이 없어 실행 전 상태"라고 씀
    note = CARD_RUN_PHOTO_NOTE if attached else None
    run = await _worded_answer(agent, context, line, cards, True, note, lines=_photo_kept(line))
    saved = await _save(repo, turn.room_sn, run, True)
    done = AnswerDone(message=saved, action=cards[0], actions=cards, execute=True)
    emit(("done", done))


def _dropped_lines(priors: Sequence[ActionDraft]) -> list[str]:
    """말로 버린 카드마다 버튼 취소(action-result CANCELED)와 같은 결과 줄"""
    lines = []
    for draft in priors:
        entry = tools.card_entry(draft.tool)
        if entry is None:
            continue
        values = _kept_values(entry, draft.values)
        # 규칙 밖 값이 섞이면 요약 없이 label만 표시
        if catalog.invalid_input(entry, values):
            values = {}
        lines.append(_result_text(ActionStatus.CANCELED, entry, values, [], (), draft.target_text))
    return lines


# 확인/취소 말 응답 글 : 이 시간이 넘으면 고정 글
ANSWER_TEXT_SEC = 8.0


async def _worded_answer(
    agent: ToolAgent | None,
    context: Sequence[dict],
    draft: str,
    cards: list[ActionCard],
    run: bool,
    note: str | None = None,
    lines: Sequence[str] = (),
) -> str:
    # 도구 LLM이 없으면(테스트/옛 호출) 고정 글 그대로
    if agent is None:
        return draft
    return await card_message(
        agent, list(context), draft, cards, run, ANSWER_TEXT_SEC, note=note, lines=lines
    )


async def _keep_cards(
    turn: Turn,
    priors: list[ActionDraft],
    repo: ConversationRepository,
    register: RegisterDeps,
    emit: Callable[[Event | None], None],
    agent: ToolAgent | None = None,
    limit_sec: float = 0.0,
) -> None:
    # 카드 턴에 도구 고르기 장애/시간 초과 : 실행하지 않고 돌려받은 카드를 그대로 다시 줌
    # 안내 글은 남은 시간 안에서 LLM이 다시 씀(장애가 이어지면 고정 글)
    logger.warning("카드 턴 도구 고르기 실패: 카드 %d장 다시 줌", len(priors))
    entries = [e for draft in priors if (e := tools.card_entry(draft.tool)) is not None]
    pets = await register.contexts.get_pets() if any(_uses_pets(e) for e in entries) else []
    cards = [card for draft in priors if (card := _prior_card(draft, pets, turn.pet_sn))]
    emit(("intent", Intent(kind=IntentKind.ACTION)))
    retry = ACTION_RETRY_MESSAGE
    if agent is not None and limit_sec > 0:
        retry = await card_message(
            agent, [], retry, cards, False, min(limit_sec, ANSWER_TEXT_SEC), note=CARD_GUIDE_NOTE
        )
    saved = await _save(repo, turn.room_sn, retry, True, cards)
    if not cards:
        emit(("done", AnswerDone(message=saved)))
        return
    emit(("done", AnswerDone(message=saved, action=cards[0], actions=cards)))


# 사진이 붙은 카드의 바로 실행 글 지시
CARD_RUN_PHOTO_NOTE = (
    CARD_RUN_NOTE + " 회원이 카드에 사진을 붙였다(사진은 카드 내용에 보이지 않는다). "
    "사진이나 값이 없다고 말하지 않는다."
)


def _photo_kept(line: str) -> list[str]:
    # 빈 사진 칸 카드의 "사진과 함께 …할게요." : 글에 사진과 함께 한다는 뜻이 남아야 함
    # LLM이 "지금 바로 진행"으로 바꿔 쓴 경우, 글자 그대로는 아니고 대체 글에는 이 줄
    return [line] if _photo_run(line) else []


def _photo_run(line: str) -> bool:
    # "사진과 함께 …할게요." 줄
    return line.startswith(ACTION_EXECUTE_PHOTO_MESSAGE.split(ACTION_VERB_ADD)[0])


# "2번에 쓸 사진을 올려 주세요." (카드 여럿)
_PHOTO_ASK_NO = re.compile(re.escape(ACTION_ASK_PHOTO_NO).replace(r"\{no\}", r"(\d+)"))
# 사진을 올려 달라는 말 : LLM이 자기 말로 씀("사진을 첨부해 주세요", "올려 주시면" 등)
_PHOTO_ASK_WORDS = re.compile(r"올려|올리|업로드|첨부|붙여|선택해")


def _photo_line(line: str) -> bool:
    return line == ACTION_ASK_PHOTO or _PHOTO_ASK_NO.fullmatch(line) is not None or _photo_run(line)


def _photo_line_problem(line: str, flat: str) -> str | None:
    # 사진 줄의 뜻이 글에 없으면 그 이유
    if _photo_run(line):
        # "사진을 올려 주시면 …할게요." (사진이 붙었는지 모르므로 조건으로)
        if "사진" in flat and _PHOTO_ASK_WORDS.search(flat) is not None:
            return None
        return "사진을 올려 주면 한다는 말을 빠뜨렸다"
    if not _photo_line(line):
        return None
    if "사진" not in flat or _PHOTO_ASK_WORDS.search(flat) is None:
        return "사진을 올려 달라는 말을 빠뜨렸다"
    numbered = _PHOTO_ASK_NO.fullmatch(line)
    if numbered is not None and f"{numbered[1]}번" not in flat:
        return f"{numbered[1]}번 카드의 사진을 올려 달라는 말을 빠뜨렸다"
    return None


def _execute_line(cards: Sequence[ActionCard], attached: AbstractSet[int] = frozenset()) -> str:
    # 실행 지시 글 : "등록할게요."(동사는 카드 종류, 사진 칸만 빈 카드가 있으면 "사진과 함께 …")
    # attached : 사진이 붙은 것을 프론트가 알려 준 카드(id), 사진 말을 하지 않음
    photo = any(_photo_missing(card) and id(card) not in attached for card in cards)
    return _worded(ACTION_EXECUTE_PHOTO_MESSAGE if photo else ACTION_EXECUTE_MESSAGE, cards)


def runs_now(cards: Sequence[ActionCard], text: str, run_now: bool) -> bool:
    """동사형 명령 : 첫 턴에 확인 말 없이 바로 실행할지
    - run_now : 도구 고르기 LLM이 바로 하라는 명령/부탁으로 봄
    - 서버 막기 : 제안/허락 물음("잡아 둘까?")이 아니고 말로 물을 빈 칸(같은 이름 반려동물 포함)이
    없을 때. 삭제 카드는 삭제 동사가 든 말일 때만(섞이면 "진행"도)
    """
    if not cards or not run_now or rules.asks_whether(text):
        return False
    # 사진이 필요한 카드는 이번 메시지에 사진이 붙었을 때([사진] 턴)만 허용
    # 첫 턴은 사진이 이 메시지로만 들어가므로 아니면 사진이 없음 -> 카드에서 받음
    if any(_photo_missing(card) for card in cards) and not text.lstrip().startswith(IMAGE_MARK):
        return False
    return not _missing_lines(list(cards)) and _delete_confirmed(cards, text)


# 쓰기 카드 글 대조 : 초안의 숫자 덩어리와 따옴표 확인 말
_CARD_NUMBERS = re.compile(r"\d+(?:[.,:\-/]\d+)*")
_CARD_QUOTED = re.compile(r"'([^']+)'")
# 초안에 없는 영어 낱말(메타 글/칸의 영어 이름), 단위(kg/ml)처럼 짧은 것은 뺌
_CARD_ENGLISH = re.compile(r"[A-Za-z]{3,}")
# 확인 카드 글의 틀 물음 "이렇게 할까요?"/"이대로 등록할까요?"
# 초안에 든 물음만 그대로
_CARD_FRAME = re.compile(r"까요(?=[?.!~]|$)")
_CARD_FRAME_OLD = re.compile(r"이렇게\w*할까요")
# 확인 카드 글의 하겠다는 말 "기록할게요" : 확인 전이므로 막음(초안에 든 말은 그대로)
_CARD_PROMISE = re.compile(r"(드릴|할|둘)게요")
# 바로 실행 글의 끝난 일 말(검증 1회차 실측 "체중 기록을 남겼어요"/"기록을 완료했어요")
_CARD_DONE = re.compile(r"(기록|등록|저장|수정|삭제|변경|추가|완료)(했|됐|되었)|남겼|바꿨|지웠")
# 바로 실행 글의 확인해 달라는 말
_CARD_CHECK = re.compile(r"확인해주세요|확인하고|확인부탁")
# 빈 칸 되물음 글 끝의 대신 하겠다는 말
_CARD_PROMISE_END = re.compile(r"(드릴|할|둘)게요[.!~]*$")
# 바로 실행 글의 사진 올리기 말
_CARD_UPLOAD = re.compile(r"올려주|올리시|올리면|올려야")
# 글에 섞인 글 지시 말
_CARD_LEAK = re.compile(r"꼴로|꼴의|초안|지시문|지시대로")


# 분석 카드 글 : 카드 글과 같은 LLM 다시 쓰기, 이 시간이 넘으면 고정 글
ANALYSIS_TEXT_SEC = 8.0


async def analysis_text(
    agent: ToolAgent | None,
    head: list[str],
    body: list[str],
    card: ActionCard | None,
) -> str:
    """영수증/가계부/검사결과지/피부/눈 분석 카드 글
    - head(요약 머리 줄 등 사실 줄)는 그대로, body(항목 줄/안내/확인 말)는 LLM이 다시 쓴 글
    - 카드 없음/도구 LLM 없음이면 LLM을 부르지 않음
    - 다시 쓰기도 실패하면 머리 줄과 줄 항목("- ")만 남기고 고정 안내 문장은 없음
    """
    if card is None or agent is None or not body:
        return "\n".join([*head, *body])
    context = [{"role": "assistant", "content": "\n".join(head)}]
    # 줄 항목("- 초코 / 44,000원 / 약 1건")은 글자 그대로여야 함
    items = [line for line in body if line.startswith("- ")]
    text = await card_message(
        agent,
        context,
        "\n".join(body),
        [card],
        False,
        ANALYSIS_TEXT_SEC,
        note=CARD_ANALYSIS_NOTE,
        facts=items,
        lines=items,
    )
    return "\n".join([*head, text] if text else head)


class CardTextError(Exception):
    """카드 없는 안내 글을 LLM이 끝내 못 씀 : 고정 글 대신 일시 오류"""


async def card_message(
    agent: ToolAgent,
    context: list[dict],
    draft: str,
    cards: list[ActionCard],
    run: bool,
    limit_sec: float,
    note: str | None = None,
    facts: list[str] | None = None,
    lines: Sequence[str] = (),
) -> str:
    """쓰기 카드 글 : 고정 글(draft)을 초안으로 LLM이 다시 쓴 글
    - note : 초안 뒤 지시. 없으면 카드 글 기본 지시
    - run : 바로 실행 글(확인 말 없음), 아니면 확인 카드 글
    - lines : 글자 그대로 남아야 하는 줄(분석 카드 줄 항목)
    - 고정 글은 보이지 않음 : 빈 글/값 대조 실패면 이유를 붙여 한 번 더 쓰게 함.
    그래도 실패/시간 초과면 사실 줄만(facts, 없으면 카드 요약 줄), 카드가 없으면 CardTextError
    - 턴 기록 태그는 고정 초안 기준
    """
    for tag in turnlog.text_tags(draft):
        turnlog.tag(tag)
    write = getattr(agent, "card_text", None)
    if write is None:
        return draft
    shown = [card.model_dump(mode="json", by_alias=True, exclude_none=True) for card in cards]
    if note is None and not run and cards and not any(is_delete(card) for card in cards):
        # 삭제가 아닌 확인 카드 글은 따옴표 확인 말 없이 자연스럽게 묻게
        # 빈 칸이 있으면 확인 대신 빈 칸을 묻게
        note = CARD_ASK_MISSING_NOTE if _missing_lines(cards) else CARD_ASK_FREE_NOTE
        # 사진 칸만 빈 카드는 확인 대신 사진만 달라고
        if note is CARD_ASK_FREE_NOTE and any(_photo_missing(card) for card in cards):
            note = CARD_ASK_PHOTO_NOTE
    if not run and len(cards) > 1 and _CARD_NO.search(draft):
        # 글에 카드 번호를 쓰면 번호 요약 줄도 글자 그대로 남김
        kept = draft.splitlines()
        lines = [*lines, *(line for line in _summary_lines(cards) if line in kept)]
    # 설정 한도(CARD_TEXT_TIMEOUT_SEC)와 받은 한도 중 작은 것
    limit_sec = min(limit_sec, get_settings().card_text_timeout_sec)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit_sec
    problem: str | None = None
    for _ in range(2):
        asked = note
        if problem is not None:
            base = note or (CARD_RUN_NOTE if run else CARD_ASK_NOTE)
            asked = base + "\n" + CARD_RETRY_NOTE.format(problem=problem)
        try:
            async with asyncio.timeout(max(deadline - loop.time(), 0)):
                if asked is None:
                    text = await write(context, draft, shown, run)
                else:
                    text = await write(context, draft, shown, run, note=asked)
        except TimeoutError:
            logger.info("카드 글: 시간 초과")
            break
        text = (text or "").strip()
        problem = _card_text_problem(draft, text, cards, run, lines=lines)
        if problem is None:
            return text
        logger.info("카드 글: 다시 쓸 글 (%s)", problem)
    return _card_facts(cards, facts, lines)


def _card_facts(cards: list[ActionCard], facts: list[str] | None, lines: Sequence[str] = ()) -> str:
    # LLM 글을 끝내 못 받은 글 : 사실 줄만(고정 안내 문장 없이). 카드 없는 안내 글은 일시 오류
    # lines : 글자 그대로 둘 줄은 요약 줄 뒤에 남김
    if facts is not None:
        logger.info("카드 글: 사실 줄만 %d줄", len(facts))
        return "\n".join(facts)
    if not cards and not lines:
        raise CardTextError("카드 없는 안내 글을 쓰지 못함")
    logger.info("카드 글: 카드 요약 줄만")
    summary = _summary_lines(cards)
    return "\n".join([*summary, *(line for line in lines if line not in summary)])


def _card_text_keeps(
    draft: str, text: str, cards: list[ActionCard], run: bool, quotes: bool = False
) -> bool:
    return _card_text_problem(draft, text, cards, run, quotes) is None


def _card_text_problem(
    draft: str,
    text: str,
    cards: list[ActionCard],
    run: bool,
    quotes: bool = False,
    lines: Sequence[str] = (),
) -> str | None:
    # 다시 쓴 글이 틀린 이유(LLM에 그대로 알림), 맞으면 None
    # 초안의 숫자/확인 말/빈 칸 이름이 다시 쓴 글에 모두 있어야 함 (글과 카드 값이 맞게)
    # 띄어쓰기는 무시("검진유형"/"검진 유형")
    # 바로 실행 글은 아직 실행 전 : "기록했어요"/"완료했어요"처럼 끝난 일로 쓴 글을 막음
    if not text:
        return "글이 비어 있었다"
    flat = "".join(text.split())
    lost = [n for n in _CARD_NUMBERS.findall(draft) if not _has_number(flat, n)]
    if lost:
        return f"초안의 값 {', '.join(dict.fromkeys(lost))}을 빠뜨렸다"
    # 초안에 없는 "카드"라는 말(회원은 모름)
    if "카드" in flat and "카드" not in draft:
        return "'카드'라는 말을 썼다"
    # 실측 : 다시 쓴 글에 "Oops, I must not …" 같은 영어 메타 글, 칸의 영어 이름
    english = [w for w in _CARD_ENGLISH.findall(text) if w not in draft]
    if english:
        return f"초안에 없는 영어 '{english[0]}'을 썼다"
    kept = text.splitlines()
    for line in lines:
        # 사진 줄은 고정 글이 아님 : 뜻(사진을 올려 달라는 말/사진과 함께)만 봄
        photo_problem = _photo_line_problem(line, flat)
        if photo_problem is not None:
            return photo_problem
        if not _photo_line(line) and line not in kept:
            return f"글자 그대로 둘 줄 '{line}'을 고쳤다"
    leak = _CARD_LEAK.search(flat)
    if leak and not _CARD_LEAK.search("".join(draft.split())):
        return f"글 쓰는 지시('{leak[0]}')를 회원에게 보이는 글에 옮겼다(지시 말 없이 쓴다)"
    if run:
        if _CARD_DONE.search(flat) is not None:
            return "아직 실행 전인데 이미 끝난 일로 썼다"
        if _CARD_CHECK.search(flat) and not _CARD_CHECK.search("".join(draft.split())):
            return "바로 실행하는데 내용을 확인해 달라고 썼다"
        if _CARD_UPLOAD.search(flat) and not _CARD_UPLOAD.search("".join(draft.split())):
            return "초안에 없는 사진을 올려 달라는 말을 썼다(초안대로 쓴다)"
        # 사진 칸이 빈 카드는 사진이 붙어야 실행됨 : 초안에 없는 "지금 바로"를 막음(검증 2회차)
        photo = any(_photo_missing(card) for card in cards)
        plain = "".join(draft.split())
        if photo and "지금바로" in flat and "지금바로" not in plain:
            return "초안에 없는 '지금 바로'를 썼다(초안대로 쓴다)"
        # 사진 안 붙은 "사진을 올려 주시면 …" 실행 : 프론트가 카드에서 사진부터 받음, "바로"는 모순
        # 예: "사진과 함께 프로필 수정을 바로 진행할게요."
        run_photo = any(_photo_run(line) for line in draft.splitlines())
        if run_photo and "바로" in flat and "바로" not in plain:
            return "사진을 먼저 받아야 하는데 '바로'를 썼다(사진을 올려 주면 한다고 쓴다)"
        return None
    plain_draft = "".join(draft.split())
    # 카드 없는 안내 글(취소 말 응답/대상 못 찾음 등)은 옛 틀 문장만 막음
    frame = _CARD_FRAME if cards else _CARD_FRAME_OLD
    if frame.search(flat) and not frame.search(plain_draft):
        return "'…할까요?'처럼 묻는 틀 문장을 썼다(물음 없이 맞으면 말로 알려 달라고 끝낸다)"
    # 따옴표 확인 말은 삭제 카드만 그대로("응"만으로 지우지 않으므로).
    # 그 밖의 카드는 확인을 LLM(run_card)이 판단하므로 확인 안내는 자유롭게(물음 꼴은 위에서 막음)
    # quotes : READ 뒤 흘린 답 대조(_read_card_extra)는 늘 따옴표 확인 말까지 대조
    deleting = quotes or any(is_delete(card) for card in cards)
    quoted = _CARD_QUOTED.findall(draft) if deleting else []
    for word in quoted:
        if "".join(word.split()) not in flat:
            return f"확인 말 '{word}'을 빠뜨렸다"
    # 빈 칸 이름은 초안에 든 것만(같은 이름 반려동물 되물음처럼 이름 없이 묻는 초안)
    for card in cards:
        for name in _missing_names(card):
            core = _core_name(name)
            word = "".join(core.split())
            if word in plain_draft and word not in flat:
                return f"빈 칸 이름 '{core}'을 빠뜨렸다(이 이름을 글자 그대로 넣는다)"
    if _below_list(text) and not _below_list(draft):
        return "번호 목록 뒤 문장에 '아래'라는 위치 말을 썼다(위치 말 없이 쓴다)"
    if _missing_lines(cards) and _CARD_PROMISE_END.search(flat):
        return "빈 칸 값을 묻지 않고 '…드릴게요'처럼 대신 하겠다는 말로 끝냈다"
    if cards and _CARD_PROMISE.search(flat) and not _CARD_PROMISE.search(plain_draft):
        return "아직 확인 전인데 '…할게요'처럼 하겠다고 썼다"
    # 빈 칸(사진 칸 포함)이 있으면 확인해 달라는 말 없이 빈 칸만 묻기
    if _missing_lines(cards) or any(_photo_missing(card) for card in cards):
        if _CARD_CHECK.search(flat) and not _CARD_CHECK.search(plain_draft):
            return "빈 칸이 있는데 내용을 확인해 달라고 썼다(빈 칸 값만 묻는다)"
        if _CARD_CONFIRM.search(flat) and not _CARD_CONFIRM.search(plain_draft):
            return "빈 칸이 있는데 '맞으면 말해 달라'고 확인을 물었다(빈 칸 값만 묻는다)"
    if _missing_lines(cards):
        # 요약 줄만 쓰고 빈 칸 값을 묻는 말이 빠짐
        if _CARD_ASK_REPEAT[1].search(plain_draft) and not _CARD_ASK_ANY.search(flat):
            return "빈 칸 값을 묻는 말을 빠뜨렸다(빈 칸 값을 말로 알려 달라고 묻는다)"
        # 비어 있다는 말/묻는 말을 초안보다 많이 되풀이
        for words in _CARD_ASK_REPEAT:
            if len(words.findall(flat)) > max(len(words.findall(plain_draft)), 1):
                return "비어 있다는 말이나 값을 알려 달라는 말을 두 번 넘게 썼다(끝에 한 번만)"
    return None


# 글 안 번호 목록 줄("1. 탄이 …")
_LIST_LINE = re.compile(r"^\s*\d+\.\s")


def _below_list(text: str) -> bool:
    # 번호 목록 뒤 문장에 "아래"
    lines = text.splitlines()
    last = max((i for i, line in enumerate(lines) if _LIST_LINE.match(line)), default=None)
    return last is not None and any("아래" in line for line in lines[last + 1 :])


# 카드 번호("1번") : 번호 요약 줄을 남겨야 하는 글
_CARD_NO = re.compile(r"(?<!\d)\d+번")
# 빈 칸 되물음에서 한 번만 쓸 말(띄어쓰기 없앤 글 기준)
_CARD_ASK_REPEAT = (re.compile("비어있"), re.compile("알려|말씀해"))
# 빈 칸 카드 글의 확인 말 "아래 내용이 맞으면 말씀해 주세요"
_CARD_CONFIRM = re.compile(r"맞으면|맞다면")
# 빈 칸 값을 묻는 말 : "알려 주세요"/"말해 주세요"/물음표
_CARD_ASK_ANY = re.compile(r"알려|말씀|말해|\?")


def _has_number(flat: str, token: str) -> bool:
    # 날짜/시각은 한국어로 써도 같은 값
    return any(form in flat for form in _number_forms(token))


def _number_forms(token: str) -> list[str]:
    # "11-25" -> "11월25일", "09:13" -> "9시13분"/"오전9시13분", "15:00" -> "3시"/"오후3시"
    day = re.fullmatch(r"(\d{1,2})-(\d{1,2})", token)
    if day:
        return [token, f"{int(day[1])}월{int(day[2])}일"]
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})", token)
    if not clock:
        return [token]
    hour, minute = int(clock[1]), int(clock[2])
    hours = [f"{hour}시"]
    hours += [f"{hour - 12}시", f"오후{hour - 12}시"] if hour > 12 else [f"오전{hour}시"]
    tails = [f"{minute}분"] if minute else [""]
    if minute == 30:
        tails.append("반")
    return [token, *(head + tail for head in hours for tail in tails)]


def _core_name(name: str) -> str:
    # 조건부 칸 이름의 조건 앞부분은 빼고 대조("병원일 때 검진유형" -> "검진유형", 2회차 검증 실측)
    return name.rsplit("때 ", 1)[-1]


def action_run_message(cards: list[ActionCard], said: str = "") -> str:
    """바로 실행 턴의 저장 글 : 요약(여럿이면 번호 줄) + 반올림 안내 + 실행 지시 글"""
    lines = _summary_lines(cards)
    lines += _rounded_lines(cards, said)
    lines.append(_execute_line(cards))
    return "\n".join(lines)


def _delete_confirmed(cards: Sequence[ActionCard], text: str) -> bool:
    # 삭제 카드가 없으면 늘 참. 모두 삭제면 삭제 동사, 섞이면 삭제 동사 또는 "진행"
    if not any(is_delete(card) for card in cards):
        return True
    if rules.says_delete(text):
        return True
    verb = _delete_verb(cards)
    if verb is not None and rules.says_card_verb(text) == verb:
        # 카드 자기 동사("해제해 줘")도 확인 말
        return True
    return not all(is_delete(card) for card in cards) and rules.says_proceed(text)


def _uses_pets(entry: "catalog.CatalogEntry") -> bool:
    # 반려동물 목록이 필요한 카드 : 카드의 petSn(pet/pet_optional) 또는 배열 줄의 petSn(line_pet)
    return bool({"pet", "line_pet", "pet_optional"} & set(entry.hooks))


# 값 목록 칸이 빈 목록일 때 요약 글
VALUE_LIST_EMPTY = "없음"
ACTION_FAILED_MESSAGE = "실패 — {label} · 저장하지 못했어요."
ACTION_CANCELED_MESSAGE = "취소됨 — {label} · 저장하지 않았어요."
ACTION_FAILED_DELETE_MESSAGE = "실패 — {label} · 삭제하지 못했어요."
ACTION_CANCELED_DELETE_MESSAGE = "취소됨 — {label} · 삭제하지 않았어요."
# 배열 칸이 2줄 이상이면 펼치지 않고 줄 수로 표시
ARRAY_COUNT = "{count}건"


def _count_word(tool: str, name: str) -> str | None:
    # 배열 칸 줄 수 말 : 검사 수치는 줄 수와 상관없이 "혈액검사 N항목"(checkup-card와 같은 말)
    if (tool, name) == (INSPECTION_TOOL, INSPECTION_ROWS):
        return CHECKUP_COUNT
    return None


def _input_text(
    param: "catalog.CatalogItemParam",
    value: object,
    clock: bool = True,
    count: str | None = None,
) -> str:
    if catalog.is_value_list(param):
        # 값 목록(사전 알림 시점) : 값 이름을 ", "로, 빈 목록은 "없음"
        items = value if isinstance(value, list) else []
        return ", ".join(str(item) for item in items) or VALUE_LIST_EMPTY
    if param.type == catalog.ARRAY:
        # 배열 : 1줄이면 값(번호/uuid/petSn/참거짓 칸 빼고)을 " / "로 펼치고,
        # 2줄 이상이거나 줄 수 말(count)이 있으면 줄 수만 표시
        items = value if isinstance(value, list) else []
        if count is not None or len(items) > 1:
            return (count or ARRAY_COUNT).format(count=len(items))
        rows = []
        for row in items:
            parts = [
                _input_text(rule, row[name])
                for name, rule in (param.items or {}).items()
                if _summarized(name, rule) and row.get(name) is not None
            ]
            if parts:
                rows.append(" / ".join(parts))
        return ", ".join(rows)
    if param.type == "code":
        return next((code.nm for code in param.codes or () if code.cd == value), str(value))
    if param.type == "date":
        return _md(date.fromisoformat(str(value)))
    if param.type == "datetime":
        moment = datetime.fromisoformat(str(value))
        # hrInptYn false : 시간을 입력하지 않은 칸이라 날짜만 표시
        return f"{_md(moment.date())} {moment:%H:%M}" if clock else _md(moment.date())
    if param.type in ("long", "int"):
        return f"{value:,}"
    if param.type == "decimal":
        return f"{value:g}"
    return str(value)


def action_result_message(request: ActionResultRequest, head: Sequence[str] = ()) -> str:
    # 확인 카드 결과 요약 : 도구 표시 이름 + input(번호 칸/참거짓 제외). 저장 글은 서버가 정함
    entry, values = _result_values(request)
    return _result_text(
        request.status, entry, values, head, _error_fields(request), request.target_text
    )


def _error_fields(request: ActionResultRequest) -> list[str]:
    # FAILED의 Java 400 칸 오류(React가 data를 그대로) : 칸 이름만 쓰고 Java 문구는 버림
    if request.status is not ActionStatus.FAILED:
        return []
    return [error.field for error in request.errors]


def _result_values(request: ActionResultRequest) -> tuple["catalog.CatalogEntry", dict]:
    # action-result 검사 : 모르는 도구/규칙 밖 값/DONE인데 필수 칸 빔이면 400
    entry = tools.card_entry(request.tool)
    if entry is None:
        raise AppError("INVALID_REQUEST", 400, "모르는 도구입니다.")
    values = _kept_values(entry, request.values)
    if catalog.invalid_input(entry, values):
        raise AppError("INVALID_REQUEST", 400, "허용되지 않는 값이 있습니다.")
    if request.status is ActionStatus.DONE and catalog.missing(entry, values, files=False):
        raise AppError("INVALID_REQUEST", 400, "확인 카드의 필수 칸이 비어 있습니다.")
    return entry, values


def _kept_values(entry: "catalog.CatalogEntry", values: dict) -> dict:
    # 파일 칸 : React가 Java로 보낸 파일은 Python이 받지 않음(input에 와도 버림)
    return {
        name: value
        for name, value in values.items()
        if value is not None
        and not (name in entry.params and entry.params[name].type == catalog.FILE)
    }


def _result_text(
    status: ActionStatus,
    entry: "catalog.CatalogEntry",
    values: dict,
    head: Sequence[str],
    errors: Sequence[str] = (),
    target_text: str | None = None,
) -> str:
    # DONE "<체크 표시> <label> — <요약>", CANCELED/FAILED "<말> — <label> / <요약> / <끝말>"
    # (요약이 없으면 label만)
    # 삭제 카드 : 요약은 대상 글, 끝말은 "삭제하지 않았어요"/"삭제하지 못했어요"(실패는 label만)
    label = entry.label or entry.name
    deleting = is_delete(entry)
    target = [target_text] if deleting and target_text else []
    parts = [*head, *target, *_value_parts(entry, values)]
    summary = " · ".join(parts)
    if status is ActionStatus.CANCELED:
        canceled = ACTION_CANCELED_DELETE_MESSAGE if deleting else ACTION_CANCELED_MESSAGE
        return canceled.format(label=f"{label} · {summary}" if parts else label)
    if status is ActionStatus.FAILED:
        if deleting:
            failed = ACTION_FAILED_DELETE_MESSAGE.format(label=label)
        else:
            failed = ACTION_FAILED_MESSAGE.format(label=f"{label} · {summary}" if parts else label)
        if not errors:
            return failed
        names = _field_names(entry.name, errors, values)
        fix = ACTION_FAILED_FIX.format(names=_names_object(names)) if names else None
        return f"{failed} {fix or ACTION_FAILED_FIX_UNNAMED}"
    return f"✔ {label}" + (f" — {summary}" if parts else "")


def _summarized(name: str, param: "catalog.CatalogItemParam") -> bool:
    # 요약 글에 넣는 칸 : 번호/petSn/참거짓/파일/generated(uuid) 칸은 뺌
    return (
        not catalog.is_id(name)
        and name != catalog.PET_SN
        and param.type not in ("boolean", catalog.FILE)
        and not param.generated
    )


async def save_action_result(
    repo: ConversationRepository,
    reader: ToolReader,
    contexts: RegisterContextRepository,
    room_sn: int,
    request: ActionResultRequest,
) -> ConversationMessage:
    # 실행(React -> Java 공개 API)/취소/실패의 결과를 AI 메시지로 저장
    # 검사 수치 저장은 반려동물 이름/검진기록(검진일 병원)을 앞에 붙임(Java 읽기는 이 도구만)
    entry, values = _result_values(request)
    head = []
    if entry.name == INSPECTION_TOOL:
        head = await _inspection_head(reader, contexts, values)
    errors = _error_fields(request)
    turnlog.card_result(room_sn, entry.name, request.status.value, len(errors))
    text = _result_text(request.status, entry, values, head, errors, request.target_text)
    # FN-AIM-012-16 : 결과 난 카드 표시(숨은 줄), 되살릴 때 그 카드를 뺌
    room = await repo.get_room(room_sn)
    text = with_card_done(text, room.messages, request)
    return _shown(await repo.add_message(room_sn, ROLE_AI, text))


async def _inspection_head(
    reader: ToolReader, contexts: RegisterContextRepository, values: dict
) -> list[str]:
    """검사 수치 저장 결과 글 앞부분 : ["탄이", "12-14(월) 검증병원D"]
    - Java 저장은 이미 끝났으므로 읽기 실패/못 찾음이면 그 부분만 빼고 저장함
    """
    pet_sn = values.get(catalog.PET_SN)
    if not isinstance(pet_sn, int):
        return []
    head: list[str] = []
    try:
        pets = await contexts.get_pets()
    except (AppError, BackendError) as exc:
        logger.warning("검사 수치 결과 글: 반려동물 조회 실패: %s", exc)
        pets = []
    name = next((pet.pet_nm for pet in pets if pet.pet_sn == pet_sn), None)
    if name:
        head.append(name)
    record_sn = values.get(CHECKUP_SN)
    if not isinstance(record_sn, int):
        return head
    try:
        records = await _checkup_records(reader, pet_sn) or []
    except (AppError, BackendError) as exc:
        logger.warning("검사 수치 결과 글: 검진기록 조회 실패: %s", exc)
        records = []
    record = next((r for r in records if r[CHECKUP_SN] == record_sn), None)
    if record is not None:
        head.append(_record_place(record))
    return head


# 이미지 축소 기준 : Anthropic 이미지 5MB 상한/토큰 절약
INTENT_IMAGE_LONG_EDGE = 1024
INTENT_IMAGE_QUALITY = 85


def _intent_jpeg(image: bytes) -> bytes:
    """판단용 긴 변 1024px JPEG"""
    try:
        with Image.open(io.BytesIO(image)) as opened:
            flat = ImageOps.exif_transpose(opened).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as error:
        # 시그니처만 맞고 열 수 없는 파일
        raise AppError(
            "FILE_TYPE_NOT_ALLOWED", 400, "jpg·jpeg·png·webp 이미지만 올릴 수 있습니다."
        ) from error
    flat.thumbnail((INTENT_IMAGE_LONG_EDGE, INTENT_IMAGE_LONG_EDGE), Image.LANCZOS)
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=INTENT_IMAGE_QUALITY)
    return out.getvalue()


async def judge_image_intent(
    judge: ImageIntentJudge, image: bytes, file_name: str, text: str | None
) -> ImageIntentJudgement:
    if is_pdf_name(file_name):
        # 대화창 PDF 첨부 : 검사결과지 분석으로, 판단 LLM 미호출(글과 무관)
        # 검사결과지가 아닌 PDF는 lab-results가 422 NOT_LAB_RESULT로 가린다
        validate_pdf(image, file_name)
        return ImageIntentJudgement(kind=ImageIntentKind.CHECKUP_PDF)
    validate_upload(image, file_name)
    jpeg = _intent_jpeg(image)
    text = text.strip() if text and text.strip() else None
    try:
        return await judge.judge(jpeg, text)
    except ImageIntentError:
        # 판단 실패 : 오류 대신 되물음(React 칩)
        return ImageIntentJudgement(kind=ImageIntentKind.ASK)


# 사진 턴 저장 : 사진 파일은 저장하지 않고 자리 표시 글만 저장
IMAGE_MARK = "[사진]"
IMAGE_TITLE = "사진 대화"
# PDF 첨부 턴 : 결과 요약은 checkup-card가 저장해 여기선 안내 없음
PDF_MARK = "[PDF]"
PDF_TITLE = "PDF 대화"
# 용도별 고정 안내. 동물병원 영수증은 결과 요약을 receipt-result가 저장해 여기선 없음
IMAGE_MESSAGES = {
    ImageIntentKind.ASK: (
        "이 사진으로 무엇을 할까요? 캐릭터 만들기, 영수증 분석, 피부 분석, 눈 분석 중에 "
        "골라 주세요."
    ),
    ImageIntentKind.CHARACTER: "캐릭터 만들기로 이어 갈게요.",
    # 결과 요약/지출 등록 카드는 expense-card가 저장
    ImageIntentKind.EXPENSE_RECEIPT: "가계부 영수증 분석으로 이어 갈게요.",
    ImageIntentKind.SKIN: "피부 분석으로 이어 갈게요.",
    ImageIntentKind.EYE: "눈 분석으로 이어 갈게요.",
}
# 판단 LLM이 쓴 안내 글 최대 길이
IMAGE_REPLY_MAX = 200


def image_reply(reply: str | None) -> str | None:
    # 앞뒤 공백을 떼고 1~200자일 때만, 아니면 None(고정 글)
    text = (reply or "").strip()
    return text if 0 < len(text) <= IMAGE_REPLY_MAX else None


def question_text(text: str) -> str:
    """정규식 규칙에 줄 글 : 사진 턴 표시 "[사진] "을 뗌
    - LLM 문맥에는 표시를 그대로 둠(사진을 붙였다는 뜻). 표시만 있으면 그대로
    """
    rest = text.removeprefix(IMAGE_MARK)
    if rest is text or not rest.strip():
        return text
    return rest.strip()


# 글이 캐릭터를 원하지만 사진에 반려동물 얼굴/몸이 안 보여 ASK일 때
CHARACTER_PHOTO_UNFIT_MESSAGE = (
    "캐릭터는 반려동물 얼굴이나 몸 전체가 보이는 사진으로 만들 수 있어요. "
    "다른 사진을 올려 주시거나, 이 사진으로 할 일을 골라 주세요."
)


async def save_image_turn(
    repo: ConversationRepository,
    titles: TitleGenerator,
    room_sn: int | None,
    pet_sn: int | None,
    text: str | None,
    kind: ImageIntentKind,
    character_photo_unfit: bool = False,
    reply: str | None = None,
) -> ImageIntentResult:
    """사진 턴을 대화방에 저장 : 사용자 "[사진] <글>" + 용도별 안내 AI 메시지
    - 방 번호가 없으면 방을 만듦(첫 메시지가 사진 메시지, 글이 없으면 제목 LLM 미호출)"""
    text = text.strip() if text and text.strip() else None
    pdf = kind is ImageIntentKind.CHECKUP_PDF
    mark = PDF_MARK if pdf else IMAGE_MARK
    user_cn = f"{mark} {text}" if text else mark
    saved: list[ConversationMessage] = []
    if room_sn is None:
        empty_title = PDF_TITLE if pdf else IMAGE_TITLE
        title = _cut_title(await titles.generate(text)) if text else empty_title
        room = await repo.create_room(pet_sn, title or DEFAULT_TITLE, user_cn)
        room_sn = room.ai_cnvrs_room_sn
        detail = await repo.get_room(room_sn)
        saved.extend(m for m in detail.messages if m.role_cd == ROLE_USER)
    else:
        saved.append(await repo.add_message(room_sn, ROLE_USER, user_cn))
    guide = IMAGE_MESSAGES.get(kind)
    if kind is ImageIntentKind.ASK and character_photo_unfit:
        guide = CHARACTER_PHOTO_UNFIT_MESSAGE
    if guide is not None:
        # 안내 글은 판단 LLM 글, 빈 글/200자 초과면 고정 글
        guide = image_reply(reply) or guide
        saved.append(await repo.add_message(room_sn, ROLE_AI, guide))
    return ImageIntentResult(kind=kind, ai_cnvrs_room_sn=room_sn, messages=saved)


# 대화창 검사결과지 PDF 분석 결과 카드
# React가 lab-results 결과를 보내면 요약 글을 저장하고 검사 수치 저장 확인 카드(ACTION)를 줌
INSPECTION_TOOL = "draft_inspection_values"
CHECKUP_LIST_TOOL = "list_checkups"
INSPECTION_ROWS = "values"
CHECKUP_SN = "ckupRcdSn"
CHECKUP_PREFIX = "검사결과지 분석 — "
CHECKUP_MESSAGES = {
    CheckupResult.NOT_LAB_RESULT: "검사결과지로 읽을 수 없는 PDF예요",
    CheckupResult.ERROR: "일시적인 오류로 분석하지 못했어요",
    CheckupResult.CANCELED: "취소했어요",
}
CHECKUP_COUNT = "혈액검사 {count}항목"
CHECKUP_EMPTY = "읽은 혈액검사 항목이 없어요"
# 카드가 있으면 머리에 반려동물 이름
CHECKUP_PET_COUNT = "{pet} 혈액검사 {count}항목"
CHECKUP_MORE_ROWS = "외 {count}항목"
CHECKUP_SKIPPED = (
    "수치나 단위를 읽지 못한 {count}항목은 빼 두었어요. 검진상세에서 직접 입력해 주세요."
)
CHECKUP_EXCLUDED = "혈액검사가 아닌 항목({names})은 저장하지 않아요."
CHECKUP_NO_TOOL = "검진상세의 [PDF 분석]에서 저장할 수 있어요."
CHECKUP_NO_ROWS = "저장할 수 있는 수치가 없어요. 검진상세에서 직접 입력해 주세요."
# 프론트가 이 글 아래에 [검진기록 등록하기]/[나중에]를 붙임(noCardReason NO_CHECKUP)
CHECKUP_NO_RECORD = (
    "검진기록이 없어요. 검진기록을 먼저 등록할까요? "
    "등록하면 {pet}검사 수치를 바로 저장할 수 있어요."
)
CHECKUP_ONE_RECORD = "저장할 검진기록: {record}"
CHECKUP_PICK_RECORD = "어느 검진기록에 넣을까요? 날짜나 병원 이름으로 말해 주세요."
CHECKUP_NO_DATE = "날짜 없음"
CHECKUP_SHOW_ROWS = 12
CHECKUP_SHOW_RECORDS = 3
_ROW_FIELDS = (
    "inspArtclCd",
    "inspArtclDrctInptNm",
    "rsltNvl",
    "unitNm",
    "refLlmtNvl",
    "refUplmtNvl",
)


def _inspection_rows(
    entry: "catalog.CatalogEntry", items: list[CheckupLabItem]
) -> tuple[list[dict], int]:
    """분석 항목 -> 카드 values 줄 : 수치/단위가 있고 Java 칸 규칙에 맞는 줄만, 뺀 줄 수"""
    rows: list[dict] = []
    skipped = 0
    for item in items:
        raw = item.model_dump(by_alias=True)
        row = {name: raw[name] for name in _ROW_FIELDS if raw.get(name) is not None}
        # 코드가 있으면 직접입력명은 뺌(둘 다 보내면 Java 400)
        if row.get("inspArtclCd"):
            row.pop("inspArtclDrctInptNm", None)
        named = row.get("inspArtclCd") or row.get("inspArtclDrctInptNm")
        usable = named and row.get("rsltNvl") is not None and row.get("unitNm")
        if not usable or catalog.invalid_input(entry, {INSPECTION_ROWS: [row]}):
            skipped += 1
            continue
        rows.append(row)
    return rows, skipped


def _row_text(entry: "catalog.CatalogEntry", row: dict) -> str:
    # "WBC 12.3 10^3/uL (참고 6~17)" : 코드는 이름으로 표시
    param = entry.params[INSPECTION_ROWS]
    items = param.items or {}
    name = row.get("inspArtclDrctInptNm") or row.get("inspArtclCd") or ""
    code = items.get("inspArtclCd")
    if row.get("inspArtclCd") and code is not None:
        name = _input_text(code, row["inspArtclCd"])
    text = f"{name} {row['rsltNvl']:g} {row['unitNm']}"
    low, high = row.get("refLlmtNvl"), row.get("refUplmtNvl")
    if low is not None and high is not None:
        text += f" (참고 {low:g}~{high:g})"
    return text


def _record_place(record: dict) -> str:
    # "10-20(화) 메이 동물병원" : 검진일이 없으면 "날짜 없음"
    try:
        day = _md(date.fromisoformat(str(record.get("ckupYmd"))))
    except ValueError:
        day = CHECKUP_NO_DATE
    return f"{day} {record.get('hsptlNm') or ''}".strip()


def _record_text(record: dict) -> str:
    # "10-20(화) 메이 동물병원 / 정기검진" : 검진일이 없으면 "날짜 없음"
    parts = [_record_place(record)]
    if record.get("ckupTypeCdNm"):
        parts.append(str(record["ckupTypeCdNm"]))
    return " · ".join(parts)


async def _checkup_records(reader: ToolReader, pet_sn: int) -> list[dict] | None:
    """그 아이의 검진기록(list_checkups, Java 순서). 도구가 없으면 None"""
    entry = tools.read_entry(CHECKUP_LIST_TOOL)
    if entry is None:
        return None
    request = catalog.read_request(entry, {}, pet_sn)
    if request is None:
        return None
    data = await reader.read(*request)
    rows = data.get("content") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise external_error()
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get(CHECKUP_SN), int)]


async def save_checkup_card(
    repo: ConversationRepository,
    reader: ToolReader,
    contexts: RegisterContextRepository,
    room_sn: int,
    request: CheckupCardRequest,
    agent: ToolAgent | None = None,
) -> CheckupCardResult:
    """검사결과지 분석 결과 요약 AI 메시지 + 검사 수치 저장 확인 카드(카드는 저장 글 숨은 줄)
    - 검진기록 1건이면 카드에 채우고, 여럿이면 빈 칸으로 두고 최근 3건을 글로 보인다
    - Java 읽기가 실패하면 저장 없이 오류(502)"""
    if request.result is not CheckupResult.RECOGNIZED:
        text = CHECKUP_PREFIX + CHECKUP_MESSAGES[request.result]
        return CheckupCardResult(messages=[await repo.add_message(room_sn, ROLE_AI, text)])
    count = len(request.items)
    head = CHECKUP_PREFIX + (CHECKUP_COUNT.format(count=count) if count else CHECKUP_EMPTY)
    excluded = [name.strip() for name in request.excluded_artcl_nms if name.strip()]
    note = [CHECKUP_EXCLUDED.format(names=", ".join(excluded))] if excluded else []
    entry = tools.card_entry(INSPECTION_TOOL)
    card: ActionCard | None = None
    reason: CheckupNoCardReason | None = None
    lines = [head]
    if not count:
        lines += note
    elif entry is None:
        # Java 도구 목록에 저장 도구가 없음(백엔드 @AiTool 병합 전/스냅샷) : 본창으로 안내
        logger.info("검사 수치 저장 도구 없음: 카드 없이 안내")
        lines += [*note, CHECKUP_NO_TOOL]
    else:
        rows, skipped = _inspection_rows(entry, request.items)
        skip_note = [CHECKUP_SKIPPED.format(count=skipped)] if skipped else []
        records = await _checkup_records(reader, request.pet_sn) if rows else []
        if not rows:
            lines += [*note, CHECKUP_NO_ROWS]
        elif records is None:
            lines += [*note, CHECKUP_NO_TOOL]
        elif not records:
            pets = await contexts.get_pets()
            name = next((p.pet_nm for p in pets if p.pet_sn == request.pet_sn), None)
            pet = f"{name}의 " if name else ""
            lines += [*note, CHECKUP_NO_RECORD.format(pet=pet)]
            reason = CheckupNoCardReason.NO_CHECKUP
        else:
            values: dict = {INSPECTION_ROWS: rows}
            if len(records) == 1:
                values[CHECKUP_SN] = records[0][CHECKUP_SN]
            pets = await contexts.get_pets()
            card = action_card(entry, values, pets, [], request.pet_sn, request.pet_sn)
            shown = [f"- {_row_text(entry, row)}" for row in rows[:CHECKUP_SHOW_ROWS]]
            if len(rows) > CHECKUP_SHOW_ROWS:
                shown.append(CHECKUP_MORE_ROWS.format(count=len(rows) - CHECKUP_SHOW_ROWS))
            if card.pet_nm:
                lines[0] = CHECKUP_PREFIX + CHECKUP_PET_COUNT.format(pet=card.pet_nm, count=count)
            lines += [*shown, *skip_note, *note]
            if len(records) == 1:
                lines += [CHECKUP_ONE_RECORD.format(record=_record_text(records[0]))]
                lines += _missing_lines([card]) or [ACTION_ASK_CONFIRM]
            else:
                picks = records[:CHECKUP_SHOW_RECORDS]
                lines.append(CHECKUP_PICK_RECORD)
                lines += [f"{no}. {_record_text(r)}" for no, r in enumerate(picks, start=1)]
            logger.info("검사 수치 확인 카드: %d줄 검진기록 %d건", len(rows), len(records))
    text = await analysis_text(agent, lines[:1], lines[1:], card)
    saved = await repo.add_message(room_sn, ROLE_AI, with_card_line(text, _one(card)))
    return CheckupCardResult(messages=[_shown(saved)], action=card, no_card_reason=reason)


# 대화창 피부/눈 분석 결과 카드
# React가 skin-analyses/eye-analyses 결과를 보내면 요약 글 저장 + 지속 관찰 항목 확인 카드(ACTION)
OBSERVATION_TOOL = "draft_observation_item"
OBSERVATION_NAME = "obsrvArtclNm"
OBSERVATION_REGION = "obsrvRegnCd"
OBSERVATION_DT = "obsrvDt"
OBSERVATION_MEMO = "memoCn"
# 목록 파일(data/skin_lesions.yaml/eye_lesions.yaml)의 "이상 없음" 키 : 이것만이면 카드 없음
LESION_NORMAL = "normal"
# 눈 분석 : 부위 코드 이름(Java HLTG16), 눈 코드 추가 없이 얼굴
EYE_REGION_NAME = "얼굴"
LESION_TITLES = {LesionKind.SKIN: "피부", LesionKind.EYE: "눈"}
LESION_GRADES = {"OBSERVE": "지켜보기", "VISIT": "진료 권장", "URGENT": "빨리 진료"}
LESION_CONFIDENCES = {"HIGH": "높음", "MEDIUM": "보통"}
LESION_MESSAGES = {
    LesionResult.NOT_PET_SKIN: "반려동물 {title} 사진이 아니에요",
    LesionResult.NOT_PET_EYE: "반려동물 {title} 사진이 아니에요",
    LesionResult.UNCLEAR: "사진으로 판단하기 어려워요",
    LesionResult.ERROR: "일시적인 오류로 분석하지 못했어요",
    LesionResult.CANCELED: "취소했어요",
}
# 물음 틀 문장 대신 알림(분석한 사진을 붙인다는 정보는 남김)
LESION_ASK = "{pet}지속 관찰 항목으로 남기면 분석한 사진도 함께 저장해요."
LESION_EYE_REGION = "부위는 얼굴로 골라 두었어요. 왼쪽 눈인지 오른쪽 눈인지 말해 주시면 적을게요."
LESION_NO_TOOL = "건강기록의 지속 관찰에서 직접 남길 수 있어요."
# 이미 관찰 중인 항목 : 자동으로 바꾸지 않고 회원이 이름으로 고름
OBSERVATION_LIST_TOOL = "list_observation_items"
OBSERVATION_STATUS = "obsrvSttsCd"
OBSERVATION_ONGOING = "관찰중"
OBSERVATION_SHOW_ITEMS = 3
LESION_ONGOING_HEAD = "이미 관찰 중인 항목이 있어요."
LESION_ONGOING_ASK = "이미 관찰 중인 항목에 기록을 더하려면 '{name}에 추가해 줘'처럼 말해 주세요."


def _lesion_memo(request: LesionCardRequest, title: str, limit: int | None) -> str:
    # "피부 분석 참고: 탈모(높음)/비듬(보통), 진료 권장, 규칙 -draft"
    found = "·".join(
        f"{f.lesion_nm}({LESION_CONFIDENCES[f.cnfdnc]})"
        for f in request.findings
        if f.lesion_cd != LESION_NORMAL
    )
    parts = [f"{title} 분석 참고: {found}", LESION_GRADES[request.grade or "OBSERVE"]]
    # ruleVersion은 회원 메모에 보이지 않게 로그에만 남김
    memo = ", ".join(parts)
    return memo[:limit] if limit else memo


def _region_code(entry: "catalog.CatalogEntry", name: str) -> str | None:
    # 부위 코드는 Java 도구 목록에서 이름으로(코드 값 하드코딩 없음)
    param = entry.params.get(OBSERVATION_REGION)
    codes = param.codes if param is not None else None
    return next((c.cd for c in codes or [] if c.nm == name), None)


def _ongoing_text(item: dict) -> str:
    # "흰자 충혈 (얼굴 왼쪽 눈/11월 24일)" : 부위/최근 관찰일이 없으면 뺌
    region = " ".join(
        str(item[key]) for key in ("obsrvRegnCdNm", "obsrvRegnDtlNm") if item.get(key)
    )
    parts = [region] if region else []
    last = item.get("lastCycle")
    seen = last.get("obsrvDt") if isinstance(last, dict) else None
    try:
        day = datetime.fromisoformat(str(seen))
        parts.append(f"{day.month}월 {day.day}일")
    except ValueError:
        pass
    name = str(item["obsrvArtclNm"])
    return f"{name} ({'·'.join(parts)})" if parts else name


async def _ongoing_items(reader: ToolReader, pet_sn: int) -> list[dict]:
    """그 아이의 관찰 중인 항목(list_observation_items). 도구 없음/읽기 실패면 빈 목록"""
    entry = tools.read_entry(OBSERVATION_LIST_TOOL)
    if entry is None:
        return []
    request = catalog.read_request(entry, {}, pet_sn)
    if request is None:
        return []
    path, query = request
    status = entry.params.get(OBSERVATION_STATUS)
    code = next(
        (c.cd for c in (status.codes if status else None) or [] if c.nm == OBSERVATION_ONGOING),
        None,
    )
    if code is not None:
        query = query | {OBSERVATION_STATUS: code}
    try:
        data = await reader.read(path, query)
    except (AppError, BackendError) as error:
        logger.info("관찰 중인 항목 읽기 실패: %s", type(error).__name__)
        return []
    rows = data.get("content") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    return [
        row
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("obsrvArtclNm"), str)
        and row["obsrvArtclNm"].strip()
        and (code is None or row.get(OBSERVATION_STATUS) in (None, code))
    ]


async def save_lesion_card(
    repo: ConversationRepository,
    reader: ToolReader,
    contexts: RegisterContextRepository,
    room_sn: int,
    request: LesionCardRequest,
    agent: ToolAgent | None = None,
) -> LesionCardResult:
    """피부/눈 분석 결과 요약 AI 메시지 + 지속 관찰 항목 확인 카드(카드는 저장 글 숨은 줄)"""
    title = LESION_TITLES[request.kind]
    prefix = f"{title} 분석 — "
    if request.rslt is not LesionResult.ANALYZED:
        lines = [prefix + LESION_MESSAGES[request.rslt].format(title=title)]
        if request.rslt in (LesionResult.ERROR, LesionResult.CANCELED):
            return LesionCardResult(messages=[await repo.add_message(room_sn, ROLE_AI, lines[0])])
        lines += [*request.guide, *([request.notice] if request.notice else [])]
        saved = await repo.add_message(room_sn, ROLE_AI, "\n".join(lines))
        return LesionCardResult(messages=[saved])
    lines = [prefix + LESION_GRADES[request.grade]]
    lines += [f"- {f.lesion_nm} (확신도 {LESION_CONFIDENCES[f.cnfdnc]})" for f in request.findings]
    lines += [*request.guide, *([request.notice] if request.notice else [])]
    # 등급 줄/병변 줄/안내/고지는 그대로, 그 뒤 카드 안내만 LLM 글
    facts = len(lines)
    lesions = [f for f in request.findings if f.lesion_cd != LESION_NORMAL]
    entry = tools.card_entry(OBSERVATION_TOOL)
    card: ActionCard | None = None
    if lesions and entry is None:
        logger.info("관찰 항목 등록 도구 없음: 카드 없이 안내")
        lines.append(LESION_NO_TOOL)
    elif lesions:
        params = entry.params
        name_limit = params[OBSERVATION_NAME].max_length if OBSERVATION_NAME in params else None
        memo_param = params.get(OBSERVATION_MEMO)
        name = lesions[0].lesion_nm
        values: dict = {
            OBSERVATION_NAME: name[:name_limit] if name_limit else name,
            OBSERVATION_DT: rules.now_kst()
            .replace(second=0, microsecond=0, tzinfo=None)
            .isoformat(),
        }
        if memo_param is not None:
            values[OBSERVATION_MEMO] = _lesion_memo(request, title, memo_param.max_length)
        region = _region_code(entry, EYE_REGION_NAME) if request.kind is LesionKind.EYE else None
        if region is not None:
            values[OBSERVATION_REGION] = region
        pets = await contexts.get_pets()
        card = action_card(entry, values, pets, [], request.pet_sn, request.pet_sn)
        pet = f"{card.pet_nm}의 " if card.pet_nm else ""
        lines.append(LESION_ASK.format(pet=pet))
        if region is not None:
            lines.append(LESION_EYE_REGION)
        ongoing = await _ongoing_items(reader, request.pet_sn)
        if ongoing:
            lines.append(LESION_ONGOING_HEAD)
            lines += [f"- {_ongoing_text(item)}" for item in ongoing[:OBSERVATION_SHOW_ITEMS]]
            lines.append(LESION_ONGOING_ASK.format(name=ongoing[0]["obsrvArtclNm"]))
        # 사진 칸 : 카드에서 분석한 사진을 붙이므로 말로 묻지 않음(_missing_lines가 뺌)
        lines += _missing_lines([card]) or [ACTION_ASK_CONFIRM]
        logger.info(
            "관찰 항목 확인 카드: %s 병변 %d개 규칙 %s",
            request.kind,
            len(lesions),
            request.rule_version,
        )
    text = await analysis_text(agent, lines[:facts], lines[facts:], card)
    saved = await repo.add_message(room_sn, ROLE_AI, with_card_line(text, _one(card)))
    return LesionCardResult(messages=[_shown(saved)], action=card)
