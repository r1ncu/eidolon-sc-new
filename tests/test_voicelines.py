"""特殊声线：有 `voices.toml` 的角色才多问一句、多一段提示词；没有的什么都不发生。

这里的例子刻意用两种**不同性质**的声线（软 / 冷），因为这套机制不是给某一种声线写的：
记号只是加速，判据是每副嗓子自己那句 `when`。
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from plugins import packs
from plugins.voicelines import VoiceLines


def write(root: Path, name: str, body: str = "x") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


VOICES = """
[[voices]]
name = "soft"
id = "soft-voice-id"
marks = "♡"
when = "她在撒娇、装乖，用甜的那一面说话"
hint = "这一句用软的那面说。"

[[voices]]
name = "cold"
id = "cold-voice-id"
marks = "（冷）"
when = "她在压着火，或者故意公事公办"
hint = "这一句用冷的那面说。"
"""


class FakeJudge:
    """A judge that answers from a dict and counts how often it was asked."""

    def __init__(self, answers: dict | None = None, *, boom: bool = False) -> None:
        self.answers = answers or {}
        self.boom = boom
        self.calls = 0

    async def ask(self, questions, *, said: str, brief: str = "", scene: str = ""):
        self.calls += 1
        if self.boom:
            raise RuntimeError("judge down")
        return {q.key: self.answers.get(q.key, False) for q in questions}


class TestTheRule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pack = packs.Pack(self.root, "someone")

    def test_a_character_with_one_voice_has_no_rule(self):
        rule = packs.voices_rule(self.pack)
        self.assertFalse(rule.on)
        self.assertIsNone(rule.pick("♡ 说什么呢"))

    def test_the_lines_come_from_her_own_file(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        rule = packs.voices_rule(self.pack)
        self.assertTrue(rule.on)
        self.assertEqual([line.name for line in rule.lines], ["soft", "cold"])
        self.assertEqual(rule.lines[0].id, "soft-voice-id")
        self.assertEqual(rule.lines[0].marks, ("♡",))

    def test_a_mark_picks_that_voice(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        rule = packs.voices_rule(self.pack)
        self.assertEqual(rule.pick("ありがと♡").name, "soft")
        self.assertEqual(rule.pick("（冷）そう。").name, "cold")
        self.assertIsNone(rule.pick("明日は十時集合。"), "没带记号 = 记号说不出话")

    def test_the_first_match_wins_in_file_order(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        rule = packs.voices_rule(self.pack)
        self.assertEqual(rule.pick("♡（冷）").name, "soft", "按文件顺序取第一个命中的")

    def test_a_broken_file_is_no_voices(self):
        write(self.root, "packs/someone/voice/voices.toml", "不是 toml ;;")
        self.assertFalse(packs.voices_rule(self.pack).on)

    def test_one_line_may_be_written_as_a_table(self):
        write(
            self.root,
            "packs/someone/voice/voices.toml",
            '[voices]\nname = "soft"\nid = "x"\nmarks = ["♡"]\n',
        )
        rule = packs.voices_rule(self.pack)
        self.assertTrue(rule.on)
        self.assertEqual(rule.pick("♡").id, "x")

    def test_a_voice_may_have_no_marks_at_all(self):
        """没有记号的声线（低声、公事公办那种）也是合法的：它靠 `when` 判，不靠记号。"""
        write(
            self.root,
            "packs/someone/voice/voices.toml",
            '[[voices]]\nname = "low"\nid = "low-id"\nwhen = "她压低声音说话"\n',
        )
        rule = packs.voices_rule(self.pack)
        self.assertTrue(rule.on)
        self.assertIsNone(rule.pick("什么记号都没有"), "记号不命中，等判官")
        self.assertEqual(rule.lines[0].marks, ())


class TestThePlugin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _plugin(self) -> VoiceLines:
        pack = packs.Pack(self.root, "someone")
        return VoiceLines(character=lambda: "someone", pack=lambda cid: pack)

    def test_without_the_file_the_judge_is_not_asked_anything(self):
        self.assertEqual(self._plugin().judge_questions(), (), "不加问题 = 不多一次判断")

    def test_with_the_file_each_voice_is_one_question(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        questions = self._plugin().judge_questions()
        self.assertEqual([q.key for q in questions], ["voice.soft", "voice.cold"])
        self.assertIn("她在撒娇、装乖", questions[0].ask)
        self.assertTrue(all(q.kind == "bool" for q in questions))

    def test_a_voice_without_when_is_not_judged(self):
        write(
            self.root,
            "packs/someone/voice/voices.toml",
            '[[voices]]\nname = "x"\nid = "x-id"\nmarks = "★"\n',
        )
        self.assertEqual(self._plugin().judge_questions(), (), "没写 when 就不该让模型猜")

    def test_no_hint_without_a_verdict(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        turn = SimpleNamespace(facts={})
        self.assertEqual(asyncio.run(self._plugin().prompt_sections(turn)), ())

    def test_the_verdict_puts_the_hint_in_the_turn_slot(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        plugin = self._plugin()
        turn = SimpleNamespace(facts={"voice.soft": True})
        sections = asyncio.run(plugin.prompt_sections(turn))
        self.assertEqual(len(sections), 1)
        self.assertIn("软的那面", sections[0].text)


class TestDecidingWhichVoice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _plugin(self) -> VoiceLines:
        pack = packs.Pack(self.root, "someone")
        return VoiceLines(character=lambda: "someone", pack=lambda cid: pack)

    def _decide(self, said: str, judge=None, default: str = "default-id") -> str:
        return asyncio.run(self._plugin().decide(said, judge=judge, default=default))

    def test_without_the_file_nothing_is_asked(self):
        judge = FakeJudge()
        self.assertEqual(self._decide("♡", judge=judge), "default-id")
        self.assertEqual(judge.calls, 0)

    def test_a_mark_decides_without_asking(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        judge = FakeJudge()
        self.assertEqual(self._decide("ありがと♡", judge=judge), "soft-voice-id")
        self.assertEqual(judge.calls, 0, "记号命中就不该再花一次请求")

    def test_no_mark_asks_the_judge(self):
        """这条是这次改动的核心：没有记号也要判得出来。"""
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        judge = FakeJudge({"voice.cold": True})
        self.assertEqual(self._decide("そうですか。", judge=judge), "cold-voice-id")
        self.assertEqual(judge.calls, 1)

    def test_nothing_matches_stays_default(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        judge = FakeJudge({})
        self.assertEqual(self._decide("明日は十時。", judge=judge), "default-id")

    def test_a_broken_judge_still_sends_the_line(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        judge = FakeJudge(boom=True)
        self.assertEqual(self._decide("明日は十時。", judge=judge), "default-id")

    def test_a_line_with_an_empty_id_falls_back(self):
        write(
            self.root,
            "packs/someone/voice/voices.toml",
            '[[voices]]\nname = "soft"\nid = ""\nmarks = "♡"\n',
        )
        self.assertEqual(self._decide("♡"), "default-id")
