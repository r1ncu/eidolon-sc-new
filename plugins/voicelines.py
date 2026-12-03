"""特殊声线：她有不止一副嗓子的时候，挑一副来说这一句。

**「特殊声线」不特指哪一种。** 甜、冷、元气、沙哑、压低声音、公事公办的口吻——都走同一条
路。所以这份文件里没有一个内置的默认声线：写几副、每副什么样、
什么条件下用，全部在角色自己的 `voice/voices.toml` 里。

**判断分两层，因为两件事发生在不同的时刻。**

- **语气**在她开口之前定（那是提示词的事）：判官读对方那句话，照每副声线的 `when` 判
  「这一句她会不会用那副嗓子」，判中了就在提示词里给一句 `hint`。
- **声线**在她说完之后定（那是合成的事）：那时她这句话已经写出来了，可以分两条路走——
  先看 `marks` 记号（免费，命中就用）；记号说不出来时，把这句话交给判官再问一次，照同样的
  `when` 判。**记号是可选的加速，不是判据**：没有记号的声线（「低声」「公事公办」这类）
  靠 `when` 一样判得出来，只是每次都多问一句。

为什么要为「选哪副嗓子」再多问一次模型：判官在回合里读的是**对方**的话，它看不见她接下来
要说什么。而声线是她这一句的属性，只有这句话存在之后才判得准。多花的这一次请求只发生在
「她要发语音、而且带记号的判断没命中」的时候——她自己开口本来就不多。

**没有 `voices.toml` 的角色完全不走这条路**：不注册判官问题、不加提示词段、合成前不判断、
音色永远用 `characters.toml` 里那一个。多一副嗓子是多一份代价，不是默认收费。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.plugin import Plugin, Question, TurnContext
from core.prompt import Section, Slot
from plugins.packs import VoiceCue, VoicesRule, voices_rule

HINT_ORDER = 8
"""和 `tease` 的 7 错开一位。两个都在 TURN 槽，谁先谁后不该随机——`tease` 管的是「这一句
的写法」这个大方向，声线只是「用哪副嗓子说」，所以紧跟在它后面。"""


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

    def _questions(self, rule: VoicesRule) -> tuple[Question, ...]:
        """Each voice becomes one yes/no question, worded by its own `when`.

        没有 `when` 的声线不判——不是「默认用」就是「永远用」，那等于没写清楚，不该让模型
        去猜。文件里写了却没判官的部署（脚本化判官）自然全答 false，退回默认音色。
        """
        return tuple(
            Question(
                f"voice.{line.name}",
                f"这一句是不是属于这种情况：{line.when}",
                kind="bool",
            )
            for line in rule.lines
            if line.id and line.name and line.when
        )

    def judge_questions(self) -> tuple[Question, ...]:
        """回合内那一轮：判**对方**的话，决定她这一轮的语气往哪边走。

        没有文件的角色返回空元组，那一轮判官就少一个问题、少几个 token——这是「不经过判断」
        在成本上的意思。
        """
        return self._questions(self.rule())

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
        """按记号挑，不碰模型。命中就省掉下面那次判断。"""
        return self.rule().pick(said)

    async def decide(
        self,
        said: str,
        *,
        judge: Any | None = None,
        default: str = "",
    ) -> str:
        """这一句该用哪个 `reference_id`。

        1. 没写声线文件 / 没配 judge → `default`
        2. 记号命中 → 那副嗓子（免费）
        3. 否则把这句话交给判官，照各副嗓子的 `when` 判一遍
        4. 都没判中 → `default`

        判官失败一律退回 `default`：嗓子说不准，不该让一条语音发不出去。
        """
        rule = self.rule()
        if not rule.on:
            return default
        hit = rule.pick(said)
        if hit is not None:
            return hit.id or default
        questions = self._questions(rule)
        if not questions or judge is None:
            return default
        try:
            answers = await judge.ask(questions, said=said)
        except Exception:
            return default
        for line in rule.lines:
            if line.id and answers.get(f"voice.{line.name}") is True:
                return line.id
        return default

    def voice_id(self, said: str, default: str) -> str:
        """同步版本：只认记号。给不便 await 的调用方（页面预览之类）用。"""
        line = self.pick(said)
        return (line.id if line is not None else "") or default
