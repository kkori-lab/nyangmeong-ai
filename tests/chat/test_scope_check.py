"""바로 답 범위 판정 : 도구 없이 글로 답한 턴만 범위를 한 번 더 물음"""

import asyncio
import contextlib
import time
from datetime import date

from app.chat import clients
from app.chat.clients import ClassifyError, ScopeOutput, ScopeVerdict, scope_messages
from app.chat.schemas import ROLE_AI, IntentKind
from app.chat.service import FALLBACK_MESSAGE, Judged, judge_tools, reply_fallback
from tests.chat.fakes import FakeToolAgent
from tests.chat.test_fallback import FakeRepository

TODAY = date(2026, 11, 29)
REFUSAL = "도와드릴 수 없어요. 반려동물 케어 질문을 해 주세요."


def _judge(text: str, agent: FakeToolAgent, first_token_sec: float = 5.0) -> Judged:
    context = [{"role": "user", "content": text}]
    return asyncio.run(judge_tools(text, context, agent, 4500, TODAY, first_token_sec))


async def _collect(judged: Judged) -> list[str]:
    assert judged.stream is not None
    return [part async for part in judged.stream]


def test_바로_답이_범위_밖으로_판정되면_FALLBACK과_판정_글이어야_한다():
    # Arrange
    agent = FakeToolAgent(texts=("화해하려면 ",), scope_out=True, scope_message=REFUSAL)

    # Act
    judged = _judge("여자친구랑 싸웠는데 어떻게 화해해", agent)

    # Assert
    assert judged.intent.kind is IntentKind.FALLBACK
    assert judged.out_of_scope is True
    assert judged.message == REFUSAL
    assert judged.stream is None
    assert len(agent.scopes) == 1


def test_바로_답이_뜻_모를_입력으로_판정되면_범위_밖이_아닌_FALLBACK이어야_한다():
    # FN-AIM-005-01 : "ㅁㄴㅇㄹ ㅋㅋ"에 글로 답해도 매칭 실패 폴백(다시 입력 안내)
    retry = "무슨 말인지 잘 모르겠어요. 다시 입력해 주세요."
    agent = FakeToolAgent(texts=("못 알아들었어요",), scope_unclear=True, scope_message=retry)

    judged = _judge("ㅁㄴㅇㄹ ㅋㅋ", agent)

    assert judged.intent.kind is IntentKind.FALLBACK
    assert judged.out_of_scope is False
    assert judged.message == retry
    assert judged.stream is None


def test_뜻_모를_입력_판정_글을_AI_글로_저장해야_한다():
    retry = "무슨 말인지 잘 모르겠어요. 다시 입력해 주세요."
    agent = FakeToolAgent(texts=("못 알아들었어요",), scope_unclear=True, scope_message=retry)
    judged = _judge("qwer zxcv", agent)
    repo = FakeRepository()

    asyncio.run(reply_fallback(repo, 5, judged.out_of_scope, judged.message))

    assert repo.added == [(5, ROLE_AI, retry)]


def test_뜻_모를_입력인데_판정_글이_없으면_기존_폴백_문구여야_한다():
    agent = FakeToolAgent(texts=("못 알아들었어요",), scope_unclear=True)
    judged = _judge("asdf 아아", agent)
    repo = FakeRepository()

    asyncio.run(reply_fallback(repo, 5, judged.out_of_scope, judged.message))

    assert repo.added == [(5, ROLE_AI, FALLBACK_MESSAGE)]


def test_범위_밖인데_판정_글이_없으면_고정_범위_안내로_가야_한다():
    agent = FakeToolAgent(texts=("답",), scope_out=True)

    judged = _judge("주식 뭐 사야 돼", agent)

    assert judged.intent.kind is IntentKind.FALLBACK
    assert judged.out_of_scope is True
    assert judged.message is None


def test_판정이_범위_안이면_바로_답이_그대로_나가야_한다():
    agent = FakeToolAgent(texts=("포도는 ", "먹이면 안 돼요."))

    judged = _judge("강아지 포도 먹어도 돼?", agent)

    assert judged.intent.kind is IntentKind.SEARCH
    assert asyncio.run(_collect(judged)) == ["포도는 ", "먹이면 안 돼요."]
    assert len(agent.scopes) == 1


def test_판정이_장애면_바로_답이_그대로_나가야_한다():
    agent = FakeToolAgent(texts=("답해요.",), scope_fail=True)

    judged = _judge("강아지 이름 추천해줘", agent)

    assert judged.intent.kind is IntentKind.SEARCH
    assert asyncio.run(_collect(judged)) == ["답해요."]


def test_판정이_첫_글자_제한_남은_시간을_넘기면_바로_답이_그대로_나가야_한다():
    agent = FakeToolAgent(texts=("답해요.",), scope_out=True, scope_delay=1)

    judged = _judge("강아지 이름 추천해줘", agent, first_token_sec=0.05)

    assert judged.intent.kind is IntentKind.SEARCH
    assert asyncio.run(_collect(judged)) == ["답해요."]


def test_잡담이면_범위_판정을_부르지_않아야_한다():
    agent = FakeToolAgent(texts=("안녕하세요!",), scope_out=True)

    judged = _judge("안녕", agent)

    assert judged.intent.kind is IntentKind.SEARCH
    assert agent.scopes == []


def test_도구를_고른_턴이면_범위_판정을_부르지_않아야_한다():
    agent = FakeToolAgent("decline", {"unclear": False, "message": REFUSAL}, scope_out=True)

    judged = _judge("주식 추천해 줘", agent)

    assert judged.intent.kind is IntentKind.FALLBACK
    assert agent.scopes == []


class SlowAgent(FakeToolAgent):
    """고르기에 지연을 두고, 판정이 끝났는지/취소됐는지 기록"""

    def __init__(self, *args, decide_delay: float = 0, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.decide_delay = decide_delay
        self.scope_cancelled = False

    async def decide(self, messages, max_tokens, today, **kwargs):
        await asyncio.sleep(self.decide_delay)
        return await super().decide(messages, max_tokens, today)

    async def scope(self, messages: list[dict]) -> ScopeVerdict | None:
        try:
            return await super().scope(messages)
        except asyncio.CancelledError:
            self.scope_cancelled = True
            raise


async def _judge_left(text: str, agent: FakeToolAgent) -> tuple[Judged | None, list]:
    # 판정 뒤 이벤트 루프에 남은 task(현재 task 제외)도 돌려줌 : 끊기지 않은 판정 요청 확인
    context = [{"role": "user", "content": text}]
    judged = None
    with contextlib.suppress(ClassifyError):
        judged = await judge_tools(text, context, agent, 4500, TODAY, 5.0)
    await asyncio.sleep(0)
    left = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    return judged, left


def test_판정과_고르기가_동시에_돌면_바로_답_턴은_둘의_합이_아니라_긴_쪽만큼_걸려야_한다():
    # Arrange
    agent = SlowAgent(texts=("포도는 ",), decide_delay=0.3, scope_delay=0.3)

    # Act
    started = time.monotonic()
    judged = _judge("강아지 포도 먹어도 돼?", agent)
    took = time.monotonic() - started

    # Assert
    assert judged.intent.kind is IntentKind.SEARCH
    assert len(agent.scopes) == 1
    assert took < 0.5


def test_도구를_고르면_함께_띄운_범위_판정이_취소돼야_한다():
    # Arrange
    raw = {"unclear": False, "message": REFUSAL}
    agent = SlowAgent("decline", raw, decide_delay=0.05, scope_out=True, scope_delay=1)

    # Act
    judged, left = asyncio.run(_judge_left("주식 추천해 줘", agent))

    # Assert
    assert judged is not None
    assert judged.intent.kind is IntentKind.FALLBACK
    assert judged.message == REFUSAL
    assert agent.scope_cancelled is True
    assert left == []


def test_고르기가_장애면_함께_띄운_범위_판정이_남지_않아야_한다():
    # Arrange
    agent = SlowAgent(fail=True, decide_delay=0.05, scope_delay=1)

    # Act
    _, left = asyncio.run(_judge_left("강아지 이름 추천해줘", agent))

    # Assert
    assert agent.scope_cancelled is True
    assert left == []


def test_고르기가_시간_초과면_함께_띄운_범위_판정이_남지_않아야_한다():
    # Arrange
    agent = SlowAgent(texts=("답해요.",), decide_delay=0.3, scope_delay=1)

    async def run() -> list:
        context = [{"role": "user", "content": "강아지 이름 추천해줘"}]
        with contextlib.suppress(ClassifyError):
            await judge_tools("강아지 이름 추천해줘", context, agent, 4500, TODAY, 0.05)
        await asyncio.sleep(0)
        return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]

    # Act
    left = asyncio.run(run())

    # Assert
    assert agent.scope_cancelled is True
    assert left == []


def test_판정이_남은_시간을_넘기면_판정_요청이_끊겨야_한다():
    # Arrange
    agent = SlowAgent(texts=("답해요.",), scope_out=True, scope_delay=1)

    async def run() -> tuple[Judged, list]:
        context = [{"role": "user", "content": "강아지 이름 추천해줘"}]
        judged = await judge_tools("강아지 이름 추천해줘", context, agent, 4500, TODAY, 0.05)
        await asyncio.sleep(0)
        left = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        return judged, left

    # Act
    judged, left = asyncio.run(run())

    # Assert
    assert judged.intent.kind is IntentKind.SEARCH
    assert agent.scope_cancelled is True
    assert left == []


def test_판정_메시지는_앞_대화와_지금_메시지를_글로만_담아야_한다():
    messages = [
        {"role": "user", "content": "강아지 산책 얼마나 해?"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "x"}]},
        {"role": "assistant", "content": "하루 30분이요."},
        {"role": "user", "content": "그럼 고양이는?"},
    ]

    built = scope_messages(messages)

    assert built == [
        {
            "role": "user",
            "content": "앞 대화\n회원: 강아지 산책 얼마나 해?\nAI: 하루 30분이요.\n\n"
            "판정할 회원 메시지\n그럼 고양이는?",
        }
    ]


def test_판정_출력은_범위_여부_알_수_없음_안내_글_세_칸이어야_한다():
    # 뜻 모를 입력(unclear)을 범위 밖과 따로
    assert set(ScopeOutput.model_fields) == {"in_scope", "unclear", "message"}


def test_판정_system은_뜻_모를_입력을_unclear로_두게_해야_한다():
    assert "unclear true로 둔다" in clients.SCOPE_SYSTEM
    assert "ㅁㄴㅇㄹ ㅋㅋ" in clients.SCOPE_SYSTEM


def test_도구_규칙은_호출_표시를_글로_쓰지_않게_해야_한다():
    # "[decline 도구 호출]"이 글로 저장됨
    assert "호출 표시를 글로 쓰지 않는다" in clients.TOOL_RULES


def test_도구_system은_회원에게_쓰는_글을_한국어로_쓰게_해야_한다():
    assert "회원에게 쓰는 글은 늘 한국어로 쓴다." in clients.SERVICE_SCOPE


def test_판정_system은_확실하지_않으면_범위_안으로_두게_해야_한다():
    assert "확실하지 않으면 범위 안(in_scope true)" in clients.SCOPE_SYSTEM
    assert "연애 고민·사람 관계" in clients.SCOPE_SYSTEM


class _ParseForever:
    """판정 요청이 끝나지 않는 가짜 messages : 취소될 때까지 기다림"""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def parse(self, **kwargs):
        self.started.set()
        await asyncio.Event().wait()


class _Client:
    def __init__(self) -> None:
        self.messages = _ParseForever()


class _Usage:
    def __init__(self) -> None:
        self.calls: list = []

    def record(self, call) -> None:
        self.calls.append(call)


def _cancel_scope() -> tuple[_Usage, bool]:
    usage = _Usage()
    client = _Client()
    agent = clients.AnthropicToolAgent(client, "model", usage=usage)

    async def run() -> bool:
        task = asyncio.create_task(agent.scope([{"role": "user", "content": "강아지 이름"}]))
        await client.messages.started.wait()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return task.cancelled()

    return usage, asyncio.run(run())


def test_끊은_범위_판정은_토큰_없는_AI_분류_실패_cancelled로_통지해야_한다():
    # Act
    usage, cancelled = _cancel_scope()

    # Assert
    assert cancelled is True
    assert len(usage.calls) == 1
    body = usage.calls[0].body()
    assert body["extlApiSeCd"] == "SYSC0024"
    assert body["callRsltCd"] == "SYSC0022"
    assert body["failRsn"] == "cancelled"
    assert "inptTknCnt" not in body and "otptTknCnt" not in body


def test_끊은_범위_판정은_취소_로그를_한_줄_남겨야_한다(caplog):
    # Act
    with caplog.at_level("INFO", logger=clients.__name__):
        _cancel_scope()

    # Assert
    lines = [r for r in caplog.records if "LLM 범위 판정 취소" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].levelname == "INFO"
