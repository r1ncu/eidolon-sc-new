"""Her sleep: when it starts, when it ends, and what a reply costs at that hour.

One sleep, not one rule — `resting()` answers whether this is an hour she would not be
awake for, attributing a sleep that crosses midnight to the evening it started. The late
hours are rolled once per night and stored, so the same person @-ing her at 0:30 and 0:40
does not watch her wake and sleep again between two messages.

This was once a stretch of `QQChannel`; it lives here so the main flow (`on_event` →
`_turn` → `_stream`) does not have to share a file with the calendar arithmetic and the
night-visit bookkeeping. `QQChannel` keeps thin forwarding methods (`resting`, `sleeping`,
`_night_note`, `_night_visit`, …) because the tests reach for them on the channel, and
because `_night_visit` is occasionally replaced with a spy there.
"""

import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from core.settings import local_time as _local_time
from core.settings import zone as _zone
from plugins.affinity import tier_of

REST_HOURS = (23, 9)
"""Workday sleep, local time: 23:00 → 09:00."""

MAX_LATE_HOURS = 4
"""最多熬多久：四小时，也就是最晚到凌晨三点。

**熬夜看的是明天，不是今天**：第二天的日历上没有安排（周末、祝日、`QQ_HOLIDAYS`），
今晚 23:00 她就掷一次骰子，掷到几就熬几个小时。周五晚上熬夜是因为周六不上班，不是因为
周五本身是休息日——反过来，周日晚上不熬，因为周一要上班。

日历按这张部署的表算（`characters/calendar.toml`，日本的祝日 + 周末），不是按跑代码那台
机器的。骰子**一夜一次，存库**（`qq_flags.sleep:<上床那天的日期>`）：不存的话每轮都会
重掷，她会在 0:30 和 0:40 之间反复睡着又醒来。"""

BIRTHDAY_LATE_HOURS = 2
"""生日那一晚多熬几小时（默认两小时）。

生日是她自己的日子：`characters.toml` 里写了 `birthday` 之后，那一晚的睡觉钟点往后推这么久，
不看第二天上不上班。

**哪一晚算生日：日期跨进生日的那一晚。** 12 月 4 日出生的人，3 号晚上熬到 4 号凌晨——
午夜一过就是她的生日，人得是醒着的，第一句「おめでとう」不能等她睡醒才看到。4 号晚上不算，
那时候生日已经过完了。（原先按「生日当天的晚上」算，于是 4 号 00:00 那一刻她 23:00 就睡了，
凌晨来道贺的人只会把她吵醒一次，问她是不是搞错了日期。）

和休息日那个骰子不叠加——取两者里更晚的那个，仍然受 `MAX_LATE_HOURS` 封顶（不然生日会变成
通宵）。角色可以在 `voice/night.toml` 的 `[rest] birthday_late` 改时长，写 0 就是「这位不过生日」。
"""

NIGHT_NOTE = """【这个点你已经睡了】现在是 {when}。你早就躺下、已经睡着了，这一条把你吵醒了。
{how}
回一句就够了，短。不要展开话题、不要反过来问他在忙什么、不要道歉说自己睡了——你要回去睡。"""

NIGHT_CAP = 6
"""被吵醒以后最多聊几轮。超过这个数就不是「被吵醒」，是半夜聊天了。"""

NIGHT_TURN = """这是今晚被叫醒之后的第 {turn} 轮，你打算在第 {ends} 轮把这次对话结束掉。
{how}"""

NIGHT_ENDING = """这一轮就是最后一轮：说完就去睡（「もう寝るね」「明天再说」这种），不要再留问题、
不要答应明天几点、不要让他觉得还能接着聊。"""

NIGHT_MORE = """还没到结束的那一轮：每句都短，不要展开，也不要反过来问他在忙什么。"""

NIGHT_FAR = """被吵醒让你很不高兴：语气冷、短，可以直接说「这个点不方便」。不要撒娇，不要关心对方。"""

NIGHT_TRUST = """你有点不高兴，但还是回了一句：短，听得出一点不耐烦，答完就想继续睡。"""

NIGHT_CLOSE = """你嘴上抱怨这个点还不睡、明天打算怎么办，其实是担心。可以软一点，但别聊起来。"""

# 同样的三更半夜，三种关系：陌生人听到「这个点不方便」，信任的人听到一句不耐烦的短句，
# 亲近的人听到的抱怨其实是担心。分档直接用 `plugins.affinity` 的，所以她说话的口径和
# 页面上那个数字是一致的。

# 以上几条是**通道默认**。一个角色愿意写得细一点时，`packs/<id>/voice/night.toml` 可以
# 覆盖其中任意几项（几点睡、几轮封顶、被吵醒的几句），`host._night` 持有这一份；
# 没写的字段回退到这里——见 `_rest_hours` / `_late_max` / `_night_cap` / `_night_text`。


def _safe_format(template: str, **fields: Any) -> str:
    """`str.format` 会为文本里没见过的花括号崩掉，而这些模板是角色自己写的。

    写错一个花括号不该让「她被叫醒」这件事整个失败——原样把那段话给她，至少她还能说话。
    """
    try:
        return template.format(**fields)
    except (KeyError, IndexError, ValueError):
        return template


class RestSchedule:
    """A night's sleep and the rounds it costs, kept apart from the message flow.

    Holds a back-reference to the `QQChannel` (the *host*): sleep reads the host's
    `config`, `_night`, `calendar`, `_clock`, `_flag`/`_flag_set`, `_rng`, `app.store`
    and `log`. Those stay on the channel — this object only gathers the logic that uses
    them, so the channel's main flow is not interrupted by calendar arithmetic.
    """

    def __init__(self, host: Any) -> None:
        self._host = host

    @property
    def sleeping(self) -> bool:
        """这一套作息对她生不生效。

        两处都能关：`.env` 的 `QQ_SLEEP=0`（整个部署都不睡），或她自己那份
        `voice/night.toml` 写 `enabled = false`（这个人没有作息）。任一一处关掉，
        `resting()` 一律回答 False——不掷骰子、不记睡眠账本、深夜那几条语气也不出现。

        它不是「今晚破例」，是「这个人没有作息」：机器人号、永远在线的设定，或者只是
        先跑起来看别的。想只挪钟点（九点睡改成十一点睡）不要动它，去改 `night.toml`。
        """
        if not self._host.config.sleep:
            return False
        return self._host._night.enabled != 0

    def resting(self, now: datetime | None = None) -> bool:
        """Whether this is an hour she would not be awake for.

        One sleep, not one rule: it starts when she went to bed and ends at nine the next
        morning. **What is on tomorrow** decides when it started — 23:00 when the next day is
        a workday, or 23:00 plus the hours she rolled when it is not (see `MAX_LATE_HOURS`).

        The reason it is written this way instead of 「现在是不是在 23–9 之间」: a sleep that
        crosses midnight belongs to the evening it started. The old check looked at
        *today's* date, so on a Friday she went to bed at 23:00, the calendar turned into
        Saturday (a day off), and she was awake again at 00:00 — one hour of sleep in the
        middle of a night. Attributing the sleep to the evening fixes that without a special
        case: 凌晨 0:30 属于昨晚那一觉，而昨晚要不要早睡，昨晚已经决定了。

        Only answers one question — 「主动开口要不要闭嘴」。有人叫她就照回，只是语气不一样
        （见 `_night_note`）：一条 @ 在凌晨被吞掉，比被吵醒更像坏掉。

        作息关着的时候恒为 False（见 `sleeping`）：那时候这个问题不存在，问了也是假的。
        """
        if not self.sleeping:
            return False
        local = _local_time(now or self._host._clock(), self._host.app.settings.timezone)
        sleep_h, wake_h = self._rest_hours()
        # 9 点前还属于昨晚那一觉；9 点之后这一觉属于今天。
        evening = local.date() if local.hour >= wake_h else local.date() - timedelta(days=1)
        start = self._sleep_at(evening)
        wake = datetime.combine(
            evening + timedelta(days=1), time(wake_h, 0), tzinfo=start.tzinfo
        )
        return start <= local < wake

    def _rest_hours(self) -> tuple[int, int]:
        """(几点上床, 几点醒)。

        默认是通道那两条常量（23 / 9）；角色的 `night.toml` 写了 `work` / `wake` 就用它。
        这就是「十岁的她九点睡」和「二十岁的她二十三点睡」共用同一套机制的入口。"""
        rule = self._host._night
        # -1 = 没写。不能用 `or`：0 点是午夜上床，会被当成「没写」而回退到 23 点。
        sleep_h = rule.work if rule.work >= 0 else REST_HOURS[0]
        wake_h = rule.wake if rule.wake >= 0 else REST_HOURS[1]
        return sleep_h, wake_h

    def _late_max(self) -> int:
        """最多再熬几小时。角色没写（late < 0）就走 `MAX_LATE_HOURS`。"""
        late = self._host._night.late
        return late if late >= 0 else MAX_LATE_HOURS

    def _night_cap(self) -> int:
        """被吵醒后最多聊几轮。角色没写就走 `NIGHT_CAP`。"""
        return self._host._night.cap or NIGHT_CAP

    def _night_text(self, key: str) -> str:
        """角色 `night.toml` 写了的就用它，否则回退到通道默认。

        `key` in (note, turn, ending, more, far, trust, close)."""
        own = getattr(self._host._night, key, "") or ""
        return own or {
            "note": NIGHT_NOTE, "turn": NIGHT_TURN, "ending": NIGHT_ENDING,
            "more": NIGHT_MORE, "far": NIGHT_FAR, "trust": NIGHT_TRUST,
            "close": NIGHT_CLOSE,
        }[key]

    def _zone(self) -> Any:
        return _zone(self._host.app.settings.timezone)

    def _off(self, day: date) -> bool:
        """这一天算不算休息日：`.env` 的两个覆盖优先，然后是祝日，最后是周末。"""
        if day.isoformat() in self._host.config.workdays:
            return False
        if day.isoformat() in self._host.config.holidays:
            return True
        return self._host.calendar.is_off(day)

    def _bed(self, evening: date, hour: int, wake_h: int) -> datetime:
        """把「N 点上床」落到具体时刻：比醒来还早的钟点，是**这一觉的第二天**。

        23:00 上床，钟面落在今晚；01:00 上床，钟面落在今晚这一觉的后半截，也就是明天。
        不这么分的话，`work = 1` 会被读成「**当天** 01:00 上床」：正午十二点去问，
        她从今天凌晨一点睡到明天早上七点，一整天都在那一觉里。
        """
        start = datetime.combine(evening, time(hour, 0), tzinfo=self._zone())
        if hour < wake_h:
            start += timedelta(days=1)
        return start

    def _sleep_at(self, evening: date) -> datetime:
        """那天晚上她几点上床：第二天的日历说了算，她的生日也说了算。

        明天要早起（工作日）→ `work` 那个钟点睡；明天没有安排（周末、祝日、调休放假）→ 掷一次
        骰子，在 `off` 之上再熬 0–`_late_max` 小时。问的是 `evening + 1 day`，不是 `evening`：
        「今晚能不能熬」取决于明天要不要上班，而不是今天上没上过班——周五晚上一样是熬夜的
        晚上，周日晚上不是。

        生日前夜不看明天：往后推 `BIRTHDAY_LATE_HOURS`（`night.toml` 可改）。和骰子取更晚的
        那个，不是相加——两个理由撞在一起不该变成通宵。
        """
        sleep_h, wake_h = self._rest_hours()
        bed_hour = sleep_h
        late = 0
        if self._off(evening + timedelta(days=1)):
            off = self._host._night.off if self._host._night.off >= 0 else sleep_h
            if off != sleep_h:
                bed_hour = off
            late = self._late_hours(evening)
        birthday = self._birthday_late(evening)
        if birthday > late:
            late = birthday
            self._note_birthday(evening, evening + timedelta(days=1), bed_hour + late)
        return self._bed(evening, bed_hour, wake_h) + timedelta(hours=late)

    def _birthday(self) -> tuple[int, int] | None:
        """她的生日 (月, 日)，来自 `characters.toml` 的 `birthday`；没写就是 None。"""
        roster = getattr(self._host.app, "characters", None)
        who = self._host.config.character
        if roster is None or not who:
            return None
        try:
            return roster.character(who).birthday
        except (KeyError, AttributeError):
            return None

    def _birthday_late(self, evening: date) -> int:
        """生日前夜能多熬几小时；不是生日前夜、或者没人写生日，就是 0。

        「生日前夜」= `evening + 1 day` 就是她的生日：这一觉跨过午夜，醒来之前日期已经变了。
        生日当天的晚上不算——那一天过完了，没有再熬的理由。
        """
        birthday = self._birthday()
        if birthday is None:
            return 0
        turning = evening + timedelta(days=1)
        if (turning.month, turning.day) != birthday:
            return 0
        rule = self._host._night.birthday_late
        hours = rule if rule >= 0 else BIRTHDAY_LATE_HOURS
        return max(0, min(MAX_LATE_HOURS, hours))

    def _note_birthday(self, evening: date, when: date, clock_hour: int) -> None:
        """生日前夜打一行日志；一夜只打一次（`resting()` 每轮都会问一次几点睡）。"""
        noted = self.__dict__.setdefault("_birthday_noted", set())
        if evening in noted:
            return
        noted.add(evening)
        self._host.log(
            f"qq: 她的生日（{when.month:02d}-{when.day:02d}）就快到了，这一晚晚点睡，"
            f"{clock_hour % 24:02d}:00" + ("（次日）" if clock_hour >= 24 else "")
        )

    def _late_hours(self, evening: date) -> int:
        """她今晚熬几个小时：掷一次，**存进 `qq_flags`**，这一夜都用这个数。

        不存的话，`resting()` 每轮都会掷一次骰子：同一个人 0:30 叫她是醒的、0:40 再叫
        就睡了，比不随机更像坏掉。键按「上床那天」记，并且**带上角色**（`sleep:<id>:<日期>`）：
        两个角色同住一台机器，不该共用同一个骰子。
        """
        key = f"sleep:{self._host.config.character}:{evening.isoformat()}"
        memo = self.__dict__.setdefault("_sleep_memo", {})
        if key in memo:
            return memo[key]
        stored = self._host._flag(key)
        if stored is not None:
            try:
                hours = max(0, min(self._late_max(), int(stored)))
                memo[key] = hours
                return hours
            except (TypeError, ValueError):
                pass
        try:
            hours = self._host._rng.randint(0, self._late_max())
        except Exception:  # 一个不认识的随机源不该把作息连同消息处理一起弄坏
            hours = 0
        memo[key] = hours
        self._host._flag_set(key, str(hours))
        tomorrow = (evening + timedelta(days=1)).isoformat()
        sleep_h, _ = self._rest_hours()
        off_h = self._host._night.off if self._host._night.off >= 0 else sleep_h
        clock = (off_h + hours) % 24
        when = f"{clock:02d}:00" + ("（次日）" if hours else "")
        self._host.log(
            f"qq: 明天 {tomorrow} 不上班"
            f"（{self._host.calendar.name(evening + timedelta(days=1)) or '休み'}），"
            f"今晚熬 {hours} 小时，{when} 睡"
        )
        return hours

    def _night_note(self, value: float, turn: int = 0, ends: int = 0) -> str:
        """The line that goes into the prompt when a reply has just woken her up.

        `turn` / `ends` are this sleep's budget: the model is told which round this is and
        which one has to be the last, because 「她会不会自己结束」 is not something a
        character can decide consistently across six turns without being told.
        """
        when = _local_time(self._host._clock(), self._host.app.settings.timezone)
        band = tier_of(value)
        how = self._host._night.how(band) or self._night_text(
            "close" if band in ("close", "intimate") else "trust" if band == "trust" else "far"
        )
        template = self._night_text("note")
        text = _safe_format(template, when=f"{when:%H:%M}", how=how)
        if turn and ends:
            step = "ending" if turn >= ends else "more"
            text += "\n" + _safe_format(
                self._night_text("turn"),
                turn=turn, ends=ends, how=self._night_text(step),
            )
        return text

    def _rest_window(self, local: datetime) -> tuple[str, datetime]:
        """(哪一觉, 几点醒). 用「醒来的那天」当编号：一夜之间只认这一觉。"""
        sleep_h, wake_h = self._rest_hours()
        if local.hour >= sleep_h:
            wake = (local + timedelta(days=1)).replace(
                hour=wake_h, minute=0, second=0, microsecond=0
            )
        else:
            wake = local.replace(hour=wake_h, minute=0, second=0, microsecond=0)
        return wake.strftime("%Y-%m-%d"), wake

    def _rest_state(self, key: str) -> dict[str, Any]:
        try:
            rows = self._host.app.store.query("SELECT value FROM qq_flags WHERE key = ?", (key,))
        except Exception:  # 没有那张表（channel 单独跑）也得能说话
            return {}
        if not rows:
            return {}
        try:
            data = json.loads(rows[0]["value"] or "{}")
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _rest_save(self, key: str, state: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            self._host.app.store.execute(
                "INSERT INTO qq_flags (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (key, json.dumps(state, ensure_ascii=False), now),
            )
        except Exception as exc:  # 记不住就算了，不能因为记账把这一轮带走
            self._host.log(f"qq: 今晚这几轮没记下来（{type(exc).__name__}: {exc}）")

    def _night_visit(
        self, scope: str, qq_id: str, value: float, *, owner: bool = False
    ) -> tuple[bool, int, int]:
        """这一次深夜的 @ 要不要开口，以及这是第几轮、第几轮结束。

        三件事是同一个状态：`rest:<角色>:<scope>:<qq>` 一行 JSON
        `{"w": 这一觉的编号, "t": 已经到第几轮, "n": 抽到的结束轮, "z": 已经睡了}`。
        换一觉自动从头开始，不需要任何人清理。键里有角色，因为换一个角色就是换一个人——
        成年那一版「今晚已经睡了」不该让幼年那一版在同一个夜里也闭嘴。

        疏远（好感 <40）的人第一次 @ 不回：睡着了第一声当作没听见。连续再叫一次才睁眼，
        而且结束轮最早也只能落在第二次——否则「第一次不回」和「第一轮就结束」互相矛盾。

        制作人不受这个限制：他和别处一样有豁免（群里不占冷却、不占额度、留言排最前）。
        半夜的私聊不该骰子一摇就断掉——他找得到她，她就一直回，只是语气是「被吵醒」那一档。
        """
        if owner:
            return True, 0, 0
        local = _local_time(self._host._clock(), self._host.app.settings.timezone)
        window, _wake = self._rest_window(local)
        key = f"rest:{self._host.config.character}:{scope}:{qq_id}"
        state = self._rest_state(key)
        if str(state.get("w")) != window:
            cap = self._night_cap()
            state = {
                "w": window,
                "t": 0,
                "n": min(cap, 1 + int(self._host._rng.random() * cap)),
            }
        if state.get("z"):
            return False, 0, 0  # 这一觉已经结束了，天亮前不再开口
        ends = int(state.get("n") or 1)
        distant = value < 40
        if distant:
            ends = max(ends, 2)
        turn = int(state.get("t") or 0) + 1
        state["t"], state["n"] = turn, ends
        if distant and turn < 2:
            self._rest_save(key, state)
            return False, 0, 0
        if turn >= ends:
            state["z"] = True
        self._rest_save(key, state)
        return True, turn, ends
