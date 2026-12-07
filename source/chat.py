#!/usr/bin/env python3
"""chat.py — terminal client for the letsClaw core.

The core (server.py) holds the conversation; this renders it. Start the core
first — there is no in-process fallback:

    ./serve.sh          then, in another shell:
    ./terminalUI.sh

Two things here are less obvious than they look:

*   Input runs on a dedicated daemon thread, not `asyncio.to_thread`. With
    to_thread a Ctrl-C never surfaces and the process hangs unkillable, because
    the worker is parked in a blocking tty read that the executor then tries to
    join at shutdown. A daemon thread can simply be abandoned — hence the
    `os._exit` on the way out.
*   Ctrl-C is caught on the loop (`install_ctrl_c`), not as an exception in the
    reader thread: mid-turn it asks the core to stop the turn and the prompt
    stays up, idle it leaves the way EOF does. A tty raises SIGINT to the whole
    foreground group, so the thread parked in `input()` used to take it as a
    KeyboardInterrupt and close the socket — abandoning a turn still running.
*   All output goes through Renderer. Another client's tokens can land while you
    are half-way through typing, so anything printed outside a turn has to erase
    the input line and put your text back afterwards.
"""

import argparse
import asyncio
import os
import signal
import sys
import threading
import time
import traceback
from urllib.parse import quote

try:
    import readline
except ImportError:
    readline = None

try:
    import termios
except ImportError:  # Windows
    termios = None

import aiohttp

from config import core_url, known_models, load_config
from core import PROTOCOL_VERSION
from ui import thinking_indicator

PROMPT = "👤 "

COMMANDS = {
    "/quit": "leave letsClaw (the core keeps running)",
    "/exit": "leave letsClaw (the core keeps running)",
    "/clear": "forget the conversation, keep the archives",
    "/rollover": "archive it, carry a handoff forward, start a fresh window",
    "/new": "wipe everything — conversation and this session's archives",
    "/model": "list models, or /model <name> to switch",
    "/info": "recent history and context usage",
    "/behavior": "print the loaded behavior files (base + model + session)",
    "/skills": "list the skills, or /skills <name> to print its SKILL.md",
    "/digest":    "off | collapse | expand [all] — turn's working-out, per session",
    "/reasoning": "toggle live display of the model's thinking",
    "/stop": "interrupt the turn in progress",
    "/steering": "send a correction to the turn in progress",
    "/reload": "re-read config.yaml into the running core",
    "/restart": "restart the core process (/restart force cancels running turns)",
    "/session": "show the sessions, or /session <name> to switch this window",
}

# What counts as an answer to the rollover question, and nothing else does —
# see the pending branch in the input loop.
YES = ("y", "yes")
NO = ("n", "no")
# Grace on top of the core's own timeout before this side stops treating a
# bare yes/no as an answer. Covers the round trip, so a genuine last-second
# answer is not thrown away here. The Discord client holds the same two
# figures for the same reason (ASK_SLACK_S, DEFAULT_ASK_TIMEOUT_S).
ASK_SLACK_S = 5
# Used when the core's rollover_ask carries no timeout_s. Anything finite
# beats the old behaviour, which was to wait for ever.
DEFAULT_ASK_TIMEOUT_S = 120


def _bind_tab_to_complete():
    """CPython leaves TAB inserting a literal tab. The two readline flavours want
    different syntax and do not ignore each other's — hand GNU readline the
    libedit form and it binds the letter 'b'."""
    if "libedit" in (readline.__doc__ or ""):
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")


def install_completer(model_names):
    """Tab completion: /commands, and model names after '/model '."""
    if readline is None:
        return
    readline.set_completer_delims(" \t\n")
    _bind_tab_to_complete()

    def candidates(text):
        prior = readline.get_line_buffer()[:readline.get_begidx()].split()
        if not prior:
            return [c for c in COMMANDS if c.startswith(text)]
        if prior == ["/model"]:
            return [m for m in model_names if m.startswith(text)]
        return []

    matches = []

    def completer(text, state):
        if state == 0:
            try:
                # Trailing space: CPython zeroes readline's own append character.
                matches[:] = [c + " " for c in candidates(text)]
            except Exception:
                matches[:] = []
        return matches[state] if state < len(matches) else None

    def show_matches(substitution, shown, longest):
        sys.stdout.write("\n")
        for m in (c.rstrip() for c in shown):
            desc = COMMANDS.get(m)
            sys.stdout.write(f"  {m.ljust(longest + 2)}{desc}\n" if desc else f"  {m}\n")
        sys.stdout.write(PROMPT + readline.get_line_buffer())
        sys.stdout.flush()

    readline.set_completer(completer)
    readline.set_completion_display_matches_hook(show_matches)


class Renderer:
    """Turns core events into the terminal output letsClaw has always produced.

    Owns stdout. `line()` is the safe path for anything arriving while the user
    may be mid-keystroke; raw streaming inside a turn writes directly.
    """

    def __init__(self):
        self.show_reasoning = False
        self.in_turn = False
        # A turn the core reported running at attach time. Not folded into
        # in_turn: that flag also drives where the prompt gets redrawn, and
        # line() has always treated an attach-mid-turn as an idle prompt.
        # Ctrl-C needs to know about the turn; the renderer must not change.
        self.busy = False
        self.opened = None      # None | "text" | "reasoning"
        self.ind = None
        self.thought = 0        # tokens thought this turn, from the core
        self.thought_base = 0   # the total when the current run of thinking began
        self.prompt_shown = False
        self.pending_ask = None   # an unanswered rollover question's request_id
        self.pending_until = 0.0  # ...and the monotonic deadline it dies at

    def reset_session(self):
        """Forget what belonged to the session this window just left.

        A turn running there keeps running in the core; this window simply
        stops drawing it, so its spinner, half-printed stream, busy flags and
        any unanswered rollover question must not leak into the next session.
        """
        self._stop_spinner()
        self._close_stream()
        self.in_turn = self.busy = False
        self.thought = self.thought_base = 0
        self.pending_ask = None
        self.pending_until = 0.0

    # ---- low-level -------------------------------------------------------

    def line(self, text=""):
        """Print a whole line without eating a half-typed input line."""
        self._stop_spinner()
        self._close_stream()
        sys.stdout.write("\r\x1b[K" + text + "\n")
        if self.prompt_shown and not self.in_turn:
            buf = readline.get_line_buffer() if readline else ""
            sys.stdout.write(PROMPT + buf)
        sys.stdout.flush()

    def _close_stream(self):
        if self.opened:
            sys.stdout.write("\n")
            self.opened = None

    def _stop_spinner(self):
        if self.ind:
            self.ind.stop()
            self.ind = None

    def _open(self, kind, marker):
        if self.opened != kind:
            self._close_stream()
            self._stop_spinner()
            sys.stdout.write(marker)
            self.opened = kind

    def spinner(self):
        self._stop_spinner()
        # Carries the turn's count into the new spinner: the thinking a tool
        # round already did did not stop counting while the tool ran.
        self.ind = thinking_indicator(tokens=self.thought - self.thought_base,
                                      total=self.thought)
        self.ind.start()

    def _end_think_block(self):
        """Words or a tool call: this run of thinking is over, the next starts at 0.

        The same boundary the WebUI stamps at — the terminal has no stamp to
        leave, so the block figure simply restarts and the turn total carries on.
        """
        self.thought_base = self.thought

    # ---- events ----------------------------------------------------------

    def handle(self, e):
        t = e.get("t")
        if t == "hello":
            self.hello(e)
        elif t == "turn_start":
            self.in_turn = True
            self.thought = self.thought_base = 0
            self.spinner()
        elif t == "reasoning_stat":
            # The count only has somewhere to go while the spinner is up, which
            # is precisely when the thinking is hidden — with it shown, the
            # thinking itself is the progress report.
            self.thought = e["tokens"]
            if self.ind:
                self.ind.tokens = self.thought - self.thought_base
                self.ind.total = self.thought
        elif t == "reasoning":
            if self.show_reasoning:
                self._open("reasoning", "\n🧠 ")
                sys.stdout.write("\x1b[2m" + e["delta"] + "\x1b[0m")
                sys.stdout.flush()
        elif t == "text":
            if self.opened != "text":
                self._end_think_block()
            self._open("text", "\n🐱 ")
            sys.stdout.write(e["delta"])
            sys.stdout.flush()
        elif t == "tool_call":
            self._end_think_block()
            self.line(f"⚙️ {e['name']} {e.get('arguments','')[:150]}")
            self.spinner()
        elif t == "tool_result":
            self._stop_spinner()
            self.line(f"   ↳ {e['size']} chars")
            self.spinner()
        elif t == "steering":
            # A correction landed mid-turn: the round was interrupted and the
            # model re-plans. line() closes the open stream; the spinner goes
            # back up until the next words or thinking arrive.
            self.line(f"\n📌 {e['text']}")
            self.spinner()
        elif t == "stats":
            self.stats(e)
        elif t == "turn_end":
            self._stop_spinner()
            self._close_stream()
            self.in_turn = False
            self.busy = False       # the turn the greeting reported is over too
        elif t == "rollover_start":
            self.line(f"\n🔄 Rolling over — {e['reason']}.")
        elif t == "rollover_done":
            if e.get("transcript"):
                self.line(f"   💾 Transcript  {e['transcript']}")
            if e.get("handoff"):
                self.line(f"   🧠 Handoff     {e['handoff']}")
            if e.get("handoff_text"):
                self.line("   What the new window carries:")
                for ln in e["handoff_text"].splitlines() or [""]:
                    self.line(f"     {ln}")
            self.line(f"   ✨ New session  {e['used']}/{e['budget']} tok")
        elif t == "digest_done":
            # One line — the headline the WebUI folds the full digest behind.
            # Printing the whole summary here landed a block of it at the end
            # of every collapsed turn; the working-out is one /digest expand
            # away, and the journal the digest's pointer names keeps the
            # untruncated copy either way.
            self.line(f"\n   🗜️  Turn {e['turn_id']} collapsed to a "
                      f"{e['tokens']} tok digest")
        elif t == "session_state":
            if e["what"] == "cleared":
                self.line("\n🧹 History cleared (/rollover archives it instead).")
                if e.get("record"):
                    self.line(f"   📓 what was said is still in {e['record']}")
                self.fresh_context(e)
            elif e["what"] == "wiped":
                self.line("\n🔥 Everything wiped — conversation and archives.")
                if e.get("files"):
                    self.line(f"   🗑️  {e['files']} archive file(s), "
                              f"{e['bytes']:,} bytes deleted")
                self.fresh_context(e)
            elif e["what"] == "model":
                self.line(f"\n🤖 Switched to {e['model']} — context budget {e['budget']} tok.")
            elif e["what"] == "digest":
                # The broadcast is the notification; the reply to /digest off
                # is just ok, so nothing is printed twice.
                own = e.get("set_by") == "you"
                self.line(f"\n📄 Digest: {'on' if e.get('on') else 'off'}"
                          f"{' — your choice' if own else ' (following config)'}")
            elif e["what"] == "digest_expanded":
                self.line(f"\n📂 Expanded turn(s) {', '.join(map(str, e.get('turns') or []))} — "
                          f"{e.get('messages', 0)} message(s) back from the journal.")
            elif e["what"] == "reloaded":
                # Broadcast to every attached session, including ones whose client
                # did not ask — so say which session moved, not just that it did.
                self.line(f"\n♻️  Config reloaded — {e['model']}, "
                          f"context budget {e['budget']} tok.")
        elif t == "busy":
            self.line(f"⏳ {e['reason']}")
        elif t == "notice":
            mark = {"warn": "⚠️ ", "error": "❌ ", "info": ""}.get(e.get("level"), "")
            self.line(f"   {mark}{e['text']}")
        elif t == "error":
            self.line(f"\n❌ {e['msg']}")

    def fresh_context(self, e):
        """What the rebuilt window costs before a word is said.

        Worth a line because the number is not zero and people reasonably expect
        it to be: an emptied conversation still carries the three behavior MDs
        and the tool schemas. Saying so is also the only confirmation that the
        files went back in — refresh_behavior only speaks up when one changed.
        """
        if not e.get("budget"):
            return      # an older core, which sent no figure
        self.line(f"   ✨ fresh context ~{e.get('used', 0)}/{e['budget']} tok "
                  f"(behavior files + tool schemas)")

    def hello(self, e):
        if e.get("proto") != PROTOCOL_VERSION:
            self.line(f"⚠️  core speaks protocol {e.get('proto')}, this client speaks "
                      f"{PROTOCOL_VERSION} — update one of them.")
        self.line(f"\n🤖 Model: {e['model']}   session: {e['session']}   "
                  f"budget: {e['budget']} tok")
        n = len(e.get("messages", []))
        if n:
            self.line(f"📜 Rejoined a conversation already {n} messages long.")
        if e.get("gap"):
            self.line("   (some earlier output was missed while detached)")
        for missed in e.get("missed", []):
            self.handle(missed)
        if e.get("busy"):
            # Not just a notice: Ctrl-C has to know a turn is running, and the
            # turn_start that would have said so was emitted before this socket
            # existed and is not replayed (this client sends no last_seq).
            self.busy = True
            self.line("   ⏳ a turn is running in this session")

    def stats(self, e):
        rtok = f" + reasoning {e['reasoning_tokens']} tok" if e.get("reasoning_tokens") else ""
        ttft = f" ttft {e['ttft']:.1f}s ·" if e.get("ttft") is not None else ""
        n = e.get("tool_calls") or 0
        tparts = f" · {n} tool call{'s' if n != 1 else ''}" if n else ""
        approx = "" if e.get("measured") else "~"
        used, budget = e["used"], e["budget"]
        pct = (used * 100) // budget if budget else 0
        warn = "  ⚠️ over budget" if budget and used > budget else ""
        # Output is everything the model generated this turn — answer, thinking and
        # tool arguments across every round — which is more than the LLM text
        # above and is what a metered endpoint bills. Its own ~ : the prompt side
        # and the output side can be measured or estimated independently.
        out = ""
        if e.get("output_tokens") is not None:
            oapprox = "" if e.get("output_measured") else "~"
            out = f" · out {oapprox}{e['output_tokens']} tok"
            if e.get("output_total"):
                out += f" ({e['output_total']} this session)"
        self.line(f"⚡{ttft} user {e['user_tokens']} + LLM {e['llm_tokens']} "
                  f"tok{rtok}{tparts}{out} · context {approx}{used}/{budget} ({pct}%){warn}")

    def show_info(self, r):
        i = r["info"]
        self.line()
        # The core's version, not this client's: they are the same checkout
        # here far more often than not, but not when the core has been running
        # since before a `git pull`. Omitted by a core too old to send it.
        if i.get("version"):
            self.line(f"🧠 letsClaw {i['version']}")
        self.line(f"🤖 Model: {i['model']} @ {i['base_url']}")
        # The id, not just the name: it is what the archive filenames and
        # logs/session_ID.log are keyed on, and unlike the name it never changes.
        sid = i.get("session_id")
        self.line(f"🆔 Session: {i['session']}"
                  + (f"  (id {sid} — archives are {sid}_*)" if sid else ""))
        self.line(f"💬 History: {i['messages']} messages")
        self.line("📜 Recent history:")
        for m in i["recent"]:
            emoji = {"system": "🤖", "user": "👤", "tool": "🔧"}.get(m["role"], "🐱")
            self.line(f"  {emoji} {m['role']}: {m['content']} ({m['tokens']} tok)")
        pct = (i["used"] * 100) // i["budget"] if i["budget"] else 0
        # Same ~ convention as the per-turn stats line above: it marks the
        # estimator's padded guess, and is absent once the server has reported
        # a real prompt_tokens for this window.
        approx = "~" if i.get("estimated", True) else ""
        how = "~ conservative estimate" if approx else "counted by the server"
        self.line(f"  ⚡ Context: {approx}{i['used']}/{i['budget']} tok ({pct}%)   "
                  f"({how}; {i['tools_tokens']} tok of tool schemas)")
        # Only when it is bad news. On cl100k this line would say "the numbers
        # are fine" under every /info forever, which is how a warning stops
        # being read; on chars/4 it is the one thing about these figures worth
        # knowing, and nothing else on screen distinguishes the two.
        tok = i.get("tokenizer") or {}
        if tok.get("calibrated") is False:
            self.line(f"  ⚠️  Counting with {tok.get('encoding')}, not cl100k_base — "
                      f"every token figure above is far cruder than the ~5% "
                      f"the corrections assume.")
            if tok.get("reason"):
                self.line(f"      {tok['reason']}")
        if i.get("output_total") is not None:
            self.line(f"  📤 Output: {i['output_total']} tok generated in this session"
                      f"  (an odometer — /clear does not rewind it)")
        if i.get("input_total") is not None:
            # "≥", not the "~" used above, and the difference is the point: a
            # tilde marks a guess that could fall either side, while this is a
            # sum of what servers actually reported with the unreported rounds
            # left out. It can only be low.
            at_least = "" if i.get("input_exact", True) else "≥"
            self.line(f"  📥 Input: {at_least}{i['input_total']} tok sent in this session"
                      f"  (every round of every turn — the window is re-sent each time)")
        if i.get("supervisor"):
            # Only for the session that is one, and only that: which tools it
            # has is the answer, and sessions_list is what it can call.
            self.line("  🛰️  Supervisor: the other sessions on this core are "
                      "readable and steerable (sessions_list, session_read, "
                      "session_steer, session_submit, session_stop, "
                      "session_set_model, memory_edit)")
        if (hit := i.get("cache_hit_pct")) is not None:
            self.line(f"  💾 Cache: {hit}% of that input served from the server's "
                      f"KV cache ({i.get('cached_total', 0)} tok)")
        ro = i["rollover"]
        n = ro.get("count") or 0
        count = f" · {n} rollover{'s' if n != 1 else ''}"
        self.line(f"  🔄 Rollover: {ro['mode']} at {ro['percent']}% ({ro['trip']} tok){count}"
                  if ro["percent"] else f"  🔄 Rollover: disabled (/rollover still works){count}")
        # What the server was probed to actually do. Shown even when it agrees
        # with the config: "nothing is wrong" is only reassuring if the same
        # line would have said so when something was.
        if srv := i.get("server"):
            ctx = srv.get("server_ctx")
            self.line(f"  🛰️  Server: thinking={srv.get('reasoning_channel')}"
                      + (f", window {ctx}" if ctx else "")
                      + (", usage reported" if srv.get("usage_reported")
                         else ", usage withheld" if srv.get("usage_reported") is False
                         else ""))
            for w in srv.get("warnings") or []:
                self.line(f"     ⚠️  {w}")

    def show_skills(self, r):
        """The bare /skills reply: what the roots offer on disk now."""
        skills = r.get("skill_list") or []
        if r.get("skills_enabled"):
            self.line(f"\n🧰 {len(skills)} skill(s):")
        else:
            self.line(f"\n🧰 Skills are off (skills.enabled) — {len(skills)} on "
                      "disk, none offered to the model:")
        for i, root in enumerate(r.get("skill_roots") or [], 1):
            self.line(f"   {i}. {root}")
        for k in skills:
            self.line(f"  • {k['name']} — {k['description']}")
        if not skills:
            self.line("  (none found)")
        for w in r.get("skill_warnings") or []:
            self.line(f"  ⚠️  {w}")

    def show_reload(self, r):
        changed = r.get("changed") or []
        if not changed:
            self.line(f"\n♻️  {r.get('note') or 'nothing changed'}")
            return
        self.line("\n♻️  Config reloaded:")
        for line in changed:
            self.line(f"     {line}")
        n, d = r.get("updated", 0), r.get("deferred", 0)
        # A deferred session is mid-turn; it takes the change when that turn ends.
        self.line(f"     {n} session(s) updated"
                  + (f", {d} waiting for a turn to finish" if d else ""))


def start_reader(loop, queue):
    """Read lines on a daemon thread so the event loop keeps streaming.

    readline (history, tab completion) needs a blocking read and therefore its
    own thread; daemon=True is what lets us walk away from it at exit.
    """
    def run():
        while True:
            try:
                line = input(PROMPT)
            except (EOFError, KeyboardInterrupt):
                loop.call_soon_threadsafe(queue.put_nowait, None)
                return
            loop.call_soon_threadsafe(queue.put_nowait, line)
    threading.Thread(target=run, daemon=True, name="stdin").start()


def install_ctrl_c(loop, queue, render):
    """Make Ctrl-C stop the turn in flight instead of dropping the socket.

    A tty raises SIGINT to the whole foreground group, so before this the
    thread parked in `input()` took it as a KeyboardInterrupt: the reader
    queued its EOF sentinel, the input loop broke, the socket closed — and the
    turn went on running on the core, which outlives its clients. Nothing said
    so, because closing the socket is what leaving looks like.

    `add_signal_handler` is the fix rather than a `signal.signal` one: the
    loop's wakeup fd absorbs the signal before Python raises, so the blocked
    `input()` is simply restarted and a half-typed line survives (a
    `signal.signal` handler reaches the parked thread too, and `continue` there
    spins). Mid-turn this is exactly a typed `/stop`, through the same queue;
    at an idle prompt it is the EOF sentinel, which is how you leave.

    `busy` is the attach-mid-turn case: this client sends no last_seq, so the
    turn_start that would set in_turn was emitted before the socket existed.

    Returns the undo, or None where the platform has no signal fd — Windows
    raises NotImplementedError, and Ctrl-C there keeps the old behaviour.
    """
    def on_ctrl_c():
        queue.put_nowait("/stop" if (render.in_turn or render.busy) else None)

    try:
        loop.add_signal_handler(signal.SIGINT, on_ctrl_c)
    except (NotImplementedError, OSError, ValueError):
        return None
    return lambda: loop.remove_signal_handler(signal.SIGINT)


def session_name_problem(name):
    """Why the core would refuse this session name, or None if it would not.

    The core's own rule, the one the WebUI and Discord's /session check too —
    checked here so a bad name is refused before the current session is left.
    """
    if not name or len(name) > 64 or "/" in name:
        return "session names are 1–64 characters with no `/`"
    return None


async def dial(http, url, session_name, token, say):
    """Open the websocket to one session; None (having said why) on failure."""
    query = f"session={quote(session_name)}"
    if token:
        query += f"&token={quote(token)}"
    try:
        return await http.ws_connect(f"{url}/ws?{query}", heartbeat=20)
    except aiohttp.WSServerHandshakeError as e:
        if e.status == 401:
            say("❌ The core refused the connection: core.token is set and no\n"
                "   matching one was offered. Pass it with\n"
                "     ./terminalUI.sh --token <secret>\n"
                "   or  CLAW_TOKEN=<secret> ./terminalUI.sh\n"
                "   (a core on this machine: its token in config.yaml is\n"
                "   picked up automatically)")
        else:
            say(f"❌ The core refused the handshake ({e.status}).")
    except aiohttp.ClientError as e:
        say(f"❌ Cannot reach the core at {url} ({e}).")
        say("   Start it first:  ./serve.sh")
    return None


async def show_sessions(http, url, token, current, render):
    """Bare /session: where this window is, and what else the core holds."""
    render.line(f"\n🆔 This window talks to '{current}'.")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with http.get(f"{url}/sessions", headers=headers,
                            timeout=aiohttp.ClientTimeout(total=5)) as r:
            r.raise_for_status()
            sessions = (await r.json()).get("sessions") or []
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        render.line(f"   (could not list the core's sessions: {exc})")
        sessions = []
    for s in sorted(sessions, key=lambda s: s.get("name") or ""):
        mark = "→" if s.get("name") == current else " "
        busy = " · turn running" if s.get("busy") else ""
        render.line(f"   {mark} {s.get('name')}  ({s.get('model')}, "
                    f"{s.get('messages', 0)} messages{busy})")
    render.line("   /session <name> switches — a new name starts a new session.")


async def run_client(url, session_name, render, token=""):
    lines = asyncio.Queue()
    loop = asyncio.get_running_loop()

    async with aiohttp.ClientSession() as http:
        ws = await dial(http, url, session_name, token, print)
        if ws is None:
            return 1

        async def pump(ws, ready):
            """Core → terminal."""
            async for msg in ws:
                if msg.type is not aiohttp.WSMsgType.TEXT:
                    continue
                # Parsed inside a try of its own. It used to sit above the
                # try meant to protect it, so a truncated or non-JSON frame
                # raised straight out of `async for` and killed the pump: the
                # terminal went on looking connected while nothing the core
                # said ever reached it again.
                try:
                    e = msg.json()
                except (ValueError, TypeError) as exc:
                    render.line(f"⚠️  ignored a malformed event from the core "
                                f"({type(exc).__name__})")
                    continue
                try:
                    _dispatch(e, render, ready)
                except Exception as exc:
                    # One unrenderable event must not silently kill the stream —
                    # which is exactly what a bare create_task() would do.
                    render.line(f"⚠️  could not render {e.get('t')!r}: "
                                f"{type(exc).__name__}: {exc}")
            # 1012 is SERVICE_RESTART, which the core sends only from its
            # /restart path. This client has no reconnect, so without keying on
            # it a restart someone triggered from the WebUI read here as an
            # unexplained drop — and the advice ("the core is down") was the
            # opposite of true, since the core is back a moment later.
            if ws.close_code == 1012:
                render.line("\n♻️  The core is restarting — it will be back in "
                            "a moment. Run ./terminalUI.sh again to reattach; "
                            "the conversation is kept.")
            else:
                render.line("\n⚠️  The core closed the connection.")
            await lines.put(None)

        def _dispatch(e, render, ready):
                if e.get("t") == "response":
                    if "info" in e:
                        render.show_info(e)
                    elif "behavior" in e:
                        if e.get("base"):
                            render.line(f"\n📄 Base behavior:\n{e['base']}")
                        if e.get("behavior"):
                            model = f" ({e['model']})" if e.get("model") else ""
                            render.line(f"\n📄 Model behavior{model}:\n{e['behavior']}")
                        if e.get("session_behavior"):
                            sess = f" ({e['session']})" if e.get("session") else ""
                            render.line(f"\n📄 Session behavior{sess}:\n"
                                        f"{e['session_behavior']}")
                        if e.get("skills"):
                            render.line(f"\n🧰 Skills catalog:\n{e['skills']}")
                        if e.get("memory"):
                            render.line(f"\n📄 Curated memory:\n{e['memory']}")
                        if not any(e.get(k) for k in
                                   ("base", "behavior", "session_behavior", "skills", "memory")):
                            render.line("\nNo behavior file loaded.")
                    elif "skill_list" in e:
                        render.show_skills(e)
                    elif "skill_text" in e:
                        render.line(f"\n🧰 {e['skill']} — {e['path']}\n"
                                    f"{e['skill_text']}")
                    elif "configured" in e:
                        render.line(f"\n🤖 Current: {e.get('current')}")
                        render.line(f"📋 Configured models: {', '.join(e['configured']) or '(none)'}")
                    elif "digest" in e:
                        # Bare /digest: the read-only half. The state-changing
                        # halves reply bare {ok}, their line comes from the
                        # session_state broadcast instead.
                        d = e["digest"]
                        render.line(f"\n📄 Digest: {'on' if d.get('on') else 'off'} — "
                                    f"{'your choice' if d.get('set_by') == 'you' else 'following config'}"
                                    f", {d.get('expandable', 0)} collapsed turn(s) to expand")
                    elif "expanded" in e and not e["expanded"].get("turns"):
                        # The no-op half of /digest expand. A real expansion
                        # announces itself with its digest_expanded broadcast,
                        # so this only sees the empty one — without it a typed
                        # command with nothing collapsed would print nothing.
                        render.line("\n📄 Nothing to expand — no collapsed turn "
                                    "in the window")
                    elif "changed" in e:
                        render.show_reload(e)
                    elif not e.get("ok"):
                        render.line(f"\n❌ {e.get('error')}")
                elif e.get("t") == "rollover_ask":
                    render.line(f"\n⚠️  Context at {e['used']}/{e['budget']} ({e['percent']}%).")
                    render.line(f"   Roll over to a new session? [y/N]  "
                                f"(no answer in {e['timeout_s']}s keeps it)")
                    render.pending_ask = e["request_id"]
                    # The core stops waiting after timeout_s and keeps the
                    # session; this has to stop waiting too. Without the
                    # deadline the id stayed pending for ever, and the next
                    # thing typed — any time later, including /quit — was sent
                    # as a reply to a request_id the core had long forgotten,
                    # which server.py drops without a word. The message simply
                    # vanished.
                    try:
                        timeout_s = float(e.get("timeout_s") or 0)
                    except (TypeError, ValueError):
                        timeout_s = 0.0
                    render.pending_until = time.monotonic() + (
                        timeout_s + ASK_SLACK_S if timeout_s > 0
                        else DEFAULT_ASK_TIMEOUT_S)
                else:
                    render.handle(e)
                    if e.get("t") == "hello":
                        ready.set()

        async def attach(ws):
            """Start rendering a freshly dialled socket; return its pump task."""
            ready = asyncio.Event()
            task = asyncio.create_task(pump(ws, ready))
            # Don't put a prompt on screen until the greeting has been drawn, or
            # the first redraw lands on a prompt readline has already printed.
            try:
                await asyncio.wait_for(ready.wait(), timeout=10)
            except asyncio.TimeoutError:
                render.line("⚠️  the core accepted the socket but sent no greeting")
            return task

        async def detach(ws, task):
            """Stop rendering a socket and close it. Cancelled first, so the
            pump's own "core closed the connection" ending — which also ends
            the input loop — never runs for a close we asked for."""
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await ws.close()

        pumping = await attach(ws)
        start_reader(loop, lines)
        render.prompt_shown = True
        unarm_ctrl_c = install_ctrl_c(loop, lines, render)

        while True:
            line = await lines.get()
            if line is None:
                break
            text = line.strip()
            if not text:
                continue

            pending = getattr(render, "pending_ask", None)
            if pending:                      # answering the rollover question
                answer = text.lower()
                live = time.monotonic() <= getattr(render, "pending_until", 0.0)
                # Only an actual yes or no, and only while the core is still
                # listening for one. Everything else is what the person meant
                # to say: this branch sits above the command dispatch, so an
                # unanswered question used to eat /quit, /stop and /info too —
                # and eat them into a dead request_id, so there was not even an
                # error to see.
                if live and answer in YES + NO:
                    render.pending_ask = None
                    await ws.send_json({"t": "rollover_reply", "request_id": pending,
                                        "yes": answer in YES})
                    continue
                render.pending_ask = None
                if not live:
                    render.line("   (the rollover question timed out — the "
                                "session was kept)")

            if text in ("/quit", "/exit"):
                break
            if text == "/session" or text.startswith("/session "):
                name = text[len("/session"):].strip()
                if not name:
                    await show_sessions(http, url, token, session_name, render)
                    continue
                if problem := session_name_problem(name):
                    render.line(f"   ❌ {problem}")
                    continue
                if name == session_name:
                    render.line(f"   already on '{name}'")
                    continue
                # Dial before leaving: a refused switch keeps this window
                # where it was instead of stranding it on no session at all.
                new_ws = await dial(http, url, name, token, render.line)
                if new_ws is None:
                    render.line(f"   still on '{session_name}'")
                    continue
                await detach(ws, pumping)
                # What belonged to the session just left. Its turn, if one is
                # running, carries on in the core — it just stops being drawn.
                render.reset_session()
                render.line(f"\n↪️  Left '{session_name}' — it keeps running in the core.")
                ws, session_name = new_ws, name
                pumping = await attach(ws)
                continue
            if text == "/reasoning":
                render.show_reasoning = not render.show_reasoning
                render.line(f"\n🧠 Reasoning display: "
                            f"{'ON' if render.show_reasoning else 'OFF'}")
                continue
            if text == "/stop":
                await ws.send_json({"t": "stop"})
                continue
            if text.startswith("/steering"):
                args = text[len("/steering"):].strip()
                if not args:
                    render.line("   /steering needs text — /steering the right IP is 10.0.0.5")
                else:
                    await ws.send_json({"t": "steering", "text": args})
                continue
            if text.startswith("/"):
                name, _, args = text[1:].partition(" ")
                await ws.send_json({"t": "command", "name": name, "args": args,
                                    "request_id": "c1"})
                continue
            await ws.send_json({"t": "submit", "text": text})

        # Hand Ctrl-C back now that nothing reads the queue: a handler left
        # armed fires into a dead queue, and removing it outright would leave
        # SIGINT at the OS default — a Ctrl-C in the moment before os._exit
        # would then kill the process quietly instead of printing the goodbye.
        # default_int_handler is what was in force before this client started.
        if unarm_ctrl_c:
            unarm_ctrl_c()
            signal.signal(signal.SIGINT, signal.default_int_handler)
        await detach(ws, pumping)
    return 0


def save_tty():
    """Snapshot the terminal settings, or None when stdin is not a tty.

    readline switches echo and line mode off while it waits in `input()` and
    switches them back on only when `input()` returns. The reader thread is
    always back inside `input()` by the time we leave, and `os._exit` runs no
    cleanup — so without this the shell inherits a terminal that no longer
    echoes what you type (Enter still works). Ctrl-D was the one exit that
    escaped it, because there the thread returns instead of reading again.
    """
    if termios is None:
        return None
    try:
        return termios.tcgetattr(sys.stdin.fileno())
    except (termios.error, OSError, ValueError):
        return None


def restore_tty(saved):
    if saved is None:
        return
    try:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved)
    except (termios.error, OSError, ValueError):
        pass


def main():
    ap = argparse.ArgumentParser(description="letsClaw terminal client")
    ap.add_argument("--session", "-s", default="terminal", help="session name to attach to")
    ap.add_argument("--url", help="core URL (default from config: core.bind/core.port)")
    ap.add_argument("--token", "-t",
                     help="the core.token shared secret (default: the CLAW_TOKEN env var, else core.token in the local config.yaml)")
    args = ap.parse_args()

    try:
        config = load_config()
    except Exception as e:
        print(f"❌ {e}")
        sys.exit(1)
    core_cfg = config.get("core", {})
    # config.core_url, not a local f-string: this client used to hand-build the
    # URL and so missed the wildcard-bind substitution the bot had, which broke
    # it on exactly the config README documents for serving other machines.
    url = args.url or core_url(core_cfg)
    # Same precedence the Discord bot uses: an explicit secret wins, then
    # the environment, then the core.token of the config this client just
    # read — a client on the same machine as its core needs no extra step.
    token = args.token or os.environ.get("CLAW_TOKEN") \
        or str(core_cfg.get("token") or "").strip()

    saved_tty = save_tty()
    install_completer(known_models(config))
    render = Renderer()

    print("\nletsClaw Terminal Chat")
    print(f"Connected to the core at {url}, session '{args.session}'.")
    # Kept in step with COMMANDS above by hand, which it had not been: /reload
    # and /steering shipped without ever reaching this line.
    print("Commands: " + ", ".join(sorted(COMMANDS)))
    print("(Tab completes commands and model names)")

    code = 0
    try:
        code = asyncio.run(run_client(url, args.session, render, token))
    except KeyboardInterrupt:
        pass
    except Exception:
        # The os._exit below runs from the finally whatever happens, which
        # means it also runs past an unhandled exception — bypassing the
        # default handler that would have printed the traceback and exited
        # non-zero. A crash looked exactly like a clean quit: same "Bye!",
        # same status 0, nothing to tell a script or a human otherwise.
        traceback.print_exc()
        code = 1
    finally:
        print("\n\nBye! 👋  (the core keeps running)" if not code
              else "\n\nExiting after an error.")
        sys.stdout.flush()
        restore_tty(saved_tty)
        # The stdin thread is parked in a blocking tty read and cannot be joined.
        os._exit(code)


if __name__ == "__main__":
    main()
