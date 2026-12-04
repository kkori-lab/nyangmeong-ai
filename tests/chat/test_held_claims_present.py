"""할 일 말 현재형("…확인 내용을 아래에 띄웁니다.")"""

import pytest

from app.chat import clients


def _held(chunks: tuple[str, ...], writes: bool) -> str:
    held = clients._HeldClaims()
    out = [text for chunk in chunks for text in held.feed(chunk)]
    return "".join(out + held.flush(writes))


@pytest.mark.parametrize(
    "claim",
    [
        "이 기록을 지우는 확인 내용을 아래에 띄웁니다.",
        "아래에 띄워 드릴게요.",
        "맨 위 기록을 지웁니다.",
        "맨 위 기록을 삭제합니다.",
    ],
)
def test_쓰기_도구가_붙으면_현재형_할_일_말도_빼야_한다(claim):
    text = _held(("코코 체중 기록은 3건이에요. ", claim), writes=True)

    assert text == "코코 체중 기록은 3건이에요. "


def test_쓰기_도구가_없으면_현재형_말도_그대로_흘려야_한다():
    chunks = ("코코 체중 기록은 3건이에요. ", "아래에 띄웁니다.")

    assert _held(chunks, writes=False) == "".join(chunks)
