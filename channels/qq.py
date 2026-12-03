"""The channel: one message in, a few messages out.

This is the only file that knows both a QQ chat and the kernel, and it knows the chat
through three narrow things: an event shape, an action name, and a person's number. Everything
else — who she is, what she remembers, how many turns are left — belongs to the kernel and its
plugins, which is why this file has no prompt text and no database tables of its own.

The sequence for one message is fixed:

    filter → dedupe → merge → (cooldown) → identity → conversation → sections → engine
           → events → segments → outbox

Three of those steps exist because a group is not a private chat:

- **filter**, before anything is stored: fifty people talking is a stream of events, and only
  the ones addressed to her — an @, or her name said out loud — are worth a database row.
- **merge**, because 「在吗」「在吗？」 is one thought in two messages and should cost one turn.
- **cooldown**, because a person can @ her twice in five seconds and there is nothing to say
  the second time.

A private chat keeps the merge window (the same person types the same way) and drops the
other two: there is nobody to be addressed by, and a chat with the producer is a conversation,
not a queue of @s. What it does not drop is the register — in a group she is public because
somebody is always watching; alone with him she is herself.

A fourth step exists because a group is also a room she is simply in:

- **interject**, after the filter: nine times out of ten a message that is not for her goes by
  untouched. Now and then she says something anyway — that is what being in a group looks
  like, and a bot that only ever answers @s reads as a command line. The lines she reacts to
  live in memory for one turn and are never stored.

A fifth covers the other half of being in a room: somebody said her name. An @ is a call, and
so is her name in the text; both go to `_called`, where she reads the last few lines and
decides for herself whether to answer — declining is one of the answers, and it is logged.
A call used to arrive alone and be answered alone; now the room travels with it, which is what
`seen` in the presence section is for.

No context is carried between people, and none is carried across a group's messages either
beyond those few lines: she hears the sentence she was called with and what was said around
it. The honesty rule for that lives in the group presence section — this file must not quietly
invent a summary of what it did not keep. A private chat is the opposite case and is kept like
the web page keeps one: as a conversation.
"""

import asyncio
import base64
import json
import random
import re
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from core.events import SegmentComplete, SegmentDelta, TurnDone, TurnFailed, TurnRejected
from core.llm import ChatMessage
from core.prompt import Section, Slot
from core.protocol import cues as cue_file
from core.protocol.reply import PhotoTagged, unquote
from core.settings import local_time as _local_time
from plugins import packs as pack_file
from plugins import tease as tease_file
from plugins.affinity import label as tier_label

from . import calendar as calendar_file
from . import outbox as box
from . import romance
from . import stage as stage_file
from . import stickers as pack
from . import topics as topics_file
from . import texts
from .digest import DM as DIGEST_DM, GROUP as DIGEST_GROUP, Digest
from .interests import Interest
from .identities import Identities
from .presence import GROUP, OWNER, PRIVATE, STRANGER, Presence
from .world import World
from .rest import RestSchedule, NIGHT_CAP
from .ambient import AmbientGate
from .faces import FaceBook
from .love import RomanceGate, CONFESS_OK, CONFESS_NO

MAX_PHOTOS = 2
MAX_PHOTO_BYTES = 6 * 1024 * 1024
_CQ = re.compile(r"\[CQ:[^\]]*\]")

VOICE_CHARS = 150
"""一条语音念多少字为止。

QQ 的语音条上限是 60 秒，日语大约 150 字就顶到了。主动搭话本来就短（「红茶泡好了却忘了
喝。……已经凉了。」十几秒），超长的多半是模型把两段话写进了一个 `<ja>` 里——截断比让整条
语音发不出去好，也比合成 3 分钟再被 QQ 拒收好。"""

SWITCHES: tuple[tuple[str, str], ...] = (
    ("enabled", "enabled"),
    ("private", "private"),
    ("private_open", "private_open"),
    ("called", "called"),
    ("ambient", "ambient"),
    ("stickers", "stickers"),
    ("digest", "digest"),
    ("qzone", "qzone"),
    ("image", "image"),
)
"""网页「设置 → 插件 → QQ 聊天插件」里那几个开关，和它们各自改 `QQConfig` 的哪个字段。

一张表，两边读：通道按它把开关铺到配置上，网页按它列出要画哪几行。名字是给网页当 id 用的，
人话写在文案表里（那是界面的事，不是通道的事）。

为什么不改 `.env` 而是在库里另存一层：`.env` 是启动时读一次的，改一次要重启一次；「今天想不想
在群里说话」不该是一次重启的事。库里存的是**覆盖**，没存过的仍然按 `.env` 来——部署者写的那份
配置始终是默认值，网页只改它动过的那几项。
"""
_DM = "dm"
THREAD_DM = "qq:dm"

GROUP_SURFACE = "group"
DM_SURFACE = "dm"
"""The two relationships the channel keeps apart.

Owner or not, a group and a private chat are not the same relationship: in a room of fifty
she is performing, and a bad night there must not lower what he has with her alone. The page
keeps a third number of its own.
"""

SHARED = frozenset({"表情", "好感"})
"""Commands whose *default* audience is the room rather than the producer.

Which of them are actually open is `QQ_SHARED_COMMANDS` (see `_shared_command`); this set is
only the ones that are allowed to be. A name not in here is always the producer's, whatever
the variable says — `/静音` and `/重载` must not become a group menu by a typo in a .env.
"""

_CANON = {"affinity": "好感", "sticker": "表情"}
"""Aliases → the name `SHARED` is written in. `/affinity` and `/好感` are the same command;
only one of them needs to be a name this file recognises."""

SHARED_GAP = 15.0
"""Seconds between two uses of the same shared command by the same member. Fifty people with
one button is a flood; fifteen seconds is slower than anyone types 「/表情」 twice on purpose."""

IDLE_QUIET_HOURS = (9, 23)
"""The hours she will start a conversation of her own in, local time. Night is quiet on
purpose — a bot that says something of its own at four in the morning is a bot you mute.

Kept for the private-chat ping (which is a different thing from a room) — the rooms read
`QQChannel.resting`, which knows about weekends and holidays."""

PHOTO_NOTE = """【这个私聊里你可以发图】想让对方看到一张图的时候，把 `<photo>…</photo>` 写在
**整段回复的最前面**，里面只写这张图拍的是什么（一个短语，别写成长句），程序会照着它把图
做出来发给他。标记之后照常写你要说的话。

想发才写：说了「给你发一张」却没有标记，是空头支票。大多数时候一句话就够了，不用每张都配。
图要符合你的身份和这个私聊的分寸。"""

"""Telling her about a capability that only exists when a painter is wired in.

The `<photo>` tag is in the reply format already, so this section teaches the *one* thing the
protocol cannot: that writing it now actually produces a picture. Saying so when no painter
exists would be a promise the channel cannot keep, hence the guard at the call site."""

OWN_NUDGE = (
    "（没有人叫你。你想说什么就说什么，不必接他们的话。"
    "说一件手上的事、刚注意到的东西，或者突然想到的一件小事；"
    "换个方向，别重复刚才说过的。）"
)
"""What stands in the user's place when the turn is a thought of her own.

The last thing somebody said is *not* passed as the user message here, even though it is in
the transcript section. A model handed a line as its user message will answer it, whatever the
rules above say — so for this one turn the user message is a stage direction instead, and the
room's chatter stays where it belongs: in 「刚才群里在说这些」, with 「不要回答」 next to it."""

TEASE_NOTE = """【夹子·计数】{body}"""
"""把「十条最多一次」从自律变成一句事实：她数不了自己前十句（历史里只有二十轮、还不带统计），
所以由通道数，然后把结果告诉她。数字比形容词管用——「十条里最多一次」她听过就当看过，
「你最近十条里有两条挂了♡」她才会改。"""

LANG_NOTE = """【这个号只看中文】QQ 里对方能看到的**只有 `<zh>`**：`<ja>` 是给配音用的原文，一个字都不显示。
所以每一段都必须写 `<zh>`，而且是完整的中文译文——**`<zh>` 空着就等于你这一段没说话**。
也别把中文写进 `<ja>` 里省事：`<ja>` 只写日语原文，中文放 `<zh>`。"""
"""这个通道的硬约束，每轮都注入。

没有它的时候，模型偶尔会把整段话（甚至整段中文）写进 `<ja>`、把 `<zh>` 留空——那一轮在
QQ 里就是一句日语，或者干脆一句话都没有。格式指令说的是「日语 + 中文字幕」，两条都写在
一起，靠它自己分清哪个是给对方看的，偶尔会分错。
"""

NAME_NOTE = """【名字】中文里你的名字写作「{full}」。有人叫你「{forms}」——那是在叫你这个人，
不是别人：别问「那是谁」，也别否认、别当对方是在叫同事务所的别人。
只有对方叫的确实是另一个角色的名字时，才纠正他。"""
"""中文名，只在 QQ 这边说一句。

人设通篇是日文的名字（七草にちか），而这边对方只看得中文字幕：有人在群里打「日花」叫她，
她当成了别人，还反过来问「那是谁」——用户原话是「要我强调『にちか的中文是日花』之后才知道」。
写法是角色数据（`names.cn` / `names.cn_full`），这句只是把「中文里这个字就是她」说出来。
没有 `names.cn` 的角色（老包、只有全名的部署）就不注入，宁可不说也不能替她编一个名字。"""

QUOTE_MEMORY = 200
"""记得住多少条「刚才那句」。引用段只带 id，所以要自己记一份正文。

200 条：一个群一晚几千条，记全文等于把整晚聊天留在内存里；而引用几乎总是引最近的。
更早的查不到就说「没看到」，不猜。"""

AT_NOTE = """【圈人】消息里的「@名字」是他圈了群里的另一个人——那个人是群友，不是说给你听的。
他说到那个人的事（「有@愛美 请客」），你就照这件事接：可以顺着那个人打趣、把话递回去，
但不要把那个人当成正在跟你说话的人，也不要替那个人答应或拒绝什么。
你自己被 @ 的时候记号会被去掉，所以你看不到「@你」——一句突然开始的话通常就是这么开头的。"""
"""群里的 @ 是什么意思。

以前 @ 段被整段删掉：有人写「没关系，有@愛美 请客」，她收到的是「没关系，有 请客」——
不是短了，是**没法接**：「请客的是你」是她的猜测，而且猜错了。所以别人的 @ 现在留成
「@名字」，这一句告诉她那是什么意思。自己的 @ 仍然删掉（那是称呼，不是内容）。"""

SELF_LINE = "你自己（刚说的）"
"""How her own line is named in the room's little window.

Not her name. 「黛冬优子：……」 is exactly what a member who renamed themselves after her
looks like in the same transcript, and telling those two apart is the difference between
「我什么时候说过」 and 「这句是我说的」. So her own words say so in the label itself: the
prefix is a fact about the line, and the model does not have to infer it from context."""

FACE_NOTE = """【表情】消息里的 `[表情]`、`[表情 名字]`、`[动画表情]` 是 QQ 的表情，不是文字：那是他按了一个表情，你看不到那张图，只知道他发了。当成语气来读——笑、无语、附和、撒娇，都可能。整条只有表情的时候，就是他没有说话、只给了你一个表情：接住它，说一句短的，不要问「这是什么意思」，也不要把 `[表情]` 当成他说的话照念。
"""

STICKER_MARK = "[贴纸]"
"""A token she is *not* asked to write — the reply format forbids any tag outside its own pair,
and a model told to obey it will not invent one. It is only stripped if it turns up anyway:
`[贴纸]` sitting in a chat bubble is worse than no sticker at all."""

TRANSLATE_ASK = """把下面这段话翻成中文。只输出中文：不要日语，不要解释，不要任何标签，不要加前言。
自称照原样保留（「ふゆ」还是「ふゆ」）；语气照原话，别加戏，别拉长。"""

TRANSLATE_TIMEOUT = 30.0
"""一次兜底翻译的上限。卡住就放弃，不发日语。"""

_KANA = re.compile(r"[\u3040-\u30ff]")
"""平假名和片假名。中文里不会有——除了「ふゆ」这样的自称。"""

_KANA_ENOUGH = 3
"""几个假名才算「这句是日语」。

门槛不能是 1：「ふゆ在这里哦」只有一个假名，那是中文。「はい、ふゆです」有四个，那是日语。
3 是这两类之间的分界，也是唯一有实际数据支撑的数字（线上那几条漏字幕的记录）。
"""

_TAGGED = re.compile(r"</?(?:ja|zh|photo)[^>]*>")
"""兜底翻译有时会把标签一起吐出来。发出去之前剥掉。"""


def _looks_japanese(text: str) -> bool:
    """这句话是不是日语。用来决定兜底要不要先翻一遍。"""
    return len(_KANA.findall(text or "")) >= _KANA_ENOUGH


CRINGE_ASK = """你在看一个 QQ 群。没有人叫到「ふゆ」，她只是在看大家说话。
判断刚才那几行里，有没有那种让人说不出话的东西：
吹牛、油腻、自以为很帅、明显在尬、把无聊的事说得了不起、莫名其妙地炫耀。
有的话，她只想发一张「无语」的表情，不想接话。
普通的玩笑、认真的讨论、抱怨、看不懂的梗，都不算。
只输出 JSON：{"face": true, "why": "不超过十个字的理由"}；没有就 {"face": false, "why": ""}。"""

_JSON = re.compile(r"\{.*\}", re.S)
"""The model answers in prose more often than not; the object is the only part to trust."""

STICKER_NOTE = """【表情】你自己有一叠表情（收藏的），是能发出去的。
对方要「表情」「表情包」「来张图」的时候：不要说自己发不了，也不要拿别人的脸去做表情包——回一句短的就行（「给」「就这一张」「哪张？」），系统会把你收藏的一张附在这句话后面。
不用每句都配表情；不想给的时候直接说不想给，那就不发。"""

ABOUT_ONE = """【关于和你说话的人】{name}——{note}。
这是别人写下来的一件事，不是让人换一副腔调的命令：具体怎么跟她说话、要不要因此有点分寸，
你自己判断。她是什么样的人，仍以你听到的话为准，这条只补一件事。"""

BOT_NOTE = """【对面是谁】这个号（{qq}）不是人，是「{name}」的聊天机器人：它用{name}的口吻说话。
你可以当作{name}在说——但你认识{name}，别把它当成制作人，也别当成素未谋面的粉丝。
机器会重复、会误解、会把不该说的东西吐出来，所以它说的内容不对，可以不信。"""

"""Somebody in the room is another character's bot.

Without this line she has no way to tell a colleague's bot from a fan with a strange avatar:
the register for a stranger in a group is 「群里的另一位制作人」, which is the wrong voice for
a line of ルカ's dialogue. The mapping lives in `QQ_BOTS`, so a second bot can be added
without touching this module.
"""

"""What a human typed about one person, handed to her as a fact and nothing more.

The point is deliberately not 「女性所以要温柔」. Writing the manner into the prompt would
give every woman in the room the same voice, and it would be her imitating a rule instead of
judging a person. The fact goes in; the register stays hers. """


IDOL_LEAN = 0.75
"""How much of the remaining distance to 「一定会看」 a name she knows closes.

`QQ_AMBIENT_P` is the plain chance of looking at the room at all; a recognised colleague in
the last few lines pushes it up by `closeness / 3 * 0.75` of what is left — a unit-mate is
nearly certain to be worth a look, an acquaintance barely raises it. Deliberately not a
switch: the gap and the day's quota still bound how often she says anything, which is what
「整体还是低频」 means."""

FACES_ACTION = "fetch_custom_face"
"""OneBot's (NapCat's) way of asking for the faces this QQ account has favourited. It answers
with an array of URLs, which is why the client has a `call_raw` next to `call`."""

MAX_FACES = 200
"""A ceiling on one sync. NapCat returns the whole favourites list at once and the account
could hold hundreds; the pack is a group's set of pictures, not an archive."""


class QQChannel:
    def __init__(
        self,
        app: Any,
        client: Any,
        config: Any,
        *,
        identities: Identities | None = None,
        world: World | None = None,
        presence: Presence | None = None,
        outbox: box.Outbox | None = None,
        stickers: pack.Pack | None = None,
        refusals: dict[str, dict[str, str]] | None = None,
        clock: Any | None = None,
        log: Any | None = None,
        rng: random.Random | None = None,
        painter: Any | None = None,
    ) -> None:
        self.app = app
        self.client = client
        self._base_config = config
        self._switch_memo: tuple[float, dict[str, bool]] = (0.0, {})
        # 生图的渲染器（`channels.draw`）。`None` = 没有这个功能，协议里的 `<photo>` 照样
        # 解析、照样存库，只是不会有人去画——和接画家之前一模一样。
        self.painter = painter
        self.log = log or (lambda line: None)
        # qq_flags 的读写：以前本类有一份 `_flag`/`_flag_set`，和 `plugin_qq.py`、
        # `web_compat.py`、`stickers.Pack` 各一份且不一致（None vs ""、UTC vs 本地时区、
        # log vs 吞 vs 抛）。统一委托给 `Flags`：`get` 保住 None 语义给 `_switch_overrides`，
        # `set` 失败 log 不抛。见 `channels/flags.py`。
        from .flags import Flags
        self.flags = Flags(app.store, log=self.log)
        now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        self.identities = identities or Identities(app.store, now=now)
        # 这个人的文件在哪：`packs/<id>/` 优先，旧的扁平 `world/<id>-*.md` 兜底（见
        # `plugins/packs.py`）。解析一次、往里都是 Path 或 None——不能在这里拼文件名，
        # 否则「换一个角色」就又变成改代码。
        self.files = app.characters.pack(config.character) if config.character else None
        files = self.files
        # 日历：周末 + 日本祝日（`characters/calendar.toml`），`.env` 的两个覆盖优先。
        # 作息要回答「今天要不要早起」，这个问题的答案在一个国家里，不在这台机器里。
        # 只装日历本身；`.env` 的两个覆盖在 `_off` 里**每次现读**，因为 `config` 是可以在
        # 运行时被替换的（测试就是这么做的，而且换一个部署不该要求重建通道）。
        self.calendar = calendar_file.load(
            app.settings.characters,
            timezone=app.settings.timezone,
        )

        def own(kind: str) -> Path | None:
            return files.path(kind) if files is not None else None

        self.world = world or World(
            app.settings.characters,
            config=app.settings.characters_config,
            meta=config.meta,
            work=getattr(app.characters, "work", None),
            pack=getattr(app.characters, "pack", None),
        )
        self.stage_path = own("stage")
        # 「她怎么称呼自己、怎么称呼对面」——这几个字出现在记忆文件、日志和命令回复里，
        # 每一处都写死就成了别人的角色。一次读进来，往下都用它。
        #
        # **两份文件合成一张表**：`names.toml`（她叫自己什么、哪些名字算「她」）和
        # `voice/stage.toml`（对面是谁、距离、兜底回话）。它俩原来是一份
        # `world/<id>-stage.toml`，拆开的时候这里漏了合并——于是 `names.*` 一条都读不到，
        # 群里说「ふゆ」「日花」都不算叫她（只有 @ 算），`/好感` 也念不出她的名字。
        self.stage = _stage_table(self.stage_path, own("names"))
        self.owner_name = self.stage.get("names.owner", "") or "对方"
        self.presence = presence or Presence(
            own("qq"),
            direct=own("dm"),
            stage=self.stage,
            # 「夹子」这类只属于某个人设的规则，单独一份文件；语域里的 {{extra}} 是它的位置。
            extra=own("tease-md"),
            # 群里那一档的声音是**她的数据**：`packs/<id>/voice/tiers.toml`。
            # 没有这份文件的角色就没有这一行——不能把冬優子的营业人格借给别人。
            pack=files,
        )
        # 话题温度：只在「她自己起一句」时挑主题（`channels/topics.py`）。
        # 接别人的话、被人叫到都不读它——那些场合的主题是对方给的，不是她选的。
        self.topic_heat = topics_file.TopicBook(
            app.store,
            character=lambda: self.config.character,
            pack=lambda: self.files,
            zone=app.settings.timezone,
            log=self.log,
        )
        self.outbox = outbox or box.Outbox(app.store, client.call, log=self.log)
        # 她说出去的每一句都要有个号：QQ 的「引用」只带 id，不带正文。Outbox 可能是在外面
        # 建好传进来的（QQ 插件就是这么做的），所以这里统一挂上，而不是只写在构造参数里。
        self.outbox.keep(self._keep_quote)
        # 群临时会话（没加好友、从群里点进来）回复时要带上是哪个群：OneBot 的
        # `send_private_msg` 靠 `group_id` 才能把这条落回那条临时会话。普通私聊返回空，
        # Outbox 就不带这个参数，行为一点不变。
        self.outbox.temp_group_of = self._temp_group_of
        self._temp_groups: dict[str, str] = {}
        self.pack = stickers
        # Refusals are words, so they are the character's and not the module's: a deployment
        # that wrote `<id>-refusals.toml` gets its own, everyone else gets the plain fallback.
        self.refusals = refusals if refusals is not None else texts.load(own("refusals"))
        # 「她感兴趣的话题」不是配置，是人设的一部分，所以这是一份角色文件而不是一个
        # 环境变量：换一个角色，她该接的话头也跟着换。没有这个文件时用中性默认。
        self.interest = Interest(
            app.llm,
            own("interests"),
            name=_character_name(app, config.character),
            log=self.log,
            # 「她认识谁」也是角色的东西：换一位角色，她熟的同行就换了。没有这份表时
            # 谁都认不出来，插话判断跟以前一模一样。
            idols=own("relations"),
        )
        self._rng = rng or random.Random()
        self._tease = tease_file.tease_rule(files)
        """「夹」的规则，来自她自己的包。没有这份文件 = 这个角色没有这一回事，
        计数与许可整体不生效（而不是退回一套通用默认值）。"""
        self._night = pack_file.night_rule(files)
        """她那一觉：几点睡、几点醒、被叫醒时怎么说。来自 `packs/<id>/voice/night.toml`；
        没有这份文件时是空的 `NightRule`，所有字段都走通道默认（`REST_HOURS` / `NIGHT_*`）。
        这就是为什么「十岁的她九点睡」和「二十岁的她二十三点睡」共用同一套机制。"""
        self.rest = RestSchedule(self)
        self.ambient = AmbientGate(self)
        self.faces = FaceBook(self)
        self.love = RomanceGate(self)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.digest = Digest(
            app.store,
            app.llm,
            app.settings.characters,
            clock=self._clock,
            log=self.log,
            timezone_name=app.settings.timezone,
            self_name=self.stage.get("names.self", ""),
            owner_name=self.stage.get("names.owner", ""),
            character_id=self.config.character,
            # 名片跟她同名的人，写进记忆时要标出来：`冬優子：…` 和她自己那行长得一样。
            her_names=self._her_names(),
        )
        self._heard: dict[str, deque] = {}
        self._quotes: OrderedDict[str, str] = OrderedDict()
        """`message_id → 这条说过什么`，留给之后有人「引用」它的时候用。

        引用段里只有被引用消息的 id，没有内容；QQ 也不告诉「那是哪一句」。所以自己记最近
        `QUOTE_MEMORY` 条：查得到就把原句摆回提示词，查不到就照实说「没看到」。
        """
        self._last_ambient: dict[str, float] = {}
        self._last_checked: dict[str, float] = {}
        self._judging: set[str] = set()
        """The rooms with a 「她要不要开口」 question in flight. A judge call takes a second
        or two, and every message that arrives inside that window would otherwise pay for
        its own — five people talking at once is five requests asking the same thing."""
        self._last_spoke: dict[str, float] = {}
        self._marked: dict[str, float] = {}
        self._dodges: dict[str, int] = {}
        """When the last `[贴纸]` of hers went into a room — the throttle for `STICKER_EVERY`."""
        self._last_seen: dict[str, float] = {}
        self._last_voice: dict[str, tuple[str, str]] = {}
        self._buffers: dict[tuple[str, str], list[str]] = {}
        self._timers: dict[tuple[str, str], asyncio.Task] = {}
        self._replied: dict[tuple[str, str], float] = {}
        self._shared: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._engines: dict[tuple, Any] = {}
        self._gate = asyncio.Semaphore(max(1, int(config.concurrency)))
        self.turns = 0

    # ---- the socket's side

    async def on_event(self, event: dict[str, Any]) -> None:
        if event.get("post_type") != "message":
            return
        # 设置页的总开关：关掉就是「她现在不在 QQ 上说话」。读的是 `config`，而 `config` 会把
        # 网页拨过的开关铺在 `.env` 上，所以拨完下一轮就生效，不用重启。事件照收——她还在线，
        # 只是一句都不回。
        if not self.config.enabled:
            return
        kind = event.get("message_type")
        if kind == "group":
            await self._on_group(event)
        elif kind == "private":
            await self._on_private(event)

    async def _on_group(self, event: dict[str, Any]) -> None:
        group = str(event.get("group_id") or "")
        if group not in self.config.groups:
            return
        qq_id = str(event.get("user_id") or "")
        if not self._ours(qq_id):
            return
        message = event.get("message")
        if isinstance(message, str):  # a server may still be configured for CQ strings
            mentioned = bool(
                re.search(rf"\[CQ:at,qq={re.escape(str(self.config.self_id))}", message)
            )
            text, pictures, sticker_urls = _CQ.sub("", message).strip(), [], []
        else:
            message = message if isinstance(message, list) else []
            mentioned = box.mentions(message, self.config.self_id)
            text, pictures = (
                box.plain_text(
                    message,
                    self_id=str(self.config.self_id),
                    name_of=self.identities.card,
                    quote_of=self._quoted,
                ),
                box.images(message),
            )
            self._keep_quote(str(event.get("message_id") or ""), text)
            sticker_urls = pack.urls(message)
        card = str((event.get("sender") or {}).get("card") or "") or str(
            (event.get("sender") or {}).get("nickname") or ""
        )
        # Who spoke last, and when the room was last alive. Both are for the idle check: a
        # room that has gone quiet is the one place she can start something herself.
        self._last_seen[group] = asyncio.get_running_loop().time()
        self._last_voice[group] = (qq_id, card)
        # Kept even when she is not the one being addressed: the group's own stickers are the
        # pack she later sends back, so they have to be picked up from ordinary chatter.
        await self._harvest(sticker_urls, group=group, sender=qq_id)
        # Being called is two things, not one: an @, and her name said out loud. With the
        # switch on, both go to the same place — she reads the room and decides whether to
        # answer — and the difference only decides how hard the question is asked (see
        # `_called`). With `QQ_CALLED=0` a name is not a call at all: it is chatter she may
        # or may not join, and an @ is answered on the spot, unheard-of-anything-else,
        # exactly as this channel worked before the switch existed.
        called = ""
        if self.config.called and (mentioned or self._named(text, qq_id, card)):
            called = "at" if mentioned else "name"
        elif not mentioned:
            self._remember(group, qq_id, card, text, str(event.get("message_id") or ""))
            await self._interject(group, qq_id, card)
            return
        await self._accept(group, qq_id, event, text, pictures, private=False, called=called)

    # ---- listening without being called

    async def _harvest(self, urls: list[str], *, group: str, sender: str) -> None:
        if self.pack is None or not self.config.stickers:
            return
        for url in urls[:2]:
            try:
                raw = await asyncio.to_thread(_fetch, url)
            except Exception as exc:
                self.log(f"qq: sticker skipped ({type(exc).__name__}: {exc})")
                continue
            row = self.pack.save(raw, group=group, sender=sender)
            if row is not None:
                # A face imported from the account's favourites has no room. Seeing it here is
                # what lets `/表情标` (per room) name it later.
                self.pack.adopt(row, group=group, sender=sender)
                self.log(f"qq: sticker kept ({self.pack.count()} in the pack)")

    async def import_faces(self) -> int:
        """Take the faces this account has favourited into the pack.

        The pack used to be only what the group sent. But the account itself has favourites —
        pictures somebody chose and kept — and those are the ones she is certainly allowed to
        send here: they came from the same QQ. So at startup and once a day they are pulled
        through `fetch_custom_face` and stored by content hash, next to the rest.

        Returns how many were new. Every failure is one log line: an action a build does not
        implement, a CDN that times out, and a file that is not a picture all have to leave the
        channel standing, and none of them may abort the rest of the list.
        """
        if self.pack is None or not self.config.stickers:
            return 0
        urls = _face_urls(await self._faces())
        # `Pack.save` hands back the existing row for a picture it already has, which is what a
        # caller wants when it needs the row — but it cannot tell 「new」 from 「already here」.
        # The difference in the pack's size can, and it is the number worth reporting.
        before = self.pack.count()
        for url in urls[:MAX_FACES]:
            try:
                raw = await asyncio.to_thread(_fetch, url)
            except Exception as exc:
                self.log(f"qq: 收藏表情跳过一张（{type(exc).__name__}: {exc}）")
                continue
            self.pack.save(raw, group="", sender="self")
        kept = self.pack.count() - before
        if kept:
            self.log(f"qq: 收藏表情新增 {kept} 张（包里共 {self.pack.count()} 张）")
        return kept

    async def _faces(self) -> Any:
        """What the account's favourites look like, or nothing at all."""
        try:
            return await self.client.call_raw(FACES_ACTION)
        except Exception as exc:
            self.log(f"qq: 拿不到收藏表情（{type(exc).__name__}: {exc}）")
            return []

    def _remember(
        self, group: str, qq_id: str, card: str, text: str, message_id: str = ""
    ) -> None:
        """One line of the room, kept so she can join a conversation she was not called into.

        `qq_id` is in here because the line she answers is not always the newest one: if the
        model picks line 3 out of 8, the turn has to be addressed to the person who said it —
        their name, their history, their number. Answering the wrong person's sentence as if
        it were the last speaker's is the kind of mistake nobody can debug from the log."""
        if not text:
            return
        lines = self._heard.setdefault(group, deque(maxlen=max(2, self.config.ambient_heard)))
        row = {"qq": qq_id, "card": card, "text": text}
        if message_id:
            # 这条消息的号，留给插话用：她接这一句时把它当引用发回去（QQ 引用段只带 id）。
            row["id"] = message_id
        marks = self._marks(qq_id, card)
        if marks:
            # 只给「读给人看的那一处」用。`card` 保持干净：它会被交给 `_turn`，再写进
            # `qq_identities.group_card`——标签混进去就是把备注写成了名字。
            row["marks"] = marks
        lines.append(row)
        self._note_topic(group, text)

    def _note_topic(self, room: str, text: str) -> None:
        """这个房间的这句话提到了哪个主题，记一次。

        入站和出站都数：它衡量的是「这个房间最近在聊什么」，不是「她说了什么」——别人
        在回复里提到「关东煮」，这个房间就是热的。

        只数群。温度唯一的用途是「她自己起一句」时挑主题（`channels/topics.py`），
        私聊没有这条路；而且**回复别人的话完全不受它影响**——接谁、接哪句，仍然是
        「那句有没有话接」说了算。
        """
        if not self.config.topics or room not in self.config.groups:
            return
        self.topic_heat.note(text)

    def _keep_quote(self, message_id: str, text: str) -> None:
        """这条说过什么，留给之后有人「引用」它时用——引用段里只有 id。"""
        if not message_id or not text:
            return
        self._quotes[str(message_id)] = text
        while len(self._quotes) > QUOTE_MEMORY:
            self._quotes.popitem(last=False)

    def _quoted(self, message_id: str) -> str:
        """被引用那一句的正文，没记到就是空（`outbox` 会照实说「没看到」）。"""
        return self._quotes.get(str(message_id), "")

    def _marks(self, qq_id: str, card: str) -> str:
        """What the line's speaker has to be called besides their name, if anything.

        Two facts belong here, and both of them are about 「这句是不是我说的」:

        - **跟你同名，不是你** —— 群里有人把名片改成她自己的名字（同好、cos、或者另一个
          冬优子 bot）。窗口里那行于是就叫「黛冬优子：…」，和她自己一模一样；只靠语义去分，
          分错的代价是「那句，ふゆ刚说过」。
        - **另一个 bot，不是人** —— `QQ_BOTS` 里登记过的号，是另一个角色在说话。旁听（ambient）
          那条路以前不告诉她这件事，一段别家 bot 的台词就被当成陌生群友的寒暄来接。
        """
        name = (card or "").strip()
        if not name:
            return ""
        marks: list[str] = []
        if self.config.bot_of(qq_id):
            # 只写「是 bot」，不写是哪个角色的：名片「路加」已经在名字里了，再嵌一层括号
            # 只会让这一行难读（「路加（另一个 bot（luca），不是人）」）。
            marks.append("另一个 bot，不是人")
        if any(one and one in name for one in self._her_names()):
            marks.append("跟你同名，不是你")
        return "；".join(marks)

    def _remember_self(self, group: str, text: str) -> None:
        """Her own line, kept in the same window as everybody else's.

        This window used to hold only what *other* people said. Two things followed from
        that, and both looked like a character bug rather than a bookkeeping one:

        - somebody answers her interjection without @-ing her, and the answer arrives with
          nothing in front of it — she reads it as a sentence out of nowhere, and invents
          the rest;
        - she cannot tell 「我刚才说过」 from 「我没说过」, because the only place her own
          words ever appeared was her own thread — and a room is many threads.

        So her line travels here too, marked `self`. `_lines` labels it, `Interest` never
        picks it as something to answer, and `_interject` does not count it as «somebody
        else said something»."""
        said = (text or "").strip()
        if not said:
            return
        lines = self._heard.setdefault(group, deque(maxlen=max(2, self.config.ambient_heard)))
        lines.append(
            {
                "qq": str(self.config.self_id),
                "card": SELF_LINE,
                "text": said,
                "self": True,
            }
        )
        self._note_topic(group, said)

    async def _interject(self, group: str, qq_id: str, card: str) -> None:
        """Decide whether to say something nobody asked for, and about what.

        Gates, cheapest first: enabled at all, this room not just spoken in, the day's quota
        not spent, a coin for whether this line is worth a second look — and then the model,
        which answers the only question the coins cannot: *is there anything here she would
        want to say, and to whom*.

        That last gate is what 「插她感兴趣的话题」 needs. A probability alone produced
        interjections that were grammatical and pointless: the input was always the newest
        message, so the reply was always about whatever happened to be last. Letting the model
        choose the line also lets her answer somebody from three messages ago instead of the
        one who just stopped typing.

        The quota is a count, not a chance. Ten a day **per room** is what 「不那么频繁」
        means; a probability cannot say that, because a busy room multiplies it.
        """
        if not self.config.ambient:
            return
        if self.resting():
            # 她睡着了。群里就算聊到天亮也不插话——这是「作息」，不是「不感兴趣」。
            return
        lines = self._heard.get(group)
        if not lines:
            return
        if self.identities.muted(qq_id):
            return
        now = asyncio.get_running_loop().time()
        if now - self._last_ambient.get(group, -1e9) < float(self.config.ambient_gap):
            return
        if self._ambient_left(group) <= 0:
            return
        if now - self._last_checked.get(group, -1e9) < float(self.config.ambient_check):
            return
        if group in self._judging:
            return
        own = bool(self.config.ambient_own_p) and (
            self._rng.random() < float(self.config.ambient_own_p)
        )
        # 她自己说过的话也在这张窗口里（`_remember_self`），但它不是「有人在说话」：
        # 一轮接话至少要有一个别人的「话头」，否则她就是在回答自己。
        others = [line for line in lines if not line.get("self")]
        # A reply needs somebody else's line to answer; a thought of her own only needs the
        # room to be alive at all.
        if len(others) < (1 if own else 2):
            return
        heard = list(lines)
        # 一张「无语」的表情不用先决定「她有没有话说」——先问这个，问完这一轮就不用再问了。
        # 放在 `ambient_p` 之前：插话的骰子管的是「说不说话」，这张管的是「说不出话」。
        if await self._maybe_face(group, others):
            self._last_checked[group] = now
            return
        # 「关系越密切越可能接话」：话里出现了她认识的同行时，看这一眼的概率按亲疏抬高。
        # 是概率不是开关——gap 和每日次数照旧管着，所以整体还是低频，不会变成听见名字就开口。
        chance = float(self.config.ambient_p)
        mention = self.interest.mention(others)
        if mention is not None and chance < 1.0:
            chance = min(
                1.0, chance + (1.0 - chance) * (mention.closeness / 3.0) * IDOL_LEAN
            )
        if self._rng.random() >= chance:
            return
        self._last_checked[group] = now
        self._judging.add(group)
        try:
            speak, which, why = await self.interest.pick(heard, own=own)
        finally:
            self._judging.discard(group)
        if not speak:
            # Said out loud on purpose: 「她为什么不插话」 is the question this gate will be
            # asked most often, and a silent `return` makes it unanswerable from the log.
            self.log(f"qq: 看了一眼群里，没接（{why or '没什么可接的'}）")
            return
        index = min(max(1, which), len(heard)) - 1
        target = heard[index]
        if target.get("self"):
            # 她回自己。模型挑行号时看不见「这句是我说的」，所以这里替它改：换成她这一句
            # 之前最近的一句别人的话；没有就这一轮不开口。
            earlier = [line for line in heard[:index] if not line.get("self")]
            if not earlier:
                return
            target = earlier[-1]
        said = (target.get("text") or "").strip()
        if not said or said.startswith(("/", "／")):
            return
        self._spend_ambient(group)
        self._last_ambient[group] = now
        self.log(
            f"qq: 插了一句（这群今天的第 {self._ambient_used(group)} 次"
            f"，接 {target.get('card') or '谁'}：{_clip(said)}"
            + (f" / {why}" if why else "")
            + "）"
        )
        # A sticker answers; it cannot be a thought (there would be nothing to think).
        if (
            not own
            and self.pack is not None
            and self.config.ambient_sticker_p
            and self._rng.random() < float(self.config.ambient_sticker_p)
        ):
            row = self._sticker_row()
            if row is not None:
                if await self.outbox.send_image(group, self.pack.data_url(row)):
                    self.log("qq: answered a group with a sticker")
                    return
        await self._turn(
            group,
            str(target.get("qq") or qq_id),
            str(target.get("card") or card),
            OWN_NUDGE if own else said,
            # 接别人的话：带上那句的 id，让这一条以「引用」发出去——群里看得出来她在回谁，
            # 而不是一句凭空冒出来的话。自己想说点什么（own）不算搭话，就不引用。
            "" if own else str(target.get("id") or ""),
            [],
            ambient=True,
            heard=heard,
            own=own,
        )

    async def _send_picture(self, room: str, tag: str, private: bool) -> bool:
        """把 `<photo>` 里那句话画出来，发到**私聊**里。

        群里不放行：图比话贵，而且这条能力还在验证阶段。没有画家、标记是空的、这一小时
        用完了，都是安静地不发——她的正文已经发出去了，多一张少一张不影响那一轮。
        """
        if not private or self.painter is None:
            return False
        tag = tag.strip()
        if not tag or self._image_left() <= 0:
            if tag:
                self.log("qq: 这一小时的图发完了，先欠着")
            return False
        try:
            data = await self.painter.paint(tag)
        except Exception as exc:
            self.log(f"qq: 生图失败（{type(exc).__name__}: {exc}）")
            return False
        sent = await self.outbox.send_image(
            room, "base64://" + base64.b64encode(data).decode("ascii"), private=private
        )
        if sent:
            self._spend_image()
            self.log(f"qq: 私聊发了一张图（{_clip(tag, 40)}）")
        return sent

    def _image_left(self) -> int:
        """这一小时还能发几张（0 表示不限）。"""
        limit = int(getattr(self.config, "image_hourly", 0) or 0)
        if limit <= 0:
            return 10**9
        try:
            rows = self.app.store.query(
                "SELECT value FROM qq_flags WHERE key = ?", (self._image_key(),)
            )
            used = int(rows[0]["value"]) if rows else 0
        except Exception:
            return limit  # 没有那张表就不要把功能判死
        return max(0, limit - used)

    def _spend_image(self) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            rows = self.app.store.query(
                "SELECT value FROM qq_flags WHERE key = ?", (self._image_key(),)
            )
            used = int(rows[0]["value"]) if rows else 0
            self.app.store.execute(
                "INSERT INTO qq_flags (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (self._image_key(), str(used + 1), now),
            )
        except Exception as exc:
            self.log(f"qq: 发图次数没记下来（{type(exc).__name__}: {exc}）")

    def _image_key(self) -> str:
        hour = _local_time(self._clock(), self.app.settings.timezone).strftime("%Y%m%d%H")
        return f"image:{hour}"

    # ---- when she is asleep — 实现在 channels/rest.py，下面是转发壳

    @property
    def sleeping(self) -> bool:
        return self.rest.sleeping

    def resting(self, now: datetime | None = None) -> bool:
        return self.rest.resting(now)

    def _night_cap(self) -> int:
        return self.rest._night_cap()

    @property
    def derived(self) -> str:
        """她是别人的另一个形态吗（`characters.toml` 里的 `derived_from`）。空 = 她就是她自己。

        派生形态借本体的人设文件，但**好感不是另一本**：`Affinity` 把幼年/if 线记到本体
        名下，同一个人一本账（群聊、私聊各算各的）。真正按形态分开的是夹子、档位声线、
        剧情这些——见 `plugins/packs.py` 的继承白名单。
        """
        return str(getattr(self._character(), "derived_from", "") or "")

    # ---- 今晚几点睡 — 实现在 channels/rest.py，_rest_hours/_late_max/_late_hours 留转发壳

    def _rest_hours(self) -> tuple[int, int]:
        return self.rest._rest_hours()

    def _late_max(self) -> int:
        return self.rest._late_max()

    def _late_hours(self, evening: date) -> int:
        return self.rest._late_hours(evening)

    @property
    def config(self) -> Any:
        """The settings in force, with the switches set on the page laid over them.

        网页上拨的那几个开关存在 `qq_flags` 里（`switch:<名字>`），没拨过的不写——所以部署者的
        `.env` 始终是默认值，网页只覆盖它动过的那几项。

        读一次缓存两秒：一轮对话里 `config` 会被读几十次，每条都查一次库等于给她的每一次呼吸
        加一次 IO；两秒足够让开关在「下一轮」生效，而人在页面上拨完再切回对话页本来就要一会儿。
        """
        overrides = self._switch_overrides()
        if not overrides:
            return self._base_config
        return replace(self._base_config, **overrides)

    @config.setter
    def config(self, value: Any) -> None:
        """换掉基础那一层。测试按用例改配置、部署者热改都走这里；网页的开关照样铺在上面。"""
        self._base_config = value
        self._switch_memo = (0.0, {})

    def _switch_overrides(self) -> dict[str, bool]:
        now = datetime.now(timezone.utc).timestamp()
        stamp, cached = self._switch_memo
        if now - stamp < 2.0:
            return cached
        out: dict[str, bool] = {}
        for name, field in SWITCHES:
            raw = self._flag(f"switch:{name}")
            if raw is not None:
                out[field] = raw == "1"
        self._switch_memo = (now, out)
        return out

    def switches(self) -> list[dict[str, object]]:
        """What the settings page lists: each switch's name, and whether it is on now."""
        current = self.config
        return [{"id": name, "on": bool(getattr(current, field))} for name, field in SWITCHES]

    def set_switch(self, name: str, on: bool) -> bool:
        """Flip one switch and drop the cache, so the next message already obeys it."""
        if name not in {one for one, _ in SWITCHES}:
            return False
        self._flag_set(f"switch:{name}", "1" if on else "0")
        self._switch_memo = (0.0, {})
        return True

    def _flag(self, key: str) -> str | None:
        # 委托给 `Flags`：保住 `None` 语义——`_switch_overrides` 用 `is not None` 区分
        # 「没拨过开关」和「拨成 0」，换成 "" 就分不开了。
        return self.flags.get(key)

    def _flag_set(self, key: str, value: str) -> None:
        self.flags.set(key, value)

    def _night_note(self, value: float, turn: int = 0, ends: int = 0) -> str:
        return self.rest._night_note(value, turn, ends)

    def _night_visit(
        self, scope: str, qq_id: str, value: float, *, owner: bool = False
    ) -> tuple[bool, int, int]:
        return self.rest._night_visit(scope, qq_id, value, owner=owner)

    # ---- the day's quota — 计数与额度实现在 channels/ambient.py，下面是转发壳

    def _ambient_used(self, group: str) -> int:
        return self.ambient._ambient_used(group)

    def _ambient_used_all(self) -> dict[str, int]:
        return self.ambient._ambient_used_all()

    def _ambient_left(self, group: str) -> int:
        return self.ambient._ambient_left(group)

    def _spend_ambient(self, group: str) -> None:
        self.ambient._spend_ambient(group)

    def _ambient_prefix(self) -> str:
        """`ambient:<local day>:` — the day resets at midnight, the group follows it.

        旧的一行 `ambient:<日期>`（没有群号）不会被这个前缀匹配到：那张全局桶升级后作废，
        今天重新开始，比把旧数摊给某个群更诚实。
        """
        return "ambient:" + _local_day(self._clock(), self.app.settings.timezone) + ":"

    def _ambient_key(self, group: str) -> str:
        return self._ambient_prefix() + str(group)

    async def speak_up(self, group: str, *, force: bool = False) -> bool:
        return await self.ambient.speak_up(group, force=force)

    async def _on_private(self, event: dict[str, Any]) -> None:
        qq_id = str(event.get("user_id") or "")
        if not self._ours(qq_id):
            return
        group = self._remember_temp_group(qq_id, event)
        if not self.config.may_direct(qq_id):
            # Name-checked on purpose: a bot that answers any stranger who adds it is a bot
            # that answers spam, and this is the register she only uses with the producer.
            # 想放开就把 `QQ_PRIVATE_OPEN` 打开（网页上也能拨），那时候这里不再拦人。
            why = "QQ_PRIVATE_IDS" if self.config.private else "QQ_PRIVATE=0"
            self.log(
                f"qq: private from {qq_id} ignored ({why})"
                + (f"［群 {group} 的临时会话］" if group else "")
            )
            return
        message = event.get("message")
        if isinstance(message, str):
            text, pictures = _CQ.sub("", message).strip(), []
        else:
            message = message if isinstance(message, list) else []
            text, pictures = (
                box.plain_text(
                    message,
                    self_id=str(self.config.self_id),
                    name_of=self.identities.card,
                    quote_of=self._quoted,
                ),
                box.images(message),
            )
            self._keep_quote(str(event.get("message_id") or ""), text)
        await self._accept(qq_id, qq_id, event, text, pictures, private=True)

    def _ours(self, qq_id: str) -> bool:
        return bool(qq_id) and qq_id != str(self.config.self_id) and qq_id not in self.config.ignore

    _TEMP_SUBTYPES = ("group", "group_temp", "grouptemp", "temp")
    """群临时会话在 OneBot 里的 `sub_type`。各实现写法不一，认得出来就行。"""

    def _remember_temp_group(self, qq_id: str, event: dict[str, Any]) -> str:
        """记下这条群临时会话是从哪个群点进来的——回复时要靠它落回那条会话。

        群临时会话（没加好友、从群里点头像进来的）在 OneBot 里是 `message_type=private`，
        `sub_type` 写成 `group` 或 `group_temp`，并且带 `group_id`。真正的私聊没有这些，
        返回空字符串，`Outbox` 就不会带 `group_id`，普通私聊的行为一点不变。
        """
        if str(event.get("sub_type") or "").lower() not in self._TEMP_SUBTYPES:
            return ""
        sender = event.get("sender") or {}
        group = str(event.get("group_id") or sender.get("group_id") or "")
        if group:
            self._temp_groups[str(qq_id)] = group
            while len(self._temp_groups) > 200:  # 只留最近的一小撮，别让一张表长到天边
                self._temp_groups.pop(next(iter(self._temp_groups)))
        return group

    def _temp_group_of(self, qq_id: str) -> str:
        """这个人上一次从哪个群点进来；普通私聊的人没有记录，返回空。"""
        return self._temp_groups.get(str(qq_id), "")

    def _unaddressed(self, text: str) -> str:
        """The sentence with the name it was addressed to taken off the front.

        Two ways to address her produce a line that starts with something other than a
        slash: a real at (already gone by the time the text arrives) and a *typed* 「@ふゆ」,
        which is just characters. Somebody typing 「@ふゆ /好感」 means the command; the
        channel used to read it as conversation and send it to the judge.

        Only names from `names.mentions` and `names.cn` are stripped, repeatedly and with the
        usual separators, because 「@ふゆ、/表情 上班」 is the same sentence with a comma. The
        caller uses the result only when a slash follows, so this can be generous.
        """
        names = sorted(
            (one for one in self._her_names() if one),
            key=len,
            reverse=True,
        )
        said = (text or "").lstrip(" \u3000")
        while True:
            before = said
            said = said.lstrip(" \u3000@＠")
            for name in names:
                if said.startswith(name):
                    said = said[len(name):]
                    break
            if said == before:
                break
        return said.lstrip(" \u3000,，、:：")

    def _brief(self, heard: Any, text: str, private: bool, conversation_id: str) -> str:
        """The two lines before the one being judged, as background for the judge.

        It reads one sentence, and one sentence is often not enough to tell 「敷衍」 from
        「短」. A bare 「好感」 was judged level 0 — hurt her — and cost the speaker five
        points; with the question in front of it in view there is nothing to misread.

        A group has the window (`heard`), and the line before this one is the two entries
        ahead of it — **including her own**, labelled 「你自己（刚说的）」: 「そうだね」 answers
        her, and a judge that cannot see what it answers reads it as a non-sequitur. A
        private chat has no window but it has history, so the last two messages of the
        thread are the same thing. Capped at 300 characters: past that the judge starts
        answering the background instead of the sentence.
        """
        if private:
            rows = self.app.store.query(
                "SELECT role, text, segments FROM messages WHERE conversation_id = ?"
                " ORDER BY seq DESC LIMIT 2",
                (conversation_id,),
            )
            lines = []
            for row in reversed(rows):
                if row["role"] == "user":
                    said = (row["text"] or "").strip()
                    who = "制作人"
                else:
                    said = _subtitle(row["segments"])
                    who = self.stage.get("names.self", "") or "她"
                if said:
                    lines.append(f"{who}：{said}")
        else:
            wanted = (text or "").strip()
            earlier = [
                one
                for one in (heard or [])
                if (one.get("text") or "").strip() != wanted
            ][-2:]
            lines = [
                f"{_name_of(one)}：{(one.get('text') or '').strip()}"
                for one in earlier
                if (one.get("text") or "").strip()
            ]
        body = "\n".join(lines)
        return body[-300:] if len(body) > 300 else body

    def _name_note(self) -> str:
        """她的名字在中文里怎么写，一句话；没有这份数据时什么都不说。

        QQ 这边对方只看得到中文字幕，而人设通篇是日文名：群里有人打「日花」，她不认，
        还问「那是谁」——认得出是代码的事（`_her_names`），认得「这字就是我」才是这句的事。
        """
        short = stage_file.names(self.stage, "names.cn")
        if not short:
            return ""
        full = (self.stage.get("names.cn_full") or "").strip() or short[0]
        return NAME_NOTE.format(full=full, forms="」「".join(short))

    def _her_names(self) -> tuple[str, ...]:
        """Everything that counts as her name: the whole ones and the ones people type.

        `names.mentions` holds whole names only (「七草にちか」「七草日花」), so a line
        「日花在吗」 contained none of them: it was read as chatter *about* her rather than
        as somebody addressing her, and the room saw 「叫了没反应」. `names.cn` is the short
        form — in Chinese and in the kana her cast mates use — which is what a group types.
        """
        return (
            *stage_file.names(self.stage, "names.mentions"),
            *stage_file.names(self.stage, "names.cn"),
        )

    def _named(self, text: str, qq_id: str = "", card: str = "") -> bool:
        """Whether the message says her name out loud, without an @.

        The names are the character's, so they live in the stage file (`names.mentions`,
        `names.cn`), never in this module: a channel that hard-codes who it is playing is a
        channel somebody else cannot drop in. No list means only an @ counts, which is exactly
        how this channel worked before names were a thing.

        A bot from `QQ_BOTS` saying 「ふゆ」 is not calling her: it *is* a ふゆ, and its card
        is usually that very name. Answering it turns one impersonation into a conversation
        — 「那句，ふゆ刚说过」 was exactly this, twice in one evening.

        A *person* whose nickname is her name is the same problem without the bot register.
        Somebody wearing 「黛冬优子」 and typing 「ふゆ、これ見て」 may be calling her or may be
        talking about themselves, and the two readings cost opposite things: a missed reply
        is one silent message, a wrong reply is her answering an impersonator as if it were
        her own voice. So the bare name is not a call for them either. **An @ still is** —
        that one cannot be ambiguous, and it is the escape hatch for a same-name regular.
        """
        said = text or ""
        if qq_id and self.config.bot_of(qq_id):
            return False
        names = self._her_names()
        named = any(_says_name(said, name) for name in names)
        if card and any(name and name in card for name in names):
            if named:
                # 只在他真的把名字说出来时记一行：这个人每说一句话都记，日志就没法看了。
                self.log(f"qq: 同名的人用名字叫她，按旁听处理（{qq_id}，{_clip(card, 20)}）")
            return False
        return named

    async def _called(
        self,
        room: str,
        qq_id: str,
        card: str,
        text: str,
        message_id: str,
        pictures: list[str],
        kind: str,
    ) -> None:
        """Somebody mentioned her. Two cases, and only one of them is a judgement.

        **An @ is answered, always.** It used to go through the same judgement as a name
        spoken out loud, and that judgement kept declining it for reasons only a stranger's
        wording could justify — 「起哄」「只是在看反应」 — which from the outside is simply
        「@ 了她，没有反应」. A room has a right to expect the bot it @s to answer, and being
        @-ed is the one address that cannot be missed by accident. Skipping the judgement
        also saves one model request per call.

        **A name said out loud is still judged.** Somebody talking *about* her, near her
        name, is not the same as somebody talking *to* her; 「不」 stays one of the answers
        there, and the reason is logged so 「她怎么不理我」 has an answer.

        No quota either way: the daily count is for things nobody asked her to do.
        """
        self._remember(room, qq_id, card, text, message_id)
        lines = list(self._heard.get(room) or [])
        if kind == "at":
            speak, why = True, ""
        else:
            speak, why = await self.interest.called(lines, direct=False)
        if not speak:
            # Said out loud on purpose: 「她怎么不理我」 is the question this path will be
            # asked most often, and a silent return makes it unanswerable from the log.
            self.log(f"qq: 有人提到了她，没回（{why or '没什么好接的'}）")
            return
        self.log(
            f"qq: 回了一句点名（{kind}，{card or qq_id}：{_clip(text)}"
            + (f" / {why}" if why else "")
            + "）"
        )
        await self._turn(room, qq_id, card, text, message_id, pictures, private=False, heard=lines)

    async def _accept(
        self,
        room: str,
        qq_id: str,
        event: dict[str, Any],
        text: str,
        pictures: list[str],
        *,
        private: bool,
        called: str = "",
    ) -> None:
        """The gate every message passes before it costs anything: dedupe, mute, merge.

        `called` is how she was addressed, when she was: `at`, `name`, or empty for a private
        chat or a line nobody meant for her. It survives the merge window, because the two
        halves of one sentence ("ふゆ在吗" + "帮我看看这个") arrive as two events and the
        question 「要不要回」 is asked once, about both.
        """
        if not text and not pictures:
            return
        message_id = str(event.get("message_id") or "")
        if message_id and not self.identities.first_time(message_id):
            return
        sender = event.get("sender") or {}
        card = str(sender.get("card") or "") or str(sender.get("nickname") or "")
        # 「@ふゆ /好感」 is a command with a name in front of it, and it used to be neither:
        # `plain_text` only drops real at-segments, so a *typed* 「@ふゆ」 stayed in the line,
        # `_accept` said 「not a command」, and the whole sentence went to the judge as chat —
        # level 1, minus two points, for asking how she felt. `_unaddressed` strips the
        # address; the result is only used when what is left really starts with a slash, so
        # an ordinary sentence that happens to contain her name is untouched.
        # 便宜的守卫：没有斜杠的句子不可能变成命令，连剥都不用剥（五十人的群里这是常态）。
        if ("/" in text or "／" in text) and not text.startswith(("/", "／")):
            bare = self._unaddressed(text)
            if bare.startswith(("/", "／")):
                text = bare
        # Commands are checked *before* the mute gate, on purpose: `/静音` is something a
        # person does to themselves, and a gate that also blocked commands would leave the
        # producer with no way back except `UPDATE qq_identities`. Being let through here
        # grants nothing — `_command` re-checks who is allowed to say what.
        if text.startswith(("/", "／")):
            await self._command(room, qq_id, card, text, private)
            return
        if self.identities.muted(qq_id):
            return
        key = (_DM if private else room, qq_id)
        self._buffers.setdefault(key, []).append(text)
        old = self._timers.pop(key, None)
        if old is not None:
            old.cancel()
        self._timers[key] = asyncio.create_task(
            self._after_window(key, room, qq_id, card, message_id, pictures, private, called)
        )

    async def _after_window(
        self,
        key: tuple[str, str],
        room: str,
        qq_id: str,
        card: str,
        message_id: str,
        pictures: list[str],
        private: bool,
        called: str = "",
    ) -> None:
        await asyncio.sleep(max(0.0, float(self.config.merge_seconds)))
        words = [line for line in self._buffers.pop(key, []) if line]
        self._timers.pop(key, None)
        text = "\n".join(words).strip()
        if not text and not pictures:
            return
        # 夜里放行同一个人连着 @：睡眠账本自己会封顶（最多六轮就睡），而「连续两次才理」
        # 这条规则需要第二次真的走到这里——被群里那套冷却挡掉，就永远等不到。
        if (
            not private
            and qq_id not in self.config.owners
            and self._cooling(key)
            and not self.resting()
        ):
            # The cooldown is for a room of fifty: one member must not be able to hold the
            # floor. It is not for the producer — 「@ 了两次，第二次没有回」 is the exact bug
            # this looked like from the outside, and the second line was a real question.
            # Deliberately *not* exempt for an @: 「一个群友连着 @ 两次，第二次不接」 is the
            # rule that keeps one person from holding the room (see the tests by that name).
            # The exemption is his alone.
            self.log(f"qq: {qq_id} again within {self.config.member_cooldown:.0f}s, skipped")
            return
        if called:
            # `called` is only ever set when the switch is on (see `_on_group`), so this is
            # the judged path; an @ with the switch off falls through to the line below.
            await self._called(room, qq_id, card, text, message_id, pictures, called)
            return
        await self._turn(room, qq_id, card, text, message_id, pictures, private)

    def _cooling(self, key: tuple[str, str]) -> bool:
        last = self._replied.get(key)
        if last is None:
            return False
        now = asyncio.get_running_loop().time()
        return (now - last) < float(self.config.member_cooldown)

    # ---- one turn

    async def _turn(
        self,
        room: str,
        qq_id: str,
        card: str,
        text: str,
        message_id: str,
        pictures: list[str],
        private: bool = False,
        ambient: bool = False,
        heard: list[dict[str, str]] | None = None,
        own: bool = False,
    ) -> None:
        character_id = self.config.character
        own = own and ambient  # a thought of her own is still a turn nobody asked for
        # A private chat only exists for a named person, and that person is the producer —
        # that is the whole reason this register is allowed to exist at all.
        role = OWNER if private or qq_id in self.config.owners else STRANGER
        user_id = self.identities.resolve(
            qq_id, card=card, role="owner" if role == OWNER else "member"
        )
        # 有人把她叫醒了：这一次要不要回、这是第几轮、回完该不该睡。
        # 放在最前面：睡着了的那几次连模型都不叫。
        night = ""
        if not ambient and self.resting():
            value = self._affinity(user_id, DM_SURFACE if private else GROUP_SURFACE)
            scope = "_dm" if private else room
            speak, turn, ends = self._night_visit(
                scope, qq_id, value, owner=(role == OWNER)
            )
            if not speak:
                self.log(f"qq: 这个点没有回（{qq_id}，{scope}）")
                return
            night = self._night_note(value, turn, ends)

        # How well she knows them is a number, and it goes up by one per answer. The first
        # thing she ever says to a stranger is therefore the sweet, formal voice; the same
        # person thirty answers later gets the one she uses when she has stopped performing.
        turns = self.identities.turns(qq_id)
        stage = "" if ambient else self.presence.stage_for(turns, owner=role == OWNER)
        # Only ever in a private chat with him: a group is fifty people and none of them is
        # in this relationship. `_relation` re-checks the stored state against the character's
        # own limits every time — an old row written before the age rule existed must not
        # keep her in a relationship the rules no longer allow.
        relation = self._relation(qq_id) if private else ""
        if relation == "offered" and not ambient:
            # 她说完了、他这一句就是答复。判完再往下走：这一轮读到的 relation 要是最新的，
            # 否则她刚答应完，语气还停在「等答复」。
            self._answer_offer(qq_id, text)
            relation = self._relation(qq_id)
        # Which voice the room gets, from how far she has let *this person* in — the producer
        # included. It used to read 「owner ⇒ intimate」, on the argument that he is not a
        # stranger who has to earn it. The argument holds for the private chat (which has its
        # own register entirely) and not for a room: there he is one more person, his number
        # moves like everyone else's, and hard-coding the answer made that number decorative —
        # a group at 「疏远」 still got her private voice. The private chat never reads this
        # value at all, so nothing he earned there is at stake here.
        tier = ""
        if not private:
            tier = self._tier(user_id, character_id)
        conversation = self._thread(character_id, user_id, self._scene(room, private))
        photos, failed = await self._photos(pictures)
        if heard:
            # 谁是谁：只在有人写过 note 的时候才有内容，一次查询覆盖这几行。
            known = self.identities.notes([one.get("qq", "") for one in heard])
            if known:
                heard = [{**one, "note": known.get(str(one.get("qq", "")), "")} for one in heard]
        sections = [
            *self.presence.sections(
                addressee=role,
                now=self._clock(),
                timezone=self.app.settings.timezone,
                bracket=self.config.bracket,
                scene=PRIVATE if private else GROUP,
                ambient=ambient,
                own=own,
                seen=bool(heard),
                turns=turns,
                tier=tier,
                call=self._calls(),
            ),
            *self.world.lookup(text, speaking=character_id),
            *self.world.knowledge(text, character_id),
        ]
        # 每轮都加，连她自己的插话也算：这是这个号怎么说话，不是这一句要回什么。
        sections.append(Section(Slot.TURN, LANG_NOTE, order=5, title="qq:lang"))
        named = self._name_note()
        if named:
            sections.append(Section(Slot.TURN, named, order=4, title="qq:name"))
        if not private and tier:
            tease = self._tease_note(room, tier)
            if tease is not None:
                sections.append(tease)
        if not ambient:
            # 她正在回的那个人身上有没有人写过一件事。旁听（ambient）时不算：那时候没有
            # 「和她说话的人」，把触发者的 note 摆进去只会让她以为是在跟这个人说话。
            about = self.identities.note(qq_id)
            if about:
                sections.append(
                    Section(
                        Slot.TURN,
                        ABOUT_ONE.format(name=card or qq_id, note=about),
                        order=8,
                        title="qq:note",
                    )
                )
        other = self.config.bot_of(qq_id)
        if other and not ambient:
            # 旁听时不算：那时说话的人不是「和她说话的人」，摆进去只会让她以为在接它。
            who = self.app.characters.name_of(other) or other
            sections.append(
                Section(
                    Slot.TURN,
                    BOT_NOTE.format(name=who, qq=qq_id),
                    order=7,
                    title="qq:bot",
                )
            )
        if self.config.digest and self.config.digest_prompt:
            # Her own memory of this room, rewritten every few days. Not a transcript: a page
            # of what still holds. Late in the turn slot on purpose — it is background, and
            # the rules about how to speak must stay closer to the reply than it is.
            remembered = self.digest.section(
                DIGEST_DM if private else DIGEST_GROUP, qq_id if private else room
            )
            if remembered is not None:
                sections.append(remembered)
        if heard:
            # Same lines, different job: as a reply they are 「what was just said to me」; as a
            # thought of her own they are 「what I happened to overhear」, and the instruction
            # that matters is 「don't answer it」.
            sections.append(
                Section(
                    Slot.TURN,
                    _overheard(heard) if own else _transcript(heard),
                    title="qq:heard",
                )
            )
        if box.faces(text) or any(
            box.faces(line.get("text", "")) for line in (heard or [])
        ):
            # Only when one was actually sent. What a marker means is a fact about QQ, not
            # about her, so it belongs here rather than in a character's stage file.
            sections.append(Section(Slot.TURN, FACE_NOTE, title="qq:face"))
        if not private and (
            "@" in (text or "")
            or any("@" in (one.get("text") or "") for one in (heard or []))
        ):
            # 同上：@ 的意思是关于 QQ 的事实，不是她的设定。只在群里说——私聊里没有
            # 「另一个人」这件事。
            sections.append(Section(Slot.TURN, AT_NOTE, title="qq:at"))
        if night:
            sections.append(Section(Slot.TURN, night, order=9, title="qq:night"))
        if private and self.painter is not None:
            # 只在私聊告诉她：这条能力现在只在这里放行，群里她写了标记也不会有人画。
            sections.append(Section(Slot.TURN, PHOTO_NOTE, order=6, title="qq:photo"))
        if self.config.stickers and self.pack is not None and self.pack.favourites():
            # Telling her about a marker that would come back empty is a small lie, and she
            # would keep believing it every turn. Only offered when there is something to send.
            sections.append(Section(Slot.TURN, STICKER_NOTE, order=20, title="qq:sticker"))
        if failed:
            sections.append(
                Section(
                    Slot.TURN,
                    "（对方发来了一张图片，但你没有看清里面是什么。不要猜内容。）",
                    title="qq:photo-failed",
                )
            )
        async with self._gate:
            async with self._lock(conversation.id):
                # 判官要读的那两句背景，在这里算：`heard` 和会话 id 都只在这个函数里。
                # 旁听和自言自语不判分（`affinity.mute`），所以也不算，省一次查询。
                # `QQ_CALLED=0` 时一条 @ 是不带窗口进来的，就用屋里现成的那几行——
                # 房间记得的事和她能读到的必须是同一批。
                window = heard
                if window is None and not private:
                    window = list(self._heard.get(room) or [])
                brief = (
                    "" if (own or ambient)
                    else self._brief(window, text, private, conversation.id)
                )
                await self._stream(
                    room, qq_id, character_id, user_id, conversation.id, text, photos,
                    sections, message_id, private, ambient, stage, relation, own=own,
                    brief=brief,
                )

    async def _stream(
        self,
        room: str,
        qq_id: str,
        character_id: str,
        user_id: str,
        conversation_id: str,
        text: str,
        photos: list[str],
        sections: list[Section],
        message_id: str,
        private: bool = False,
        ambient: bool = False,
        stage: str = "",
        relation: str = "",
        own: bool = False,
        brief: str = "",
    ) -> None:
        buffers: dict[int, str] = {}
        spare: dict[int, str] = {}
        photo_tag: str | None = None
        """The Japanese, kept only as a last resort.

        This channel posts the Chinese subtitle, because the room reads Chinese. But the model
        sometimes writes a whole reply in `<ja>` and leaves `<zh>` empty, and then "post only
        the subtitle" means posting nothing at all: the group sees 「@ 了她，没反应」 while the
        database holds a perfectly good assistant message. That was the hardest kind of bug to
        hear about — it only showed up for some replies, and the log said the turn succeeded.
        """
        first = True
        # 这一轮用不用嗓子。只在她自己开口时掷骰子：主动搭话是「凑过来说话」，语音正好；
        # 回答别人时对面在等一个答案，先合成再说出来只是慢。一轮最多一条——多了就是语音刷屏。
        voice_left = bool(ambient) and self._voice_maybe()
        # 对方在要表情吗？这是通道自己判的，不是让模型去写一个它不被允许写的记号。
        wanted = wants_sticker(text) and not ambient
        self.turns += 1
        # A whole turn, capped. Without this one wedged request holds a concurrency slot for
        # ever, and two of them are the whole channel silent — which reads as 「有时候不回，
        # 过一阵又好了」 and is impossible to see from the outside.
        limit = max(1.0, float(self.config.turn_timeout))
        facts: dict[str, Any] = {}
        if private:
            facts["affinity.loving"] = relation == "loving"
        if own or ambient:
            # 不是「对她说的」的一轮，判官不该给任何人记账。两种情形：
            #
            # - 她自己想到一件事、对着空气说：`text` 是一句旁白（`OWN_NUDGE`/`IDLE_NUDGE`），
            #   judge 读到「（没有人叫你…）」会当成有人在对她下指令（实测 level 1、
            #   manipulation=true），这个群友白掉两点；
            # - 旁听接话：`text` 是**别人对屋里说的话**，那人并没有跟她说，却因为「被她
            #   听见」加分或掉分。她插一句不该改变谁的数字。
            facts["affinity.mute"] = True
        brief = "" if (own or ambient) else brief
        if brief:
            # 判官只看到一句话时，短句只能猜：「好感」被判成敷衍（−5）就是这么来的。
            # 前面几句是背景，不是要评判的内容——措辞在 `core/judge.py`。
            facts["judge.brief"] = brief
        try:
            stream = self.app.turn(
                character_id,
                text,
                photos,
                conversation_id,
                user_id=user_id,
                sections=sections,
                engine=self._engine(
                    character_id, PRIVATE if private else GROUP, stage, relation
                ),
                # Two relationships, two numbers: what a group of fifty does to her mood is
                # not what he does alone with her. The page keeps its own besides these.
                surface=DM_SURFACE if private else GROUP_SURFACE,
                # 「我们在谈恋爱」 is a fact about the person, and only this channel knows it: the
                # affinity plugin needs it to decide whether a low number may become a sulk
                # instead of a distance. Nothing else reads the key.
                extra_facts=facts or None,
            )
            async with asyncio.timeout(limit):
                async for event in stream:
                    if isinstance(event, SegmentDelta):
                        if event.lang == "zh" and event.text:
                            buffers[event.segment] = buffers.get(event.segment, "") + event.text
                        elif event.lang == "ja" and event.text:
                            # Not sent now. Only used if the whole reply turns out to have no
                            # Chinese at all — see the `TurnDone` branch below.
                            spare[event.segment] = spare.get(event.segment, "") + event.text
                    elif isinstance(event, PhotoTagged):
                        # 她要发图。这句话已经写进 `messages.photo_tag` 了，剩下的是画出来。
                        photo_tag = event.tag
                    elif isinstance(event, SegmentComplete):
                        piece = buffers.pop(event.segment, "").strip()
                        if piece:
                            spoken = spare.pop(event.segment, "").strip()
                            if voice_left and spoken and await self._speak_instead(
                                room, spoken, piece, private
                            ):
                                voice_left = False
                                first = False
                                continue
                            first = await self._emit(
                                room, qq_id, piece, message_id, first, private, ambient
                            )
                    elif isinstance(event, TurnDone):
                        for index in sorted(buffers):
                            piece = buffers[index].strip()
                            if piece:
                                spoken = spare.pop(index, "").strip()
                                if voice_left and spoken and await self._speak_instead(
                                    room, spoken, piece, private
                                ):
                                    voice_left = False
                                    first = False
                                    continue
                                first = await self._emit(
                                    room, qq_id, piece, message_id, first, private, ambient
                                )
                        if first and spare:
                            # 一句中文字幕都没有。两件事同时是真的：整条回复直接丢掉会让
                            # 群里看到「@ 了她没反应」；把原文发出去，对方看到的是日语——
                            # 这个号不说日语，发出去等于没说。
                            #
                            # 所以：本来是中文的（只是写错了标签）照发；带着日语的先翻一遍。
                            # 翻不出来就不发日语，说一句「没听清」——中文，短。
                            raw = "\n".join(
                                piece
                                for piece in (_plain(spare[index]) for index in sorted(spare))
                                if piece
                            ).strip()
                            said = ""
                            if raw:
                                if _looks_japanese(raw):
                                    said = await self._in_chinese(raw)
                                else:
                                    said = raw
                            if said:
                                first = await self._emit(
                                    room, qq_id, said, message_id, first, private, ambient
                                )
                                self.log(
                                    f"qq: 这一轮没有中文字幕，"
                                    f"{'翻成中文发出去' if said != raw else '按原文发出去'}（{room}）"
                                )
                            elif raw:
                                miss = texts.line(
                                    "failed", private=private, refusals=self.refusals
                                )
                                if miss:
                                    await self._say(room, qq_id, miss, private)
                        # One more conversation between them — but only if she actually said
                        # something, and only when this was an answer. Talking to the room is
                        # not getting to know the person who happened to speak last.
                        if not first and not ambient:
                            self.identities.bump(qq_id)
                        if photo_tag:
                            # 话先发，图后到：一张图几十秒，先发图的话那句话要等半天。
                            await self._send_picture(room, photo_tag, private)
                    elif isinstance(event, TurnRejected):
                        said = texts.line(
                            event.reason, event.retry_after, private=private, refusals=self.refusals
                        )
                        if said:
                            await self._say(room, qq_id, said, private)
                    elif isinstance(event, TurnFailed):
                        said = texts.line("failed", private=private, refusals=self.refusals)
                        if said:
                            await self._say(room, qq_id, said, private)
        except TimeoutError:
            self.log(f"qq: 一轮对话超过 {limit:.0f}s 没说完，放弃了（{room}）")
            said = texts.line("failed", private=private, refusals=self.refusals)
            if said:
                await self._say(room, qq_id, said, private)
        except Exception as exc:  # the socket stays up; the chat gets one apology
            self.log(f"qq: turn failed ({type(exc).__name__}: {exc})")
            said = texts.line("failed", private=private, refusals=self.refusals)
            if said:
                await self._say(room, qq_id, said, private)
        finally:
            if not ambient:  # an interjection is not an answer, so it starts no cooldown
                self._replied[(_DM if private else room, qq_id)] = asyncio.get_running_loop().time()
        if wanted and not first:
            # 她要了、她也答了：图放在话后面。晚了不行——先发图再说「给」看起来像发错了。
            await self._marked_sticker(room, private=private)

    async def _in_chinese(self, text: str) -> str:
        """把一段日文说成中文。空字符串表示没翻出来——调用方不该拿它当「就这样发」。

        只用在兜底：模型整轮没写中文字幕时才走这里，一次几百 token。让 QQ 里出现日语比
        多发一次小请求贵得多——对方看不懂，那一轮等于白说。
        """
        messages = [
            ChatMessage("system", TRANSLATE_ASK),
            ChatMessage("user", text),
        ]
        try:
            async with asyncio.timeout(TRANSLATE_TIMEOUT):
                answer = "".join([chunk async for chunk in self.app.llm.stream(messages)])
        except Exception as exc:
            self.log(f"qq: 把没有字幕的那一段翻成中文失败（{type(exc).__name__}）")
            return ""
        return _TAGGED.sub("", answer).strip()

    async def _emit(
        self,
        room: str,
        qq_id: str,
        piece: str,
        message_id: str,
        first: bool,
        private: bool = False,
        ambient: bool = False,
    ) -> bool:
        """Send one segment. Returns whether the *next* one is still the first: only the
        opening message carries the @ and the quote. An interjection does not @ anybody —
        nobody asked her — but it does quote the line it answers, so 「接着某一句说」 reads
        as a reply rather than as an utterance out of nowhere."""
        address = not private and not ambient
        piece, sticker = split_mark(piece)
        # 「」/『』 包住的整句：人设文件用引号标例句，模型偶尔把引号一起写进台词。
        piece = unquote(piece)
        if piece:
            await self.outbox.send(
                room,
                piece,
                private=private,
                mention=qq_id if first and address else "",
                # 引用看的是「有没有在回某一条」，不是「有没有人问她」：群里接别人的话
                # （ambient）也要引用，@ 才只给被点名的那一次。私聊不引用。
                reply_to=message_id if first and message_id and not private else "",
            )
            if not private:
                # 她说出去的话也是这个房间的一部分。记在这里而不是记在 `_turn` 里：一段
                # 回复可能被切成好几条（`SegmentComplete`），群里看到的是每一条，她记得的
                # 也应该是每一条。
                self._remember_self(room, piece)
                self._note_tease(room, piece)
                self._last_spoke[room] = asyncio.get_running_loop().time()
        if sticker:
            # A segment that was nothing but `[贴纸]` is not an empty message: it is the
            # picture. Sending both would be a bubble with nothing in it followed by a face.
            await self._marked_sticker(room, private=private)
        if not piece:
            return first
        return False

    async def _speak_instead(
        self, room: str, said: str, subtitle: str, private: bool
    ) -> bool:
        """念日语、发一条语音，代替这一段的中文字。成了返回 True。

        念的是 `<ja>`：那才是她真正的台词，`<zh>` 只是给人看的字幕。群里收到的是一条没有
        字幕的语音条——所以这里只在她自己开口时用（`ambient_voice_p`），接别人的话时不用。

        失败一律返回 False，不抛：嗓子出问题不该让一轮回复整个消失。合成丢在线程里跑——
        `Voice.speak` 是同步 urllib，Fish Audio 慢的时候能把事件循环卡住好几秒，整个通道
        跟着哑掉。
        """
        voice = getattr(self.app, "voice", None)
        if voice is None or not getattr(voice, "ready", False):
            return False
        me = self._character()
        voice_id = str(getattr(me, "voice_id", "") or "").strip()
        if not voice_id:
            return False
        line = cue_file.spoken_by(
            cue_file.voiced(said), str(getattr(voice, "model", "") or "")
        ).strip()[:VOICE_CHARS]
        if not line:
            return False
        # 哪一副嗓子说这一句。没有 `voices.toml` 的角色直接是默认音色——不比对、不记日志。
        line_voice = await self._voice_for(line, voice_id)
        try:
            audio = await asyncio.to_thread(voice.speak, line, line_voice)
        except Exception as exc:
            self.log(f"qq: 语音没合成出来（{type(exc).__name__}: {exc}），改成发文字")
            return False
        if line_voice != voice_id:
            self.log(f"qq: 这一句换了副嗓子（{_clip(subtitle)}）")
        if not audio:
            return False
        data = "base64://" + base64.b64encode(audio).decode("ascii")
        if not await self.outbox.send_record(room, data, private=private):
            return False
        if not private:
            # 群里看到的是语音，她记得的仍然是那句话——记忆、夹子、安静计时都照旧记文字。
            self._remember_self(room, subtitle)
            self._note_tease(room, subtitle)
            self._last_spoke[room] = asyncio.get_running_loop().time()
        self.log(f"qq: 用语音说了一句（{_clip(subtitle)}）")
        return True

    async def _voice_for(self, said: str, default: str) -> str:
        """这一句用她哪副嗓子。没有 `voices.toml` 的角色原样返回默认 id。

        两条路：这一句里有她自己定的记号就直接用；没有就把这句话交给判官，照 `when`
        判一次。**记号只是加速，不是判据**——不写记号的声线也判得出来，只是多问一句。
        """
        host = getattr(self.app, "host", None)
        plugin = host.plugin("voicelines") if host is not None else None
        if plugin is None:
            return default
        try:
            return str(
                await plugin.decide(
                    said, judge=getattr(self.app, "judge", None), default=default
                )
                or default
            )
        except Exception:  # 包写坏了、判官挂了：退回默认音色，语音照发
            return default

    def _voice_maybe(self) -> bool:
        """这一次开口用不用嗓子。

        先问「有没有嗓子」再掷骰子：没有 key 的部署不该每轮白掷一次；`QQ_VOICE` 是总开关
        （默认关，和图片、表情一个待遇），`ambient_voice_p` 才决定比例。
        """
        if not self.config.voice:
            return False
        voice = getattr(self.app, "voice", None)
        if voice is None or not getattr(voice, "ready", False):
            return False
        p = float(self.config.ambient_voice_p or 0.0)
        return p > 0 and self._rng.random() < p

    # ---- 夹子的计数（`TEASE_WINDOW`）

    def _tease_window(self, room: str) -> str:
        """她自己在这个房间最近几条消息里「夹/没夹」，最旧的在左边。

        记号、窗口长度、键名都由她那份规则决定（通道与判官插件读同一份文件），
        各写一份迟早会对不上。
        """
        return tease_file.window_of(self._flag(tease_file.flag_key(room)), self._tease.window)

    def _note_tease(self, room: str, piece: str) -> None:
        """一条消息发出去之后记账。只认记号，不猜语气。"""
        if not self._tease.on:
            return
        bit = "1" if tease_file.marks_in(piece, self._tease.marks) else "0"
        self._flag_set(
            tease_file.flag_key(room), (self._tease_window(room) + bit)[-self._tease.window:]
        )

    def _tease_note(self, room: str, tier: str) -> Section | None:
        """Tell her how many of her last ten had `♡` — and what that means in this band.

        只对信任以上（40+）说。更生疏的两档不需要：那里甜不甜由档位自己决定
        （`presence._voice` 已经把「营业声线」和「收着的冷淡」分别交代过），再给一条计数
        等于在两条规则里挑一条执行——而挑错的那一半会把常态当武器。

        为什么在通道里数、而不是让模型数：历史里只留二十轮，还没有「哪句带了♡」这个字段，
        所以「十条最多一次」对它来说是一条永远查不到的规则。数出来的数字是事实，规则是许愿。
        """
        window = self._tease_window(room)
        used = window.count("1")
        gap = len(window) - window.rfind("1") - 1 if "1" in window else None
        if not self._tease.on:
            # 这个角色没有「夹」这回事：既不计数，也不必提醒她。
            return None
        if tier in tease_file.TIERS:
            if used == 0:
                body = (
                    f"你最近 {len(window) or self._tease.window} 条里没夹过；这一条有额度。"
                    "值不值得夹，看这一句是不是在逗你——判官会直接告诉你。"
                )
            else:
                body = (
                    f"你最近 {len(window)} 条里有 {used} 条挂了♡，上一次是 {gap} 条之前。"
                    "规则是十条最多一次——这几条先别夹，把话直接说。"
                )
        else:
            # 疏远档本来就整场营业声线（`presence._voice`）：那层甜是常态，不是「夹」，
            # 再加一条计数只会让她把常态也当成武器。
            return None
        return Section(Slot.TURN, TEASE_NOTE.format(body=body), order=6, title="qq:tease")

    def _sticker_row(self) -> dict[str, Any] | None:
        return self.faces._sticker_row()

    async def _maybe_face(self, group: str, heard: list[dict[str, str]]) -> bool:
        return await self.faces._maybe_face(group, heard)

    async def _cringe(self, heard: list[dict[str, str]]) -> bool:
        """她会不会「说不出话」。模型答不上来就是不会——表情发出去就收不回来。"""
        lines = "\n".join(
            f"{number}. {_name_of(one)}：{one.get('text') or ''}"
            for number, one in enumerate(heard[-6:], 1)
        )
        try:
            text = "".join(
                [chunk async for chunk in self.app.llm.stream(
                    [ChatMessage("system", CRINGE_ASK), ChatMessage("user", lines)]
                )]
            )
        except Exception as exc:
            self.log(f"qq: 判断有没有难绷的话失败（{type(exc).__name__}）")
            return False
        found = _JSON.search(text)
        if found is None:
            return False
        try:
            answer = json.loads(found.group(0))
        except json.JSONDecodeError:
            return False
        if not isinstance(answer, dict):
            return False
        return bool(answer.get("face"))

    async def _marked_sticker(self, room: str, *, private: bool = False) -> bool:
        return await self.faces._marked_sticker(room, private=private)

    def _reply(self, key: str, default: str) -> str:
        """One stock line, from `<id>-stage.toml` `[replies]` when the file has one.

        The command answers are the channel talking rather than the character thinking, but
        they land in the chat in her voice — so a deployment that writes its own should not
        have to edit this file to change 「その言葉、分かんないわ」.
        """
        return self.stage.get(f"replies.{key}") or default

    async def _say(self, room: str, qq_id: str, said: str, private: bool = False) -> None:
        """A line that is not part of a reply: a refusal, an apology, a command's answer."""
        await self.outbox.send(room, said, private=private, mention="" if private else qq_id)
        if not private:
            self._last_spoke[room] = asyncio.get_running_loop().time()

    # ---- what she is given

    def _engine(
        self,
        character_id: str,
        scene: str = GROUP,
        stage: str = "",
        relation: str = "",
    ) -> Any:
        """The kernel's engine for this character, this scene and this rung of the ladder.

        Three additions to the cached persona slot, all of them at the *front*: the scene line
        and the rung, then the roster. Front matters — the sheet opens with 「你正在和你的制作
        人说话」 and spends hundreds of lines on her public voice, and a rule placed after all
        that loses to it. `close` in the turn section produced the same flat polite reply as
        `new` did; the same words placed here do not.

        One engine per (scene, rung), so no two prompts are ever shared. The web page keeps its
        own untouched engine.
        """
        # The key carries everything the prompt was built from: a bumped generation (the
        # sheet was re-read), and the stamps of the two rule files and the roster. Edit any of
        # them and the next turn builds a new prompt instead of serving the old one.
        key = (
            character_id,
            scene,
            stage,
            relation,
            self.app.generation,
            self.presence.stamp(),
            self.world.stamp(character_id),
        )
        if key in self._engines:
            return self._engines[key]
        engine = self.app.engines[character_id]
        crowd = self.presence.crowd_head(scene)
        head = self.presence.scene_head(scene)
        warm = self.presence.relation_head(scene, relation)
        face = self.presence.stage_head(stage, scene) if stage else None
        base = engine.base
        if face is not None:
            base = (face, *base)
        if warm is not None:
            base = (warm, *base)
        if head is not None:
            base = (head, *base)
        if crowd is not None:
            # 最前面：「群里每一个人都是制作人」是屋子的事实，不能被人设开头那句「你正在和你
            # 的制作人说话（一个人）」压过去，也不能被各角色自己的【场景】各写一遍。
            base = (crowd, *base)
        roster = self.world.persona(character_id)
        if roster is not None:
            base = (*base, roster)
        built = replace(engine, base=base) if base != engine.base else engine
        self._engines[key] = built
        return built

    async def _photos(self, urls: list[str]) -> tuple[list[str], bool]:
        ids: list[str] = []
        failed = False
        for url in urls[:MAX_PHOTOS]:
            try:
                raw = await asyncio.to_thread(_fetch, url)
                saved = self.app.photos.save(_data_url(raw))
                ids.append(str(saved["id"]))
            except Exception as exc:
                failed = True
                self.log(f"qq: photo skipped ({type(exc).__name__}: {exc})")
        return ids, failed

    def forget(self) -> int:
        """Drop every cached prompt; the next turn rebuilds from disk."""
        dropped = len(self._engines)
        self._engines.clear()
        return dropped

    def _calls(self) -> bool:
        """Whether a phone call can happen here — the page's answer, not a second opinion.

        Asked every turn instead of once at startup: the voice model can be configured and the
        container restarted, and the rule has to change with it. A deployment without one gets
        「电话打不通」 in the prompt, because a call she cannot receive is a promise she cannot
        keep; one with a voice gets the opposite note, that she may ask but only rarely.
        """
        try:
            return bool(self.app.call_ready())
        except Exception:  # affinity, quota and this are all `requires`: survive each other
            return False

    def _tier(self, user_id: str, character_id: str) -> str:
        """This person's band in this room, or `""` when there is no table to ask."""
        try:
            return self.app.affinity.tier(user_id, character_id, surface=GROUP_SURFACE)
        except Exception:  # affinity is a `requires`, but a channel must survive one
            return ""

    def _affinity(self, user_id: str, surface: str = DM_SURFACE) -> float:
        """Their number on that surface, or 0 when the plugin is off. Never raises: an
        absent table is a deployment choice, not an error."""
        try:
            return float(
                self.app.affinity.read(
                    user_id, self.config.character, surface=surface
                ).value
            )
        except Exception:
            return 0.0

    def _character(self) -> Any:
        """Her record from the characters plugin, or None where that plugin is not wired in.

        `channels/` can be dropped onto a kernel without it; a missing record must cost a
        rule, not a crash.
        """
        try:
            return self.app.characters.character(self.config.character)
        except Exception:
            return None

    def _relation(self, qq_id: str) -> str:
        """What they are to each other — **re-checked against her own limits on every read**.

        The stored value can be older than the rules: written before the age gate existed,
        edited by hand, or left behind after somebody corrected a character's age in the
        roster. Re-checking costs one query; the alternative is a 17-year-old in a
        relationship the prompt then denies — the worst of both worlds.
        """
        stored = self.identities.relation(qq_id)
        character = self._character()
        if character is None:
            return stored
        if romance.allowed(character, stored, unknown_is_adult=self.config.unknown_age_adult):
            return stored
        # 初中及以下封顶 crush（高中起放开）；PLove=0 连 crush 都没有（那不是「追不到」，是「没这回事」）。
        fallback = "none" if romance.level(character) <= 0 else "crush"
        before = self.identities.set_relation(qq_id, fallback)
        self.log(
            f"qq: 关系态从「{before or stored}」改回「{fallback}」——{character.name} 的设定不允许"
        )
        return fallback

    # ---- love — 实现在 channels/love.py，下面是转发壳

    def love_ready(self, qq_id: str) -> bool:
        return self.love.love_ready(qq_id)

    refresh_love = love_ready

    async def confess(self, qq_id: str, *, card: str = "") -> dict[str, Any]:
        return await self.love.confess(qq_id, card=card)

    async def she_speaks(self, qq_id: str) -> bool:
        return await self.love.she_speaks(qq_id)

    def _answer_offer(self, qq_id: str, text: str) -> str:
        return self.love._answer_offer(qq_id, text)

    def hold_affinity(self) -> int:
        return self.love.hold_affinity()

    async def love_ping(self, qq_id: str, *, force: bool = False) -> bool:
        return await self.love.love_ping(qq_id, force=force)

    def reload(self) -> dict[str, Any]:
        """The explicit version: re-read the rule files, the roster, the sheet — now."""
        dropped = self.forget()
        rules = self.presence.refresh()
        self.world.refresh()
        changed = self.app.refresh(force=True)
        self.log(
            f"qq: 重载完成（提示词 {dropped} 份丢弃 / 规则改动 {sum(rules)} 处 / "
            f"人设{'已重读' if changed else '未变'}）"
        )
        return {
            "dropped": dropped,
            "rules": rules,
            "sheet": bool(changed),
            "generation": self.app.generation,
        }

    def _scene(self, room: str, private: bool) -> str:
        """Which conversation this is. The register lives in the prompt, but the *history*
        lives in the thread — and a group thread is full of 「です・ます」, so sharing one
        with a private chat quietly drags her back into the idol voice there. Two rooms,
        two threads, one person: memory and affinity are still keyed by the person."""
        return THREAD_DM if private else f"qq:group:{room}"

    def _last_room(self) -> str:
        """The group thread she spoke in most recently, as a conversation title.

        Two rooms share one `group` affinity bucket, but the transcript is per room — so
        「我说过什么」 without a room number has to pick one, and the last one she spoke in
        is the only guess that does not need an argument.
        """
        rows = self.app.store.query(
            "SELECT c.title FROM messages m"
            " JOIN conversations c ON c.id = m.conversation_id"
            " WHERE c.character_id = ? AND c.title LIKE 'qq:group:%'"
            " AND m.role = 'assistant' ORDER BY m.seq DESC LIMIT 1",
            (self.config.character,),
        )
        return str(rows[0]["title"]) if rows else ""

    def _thread(self, character_id: str, user_id: str, scene: str) -> Any:
        found = self.app.store.query(
            "SELECT id FROM conversations WHERE user_id = ? AND character_id = ? AND title = ?"
            " ORDER BY rowid DESC LIMIT 1",
            (user_id, character_id, scene),
        )
        if found:
            conversation = self.app.store.conversation(str(found[0]["id"]))
            if conversation is not None:
                return conversation
        return self.app.store.create_conversation(user_id, character_id, scene)

    def _lock(self, conversation_id: str) -> asyncio.Lock:
        if conversation_id not in self._locks:
            self._locks[conversation_id] = asyncio.Lock()
        return self._locks[conversation_id]

    # ---- commands

    async def _command(
        self, room: str, qq_id: str, card: str, text: str, private: bool = False
    ) -> None:
        """Slash commands — the producer's control panel, not a public menu.

        Anyone else typing one gets nothing at all: no help text, no 「你没有权限」, no
        explanation of what the words mean. A group where @-ing her with a slash produces a
        command list is a group where the first curious person turns her into a help screen.
        Silence is the only answer that leaves the illusion intact.
        """
        name = text.split()[0].lstrip("/／")
        # One or two commands are toys rather than controls. Asking her for a sticker or for
        # the number she keeps about *you* cannot break anything, and if only the producer can
        # do it the group asks him to do it for them — the same thing with an extra step.
        # Everything else stays his (see `SHARED` for the only names allowed to be shared).
        shared = self._shared_command(name)
        if self.config.commands == "owner" and qq_id not in self.config.owners and not shared:
            self.log(f"qq: ignored a command from {qq_id} ({name[:12]})")
            return
        if name in ("帮助", "help", "?"):
            await self.outbox.send(
                room, help_text(private, () if private else self.config.shared_commands),
                private=private,
            )
            return
        user_id = self.identities.resolve(qq_id, card=card)
        if name in ("重开", "reset"):
            self.app.store.create_conversation(
                user_id, self.config.character, self._scene(room, private)
            )
            said = "（……好，重新来过。什么事？）" if not private else "……行行，重新来过。什么事？"
            await self._say(room, qq_id, said, private)
            return
        if name in ("告白", "confess"):
            # 只有他能说，只在私聊里说。别的地方一声不响——和别的控制指令一样，
            # 群里有人试一次就变成教学现场。
            if not private or qq_id not in self.config.owners:
                return
            answer = await self.confess(qq_id, card=card)
            if answer.get("said"):
                await self._say(room, qq_id, str(answer["said"]), private)
            return
        if name in ("好感", "affinity"):
            # A shared command now (QQ_SHARED_COMMANDS), so it carries the shared throttle:
            # it reads *your* number, not hers — nobody learns anything about anyone else.
            if not self._quiet_repeat(qq_id, "好感"):
                return
            state = self.app.affinity.read(
                user_id, self.config.character, surface=DM_SURFACE if private else GROUP_SURFACE
            )
            relation = self._relation(qq_id) if private else ""
            if relation == "loving":
                said = "……谈恋爱。干嘛，问这个做什么"
            elif relation == "offered":
                said = "……ふゆ的答复，还没给我呢"
            elif private:
                said = f"……{tier_label(state.tier)}。干嘛，在意这个？"
            else:
                label = tier_label(state.tier)
                own_name = self.stage.get("names.self", "")
                said = f"（{own_name}的心情：{label}）" if own_name else f"（心情：{label}）"
            await self._say(room, qq_id, said, private)
            return
        if name in ("我说过", "said"):
            # 「这句是不是我说的」 has no answer from the outside: her replies live in the
            # database, the window in memory is gone after a turn, and an impersonator in the
            # room looks exactly like her. So the producer gets the receipt — and only him,
            # only in the private chat, because a room reading her last six lines out loud
            # would hand the impersonator the material.
            #
            # It reports the **group**, not this chat: that is where somebody can wear her
            # name and answer for her. `/我说过 123456789` picks a room when she is in two;
            # without an argument it answers about the room she spoke in last.
            if not private or qq_id not in self.config.owners:
                return
            parts = text.split(maxsplit=1)
            wanted = parts[1].strip() if len(parts) > 1 else ""
            title = f"qq:group:{wanted}" if wanted else self._last_room()
            rows = (
                self.app.store.query(
                    "SELECT m.created_at, m.segments FROM messages m"
                    " JOIN conversations c ON c.id = m.conversation_id"
                    " WHERE c.title = ? AND c.character_id = ? AND m.role = 'assistant'"
                    " ORDER BY m.seq DESC LIMIT 6",
                    (title, self.config.character),
                )
                if title
                else []
            )
            lines = [
                f"{_stamp(row['created_at'], self.app.settings.timezone)}  {one}"
                for row in reversed(rows)
                if (one := _subtitle(row["segments"]))
            ]
            where = f"「{wanted}」" if wanted else "这个群里"
            await self.outbox.send(
                room,
                (f"（我最近在{where}说过的：）\n" + "\n".join(lines)) if lines
                else f"（……我还没在{where}说过什么）",
                private=private,
            )
            return
        if name in ("阶段", "stage"):
            turns = self.identities.turns(qq_id)
            ladder = self.presence.stage_for(turns, owner=qq_id in self.config.owners)
            parts = text.split(maxsplit=1)
            action = parts[1].strip() if len(parts) > 1 else ""
            if action in ("重置", "reset", "全员重置", "reset-all"):
                if qq_id not in self.config.owners:
                    await self._say(room, qq_id, "（……这个权限，我想你没有）", private)
                    return
                if action in ("全员重置", "reset-all"):
                    # Everyone back to 「はじめまして」, except the producers — their floor is
                    # a setting (`QQ_OWNER_STAGE`), not a count, so resetting them is a no-op
                    # they would only notice as their number going down.
                    done = self.identities.set_all_turns(0, keep=self.config.owners)
                    self.log(f"qq: 全员档位重置（turns={done}，跳过 owner {len(self.config.owners)} 人）")
                    await self._say(
                        room, qq_id, "（……好，除了你，所有人都回到初见。）", private
                    )
                    return
                self.identities.set_turns(qq_id, 0)
                await self._say(room, qq_id, "（……好，我忘了。初次见面，是吧）", private)
                return
            said = (
                f"（……说过 {turns} 次了。现在是「{ladder or '—'}」的距离）"
                if not private
                else f"……{turns} 次。现在是「{ladder or '—'}」的距离。干嘛，在意这个？"
            )
            await self._say(room, qq_id, said, private)
            return
        if name in ("重载", "reload"):
            if qq_id not in self.config.owners:
                await self._say(room, qq_id, "（……这个权限，我想你没有）", private)
                return
            report = self.reload()
            said = f"（……好，重新读过了。丢掉旧提示词 {report['dropped']} 份）"
            await self._say(room, qq_id, said, private)
            return
        if name in ("表情", "sticker"):
            await self._send_sticker(room, qq_id, text, private)
            return
        if name in ("表情标", "tag"):
            await self._tag_sticker(room, qq_id, text, private)
            return
        if name in ("静音", "mute"):
            if qq_id not in self.config.owners:
                await self._say(room, qq_id, "（……这个权限，我想你没有）", private)
                return
            self.identities.set_muted(qq_id, True)
            said = "（……好。我安静一会儿）" if not private else "……行吧。我安静一会儿。"
            await self._say(room, qq_id, said, private)
            return
        if name in ("解除", "解除静音", "unmute"):
            if qq_id not in self.config.owners:
                await self._say(room, qq_id, "（……这个权限，我想你没有）", private)
                return
            parts = text.split(maxsplit=1)
            target = parts[1].strip() if len(parts) > 1 else ""
            target = target if target.isdigit() else qq_id
            self.identities.set_muted(target, False)
            said = (
                "（……好，回来了。什么事？）"
                if target == qq_id
                else f"（……好，{target} 可以说话了）"
            )
            await self._say(room, qq_id, said, private)
            return
        await self._say(room, qq_id, self._reply("unknown", "（……那个词，我不明白）"), private)


    def _shared_command(self, name: str) -> bool:
        """May someone who is not the producer use this one?

        Two gates, and both must be open: the name has to be one that is *allowed* to be
        shared (`SHARED`), and the deployment has to have opened it (`QQ_SHARED_COMMANDS`).
        `/表情` keeps its own switch besides — `QQ_STICKERS_PUBLIC` is the one a group that
        got tired of stickers turns off, and it must still work after the list grew.
        """
        canon = _CANON.get(name, name)
        if canon not in SHARED:
            return False
        if canon == "表情":
            return bool(self.config.stickers_public)
        return canon in self.config.shared_commands or name in self.config.shared_commands

    def _quiet_repeat(self, qq_id: str, name: str) -> bool:
        """True when this person may use this shared command *now*; records it when they may.

        A member pressing the same button twice in ten seconds gets nothing at all: the
        「まだだよ」 would itself be the reply the gap exists to prevent. The producer is never
        held back — he is not the flood this is for.
        """
        if qq_id in self.config.owners:
            return True
        key = f"{qq_id}:{name}"
        now = asyncio.get_running_loop().time()
        if now - self._shared.get(key, -1e9) < SHARED_GAP:
            return False
        self._shared[key] = now
        return True

    async def _send_sticker(self, room: str, qq_id: str, text: str, private: bool) -> None:
        """`/表情 上班` — send one from the pack. No tag means any of them.

        This is the one command anyone in the group may use, so it carries its own throttle:
        the pack is shared, and one member tapping the button forty times costs the room more
        than it costs her. A repeat inside `SHARED_GAP` gets nothing at all — answering 「まだ
        だよ」 would itself be a reply, which is what the gap exists to prevent.
        """
        if qq_id not in self.config.owners:
            if not self._quiet_repeat(qq_id, "表情"):
                return
        parts = text.split(maxsplit=1)
        tag = parts[1].strip() if len(parts) > 1 else ""
        # `/表情 同步` — pull the account's own favourites in. Owner only, and silently absent
        # for everyone else: a member typing it just asks for a tag called 「同步」.
        if tag in ("同步", "sync") and qq_id in self.config.owners:
            kept = await self.import_faces()
            total = self.pack.count() if self.pack is not None else 0
            said = (
                f"（……收藏看过了。新的 {kept} 张，现在一共 {total} 张）"
                if not private
                else f"……收藏看过了。新的 {kept} 张，现在一共 {total} 张。"
            )
            await self._say(room, qq_id, said, private)
            return
        if self.pack is None:
            await self._say(room, qq_id, "（……抱歉，我一张都还没有）", private)
            return
        parts = text.split(maxsplit=1)
        tag = parts[1].strip() if len(parts) > 1 else ""
        # `/表情 收藏` — the account's own pile, spelled out. `/表情` with no tag means the
        # same thing now; this spelling is for when somebody wants to be sure.
        if tag in ("收藏", "我的", "我的收藏", "fav"):
            row = self.pack.pick(source="fav")
            if row is None:
                await self._say(
                    room, qq_id, "（……收藏还是空的。用「/表情 同步」去看一眼）", private
                )
                return
        elif tag:
            row = self.pack.pick(tag)
        else:
            row = self._sticker_row()
        if row is None:
            said = (
                f"（……「{tag}」的我没有。你先发一张过来，我就记下了）"
                if tag
                else "（……我还没捡到过。谁发一张，我就记住了）"
            )
            await self._say(room, qq_id, said, private)
            return
        await self.outbox.send_image(room, self.pack.data_url(row), private=private)

    async def _tag_sticker(self, room: str, qq_id: str, text: str, private: bool) -> None:
        """`/表情标 上班` — name the sticker that was just sent. Only the producer: the pack
        is shared, and one person's joke should not relabel everyone's pictures."""
        if qq_id not in self.config.owners:
            await self._say(room, qq_id, "（……这个权限，我想你没有）", private)
            return
        if self.pack is None:
            await self._say(room, qq_id, "（……我一张都还没有）", private)
            return
        parts = text.split(maxsplit=1)
        tag = parts[1].strip() if len(parts) > 1 else ""
        if not tag:
            await self._say(room, qq_id, "（……要叫什么名字？像「/表情标 上班」那样）", private)
            return
        row = self.pack.tag(tag, group="" if private else room)
        if row is None:
            await self._say(room, qq_id, "（……我一张都还没有）", private)
            return
        await self._say(
            room, qq_id, f"（……「{tag}」是吧。记住了。{self.pack.count(tag)} 张）", private
        )


def help_text(private: bool = False, shared: Sequence[str] = ("表情",)) -> str:
    """The menu, with the last line telling the truth about who may use what."""
    if private:
        return (
            "（用法：直接跟我说话就行）\n"
            "/重开  换一个新的话题\n"
            "/好感  她现在的心情\n"
            "/我说过 [群号]  我最近在群里说过的几句（核对用；只在这个私聊里回）\n"
            "/表情 [标签]  发一张表情（例：/表情 上班；不带标签就是你自己收藏的）\n"
            "/表情 同步  拉一次这个号里收藏的表情\n"
            "/表情标 标签  把最新收进来的那张命名\n"
            "/阶段  说过多少次、现在是什么距离（/阶段 重置 归零；/阶段 全员重置 除你以外全部归零）\n"
            "/重载  改完人设或规则文件后立刻生效\n"
            "/静音  让她先别说话（/解除 恢复说话）"
        )
    return (
        "（用法：@ 我说话就行）\n"
        "/重开  换一个新的话题\n"
        "/好感  她现在的心情\n"
        "/表情 [标签]  发一张表情（例：/表情 上班；不带标签是她自己收藏的）——这条群里谁都能用\n"
        "/表情 同步  拉一次这个号里收藏的表情\n"
        "/表情标 标签  把最新收进来的那张命名\n"
        "/阶段  你和这个人说过多少次了、现在是什么距离"
        "（/阶段 重置 归零；/阶段 全员重置 除你以外全部归零）\n"
        "/重载  改完人设或规则文件后立刻生效\n"
        "/静音  让她先别说话（/解除 恢复说话）\n"
        + (
            f"（{'、'.join('/' + name for name in shared)} 群里谁都能用；"
            "其余只有你自己能用，别人发什么都不会有反应）"
            if shared
            else "（这些指令只有你自己能用，群里别人发什么都不会有反应）"
        )
    )


HELP = help_text()


def _face_urls(data: Any) -> list[str]:
    """The URLs out of `fetch_custom_face`, whichever shape the build answers with.

    NapCat sends a bare array of strings. Some builds wrap it in `{urls: [...]}` or send
    objects with a `url` field, and a relay that renames one key should not empty the pack.
    """
    if isinstance(data, list):
        items: list[Any] = data
    elif isinstance(data, dict):
        items = data.get("urls") or data.get("list") or data.get("data") or []
    else:
        items = []
    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            url = item
        elif isinstance(item, dict):
            url = str(item.get("url") or item.get("file") or item.get("path") or "")
        else:
            url = ""
        if url.startswith(("http://", "https://")):
            out.append(url)
    return out


def _transcript(heard: list[dict[str, str]], limit: int = 600) -> str:
    """The few lines she happened to read, as one turn section. Never stored: this is the
    one thing a group gives her that a private chat does not, and it is deliberately the
    only thing — the rest of the conversation went by without her.

    「你自己（刚说的）」 is in here too, because a room answers her: the line under hers is
    usually a reply to it, and a transcript that leaves her own words out turns that reply
    into a sentence about nothing."""
    body = _lines(heard, limit)
    return (
        "【刚才群里在说这些】下面几行是你自己看见的，之后不会记得。接一句就好："
        "不要复述别人的话、不要逐条回应、不要总结。"
        "标着「你自己（刚说的）」的那几行是你自己刚才说的话——那是你说过的，不是别人说的。\n"
        + body
    )


def _overheard(heard: list[dict[str, str]], limit: int = 600) -> str:
    """The same lines, when she is *not* answering them.

    The difference matters more than it looks: with the reply wording, 「接一句就好」 made her
    continue the thread every single time, so a 「自己开口」 turn came out as a reply anyway.
    Here the header says out loud that nobody is talking to her, and the only job is to bring
    something of her own.
    """
    body = _lines(heard, limit)
    return (
        "【刚才群里在说这些】下面几行是你自己看见的，之后不会记得。"
        "但没有人是在跟你说话——不用回答、不要复述、不要总结他们在聊什么。\n"
        "标着「你自己（刚说的）」的那几行是你自己刚才说的话，别当成别人说的，也别重复它。\n"
        "你只是碰巧在场，然后想到一件自己的事。想说就说，不想说也可以很短。\n" + body
    )


def _lines(heard: list[dict[str, str]], limit: int) -> str:
    """Each line as 「name：what they said」, with a person's note right after their name.

    Next to the name rather than in a block of its own: the fact has to arrive attached to a
    sentence, or 「她是女性」 becomes a label she has to remember to apply. This is also the
    only way a fact about *somebody else in the room* can reach her — the turn's 「对面是谁」
    only ever describes the person being answered.

    `marks` is what the channel knows about this speaker beyond the name — 「另一个 bot」
    「跟你同名，不是你」. It goes in the same bracket as the note, because a line labelled
    「黛冬优子：…」 with nothing else is a line she has no way to tell from her own.
    """
    lines = []
    for row in heard:
        if not row.get("text"):
            continue
        name = _name_of(row)
        lines.append(f"{name}：{row['text']}")
    body = "\n".join(lines)
    return body[-limit:] if len(body) > limit else body


def _subtitle(raw: Any) -> str:
    """The line the room actually saw: the Chinese subtitle, falling back to the original.

    `digest` wants her Japanese (the memory is written in her voice); a receipt for
    「这是你说的吗」 wants what the group read, which is the subtitle.
    """
    try:
        parts = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return ""
    said = [
        part[1] for part in parts if isinstance(part, list) and len(part) > 1 and part[1]
    ]
    if not said:
        said = [part[0] for part in parts if isinstance(part, list) and part and part[0]]
    return " ".join(said).strip()


def _stamp(created_at: Any, tz: str | None) -> str:
    """「10-30 14:08」, on the clock where the room is — not the server's, not UTC."""
    try:
        when = datetime.fromisoformat(str(created_at))
    except (TypeError, ValueError):
        return str(created_at)[:16]
    return _local_time(when, tz).strftime("%m-%d %H:%M")


def _name_of(row: dict[str, str]) -> str:
    """The speaker, with whatever the channel knows about them in one parenthetical.

    `marks` comes from `_marks` (another bot, same name as her), `note` from the
    identity table (`/备注`). One bracket, because 「A（同名）（女性）」 reads like two people.
    """
    name = row.get("card") or "谁"
    extra = [part for part in (row.get("marks"), row.get("note")) if part]
    return f"{name}（{'；'.join(extra)}）" if extra else name


def _character_name(app: Any, character_id: str) -> str:
    """Her name as the roster has it — for the prompt that asks about her, not for her to say.

    Empty when there is no roster: `channels/` can be dropped onto a kernel without the
    characters plugin, and a missing name must cost a word, not a crash.
    """
    try:
        return str(app.characters.character(character_id).name)
    except Exception:
        return ""


def _local_day(now: datetime, tz: str | None) -> str:
    """The date where she is, not where the server is. A quota that resets at UTC midnight
    resets at nine in the morning in Tokyo — the middle of the day."""
    try:
        from zoneinfo import ZoneInfo

        return now.astimezone(ZoneInfo(tz or "UTC")).strftime("%Y-%m-%d")
    except Exception:
        return now.astimezone().strftime("%Y-%m-%d")


def _clip(text: str, limit: int = 24) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


_MARKS = " \u3000、,，.。!！?？~～…—―-「」『』\n\r\t"
"""A name's neighbours when it is being *called*: 「透、これ」, 「@透 在吗」, 「透！」.

Not a word boundary in the linguistic sense — a Chinese sentence has none — but a vocative
stands alone, while a character inside a word never touches one of these."""

_CALL_AFTER = "在呢啊呀哦啦哎喂酱ちゃんさん"
"""一字名后面跟什么才算招呼：「透在吗」「巡酱」「巡ちゃん」。

跟的是「明」「了」「率」就是词的一部分（透明、看透、渗透），不是叫她。两个字的名字不需要
这份表——中文里两个字已经独特到不会长在别的词里。"""


def _stage_table(stage_path: Any, names_path: Any) -> dict[str, str]:
    """One table out of the two files that hold her words.

    `names.toml` 是她叫自己什么、哪些名字算「她」；`voice/stage.toml` 是对面是谁、能多近、
    听不懂指令时说什么。拆成两份之前它们是同一个 `world/<id>-stage.toml`，而通道只读了后者：
    `names.*` 全部落空，于是「说名字」不算叫她，只有 @ 才算，`/好感` 也念不出她的名字。
    两份都有时 stage 优先——键本来不重叠，重叠的只可能是老部署那份合并文件，内容一样。
    """
    return {**stage_file.load(names_path), **stage_file.load(stage_path)}


def _says_name(said: str, name: str) -> bool:
    """Whether `said` is calling her `name`.

    Two characters and up are distinctive enough to match anywhere: 「日花」「にちか」 are her
    name and not part of any other word. **A one-character name is not** — 「透」 sits inside
    「看透」「透明」, 「巡」 inside 「巡逻」 — so it only counts when what follows it is a
    separator or a vocative particle (「透在吗」「巡酱」). A bot that answers 「我看透了」 reads
    as broken, and 「她怎么不理我」 is the exact bug this whole path exists to avoid.
    """
    if not name:
        return False
    if len(name) > 1:
        return name in said
    start = 0
    while True:
        at = said.find(name, start)
        if at < 0:
            return False
        after = said[at + 1: at + 2]
        if not after or after in _MARKS or after in _CALL_AFTER:
            return True
        start = at + 1


_ASIDE = re.compile(r"\[[a-zA-Z][a-zA-Z ,'\-]*\]")
"""A voice direction like `[sulking]` or `[softly]`.

It belongs in the Japanese that gets read aloud, not in a chat bubble. ASCII only, so a
Chinese marker such as `[贴纸]` is left alone for `split_mark` to deal with."""


def _plain(text: str) -> str:
    """The fallback text, with the acting notes taken out, on one line.

    Used only when a reply came back with no Chinese subtitle at all: sending the line she
    actually wrote beats sending nothing, but it must not arrive as 「[sulking] 哈？」.
    """
    return " ".join(_ASIDE.sub("", text or "").split())


ASKED = re.compile(
    r"(来|发|给|整|弄|丢|甩|看看|看下)[^，。！？,.!?]{0,8}(表情|贴纸|表情包)"
    r"|(表情|贴纸|表情包)[^，。！？,.!?]{0,6}(呢|吗|看看|来一张|来一个|发一个|发一张)"
)
"""A request for a picture, near enough. Deliberately narrow: 「你这个表情好可爱」 is talk about
a sticker, not a request for one, and answering every mention with a picture is how a bot gets
muted. Missing one costs 「她没理我」; over-answering costs the room."""

NO = ("别发", "不要发", "不用发", "别给", "不要给", "不用了", "算了")


def wants_sticker(text: str) -> bool:
    """Did they ask her for one? The channel decides this, not the model.

    It used to be a marker the model wrote. It never did: the reply format says 「除了这些标签
    …不要输出任何其他文字」, and that instruction is earlier and blunter than any note added
    later, so `[贴纸]` simply never appeared. A capability that depends on the model breaking
    its own format rules is not a capability — so the trigger moved here, where it is a regex
    and can be tested.
    """
    said = (text or "").strip()
    if not said or any(word in said for word in NO):
        return False
    return bool(ASKED.search(said))


def split_mark(piece: str) -> tuple[str, bool]:
    """`(the words, whether she asked for a sticker)`.

    A marker left in the text would be sent literally — `[贴纸]` in a chat bubble is worse than
    no sticker at all — so it is removed wherever it appears, and the picture goes out after
    the sentence it was attached to.
    """
    if STICKER_MARK not in piece:
        return piece, False
    return piece.replace(STICKER_MARK, "").strip(), True


def world_path(characters: str, name: str) -> Path:
    return Path(characters) / "world" / name


def _fetch(url: str) -> bytes:
    """One picture, from the URL the event carries. `file` is a path inside NapCat's
    container and would not exist here, which is why only `url` is used."""
    request = urllib.request.Request(url, headers={"User-Agent": "scbot-new/qq"})
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read(MAX_PHOTO_BYTES + 1)
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValueError("photo too large")
    return raw


def _data_url(raw: bytes) -> str:
    if raw[:3] == b"\xff\xd8\xff":
        kind = "jpeg"
    elif raw[:8] == b"\x89PNG\r\n\x1a\n":
        kind = "png"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        kind = "webp"
    else:
        raise ValueError("not an image")
    return f"data:image/{kind};base64," + base64.b64encode(raw).decode("ascii")


def status(channel: QQChannel) -> dict[str, Any]:
    """What the settings page shows. No message content, no names — only counts."""
    return {
        "enabled": True,
        "connected": bool(getattr(channel.client, "connected", False)),
        "groups": list(channel.config.groups),
        "private": channel.config.private,
        "private_open": bool(channel.config.private and channel.config.private_open),
        "ambient": channel.config.ambient,
        "ambient_today": sum(channel._ambient_used_all().values()),
        "ambient_by_group": channel._ambient_used_all(),
        "ambient_daily": int(channel.config.ambient_daily),
        "stickers": channel.pack.count() if channel.pack is not None else 0,
        "generation": getattr(channel.app, "generation", 0),
        "ladder": channel.presence.ladder(),
        "loving": any(channel.identities.relation(one) == "loving" for one in channel.config.owners),
        "relation": next(
            (channel.identities.relation(one) for one in channel.config.owners), "none"
        ),
        # 她会不会先发消息，看的是**现在**两个开关都在不在：私聊关着就没有这件事，
        # 页面上别再显示成「开」。
        "love_ping": bool(channel.config.love_ping and channel.config.private),
        "people": channel.identities.count(),
        "turns": channel.turns,
        "sent": channel.outbox.sent,
        "failed": channel.outbox.failed,
        "last_error": getattr(channel.client, "last_error", ""),
        "events": getattr(channel.client, "events", 0),
    }


def dump_event(event: dict[str, Any]) -> str:
    return json.dumps(
        {key: event.get(key) for key in ("post_type", "message_type", "group_id", "user_id")},
        ensure_ascii=False,
    )
