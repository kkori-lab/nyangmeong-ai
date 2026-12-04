"""빈 칸 되물음 후속 : 빈 칸 카드 글/빈 칸 카드 확인 말 지시
- 첫 턴 빈 칸 글에 묻지 않은 "저장 전이라 아직 기록되지 않았어요"
- 빈 칸 카드에 "응" -> run_card 대신 글로 "카드를 다시 만들어 드릴게요"
"""

from app.chat import catalog, tools
from app.chat.clients import CARD_ASK_MISSING_NOTE, TOOL_RULES


def test_빈_칸_카드_글_지시는_저장_상태를_말하지_말라고_해야_한다():
    assert "저장 전" in CARD_ASK_MISSING_NOTE
    assert "저장 상태를 말하지 않는다" in CARD_ASK_MISSING_NOTE
    assert "글로 설명하지 않는다" in CARD_ASK_MISSING_NOTE


def test_빈_칸_카드_글_지시는_빈_칸_값을_묻게_해야_한다():
    assert "그 값을 말로 알려 달라고 묻는다" in CARD_ASK_MISSING_NOTE


def test_도구_규칙은_빈_칸_카드의_동의_말에도_run_card를_부르게_해야_한다():
    assert "빈 칸이 있어도 회원이 동의하는 말" in TOOL_RULES
    assert "run_card를 부른다(서버가 빈 칸을 다시 묻는다)" in TOOL_RULES


def test_run_card_설명은_빈_칸_카드에도_고르게_해야_한다():
    assert "빈 칸이 있어도 동의하는 말이면 고른다" in catalog.builtin_description(tools.RUN_CARD)
