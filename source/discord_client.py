#!/usr/bin/env python3
"""discord_client.py — Discord client for the letsClaw core.

Start the core first; this attaches to it exactly as the terminal and the WebUI
do, over the same WebSocket protocol:

    ./serve.sh            then, in another shell:
    ./run_discord.sh

It is a thin client. The core owns every conversation; this process owns one
socket per active Discord channel and does nothing but translate between
Discord messages and core events. Almost no state lives here, which is why
restarting it costs nothing — the session on the core's side is the
conversation, and re-attaching by name restores it mid-stream.

Four things are less obvious than they look:

*   **A bot is a remote shell.** The tools are unconfined, so anyone who can get
    a message to this bot can run commands on the machine hosting the core.
    Anyone on Discord can DM a bot by default, and Discord's own per-channel
    permissions are the only wall in a guild. So `discord.users` is an
    allowlist of snowflake IDs that is *required*, not advisory: an empty list
    means nobody may talk to the bot, and that is the startup default.
    `mention_only` sits on top of it as hygiene — it keeps the bot quiet in a
    busy channel — and is not a security control.

*   **A channel is tracked by its snowflake, but named after itself.** Sessions
    are called `<server>-<channel>` so the WebUI sidebar reads like Discord
    does, while the snowflake stays the key: the bot remembers which name it
    last gave each channel id (state/discord_names.json), and when the two
    disagree it *renames the core session* rather than starting a new one. So
    renaming #esps in Discord carries its conversation across. The server
    prefix is not decoration — two servers each having a #general is the normal
    case, and without it their conversations would silently merge.
    `auto_names: false` goes back to bare snowflakes.

*   **Discord counts UTF-16 code units, not characters.** The chunker works in
    code points because that is what makes it testable, so everything outbound
    passes `_hard_split` on the way to the wire, where an astral character —
    most emoji — is re-counted as the two units Discord will charge for it.

*   **The reader loop must not block on Discord.** Answer text is buffered and
    posted once, at `turn_end`, so the only Discord calls on the event path are
    the rare ones (errors, notices, the rollover question). A stalled Discord
    API therefore cannot stall the core: at worst this client's subscriber
    queue overflows, the core drops it, and it reconnects and replays by seq.
"""

import argparse
import asyncio
import io
import json
import logging
import re
import secrets
import sys
import time
from urllib.parse import quote

import aiohttp

try:
    import discord
    from discord import app_commands
except ImportError:                                    # pragma: no cover
    print("❌ discord.py is not installed.\n"
          "   .venv/bin/pip install -r requirements.txt", file=sys.stderr)
    raise SystemExit(1)

import logging_setup
import paths
from chunker import chunk_discord_text
import config as configlib
from config import load_config
from core import PROTOCOL_VERSION
# Imported rather than spelled again here: the key this client reads out of a
# call's arguments is the one tools.py puts into every schema, and two copies
# of that string would drift the first time either side was renamed.
from tools import REASON_KEY

logger = logging.getLogger("letclaw.discord")

DISCORD_LIMIT = 2000            # per message, in UTF-16 code units
DEFAULT_IDLE_DETACH_MIN = 60
DEFAULT_MAX_LINES = 17
# A tool line is a margin note, so it has to fit on one. Past this the model
# wrote a sentence where it was asked for a phrase, and the rest is cut.
TOOL_LABEL_MAX = 110
TYPING_REFRESH_S = 8            # Discord expires a typing indicator after 10
RECONNECT_MIN_S = 1
RECONNECT_MAX_S = 30
# A link that stayed up this long was healthy; the next failure starts its
# backoff from scratch rather than from wherever the last one left off.
RECONNECT_RESET_S = 30
SWEEP_INTERVAL_S = 60
DENY_QUIET_S = 600              # one refusal per stranger per 10 minutes
READY_TIMEOUT_S = 10
# How long a call to the core's HTTP side waits. The short one is for calls
# somebody is sitting in front of — an autocomplete, the digest after a
# /session switch — where a late answer is worth little more than no answer;
# Discord's own autocomplete deadline is 3s, so 5 is already generous. The
# long one is for bookkeeping nothing is blocked on, which can afford to be
# patient. These were five bare literals before, which is why the two reads of
# the same endpoint could differ without anyone deciding that they should.
CORE_INTERACTIVE_S = 5
CORE_BOOKKEEPING_S = 10
# How long the startup session-rename check keeps knocking while nothing is
# listening on the core's port. serve.sh starts the bot 2 s after the core,
# but the core binds only once it has restored every session, and at boot that
# took 15 s (it waits on its ssh forwards). Asking once, at 2 s, found the
# port closed and skipped the check for the whole life of the process.
CORE_STARTUP_WAIT_S = 120
# Logging in to Discord when the network is not there yet: the first wait, and
# the cap the doubling stops at. At boot the bot can start before DNS works;
# giving up then left the core running with no bot for four days, because
# serve.sh only exits — and systemd only restarts it — when the core does.
LOGIN_RETRY_FIRST_S = 5
LOGIN_RETRY_MAX_S = 300
# How long the link waits, once the socket is done, for the queued tail of an
# answer to finish posting. Long enough for a handful of Discord sends at a
# second each; short enough that a wedged handler cannot hold up a reconnect.
DRAIN_GRACE_S = 20
# Queue depth at which the backlog is worth a line in the log. Not a cap:
# capping would reintroduce the blocking this queue exists to remove.
QUEUE_WARN_AT = 50
# Grace on top of the core's own rollover-question timeout before this side
# stops treating a bare yes/no as an answer to it. Covers the round trip, so a
# genuine last-second answer is not thrown away here.
ASK_SLACK_S = 5
# Used when the core's rollover_ask carries no timeout_s. Anything finite beats
# the old behaviour, which was to wait for ever.
DEFAULT_ASK_TIMEOUT_S = 120
# Which session name each channel was last given, so a channel renamed
# while the bot was down is still recognised as the same channel.
NAMES_FILE = paths.resolve("state/discord_names.json")
# An explicit channel → session map, set by /session. Unlike NAMES_FILE it is
# user intent: a channel pointed at another session stays pointed there until
# told otherwise, and the auto-naming rename logic must not touch it.
MAPS_FILE = paths.resolve("state/discord_session_map.json")

YES = {"y", "yes"}
NO = {"n", "no"}

# Every command word the bot understands, including the ones it answers itself.
# Used to tell a real command from a message that merely opens with the
# alternative prefix — see ALT_PREFIX.
COMMAND_WORDS = {
    "info", "model", "new", "rollover", "clear", "behavior", "stop",
    "reload", "restart", "session", "help", "commands", "quit", "exit",
    "reasoning", "digest", "skills",
}
# Discord's own client captures a leading "/" into its slash-command picker, and
# with no application commands registered the message can end up never being
# sent at all. So "!" works too. It is accepted only in front of a word from
# COMMAND_WORDS, which leaves "!!!" and "!important" to reach the model as the
# ordinary text they are. ("@bot /model …" also works — once the mention is
# stripped the "/" is no longer what Discord saw at position 0.)
ALT_PREFIX = "!"

HELP = (
    "**letsClaw** — I hold one conversation per channel; the core keeps it "
    "when I restart.\n"
    "`!info` context and recent history · `!model [name]` list or switch\n"
    "`!clear` forget the conversation · `!rollover` archive it and carry a "
    "handoff forward\n"
    "`!new` **wipe everything**, archives included · `!behavior` the loaded "
    "behavior files\n"
    "`!skills [name]` the skills on offer, or one skill's SKILL.md\n"
    "`!stop` interrupt the turn in progress · `!reload` re-read config.yaml · "
    "`!restart` restart the core process (I am a separate process and stay "
    "up)\n"
    "`!session [name]` this channel's session — set, show, or `auto`\n"
    "`!digest` digest mode report · `!digest off` / `!digest collapse` choose · "
    "`!digest expand` undo the last collapse\n"
    "`!help` this\n"
    "_`/` works too, but Discord's own command picker often eats it before it "
    "is sent — `!` or `@me /command` always gets through._"
)


# ---- text on the way out ---------------------------------------------------


def _utf16_len(text):
    """What Discord will charge for `text`: astral characters count as two."""
    return sum(2 if ord(c) > 0xFFFF else 1 for c in text)


def _hard_split(text, limit=DISCORD_LIMIT):
    """Last-resort cut at the real wire limit.

    The chunker has already done the readable splitting in code points. This
    only ever fires on text an astral character pushed over the edge, and it
    cuts bluntly on purpose — there is no good place left to be clever.
    """
    if _utf16_len(text) <= limit:
        return [text]
    out, buf, size = [], [], 0
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        if size + width > limit:
            out.append("".join(buf))
            buf, size = [], 0
        buf.append(ch)
        size += width
    if buf:
        out.append("".join(buf))
    return out


async def _followup(interaction, text, *, file=None, filename="answer.md"):
    """followup.send under the same wire limit say() enforces. False if refused.

    chunk_discord_text measures code points; Discord counts UTF-16 units, so
    an emoji-dense chunk can be comfortably under 2000 characters and over
    2000 units — a 400, and the message is simply gone. say() runs every piece
    through _hard_split for exactly that reason; the interaction paths sent
    straight to followup.send and did not, and swallowed the refusal besides.

    The file rides with the last piece, so the note explaining it is already up.
    """
    pieces = _hard_split(text) if text else [text]
    sent = True
    for i, piece in enumerate(pieces):
        last = i == len(pieces) - 1
        try:
            if file is not None and last:
                await interaction.followup.send(
                    piece, file=discord.File(file, filename=filename))
            else:
                await interaction.followup.send(piece)
        except discord.HTTPException as e:
            logger.warning("Discord refused a followup (%s)", e)
            sent = False
    return sent


async def _send_in_chunks(text, max_lines, send, attach, what="answer"):
    """Post `text` in as many messages as it takes; attach the lot if one is refused.

    The one loop both post paths run — the channel's (`say`, falling back to
    `_attach_answer`) and the interaction's (`_followup`, falling back to a
    `_followup` carrying the file). It was written out twice, and the two
    copies drifted: each held its own slice of the old `max_messages` cap and
    the slices were off by one, so the slash path posted one message more than
    the channel path did. Removing the cap deleted that disagreement but not
    the thing that produced it, which is why this exists.

    `send` and `attach` are the two things that genuinely differ between the
    callers, so they are the arguments: everything a caller does to put one
    message up, and everything it does when Discord will not take one. Both
    sinks already report a refusal by returning False rather than raising, and
    this relies on that — past a refusal the remaining chunks would go missing
    in silence, so the whole text goes up unchunked (Markdown intact) behind a
    line saying which message it stopped at.
    """
    chunks = chunk_discord_text(text, max_chars=DISCORD_LIMIT,
                                max_lines=max_lines)
    for i, chunk in enumerate(chunks):
        if not await send(chunk):
            await attach(f"_…Discord refused message {i + 1} of "
                         f"{len(chunks)}; the full {what} is attached._")
            return


def _load_json(path, what, consequence):
    """One of this bot's two small JSON state files, or {} if it cannot be read.

    Absent is the ordinary first-run case and says nothing; unparseable is
    damage and says so. The distinction matters because the next save
    overwrites the file either way, so this log line is the only evidence that
    anything was lost — which is why `consequence` is a caller's argument
    rather than one generic sentence: what losing the name map costs is not
    what losing the session map costs, and the person reading the log is the
    one who has to decide whether to care.
    """
    try:
        return json.loads(path.read_text())
    except OSError:
        return {}
    except ValueError as e:
        logger.warning("the %s at %s is unreadable (%s); %s",
                       what, path, e, consequence)
        return {}


def _save_json(path, data, what):
    """Atomically, because a torn state file reads as damage on next start.

    A failure here is logged and swallowed: both callers are saving a
    convenience, and neither has anything useful to do about it.
    """
    try:
        paths.atomic_write(path, json.dumps(data, indent=1))
    except OSError as e:
        logger.warning("could not save the %s: %s", what, e)


def _mention_summary(settings):
    mode = settings.mention_only
    if mode is True:
        return "mention-only"
    if mode is False:
        return "all messages"
    return f"mention-only ({mode}list of {len(settings.mention_list)})"


def _one_line(text):
    """Italics do not survive a newline in Discord; notices are one line."""
    return " ".join(str(text or "").split())


def _tool_reason(arguments):
    """The `reason` the model put in a call's arguments, or None.

    Dug out of the argument JSON rather than carried as its own event field:
    the core already sends the whole of it, and one client wanting one key
    out of it is not a reason to widen the protocol. A call cut off
    mid-arguments does not parse, which is what the None is for.
    """
    try:
        args = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return None
    reason = args.get(REASON_KEY) if isinstance(args, dict) else None
    return reason if isinstance(reason, str) and reason.strip() else None


class _ToolMark:
    """One tool round's line in the answer being built.

    A mutable segment rather than a finished string, because the call and its
    result arrive as two events and the result only adds the size to a line
    the call already placed. The bridge holds the object itself, not an index
    into self.answer — which is what lets _hello reslice that list on a replay
    without losing track of the line a late tool_result belongs to.
    """

    __slots__ = ("label", "size")

    def __init__(self, label):
        self.label = label
        self.size = None

    def __str__(self):
        # Discord's subtext: small and grey, so a turn that ran nine commands
        # reads as an answer with a margin note per step rather than as a log
        # with an answer somewhere in it.
        done = f" ↳ {self.size:,} chars" if self.size is not None else ""
        return f"-# ⚙️ {self.label}{done}"


# ---- config ----------------------------------------------------------------


class Settings:
    """The `discord:` section, parsed once and validated loudly.

    A bad value is a startup error rather than a surprise three hours into a
    conversation. Almost nothing is looked up again at runtime — the exception
    is the allowlist, which `refresh_security` re-reads on /reload because an
    allowlist that cannot be narrowed without a restart is not an allowlist.
    """

    def __init__(self, config):
        blob = config.get("discord") or {}
        core_cfg = config.get("core") or {}
        # Which file this came from, so a reload re-reads the same one rather
        # than the default path. main() fills it in from --config; None means
        # the default, which is what load_config() does with it anyway.
        self.config_path = None

        # Absent means enabled, so a config that never had the key is
        # unaffected. serve.sh reads the same flag before launching; a bot
        # started by hand (run_discord.sh) must refuse it too, or the flag
        # would only half-work.
        self.enabled = blob.get("enabled", True) is not False
        self.token = str(blob.get("token") or "").strip()
        self.core = self._core_url(blob.get("core"), core_cfg)
        # The bot loads the same config.yaml as the core, so the shared secret
        # is already here; `core_token` overrides it for a bot on another host.
        self.core_token = str(blob.get("core_token")
                              or core_cfg.get("token") or "").strip()

        self._read_security(blob)
        # Name sessions after the server and channel instead of the snowflake.
        # See _resolve_session for what happens when a channel is renamed under
        # a session that already exists.
        self.auto_names = bool(blob.get("auto_names", True))
        # 0 means never: the channel stays attached for the life of the bot, so
        # a turn run from the WebUI still reaches Discord and there is no idle
        # re-attach to get a session's name wrong. An explicit None/"" (key
        # absent) is the default, not 0.
        raw_idle = blob.get("idle_detach_min")
        self.idle_detach_min = (DEFAULT_IDLE_DETACH_MIN if raw_idle in (None, "")
                                else int(raw_idle))
        self.max_lines = max(1, int(blob.get("max_lines") or DEFAULT_MAX_LINES))
        # Absent means on. Off still collapses the blank the round leaves
        # behind — that is a bug, not a feature anyone turns off — and only
        # drops the line naming what ran. See ChannelBridge._tool_call.
        self.show_tools = blob.get("show_tools", True) is not False

    def _read_security(self, blob):
        """Who may talk to the bot, and where it has to be addressed.

        The three keys that decide access, read in one place because they are
        also the three that have to be re-read on a reload.
        """
        self.users = self._snowflakes(blob.get("users"))
        self.mention_only = self._mention_mode(blob.get("mention_only", True))
        self.mention_list = [self._matcher(c) for c in
                             (blob.get("mention_list") or [])]

    def refresh_security(self):
        """Re-read the allowlist from config.yaml. True if it was re-read.

        /reload has to be able to take someone's access away. It could not:
        this object is parsed once at startup and shared by every bridge, so
        removing a snowflake from discord.users and reloading changed nothing
        — the bot even rendered "♻️ config reloaded" — and that person kept an
        unconfined shell on this host until the process was restarted.
        AGENT.md lists the keys that need a restart and promises the rest
        reload live; the allowlist is the part of that promise that matters
        most, so if that list ever grows these three keys are not what it
        should grow by.

        Only the access keys are touched. The token, the core URL and the
        posting limits are left exactly as they were: this runs on an event
        from the core, and quietly re-pointing a live bot at another core on
        the strength of one is not something a reload should do.

        Fails closed. A config.yaml that will not parse — half-saved, a tab
        where a space belongs — keeps the allowlist already in force. Widening
        it on a syntax error would be the wrong way to be wrong.
        """
        before = len(self.users)
        try:
            config = load_config(self.config_path)
            blob = config.get("discord") or {}
        except Exception as e:
            logger.warning("the allowlist was NOT reloaded (%s: %s) — keeping "
                           "the %d user(s) already in force",
                           type(e).__name__, e, before)
            return False
        self._read_security(blob)
        logger.info("allowlist reloaded: %d user(s), was %d — %s",
                    len(self.users), before, _mention_summary(self))
        if not self.users:
            logger.warning("discord.users is now empty — every message will "
                           "be refused until it is filled in again")
        return True

    @staticmethod
    def _core_url(raw, core_cfg):
        """Accept ws:// or http://, or build one from the core's own bind/port."""
        if not raw:
            # The wildcard substitution and the valueless-bind fallback were
            # worked out here first; they live in config.py now so the terminal
            # client gets them too, which it had not been.
            return configlib.core_url(core_cfg, "ws")
        url = str(raw).strip().rstrip("/")
        if url.startswith("http://"):
            return "ws://" + url[len("http://"):]
        if url.startswith("https://"):
            return "wss://" + url[len("https://"):]
        return url

    @staticmethod
    def _mention_mode(raw):
        """true | false | "white" | "black"."""
        if isinstance(raw, bool):
            return raw
        mode = str(raw).strip().lower()
        if mode in ("white", "black"):
            return mode
        logger.warning("discord.mention_only: %r is not true, false, white or "
                       "black — treating it as true", raw)
        return True

    @staticmethod
    def _matcher(raw):
        """One mention_list entry: a snowflake, "channel", or "server/channel"."""
        text = str(raw).strip().lstrip("#")
        if text.isdigit():
            return int(text)
        return text.lower()

    def lists(self, channel, guild):
        """Whether this channel is named in mention_list.

        Entries match by snowflake, by channel name, or by "server/channel"
        when two servers share a channel name — compared as slugs, so
        "#Ptolemy-Translation" and "ptolemy-translation" are the same thing.
        """
        name = slugify(getattr(channel, "name", ""))
        qualified = f"{slugify(getattr(guild, 'name', ''))}/{name}"
        for entry in self.mention_list:
            if isinstance(entry, int):
                if entry == getattr(channel, "id", None):
                    return True
                continue
            if "/" in entry:
                server, _, chan = entry.partition("/")
                if f"{slugify(server)}/{slugify(chan)}" == qualified:
                    return True
            elif slugify(entry) == name:
                return True
        return False

    def needs_mention(self, channel, guild):
        """Must the bot be addressed to answer in this channel?

        true/false decide it outright. "white" means the rule applies only to
        the channels in mention_list; "black" means it applies everywhere
        except them. DMs never need a mention and never reach here.
        """
        if self.mention_only is True or self.mention_only is False:
            return self.mention_only
        listed = self.lists(channel, guild)
        return listed if self.mention_only == "white" else not listed

    @staticmethod
    def _snowflakes(raw):
        """Discord ids, however YAML happened to render them."""
        out = set()
        for item in raw or []:
            try:
                out.add(int(str(item).strip()))
            except ValueError:
                logger.warning("discord.users: %r is not a snowflake — ignored", item)
        return out

    def check(self):
        """Fatal problems first, then the ones worth shouting about."""
        if not self.enabled:
            raise ValueError(
                "discord.enabled is false — the bot is switched off in "
                "config.yaml. Set it to true to run, or flip it back to "
                "false when you are done so serve.sh leaves it off.")
        if not self.token:
            raise ValueError(
                "discord.token is not set — create a bot at "
                "https://discord.com/developers/applications, copy its token "
                "into config.yaml under discord.token, and switch on the "
                "Message Content Intent while you are there")
        if not self.users:
            logger.warning("discord.users is empty — every message will be "
                           "refused. Add the snowflake IDs allowed to talk to "
                           "this bot.")


def slugify(text):
    """A Discord name as a session name: lowercase, no spaces, no surprises.

    Apostrophes are dropped rather than turned into a separator, so "Dudu's
    Den" reads as `dudus-den` and not `dudu-s-den`. Underscores survive because
    channels genuinely use them (#analysis_11c).
    """
    text = re.sub(r"['‘’]", "", str(text or "").lower())
    text = re.sub(r"[^a-z0-9_]+", "-", text)
    return text.strip("-")


def auto_session_name(channel, guild):
    """`<server>-<channel>`, which is unique across servers and stays readable.

    Channel names alone collide — two servers both having #general is the
    normal case, not the exceptional one — and a collision would silently
    merge two conversations into one session.
    """
    name = f"{slugify(getattr(guild, 'name', ''))}-{slugify(getattr(channel, 'name', ''))}"
    name = re.sub(r"-{2,}", "-", name).strip("-")
    # The core refuses a name over 64 characters, and a trailing dash from the
    # cut would be untidy in the sidebar.
    return name[:64].rstrip("-") or f"discord-{channel.id}"


def session_for(channel, guild, user_id):
    """Discord identity → core session name.

    Snowflakes, never names: a channel renamed in Discord keeps its
    conversation. A thread's `channel.id` is the thread's own id, so threads
    fall out of this with no special case.

    Takes the pieces rather than a message, because a slash command arrives as
    an Interaction and must land on the very same session a typed message would.
    """
    if guild is None:
        return f"discord-dm-{user_id}"
    return f"discord-{channel.id}"


def session_name(message):
    return session_for(message.channel, message.guild, message.author.id)


# ---- deciding what to do with an inbound message ---------------------------


def _is_reply_to_me(message, me):
    ref = getattr(message, "reference", None)
    resolved = getattr(ref, "resolved", None) if ref else None
    # Duck-typed rather than an isinstance check: a message Discord could not
    # resolve comes back as None or as a DeletedReferencedMessage, and neither
    # carries an `author` — which is the whole question being asked here.
    # Either way it counts as "not addressed": a mention always works, and
    # guessing the other way would have the bot answer messages never meant
    # for it.
    author = getattr(resolved, "author", None)
    return getattr(author, "id", None) == me.id


def _strip_mentions(content, me):
    return re.sub(rf"<@!?{me.id}>", " ", content or "").strip()


def _command_body(text):
    """The command in `text` without its prefix, or None if it is not one.

    "/" always counts, so an unknown "/foo" still earns the "unknown command"
    reply rather than being quietly asked of the model. "!" counts only in
    front of a real command word, so ordinary text keeps working.
    """
    if text.startswith("/"):
        return text[1:]
    if text.startswith(ALT_PREFIX):
        body = text[len(ALT_PREFIX):]
        if body.partition(" ")[0].strip().lower() in COMMAND_WORDS:
            return body
    return None


def classify(message, settings, me):
    """What to do with one inbound message: (action, text).

    ignore — not for us, and we say nothing at all
    deny   — addressed to us by someone who is not on the allowlist
    text   — go ahead; `text` is the message with our own mention removed

    Split out from the bot so the gate can be tested against fake messages
    without a token, a gateway or a network.
    """
    if message.author.bot:
        # Includes this bot's own messages. Two letsClaw bots in one channel
        # would otherwise talk to each other until someone pulled the plug.
        return "ignore", ""

    is_dm = message.guild is None
    addressed = is_dm or me in message.mentions or _is_reply_to_me(message, me)

    if message.author.id not in settings.users:
        # Only answer a stranger who was actually talking to us; a channel the
        # bot merely sits in should not get a refusal for every passing message.
        return ("deny", "") if addressed else ("ignore", "")

    if not is_dm and settings.needs_mention(message.channel, message.guild) \
            and not addressed:
        return "ignore", ""

    text = _strip_mentions(message.content, me)
    return ("text", text) if text else ("ignore", "")


# ---- one socket to the core ------------------------------------------------


class CoreLink:
    """One WebSocket to the core, for one session.

    Reconnects on its own with backoff and resumes by `last_seq`, so a core
    restart, a dropped link or an overflow disconnect costs nothing that the
    Discord side has to know about.
    """

    def __init__(self, url, session, http, *, token=None, model=None,
                 on_event=None, on_drop=None):
        self.url = url
        self.session = session
        self.http = http
        self.token = token
        self.model = model
        self.on_event = on_event
        # Called with no arguments each time the socket goes away, before the
        # reconnect. The reconnect itself costs the Discord side nothing — but
        # any state it set from an event and clears on a later one does need
        # to hear about the gap. See ChannelBridge.dropped.
        self.on_drop = on_drop
        # Two counters, because "read off the socket" and "dealt with" are not
        # the same instant and only one of them is safe to resume from. The
        # reader advances last_seq as frames arrive — it is what says the link
        # is keeping up. handled_seq moves only once on_event has returned, and
        # it alone goes on the wire: an event whose handler was cut short
        # (DRAIN_GRACE_S expiring in the middle of a long _post_answer) has not
        # been dealt with, and asking the core to resume past it loses the rest
        # of an answer with no sign that anything went missing.
        self.last_seq = 0
        self.handled_seq = 0
        self.last_used = time.monotonic()
        self.ws = None
        self._task = None
        self._ready = asyncio.Event()
        self._closing = False

    # -- lifecycle --

    def start(self):
        self._task = asyncio.create_task(self._run(), name=f"link:{self.session}")

    async def close(self):
        self._closing = True
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    def touch(self):
        self.last_used = time.monotonic()

    async def wait_ready(self, timeout=READY_TIMEOUT_S):
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # -- the connection --

    def _endpoint(self):
        # safe="" — quote() leaves "/" alone by default, and a session name is a
        # query value, not a path. Aliases already refuse a slash; this is what
        # makes that a policy rather than the only thing holding the URL together.
        url = (f"{self.url}/ws?session={quote(self.session, safe='')}"
               # handled_seq, not last_seq: see the two counters in __init__.
               f"&last_seq={self.handled_seq}"
               # The thinking text is never shown in Discord, so there is no
               # reason to ship it: the core withholds it and sends only the
               # running token count, which nothing here draws either.
               "&reasoning=0")
        if self.model:
            url += f"&model={quote(str(self.model))}"
        return url

    async def _run(self):
        delay = RECONNECT_MIN_S
        while not self._closing:
            started = time.monotonic()
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("session %s: link to the core failed (%s: %s)",
                               self.session, type(e).__name__, e)
            self._ready.clear()
            self.ws = None
            if self.on_drop is not None:
                # The socket is gone; whoever is rendering this session needs
                # to know before the reconnect, not after it. Guarded because
                # a raise here would end the reconnect loop outright.
                try:
                    await self.on_drop()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("session %s: drop handler failed",
                                     self.session)
            if self._closing:
                break
            if time.monotonic() - started >= RECONNECT_RESET_S:
                delay = RECONNECT_MIN_S
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_S)

    async def _connect_once(self):
        headers = ({"Authorization": f"Bearer {self.token}"} if self.token else {})
        async with self.http.ws_connect(self._endpoint(), heartbeat=20,
                                        headers=headers) as ws:
            self.ws = ws
            self._ready.set()
            logger.info("session %s: attached to the core", self.session)
            # Events go to a queue, not straight to on_event. Awaiting the
            # handler inside this loop meant the socket went unread for as
            # long as the handler ran, and posting a long answer takes about a
            # second per Discord message. Two things follow, both measured:
            #
            #   * the core's Subscriber queue is bounded at 2000 and drops a
            #     client that fills it ("dropping a client that could not keep
            #     up", server.py), so a long enough answer gets the link closed
            #     out from under the bot that is still posting it;
            #   * the bot does not notice a close until the handler returns.
            #     Live on 2026-10-14 the core logged "client left" at 12:06:56
            #     and the bot only saw it at 12:07:04 — eight seconds deaf, and
            #     submit()'s False return is discarded, so anything typed in
            #     that window was dropped with no reply and no error.
            #
            # (The heartbeat is *not* the mechanism, despite the obvious story:
            # under aiohttp 3.14 both ends reset their heartbeat on incoming
            # bytes at the transport layer, so a blocked reader still pongs. A
            # client blocked 45s through a silent link was measured surviving.)
            # The core states this rule for its own clients at server.py:386;
            # this is the same rule, applied on this side.
            queue = asyncio.Queue()
            drain = asyncio.create_task(self._drain(queue),
                                        name=f"drain:{self.session}")
            try:
                async for msg in ws:
                    if msg.type is not aiohttp.WSMsgType.TEXT:
                        continue
                    try:
                        event = msg.json()
                    except ValueError:
                        logger.debug("session %s: malformed event ignored", self.session)
                        continue
                    seq = event.get("seq")
                    if isinstance(seq, int):
                        self.last_seq = max(self.last_seq, seq)
                    if self.on_event is None:
                        continue
                    queue.put_nowait(event)
                    if queue.qsize() == QUEUE_WARN_AT:
                        logger.warning("session %s: %d events waiting to post — "
                                       "Discord is slower than the core is "
                                       "generating", self.session, QUEUE_WARN_AT)
            finally:
                # The reader stopping is not a reason to drop messages already
                # in hand, so the tail of an answer gets a bounded grace to
                # land. A cancel (close(), shutdown) skips the wait and goes
                # straight to the inner finally, which is what a cancel means.
                try:
                    await asyncio.wait_for(queue.join(), timeout=DRAIN_GRACE_S)
                except asyncio.TimeoutError:
                    # qsize() alone undercounts by one and reads as "giving up
                    # on 0 events" in the usual case: the event the handler is
                    # stuck inside was dequeued before it was handed over. It
                    # is the one that matters, so say so, and say where the
                    # reconnect will pick up — which is before it, not after.
                    logger.warning("session %s: giving up on the event in hand "
                                   "and %d more queued — the handler did not "
                                   "finish within %ss; resuming from seq %d",
                                   self.session, queue.qsize(), DRAIN_GRACE_S,
                                   self.handled_seq)
                finally:
                    drain.cancel()
        logger.info("session %s: the core closed the connection", self.session)

    async def _drain(self, queue):
        """Hand queued events to on_event, one at a time and in order.

        A task of its own so the reader never waits on Discord. One handler
        and one queue, so events still arrive in the order the core sent them
        — which matters: a `turn_end` that overtook its own `message` would
        clear the typing indicator before the answer appeared.
        """
        while True:
            event = await queue.get()
            try:
                await self.on_event(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                # One unrenderable event must never take down the stream.
                logger.exception("session %s: could not handle %r",
                                 self.session, event.get("t"))
            else:
                # Only now is this event dealt with. A handler that raised is
                # not: the answer it was posting is still half-posted, and the
                # replay on the next attach is the only thing that can finish
                # it. Same for a cancel, which never reaches here at all.
                seq = event.get("seq")
                if isinstance(seq, int):
                    self.handled_seq = max(self.handled_seq, seq)
            finally:
                queue.task_done()

    # -- sending --

    async def _send(self, payload):
        ws = self.ws
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_json(payload)
            self.touch()
            return True
        except Exception as e:
            logger.warning("session %s: send failed (%s)", self.session, e)
            return False

    async def submit(self, text, origin=None):
        return await self._send({"t": "submit", "text": text, "origin": origin})

    async def command(self, name, args="", request_id=None):
        # The id matters when a slash command is waiting on this particular
        # reply: the core echoes it back, which is how the answer finds its way
        # to the person who asked instead of only to the channel.
        return await self._send({"t": "command", "name": name, "args": args,
                                 "request_id": request_id or f"d{self.last_seq}"})

    async def stop(self):
        return await self._send({"t": "stop"})

    async def rollover_reply(self, request_id, yes):
        return await self._send({"t": "rollover_reply",
                                 "request_id": request_id, "yes": bool(yes)})


# ---- one channel ↔ one session ---------------------------------------------


class ChannelBridge:
    """Renders core events into a Discord channel.

    Holds only what the core does not: the answer accumulating this turn, the
    id of an unanswered rollover question, and the typing task. Everything else
    is replayed on attach.
    """

    def __init__(self, channel, link, settings, owner=None):
        self.channel = channel
        self.link = link
        self.settings = settings
        self.owner = owner              # the bot, for /info's "where" line
        self.answer = []
        self.pending_ask = None
        # monotonic deadline for pending_ask, mirroring the core's own — see
        # _ask and take_pending_ask.
        self.pending_ask_until = 0.0
        self.busy = False
        self._typing = None
        self._warned_proto = False
        # Set for the length of a replay, and cleared by the first text event
        # in it — see _hello for what that one event has to do differently.
        self._replay_first_text = False
        # How much of self.answer predates the replay in progress, so the
        # first replayed text can drop that and keep what the replay itself
        # has added. See _hello and _text.
        self._replay_base = 0
        # tool_call id → the _ToolMark its tool_result completes.
        self._tool_marks = {}
        # A tool round just ended: the next text run opens with the newlines
        # that sat around the <tool_call> block, and they are not an
        # intentional paragraph break. See _text.
        self._after_tool = False
        # The one-line digest marker, held from the digest_done that carries
        # it until the turn_end that posts it. Deliberately not cleared by
        # _reset_answer: _post_answer calls that on its way through, and
        # clearing it there would drop the marker a line before it is
        # posted. See _post_digest.
        self._digest = None
        # request_id → future, for a slash command awaiting its own reply.
        self.waiters = {}

    # -- outbound --

    async def say(self, text):
        """Post one chunk. False if Discord refused it.

        The return value matters on a long answer: without it a send that fails
        at message 40 of 65 drops the remaining 25 in silence, and the reader
        sees an answer that simply stops mid-sentence.

        Which is what happened anyway while only HTTPException was caught.
        That is Discord *answering* and saying no; a network that is simply
        gone surfaces through discord.py as an aiohttp error or a bare OSError,
        and a slow one as asyncio.TimeoutError. None of those are HTTPException,
        so they went straight past here, past handle(), and into _drain's
        catch-all — which logs and moves on. By then _post_answer has cleared
        self.answer, so there is nothing left to retry or to attach: the answer
        stops mid-sentence with not even an error posted. Returning False puts
        it back on the path that already exists for a refusal, which ends in
        the whole answer going up as a file.
        """
        for piece in _hard_split(text):
            try:
                await self.channel.send(piece)
            except (discord.HTTPException, aiohttp.ClientError, OSError,
                    asyncio.TimeoutError) as e:
                logger.warning("session %s: could not post a message "
                               "(%s: %s)", self.link.session,
                               type(e).__name__, e)
                return False
        return True

    def _reset_answer(self):
        """Nothing of the last turn survives into the next one."""
        self.answer.clear()
        self._tool_marks.clear()
        self._after_tool = False

    def _text(self, event):
        delta = event.get("delta") or ""
        if self._replay_first_text:
            # The first text event of a replay is not a delta to add to what
            # is already here: the core coalesces a whole run of text into one
            # turn_events entry holding the run's full text, so this *is*
            # everything said in that run, prefix included. Add it to the
            # prefix already in self.answer and the answer goes out with its
            # opening posted twice. Drop that prefix instead — but only it:
            # anything the replay itself has put down (a tool mark, when the
            # missed window opens on a call the model did not introduce) comes
            # after the prefix and belongs to this answer. Later replayed
            # entries are separate runs and append as usual.
            self._replay_first_text = False
            self.answer = self.answer[self._replay_base:]
        if self._after_tool:
            # The markup filter lifts the <tool_call> block out of the stream
            # and leaves the newlines that surrounded it, so a run that only
            # ever held a call forwards as whitespace. Posting that verbatim is
            # what put a blank gap in the middle of every multi-round answer.
            delta = delta.lstrip()
            if not delta:
                return
            self._after_tool = False
        self.answer.append(delta)

    def _tool_call(self, event):
        """Put the round's line in the answer, and close the gap it leaves.

        The line goes into self.answer rather than out as its own message:
        a turn that ran twenty commands would otherwise be twenty extra posts
        interleaved with the answer, and the ordering this client promises
        — text and tools in the order the core sent them — comes free from
        appending to the one list.

        `show_tools: false` turns the line off but not the trimming above and
        below it. A reader who does not want the steps narrated still does not
        want the hole they left.
        """
        self._after_tool = True
        # An id already on the books is this call coming round a second time:
        # a handler cut short mid-event leaves handled_seq where it was, so the
        # replay after the reconnect starts one event earlier than it needs to.
        # Drawing the line twice is the visible half of that; ignoring the
        # repeat keeps the mark the tool_result is still going to land on.
        if not self.settings.show_tools or event.get("id") in self._tool_marks:
            return
        label = _one_line(_tool_reason(event.get("arguments"))
                          or event.get("name") or "tool")
        if len(label) > TOOL_LABEL_MAX:
            label = label[:TOOL_LABEL_MAX - 1].rstrip() + "…"
        self._trim_tail()
        if self.answer:
            self.answer.append("\n\n")
        mark = _ToolMark(label)
        self._tool_marks[event.get("id")] = mark
        self.answer.extend((mark, "\n\n"))

    def _tool_result(self, event):
        """Stamp the size onto the line its call put down.

        A mark with no size never got one — a cancelled turn, or a reconnect
        whose missed window opened after the call — and prints without the
        tail rather than claiming a result that never came back.
        """
        mark = self._tool_marks.pop(event.get("id"), None)
        if mark is not None and isinstance(event.get("size"), int):
            mark.size = event["size"]

    def _trim_tail(self):
        """Drop trailing whitespace from the answer so far, segment by segment.

        Only the string segments: a _ToolMark at the end is a line, not
        spacing, and two calls in one round sit one blank line apart like
        everything else here.
        """
        while self.answer and isinstance(self.answer[-1], str):
            trimmed = self.answer[-1].rstrip()
            if trimmed:
                self.answer[-1] = trimmed
                return
            self.answer.pop()

    async def _post_answer(self):
        text = "".join(str(seg) for seg in self.answer).strip()
        self._reset_answer()
        if not text:
            # A cancelled turn that got nowhere. The notice or error that
            # explains it has already gone out on its own. A turn that ran
            # tools and then stopped is no longer empty — the marks are the
            # answer, and where it got to is worth posting.
            return
        await self._post_text(text)

    async def _post_digest(self):
        """The collapsed turn's one-line marker, after the answer.

        The headline the WebUI folds the full digest behind, and nothing
        more: Discord has no folding, and the full text at the end of every
        collapsed turn pushed the conversation off the screen. The
        working-out is one /digest expand away, and the journal the digest's
        pointer names keeps the untruncated copy either way.
        """
        line, self._digest = self._digest, None
        if line:
            await self.say(line)

    async def _post_text(self, text):
        """Post text to the channel under the channel's own limits.

        Both the model's answer and a command's reply come through here, so the
        refused-send check and the attach-the-whole-thing fallback apply to each
        in the same way. They did not: this path used to chunk and send with no
        look at say()'s result, so a refusal at chunk 12 of 40 dropped the
        remaining 28 in silence.

        Every chunk goes out, however many. There was a cap — `discord.max_messages`,
        which posted the opening and filed the rest as answer.md — and it was
        removed: the real bound is the context window, which already limits how
        much there is to post, and filing the tail turned a readable thread into
        a download at exactly the length that most needed reading. A long burst
        is throttled rather than dropped (discord.py waits out a 429 and
        retries), and a send Discord genuinely refuses still lands in the
        attachment path, so nothing is lost by letting the answer run.
        """
        await _send_in_chunks(text, self.settings.max_lines, self.say,
                              lambda note: self._attach_answer(text, note))

    async def _attach_answer(self, text, note):
        """Put the whole answer up as answer.md, unchunked so the Markdown is
        intact. The one path that cannot lose part of a long answer."""
        try:
            data = io.BytesIO(text.encode("utf-8"))
            await self.channel.send(note, file=discord.File(data, filename="answer.md"))
        except (discord.HTTPException, aiohttp.ClientError, OSError,
                asyncio.TimeoutError) as e:
            # The same widening as say(): this is the last-resort path, and a
            # dead socket here must leave a line in the channel, not an
            # exception for _drain to swallow.
            logger.warning("session %s: could not attach the answer (%s: %s)",
                           self.link.session, type(e).__name__, e)
            await self.say("_…the rest of the answer would not upload._")

    def take_pending_ask(self):
        """The outstanding rollover question's id, cleared as it is handed over.

        None when there is none, or when the core's deadline for it has passed
        — an expired question is not outstanding, and a yes/no arriving after
        it should be read as what the person actually meant.
        """
        if not self.pending_ask:
            return None
        if time.monotonic() > self.pending_ask_until:
            logger.info("session %s: the rollover question timed out; "
                        "treating this as an ordinary message",
                        self.link.session)
            self.pending_ask = None
            return None
        request_id, self.pending_ask = self.pending_ask, None
        return request_id

    # -- the link went away --

    async def dropped(self):
        """The socket to the core is gone (CoreLink is about to reconnect).

        `busy` and the typing indicator go up on `turn_start` and come down on
        `turn_end`. A drop between the two means `turn_end` is delivered to a
        socket that no longer exists, so without this both stayed up for good:
        the "…is typing" animation re-poked Discord every few seconds for the
        life of the process, and every message typed in the channel was
        refused with "a turn is already running" — for a turn that had long
        since finished, or had never been running here at all. Only a bot
        restart cleared it.

        The half-built answer is kept, not dropped: the core replays what this
        client missed on reattach, and _hello is where the real state returns.
        """
        if self.busy or self._typing is not None:
            logger.info("session %s: link dropped mid-turn — releasing the "
                        "channel until it reattaches", self.link.session)
        self.busy = False
        self._stop_typing()

    # -- typing --

    def _start_typing(self):
        self._stop_typing()
        self._typing = asyncio.create_task(self._typing_loop())

    def _stop_typing(self):
        if self._typing is not None:
            self._typing.cancel()
            self._typing = None

    async def _typing_loop(self):
        """Hold the indicator up for as long as the turn runs.

        Refreshed rather than held open in a context manager: a turn can run for
        hours, and a cancellable loop is easier to reason about than a context
        manager parked on an event.
        """
        try:
            while True:
                try:
                    await self.channel.typing()
                except Exception:
                    return          # lost permissions, or Discord is unhappy
                await asyncio.sleep(TYPING_REFRESH_S)
        except asyncio.CancelledError:
            pass

    # -- events --

    async def handle(self, event, replayed=False):
        t = event.get("t")
        if t == "hello":
            await self._hello(event)
        elif t == "turn_start":
            self.busy = True
            self._reset_answer()
            self._start_typing()
        elif t == "text":
            self._text(event)
        elif t == "tool_call":
            self._tool_call(event)
        elif t == "tool_result":
            self._tool_result(event)
        elif t == "turn_end":
            self.busy = False
            self._stop_typing()
            await self._post_answer()
            await self._post_digest()
        elif t == "busy":
            await self.say(f"⏳ {_one_line(event.get('reason')) or 'mid-turn'}")
        elif t == "error":
            await self.say(f"⚠️ {_one_line(event.get('msg')) or 'something failed'}")
        elif t == "notice":
            # Only the levels that earn an interruption get posted; info stays quiet.
            mark = {"warn": "⚠️", "error": "❌"}.get(event.get("level"))
            if mark:
                await self.say(f"_{mark} {_one_line(event.get('text'))}_")
        elif t == "digest_done":
            # Held, not posted: the core emits this inside the turn, so it
            # arrives before turn_end, and this client posts nothing until
            # turn_end, holding the whole answer in self.answer. Posted where
            # it lands, the marker would sit above the answer the turn
            # produced. The digest_text the event carries is dropped — the
            # WebUI is the client that unfolds it.
            self._digest = (f"_🗜️ turn {event.get('turn_id')} collapsed "
                            f"to a {event.get('tokens')} tok digest_")
        elif t == "rollover_start":
            await self.say(f"_🔄 rolling over — {_one_line(event.get('reason'))}_")
        elif t == "rollover_done":
            text = event.get("handoff_text")
            if text:
                # The compaction summary: what the fresh window carries. say()
                # hard-splits past the 2000-unit wire limit, so a long handoff
                # is posted as a sequence of messages, not lost.
                await self.say(f"🧠 *handoff — what the new window carries:*\n{text}")
            await self.say(f"_✨ fresh window — {event.get('used')}/"
                           f"{event.get('budget')} tok_")
        elif t == "rollover_ask":
            await self._ask(event, replayed=replayed)
        elif t == "session_state":
            await self._state(event)
        elif t == "response":
            await self._response(event)

    async def _hello(self, event):
        if event.get("proto") != PROTOCOL_VERSION and not self._warned_proto:
            self._warned_proto = True
            await self.say(f"⚠️ the core speaks protocol {event.get('proto')}, "
                           f"this client speaks {PROTOCOL_VERSION} — update one.")
        # Anything that happened while this client was detached or
        # reconnecting. Flagged as a replay from here down, for the two events
        # that have to be read differently the second time around: text (see
        # handle) and rollover_ask (see _ask).
        self._replay_first_text = True
        self._replay_base = len(self.answer)
        try:
            for missed in event.get("missed") or []:
                await self.handle(missed, replayed=True)
        finally:
            # A replay with no text in it leaves the flag armed otherwise, and
            # the next live delta of the next turn would wipe the answer.
            self._replay_first_text = False
        if event.get("gap"):
            await self.say("_(some earlier output was missed while detached)_")
        # Authoritative in both directions, and applied after the replay above
        # because it describes the same instant the replay ends at. Only the
        # True half used to be here, so a reconnect could restore `busy` from
        # a replayed turn_start whose turn_end the core had already sent — and
        # nothing would ever clear it.
        if event.get("busy"):
            self.busy = True
            self._start_typing()
            await self.say("_⏳ a turn is already running in this session_")
        else:
            self.busy = False
            self._stop_typing()

    async def _ask(self, event, replayed=False):
        if replayed:
            # A question out of the replay buffer, not off the live wire. Its
            # deadline is counted from when it is handled, so a copy arriving
            # on a reconnect looks exactly as fresh as the real thing and
            # re-arms pending_ask for a question the core gave up on minutes
            # ago — after which the next bare "yes" in the channel is eaten as
            # an answer to it and never reaches the model.
            #
            # It is not re-posted either, deliberately: a question this side
            # will no longer accept an answer to is an invitation to type the
            # "yes" that gets dropped. The core's own "no answer — keeping the
            # session" notice is in the same replay and says how it ended.
            logger.info("session %s: a replayed rollover question (%s) is not "
                        "re-armed", self.link.session, event.get("request_id"))
            return
        self.pending_ask = event.get("request_id")
        try:
            timeout_s = float(event.get("timeout_s") or 0)
        except (TypeError, ValueError):
            timeout_s = 0.0
        # The core stops waiting after timeout_s and keeps the session; this
        # has to stop waiting too. It never did, so the id stayed pending for
        # the life of the bridge, and the next bare "yes" typed in the channel
        # — an answer to a person, or to the model — was eaten as a reply to a
        # question the core had forgotten hours earlier, with no turn run and
        # nothing said. The slack covers the round trip, so a genuine
        # last-second answer is not thrown away on this side.
        self.pending_ask_until = (time.monotonic() + timeout_s + ASK_SLACK_S
                                  if timeout_s > 0 else
                                  time.monotonic() + DEFAULT_ASK_TIMEOUT_S)
        await self.say(
            f"⚠️ Context at {event.get('used')}/{event.get('budget')} "
            f"({event.get('percent')}%). Roll over to a new session?\n"
            f"Reply **yes** or **no** — no answer in {event.get('timeout_s')}s "
            f"keeps it.")

    async def _state(self, event):
        what = event.get("what")
        if what == "cleared":
            note = "_🧹 history cleared_"
            if event.get("record"):
                note = f"_🧹 history cleared — what was said is in {event['record']}_"
            await self.say(note)
        elif what == "wiped":
            files = event.get("files") or 0
            await self.say(f"_🔥 everything wiped — conversation and "
                           f"{files} archive file(s)_")
        elif what == "model":
            await self.say(f"_🤖 now on {event.get('model')} — budget "
                           f"{event.get('budget')} tok_")
        elif what == "digest":
            # The broadcast is the announcement: the off/collapse reply is
            # ok-and-done, so the asker does not get a second line for it.
            own = event.get("set_by") == "you"
            await self.say(f"_📄 digest {'on' if event.get('on') else 'off'} — "
                           f"{'your choice, survives restarts' if own else 'following config'}_")
        elif what == "digest_expanded":
            await self.say(f"_📂 expanded turn(s) "
                           f"{', '.join(map(str, event.get('turns') or []))} — "
                           f"{event.get('messages', 0)} message(s) back from the journal_")
        elif what == "reloaded":
            # The core has re-read config.yaml; this process has to as well,
            # or the line below announces a reload that did not reach the one
            # setting on this side worth reloading. Every attached bridge gets
            # this event and so every bridge re-reads the file — the work is a
            # few milliseconds and the result is the same each time, which is
            # cheaper than teaching the bridges to elect one of their number.
            self.settings.refresh_security()
            await self.say(f"_♻️ config reloaded — {event.get('model')}, budget "
                           f"{event.get('budget')} tok_")
        elif what == "renamed":
            self._renamed(event)

    def _renamed(self, event):
        """A session rename arriving over the socket.

        The live socket follows the session, so nothing breaks right now — but
        the link's name is what a reconnect dials, and the core creates a
        session on an unknown name. A stale name would therefore reconnect to a
        fresh empty twin while the real conversation sits under the new name.
        Adopt the new name so a reconnect lands on this conversation.

        A rename the bot itself drove (a Discord channel rename) already moved
        _names, so it only consumes this channel's marker here. Any other
        rename is a WebUI one — user intent, like /session <name> — so the
        channel is bound to the new name in the /session map and keeps pointing
        at the same conversation under its new name.
        """
        new = event.get("session")
        if not new:
            return
        key = str(self.channel.id) if self.channel is not None else None
        # A bot-driven rename (a Discord channel rename) already moved _names.
        # Consume this channel's marker only when it names this rename, so a
        # WebUI rename interleaved with a pending bot rename does not eat the
        # marker meant for the bot's event.
        bot_drove = False
        if self.owner is not None and key is not None:
            if self.owner._bot_renames.get(key) == new:
                bot_drove = True
                del self.owner._bot_renames[key]
        if new == self.link.session:
            return                       # _bridge already adopted it
        logger.info("session %s renamed to %s — following",
                    event.get("was"), new)
        self.link.session = new
        if self.owner is not None and key is not None and not bot_drove \
                and self.owner._maps.get(key) != new:
            # A WebUI rename is user intent, exactly like /session <name>: bind
            # the channel to the new name so auto-naming and a restart do not
            # move it off the conversation (dialing the old name would create an
            # empty twin). Writing _names instead would make auto-naming rename
            # it straight back to the auto name on the next message.
            self.owner._maps[key] = new
            self.owner._save_maps()

    def render_response(self, event):
        """A command reply as text, or "" when a broadcast says it instead.

        Only the replies carrying something to show render. `/clear`, `/new`
        and `/model <name>` each broadcast a `session_state` or rollover event
        as well, and printing both would say everything twice.

        Separate from posting it, because a slash command renders the same
        reply into its own interaction rather than into the channel.
        """
        if not event.get("ok", True):
            return f"⚠️ {_one_line(event.get('error'))}"
        if "info" in event:
            info = event["info"]
            if self.owner is not None:
                # Which channel is bound to this session — so a session shared
                # by two channels reads as one on purpose.
                bound = [c for c, n in self.owner._maps.items()
                         if n == info.get("session")]
                info["where"] = (f"bound from channel {bound[0]}"
                                 if bound else "this channel's default")
            return _format_info(info, info.get("where"))
        if "behavior" in event:
            base = event.get("base") or ""
            behavior = event.get("behavior") or ""
            per_session = event.get("session_behavior") or ""
            if not (base or behavior or per_session or event.get("skills")
                    or event.get("memory")):
                return "_no behavior file loaded_"
            out = []
            if base:
                out.append(f"**Base behavior**\n{base}")
            if behavior:
                model = f" ({event['model']})" if event.get("model") else ""
                out.append(f"**Model behavior**{model}\n{behavior}")
            if per_session:
                where = f" ({event['session']})" if event.get("session") else ""
                out.append(f"**Session behavior**{where}\n{per_session}")
            if event.get("skills"):
                out.append(f"**Skills catalog**\n{event['skills']}")
            if event.get("memory"):
                out.append(f"**Curated memory**\n{event['memory']}")
            return "\n\n".join(out)
        if "skill_list" in event:
            skills = event["skill_list"]
            head = (f"🧰 **{len(skills)} skill(s)**" if event.get("skills_enabled")
                    else f"🧰 **skills are off** (skills.enabled) — {len(skills)} "
                         "on disk, none offered to the model")
            out = [head] + [f"{i}. `{r}`" for i, r in
                            enumerate(event.get("skill_roots") or [], 1)]
            out += [f"• **{k['name']}** — {k['description']}" for k in skills] \
                or ["_none found_"]
            out += [f"⚠️ `{w}`" for w in event.get("skill_warnings") or []]
            return "\n".join(out)
        if "skill_text" in event:
            return f"🧰 **{event['skill']}** — `{event['path']}`\n\n{event['skill_text']}"
        if "digest" in event:
            # Bare /digest: the read-only half. The off/collapse replies carry
            # nothing but ok — their line is the session_state broadcast.
            d = event["digest"]
            own = d.get("set_by") == "you"
            return (f"📄 digest **{'on' if d.get('on') else 'off'}** — "
                    f"{'your choice, survives restarts' if own else 'following config'}"
                    f" · {d.get('expandable', 0)} collapsed turn(s) to expand")
        if "expanded" in event and not event["expanded"].get("turns"):
            # The no-op half of /digest expand — a real expansion is announced
            # by its session_state broadcast, so this only sees the empty one.
            return "📄 nothing to expand — no collapsed turn in the window"
        if "configured" in event:
            listed = ", ".join(f"`{m}`" for m in event.get("configured") or [])
            return (f"🤖 current: **{event.get('current')}**\n"
                    f"📋 configured: {listed or '(none)'}")
        if "changed" in event:
            changed = event.get("changed") or []
            if not changed:
                return f"_♻️ {event.get('note') or 'nothing changed'}_"
            body = "\n".join(f"  {line}" for line in changed)
            return f"♻️ **config reloaded**\n```\n{body}\n```"
        return ""

    async def _response(self, event):
        # Claimed by the slash command that asked for it, which will render it
        # into its own reply — posting it to the channel too would duplicate it.
        waiter = self.waiters.pop(event.get("request_id"), None)
        if waiter is not None and not waiter.done():
            waiter.set_result(event)
            return
        text = self.render_response(event)
        if text:
            await self._post_text(text)

    async def run_command(self, name, args="", timeout=30):
        """Send a command and wait for its own reply. None if none came.

        The core answers a command to the asking client only, stamped with the
        request_id it was given — so this is just a matter of listening for the
        id it sent.
        """
        request_id = f"i{secrets.token_hex(6)}"
        future = asyncio.get_running_loop().create_future()
        self.waiters[request_id] = future
        try:
            if not await self.link.command(name, args, request_id=request_id):
                return None
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self.waiters.pop(request_id, None)

    async def close(self):
        self._stop_typing()
        await self.link.close()


def _format_info(info, where=None):
    used, budget = info.get("used") or 0, info.get("budget") or 0
    pct = (used * 100) // budget if budget else 0
    approx = "~" if info.get("estimated", True) else ""
    roll = info.get("rollover") or {}
    lines = [
        f"🤖 **{info.get('model')}** @ {info.get('base_url')}",
        # The core's version, dropped on a core too old to report one.
        *([f"🧠 letsClaw {info['version']}"] if info.get("version") else []),
        f"🆔 session `{info.get('session')}` (id `{info.get('session_id')}`)",
        f"💬 {info.get('messages')} messages",
    ]
    if where:
        lines.append(f"📍 {where}")
    lines.append(f"⚡ context {approx}{used}/{budget} tok ({pct}%) · "
                 f"{info.get('tools_tokens')} tok of tool schemas")
    # Only when it is bad news — see the same branch in chat.py. The reason
    # is dropped here: it names a local cache path, which means nothing to
    # whoever is reading this in a channel.
    tok = info.get("tokenizer") or {}
    if tok.get("calibrated") is False:
        lines.append(f"⚠️ counting with {tok.get('encoding')}, not cl100k_base — "
                     f"every token figure here is far cruder")
    if info.get("output_total") is not None:
        lines.append(f"📤 {info['output_total']} tok generated in this session")
    if info.get("input_total") is not None:
        # "≥" where the context line above uses "~": that one marks a guess,
        # this one a sum missing the rounds no server reported. Only low.
        at_least = "" if info.get("input_exact", True) else "≥"
        lines.append(f"📥 {at_least}{info['input_total']} tok sent in this session "
                     f"(every round of every turn)")
    if info.get("cache_hit_pct") is not None:
        lines.append(f"💾 {info['cache_hit_pct']}% of that served from the "
                     f"server's KV cache ({info.get('cached_total', 0)} tok)")
    # Only for a session that holds the supervisor tools — the same branch as
    # chat.py and app.js. A channel mapped (`/session`) onto a supervisor name
    # inherits those tools, so the line has to be able to appear here.
    if info.get("supervisor"):
        lines.append("🛰️ supervisor — can list, read, steer, task, stop and "
                     "re-model the other sessions on this core")
    if roll.get("percent"):
        lines.append(f"🔄 rollover {roll.get('mode')} at {roll['percent']}% "
                     f"({roll.get('trip')} tok) · {roll.get('count') or 0} so far")
    else:
        lines.append(f"🔄 rollover disabled · {roll.get('count') or 0} so far")
    return "\n".join(lines)


# ---- the model picker ------------------------------------------------------

# Discord's own ceiling on a select menu. More models than this and the last
# ones would be silently missing, so the message says so and `/model <name>`
# (which autocompletes) remains the way to reach them.
SELECT_LIMIT = 25
PICKER_TIMEOUT_S = 180


class ModelPicker(discord.ui.View):
    """A dropdown of the configured models, for `/model` with no name given.

    The list is the core's own, fetched when the command runs rather than baked
    in when the command was registered — so a model added by a config reload
    shows up without restarting the bot.
    """

    def __init__(self, bridge, user_id, models, current, max_lines):
        super().__init__(timeout=PICKER_TIMEOUT_S)
        self.bridge = bridge
        self.user_id = user_id
        self.max_lines = max_lines
        self.message = None
        shown = list(models[:SELECT_LIMIT])
        # Past 25 the tail is cut, and the model actually in use could be in it —
        # a picker that does not show where you already are is worse than one
        # that reorders slightly, so it comes to the front.
        if current and current in models and current not in shown:
            shown = [current] + shown[:SELECT_LIMIT - 1]
        options = [
            discord.SelectOption(label=name[:100], value=name[:100],
                                 description=("in use here" if name == current
                                              else None),
                                 default=(name == current))
            for name in shown
        ]
        self.select = discord.ui.Select(placeholder="Pick a model…",
                                        options=options, min_values=1,
                                        max_values=1)
        self.select.callback = self._picked
        self.add_item(self.select)

    async def interaction_check(self, interaction):
        """One person's picker, not the channel's.

        Without this anyone who can see the message could move someone else's
        conversation onto another model — and in a guild channel the allowlist
        is the only thing that would have stopped them.
        """
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "That picker belongs to someone else — run `/model` yourself.",
                ephemeral=True)
            return False
        return True

    async def _picked(self, interaction):
        choice = self.select.values[0]
        # Answer within Discord's three seconds and drop the dropdown in the
        # same move; switching models can take longer than that.
        await interaction.response.edit_message(
            content=f"_switching to `{choice}`…_", view=None)
        self.stop()
        event = await self.bridge.run_command("model", choice)
        if event is None:
            await interaction.edit_original_response(
                content="_⚠️ the core did not answer in time._")
            return
        if not event.get("ok", True):
            await interaction.edit_original_response(
                content=f"⚠️ {_one_line(event.get('error'))}")
            return
        budget = event.get("budget")
        await interaction.edit_original_response(
            content=f"🤖 now on **{event.get('model', choice)}**"
                    + (f" — context budget {budget:,} tok" if budget else ""))

    async def on_timeout(self):
        # Leave no dropdown that looks live but is not.
        if self.message is not None:
            try:
                await self.message.edit(content="_model picker expired — "
                                                "run `/model` again._", view=None)
            except discord.HTTPException:
                pass


# ---- the bot ---------------------------------------------------------------


class LetsClawBot(discord.Client):

    def __init__(self, settings):
        intents = discord.Intents.default()
        # Privileged, and the bot is useless without it: without Message Content
        # every message arrives with an empty `content`. Switch it on under
        # Bot → Privileged Gateway Intents in the developer portal.
        intents.message_content = True
        super().__init__(intents=intents)
        self.settings = settings
        self.bridges = {}
        # Serialises bridge creation only — see _bridge. Built here rather than
        # lazily because two coroutines racing to build the lock is the same
        # bug one step down.
        self._bridge_lock = asyncio.Lock()
        self._core_http = None
        self._denied_at = {}
        self._sweeper = None
        self._synced = False
        self._names = {}
        self._maps = {}                   # channel id → explicit session (/session)
        # Channel id -> new name of a rename the bot itself drove (a Discord
        # channel rename), so that channel's renamed event is not mistaken for
        # a WebUI rename when it comes back around the socket. Per-channel, so
        # two channels renaming at once do not clobber each other's marker.
        self._bot_renames = {}
        self._models = ([], 0.0)          # (names, when) for /model autocomplete
        self._sessions = ([], 0.0)        # (names, when) for /session autocomplete
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    async def setup_hook(self):
        self._core_http = aiohttp.ClientSession()
        self._load_names()
        self._load_maps()
        self._sweeper = asyncio.create_task(self._sweep(), name="idle-sweep")

    async def close(self):
        if self._sweeper is not None:
            self._sweeper.cancel()
        for bridge in list(self.bridges.values()):
            try:
                await bridge.close()
            except Exception:
                logger.debug("bridge close failed", exc_info=True)
        self.bridges.clear()
        if self._core_http is not None:
            await self._core_http.close()
        await super().close()

    async def on_error(self, event_method, *args, **kwargs):
        # Any unhandled event/callback failure lands here. Without this the
        # bot dies silently on a bad slash interaction.
        logger.exception("discord event %s raised", event_method)

    async def on_command_error(self, command, error):
        logger.exception("command %s raised", command, exc_info=error)

    async def on_ready(self):
        logger.info("connected to Discord as %s (%d allowed user(s))",
                    self.user, len(self.settings.users))
        print(f"🤖 Discord: connected as {self.user}")
        print(f"   core:    {self.settings.core}")
        print(f"   allowed: {len(self.settings.users)} user(s)"
              + ("  ⚠️  nobody — every message will be refused"
                 if not self.settings.users else ""))
        self._report_mention_policy()
        await self._sync_commands()
        await self.migrate_names()
        sys.stdout.flush()

    def _report_mention_policy(self):
        """Say which channels actually need addressing, once, at startup.

        "white" and "black" are only as clear as whoever read them last, so
        rather than ask anyone to trust the wording this prints the resolved
        answer for every channel the bot can see.
        """
        if self.settings.mention_only in (True, False):
            return
        seen = [(g, c) for g in self.guilds
                for c in getattr(g, "text_channels", [])]
        # Two servers with a #general would otherwise print as the same row
        # twice, which is precisely the confusion this is here to remove.
        repeated = {c.name for i, (_, c) in enumerate(seen)
                    if any(o.name == c.name for j, (_, o) in enumerate(seen)
                           if j != i)}
        quiet, free = [], []
        for guild, channel in seen:
            label = (f"{guild.name}/#{channel.name}" if channel.name in repeated
                     else f"#{channel.name}")
            (quiet if self.settings.needs_mention(channel, guild)
             else free).append(label)
        print(f"   must @mention in: {', '.join(quiet) or '(none)'}")
        print(f"   answers freely in: {', '.join(free) or '(none)'}")

    async def _sync_commands(self):
        """Publish the slash commands. Once per process, not once per reconnect.

        Per guild as well as globally: a guild sync takes effect immediately,
        while the global one — the copy that makes the commands work in DMs —
        can take Discord up to an hour to roll out.
        """
        if self._synced:
            return
        self._synced = True
        for guild in self.guilds:
            try:
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
                logger.info("slash commands published to %s", guild.name)
            except discord.HTTPException as e:
                logger.warning("could not publish commands to %s: %s", guild.name, e)
        try:
            await self.tree.sync()
        except discord.HTTPException as e:
            logger.warning("global command sync failed (DMs may lag): %s", e)
        print(f"   commands: /{'  /'.join(sorted(c.name for c in self.tree.get_commands()))}")

    async def model_names(self):
        """Configured model names, for /model's autocomplete. Cached briefly."""
        names, when = self._models
        if names and time.monotonic() - when < 60:
            return names
        # Autocomplete is a convenience; failing it must not fail the command,
        # so a None here leaves the previous answer standing and says nothing.
        body = await self._core_json("/models", what="fetch model names")
        if body is not None:
            names = list(body.get("configured") or [])
            self._models = (names, time.monotonic())
        return names

    # -- idle detach --

    async def _sweep(self):
        """Drop sockets for channels nobody has used in a while.

        The conversation is not lost: the core keeps the session and its live
        file, so the next message re-attaches and picks it straight back up.
        """
        if self.settings.idle_detach_min == 0:
            return                 # always connected: nothing to sweep
        while True:
            await asyncio.sleep(SWEEP_INTERVAL_S)
            cutoff = time.monotonic() - self.settings.idle_detach_min * 60
            for key, bridge in list(self.bridges.items()):
                if bridge.busy or bridge.link.last_used > cutoff:
                    continue
                logger.info("session %s: idle, detaching", bridge.link.session)
                self.bridges.pop(key, None)
                try:
                    await bridge.close()
                except Exception:
                    logger.debug("idle close failed", exc_info=True)

    # -- inbound --

    # -- naming --

    def _core_url(self):
        return (self.settings.core.replace("wss://", "https://")
                                  .replace("ws://", "http://"))

    def _auth(self):
        return ({"Authorization": f"Bearer {self.settings.core_token}"}
                if self.settings.core_token else {})

    async def _core_json(self, path, *, what, timeout=CORE_INTERACTIVE_S,
                         log=None, wait_s=0):
        """GET `path` from the core; the JSON object it answered with, or None.

        Four read paths used to spell this request out in full, and what they
        differed in was not the request — it was the timeout and the log level,
        two bare values sitting in four hand-copies with nothing stating which
        was deliberate. Here they are arguments, so a caller says *this one is
        patient* or *this one is only a warning* out loud.

        None means it did not work: unreachable, timed out, not JSON, or a body
        that is not an object. Every caller has something sensible to do with
        that and none of them should have to tell those cases apart.

        `what` completes "could not …", so each line reads exactly as it did
        before this helper existed. `log` defaults to debug because three of
        the four callers are conveniences whose failure the user never needs to
        hear about; the one that is not passes `logger.warning`.

        `wait_s` is for a caller that may run before the core is up: while the
        connection is refused (nothing listening yet) it asks again, backing
        off, for up to that many seconds. Only a refused connection is retried
        — a timeout or a bad answer means the core is there and said something,
        and asking again would not change it.
        """
        log = log or logger.debug
        deadline = time.monotonic() + wait_s
        pause = 1
        while True:
            try:
                async with self._core_http.get(
                        self._core_url() + path, headers=self._auth(),
                        timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                    body = await r.json()
                break
            except aiohttp.ClientConnectorError as e:
                left = deadline - time.monotonic()
                if left <= 0:
                    log("could not %s: %s", what, e)
                    return None
                logger.debug("core not listening yet (%s); asking again in %d s",
                             e, min(pause, left))
                await asyncio.sleep(min(pause, left))
                pause = min(pause * 2, 10)
            except Exception as e:
                log("could not %s: %s", what, e)
                return None
        if not isinstance(body, dict):
            # Logged rather than passed on: every caller is about to call .get
            # on this, and a list would have raised there before this helper
            # existed. Same outcome, one place, and it says what happened.
            log("could not %s: the core answered with %s, not an object",
                what, type(body).__name__)
            return None
        return body

    def _load_names(self):
        """What each channel's session was called last time this bot ran.

        Without it a channel renamed while the bot was down would look like a
        brand new channel, and its conversation would be left behind under the
        old name.
        """
        self._names = _load_json(NAMES_FILE, "channel-name map",
                                 "starting from empty")

    def _save_names(self):
        # Losing this costs a rename being missed, never a conversation.
        _save_json(NAMES_FILE, self._names, "channel-name map")

    def _load_maps(self):
        """The explicit channel → session map, as /session last left it.

        Worse to lose than the name map, which is what the consequence line
        says: every channel pointed somewhere by /session silently falls back
        to its default session.
        """
        self._maps = _load_json(
            MAPS_FILE, "session map",
            "every channel falls back to its default session")

    def _save_maps(self):
        _save_json(MAPS_FILE, self._maps, "session map")

    async def _rename_core_session(self, old, new):
        """Move a session to a new name. True if it is now called `new`.

        The one core call that stays spelled out, and not by oversight: it is a
        POST, and it answers three different ways that matter — 200 is done,
        404 means there was nothing there so the new name is free, and anything
        else is a real failure to report. `_core_json` exists to hide a status
        code behind "a dict or None", which is the wrong shape for this.
        """
        try:
            async with self._core_http.post(
                    f"{self._core_url()}/sessions/{quote(old, safe='')}/rename",
                    headers=self._auth(), json={"to": new},
                    timeout=aiohttp.ClientTimeout(total=CORE_BOOKKEEPING_S)) as r:
                if r.status == 200:
                    logger.info("renamed session %r -> %r to follow Discord",
                                old, new)
                    return True
                if r.status == 404:
                    return True     # nothing there to move; `new` is free to use
                body = (await r.json()).get("error", "")
                logger.warning("could not rename %r -> %r (%s: %s)",
                               old, new, r.status, body)
                return False
        except Exception as e:
            logger.warning("rename %r -> %r failed: %s", old, new, e)
            return False

    async def migrate_names(self):
        """Bring existing sessions onto their auto names, at startup.

        Without this the rename only happens when a channel next gets a
        message, so the sidebar would go on showing raw snowflakes for channels
        nobody has spoken in yet. Driven by what the core actually has — one
        GET, then a rename only for sessions that really exist, so a channel
        with no conversation is left alone rather than conjured into one.
        """
        if not self.settings.auto_names:
            return
        # Deliberately not session_names()' cached list, though the URL is the
        # same: this renames sessions off the answer, so a 60-second-old view
        # is a wrong rename, where for an autocomplete it is only a stale menu.
        # A warning rather than debug for the same reason — nothing else tells
        # anyone the startup migration did not run.
        body = await self._core_json("/sessions", what="list sessions to rename them",
                                     timeout=CORE_BOOKKEEPING_S, log=logger.warning,
                                     wait_s=CORE_STARTUP_WAIT_S)
        if body is None:
            return
        existing = {s.get("name") for s in body.get("sessions") or []}

        moved = 0
        for guild in self.guilds:
            for channel in getattr(guild, "text_channels", []):
                key = str(channel.id)
                if key in self._maps:
                    continue        # /session put it there; auto-naming stays out
                desired = auto_session_name(channel, guild)
                previous = self._names.get(key) or f"discord-{channel.id}"
                if previous == desired or previous not in existing:
                    # Nothing named that on the core: there is no conversation
                    # to carry across, and the name will be right on first use.
                    continue
                if desired in existing:
                    logger.warning("cannot rename %r -> %r: that name is taken",
                                   previous, desired)
                    continue
                if await self._rename_core_session(previous, desired):
                    self._names[key] = desired
                    existing.discard(previous)
                    existing.add(desired)
                    moved += 1
        if moved:
            self._save_names()
            print(f"   renamed {moved} session(s) to match their channels")

    def _unclaimed(self, desired, key):
        """`desired`, unless another channel already answers to it.

        Slugging is lossy in two ways that collide in practice: runs of
        separators collapse, so #a--b and #a-b both come out as <server>-a-b,
        and the name is cut at 64 characters, so two long channel names that
        differ only past the cut come out identical too. Both ended with two
        channels driving one core session — every answer posted in both
        places, and each channel's context quietly mixed into the other's.

        So the second channel to ask for a taken name gets its own, with a
        slice of its snowflake on the end. Logged loudly, because the name in
        the sidebar is then not quite the name of the channel and that is
        worth being able to find out.
        """
        claimed = dict(self._names)
        claimed.update(self._maps)          # /session bindings count too
        clash = next((cid for cid, name in claimed.items()
                      if name == desired and cid != key), None)
        if clash is None:
            return desired
        # Room for the suffix inside the core's 64-character limit.
        unique = f"{desired[:57].rstrip('-')}-{key[-6:]}"
        logger.warning("channel %s wants the session name %r, which channel %s "
                       "already has — using %r instead",
                       key, desired, clash, unique)
        return unique

    async def _resolve_session(self, channel, guild, user_id):
        """The session name for this channel, following Discord renames.

        Auto-naming, else the snowflake. When the computed name differs from
        the one used last time, the core session is renamed rather than
        abandoned — so renaming #esps in Discord carries its conversation
        across instead of starting an empty one.
        """
        if guild is None or not self.settings.auto_names:
            return session_for(channel, guild, user_id)

        key = str(channel.id)
        # /session put this channel somewhere specific: that is user intent,
        # and nothing — not a Discord rename, not auto-naming — moves it.
        if key in self._maps:
            return self._maps[key]
        desired = self._unclaimed(auto_session_name(channel, guild), key)
        # No record yet means this bot has not named the channel before, so the
        # name to migrate from is the one it would have used: the snowflake.
        previous = self._names.get(key) or f"discord-{channel.id}"
        if previous != desired:
            self._bot_renames[key] = desired    # consumed by the renamed event
            if not await self._rename_core_session(previous, desired):
                # Busy, or the new name is taken. Keep talking to the session
                # that holds the conversation and try again next time.
                self._bot_renames.pop(key, None)
                return previous
        if self._names.get(key) != desired:
            self._names[key] = desired
            self._save_names()
        return desired

    async def _bridge(self, channel, guild, user_id):
        """The bridge for this channel, opened on first use.

        Keyed on the channel, so a slash command and a typed message in the
        same place share one socket and one conversation.
        """
        key = channel.id
        bridge = self.bridges.get(key)
        if bridge is None:
            # Serialised, and the test repeated inside the lock. _resolve_session
            # awaits the core, so without this two things arriving together in a
            # cold channel — a slash command and a typed message, or two members
            # at once — both saw no bridge and both built one. The second
            # overwrote the first in the dict, which left the first's CoreLink
            # started and attached with nobody holding it: two sockets on one
            # session, every answer posted to the channel twice, and one of them
            # unreachable by close() for the life of the process.
            async with self._bridge_lock:
                bridge = self.bridges.get(key)
                if bridge is None:
                    name = await self._resolve_session(channel, guild, user_id)
                    link = CoreLink(self.settings.core, name, self._core_http,
                                    token=self.settings.core_token)
                    bridge = ChannelBridge(channel, link, self.settings, owner=self)
                    link.on_event = bridge.handle
                    link.on_drop = bridge.dropped
                    # Listed last, and only once it is fully built: a
                    # half-built bridge must never be visible under its key.
                    self.bridges[key] = bridge
                    link.start()
                    logger.info("channel %s → session %s", key, name)
                    bridge.link.touch()
                    return bridge

        # Already attached (the channel is no longer idle-detached), so this is
        # where a Discord channel rename is followed: keep the session name in
        # step with the channel. Cheap when nothing changed — only an actual
        # rename costs a core call.
        name = await self._resolve_session(channel, guild, user_id)
        if name != bridge.link.session:
            bridge.link.session = name
            logger.info("channel %s → session %s (renamed)", key, name)
        bridge.link.touch()
        return bridge

    async def _switch_session(self, channel, guild, user_id, name):
        """Repoint this channel at a different session.

        The old conversation is untouched — its session stays in the core —
        and the channel simply stops talking to it and starts talking to the
        other one. The switch is persisted, so it survives a bot restart.
        """
        if not name:
            return "give it a name — or `auto` to come back to the default."
        # The core's own rule, checked here so a bad name is refused before the
        # channel is unhooked from the session it was on.
        if len(name) > 64 or "/" in name:
            return ("session names are 1–64 characters with no `/` — "
                    "the same rule the WebUI uses.")
        key = channel.id                 # the bridge's key, exactly as _bridge uses it
        old = self.bridges.get(key)
        if old is not None:
            if old.link.session == name:
                return f"this channel is already on `{name}`."
            await old.close()
            self.bridges.pop(key, None)
        skey = str(key)                  # the map's key: JSON has no int keys
        if name == "auto":
            self._maps.pop(skey, None)
        else:
            self._maps[skey] = name
        self._save_maps()
        bridge = await self._bridge(channel, guild, user_id)
        if not await bridge.link.wait_ready():
            return None
        if name == "auto":
            resolved = await self._resolve_session(channel, guild, user_id)
            await bridge.say(f"↩️ back to the default session `{resolved}` — "
                             f"the map no longer points this channel anywhere.")
        else:
            await bridge.say(f"↪️ this channel now talks to `{name}`.")
            await self._post_history(bridge)
        logger.info("channel %s → session %s (explicit)", key, name)
        return None

    async def _post_history(self, bridge):
        """The tail of the session just joined, so the channel can see where
        it landed. One message, capped — a switch should not replay a novel."""
        body = await self._core_json(
            f"/sessions/{quote(bridge.link.session, safe='')}/history",
            what="fetch the switch digest")
        if body is None:
            return
        lines = []
        for m in body.get("messages", [])[-3:]:
            who = {"user": "you", "assistant": "letsClaw"}.get(m.get("role"),
                                                              m.get("role") or "?")
            lines.append(f"**{who}:** {str(m.get('content') or '')[:200]}")
        if lines:
            await bridge.say("_just joined — the last of it:_\n" + "\n".join(lines))

    async def session_names(self):
        """Session names, for /session's autocomplete. Cached briefly."""
        names, when = self._sessions
        if names and time.monotonic() - when < 60:
            return names
        body = await self._core_json("/sessions", what="fetch session names")
        if body is not None:
            names = [s["name"] for s in body.get("sessions", []) if s.get("name")]
            self._sessions = (names, time.monotonic())
        return names

    async def handle_session(self, interaction, args=""):
        """/session [name] — show, set, or unset this channel's session."""
        bridge = await self._open_bridge(interaction)
        if bridge is None:
            return
        user = interaction.user
        # Session names are case-sensitive (the WebUI accepts any of them),
        # so only `auto` is matched loosely.
        name = (args or "").strip().strip("`")
        if name.lower() == "auto":
            note = await self._switch_session(interaction.channel, interaction.guild,
                                              user.id, "auto")
            # The switch message is in the channel; this only closes the
            # deferred interaction, which would otherwise sit in "thinking".
            await interaction.followup.send(
                f"_⚠️ {_one_line(note)}_" if note else "_done_")
            return
        if not name:
            event = await bridge.run_command("info")
            cur = (event or {}).get("info", {}).get("session") or bridge.link.session
            mapped = str(interaction.channel.id) in self._maps
            how = "set by /session" if mapped else "the default for this channel"
            await interaction.followup.send(
                f"🆔 this channel talks to **`{cur}`** — {how}.\n"
                f"_`/session <name>` points it somewhere else; "
                f"`/session auto` brings it back._")
            return
        note = await self._switch_session(interaction.channel, interaction.guild,
                                          user.id, name)
        # The switch message is in the channel; this only closes the deferred
        # interaction, which would otherwise sit in "thinking".
        await interaction.followup.send(
            f"_⚠️ {_one_line(note)}_" if note else "_done_")

    async def bridge_for(self, message):
        return await self._bridge(message.channel, message.guild, message.author.id)

    async def _refuse(self, message):
        """Tell a stranger no — but only once in a while, per stranger.

        Without the quiet period a persistent stranger turns the bot into the
        thing flooding the channel on their behalf.
        """
        uid = message.author.id
        now = time.monotonic()
        logger.warning("refused %s (%s) in %s — not on discord.users",
                       message.author, uid,
                       "a DM" if message.guild is None else f"#{message.channel}")
        if now - self._denied_at.get(uid, -DENY_QUIET_S) < DENY_QUIET_S:
            return
        # Whoever is knocking decides how many keys this grows, so drop the ones
        # that have gone quiet rather than keep a row per stranger for ever.
        if len(self._denied_at) > 256:
            self._denied_at = {u: t for u, t in self._denied_at.items()
                               if now - t < DENY_QUIET_S}
        self._denied_at[uid] = now
        try:
            await message.channel.send(
                f"🚫 Not on this bot's allowlist. Your user ID is `{uid}` — the "
                f"owner can add it to `discord.users` in config.yaml.")
        except discord.HTTPException:
            pass

    async def on_message(self, message):
        action, text = classify(message, self.settings, self.user)
        if action == "ignore":
            return
        if action == "deny":
            await self._refuse(message)
            return

        bridge = await self.bridge_for(message)
        if not await bridge.link.wait_ready():
            await bridge.say(f"⚠️ cannot reach the core at {self.settings.core} "
                             f"— is `./serve.sh` running?")
            return

        # An outstanding rollover question takes precedence: while one is up,
        # a bare yes/no is an answer to it rather than a new turn. Expired
        # questions are not outstanding — see take_pending_ask.
        if text.strip().lower() in (YES | NO):
            request_id = bridge.take_pending_ask()
            if request_id is not None:
                if not await bridge.link.rollover_reply(
                        request_id, text.strip().lower() in YES):
                    # Put it back: the core never heard the answer, so the
                    # question is still open and the next yes/no belongs to
                    # it. Dropping the id here left the user's "yes" nowhere
                    # and the question unanswerable.
                    bridge.pending_ask = request_id
                    await bridge.say("⚠️ could not reach the core with that "
                                     "answer — the question is still open.")
                return

        body = _command_body(text)
        if body is not None:
            await self._command(bridge, body, message)
            return
        # The headline of this whole class of bug: a turn typed while the link
        # was down went nowhere, with no reply and no error, and the channel
        # looked exactly as it does when the model is thinking.
        if not await bridge.link.submit(text,
                                        origin=f"discord:{message.author.name}"):
            await bridge.say("⚠️ could not reach the core — that message was "
                             "not sent. Try again in a moment.")

    # -- slash commands --

    def _register_commands(self):
        """Discord-native /commands, so they appear in the client's picker.

        The same commands the text prefixes reach, going to the same session —
        the difference is only how Discord delivered them. Registered here at
        construction so the tree is populated before the gateway connects.
        """
        tree = self.tree

        def simple(name, description):
            # A closure over `name`, not a defaulted argument: discord.py reads
            # the callback's signature to build the command, and every
            # parameter it finds there has to be a real, annotated option.
            async def _run(interaction: discord.Interaction):
                await self.run_slash(interaction, name)
            _run.__name__ = f"cmd_{name}"
            tree.command(name=name, description=description)(_run)

        simple("info", "context, recent history and token usage")
        simple("rollover", "archive this conversation and carry a handoff forward")
        simple("clear", "forget this conversation, keep the archives")
        simple("new", "WIPE everything — this conversation and its archives")
        simple("behavior", "print the loaded behavior files")
        simple("stop", "interrupt the turn in progress")
        simple("reload", "re-read config.yaml into the running core")
        # The bot is a sibling process of the core, not a child of it: this
        # restarts the core and the link reconnects on its own backoff.
        simple("restart", "restart the core process (refuses while a turn runs)")

        @tree.command(name="skills",
                      description="the skills on offer, or one skill's SKILL.md")
        @app_commands.describe(name="leave blank for the list")
        async def _skills(interaction: discord.Interaction, name: str = ""):
            await self.run_slash(interaction, "skills", name)

        @tree.command(name="digest",
                      description="digest mode — the report, or off / collapse "
                                  "/ expand (with 'all')")
        @app_commands.describe(choice="leave blank for the report")
        async def _digest(interaction: discord.Interaction, choice: str = ""):
            # Forwarded verbatim, the way model's name is: the core owns the
            # subcommand grammar and answers the usage error itself.
            await self.run_slash(interaction, "digest", choice)

        @tree.command(name="model",
                      description="switch this channel's model — pick from a list")
        @app_commands.describe(name="leave blank to choose from a dropdown")
        async def _model(interaction: discord.Interaction, name: str = ""):
            if name:
                await self.run_slash(interaction, "model", name)
            else:
                await self.show_model_picker(interaction)

        def _may_autocomplete(interaction):
            """The allowlist check the two autocompletes were missing.

            Every other interaction path checks discord.users; these did not,
            so anyone who could see the command could read back the configured
            model names and — worse — the session list, which carries
            `discord-dm-<id>` entries and so discloses who has DMed the bot.
            Returning nothing is the right refusal here: autocomplete fires on
            every keystroke, so a spoken one would both spam the channel and
            confirm the command exists.
            """
            if interaction.user.id in self.settings.users:
                return True
            logger.debug("autocomplete refused for %s (%s) — not on discord.users",
                         interaction.user, interaction.user.id)
            return False

        @_model.autocomplete("name")
        async def _model_autocomplete(interaction: discord.Interaction, current: str):
            if not _may_autocomplete(interaction):
                return []
            current = (current or "").lower()
            return [app_commands.Choice(name=n, value=n)
                    for n in await self.model_names()
                    if current in n.lower()][:25]

        @tree.command(name="session",
                      description="this channel's session — set, show, or auto")
        @app_commands.describe(name="leave blank to see the current one; "
                                    "'auto' for the default")
        async def _session(interaction: discord.Interaction, name: str = ""):
            await self.handle_session(interaction, name)

        @_session.autocomplete("name")
        async def _session_autocomplete(interaction: discord.Interaction,
                                        current: str):
            if not _may_autocomplete(interaction):
                return []
            current = (current or "").lower()
            names = await self.session_names()
            if not current:
                choices = [app_commands.Choice(name="auto (the default)", value="auto")]
            else:
                choices = []
            # Discord rejects a reply with more than 25 choices outright, so the
            # cap belongs on the whole list — bound to the second comprehension
            # alone it lets "auto" push the total to 26.
            return ([c for c in choices
                     if c.name.lower().startswith(current)
                     or c.value.lower().startswith(current)]
                    + [app_commands.Choice(name=n, value=n) for n in names
                       if current in n.lower()])[:25]

        @tree.command(name="ask",
                      description="ask letsClaw something (same as just typing)")
        @app_commands.describe(text="your question")
        async def _ask(interaction: discord.Interaction, text: str):
            await self.run_slash(interaction, None, text)

    async def _open_bridge(self, interaction):
        """The bridge this interaction belongs to, or None having said why.

        Shared by every slash command: the allowlist, the deferral, working out
        which channel an Interaction came from, and reaching the core.
        """
        user = interaction.user
        if user.id not in self.settings.users:
            logger.warning("refused a slash command from %s (%s) — not on "
                           "discord.users", user, user.id)
            await interaction.response.send_message(
                f"🚫 Not on this bot's allowlist. Your user ID is `{user.id}` — "
                f"the owner can add it to `discord.users` in config.yaml.",
                ephemeral=True)
            return None
        await interaction.response.defer(thinking=True)

        channel = interaction.channel
        if channel is None and interaction.guild is None:
            channel = await self.create_dm(user)   # a DM Discord has not cached
        if channel is None:
            await interaction.followup.send("⚠️ cannot work out which channel "
                                            "this came from.")
            return None

        bridge = await self._bridge(channel, interaction.guild, user.id)
        if not await bridge.link.wait_ready():
            await interaction.followup.send(
                f"⚠️ cannot reach the core at {self.settings.core} "
                f"— is `./serve.sh` running?")
            return None
        return bridge

    async def show_model_picker(self, interaction):
        """`/model` with no name: a dropdown of what the core actually has."""
        bridge = await self._open_bridge(interaction)
        if bridge is None:
            return
        event = await bridge.run_command("model")        # no args = list them
        if event is None:
            await interaction.followup.send("_⚠️ the core did not answer in time._")
            return
        models = event.get("configured") or []
        if not models:
            await interaction.followup.send("_no models are configured._")
            return
        current = event.get("current")
        view = ModelPicker(bridge, interaction.user.id, models, current,
                           self.settings.max_lines)
        note = f"🤖 currently **{current}** — pick one to switch this channel."
        if len(models) > SELECT_LIMIT:
            note += (f"\n_showing the first {SELECT_LIMIT} of {len(models)}; "
                     f"use `/model <name>` for the rest._")
        view.message = await interaction.followup.send(note, view=view)

    async def run_slash(self, interaction, name, args=""):
        """One slash command, start to finish.

        Deferred immediately: Discord discards an interaction that is not
        answered within three seconds, and a turn takes rather longer than that.
        """
        bridge = await self._open_bridge(interaction)
        if bridge is None:
            return
        user = interaction.user

        if name is None:                          # /ask — an ordinary turn
            # Echoed only once the core has it. The echo used to go out
            # regardless, so a /ask sent while the link was down showed the
            # asker their own question in the channel as though it had been
            # put to the model, and then nothing ever came back.
            if not await bridge.link.submit(args, origin=f"discord:{user.name}"):
                await _followup(interaction, "⚠️ the core did not take that — "
                                             "the link is down. Nothing was sent.")
                return
            await _followup(interaction, f"**{user.display_name}:** "
                                         f"{_one_line(args)[:1500]}")
            return
        if name == "stop":
            # Same: "stop sent" has to mean it was.
            if not await bridge.link.stop():
                await _followup(interaction, "⚠️ could not reach the core — "
                                             "nothing was stopped.")
                return
            await _followup(interaction, "_⏹ stop sent_")
            return

        event = await bridge.run_command(name, args)
        if event is None:
            await _followup(interaction, "_⚠️ the core did not answer in time._")
            return
        # Several commands answer with a broadcast rather than a reply — the
        # channel already has the real news, so this only has to close the
        # interaction off.
        text = bridge.render_response(event) or "_done_"
        # The same loop the channel side runs, now actually the same loop: this
        # path and _post_text differ in where a message goes and how the
        # fallback attaches it, and in nothing else.
        await _send_in_chunks(
            text, self.settings.max_lines,
            lambda chunk: _followup(interaction, chunk),
            lambda note: _followup(interaction, note,
                                   file=io.BytesIO(text.encode("utf-8"))),
            what="reply")

    # -- text commands --

    async def _command(self, bridge, body, message=None):
        name, _, args = body.partition(" ")
        name = name.strip().lower()
        if name in ("help", "commands", ""):
            await bridge.say(HELP)
            return
        if name in ("quit", "exit"):
            await bridge.say("_Nothing to quit here — the core keeps the "
                             "conversation. `!clear` forgets it, `!rollover` "
                             "archives it, `!new` wipes it._")
            return
        if name == "reasoning":
            await bridge.say("_The thinking is not streamed to Discord — this "
                             "client asks the core not to send it. `/info` "
                             "shows what the turn cost._")
            return
        if name == "stop":
            # A `!stop` that never left the machine used to look exactly like
            # one the core ignored: no reply either way. Say which it was.
            if not await bridge.link.stop():
                await bridge.say("⚠️ could not reach the core — nothing was "
                                 "stopped.")
            return
        if name == "session":
            await self._session_text(bridge, args.strip(), message)
            return
        if not await bridge.link.command(name, args.strip()):
            await bridge.say(f"⚠️ could not reach the core — `!{name}` was "
                             f"not sent.")

    async def _session_text(self, bridge, args, message):
        """!session [name] — the text form of the slash command.

        No interaction to answer into, so the reply goes to the channel: the
        switch messages already do, and only the "already on it" case needs a
        line of its own.
        """
        note = await self._switch_session(message.channel, message.guild,
                                          message.author.id, args)
        if note is None:
            return                      # the switch messages are in the channel
        if "give it a name" in note:
            # !session with no argument: show where this channel is, like /session.
            event = await bridge.run_command("info")
            cur = (event or {}).get("info", {}).get("session") or bridge.link.session
            mapped = str(message.channel.id) in self._maps
            how = "set by !session" if mapped else "the default for this channel"
            await bridge.say(f"🆔 this channel talks to **`{cur}`** — {how}.\n"
                             f"_`!session <name>` points it somewhere else; "
                             f"`!session auto` brings it back._")
            return
        await bridge.say(f"_⚠️ {_one_line(note)}_")


# ---- entry point -----------------------------------------------------------


def _configure_logging(config):
    logging_setup.configure(config, "discord")
    # discord.py narrates every gateway heartbeat and resume at INFO, which at
    # the configured level would bury this client's own lines.
    logging.getLogger("discord").setLevel(logging.WARNING)
    # Two of the warnings it does emit are about voice support, which a text
    # bot will never use. Dropped by hand because they are worth losing and
    # everything else at WARNING is worth keeping.
    logging.getLogger("discord.client").addFilter(
        lambda r: "voice will NOT be supported" not in r.getMessage())


def main():
    ap = argparse.ArgumentParser(description="letsClaw Discord client")
    ap.add_argument("--config", help="config file (default: ./config.yaml)")
    ap.add_argument("--core", help="core URL (default: from discord.core, "
                                   "else core.bind/core.port)")
    args = ap.parse_args()

    try:
        config = load_config(args.config)
    except Exception as e:
        print(f"❌ {e}")
        return 1
    _configure_logging(config)

    settings = Settings(config)
    settings.config_path = args.config
    if args.core:
        settings.core = Settings._core_url(args.core, config.get("core") or {})

    print("\nletsClaw Discord client")
    print(f"Core: {settings.core}   "
          f"{_mention_summary(settings)}   "
          f"idle detach {'never' if settings.idle_detach_min == 0 else settings.idle_detach_min} min")
    sys.stdout.flush()
    # After the banner, so the console reads in the order things happened.
    # check() logs rather than prints: the warning belongs in the log file too.
    try:
        settings.check()
    except ValueError as e:
        print(f"❌ {e}")
        return 1

    # Once connected, discord.py reconnects by itself; what it does not retry
    # is the login before that — so a bot started ahead of the network (at
    # boot, before DNS) used to print one line and exit for good. Now an
    # unreachable Discord is waited out. A wrong token or a missing intent
    # still stops it: retrying cannot fix either.
    #
    # A fresh client each attempt: a discord.Client that has been through
    # run() is closed, and its HTTP session with it.
    pause = LOGIN_RETRY_FIRST_S
    hinted = False
    while True:
        bot = LetsClawBot(settings)
        started = time.monotonic()
        try:
            bot.run(settings.token, log_handler=None)
        except discord.LoginFailure:
            print("❌ Discord rejected the token in discord.token.")
            return 1
        except discord.PrivilegedIntentsRequired:
            print("❌ The Message Content Intent is off, so every message would "
                  "arrive empty.\n"
                  "   Developer portal → your app → Bot → Privileged Gateway "
                  "Intents → Message Content Intent.")
            return 1
        except (aiohttp.ClientError, discord.GatewayNotFound,
                discord.DiscordServerError, OSError) as e:
            # A run that stayed up a while was a working bot that lost its
            # network later, not the same outage still going: start the
            # backoff over rather than keep it at the cap.
            if time.monotonic() - started > LOGIN_RETRY_MAX_S:
                pause = LOGIN_RETRY_FIRST_S
            # The lab core often sits on a network with no route out; saying
            # so beats forty lines of aiohttp traceback.
            logger.warning("could not reach Discord (%s: %s); retrying in %d s",
                           type(e).__name__, e, pause)
            print(f"⚠️  Could not reach Discord ({type(e).__name__}: {e}) — "
                  f"retrying in {pause} s.")
            if not hinted:
                print("   Check the network, and https_proxy if this host needs one.")
                hinted = True
            sys.stdout.flush()
            try:
                time.sleep(pause)
            except KeyboardInterrupt:
                break
            pause = min(pause * 2, LOGIN_RETRY_MAX_S)
            continue
        except KeyboardInterrupt:
            pass
        break
    print("\nBye! 👋  (the core keeps running)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
