"""The love line: who may say it, what happens when they do, and the floor under the number.

Three entries into `loving`, and only three: he says it (`confess`), she says it first
(`she_speaks`), or he answers her (`_answer_offer`). Everything is written down — including a
refusal — because the cooldown and the three-attempt limit are computed from what happened,
not from a memory. `love_ping` is here too, though it is not a love feature: whether she
speaks first in a private chat has nothing to do with whether they are together, and keeping
them apart was the bug that made her silent whenever the relationship had not been declared.

This was a stretch of `QQChannel`; it lives here so the main flow does not share a file with
the verdict arithmetic and the refusal copy. `QQChannel` keeps forwarding methods (`confess`,
`love_ping`, `she_speaks`, `hold_affinity`, `refresh_love`, `_answer_offer`) because the tests
and `plugin_qq` reach for them on the channel. The rule module `channels/romance.py`
(`can_ask`, `verdict`, `thresholds`, …) is a different thing and stays as it is.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from . import romance

LOVE_NUDGE = "（忽然想他了。没有人在跟你说话，是你自己拿起手机，先给他发一条。）"
"""What stands in the user's place when she writes first in a private chat, and they are
together."""

PING_NUDGE = "（没有人在跟你说话，是你自己拿起手机，先给他发一条。说什么由你们现在的关系决定，不用装得比现在更亲，也不用装得更远。）"
"""The same, when they are not together."""

SHE_OFFER_NUDGE = """（这一段不用回他的话。你等了很久，一直没说出口，今天决定说了。
把最要紧的那一句直接说出来——不要绕，不要说「有件事想跟你说」，不要先问他有没有空。
说完就停：不解释，不自我否定，不追问他「你怎么想」。）
"""
"""她先开口时的那一轮。

照 `LOVE_NUDGE` 的写法：拿一段舞台指示占住「用户那一句」的位置，让模型接着说，而不是
去回答它。区别在于这一轮是有目的的——不是「想他了」，是「今天必须说出来」。"""

CONFESS_OK = "……笨蛋。这种事，太犯规了吧。……好。"
"""她答应了。一句话，短：这种时候她不会长篇大论。"""

CONFESS_NO = {
    "not_close": "……抱歉。这份心意，我现在还答不了。",
    "minor": "……ふゆ还是学生。这种事，不行。",
    "no_way": "……抱歉。这种事，以后也不会有。",
    "fight": "……现在，说这个？",
    "already": "……不是说过了吗，那种事。",
    "waiting": "……ふゆ的答复，还没给呢。",
    "maxed": "……你打算问几遍。",
    "cooldown": "……上一次的答复，我还记着呢。",
}
"""理由 → 一句话。**不让模型自由编**：那样「为什么不行」每次都换个说法，也没法调。

要改措辞就改这里；要让每个角色有自己的说法，搬到
`characters/world/<id>-refusals.toml`——那一套已经有现成的位置（`texts` 就是这么读的）。"""

HURT_HOLD_HOURS = 6.0
"""How long a fall below the love floor is left alone before it is lifted again.

One bad night should be visible; a permanently lowered number after one bad night is not a
relationship, it is a grudge. Six hours is long enough for him to see it and short enough
that it is over by the next evening."""


class RomanceGate:
    """The love line and the producer's affinity floor, kept apart from the message flow.

    Holds a back-reference to the `QQChannel` (the *host`): `config`, `identities`,
    `_character`/`_affinity`/`_relation`, `app.affinity`, `_clock`, `_rng`, `_turn`, the
    `_dodges` map, `owner_name` and `log`. `_still_hurting` is a static method and travels
    with this class.
    """

    def __init__(self, host: Any) -> None:
        self._host = host

    def love_ready(self, qq_id: str) -> bool:
        """Is he in a position to say it? **This no longer writes anything.**

        It used to be `refresh_love`, the switch that made them a couple the moment two bars
        were passed. Now it only answers 「现在能不能开口」: the bars come from her `PLove`
        level (`channels/romance.py`), and whether it becomes a relationship is decided by
        `_confess()` — a scene with a verdict, not a threshold crossing.

        Already together, or already waiting for his answer, counts as 「不用再问了」.
        """
        if self._host.config.owner_love <= 0 or qq_id not in self._host.config.owners:
            return False
        if self._host.identities.relation(qq_id) in ("loving", "offered"):
            return True
        character = self._host._character()
        if character is None:
            return False
        user_id = self._host.identities.resolve(qq_id, card="", role="owner")
        ok, _ = romance.can_ask(
            character,
            self._host._affinity(user_id),
            self._host.identities.turns(qq_id),
            unknown_is_adult=self._host.config.unknown_age_adult,
        )
        return ok

    refresh_love = love_ready
    """The old name, kept for callers that predate the scene. Same answer, no side effect."""

    async def confess(self, qq_id: str, *, card: str = "") -> dict[str, Any]:
        """He says it. This is the only way into `loving`.

        `love_ready` only answers 「够不够格开口」; the state changes here, once, with a
        verdict. Everything is written down — including a failure — because the cooldown and
        the three-attempt limit are computed from what happened, not from what a memory says.
        """
        character = self._host._character()
        if character is None:
            return {"ok": False, "why": "no_character", "said": ""}
        if self._host.config.owner_love <= 0:
            return {"ok": False, "why": "off", "said": ""}
        character_id = character.id
        now = self._host._clock()

        relation = self._host._relation(qq_id)
        if relation == "loving":
            return {"ok": False, "why": "already", "said": CONFESS_NO["already"]}
        if relation == "offered":
            return {"ok": False, "why": "waiting", "said": CONFESS_NO["waiting"]}
        if self._host.identities.asks_by_him(qq_id, character_id) >= romance.MAX_ASKS:
            return {"ok": False, "why": "maxed", "said": CONFESS_NO["maxed"]}
        if self._refused_recently(qq_id, character_id, now):
            return {"ok": False, "why": "cooldown", "said": CONFESS_NO["cooldown"]}

        user_id = self._host.identities.resolve(qq_id, card=card, role="owner")
        affinity = self._host._affinity(user_id)
        turns = self._host.identities.turns(qq_id)
        standing = self._host.app.affinity.read(user_id, character_id, surface="dm")
        sulking = bool(getattr(standing, "sulk", False))
        hurt = self._hurt_today(qq_id, now)

        outcome, value, reason = romance.verdict(
            character,
            affinity,
            turns,
            sulking=sulking,
            recently_hurt=hurt,
            unknown_is_adult=self._host.config.unknown_age_adult,
        )
        if outcome == "maybe":
            bars = romance.thresholds(character)
            low, high = float(bars["maybe"]), float(bars["accept"])
            chance = 0.5 if high <= low else (value - low) / (high - low)
            outcome = "accept" if self._host._rng.random() < max(0.0, min(chance, 1.0)) else "refuse"
            reason = reason if outcome == "refuse" else ""

        if outcome == "accept":
            self._host.identities.set_relation(qq_id, "loving")
            self._host.app.affinity.change(
                user_id, character_id, romance.GAIN_ACCEPTED, surface="dm"
            )
            said = CONFESS_OK
        elif outcome == "minor":
            self._host.identities.set_relation(qq_id, "crush")
            said = CONFESS_NO["minor"]
        elif outcome == "no_way":
            said = CONFESS_NO["no_way"]
        else:
            self._host.identities.set_relation(qq_id, "crush")
            self._host.app.affinity.change(
                user_id, character_id, romance.LOSS_REFUSED, surface="dm"
            )
            said = CONFESS_NO.get(reason) or CONFESS_NO["not_close"]

        self._host.identities.record_confession(
            qq_id,
            character_id,
            by="him",
            at=now.isoformat(timespec="seconds"),
            outcome=outcome,
            reason=reason,
            affinity=affinity,
            turns=turns,
            plove=romance.level(character),
            heavy=romance.heaviness(character),
            score=value,
            adult=romance.grown(character, unknown_is_adult=self._host.config.unknown_age_adult),
        )
        self._host.log(
            f"qq: {self._host.owner_name}告白了（{outcome}"
            + (f" / {reason}" if reason else "")
            + f"，好感 {affinity:.0f}，说过 {turns} 次，score {value:.2f}）"
        )
        return {
            "ok": outcome == "accept",
            "why": outcome,
            "reason": reason,
            "relation": self._host.identities.relation(qq_id),
            "score": round(value, 3),
            "said": said,
        }

    async def she_speaks(self, qq_id: str) -> bool:
        """她自己开口。**一生一次**，说完就进 `offered`。

        走 `_turn` 而不是发一句固定文本：这是她最重要的一句话，得是她说出来的，不是模板。
        状态在 turn **之后**才写 —— turn 里读到 `none`，提示词才不会提前进入「说过了在等」。
        """
        if qq_id not in self._host.config.owners:
            return False
        if self._host._relation(qq_id) != "none":
            return False
        if not self._host.config.may_direct(qq_id):
            return False
        now = self._host._clock()
        await self._host._turn(qq_id, qq_id, "", SHE_OFFER_NUDGE, "", [], private=True)
        self._host.identities.set_relation(qq_id, "offered")
        self._host.identities.set_offered(qq_id, now.isoformat(timespec="seconds"))
        character = self._host._character()
        self._host.identities.record_confession(
            qq_id,
            character.id if character is not None else "",
            by="her",
            at=now.isoformat(timespec="seconds"),
            outcome="offered",
            affinity=self._host._affinity(self._host.identities.resolve(qq_id, card="", role="owner")),
            turns=self._host.identities.turns(qq_id),
            plove=romance.level(character) if character is not None else 0,
            heavy=romance.heaviness(character) if character is not None else 0,
        )
        self._host.log(f"qq: {self._host.owner_name}自己开口了——她说了，现在等他的答复")
        return True

    def _answer_offer(self, qq_id: str, text: str) -> str:
        """他答了。`accept` / `refuse` / `dodge`（继续等）。

        岔开单独算一档：她不催、不追问，但会数——三次之后按拒绝处理。计数放内存里，
        重启就清零：这条只影响「一口气岔开三次」这种当场行为，不是跨天的事实。
        """
        choice = romance.answer(text)
        if choice == "dodge":
            count = self._host._dodges.get(qq_id, 0) + 1
            self._host._dodges[qq_id] = count
            if count < romance.MAX_DODGES:
                self._host.log(f"qq: 她在等答复，他岔开了（第 {count} 次，不计）")
                return "dodge"
        self._host._dodges.pop(qq_id, None)

        character = self._host._character()
        character_id = character.id if character is not None else ""
        now = self._host._clock()
        user_id = self._host.identities.resolve(qq_id, card="", role="owner")
        if choice == "yes":
            outcome, said = "accept", "她答应的那句话，他给了答复"
            self._host.identities.set_relation(qq_id, "loving")
            self._host.app.affinity.change(
                user_id, character_id, romance.GAIN_ACCEPTED, surface="dm"
            )
        else:
            outcome, said = "refuse", "她说出口了，他没答应"
            self._host.identities.set_relation(qq_id, "crush")
            self._host.app.affinity.change(
                user_id, character_id, romance.LOSS_REFUSED, surface="dm"
            )
        self._host.identities.set_offered(qq_id, None)
        self._host.identities.record_confession(
            qq_id,
            character_id,
            by="him",
            at=now.isoformat(timespec="seconds"),
            outcome=outcome,
            reason="",
            affinity=self._host._affinity(user_id),
            turns=self._host.identities.turns(qq_id),
            plove=romance.level(character) if character is not None else 0,
            heavy=romance.heaviness(character) if character is not None else 0,
        )
        self._host.log(f"qq: {said}（{outcome}）")
        return outcome

    def _refused_recently(self, qq_id: str, character_id: str, now: datetime) -> bool:
        """冷却期内不再听第二遍。被拒、被判未成年、超时都算一次「说过了」。"""
        when = self._host.identities.last_refusal_at(qq_id, character_id)
        if not when:
            return False
        try:
            then = datetime.fromisoformat(when)
        except ValueError:
            return False
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return now - then < timedelta(days=romance.COOLDOWN_DAYS)

    def _hurt_today(self, qq_id: str, now: datetime) -> bool:
        """今天被扣过分：一句冷淡的话会让「答应」变得不太可能，但不至于不可能。"""
        try:
            changed = self._host.app.affinity.changed_at(qq_id)
        except Exception:
            return False
        if not changed:
            return False
        try:
            when = datetime.fromisoformat(str(changed))
        except ValueError:
            return False
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return now - when < timedelta(days=1)

    @staticmethod
    def _still_hurting(at: Any, *, hours: float = HURT_HOLD_HOURS) -> bool:
        """True when the number fell below the floor recently enough to leave it there."""
        try:
            then = datetime.fromisoformat(str(at))
        except (TypeError, ValueError):
            return False
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - then < timedelta(hours=hours)

    def hold_affinity(self) -> int:
        """Put the producer's affinity back up to the floor the deployment asked for.

        The judge moves a number; it does not know that this one is meant to stay at the
        top. Six turns of the same request — 「搬过来一起住」, asked again and again — read
        to it as pushing her too hard, took him from 100 to 29, and from then on she
        answered him as someone she was disappointed in. The floor is a product decision
        applied *after* the judge, and it only ever raises the producers.

        Once they are together the floor is a separate one, `QQ_OWNER_LOVE_FLOOR`, and it is
        **off by default** (0). A relationship is not a number that stays at the top: the
        producer should be able to make her genuinely unhappy, and `Affinity` turns a low
        number plus one bad sentence into a sulk — which is only possible if the number is
        allowed down there in the first place. Setting it back to 90 restores the old
        behaviour for a deployment that wants a relationship that cannot be dented.

        派生形态（`derived_from`）**不再豁免**：好感是按「她这个人」记的（`Affinity` 把
        幼年/if 线记到本体名下），所以换形态不换那一行——豁免了，同一个人换个形态就等于
        地板失效。
        """
        plain = float(self._host.config.owner_affinity or 0.0)
        warm = float(self._host.config.owner_love_floor or 0.0)
        if (plain <= 0 and warm <= 0) or not self._host.config.owners:
            return 0
        fixed = 0
        for qq_id in self._host.config.owners:
            user_id = self._host.identities.resolve(qq_id, card="", role="owner")
            if not user_id:
                continue
            try:
                value = self._host._affinity(user_id, "dm")
                changed = self._host.app.affinity.changed_at(
                    user_id, self._host.config.character, surface="dm"
                )
            except Exception:
                return fixed
            loving = self._host._relation(qq_id) == "loving"
            floor = warm if loving else plain
            if floor <= 0 or value >= floor:
                continue
            if loving and changed is not None and self._still_hurting(changed):
                continue
            self._host.app.affinity.set_value(
                user_id, self._host.config.character, floor, surface="dm"
            )
            fixed += 1
        if fixed:
            self._host.log(f"qq: {self._host.owner_name}的好感度抬回下限（{fixed} 位）")
        return fixed

    async def love_ping(self, qq_id: str, *, force: bool = False) -> bool:
        """One message he did not ask for, in the private chat only.

        **不是恋爱功能。** 恋爱只决定这条消息说什么、用什么口气：在一起时那句是
        「忽然想他了」，没在一起时是「今天的收录改时间了」「昨天怎么不回」。要不要先开口
        跟她是谁没关系——以前这里把 `loving` 当门槛，等于把「主动」和「恋爱」焊在一起：
        关系一没成立，她永远在等他先说。

        `force` 只跳过时间那一层（页面上的「现在发一条」），不跳过开关：私聊关着照样
        发不出去。**私聊开关是它的总开关。**
        """
        if not force and not self._host.config.love_ping:
            return False
        if qq_id not in self._host.config.owners:
            return False
        if self._host.identities.muted(qq_id):
            return False
        if not self._host.config.may_direct(qq_id):
            return False
        relation = self._host._relation(qq_id)
        nudge = LOVE_NUDGE if relation == "loving" else PING_NUDGE
        await self._host._turn(qq_id, qq_id, "", nudge, "", [], private=True)
        self._host.log(
            f"qq: {'（手动测试）先发了一条' if force else '想说话了，先发了一条'}"
            f"（{relation or 'none'}）"
        )
        return True
