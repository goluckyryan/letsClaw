"""supervisor.py — one session watching, and optionally steering, the others.

The core already holds every conversation in one dict, so "see what the other
sessions are doing" needs no new transport: it needs a tool whose handler reads
`manager.sessions`. That is what this module is — seven such tools, plus the two
rules that make them safe to hand to a model:

*   **They exist only for a named session.** `SessionManager.tools_for` hands
    every other session the plain `tools.allow` set, so an ordinary session
    cannot reach these even if its model invents the call: `run_tools` looks the
    name up in that session's own list and answers "tool is not enabled" when it
    is absent. Authority is which tools exist, not what a prompt says.
*   **Writes are bounded and rate-limited.** `session_submit`, `session_stop`,
    `session_set_model` and `memory_edit` start a turn, kill one, move a session
    onto a different model or rewrite a shared file. Each respects the busy
    guard the WebSocket path enforces and counts against a sliding
    per-supervisor budget, so a confused supervisor loops at most
    `writes_per_hour` times and then reads a refusal.

A supervisor runs on its own model (`supervisor.model`). That is what keeps it
off a shared llama.cpp prefix cache it would otherwise evict: a different model
means a different engine and a different server-side slot, and its turns are
short by construction.

Nothing here imports `core` — the manager is passed in, the way `session.py`
takes a config dict rather than a Session.
"""

import asyncio
import re
import threading
import time
from collections import deque

import config as config_lib
import memory
import paths
from tools import Tool

# What one session_read may spend of a window. The tool surveys sessions, so its
# per-call budget sits far below the general tool clip.
MAX_TAIL_MESSAGES = 20
DEFAULT_TAIL_MESSAGES = 8
MAX_MESSAGE_CHARS = 1200
MAX_CARRYOVER_CHARS = 3000

# A fact is addressed by the heading it sits under, so "find it" and "write it"
# share one grammar. `## ` at column zero, one line, no reserved markers.
_HEADINGS = re.compile(r"^## +(.+?) *$", re.M)
_SAFE_TARGET = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_MAX_HEADING_CHARS = 120

MODES = ("add", "update", "retire")
DEFAULT_WRITES_PER_HOUR = 20

# Held inside the worker, so cancelling its awaiter cannot unlock an unfinished
# read–modify–write. All managers in this process share the resolved-path key.
_memory_locks = {}
_memory_locks_guard = threading.Lock()


def _memory_lock(path):
    with _memory_locks_guard:
        return _memory_locks.setdefault(path, threading.Lock())


# What a submitted task opens with in the receiving session's history. origin
# alone rides the turn_start event and then vanishes; the text is what that
# session's model actually reads, and what a later window greps in its journal.
# Same shape as core.CONTINUE_PROMPT's `[auto-continue]`: a real user message,
# saying plainly that the core's supervisor rather than a person wrote it.
TASK_PREFIX = "[supervisor:{who}] "


def config_section(config) -> dict:
    """The `supervisor:` block, or {} when it is missing or malformed."""
    raw = (config or {}).get("supervisor")
    return raw if isinstance(raw, dict) else {}


def supervisor_names(config) -> set:
    """Which session names supervise. Empty means the feature is off."""
    raw = config_section(config).get("sessions")
    if raw is None:
        return set()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(n).strip() for n in raw if str(n).strip()}


def supervisor_model(config):
    """The model supervisor sessions run on, or None for models.default_model."""
    value = config_section(config).get("model")
    return str(value) if value else None


def writes_per_hour(config) -> int:
    """The hourly write budget, floored at 1 (0 would mean nothing works).

    The absent key is handled here rather than passed to int_or: that helper
    warns on None, and "supervisor: with no writes_per_hour" is the ordinary
    case, not a bad value. A value that is present and junk still warns there.
    """
    raw = config_section(config).get("writes_per_hour")
    if raw is None:
        return DEFAULT_WRITES_PER_HOUR
    return max(1, config_lib.int_or(raw, DEFAULT_WRITES_PER_HOUR))


class State:
    """Which sessions supervise, what they run on, and how much writing is left.

    One object on the manager rather than four loose attributes: reload() calls
    `configure`, which moves the names and the limit while keeping the spent
    writes, so a /reload cannot refill an allowance a runaway supervisor has
    already burned through.
    """

    def __init__(self, config):
        # Sliding-hour write timestamps per supervisor name, and the tool set
        # built for each (each is bound to one name, since the budget is its own).
        self._hits = {}
        self._tools = {}
        self.configure(config)

    def configure(self, config):
        """Re-read the `supervisor:` block. Spent writes and cached tools apart:
        the names, model and limit move, the tool sets are dropped because the
        shared set they are built on may have moved, and the spent writes stay
        because an allowance burned through is still burned through."""
        self.names = supervisor_names(config)
        self.model = supervisor_model(config)
        self.limit = writes_per_hour(config)
        self._tools = {}

    def is_supervisor(self, name) -> bool:
        return bool(name) and name in self.names

    def take(self, who: str) -> bool:
        window = self._prune(who)
        if len(window) >= self.limit:
            return False
        window.append(time.monotonic())
        return True

    def left(self, who: str) -> int:
        return max(0, self.limit - len(self._prune(who)))

    def _prune(self, who: str) -> deque:
        seen = deque((t for t in self._hits.get(who, ())
                      if time.monotonic() - t < 3600), maxlen=max(self.limit, 1))
        self._hits[who] = seen
        return seen


def state_line(s, supervisors=()) -> str:
    """One session, as one line.

    Synchronous, and deliberately cheap: `sessions_list` builds one of these per
    session on the event loop, so it reads `measured()` — the server's figure —
    rather than `used_now()`, whose fallback re-counts every message in the
    window. On a full window that is ~100 ms of tokenizer per row, and the loop
    is shared with every session streaming through this process. A session that
    has never had a round measured says so instead of being estimated.
    """
    used, budget = s.measured(), s.budget
    if used is None:
        window = "unmeasured"
    elif budget:
        window = f"{int(used * 100 / budget)}% of {budget}"
    else:
        window = f"{used} tok"
    tag = " [supervisor]" if s.name in supervisors else ""
    msgs = len([m for m in s.history if m.get("role") != "system"])
    return (f"  {s.name}{tag}  {s.model_name}  "
            f"{'busy' if s.busy else 'idle'}  turn {s.turn_id}  {msgs} msg  "
            f"window {window}  clients {len(s.subscribers)}")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…[clipped]"


def _describe(m) -> str:
    """One history message as the supervisor sees it: who, when, what."""
    content = _clip(str(m.get("content") or ""), MAX_MESSAGE_CHARS)
    for tc in (m.get("tool_calls") or []):
        content += f"\n[called {(tc.get('function') or {}).get('name', '?')}]"
    kind = "digest" if m.get("digest") else m.get("role", "?")
    return f"[{kind} {m.get('at') or ''}]\n{content}".rstrip()


def render_session(s, budget_left: int, tail: int = DEFAULT_TAIL_MESSAGES) -> str:
    """A live session: its state, its handoff, its recent exchange."""
    tail = max(1, min(int(tail), MAX_TAIL_MESSAGES))
    parts = [state_line(s)]
    carry = s.carryover()
    if carry:
        parts.append("=== carryover this window is carrying ===\n"
                     + _clip(carry, MAX_CARRYOVER_CHARS))
    body = [m for m in s.history if m.get("role") != "system"][-tail:]
    parts.append(f"=== last {len(body)} message(s) ===\n"
                 + ("\n\n".join(_describe(m) for m in body) or "(none)"))
    path = s.journal_path()
    if path:
        parts.append("=== journal ===\n"
                     f"{path}\n"
                     "full reasoning and untruncated tool output: "
                     "`grep -n '^## turn' <path>`, then sed a range")
    else:
        parts.append("=== journal ===\nnone open (nothing written this window, "
                     "or journalling is off)")
    parts.append(f"writes left this hour: {budget_left}")
    return "\n\n".join(parts)


def _facts_text(target: str, text: str) -> str:
    """The file as the supervisor sees it: each fact, and the budget it costs."""
    sections = _sections(text)
    room = memory.MAX_CURATED_CHARS
    head = (f"{target}.md: {len(text)}/{room} characters "
            f"(a file over {room} is not injected at all), {len(sections)} fact(s)")
    if not sections:
        return head + "\nno '## ' fact headings yet — add one with mode=add"
    blocks = [f"## {h}\n{_clip(text[a:b].strip(), MAX_MESSAGE_CHARS)}"
              for h, a, b in sections]
    return head + "\n\n" + "\n\n".join(blocks)


def _sections(text: str):
    """[(heading, start, end)] of every `## ` block, in file order."""
    marks = list(_HEADINGS.finditer(text))
    return [(m.group(1), m.start(),
             marks[i + 1].start() if i + 1 < len(marks) else len(text))
            for i, m in enumerate(marks)]


def build_supervisor_tools(mgr, who: str, max_output: int = 8000) -> list:
    """The extra tools of supervising session `who`.

    `who` is bound per session because the write budget is per supervisor and
    the handler has no other way to know whose allowance it is spending. The
    manager is closed over: these tools exist to read its live session registry,
    which nothing else holds.
    """

    def left() -> int:
        return mgr.supervisor.left(who)

    def spent() -> str | None:
        """Take one write from the budget, or say why it was refused.

        Every tool with an effect pays: a supervisor whose model has gone
        circular can then do at most `writes_per_hour` damage per hour, and
        reads stay free so that watching costs nothing.
        """
        if not mgr.supervisor.take(who):
            return (f"error: {who} has used its {mgr.supervisor.limit} writes "
                    "for this hour — report what you would do instead of doing it")
        return None

    async def sessions_list() -> str:
        # No to_thread: this reads the in-memory registry, and the event loop
        # cannot interleave a mutation into it. Pushing it to a worker would
        # only create exactly that race while gaining nothing.
        rows = [state_line(s, mgr.supervisor.names) for s in mgr.sessions.values()]
        return (f"{len(rows)} session(s) on this core; supervisors: "
                f"{', '.join(sorted(mgr.supervisor.names)) or 'none'}\n"
                + "\n".join(rows)
                + f"\n\nwrites left this hour: {left()}")

    async def session_read(name: str, tail: int = DEFAULT_TAIL_MESSAGES) -> str:
        s = mgr.sessions.get(name)
        if s is None:
            known = ", ".join(sorted(mgr.sessions)) or "none"
            return f"error: no session {name!r} on this core. Loaded: {known}"
        return render_session(s, left(),
                              max(1, min(int(tail or DEFAULT_TAIL_MESSAGES),
                                         MAX_TAIL_MESSAGES)))

    async def session_steer(name: str, text: str) -> str:
        if not (text or "").strip():
            return "error: text is required"
        s = mgr.sessions.get(name)
        if s is None:
            return f"error: no session {name!r} on this core"
        if name == who:
            # Its own turn is the one running this call, so a steer would land
            # as a second user message inside the turn that is answering.
            return "error: a supervisor cannot steer itself — just say it"
        if not s.busy:
            # Free, as `nothing to stop` is: an idle target is a lookup, not a
            # write, and charging it would make a survey of idle sessions cost
            # its allowance.
            return f"{name}: not steered — no turn running there"
        if (refused := spent()):
            return refused
        # add_steering re-checks busy under its own terms; a target that finished
        # its turn in between is a steer that did not happen, and the answer says
        # so rather than claiming one.
        if not s.add_steering(TASK_PREFIX.format(who=who) + text):
            return f"{name}: not steered — its turn ended first"
        return f"steered {name}: picked up at its next round"

    async def session_submit(name: str, text: str) -> str:
        if not (text or "").strip():
            return "error: text is required"
        if mgr.restarting:
            return "error: the core is restarting — nothing can be submitted now"
        s = mgr.sessions.get(name)
        if s is None:
            return f"error: no session {name!r} on this core"
        if name == who:
            # Busy by construction while it is answering, so this can only ever
            # be refused — and saying why is better than a busy error that reads
            # like a race.
            return "error: a supervisor cannot task itself — /new or another session"
        if s.busy:
            return f"error: {name} is busy — a turn is already running there"
        if (refused := spent()):
            return refused
        # start_turn re-checks busy and returns None instead of queueing, so a
        # submit that raced a client's own submit is refused rather than run
        # against a context neither sender saw.
        task = s.start_turn(TASK_PREFIX.format(who=who) + text,
                            origin=f"supervisor:{who}"[:64])
        return (f"submitted to {name}; its turn is running" if task
                else f"error: {name} refused the submit — a turn is running")

    async def session_stop(name: str) -> str:
        s = mgr.sessions.get(name)
        if s is None:
            return f"error: no session {name!r} on this core"
        if name == who:
            # /stop is the human's way to cut this turn; a model cutting its own
            # turn mid-tool would lose the answer it is building for nothing.
            return "error: a supervisor cannot stop itself — use /stop"
        if not s.busy:
            # Checked before the budget, so a supervisor that asks repeatedly
            # what is not running pays nothing for the question.
            return f"{name}: nothing to stop — no turn is running"
        if (refused := spent()):
            return refused
        return (f"stopped {name}" if s.stop_turn()
                else f"{name}: nothing to stop — no turn is running")

    async def session_set_model(name: str, model: str) -> str:
        if not (model or "").strip():
            return ("error: model is required. Configured: "
                    f"{', '.join(config_lib.known_models(mgr.config)) or '(none)'}")
        want = model.strip()
        # Validated against the config before anything is spent or touched: a
        # typo costs nothing, and `use_model` would raise the same ValueError
        # further down, after the ssh forward has been tried.
        if want not in config_lib.known_models(mgr.config):
            return (f"error: {want!r} is not a configured model. Configured: "
                    f"{', '.join(config_lib.known_models(mgr.config)) or '(none)'}")
        s = mgr.sessions.get(name)
        if s is None:
            return f"error: no session {name!r} on this core"
        if name == who:
            # It would work — and then its own next round would run on a model
            # that has never seen this conversation's cache, inside the turn
            # that is answering. A person can do that to themself with /model.
            return "error: a supervisor cannot move itself — use /model"
        if s.busy:
            # Free, as an idle steer is. Mid-turn is a different question from
            # a queued switch: the engine, the window, the behavior file and
            # the server's cache slot all move at once, and moving them under
            # a round in flight is not what anyone asked for.
            return (f"error: {name} is busy — session_stop it first, or wait "
                    "for its turn to finish")
        if s.model_name == want:
            # Nothing to do, so nothing to charge: a supervisor surveying the
            # fleet should not pay an allowance for confirming a fact.
            return f"{name}: already on {want}"
        if (refused := spent()):
            return refused
        moved_from = s.model_name
        # switch_model, not use_model: it holds the turn lock, re-reads the
        # budget and behavior layers, emits session_state so every attached
        # client sees the move, and persists it so the session wakes on this
        # model after a restart. Bypassing it is how a session ends up on one
        # model with another model's window.
        reply = await s.switch_model(want)
        if not reply.get("ok"):
            # The attempt reached the network and failed — unreachable model,
            # dead ssh path. Charged, because unlike the checks above it was
            # not a mistake the answer could have prevented for free.
            return (f"error: {name} stayed on {s.model_name} — {reply.get('error')} "
                    f"({left()} write(s) left this hour)")
        return (f"{name}: {moved_from} → {reply['model']} "
                f"(window {reply['budget']} tok). It persists across a restart; "
                f"{left()} write(s) left this hour")

    async def memory_edit(target: str = "global", mode: str | None = None,
                          heading: str = "", body: str = "") -> str:
        return await _memory_edit(mgr, who, target, mode, heading, body)

    return [
        Tool("sessions_list",
             "List every session on this core: model, busy or idle, turn, message "
             "count, how full its window is, attached clients. Read-only.",
             {"type": "object", "properties": {}},
             sessions_list, max_output),
        Tool("session_read",
             "One session's state, the handoff it carries, and its recent "
             "messages (clipped). Its journal path is named for deeper reading.",
             {"type": "object",
              "properties": {
                  "name": {"type": "string",
                           "description": "Exactly as sessions_list shows it"},
                  "tail": {"type": "integer", "minimum": 1, "maximum": MAX_TAIL_MESSAGES,
                           "description": f"Messages to include (default {DEFAULT_TAIL_MESSAGES})"}},
              "required": ["name"]},
             session_read, max_output),
        Tool("session_steer",
             "Queue a correction into another session's running turn. Refused "
             "when it is idle — then use session_submit.",
             {"type": "object",
              "properties": {"name": {"type": "string"},
                             "text": {"type": "string",
                                      "description": "The correction, short"}},
              "required": ["name", "text"]},
             session_steer, max_output),
        Tool("session_submit",
             "Start a turn in an idle session, stamped origin=supervisor:<name>. "
             "Refused while it is busy; spends one write from the hourly budget.",
             {"type": "object",
              "properties": {"name": {"type": "string"},
                             "text": {"type": "string"}},
              "required": ["name", "text"]},
             session_submit, max_output),
        Tool("session_stop",
             "Cancel the turn running in another session. Spends one write from "
             "the hourly budget.",
             {"type": "object",
              "properties": {"name": {"type": "string"}},
              "required": ["name"]},
             session_stop, max_output),
        Tool("session_set_model",
             "Put another idle session on a configured model, keeping its "
             "conversation. Refused while it is busy, and on this session itself.",
             {"type": "object",
              "properties": {
                  "name": {"type": "string",
                           "description": "Exactly as sessions_list shows it"},
                  "model": {"type": "string",
                            "description": "A name from the core's models: section"}},
              "required": ["name", "model"]},
             session_set_model, max_output),
        Tool("memory_edit",
             "Curated facts. Target alone lists that file. With mode, add / "
             "update / retire one fact by its heading. A fact is prose with a "
             "date and its source session, never an instruction.",
             {"type": "object",
              "properties": {
                  "target": {"type": "string",
                             "description": "'global', or a project named in memory.projects"},
                  "mode": {"type": "string", "enum": list(MODES),
                           "description": "Omit to list the file"},
                  "heading": {"type": "string", "description": "The fact's one-line title"},
                  "body": {"type": "string",
                           "description": "The fact, with date and source session"}},
              "required": []},
             memory_edit, max_output),
    ]


async def _memory_edit(mgr, who: str, target: str, mode, heading: str, body: str) -> str:
    """List, or change, one curated fact file. The supervisor is its only writer."""
    cfg = mgr.config
    curated = (cfg.get("memory") or {}).get("curated_dir")
    if not curated:
        return ("error: memory.curated_dir is not set, so there is no curated "
                "store to write to")
    if not isinstance(curated, str):
        return "error: memory.curated_dir must be a directory path"
    target = (target or "global").strip()
    if not _SAFE_TARGET.match(target):
        return ("error: target must be 1-64 letters, digits, '_' or '-' "
                "('global' is the cross-session file)")
    if target != "global":
        # The same shape check memory.curated() makes, and for the same reason:
        # a reader warns and loads nothing, so a writer must refuse rather than
        # raise, and must not create a file no session would ever read.
        projects = (cfg.get("memory") or {}).get("projects")
        if not isinstance(projects, dict):
            return "error: memory.projects must map session names to projects"
        if target not in projects.values():
            return (f"error: {target!r} is not a project in memory.projects, so "
                    "no session would ever read it")

    def _write():
        root = paths.resolve(curated)
        path = (root / f"{target}.md").resolve()
        if path.parent != root:
            return "error: target resolves outside memory.curated_dir"
        with _memory_lock(path):
            return _edit(path)

    def _edit(path):
        text = (path.read_text(encoding="utf-8", errors="replace")
                if path.is_file() else "")

        if mode is None:
            return _facts_text(target, text)
        if mode not in MODES:
            return f"error: mode must be one of {', '.join(MODES)}"
        # title, not heading: assigning to `heading` here would make it a local
        # of this function and reading the argument above would raise.
        title = (heading or "").strip()
        if not title or len(title) > _MAX_HEADING_CHARS or "\n" in title:
            return f"error: heading must be one line of 1-{_MAX_HEADING_CHARS} characters"
        if mode != "retire" and not body.strip():
            # retire takes a heading and nothing else: it deletes, so a body
            # would be an instruction the caller did not need to give.
            return "error: body must state the fact, with its date and source session"
        if "===" in title + body or title.startswith("#"):
            return "error: '===' and '#' are reserved prompt markers"

        room = memory.MAX_CURATED_CHARS
        entry = f"## {title}\n{body.strip()}\n\n"
        found = [s for s in _sections(text) if s[0].lower() == title.lower()]
        if mode == "add" and found:
            return (f"error: '{title}' is already in {target}.md — "
                    "use mode=update to replace it")
        if mode != "add" and not found:
            return (f"error: no fact titled '{title}' in {target}.md — "
                    "use mode=add")
        if mode == "add":
            new = (text.rstrip() + "\n\n" + entry) if text.strip() else entry
        else:                                   # update and retire share the splice
            start, end = found[0][1], found[0][2]
            new = text[:start] + (entry if mode == "update" else "") + text[end:]
        if len(new) > room:
            return (f"error: the file would be {len(new)}/{room} characters and "
                    f"would stop being injected — retire a fact first "
                    f"({', '.join(h for h, _, _ in _sections(new)) or 'none'})")

        if not mgr.supervisor.take(who):
            return (f"error: {who} has used its {mgr.supervisor.limit} writes for "
                    "this hour — report the proposed edit to the user instead")
        path.parent.mkdir(parents=True, exist_ok=True)
        paths.atomic_write(path, new)
        return (f"{mode} '{title}' in {path} — {len(new)}/{room} characters, "
                f"{mgr.supervisor.left(who)} write(s) left this hour. "
                "Windows pick it up at the next rollover, /clear, /new or /model.")

    return await asyncio.to_thread(_write)
