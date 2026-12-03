"""Her voice, when somebody has paid for one.

Upstream voices every segment through Fish Audio while the reply streams, which is what a
call needs. This file does the page's version: a reply, on demand, as one mp3 — the shape
a browser can play without a call layer.

The important part is what happens without a key: the plugin reports itself switched off
with a reason, the page hides the button, and nothing else changes. A voice that cannot be
bought must never be a server that cannot start.
"""

import base64
import json
import urllib.request
from typing import Any

from core.plugin import Plugin, Route

DEFAULT_BASE = "https://api.fish.audio"
DEFAULT_MODEL = "s3-pro-free"
"""Fish Audio 的模型。**这一行决定了像不像。**

`s1` 是上一代，同一个 `voice_id` 念出来也和本人差得远（20261119 实测：听感完全不像）。
`FISH_AUDIO_MODEL` 可以改（清单在 `core/settings.py::FISH_MODELS`）：

- `s3-pro-free` S3 Pro 的免费档，默认。语气语法和 `s2.1-pro` 同一套，但方括号指令执行得
  更明显（20261203 实测：`[laughing loudly]` 多笑 1.4 秒，s2.1 只 0.2 秒；`[banana]` 这种
  无意义标签不会被念出来，静默忽略）。`latency` 不能用 `low`，所以这里固定传 `normal`。
- `s3-pro` 同一个模型，$15 / 百万 UTF-8 字节。写错成这个会真的开始扣钱。
- `drama-3` 表现力最强的一档（哭、怒、笑），按字符计费
- `s2.1-pro-free` 已经不在官方模型清单里了，留着只是让旧 `.env` 不炸
- `s1` 旧模型，2026-12-31 退役
"""

DEFAULT_SAMPLE_RATE = 44100
"""合成采样率。上游 HTTP 合成用的也是这个数；不传时 Fish Audio 自己挑，听感会偏薄。

合法值只有 8000 / 16000 / 24000 / 32000 / 44100，别的值会 400。"""

TIMEOUT = 60.0


class Voice(Plugin):
    name = "voice"

    def __init__(
        self,
        api_key: str = "",
        *,
        base_url: str = DEFAULT_BASE,
        model: str = DEFAULT_MODEL,
        proxy: str = "",
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        open_post: Any | None = None,
    ) -> None:
        self._key = (api_key or "").strip()
        self._base = (base_url or DEFAULT_BASE).rstrip("/")
        self._model = model or DEFAULT_MODEL
        self._proxy = (proxy or "").strip()
        self._sample_rate = int(sample_rate)
        self._post = open_post or self._request
        self._opener = urllib.request.build_opener(*self._handlers())

    @property
    def model(self) -> str:
        """Which Fish Audio model is speaking. `channels/` needs it to decide whether the
        delivery cues in a line should stay in the text or be stripped before synthesis."""
        return self._model

    @property
    def ready(self) -> bool:
        return bool(self._key)

    def capabilities(self) -> dict[str, object]:
        if not self.ready:
            return {"enabled": False, "why": "needs FISH_AUDIO_API_KEY"}
        return {"enabled": True, "model": self._model, "format": "mp3"}
        # 采样率写进 payload，不在这里报：页面只关心「能不能出声」。

    def speak(self, text: str, voice_id: str) -> bytes:
        """One mp3 for one line. `voice_id` comes from the character's configuration —
        the kernel never learns that voices exist."""
        if not self.ready:
            raise RuntimeError("no_key")
        payload = {
            "text": text.strip(),
            "format": "mp3",
            "sample_rate": self._sample_rate,
            "mp3_bitrate": 128,
            "latency": "normal",
            "reference_id": voice_id,
        }
        return self._post(payload)

    def _request(self, payload: dict) -> bytes:
        request = urllib.request.Request(
            f"{self._base}/v1/tts",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._key}",
                "model": self._model,
            },
            method="POST",
        )
        with self._opener.open(request, timeout=TIMEOUT) as response:
            return response.read()

    def _handlers(self) -> list:
        """An explicit proxy, or nothing.

        Nothing means *no proxy at all* rather than "read `HTTPS_PROXY`": on this deployment
        the chat model is domestic and the voice is not, and one global variable cannot say
        both. A wrong proxy here would turn a working reply into a failed one.
        """
        if not self._proxy:
            return [urllib.request.ProxyHandler({})]
        return [urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy})]

    def routes(self) -> dict[tuple[str, str], Route]:
        async def tts(query, body):  # noqa: ANN001 - plugin.Route
            if not self.ready:
                return {"error": "voice.off"}
            text = str(body.get("text") or "").strip()
            voice_id = str(body.get("voice_id") or "").strip()
            if not text or not voice_id:
                return {"error": "voice.needs_text_and_voice"}
            try:
                audio = self.speak(text[:600], voice_id)
            except Exception as exc:  # the page says "no voice this time", the turn stands
                return {"error": f"{type(exc).__name__}: {exc}"}
            return {"audio": "data:audio/mpeg;base64," + base64.b64encode(audio).decode("ascii")}

        return {("POST", "/api/voice"): tts}
