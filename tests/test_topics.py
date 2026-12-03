"""话题的温度 —— 只作用于「她自己起一句」，不碰回复。

这里钉的是数值：
- 周期内每提一次降 `step`，撞地板停；
- 跨周期继承但回暖（`inherit`），隔几个周期就回暖几次；
- 选择按 `temp ** alpha` 加权，冷题不是不可能，只是很难；
- 账是「这个房间在聊什么」，不是「她说了什么」——入站出站都数。

最后两条断言的是**边界**：`_interject`（接别人的话）的代码里不能出现 `topic_heat`，
否则温度迟早会渗进回复，那时「她为什么不回我」就变得无法解释。
"""

from __future__ import annotations

import inspect
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from channels import qq as qq_file
from channels import topics as topic_file
from core.store import Store
from plugins.packs import Pack

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)

POOL = """\
[heat]
period_days = 3
initial = 1.0
floor = 0.05
ceiling = 1.0
step = 0.2
inherit = 0.5
alpha = 2.0

[[topics]]
id = "a"
title = "甲"
nudge = "甲的方向"
keywords = ["甲"]

[[topics]]
id = "b"
title = "乙"
nudge = "乙的方向"
keywords = ["乙"]
"""


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        voice = self.root / "characters" / "packs" / "hers" / "voice"
        voice.mkdir(parents=True, exist_ok=True)
        (voice / "topics.toml").write_text(POOL, encoding="utf-8")
        self.store = Store(str(self.root / "db.sqlite"))
        self.addCleanup(self.store.close)
        self.store.migrate(topic_file.SCHEMA)
        self.book = topic_file.TopicBook(
            self.store,
            character=lambda: "hers",
            pack=lambda: Pack(self.root / "characters", "hers"),
            rng=random.Random(3),
            clock=lambda: NOW,
            zone="Asia/Tokyo",
        )

    def temp(self, topic_id: str, moment: datetime | None = None) -> float:
        heat, _ = self.book.rule()
        period = self.book.period(heat, moment)
        return self.book.temperature(topic_id, period, "hers", heat)


class TestTheNumbers(Base):
    def test_a_new_topic_starts_at_the_initial_temperature(self):
        self.assertAlmostEqual(self.temp("a"), 1.0)

    def test_each_mention_cools_it_by_one_step(self):
        self.book.note("甲")
        self.assertAlmostEqual(self.temp("a"), 0.8)
        self.book.note("甲")
        self.assertAlmostEqual(self.temp("a"), 0.6)

    def test_it_never_goes_below_the_floor(self):
        for _ in range(20):
            self.book.note("甲")
        self.assertAlmostEqual(self.temp("a"), 0.05)
        for _ in range(20):
            self.book.note("甲")
        self.assertAlmostEqual(self.temp("a"), 0.05, "到底就停，不穿地板")

    def test_a_mention_hits_every_matching_topic(self):
        self.assertEqual(sorted(self.book.note("甲和乙都在这句里")), ["a", "b"])
        self.assertAlmostEqual(self.temp("a"), 0.8)
        self.assertAlmostEqual(self.temp("b"), 0.8)

    def test_something_else_does_not_cool_anything(self):
        self.assertEqual(self.book.note("今天没什么特别的"), [])
        self.assertAlmostEqual(self.temp("a"), 1.0)


class TestAcrossPeriods(Base):
    def test_the_next_period_inherits_but_warms_up(self):
        for _ in range(5):
            self.book.note("甲")
        self.assertAlmostEqual(self.temp("a"), 0.05, "这个周期已经到底")
        later = NOW + timedelta(days=3)
        # 0.5 * 0.05 + 0.5 * 1.0
        self.assertAlmostEqual(self.temp("a", later), 0.525)

    def test_a_gap_of_several_periods_warms_up_once_per_period(self):
        for _ in range(5):
            self.book.note("甲")
        later = NOW + timedelta(days=6)
        # 0.05 -> 0.525 -> 0.7625
        self.assertAlmostEqual(self.temp("a", later), 0.7625)

    def test_a_period_is_three_days_and_does_not_drift(self):
        heat, _ = self.book.rule()
        first = self.book.period(heat, NOW)
        # 周期起点那天的东京正午（03:00 UTC），从它往后数：+1、+2 天同周期，+3 天换。
        noon = datetime(first.year, first.month, first.day, 3, 0, tzinfo=timezone.utc)
        self.assertEqual(self.book.period(heat, noon), first)
        self.assertEqual(self.book.period(heat, noon + timedelta(days=1)), first)
        self.assertEqual(self.book.period(heat, noon + timedelta(days=2)), first)
        self.assertNotEqual(self.book.period(heat, noon + timedelta(days=3)), first)


class TestThePick(Base):
    def test_a_cold_topic_is_rare_but_still_possible(self):
        for _ in range(3):
            self.book.note("甲")  # 1.0 - 0.6 = 0.4
        picks = [self.book.pick().topic.id for _ in range(300)]
        self.assertGreater(picks.count("b"), picks.count("a"), "热的那个该更多")
        self.assertGreater(picks.count("a"), 5, "冷题不该变成不可能")

    def test_an_empty_pool_gives_nothing(self):
        empty = topic_file.TopicBook(
            self.store,
            character=lambda: "hers",
            pack=lambda: Pack(self.root / "characters", "nobody"),
            clock=lambda: NOW,
            zone="Asia/Tokyo",
        )
        self.assertIsNone(empty.pick())
        self.assertEqual(empty.rule()[1], ())

    def test_the_report_says_where_each_topic_stands(self):
        self.book.note("甲")
        rows = {row["id"]: row for row in self.book.report()}
        self.assertAlmostEqual(rows["a"]["temp"], 0.8)
        self.assertEqual(rows["a"]["count"], 1)
        self.assertAlmostEqual(rows["b"]["temp"], 1.0)


class TestItStaysOutOfReplies(unittest.TestCase):
    def test_answering_somebody_never_reads_the_heat(self):
        """温度只管「她自己起一句」。接别人的话里出现 topic_heat 就是渗漏。"""
        for name in ("_interject", "_turn"):
            source = inspect.getsource(getattr(qq_file.QQChannel, name))
            self.assertNotIn("topic_heat", source, f"{name} 不该读温度")

    def test_speaking_up_is_the_one_that_picks(self):
        from channels.ambient import AmbientGate

        source = inspect.getsource(AmbientGate.speak_up)
        self.assertIn("topic_heat", source)
        self.assertIn("pick()", source)


if __name__ == "__main__":
    unittest.main()
