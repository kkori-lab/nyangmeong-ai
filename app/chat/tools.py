"""[AI 매니저 도구]
- 도구 설명 정본 : data/tool_prompts.yaml, 등록 도구(draft_*)의 칸은 Java 도구 목록(catalog)
- CARD 도구 : 확인 카드(ACTION, 2단계 쓰기),
  navigate/search_guide/run_card/drop_card/decline은 Java API가 아닌 Python 도구(builtin)
- LLM은 도구와 인자만 고르고 인자는 여기서 다시 검증(매핑표, 안내서, 공통코드)
"""

from dataclasses import dataclass
from functools import lru_cache

from pydantic import BaseModel, ValidationError

from app.chat import catalog, rules

NAVIGATE = "navigate"
SEARCH_GUIDE = "search_guide"
DRAFT_SCHEDULE = "draft_schedule"
DRAFT_CARE_ITEM = "draft_care_item"
DECLINE = "decline"
# 떠 있는 확인 카드 실행/버리기 : 확인/취소 말은 정규식 대신 도구 고르기 LLM이 정함
RUN_CARD = "run_card"
DROP_CARD = "drop_card"
CARD_REPLY_TOOLS = frozenset({RUN_CARD, DROP_CARD})
REGISTER_TOOLS = frozenset({DRAFT_SCHEDULE, DRAFT_CARE_ITEM})
# 프로그래밍식 도구 호출 시험 : 코드 실행 도구 버전, 읽기 도구를 코드에서만/둘 다
CODE_CALLER = "code_execution_20260120"
PTC_CODE = "code"
PTC_BOTH = "both"


class Navigate(BaseModel):
    screen_num: int
    # 이동 안내 글 : 없거나 화면명이 없으면 서버 고정 글
    message: str | None = None


class SearchGuide(BaseModel):
    chunk_id: str | None = None


class Decline(BaseModel):
    unclear: bool = False
    # 안내 글 (길이 상한 없음) : LLM 스키마에서만 필수, 빠지면 unclear대로 고정 글
    message: str | None = None


class RunCard(BaseModel):
    pass


class DropCard(BaseModel):
    pass


BUILTIN_MODELS: dict[str, type[BaseModel]] = {
    NAVIGATE: Navigate,
    SEARCH_GUIDE: SearchGuide,
    RUN_CARD: RunCard,
    DROP_CARD: DropCard,
    DECLINE: Decline,
}

# 기동 때 받은 도구 목록(app/main.py lifespan). 없으면 builtin 도구만 사용
_catalog: catalog.Catalog | None = None


def use_catalog(value: catalog.Catalog | None) -> None:
    global _catalog
    _catalog = value


def active_catalog() -> catalog.Catalog | None:
    return _catalog


def _schema(name: str, model: type[BaseModel]) -> dict:
    # 설명은 description 칸에만 : 스키마 안 제목/설명 중복 제거
    schema = model.model_json_schema()
    schema.pop("title", None)
    schema.pop("description", None)
    for param, prop in schema.get("properties", {}).items():
        prop.pop("title", None)
        prop.pop("default", None)
        prop["description"] = catalog.builtin_param_description(name, param)
    return schema


@lru_cache(maxsize=8)
def _builtin_definition(name: str, table: tuple[rules.RouteRow, ...]) -> dict:
    # 매핑표가 같으면 같은 정의 : system과 함께 캐시
    schema = _schema(name, BUILTIN_MODELS[name])
    props = schema.get("properties", {})
    if name == NAVIGATE:
        props["screen_num"]["enum"] = [row.no for row in table if row.routable]
    if name == DECLINE:
        # 글은 LLM에 필수로 보이고 서버 검사는 선택 : 빠져도 범위 밖/판단 못 함 구분은 남김
        description = props["message"]["description"]
        props["message"] = {"type": "string", "minLength": 1, "description": description}
        schema["required"] = [*schema.get("required", []), "message"]
    if name == SEARCH_GUIDE:
        props["chunk_id"]["anyOf"] = [
            {"type": "string", "enum": [chunk.id for chunk in rules.guide_chunks()]},
            {"type": "null"},
        ]
    return {"name": name, "description": catalog.builtin_description(name), "input_schema": schema}


def tool_definitions(ptc: str | None = None) -> tuple[dict, ...]:
    # 순서 고정(캐시 앞부분) : navigate, search_guide, Java 목록 도구, run_card, drop_card, decline
    # run_card/drop_card는 카드가 없을 때도 싣는다 : 턴마다 도구 목록이 바뀌면 캐시가 깨짐
    # ptc : 프로그래밍식 도구 호출 시험, 읽기 도구에만 allowed_callers, 끝에 코드 실행
    entries = _catalog.entries.values() if _catalog is not None else ()
    table = rules.routing_table()
    base = (
        _builtin_definition(NAVIGATE, table),
        _builtin_definition(SEARCH_GUIDE, table),
        *(entry.definition for entry in entries),
        _builtin_definition(RUN_CARD, table),
        _builtin_definition(DROP_CARD, table),
        _builtin_definition(DECLINE, table),
    )
    if ptc is None:
        return base
    callers = [CODE_CALLER] if ptc == PTC_CODE else ["direct", CODE_CALLER]
    return (
        *(
            {**d, "allowed_callers": callers} if read_entry(d["name"]) is not None else d
            for d in base
        ),
        {"type": CODE_CALLER, "name": "code_execution"},
    )


def _routable_rows() -> list[rules.RouteRow]:
    return [row for row in rules.routing_table() if row.routable]


def screen_list() -> str:
    # 시스템 프롬프트의 화면 목록 : 번호. 화면명: 키워드
    return "\n".join(f"{row.no}. {row.name}: {', '.join(row.keywords)}" for row in _routable_rows())


def route_row(call: "ToolCall") -> rules.RouteRow | None:
    # FN-AIM-004-08 : 매핑표의 라우팅 가능 행만 인정
    if not isinstance(call.args, Navigate):
        return None
    return next((row for row in _routable_rows() if row.no == call.args.screen_num), None)


@dataclass(frozen=True)
class Said:
    """[쓰기 도구를 고른 LLM의 판정] catalog.WRITE_FLAGS
    - run_now : 확인 없이 바로 하라고 함, 서버 막기(빈 칸, 삭제 동사, 제안 물음)를 넘으면 실행
    - then_more : 이 쓰기 뒤 같은 메시지에 남은 일이 있음, 바로 실행이면 done.pending
    """

    run_now: bool = False
    then_more: bool = False


@dataclass(frozen=True)
class ToolCall:
    """LLM이 고른 도구와 검증한 인자. 검증 실패면 args None"""

    name: str
    args: BaseModel | None
    # Anthropic tool_use 블록 id/원 인자 : 서버 도구의 tool_result 응답용
    use_id: str = ""
    raw: dict | None = None
    # 쓰기 도구의 판정 칸(run_now, then_more), 읽기/builtin 도구는 늘 기본값
    said: Said = Said()


def parse(name: str, raw: dict, use_id: str = "") -> ToolCall:
    entry = _catalog.entries.get(name) if _catalog is not None else None
    model = BUILTIN_MODELS.get(name) or (entry.model if entry is not None else None)
    if model is None:
        return ToolCall(name, None, use_id, raw)
    said = Said()
    values = raw
    if entry is not None and entry.kind != "READ" and isinstance(raw, dict):
        # 판정 칸은 검증 모델 밖 : 꺼내서 ToolCall.said로(true만 참)
        said = Said(raw.get(catalog.RUN_NOW) is True, raw.get(catalog.THEN_MORE) is True)
        values = {key: value for key, value in raw.items() if key not in catalog.WRITE_FLAGS}
    try:
        args = model.model_validate(values)
    except ValidationError:
        return ToolCall(name, None, use_id, raw, said)
    if entry is not None:
        # 도구 흐름의 코드 값은 Java 목록 코드로 검사 : 틀린 칸만 비움
        args = catalog.clean_codes(entry, args)
    call = ToolCall(name, args, use_id, raw, said)
    if name == NAVIGATE and route_row(call) is None:
        return ToolCall(name, None, use_id, raw)
    return call


def register_values(call: ToolCall) -> dict:
    # FN-AIM-012-03 : 도구 인자도 AI 출력이라 같은 재검증, 틀린 칸은 비움
    if call.name not in REGISTER_TOOLS or call.args is None:
        return {}
    return rules.clean_ai_fields(call.args.model_dump(exclude_none=True)).values()


def register_missing(name: str | None, values: dict) -> list[str] | None:
    # FN-AIM-012-05 : 도구 흐름의 빈 칸은 Java 필수/requiredIf로, 목록에 없으면 None(손 규칙)
    entry = _catalog.entries.get(name) if _catalog is not None and name else None
    return catalog.missing_llm(entry, values) if entry is not None else None


def read_entry(name: str) -> catalog.CatalogEntry | None:
    entry = _catalog.entries.get(name) if _catalog is not None else None
    return entry if entry is not None and entry.kind == "READ" else None


def card_entry(name: str | None) -> catalog.CatalogEntry | None:
    # 2단계 쓰기 : 확인 카드(ACTION) 도구, 등록 카드 2개(일정, 케어 항목) 포함
    entry = _catalog.entries.get(name) if _catalog is not None and name else None
    if entry is None or entry.kind != "CARD":
        return None
    return entry


def guide_ids(call: ToolCall, text: str) -> list[str]:
    # FN-AIM-002-02 : LLM이 고른 목차 청크를 앞에, M1 키워드 색인 결과를 뒤에(최대 3개)
    picked_id = call.args.chunk_id if isinstance(call.args, SearchGuide) else None
    return rules.merge_guide(picked_id, text)
