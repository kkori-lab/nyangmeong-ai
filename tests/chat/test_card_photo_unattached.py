"""사진을 아직 안 붙인 카드의 도구 고르기 맥락
- files []로 돌려받은 사진 칸 카드는 맥락에 "아직 사진을 붙이지 않음"을 알려 run_card를 고르게 함
  (LLM이 사진이 없다고 보고 글로만 답해 카드를 잃음)"""

from app.chat import service
from app.chat.schemas import ActionDraft

NOT_YET = "아직 사진을 붙이지 않음"


def context_of(tool: str, files: list[str] | None) -> str:
    draft = ActionDraft.model_validate({"tool": tool, "input": {}, "files": files})
    context = [{"role": "user", "content": "수정해 줘"}]
    return service.with_cards(context, [draft])[-1]["content"]


def test_사진_칸_카드에_사진을_안_붙였으면_맥락에_알린다():
    assert NOT_YET in context_of("draft_member_profile_update", [])


def test_사진을_붙였거나_모르면_안_붙였다고_하지_않는다():
    assert NOT_YET not in context_of("draft_member_profile_update", ["profilePhoto"])
    assert NOT_YET not in context_of("draft_member_profile_update", None)
