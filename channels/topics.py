"""话题的温度：她主动起话题时，别总从同一个地方取话。

问题不在「她没话说」，在「她老说同一件事」：素材池其实不大，而同一个提示下模型会反复
挑同一个（关东煮、冬季灯饰）。所以在**主动发起**这条路上加一层温度——每个主题有一个
温度，被提得越多越凉，越凉越不容易被挑中。

三件事必须分清，否则这套东西会渗到不该去的地方：

- **主动发起**（`ambient.speak_up` 的 `own`）：要挑主题，走温度。**这是本模块唯一的
  作用点。**
- **主动接话**（`_interject`）和**被叫到**（`@` / 叫名字）：不挑主题，也不受温度影响。
  她接谁的话由「那句有没有话接」决定，不是由「她今天还没聊过什么」决定。回一个人的
  话，主题是那个人给的，不归她选。
- **提及统计**：入站和出站都数，因为它衡量的是「这个房间最近在聊什么」，不是「她说了
  什么」。别人在回复里提了「关东煮」，这个房间就是热的——哪怕她一个字没说。

数值都在 `packs/<id>/voice/topics.toml` 的 `[heat]` 里，缺省值如下：

- **周期 3 天**，按 1970-01-01 对齐切分，所以边界不随部署时间漂移，重启也不重置；
- **温度**初值 1.0，上限 1.0，下限 0.05。下限不取 0：再冷也留一点被选中的可能，
  否则一个被聊坏的题目会永久退场，而人会变、季节会换；
- **周期内**每被提及一次降 `step`（0.2），线性：`T = max(floor, base - step * count)`。
  线性比指数好解释，也不会在第三次提及后就把温度砸到地板；
- **跨周期继承但回暖**：`base_new = inherit * T_last + (1 - inherit) * initial`，
  `inherit` 0.5。隔了 n 个周期就回暖 n 次（逐次迭代），所以冷门题几轮后自己回来；
- **选择时** `weight = temp ** alpha`，`alpha` 2.0。这就是「温度与随机性」的旋钮：
  alpha = 0 退化为完全均匀随机，alpha = 1 与温度成正比，2 表示温度差一倍、选中概率
  差四倍。它仍然按权重抽，不是取最大值——她偶尔还会回到冷题，只是不常。
"""

from __future__ import annotations

import random
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from core.settings import local_time

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS topic_heat ("
    " character_id TEXT NOT NULL,"
    " topic_id TEXT NOT NULL,"
    " period TEXT NOT NULL,"
    " count INTEGER NOT NULL DEFAULT 0,"
    " base REAL NOT NULL,"
    " updated_at TEXT NOT NULL,"
    " PRIMARY KEY (character_id, topic_id, period))",
)
"""一行 = 一个主题在一个周期里的账：被提了几次（`count`），以及这个周期开始时的温度
（`base`，从上一周期结转来的）。当前温度不存，由这两个算出来——存派生值是两份真相。"""

EPOCH = date(1970, 1, 1)
"""周期从这里对齐。挑一个常量而不是「部署那天」，是为了让边界可预测：任何一天都能算出
自己落在哪个周期里，换个进程、换台机器都一样。"""


@dataclass(frozen=True)
class Heat:
    """温度的四个数字和一个旋钮。角色可以在 `[heat]` 里覆盖任意一项。"""

    period_days: int = 3
    initial: float = 1.0
    floor: float = 0.05
    ceiling: float = 1.0
    step: float = 0.2
    inherit: float = 0.5
    alpha: float = 2.0

    @classmethod
    def of(cls, found: dict[str, Any]) -> "Heat":
        def number(key: str, default: float) -> float:
            try:
                return float(found.get(key, default))
            except (TypeError, ValueError):
                return float(default)

        initial = number("initial", 1.0)
        ceiling = max(number("ceiling", 1.0), initial)
        floor = min(max(number("floor", 0.05), 0.0), ceiling)
        return cls(
            period_days=max(1, int(number("period_days", 3))),
            initial=initial,
            floor=floor,
            ceiling=ceiling,
            step=max(0.0, number("step", 0.2)),
            inherit=min(max(number("inherit", 0.5), 0.0), 1.0),
            alpha=max(0.0, number("alpha", 2.0)),
        )


@dataclass(frozen=True)
class Topic:
    id: str
    title: str
    nudge: str
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class Choice:
    """一次挑选的结果。温度一起带出来，日志里才看得出「为什么是它」。"""

    topic: Topic
    temp: float


class TopicBook:
    """她的话题池，加一层温度。

    `character` 和 `pack` 都是**可调用**的：换角色要重启，但读的时候取现场值总比构造
    时抓一份死的安全。`note` 由通道在消息进来/出去时调，`pick` 只在 `speak_up` 里调。
    """

    def __init__(
        self,
        store: Any,
        character: Callable[[], str],
        pack: Callable[[], Any],
        *,
        rng: Any | None = None,
        clock: Callable[[], datetime] | None = None,
        zone: str = "Asia/Tokyo",
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store
        self._character = character
        self._pack = pack
        self._rng = rng or random.Random()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._zone = zone or "Asia/Tokyo"
        self._log = log or (lambda line: None)

    # ---- 她的池子

    def rule(self) -> tuple[Heat, tuple[Topic, ...]]:
        """参数和主题列表。文件不在、坏了，都当作「她没有话题池」——退回原来的提示词。"""
        pack = self._pack() if callable(self._pack) else self._pack
        path = pack.path("topics") if pack is not None else None
        if path is None:
            return Heat(), ()
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return Heat(), ()
        heat = Heat.of(data.get("heat") or {})
        topics: list[Topic] = []
        for one in data.get("topics") or ():
            if not isinstance(one, dict):
                continue
            tid = str(one.get("id") or "").strip()
            if not tid:
                continue
            topics.append(
                Topic(
                    id=tid,
                    title=str(one.get("title") or tid),
                    nudge=str(one.get("nudge") or ""),
                    keywords=tuple(str(word) for word in (one.get("keywords") or ()) if word),
                )
            )
        return heat, tuple(topics)

    # ---- 周期与温度

    def period(self, heat: Heat, moment: datetime | None = None) -> date:
        """这一刻落在哪个周期里（起点那天，东京时区）。"""
        day = local_time(moment or self._clock(), self._zone).date()
        span = max(1, heat.period_days)
        return EPOCH + timedelta(days=((day - EPOCH).days // span) * span)

    def _rows(self, character: str, period: date) -> dict[str, tuple[int, float]]:
        try:
            rows = self._store.query(
                "SELECT topic_id, count, base FROM topic_heat"
                " WHERE character_id = ? AND period = ?",
                (character, period.isoformat()),
            )
        except Exception:  # 还没有那张表：当作一张白纸
            return {}
        return {str(row["topic_id"]): (int(row["count"]), float(row["base"])) for row in rows}

    @staticmethod
    def _cool(base: float, count: int, heat: Heat) -> float:
        """周期内的降温：线性，撞到地板就停。"""
        return max(heat.floor, base - heat.step * max(0, count))

    def _carried(self, character: str, topic_id: str, period: date, heat: Heat) -> float:
        """这个周期开始时的温度：上一周期的收尾温度回暖一次（隔了几个周期就回暖几次）。"""
        try:
            rows = self._store.query(
                "SELECT period, count, base FROM topic_heat"
                " WHERE character_id = ? AND topic_id = ? AND period < ?"
                " ORDER BY period DESC LIMIT 1",
                (character, topic_id, period.isoformat()),
            )
        except Exception:
            return heat.initial
        if not rows:
            return heat.initial
        row = rows[0]
        last = self._cool(float(row["base"]), int(row["count"]), heat)
        try:
            last_period = date.fromisoformat(str(row["period"]))
        except ValueError:
            return heat.initial
        gaps = max(1, (period - last_period).days // max(1, heat.period_days))
        temp = last
        for _ in range(gaps):
            temp = heat.inherit * temp + (1.0 - heat.inherit) * heat.initial
        return min(heat.ceiling, max(heat.floor, temp))

    def temperature(
        self,
        topic_id: str,
        period: date,
        character: str,
        heat: Heat,
        rows: dict[str, tuple[int, float]] | None = None,
    ) -> float:
        """现在的温度。这一周期有账就用账，没有就取结转值。"""
        book = rows if rows is not None else self._rows(character, period)
        if topic_id in book:
            count, base = book[topic_id]
        else:
            count, base = 0, self._carried(character, topic_id, period, heat)
        return min(heat.ceiling, self._cool(base, count, heat))

    # ---- 两个入口：记账、挑选

    def note(self, text: str, moment: datetime | None = None) -> list[str]:
        """这句话提到了哪些主题，各记一次。返回命中的 id（给日志看）。

        一条话命中两个主题就两边都记——「便利店」和「吃辣」可以在同一句里。
        """
        said = (text or "").strip()
        if not said:
            return []
        heat, topics = self.rule()
        if not topics:
            return []
        hits = [topic for topic in topics if topic.keywords and any(k in said for k in topic.keywords)]
        if not hits:
            return []
        period = self.period(heat, moment)
        character = self._character()
        rows = self._rows(character, period)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for topic in hits:
            if topic.id in rows:
                count, base = rows[topic.id]
            else:
                count, base = 0, self._carried(character, topic.id, period, heat)
            try:
                self._store.execute(
                    "INSERT INTO topic_heat"
                    " (character_id, topic_id, period, count, base, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(character_id, topic_id, period)"
                    " DO UPDATE SET count = excluded.count, updated_at = excluded.updated_at",
                    (character, topic.id, period.isoformat(), count + 1, base, stamp),
                )
            except Exception as exc:  # 记不下也不该让她说不出话
                self._log(f"topics: 记不下 {topic.id}（{type(exc).__name__}）")
                return [t.id for t in hits]
        return [topic.id for topic in hits]

    def pick(self, moment: datetime | None = None) -> Choice | None:
        """按温度加权抽一个主题。池子空的返回 None，调用方退回原来的提示词。"""
        heat, topics = self.rule()
        if not topics:
            return None
        period = self.period(heat, moment)
        character = self._character()
        rows = self._rows(character, period)
        temps = [self.temperature(t.id, period, character, heat, rows) for t in topics]
        weights = [max(temp, 1e-6) ** heat.alpha for temp in temps]
        index = self._rng.choices(range(len(topics)), weights=weights, k=1)[0]
        return Choice(topic=topics[index], temp=temps[index])

    def report(self, moment: datetime | None = None) -> list[dict[str, Any]]:
        """温度的快照，给状态页和排查用：每个主题现在多少度、这周期被提了几次。"""
        heat, topics = self.rule()
        if not topics:
            return []
        period = self.period(heat, moment)
        character = self._character()
        rows = self._rows(character, period)
        out = []
        for topic in topics:
            count = rows[topic.id][0] if topic.id in rows else 0
            out.append(
                {
                    "id": topic.id,
                    "title": topic.title,
                    "temp": round(self.temperature(topic.id, period, character, heat, rows), 3),
                    "count": count,
                }
            )
        return out
