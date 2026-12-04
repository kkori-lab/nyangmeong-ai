"""읽기 답 글의 한 일/할 일 말
글 뒤 쓰기 도구가 붙은 응답에서 "지우겠습니다"/"삭제할게요"/"띄웠습니다" 문장 제거"""

import asyncio

import pytest

from app.chat import clients, tools
from app.chat.clients import AnthropicToolAgent, ToolDecision
from tests.chat.test_llm_clients import MODEL
from tests.chat.test_ptc import blocks_sse, scripted
from tests.chat.test_register import TODAY
from tests.chat.test_text_then_write import DELETE, READ_USE, FollowRecorder
from tests.chat.test_tools import CONTEXT


def _held(chunks: tuple[str, ...], writes: bool) -> str:
    held = clients._HeldClaims()
    out = [text for chunk in chunks for text in held.feed(chunk)]
    return "".join(out + held.flush(writes))


@pytest.mark.parametrize(
    "claim",
    [
        "맨 위 기록을 지우겠습니다.",
        "맨 위 기록을 삭제할게요.",
        "확인 내용을 아래에 띄웠습니다.",
        "삭제를 진행했어요. 삭제할게요.",
    ],
)
def test_쓰기_도구가_붙으면_읽은_결과_뒤_한_일_할_일_말을_빼야_한다(claim):
    chunks = ("코코 체중 기록은 3건이에요. ", "맨 위는 11-25 4.2kg", "이에요.\n", claim)

    text = _held(chunks, writes=True)

    assert text.startswith("코코 체중 기록은 3건이에요. 맨 위는 11-25 4.2kg이에요.")
    assert claim.split(".")[0] not in text


def test_쓰기_도구가_없으면_잡아_둔_말도_모두_그대로_흘려야_한다():
    chunks = ("코코 체중 기록은 3건이에요. ", "더 볼게요. ", "끝이에요.")

    assert _held(chunks, writes=False) == "".join(chunks)


def test_한_일_할_일_말이_없으면_글을_그대로_흘려야_한다():
    chunks = ("체중은 4.", "2kg이고 ", "늘었어요. 산책도 30분 했어요.")

    assert _held(chunks, writes=True) == "".join(chunks)


def test_글_전체가_할_일_말뿐이면_빈_답이_되지_않게_그대로_둬야_한다():
    assert _held(("맨 위 기록을 지우겠습니다.",), writes=True) == "맨 위 기록을 지우겠습니다."


def test_할_일_말이_나오기_전_문장은_응답_끝을_기다리지_않고_흘려야_한다():
    held = clients._HeldClaims()

    assert held.feed("코코 체중은 4.2kg이에요. ") == ["코코 체중은 4.2kg이에요. "]
    assert held.feed("맨 위 거 지울게요. ") == []


# 쓰기 카드 뒤 이어 쓴 답 글("삭제 내용을 아래에 띄웠어요. 삭제할게요.")


def _after_card(final_text: str) -> list[str]:
    use = {
        "type": "tool_use",
        "id": "toolu_2",
        "name": DELETE,
        "input": {"pet_sn": 1, "daily_hlth_rcd_sn": 55600, "run_now": True},
    }
    fake = scripted(
        blocks_sse([use], "tool_use", None),
        blocks_sse([{"type": "text", "text": final_text}], "end_turn", None),
    )
    decision = ToolDecision(
        call=tools.parse("list_daily_health_records", {}, "toolu_1"), content=(READ_USE,)
    )

    async def run():
        agent = AnthropicToolAgent(fake.client(), MODEL)
        stream = agent.answer(CONTEXT, decision, "체중 기록 3건", 4500, TODAY, FollowRecorder())
        return [text async for text in stream]

    return asyncio.run(run())


def test_쓰기_카드_뒤_답_글은_실행_전_한_일_말만_빼고_바로_실행_글은_둬야_한다():
    texts = _after_card("코코 맨 위 기록은 4.2kg이에요. 삭제 내용을 아래에 띄웠어요. 삭제할게요.")

    assert "".join(texts) == "코코 맨 위 기록은 4.2kg이에요. 삭제할게요."


def test_쓰기_카드_뒤_답_글에_한_일_말이_없으면_그대로_둬야_한다():
    texts = _after_card("코코 맨 위 기록은 4.2kg이에요. 삭제할게요.")

    assert "".join(texts) == "코코 맨 위 기록은 4.2kg이에요. 삭제할게요."


def test_쓰기_카드_없이_읽기만_한_답_글은_한_일_말도_그대로여야_한다():
    fake = scripted(
        blocks_sse(
            [{"type": "text", "text": "어제 산책을 기록했어요. 30분이에요."}], "end_turn", None
        )
    )
    decision = ToolDecision(
        call=tools.parse("list_daily_health_records", {}, "toolu_1"), content=(READ_USE,)
    )

    async def run():
        agent = AnthropicToolAgent(fake.client(), MODEL)
        stream = agent.answer(CONTEXT, decision, "체중 기록 3건", 4500, TODAY, FollowRecorder())
        return [text async for text in stream]

    assert "".join(asyncio.run(run())) == "어제 산책을 기록했어요. 30분이에요."


# 바로 실행 카드 뒤 답 글의 "아래 내용을 확인해 주세요"


class RunFollow(FollowRecorder):
    def __init__(self, run: bool) -> None:
        super().__init__()
        self.run = run

    async def __call__(self, call: tools.ToolCall) -> str:
        text = await super().__call__(call)
        return clients.RunShown(text) if self.run else text


def _after_run_card(final_text: str, run: bool) -> str:
    use = {
        "type": "tool_use",
        "id": "toolu_2",
        "name": DELETE,
        "input": {"pet_sn": 1, "daily_hlth_rcd_sn": 55600, "run_now": True},
    }
    fake = scripted(
        blocks_sse([use], "tool_use", None),
        blocks_sse([{"type": "text", "text": final_text}], "end_turn", None),
    )
    decision = ToolDecision(
        call=tools.parse("list_daily_health_records", {}, "toolu_1"), content=(READ_USE,)
    )

    async def run_answer():
        agent = AnthropicToolAgent(fake.client(), MODEL)
        stream = agent.answer(CONTEXT, decision, "체중 기록 3건", 4500, TODAY, RunFollow(run))
        return "".join([text async for text in stream])

    return asyncio.run(run_answer())


def test_바로_실행_카드_뒤_답_글은_확인해_달라는_문장을_빼야_한다():
    text = _after_run_card(
        "코코 맨 위 기록은 4.2kg이에요. 아래 내용을 확인해 주세요. 삭제할게요.", True
    )

    assert text == "코코 맨 위 기록은 4.2kg이에요. 삭제할게요."


def test_확인_카드_뒤_답_글은_확인해_달라는_문장을_둬야_한다():
    said = "코코 맨 위 기록은 4.2kg이에요. 아래 내용을 확인해 주세요."

    assert _after_run_card(said, False) == said


@pytest.mark.parametrize(
    "claim", ["아래 내용을 확인해 주세요.", "내용 확인 부탁드려요.", "확인하고 알려 주세요."]
)
def test_바로_실행_뺄_말에_확인해_달라는_말이_들어야_한다(claim):
    assert clients._CLAIM_RUN.search(claim)
    assert not clients._CLAIM_DONE.search(claim)


# 문장을 빼고 나면 목록 뒤 "\n\n"으로 끝나지 않게


def test_문장을_빼고_끝나면_앞_글_끝_줄바꿈을_버려야_한다():
    text = _held(("코코 기록이에요.\n", "- 4.2kg\n", "- 4.3kg\n\n", "삭제를 진행했어요."), True)

    assert text == "코코 기록이에요.\n- 4.2kg\n- 4.3kg"


def test_뺀_문장이_없으면_끝_줄바꿈도_그대로여야_한다():
    chunks = ("코코 기록이에요.\n", "- 4.2kg\n\n")

    assert _held(chunks, True) == "".join(chunks)
    assert _held(chunks, False) == "".join(chunks)


def test_잡아_둔_말을_다시_내보내면_사이_줄바꿈을_살려야_한다():
    chunks = ("- 4.2kg\n\n", "지울게요.")

    assert _held(chunks, False) == "".join(chunks)
