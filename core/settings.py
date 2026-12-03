"""What the server needs to know, read once from the environment.

Three variables are required, and they are the same three the old deployment already
uses, so a `.env` from there works here unchanged. The rest have defaults that let the
kernel run on one machine with no arguments; each one belongs to a plugin that is switched
off when its value is empty, which is why there are no "optional feature" flags.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULTS = {
    "SCCORE_HOST": "0.0.0.0",
    "SCCORE_PORT": "8100",
    "SCCORE_DB": "scbot.db",
    "SCCORE_MEDIA": "media",
    "SCCORE_CHARACTERS": "characters",
    "SCCORE_CHARACTERS_CONFIG": "characters.toml",
    "SCCORE_TURNS_PER_HOUR": "60",
    "SCCORE_AFFINITY_START": "20",
    "SCCORE_PHOTOS_PER_HOUR": "8",
    "SCCORE_HISTORY_TURNS": "20",
    "SCCORE_VOICED_BY": "",
    "SCCORE_TIMEZONE": "Asia/Tokyo",
    "SCCORE_RECALL": "off",
    "SCCORE_RECALL_TOP": "4",
    "SCCORE_RECALL_MIN": "0.35",
    "SCCORE_RECALL_GATE": "off",
    "SCCORE_STORIES": "off",
    "SCCORE_CALL": "auto",
    "SCCORE_EMBEDDING_MODEL": "Qwen/Qwen3-Embedding-0.6B",
    "SCCORE_FREQUENCY_PENALTY": "0.25",
    "SCCORE_PRESENCE_PENALTY": "0.25",
}


@dataclass(frozen=True)
class Settings:
    base_url: str
    api_key: str
    model: str
    host: str = "0.0.0.0"
    port: int = 8100
    db: str = "scbot.db"
    media: str = "media"
    characters: str = "characters"
    characters_config: str = "characters.toml"
    affinity_start: float = 20.0
    """陌生人起步的好感度（0–100）。40 是「信任」，所以默认落在「疏远」档：没见过的人先听到
    营业声线（夹子），聊熟了才慢慢往「信任」爬。这也决定静置时的回升上限——不会因为几天没人
    说话就自己涨成熟人。"""
    call: str = "auto"
    """Whether a phone call is a thing that can happen here: `auto`, `off` or `on`.

    `auto` follows the voice model — with `FISH_AUDIO_API_KEY` set the page draws the phone key
    and she may ask him to call; without it the key is not drawn and she never asks, because
    asking for a call she cannot receive is a promise nobody can keep. This is the whole reason
    it is a setting rather than a line in her persona: the rule has to change when the
    deployment does, and a rule written into `fuyuko-dm.md` would still be there after the voice
    model arrives.

    `off` is the manual kill switch (voice configured, still no calls). `on` forces it even
    without a voice — only for looking at the prompt, since the call backend itself is not
    ported: realtime would be microphone → recognition → model → synthesis → speaker with a
    turn-taking judge on top."""
    turns_per_hour: int = 60
    photos_per_hour: int = 8
    history_turns: int | None = 20
    voiced_by: str | None = None
    judge_model: str = ""
    """The model that answers the plugins' questions. Empty means the chat model: one key
    is enough to run everything, and a second model is a tuning decision."""
    judge_base_url: str = ""
    judge_api_key: str = ""
    """Where the judge model lives, when it is not the chat model's service — upstream's
    JEV (`typesafe/jev-1.13` through OpenRouter) is one such: the chat stays where it is,
    the judgement moves. Both empty means the chat model's own service and key."""
    recall: str = "off"
    """How her facts file (`characters/facts/<id>.md`) reaches the prompt: `off` (the sheet
    only), `whole` (the file, in the cached persona slot) or `vector` (cut up, embedded,
    the nearest few per turn). See `plugins/recall.py`."""
    recall_top: int = 4
    recall_min: float = 0.35
    recall_gate: str = "off"
    """`judge` asks the judge whether the turn needs her facts at all, which is upstream's
    JEV gate; `off` looks on every turn."""
    stories: str = "off"
    """`on` lets a turn carry one or two scenes from `facts/<id>-stories/` when the words
    it says name a topic in `world/<id>-stories.toml`. See `plugins/stories.py`."""
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    fish_key: str = ""
    fish_base_url: str = ""
    fish_proxy: str = ""
    """合成语音时走的 HTTP 代理，例如 `http://192.168.1.14:7890`。空 = 直连。

    单独一个变量，不是 `HTTPS_PROXY`：这台机器连 Fish Audio 要走代理，连 chat LLM 走直连
    ——国内域名绕一圈代理只会更慢，绕不好还会失败。只有 `Voice` 读它。"""
    fish_model: str = "s3-pro-free"
    """Fish Audio 的模型。**这一项决定像不像。**

    名字和上游 `eidolon-sc` 的 `FishAudioModel` 一致：`s2.1-pro-free`（默认，免费档最新一代）、
    `s2.1-pro`、`s2-pro`、`drama-3`（能读 `<whisper>` 这类配对标签，按字符计费）、`s1`（旧）。"""
    timezone: str = "Asia/Tokyo"
    """她的一天从哪一点开始：记忆、额度、空间日历、群里的作息，全按这个时区。

    默认日本（UTC+9），因为**她是日本人**——她的「深夜」「早上」「该睡了」都是日本时间，
    顺着部署地算等于让她活在中国时间里。她不需要知道群里的钟怎么走。"""
    frequency_penalty: float = 0.25
    """重复词的惩罚（0–2，OpenAI 兼容）。0 = 不管。

    模型在一轮里反复用同样的词是「AI 味」的一半来源：她会在**同一个晚上**翻来覆去用「灯饰」
    「关东煮」这种最典型的意象，因为那是训练语料里最高频的冬季词。给一点惩罚，让它换词。
    设太高会把正常的助词也罚掉，读起来结巴——0.2–0.3 是温和值。"""
    presence_penalty: float = 0.25
    """已经出现过的词再出现时的惩罚（0–2）。和 `frequency_penalty` 一起用：一个管「说过的词」，
    一个管「说过的话题」。同样 0.2–0.3 温和起步。"""

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None, *, require_credentials: bool = True
    ) -> "Settings":
        env = os.environ if env is None else env
        needed = {
            "CHAT_LLM_BASE_URL": env.get("CHAT_LLM_BASE_URL", "").strip(),
            "CHAT_LLM_API_KEY": env.get("CHAT_LLM_API_KEY", "").strip(),
            "CHAT_LLM_MODEL": env.get("CHAT_LLM_MODEL", "").strip(),
        }
        missing = [name for name, value in needed.items() if not value]
        if missing and require_credentials:
            raise RuntimeError("缺少环境变量：" + "、".join(missing))
        history = _int(env, "SCCORE_HISTORY_TURNS")
        return cls(
            base_url=needed["CHAT_LLM_BASE_URL"],
            api_key=needed["CHAT_LLM_API_KEY"],
            model=needed["CHAT_LLM_MODEL"],
            host=env.get("SCCORE_HOST", DEFAULTS["SCCORE_HOST"]),
            port=_int(env, "SCCORE_PORT"),
            db=env.get("SCCORE_DB", DEFAULTS["SCCORE_DB"]),
            media=env.get("SCCORE_MEDIA", DEFAULTS["SCCORE_MEDIA"]),
            characters=env.get("SCCORE_CHARACTERS", DEFAULTS["SCCORE_CHARACTERS"]),
            characters_config=env.get(
                "SCCORE_CHARACTERS_CONFIG", DEFAULTS["SCCORE_CHARACTERS_CONFIG"]
            ),
            turns_per_hour=_int(env, "SCCORE_TURNS_PER_HOUR"),
            affinity_start=_float(env, "SCCORE_AFFINITY_START"),
            photos_per_hour=_int(env, "SCCORE_PHOTOS_PER_HOUR"),
            history_turns=None if history == 0 else history,
            voiced_by=env.get("SCCORE_VOICED_BY") or None,
            judge_model=env.get("SCCORE_JUDGE_MODEL", "").strip(),
            judge_base_url=env.get("SCCORE_JUDGE_BASE_URL", "").strip(),
            judge_api_key=env.get("SCCORE_JUDGE_API_KEY", "").strip(),
            recall=_choice(env, "SCCORE_RECALL", ("off", "whole", "vector")),
            recall_top=_int(env, "SCCORE_RECALL_TOP"),
            recall_min=_float(env, "SCCORE_RECALL_MIN"),
            recall_gate=_choice(env, "SCCORE_RECALL_GATE", ("off", "judge")),
            stories=_choice(env, "SCCORE_STORIES", ("off", "on")),
            call=_choice(env, "SCCORE_CALL", ("auto", "off", "on")),
            embedding_base_url=env.get("SCCORE_EMBEDDING_BASE_URL", "").strip(),
            embedding_api_key=env.get("SCCORE_EMBEDDING_API_KEY", "").strip(),
            embedding_model=env.get("SCCORE_EMBEDDING_MODEL", DEFAULTS["SCCORE_EMBEDDING_MODEL"]).strip()
            or DEFAULTS["SCCORE_EMBEDDING_MODEL"],
            fish_key=env.get("FISH_AUDIO_API_KEY", "").strip(),
            fish_base_url=env.get("FISH_AUDIO_BASE_URL", "").strip(),
            fish_proxy=env.get("FISH_AUDIO_PROXY", "").strip(),
            fish_model=_fish_model(env),
            timezone=env.get("SCCORE_TIMEZONE", DEFAULTS["SCCORE_TIMEZONE"]).strip()
            or DEFAULTS["SCCORE_TIMEZONE"],
            frequency_penalty=_float(env, "SCCORE_FREQUENCY_PENALTY"),
            presence_penalty=_float(env, "SCCORE_PRESENCE_PENALTY"),
        )


def _int(env: Mapping[str, str], name: str) -> int:
    raw = env.get(name, DEFAULTS[name]).strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 应该是一个整数，而不是 {raw}") from exc


def _float(env: Mapping[str, str], name: str) -> float:
    raw = env.get(name, DEFAULTS[name]).strip()
    try:
        return float(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 应该是一个小数，而不是 {raw}") from exc


def _choice(env: Mapping[str, str], name: str, allowed: tuple[str, ...]) -> str:
    raw = env.get(name, DEFAULTS[name]).strip().lower()
    if raw not in allowed:
        raise RuntimeError(f"环境变量 {name} 只能是 {'、'.join(allowed)}，而不是 {raw}")
    return raw


FISH_MODELS: tuple[str, ...] = (
    "s3-pro-free",
    "s3-pro",
    "s2.1-pro-free",
    "s2.1-pro",
    "s2-pro",
    "drama-3",
    "s1",
)
"""Fish Audio 的模型名。

`s3-pro-free` 排第一（20261203）：S3 Pro 的免费档，同一套语气语法，方括号指令执行得比
`s2.1-pro` 明显（实测 `[laughing loudly]` 让它多笑 1.4 秒，s2.1 只多 0.2 秒），配对标签
`<whisper>` 也认。它的 `latency` 不能用 `low`。

`s2.1-pro-free` 留在清单里只是为了让旧部署的 `.env` 不炸：官方模型清单里已经不再列它，
新配的部署不该再写这个名字。`s1` 2026-12-31 退役，之后请求会被当成 `s3-pro` 计费。
"""


def _fish_model(env: Mapping[str, str]) -> str:
    """A listed model name, or a startup error naming the ones that exist.

    Not `_choice`: that lowercases, and a model name that silently changed case would be a
    404 from Fish Audio at the worst possible moment (mid-reply) instead of here.
    """
    raw = (env.get("FISH_AUDIO_MODEL") or "").strip() or FISH_MODELS[0]
    if raw not in FISH_MODELS:
        raise RuntimeError(
            f"环境变量 FISH_AUDIO_MODEL 只能是 {'、'.join(FISH_MODELS)}，而不是 {raw}"
        )
    return raw


def load_env(path: str | Path) -> dict[str, str]:
    """`KEY=VALUE` lines from a `.env`, without overriding what is already set.

    The same shape the old deployment's `.env` has: comments with `#`, no quoting rules
    beyond stripping a matched pair, no interpolation. A `.env` that needs more than this
    is a `.env` that should be environment variables.
    """
    found: dict[str, str] = {}
    file = Path(path)
    if not file.exists():
        return found
    for line in file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(name, value)
        found[name] = value
    return found


FIXED_OFFSETS = {"Asia/Tokyo": 9, "Asia/Shanghai": 8, "UTC": 0}
"""两个不带夏令时的时区，写死偏移。

`ZoneInfo` 要有系统时区库（Linux 有，某些机器上要装 `tzdata`）。装不上时退回这里，
而不是退回「跑代码的这台机器的时区」—— 后者会让她在开发机上 23:30 醒着、在服务器上
23:30 睡着，同一个时间两种行为。日本和中国都没有夏令时，写死是准确的。"""


def zone(name: str | None) -> Any:
    """一个时区对象。没有 tzdata 时退回写死偏移（日本 +9，中国 +8，两者都没有夏令时）。

    全仓只有这一份：作息、深夜、主动搭话、记忆文件的时间戳都用它，免得一份对、
    另一份退成 UTC（差九小时）的不一致。`app.py` 那个处理 None 的版本是给网页端
    「浏览器时区」用的，逻辑不同，留在那里。
    """
    key = name or "UTC"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(key)
    except Exception:
        return timezone(timedelta(hours=FIXED_OFFSETS.get(key, 0)))


def local_time(now: datetime, tz: str | None) -> datetime:
    """The same instant, on the clock where she lives."""
    name = tz or "UTC"
    try:
        from zoneinfo import ZoneInfo

        return now.astimezone(ZoneInfo(name))
    except Exception:
        hours = FIXED_OFFSETS.get(name)
        if hours is not None:
            return now.astimezone(timezone(timedelta(hours=hours)))
        return now.astimezone()
