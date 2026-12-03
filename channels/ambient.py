"""The room's daily quota for speaking unasked, and the one thought into a quiet room.

Two things live here: the **count** — how many times she has joined each room today, capped
by `QQ_AMBIENT_DAILY` — and **speak_up**, the once-a-minute tick that turns a silence into a
line of her own. Both are gates on the same ten-a-day budget, so they share the table and
the bookkeeping.

`_interject` (the gate that answers somebody else's line) stays in `qq.py`: it is wired into
the message flow and reads `_turn`, `_maybe_face`, the sticker pack and the heard-lines
window, which are all on the channel. It reaches the quota through the forwarding methods
below (`_ambient_left`, `_spend_ambient`, `_ambient_used`).
"""

import asyncio
from datetime import datetime, timezone

from core.settings import local_time

IDLE_COIN = 0.25
"""How often the quiet-room check actually produces a line. Once a minute, forever, is far too
often: a room where she fills every pause is worse than one where she never does."""

def _idle_nudge(host, choice=None) -> str:
    """The line that stands in the user's seat when she fills a silence.

    Names **today** — the date, the weekday, and the holiday when there is one — because
    the failure this fixes is 「素材太薄」: handed only 「说说手上的事」, a model reaches for
    冬季 imagery every time (おでん、イルミネーション), since those are the highest-frequency
    winter words in its training data and it has no actual day to talk about. Giving it a
    concrete date forces the line to be about *this* day rather than about the season.

    `choice` 是话题温度抽出来的主题（`channels/ambient.py::speak_up`）。它只在这里出现：
    **主动起一句**时才有主题要挑。接别人的话、被叫到，主题是对方给的，那个入口不经过
    这个函数。
    """
    now = local_time(host._clock(), host.app.settings.timezone)
    day = now.date()
    weekday = "一二三四五六日"[day.weekday()]
    name = host.calendar.name(day)
    occasion = f"，{name}" if name and name != "週末" else ""
    head = (
        f"（群里安静了一会儿，没人说话。今天是 {day.month} 月 {day.day} 日（星期{weekday}）{occasion}。"
    )
    if choice is not None:
        topic = choice.topic
        return (
            head
            + f"你自己起一句，**主题是「{topic.title}」**：{topic.nudge}。"
            "从你自己的这一天里挑一件跟它有关的具体的小事，一句就够；不用点名谁，也不用提问。"
            "别停在「天气」「季节」这种谁都能说的话上。）"
        )
    return (
        head
        + "你可以自己起一句：说**今天具体发生或想到的一件小事**——手边正在做的哪一步、"
        "刚看到的一样东西、心里冒出来的一个念头。要具体到今天，别停在「天气」「季节」"
        "这种谁都能说的话上。换个方向，别重复刚才说过的。）"
    )


class AmbientGate:
    """The daily quota and the quiet-room thought, kept apart from the message flow.

    Holds a back-reference to the `QQChannel` (the *host*): the quota reads the host's
    `app.store`, `config`, `_clock`, `_ambient_key`/`_ambient_prefix` (those stay on the
    channel because they use `_local_day`, which the tests import from `qq`). `speak_up`
    also reaches the host's `_turn`, `_last_voice`/`_last_seen`/`_last_spoke`/`_last_ambient`,
    `_rng`, `identities` and `log`.
    """

    def __init__(self, host) -> None:
        self._host = host

    def _ambient_used(self, group: str) -> int:
        """How many times she has joined **this room** unasked today.

        Per room, not per bot: 一个安静的群不该被一个热闹的群花掉额度。十个群各十次，
        听起来多，但每个群里的「十次」仍然是一天，不是一个小时。
        """
        rows = self._host.app.store.query(
            "SELECT value FROM qq_flags WHERE key = ?", (self._host._ambient_key(group),)
        )
        try:
            return int(rows[0]["value"]) if rows else 0
        except (TypeError, ValueError):
            return 0

    def _ambient_used_all(self) -> dict[str, int]:
        """Each room's count today, for the settings page."""
        prefix = self._host._ambient_prefix()
        rows = self._host.app.store.query(
            "SELECT key, value FROM qq_flags WHERE key LIKE ?", (prefix + "%",)
        )
        out: dict[str, int] = {}
        for row in rows:
            try:
                out[str(row["key"])[len(prefix):]] = int(row["value"])
            except (TypeError, ValueError):
                out[str(row["key"])[len(prefix):]] = 0
        return out

    def _ambient_left(self, group: str) -> int:
        limit = int(self._host.config.ambient_daily)
        return 10**9 if limit <= 0 else max(0, limit - self._ambient_used(group))

    def _spend_ambient(self, group: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._host.app.store.execute(
            "INSERT INTO qq_flags (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (self._host._ambient_key(group), str(self._ambient_used(group) + 1), now),
        )

    async def speak_up(self, group: str, *, force: bool = False) -> bool:
        """One thought into a room that has gone quiet. Returns whether she said anything.

        Called from the once-a-minute tick, so every guard lives here: the room has to have
        been silent for `QQ_AMBIENT_IDLE` minutes, she has to have been silent for twice that,
        and then it is still only `IDLE_COIN`. A room where she reliably fills every pause is
        worse than a room where she never does — this is the feature most likely to make
        people mute her, so it errs towards saying nothing.

        `force` is the producer's test hook (see `QQService.ping`): it skips the *when* — the
        silence, the gap, the coin — and nothing else. Whether she may speak here at all is a
        setting, and a manual trigger must not pretend the setting is on.
        """
        if not self._host.config.ambient:
            return False
        if not force and self._host.config.ambient_idle <= 0:
            return False
        if group not in self._host.config.groups:
            return False
        # The same ten, counted in the same place. A room that has gone quiet is one way to
        # spend an interjection, not a second budget — otherwise 「一天十次」 quietly became
        # twenty on the days she was also filling silences.
        if not force and self._ambient_left(group) <= 0:
            return False
        voice = self._host._last_voice.get(group)
        if voice is None:
            # Nobody has spoken here since the process started. On its own that means she has
            # nothing to sit in; forced, she can still think out loud — but she needs an
            # identity to think as, and the only one that is certainly allowed is his.
            if not force or not self._host.config.owners:
                return False
            voice = (self._host.config.owners[0], "")
        qq_id, card = voice
        if self._host.identities.muted(qq_id):
            return False
        now = asyncio.get_running_loop().time()
        if not force:
            silence = float(self._host.config.ambient_idle) * 60
            seen = self._host._last_seen.get(group)
            if seen is None or now - seen < silence:
                return False
            if now - self._host._last_spoke.get(group, -1e9) < silence * 2:
                return False
            if self._host._rng.random() >= IDLE_COIN:
                return False
            self._spend_ambient(group)
        self._host._last_ambient[group] = now
        # 主题只在这一条路上挑：她自己起一句。接别人的话不走这里（见 `_idle_nudge`）。
        choice = None
        if self._host.config.topics:
            choice = self._host.topic_heat.pick()
        await self._host._turn(
            group,
            qq_id,
            card,
            _idle_nudge(self._host, choice),
            "",
            [],
            ambient=True,
            heard=[],
            own=True,
        )
        if choice is not None:
            self._host.log(
                f"qq: 这一句的主题「{choice.topic.title}」（温度 {choice.temp:.2f}）"
            )
        if force:
            self._host.log("qq: （手动测试）在群里自己开口了一句")
        else:
            self._host.log(
                f"qq: 群里安静了 {int(float(self._host.config.ambient_idle))} 分钟，她自己开口了一句"
                f"（这群今天的第 {self._ambient_used(group)} 次）"
            )
        return True
