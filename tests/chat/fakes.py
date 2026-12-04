import asyncio
import functools
import json
import re
from collections.abc import AsyncIterator
from datetime import date

from app.chat import catalog, rules, tools
from app.chat.clients import (
    FOLLOW_ROUNDS,
    ClassifyError,
    ReadMore,
    ScopeVerdict,
    ToolDecision,
    with_notes,
)
from app.core.backend import external_error

TITLE_LENGTH = 30
# service.CARDS_NOTE 앞부분 (service를 import하면 순환)
CARDS_NOTE_HEAD = "\n\n(대화창에 아직 실행하지 않은 확인 카드가 떠 있음: "
# 검사 수치 저장 확인 카드
INSPECTION_TOOL = "draft_inspection_values"
RECEIPT_TOOL = "draft_receipt_save"
# 기본 가짜 도구 고르기가 질문으로 보는 표현
QUESTION = re.compile(r"[?？]|뭐|왜|어떻게|알려|어때|될까|되나|나요|까요")

# [가짜 쓰기 판정] 실제 도구 고르기 LLM이 쓰기 도구 인자 run_now/then_more를 채우는 것을 흉내
# 앱에서 지운 옛 문장 규칙(commands_now, agent_command, agent_pending)을 테스트 쪽 가짜 LLM으로 옮김
# 테스트가 raw에 두 칸을 주면 그 값을 씀
_RUN_HA = r"(등록|수정|변경|저장|추가|기록|체크|완료|삭제|구매|지정|수락|거절|종료)"
_RUN_EO = r"(바꿔|바꾸어|고쳐|넣어|적어|남겨|지워|없애|올려|잡아|만들어)"
_RUN_ASK = r"(해줄래|해줄래요|해주실래요|줄래|줄래요|주실래요)"
_RUN_HA_TAIL = rf"(해줘|해줘요|해주세요|해주라|해둬|해놔|해|해요|하자|ㄱ|{_RUN_ASK})"
_RUN_EO_TAIL = rf"(줘|줘요|주세요|주라|둬|놔|요|{_RUN_ASK})?"
_RUN_BUY = rf"사(줘|줘요|주세요|주라|{_RUN_ASK})"
_RUN_NOW = re.compile(rf"(?:{_RUN_HA}{_RUN_HA_TAIL}|{_RUN_EO}{_RUN_EO_TAIL}|{_RUN_BUY}|기록)$")
_RUN_ASKING = re.compile(rf"{_RUN_ASK}$")
_AGENT_LINK = (
    r"(하고|한\s*뒤|한\s*다음|하고\s*나서|그리고|고\s*나서|만들고|넣고|바꾸고|고치고|지우고|잡고)"
)
_AGENT_MORE = re.compile(
    _AGENT_LINK
    + r".*(알려|확인|비교|보여|봐|어때|어떤지|얼마|늘었|줄었|넣어|추가|등록|기록|만들어|바꿔|수정)"
)
_AGENT_ASK = re.compile(_AGENT_LINK + r".*(알려|확인|비교|보여|봐|어때|어떤지|얼마|늘었|줄었)")
_AGENT_COMMAND = re.compile(
    r"(기록하|등록하|추가하|수정하|변경하|삭제하|체크하|저장하|만들|넣|바꾸|고치|지우|잡)고"
)
_DONE_NOTE = "- 실행 완료:"


def _compact(text: str) -> str:
    return re.sub(r"[\s.!~?ㅎㅋ^]+", "", text)


def fake_run_now(text: str) -> bool:
    """가짜 LLM run_now : 쓰기 명령형 문장, 또는 쓰기 동사 뒤 다른 일이 이어지는 명령"""
    compact = _compact(text)
    command = _RUN_NOW.search(compact) is not None
    if not command:
        command = (
            _AGENT_COMMAND.search(compact) is not None and _AGENT_MORE.search(text) is not None
        )
    if not command:
        return False
    return not text.rstrip().endswith("?") or _RUN_ASKING.search(compact) is not None


def fake_then_more(text: str, executed: int) -> bool:
    """가짜 LLM then_more : 쓰기 뒤 묻는 말이 있거나 문장의 쓰기 동사가 executed보다 많음"""
    if _AGENT_MORE.search(text) is None:
        return False
    return _AGENT_ASK.search(text) is not None or rules.write_count(text) > executed


def user_text(messages: list[dict]) -> str:
    """도구 고르기 메시지의 회원 말 : 떠 있는 카드 알림/이어 가기 진행 기록을 뗀 마지막 회원 글"""
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message["content"]
        blocks = (
            [content]
            if isinstance(content, str)
            else [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
        )
        for block in blocks:
            text = said_text(block).split(rules.AGENT_NOTES_HEAD, 1)[0].strip()
            if text:
                return text
    return ""


def _executed(messages: list[dict]) -> int:
    # 이어 가기 진행 기록의 실행 완료 줄 + 이 턴 회원 글 뒤 이미 고른 쓰기 도구 수
    done = 0
    picked = 0
    for message in messages:
        content = message.get("content")
        texts = (
            [content]
            if isinstance(content, str)
            else [
                b.get("text", "")
                for b in content or []
                if isinstance(b, dict) and b.get("type") == "text"
            ]
        )
        done += sum(text.count(_DONE_NOTE) for text in texts)
        if message.get("role") == "assistant" and isinstance(content, (list, tuple)):
            picked += sum(
                1
                for b in content
                if isinstance(b, dict)
                and b.get("type") == "tool_use"
                and tools.card_entry(b.get("name")) is not None
            )
    return done + picked


def judged_raw(name: str | None, raw: dict, messages: list[dict]) -> dict:
    """쓰기 도구 원 인자에 가짜 LLM 판정 칸을 채움(테스트가 준 값이 있으면 그대로)"""
    if name is None or tools.card_entry(name) is None:
        return raw
    if catalog.RUN_NOW in raw and catalog.THEN_MORE in raw:
        return raw
    text = user_text(messages)
    executed = _executed(messages) + 1
    return {
        catalog.RUN_NOW: fake_run_now(text),
        catalog.THEN_MORE: fake_then_more(text, executed),
        **raw,
    }


class FakeTitleGenerator:
    """LLM 없이 첫 메시지 앞부분을 제목으로 사용. 요약은 답변 앞부분, 받은 질문/답변 기록"""

    def __init__(self) -> None:
        self.summaries: list[tuple[str, str]] = []

    async def generate(self, first_message: str) -> str:
        return first_message.strip()[:TITLE_LENGTH]

    async def summarize(self, question: str, answer: str) -> str:
        self.summaries.append((question, answer))
        return f"요약 {answer.strip()}"[:TITLE_LENGTH]


class FakeRegisterExtractor:
    """아무 칸도 채우지 않음(빈 칸은 되물음)"""

    async def extract(self, text: str, today: date) -> dict:
        return {}


async def _chunks(texts) -> AsyncIterator[str]:
    for text in texts:
        yield text


class FakeToolAgent:
    """[가짜 도구 고르기 LLM]
    - tool/raw : 고를 도구와 원 인자, texts : 도구 대신 글 답변, fail : ClassifyError
    - follow_tool/follow_raw : 결과를 받은 뒤 한 번 더 고를 도구(follow가 있을 때만)
    - follows : 결과 뒤 차례로 고를 (도구, 원 인자) 목록. 실제처럼 결과가 ReadMore일 때만
      다음 것을 고르고 FOLLOW_ROUNDS번까지 (follow_tool이 있으면 그 하나로)
    - 받은 호출(decides)과 서버 도구 결과(results, 두 번째 결과 포함) 기록"""

    def __init__(
        self,
        tool: str | None = None,
        raw: dict | None = None,
        texts: tuple[str, ...] | None = None,
        fail: bool = False,
        answer_chunks: tuple[str, ...] = ("안내서대로 ", "답할게요."),
        follow_tool: str | None = None,
        follow_raw: dict | None = None,
        follows: tuple[tuple[str, dict], ...] = (),
        scope_out: bool = False,
        scope_message: str | None = None,
        scope_fail: bool = False,
        scope_delay: float = 0,
        scope_unclear: bool = False,
        card_reply: str | list[str | None] | None = None,
        card_delay: float = 0,
        card_echo: bool = True,
    ) -> None:
        self.tool = tool
        self.raw = raw or {}
        self.texts = texts
        self.fail = fail
        self.answer_chunks = answer_chunks
        self.follow_tool = follow_tool
        self.follow_raw = follow_raw or {}
        self.follows = ((follow_tool, self.follow_raw),) if follow_tool is not None else follows
        self.decides: list[tuple[list[dict], date]] = []
        self.results: list[str | None] = []
        # 이어 가기(agent-continue)로 받은 진행 기록
        self.resumes: list[str] = []
        # 바로 답 범위 판정 : 기본은 범위 안. scope_out이면 범위 밖, scope_fail이면 장애(None)
        self.scope_out = scope_out
        self.scope_message = scope_message
        self.scope_fail = scope_fail
        self.scope_delay = scope_delay
        # 뜻 모를 입력 : scope_unclear면 unclear 판정
        self.scope_unclear = scope_unclear
        self.scopes: list[list[dict]] = []
        # 쓰기 카드 글 : card_reply가 없으면 초안을 그대로 돌려줌(card_echo).
        # 받은 (초안, 카드, 바로 실행) 기록. 목록이면 부를 때마다 차례로(다시 쓰기용).
        # card_echo=False면 장애(None)
        self.card_reply = card_reply
        self.card_echo = card_echo
        self.card_delay = card_delay
        self.card_texts: list[tuple[str, list[dict], bool]] = []
        # 받은 지시(note) : None이면 카드 글 기본 지시
        self.card_notes: list[str | None] = []

    async def decide(self, messages: list[dict], max_tokens: int, today: date) -> ToolDecision:
        self.decides.append((messages, today))
        if self.fail:
            raise ClassifyError("api_error")
        if self.texts is not None:
            return ToolDecision(text=_chunks(self.texts))
        if self.tool is None:
            return ToolDecision()
        raw = judged_raw(self.tool, self.raw, messages)
        use = {"type": "tool_use", "id": "toolu_1", "name": self.tool, "input": raw}
        return ToolDecision(call=tools.parse(self.tool, raw, "toolu_1"), content=(use,))

    async def answer(
        self,
        messages: list[dict],
        decision: ToolDecision,
        result: str,
        max_tokens: int,
        today,
        follow=None,
    ) -> AsyncIterator[str]:
        self.results.append(result)
        if follow is not None:
            for round_no, (name, raw) in enumerate(self.follows[:FOLLOW_ROUNDS], start=2):
                call = tools.parse(name, judged_raw(name, raw, messages), f"toolu_{round_no}")
                second = await follow(call)
                self.results.append(second)
                if not isinstance(second, ReadMore):
                    break
        for chunk in self.answer_chunks:
            yield chunk

    async def scope(self, messages: list[dict]) -> ScopeVerdict | None:
        self.scopes.append(messages)
        if self.scope_delay:
            await asyncio.sleep(self.scope_delay)
        if self.scope_fail:
            return None
        if self.scope_unclear:
            return ScopeVerdict(False, self.scope_message, unclear=True)
        if self.scope_out:
            return ScopeVerdict(False, self.scope_message)
        return ScopeVerdict(True)

    async def card_text(
        self,
        messages: list[dict],
        draft: str,
        cards: list[dict],
        run: bool,
        note: str | None = None,
    ) -> str | None:
        self.card_texts.append((draft, cards, run))
        self.card_notes.append(note)
        if self.card_delay:
            await asyncio.sleep(self.card_delay)
        if isinstance(self.card_reply, list):
            return self.card_reply.pop(0) if self.card_reply else None
        if self.card_reply is None and self.card_echo:
            return draft
        return self.card_reply

    async def resume(
        self, messages: list[dict], notes: str, max_tokens: int, today: date
    ) -> ToolDecision:
        # 이어 가기 : 진행 기록을 남기고 실제처럼 붙인 메시지로 decide
        self.resumes.append(notes)
        return await self.decide(with_notes(messages, notes), max_tokens, today)


class FakeCardReplyAgent(FakeToolAgent):
    """[가짜 카드 확인/취소 고르기] 카드가 떠 있는 턴
    - 마지막 회원 말이 확인 말(동사 확인 말 포함)이면 run_card, 취소 말이면 drop_card
    - 그 밖 : 도구도 글도 없음(폴백)"""

    async def decide(self, messages: list[dict], max_tokens: int, today: date) -> ToolDecision:
        self.decides.append((messages, today))
        return card_reply(said_text(messages[-1]["content"]))


def said_text(content: str) -> str:
    # 도구 고르기 마지막 메시지에서 서버가 붙인 떠 있는 카드 알림을 뗀 회원 말
    return content.split(CARDS_NOTE_HEAD, 1)[0]


def card_reply(text: str) -> ToolDecision:
    # 확인 말(동사 확인 말 포함)이면 run_card, 취소 말이면 drop_card, 그 밖은 도구 없음
    reply = rules.action_reply_kind(text)
    said = rules.says_card_verb(text) or rules.says_delete(text) or rules.says_proceed(text)
    if reply == rules.ACTION_CANCEL:
        name = tools.DROP_CARD
    elif reply == rules.ACTION_CONFIRM or said:
        name = tools.RUN_CARD
    else:
        return ToolDecision()
    use = {"type": "tool_use", "id": "toolu_1", "name": name, "input": {}}
    return ToolDecision(call=tools.parse(name, {}, "toolu_1"), content=(use,))


class FakeBasicToolAgent(FakeToolAgent):
    """[기본 가짜 도구 고르기] 테스트가 따로 끼우지 않을 때
    - 키워드에 걸린(rules.match_route) 질문꼴이 아닌 글 : 그 화면으로 navigate
    - 질문꼴 글 : 받은 컨텍스트 크기를 알리는 고정 글로 바로 답(몇 조각)
    - 그 밖 : 도구도 글도 없음(폴백)"""

    async def decide(self, messages: list[dict], max_tokens: int, today: date) -> ToolDecision:
        self.decides.append((messages, today))
        if self.fail:
            raise ClassifyError("api_error")
        text = said_text(messages[-1]["content"])
        row = rules.match_route(text)
        if row is not None and not QUESTION.search(text):
            raw = {"screen_num": row.no}
            use = {"type": "tool_use", "id": "toolu_1", "name": tools.NAVIGATE, "input": raw}
            return ToolDecision(call=tools.parse(tools.NAVIGATE, raw, "toolu_1"), content=(use,))
        if QUESTION.search(text):
            return ToolDecision(text=self.reply(messages, max_tokens))
        # 확인/취소 말 : 카드가 떠 있으면 실행/버리기, 없으면 서버가 폴백
        return card_reply(text)

    def reply(self, messages: list[dict], max_tokens: int) -> AsyncIterator[str]:
        # 바로 답 글 : 테스트가 조각/실패를 바꿀 때 덮어씀
        return _chunks(("(가짜 답변) ", f"대화 메시지 {len(messages)}개를 받았습니다."))


# 가짜 Java 도구 목록 : 스냅샷 구조 + 공통코드 값
# 코드 값은 백엔드 로컬 GET /internal/ai/tools 응답 기준
FAKE_CODES: dict[str, list[dict]] = {
    "HLTG19": [
        {"cd": "HLTC0057", "nm": "병원"},
        {"cd": "HLTC0058", "nm": "미용·목욕"},
        {"cd": "HLTC0059", "nm": "케어·투약"},
        {"cd": "HLTC0060", "nm": "기타"},
    ],
    "HLTG01": [
        {"cd": "HLTC0001", "nm": "정기검진"},
        {"cd": "HLTC0002", "nm": "예방접종"},
        {"cd": "HLTC0003", "nm": "질병진료"},
        {"cd": "HLTC0004", "nm": "검사"},
        {"cd": "HLTC0005", "nm": "기타 진료"},
    ],
    "HLTG13": [{"cd": "HLTC0036", "nm": "일상관리"}, {"cd": "HLTC0037", "nm": "정기관리"}],
    "HLTG15": [
        {"cd": "HLTC0038", "nm": "1주"},
        {"cd": "HLTC0039", "nm": "2주"},
        {"cd": "HLTC0040", "nm": "한달"},
        {"cd": "HLTC0041", "nm": "1년"},
        {"cd": "HLTC0042", "nm": "직접입력"},
    ],
    "HLTG21": [
        {"cd": "HLTC0079", "nm": "보라"},
        {"cd": "HLTC0080", "nm": "초록"},
        {"cd": "HLTC0081", "nm": "빨강"},
        {"cd": "HLTC0082", "nm": "파랑"},
        {"cd": "HLTC0083", "nm": "회색"},
    ],
    "HLTG22": [
        {"cd": "HLTC0065", "nm": "직접 등록"},
        {"cd": "HLTC0066", "nm": "검진기록 연동"},
        {"cd": "HLTC0067", "nm": "AI 생성"},
    ],
    "HLTG06": [
        {"cd": "HLTC0010", "nm": "복용중"},
        {"cd": "HLTC0011", "nm": "종료"},
    ],
    "HLTG09": [
        {"cd": "HLTC0014", "nm": "체중"},
        {"cd": "HLTC0015", "nm": "식사량"},
        {"cd": "HLTC0016", "nm": "음수량"},
        {"cd": "HLTC0017", "nm": "배변상태"},
        {"cd": "HLTC0018", "nm": "산책"},
    ],
    "HLTG12": [
        {"cd": "HLTC0024", "nm": "WBC"},
        {"cd": "HLTC0025", "nm": "RBC"},
        {"cd": "HLTC0026", "nm": "HGB"},
        {"cd": "HLTC0027", "nm": "HCT"},
        {"cd": "HLTC0028", "nm": "PLT"},
        {"cd": "HLTC0029", "nm": "BUN"},
        {"cd": "HLTC0030", "nm": "CREA"},
        {"cd": "HLTC0031", "nm": "ALT"},
        {"cd": "HLTC0032", "nm": "AST"},
        {"cd": "HLTC0033", "nm": "ALP"},
        {"cd": "HLTC0034", "nm": "GLU"},
        {"cd": "HLTC0078", "nm": "SDMA"},
        {"cd": "HLTC0035", "nm": "직접입력"},
    ],
    "HLTG18": [
        {"cd": "HLTC0055", "nm": "관찰중"},
        {"cd": "HLTC0056", "nm": "종료"},
    ],
    "HLTG10": [
        {"cd": "HLTC0019", "nm": "정상"},
        {"cd": "HLTC0020", "nm": "딱딱함"},
        {"cd": "HLTC0021", "nm": "무름"},
        {"cd": "HLTC0022", "nm": "설사"},
        {"cd": "HLTC0023", "nm": "변비"},
    ],
    "MYPG05": [
        {"cd": "MYPC0012", "nm": "병원"},
        {"cd": "MYPC0013", "nm": "사료"},
        {"cd": "MYPC0014", "nm": "간식"},
        {"cd": "MYPC0015", "nm": "용품"},
        {"cd": "MYPC0016", "nm": "미용"},
        {"cd": "MYPC0017", "nm": "돌봄"},
        {"cd": "MYPC0018", "nm": "기타"},
    ],
    "MYPG06": [
        {"cd": "MYPC0019", "nm": "직접입력"},
        {"cd": "MYPC0020", "nm": "OCR"},
    ],
    "HLTG16": [
        {"cd": "HLTC0043", "nm": "머리"},
        {"cd": "HLTC0044", "nm": "얼굴"},
        {"cd": "HLTC0045", "nm": "목"},
        {"cd": "HLTC0046", "nm": "등"},
        {"cd": "HLTC0047", "nm": "배"},
        {"cd": "HLTC0048", "nm": "앞다리"},
        {"cd": "HLTC0049", "nm": "뒷다리"},
        {"cd": "HLTC0050", "nm": "꼬리"},
        {"cd": "HLTC0051", "nm": "기타"},
    ],
    "HLTG17": [
        {"cd": "HLTC0052", "nm": "작아짐"},
        {"cd": "HLTC0053", "nm": "그대로"},
        {"cd": "HLTC0054", "nm": "커짐"},
    ],
    "PETG01": [
        {"cd": "PETC0001", "nm": "강아지"},
        {"cd": "PETC0002", "nm": "고양이"},
    ],
    "PETG02": [
        {"cd": "PETC0003", "nm": "수컷"},
        {"cd": "PETC0004", "nm": "암컷"},
    ],
    "PETG03": [
        {"cd": "PETC0005", "nm": "검정"},
        {"cd": "PETC0006", "nm": "흰색"},
        {"cd": "PETC0007", "nm": "갈색"},
        {"cd": "PETC0008", "nm": "크림"},
        {"cd": "PETC0009", "nm": "회색"},
        {"cd": "PETC0010", "nm": "블랙탄"},
        {"cd": "PETC0011", "nm": "얼룩"},
        {"cd": "PETC0012", "nm": "브린들"},
        {"cd": "PETC0013", "nm": "삼색"},
        {"cd": "PETC0014", "nm": "고등어"},
        {"cd": "PETC0015", "nm": "치즈"},
        {"cd": "PETC0016", "nm": "턱시도"},
        {"cd": "PETC0028", "nm": "황색"},
        {"cd": "PETC0029", "nm": "파티"},
        {"cd": "PETC0030", "nm": "세이블"},
        {"cd": "PETC0031", "nm": "멀"},
        {"cd": "PETC0032", "nm": "젖소"},
        {"cd": "PETC0033", "nm": "카오스"},
        {"cd": "PETC0034", "nm": "포인트"},
        {"cd": "PETC0017", "nm": "직접 입력"},
    ],
    "PCAG01": [
        {"cd": "PCAC0001", "nm": "모집중"},
        {"cd": "PCAC0002", "nm": "매칭완료"},
        {"cd": "PCAC0003", "nm": "거래완료"},
    ],
    "CSCG01": [
        {"cd": "CSCC0001", "nm": "이용방법"},
        {"cd": "CSCC0002", "nm": "계정"},
        {"cd": "CSCC0003", "nm": "신고/제재"},
        {"cd": "CSCC0004", "nm": "기타"},
    ],
    "CMUG03": [
        {"cd": "CMUC0006", "nm": "실종"},
        {"cd": "CMUC0007", "nm": "찾았어요"},
        {"cd": "CMUC0008", "nm": "만료"},
    ],
    "CMUG06": [
        {"cd": "CMUC0018", "nm": "건강"},
        {"cd": "CMUC0019", "nm": "생활"},
        {"cd": "CMUC0020", "nm": "정책"},
        {"cd": "CMUC0021", "nm": "여행"},
    ],
    "PLCG01": [
        {"cd": "PLCC0001", "nm": "병원"},
        {"cd": "PLCC0002", "nm": "미용"},
        {"cd": "PLCC0003", "nm": "용품"},
        {"cd": "PLCC0004", "nm": "동반"},
        {"cd": "PLCC0005", "nm": "호텔"},
    ],
    "CMUG01": [
        {"cd": "CMUC0001", "nm": "펫정보"},
        {"cd": "CMUC0002", "nm": "펫일상"},
        {"cd": "CMUC0024", "nm": "실종센터"},
        {"cd": "CMUC0028", "nm": "우리동네 펫돌봄"},
    ],
    "MYPG01": [
        {"cd": "MYPC0001", "nm": "머리"},
        {"cd": "MYPC0002", "nm": "얼굴"},
        {"cd": "MYPC0003", "nm": "목"},
        {"cd": "MYPC0004", "nm": "의상"},
        {"cd": "MYPC0005", "nm": "가방"},
        {"cd": "MYPC0006", "nm": "신발"},
    ],
    # 새 도구(반복 예방 등록/검진 첨부/1:1 문의) 코드
    "HLTG07": [
        {"cd": "HLTC0012", "nm": "심장사상충 예방"},
        {"cd": "HLTC0013", "nm": "구충제"},
    ],
    "HLTG20": [
        {"cd": "HLTC0061", "nm": "검사결과지"},
        {"cd": "HLTC0062", "nm": "접종 증명서"},
        {"cd": "HLTC0064", "nm": "영상 사진"},
    ],
    "CSCG03": [
        {"cd": "CSCC0012", "nm": "접수"},
        {"cd": "CSCC0013", "nm": "답변 완료"},
    ],
}


def fake_catalog_json(structure_version: str | None = None) -> dict:
    raw = json.loads((catalog.DATA_DIR / "tools.snapshot.json").read_text(encoding="utf-8"))
    for tool in raw["tools"]:
        for param in tool["params"].values():
            if param["type"] == "code":
                param["codes"] = FAKE_CODES[param["group"]]
        if tool["name"] == INSPECTION_TOOL:
            # 배열 항목 코드 칸(inspArtclCd)에도 Java처럼 코드 값 포함
            item = tool["params"]["values"]["items"]["inspArtclCd"]
            item["codes"] = FAKE_CODES[item["group"]]
        if tool["name"] == RECEIPT_TOOL:
            # 영수증 저장 카드 : 반려동물 줄/약 줄의 코드 칸에도 Java처럼 코드 값 포함
            pets = tool["params"]["pets"]["items"]
            pets["ckupTypeCd"]["codes"] = FAKE_CODES[pets["ckupTypeCd"]["group"]]
            drug = pets["drugs"]["items"]["prscSttsCd"]
            drug["codes"] = FAKE_CODES[drug["group"]]
    if structure_version is not None:
        raw["structureVersion"] = structure_version
    return raw


class FakeToolCatalogClient:
    """[가짜 Java 도구 목록]
    - response : 돌려줄 JSON(기본 스냅샷 + 코드 값), fail : 502
    - 받은 횟수(calls) 기록"""

    def __init__(self, response: dict | None = None, fail: bool = False) -> None:
        self.response = fake_catalog_json() if response is None else response
        self.fail = fail
        self.calls = 0

    async def fetch(self) -> catalog.ToolCatalogResponse:
        self.calls += 1
        if self.fail:
            raise external_error()
        return catalog.ToolCatalogResponse.model_validate(self.response)


# 한 번만 생성 : 테스트도 앱도 카탈로그를 바꾸지 않고, 도구 스키마 50개 생성이 느림
@functools.cache
def fake_catalog() -> catalog.Catalog:
    return catalog.build(catalog.ToolCatalogResponse.model_validate(fake_catalog_json()))


# 프로그래밍식 도구 호출 평가용 가짜 Java 읽기 (scripts/tool_eval.py --ptc)
# 테스트와 평가 모두 외부 API 없이 사용, 경로 말로 대충 맞춘 행을 돌려줌(값은 평가에 의미 없음)
EVAL_PET_NAMES = ("코코", "뭉치", "초코", "까미", "보리", "두부", "콩이", "별이", "하루", "모카")


class FakeEvalPets:
    """양육 중인 반려동물 10마리(register-context get_pets 흉내)"""

    async def get_pets(self) -> list:
        from app.chat.repository import PetInfo

        return [PetInfo(n, name, pet_se_nm="강아지") for n, name in enumerate(EVAL_PET_NAMES, 1)]


class FakeEvalReader:
    """READ 도구 Java 응답 흉내 : 경로 말로 가계부/일정/건강/검진 행, 나머지는 기록 한 줄
    받은 경로/query(calls) 기록"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        # POST READ(저장 전 확인)의 본문 : (경로, 본문)
        self.bodies: list[tuple[str, dict]] = []

    async def read(self, path: str, params: dict, body: dict | None = None) -> object:
        self.calls.append((path, params))
        if body is not None:
            self.bodies.append((path, body))
            return []
        pet = params.get("petSn", 1)
        if "expense" in path:
            return [
                {
                    "expndSn": 10 + n,
                    "petSn": pet,
                    "expndYmd": f"2026-1{n}-05",
                    "expndAmt": 30000 * n,
                }
                for n in (0, 1)
            ]
        if "schedule" in path:
            return [
                {"schdlSn": 5, "petSn": pet, "schdlNm": "병원", "schdlBgngDt": "2026-11-28 15:00"}
            ]
        if "checkup" in path:
            return [{"ckupRcdSn": 7, "petSn": pet, "ckupYmd": "2026-10-02", "hsptlNm": "메이병원"}]
        if "health" in path or "daily" in path:
            return [
                {"dailyRcdSn": 20 + n, "rcdYmd": f"2026-11-{20 + n}", "bdwg": round(4 + n * 0.1, 2)}
                for n in range(3)
            ]
        return [{"sn": 1, "petSn": pet, "memo": "기록"}]
