"""The faces she sends unprompted: one for a speechless moment, one she was asked for.

Two of the sticker behaviours that do not belong to a command: `_maybe_face` answers a line
that needs no words with a tagged sticker (the model is asked only after the coin and the
throttle), and `_marked_sticker` is the `[贴纸]` she was asked for, throttled per room. The
command side (`/表情`, `/贴纸标`) stays in `qq.py` next to `_command`; the pack itself —
saving, listing, data urls — is `channels/stickers.py`, a different module with the same
root word.

`_cringe` (the model call that decides whether a line is 「难绷」) also stays in `qq.py`: it
shares `_name_of`, `CRINGE_ASK` and the `_JSON` scraper with the rest of the file, and moving
it would drag those along for one small method.
"""

import asyncio
from typing import Any

STICKER_EVERY = 600.0
"""Seconds before the same room may get another one of hers. A sticker is punctuation; ten
minutes is about as often as punctuation deserves."""


class FaceBook:
    """Sticker behaviours that are not commands, kept apart from the message flow.

    Holds a back-reference to the `QQChannel` (the *host*): the pack (`host.pack`), the
    config (`host.config.stickers` / `sticker_face` / `sticker_face_p`), the rng, the
    per-room throttle map (`host._marked`), the outbox, the log, and `_cringe` (which stays
    on the channel).
    """

    def __init__(self, host: Any) -> None:
        self._host = host

    def _sticker_row(self) -> dict[str, Any] | None:
        """Which sticker she would send.

        Her own collection first — those are the ones somebody chose to keep — and the room's
        pile only when the collection is empty. Drawing from both at once was the bug behind
        「收藏的表情叫不出来」: fourteen out of a hundred and eighty-four is a 7% draw, which
        reads as "never" over any number of evenings.
        """
        if self._host.pack is None or not self._host.config.stickers:
            return None
        return self._host.pack.pick(source="fav") or self._host.pack.pick()

    async def _maybe_face(self, group: str, heard: list[dict[str, str]]) -> bool:
        """一句让人无语的话，一张表情就够了——这张不用先问「她想说什么」。

        三道闸，便宜的先过：这张表情标了没有（没标就等于没这个功能）、硬币
        （`QQ_STICKER_FACE_P`）、十分钟的节流；都过了才花一次模型调用问「刚才有没有难绷的」。
        问一次的钱换一张表情，比每条群消息都问便宜得多；反过来，先问再掷骰子，
        等于每条消息都要付一次钱才决定不说。
        """
        tag = (self._host.config.sticker_face or "").strip()
        if not tag or self._host.pack is None or not self._host.config.stickers:
            return False
        if self._host._rng.random() >= float(self._host.config.sticker_face_p):
            return False
        now = asyncio.get_running_loop().time()
        if now - self._host._marked.get(group, -1e9) < STICKER_EVERY:
            return False
        row = self._host.pack.pick(tag)
        if row is None:
            return False
        if not await self._host._cringe(heard):
            return False
        if not await self._host.outbox.send_image(group, self._host.pack.data_url(row)):
            return False
        self._host._marked[group] = now
        self._host.log(f"qq: 发了一张「{tag}」（群里刚才那几句）")
        return True

    async def _marked_sticker(self, room: str, *, private: bool = False) -> bool:
        """The one she asked for with `[贴纸]`, throttled per room."""
        now = asyncio.get_running_loop().time()
        if now - self._host._marked.get(room, -1e9) < STICKER_EVERY:
            return False
        row = self._sticker_row()
        if row is None:
            return False
        self._host._marked[room] = now
        sent = await self._host.outbox.send_image(room, self._host.pack.data_url(row), private=private)
        if sent:
            self._host.log(f"qq: 发了一张表情（{row.get('tag') or '收藏'}）")
        return sent
