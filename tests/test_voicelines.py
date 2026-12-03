"""声线：有 `voices.toml` 的角色才多问一句、多一段提示词；没有的什么都不发生。"""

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
name = "cute"
id = "cute-voice-id"
marks = "♡、〜"
when = "这一句她在放甜的那一面"
hint = "这一句用甜的那面说。"

[[voices]]
name = "cold"
id = "cold-voice-id"
marks = "（冷）"
hint = "这一句用冷的那面说。"
"""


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
        self.assertEqual([line.name for line in rule.lines], ["cute", "cold"])
        self.assertEqual(rule.lines[0].id, "cute-voice-id")
        self.assertEqual(rule.lines[0].marks, ("♡", "〜"))

    def test_a_mark_picks_that_voice(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        rule = packs.voices_rule(self.pack)
        self.assertEqual(rule.pick("ありがと♡").name, "cute")
        self.assertEqual(rule.pick("（冷）そう。").name, "cold")
        self.assertIsNone(rule.pick("明日は十時集合。"), "没带记号就用默认那把")

    def test_the_first_match_wins_in_file_order(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        rule = packs.voices_rule(self.pack)
        self.assertEqual(rule.pick("♡（冷）").name, "cute", "按文件顺序取第一个命中的")

    def test_a_broken_file_is_no_voices(self):
        write(self.root, "packs/someone/voice/voices.toml", "不是 toml ;;")
        self.assertFalse(packs.voices_rule(self.pack).on)

    def test_one_line_may_be_written_as_a_table(self):
        write(
            self.root,
            "packs/someone/voice/voices.toml",
            '[voices]\nname = "cute"\nid = "x"\nmarks = ["♡"]\n',
        )
        rule = packs.voices_rule(self.pack)
        self.assertTrue(rule.on)
        self.assertEqual(rule.pick("♡").id, "x")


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
        self.assertEqual([q.key for q in questions], ["voice.cute", "voice.cold"])
        self.assertEqual(questions[0].ask, "这一句她在放甜的那一面")
        self.assertTrue(all(q.kind == "bool" for q in questions))

    def test_no_hint_without_a_verdict(self):
        import asyncio

        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        turn = SimpleNamespace(facts={})
        self.assertEqual(asyncio.run(self._plugin().prompt_sections(turn)), ())

    def test_the_verdict_puts_the_hint_in_the_turn_slot(self):
        import asyncio

        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        plugin = self._plugin()
        turn = SimpleNamespace(facts={"voice.cute": True})
        sections = asyncio.run(plugin.prompt_sections(turn))
        self.assertEqual(len(sections), 1)
        self.assertIn("甜的那面", sections[0].text)

    def test_no_file_means_the_default_voice_id(self):
        self.assertEqual(self._plugin().voice_id("ありがと♡", "default-id"), "default-id")

    def test_a_mark_switches_the_voice_id(self):
        write(self.root, "packs/someone/voice/voices.toml", VOICES)
        plugin = self._plugin()
        self.assertEqual(plugin.voice_id("ありがと♡", "default-id"), "cute-voice-id")
        self.assertEqual(plugin.voice_id("明日は十時。", "default-id"), "default-id")

    def test_a_line_with_an_empty_id_falls_back(self):
        write(
            self.root,
            "packs/someone/voice/voices.toml",
            '[[voices]]\nname = "cute"\nid = ""\nmarks = "♡"\n',
        )
        self.assertEqual(self._plugin().voice_id("♡", "default-id"), "default-id")
