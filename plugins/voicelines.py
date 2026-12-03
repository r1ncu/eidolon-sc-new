"""声线：她有不止一副嗓子的时候，挑一副来说这一句。

**判断分两层，因为两件事发生在不同的时刻。**

- **语气**在她开口之前定（那是提示词的事）：判官读对方那句话，答「这一句她在放甜面吗」，
  答是就在提示词里给一句 `hint`。和 `tease` 同一个思路——规则层的「可以」推不动她。
- **声线**在她说完之后定（那是合成的事）：按这句话里的记号挑 `reference_id`，不再问任何
  模型。她已经把话说出来了，那句话本身就是证据；再问一次只是多花一次请求，而且问的模型
  看不见她要说的那句话。

所以严格按「先定声线、再顺着声线给语气」是不可能的：语气影响的是她怎么生成，而声线只能
在生成之后知道。两份描述写在同一个 `voices.toml` 里（`when` 给判官、`hint` 给她、`marks`
给通道），保证三处指的是同一件事。

**没有 `voices.toml` 的角色完全不走这条路**：不注册判官问题、不加提示词段、语音直接用
`characters.toml` 的 `voice_id`。多一副嗓子是多一份代价，不是默认收费。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.plugin import Plugin, Question, TurnContext
from core.prompt import Section, Slot
from plugins.packs import VoiceCue, VoicesRule, voices_rule

DEFAULT_ASK = (
    "这一句她是不是在放甜的那一面：撒娇、讨好、故意装乖、用营业声线逗人？"
    "认真、生气、冷淡、说正事都不算。"
)

HINT_ORDER = 8
"""和 `tease` 的 7 错开一位。两个都在 TURN 槽，谁先谁后不该随机——夹子的话术是大方向，
声线只是「用哪副嗓子说」，所以紧跟在它后面。"""


class VoiceLines(Plugin):
    """Which of her voices is speaking this line, and the direction that goes with it."""

    name = "voicelines"

    def __init__(
        self,
        *,
        character: Callable[[], str] | None = None,
        pack: Callable[[str], Any] | None = None,
    ) -> None:
        self._character = character or (lambda: "")
        self._pack = pack

    def rule(self) -> VoicesRule:
        return voices_rule(self._pack(self._character()) if self._pack else None)

    def capabilities(self) -> dict[str, Any]:
        rule = self.rule()
        return {
            "on": rule.on,
            "lines": [line.name for line in rule.lines if line.id],
        }

    def judge_questions(self) -> tuple[Question, ...]:
        """One bool per extra voice — and none at all for a character without the file.

        没有文件的角色返回空元组，判官那一轮就少一个问题、少几个 token；这是「不经过判断」
        在成本上的意思。
        """
        rule = self.rule()
        if not rule.on:
            return ()
        return tuple(
            Question(
                f"voice.{line.name}",
                line.when or DEFAULT_ASK,
                kind="bool",
            )
            for line in rule.lines
            if line.id and line.name
        )

    async def prompt_sections(self, turn: TurnContext) -> tuple[Section, ...]:
        rule = self.rule()
        if not rule.on:
            return ()
        for line in rule.lines:
            if not (line.id and line.hint):
                continue
            if turn.facts.get(f"voice.{line.name}") is True:
                return (Section(Slot.TURN, line.hint, order=HINT_ORDER, title="voice"),)
        return ()

    def pick(self, said: str) -> VoiceCue | None:
        """哪一副嗓子在说 `said`。通道在合成前调它——不碰模型，只比对记号。"""
        return self.rule().pick(said)

    def voice_id(self, said: str, default: str) -> str:
        """`said` 该用哪个 `reference_id`：命中了哪副嗓子就用它，否则用 `default`。"""
        line = self.pick(said)
        return (line.id if line is not None else "") or default
