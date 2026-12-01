# Long-term memory + supervisor session — plan

Status: **step 1 implemented; steps 2–4 planned**. Curated memory and keyword recall are implemented without a supervisor. The questions at the end concern the remaining supervisor work.

Goal, in two parts that share one owner:

1. **Memory that is read back** — what one window or session learns reaches the next, as curated facts rather than a pile of summaries.
2. **A supervisor session** — one session that can see every other session on the core, read what each is doing, and steer, task or stop them.

The supervisor is the natural single writer of curated memory, which is why the two sit in one plan.

## What exists today

### Memory

- `append_handoff()` in `source/session.py` appends every rollover handoff to `state/memory_store/long_term.md` (`memory.long_term_file`), under `## <stamp>  [<session>]  (<model>)`, behind `_handoff_lock`.
- `recall` searches that file and the session index on demand. `memory.curated_dir` opts into global and explicitly mapped project facts, injected above the carryover at window rebuilds. `/behavior` displays the loaded facts.
- Curation is manual; there is no automatic promotion of a handoff into current facts. See the README's [Long-term memory](../README.md#long-term-memory) and the architecture's [curated memory and recall](architecture.md#curated-memory-and-recall).
- `Session.delete` deliberately leaves the handoff blocks in place: no single session owns the file.

### Remaining memory gaps

- The handoff journal is episodic, not authoritative: repeated and superseded facts need human curation.
- Keyword recall searches bounded recent tails, not the whole unbounded journal and not semantic similarity.
- Global facts are shared across sessions; project facts require explicit session-to-project mapping. Recall itself is cross-session.
- A supervisor-owned writer and automatic consolidation remain steps 3–4.

### Pieces a supervisor can reuse

- One core process holds every session in `core.sessions`.
- `Session.add_steering()` — the `steering` verb in `docs/protocol.md` — already queues a correction into a running turn.
- `submit` carries `origin`, so a message can say who sent it.
- `state/sessions/index.jsonl`, the per-session journals and `state/live/` already record what each session did.
- The busy guard and turn lock in `Session.command` already define which actions are safe mid-turn.

## Design

### 1. Memory: two layers

| Layer | File | Write mode | Role |
|---|---|---|---|
| Episodic (journal) | `state/memory_store/long_term.md` | append-only, as today | What happened, with provenance |
| Semantic (curated) | `state/memory_store/global.md`, `state/memory_store/<project>.md` | edited in place | What is true now: user preferences, setup, project facts |

- Each curated fact carries a date and the session it came from, and can be updated or retired.
- **Read-back:** the relevant curated file is injected into the system prompt beside the session MD. It stays short by construction. A `recall` tool searches the journal and `index.jsonl` by keyword; semantic search (`models/todo.md`) can replace the keyword match later. The whole journal is never injected.
- **Consolidation:** at rollover the summariser also proposes edits to the curated file (add / update / retire). This is the judgement step, owned by the supervisor (step 4).
- **Boundary:** the session MD is behavior (how to act); memory is fact (what is true). They stay in separate files.

Prompt-placement rule from `docs/architecture.md` holds: the carryover stays last in `history[0]`, so curated memory goes before it.

### 2. Supervisor session

An ordinary session with an extra tool set, enabled by config (for example `supervisor: [<session name>]`). Ordinary sessions never see these tools.

| Tool | Purpose | Notes |
|---|---|---|
| `sessions_list` | name, model, busy/idle, tokens used, last activity | read-only, cheap |
| `session_read(name, since \| last_n)` | what a session has been doing | digests and handoffs by default, not raw transcripts |
| `session_steer(name, text)` | correct a running turn | wraps `add_steering()` |
| `session_submit(name, text)` | give an idle session a task | `origin=supervisor:<name>` |
| `session_stop(name)` | halt a session going off the rails | same path as the `stop` verb |
| `memory_edit` | update curated facts | the supervisor is the only writer |

**Trigger model**, cheapest first:

1. **Pull** — Ryan asks; the supervisor reads state.
2. **Events** — turn end, rollover, error or a stuck turn enqueue an event for the supervisor, which reviews them in batches.
3. Timed polling is out: it spends tokens for nothing.

### Risks to design around

- **Prefix-cache eviction.** On llama.cpp a supervisor sharing the server can evict other sessions' slots (the README's sub-agent note). Give it its own endpoint or model, or keep its turns short and fresh.
- **Feedback loops.** A supervisor message triggers a turn, whose events reach the supervisor, which sends another message. Events caused by its own messages are ignored, and writes are rate-limited.
- **Authority in shared channels.** Discord channels have humans in them. Supervisor messages are visibly tagged; in human channels it may be limited to suggesting.
- **Busy sessions.** Every write respects the busy guard and turn lock.
- **Blocking.** Reading journals and the index goes through `asyncio.to_thread`.
- **Scope.** Sessions on a remote core (e.g. dcs0) are out of reach in the first version.

## Build order

Each step stands on its own.

1. **Curated memory + read-back — implemented.** Opt-in `global.md` / `<project>.md`, explicit session-to-project mapping, bounded prompt injection and keyword `recall`. No supervisor needed; no automatic journal migration.
2. **Supervisor, read-only** — `sessions_list`, `session_read`.
3. **Supervisor, write** — `session_steer`, `session_submit`, `session_stop`, with origin tagging and a rate limit.
4. **Events + consolidation** — event hooks into the supervisor; the supervisor curates memory at rollover.

## Open questions

1. **"Guide" means what?** Monitor and correct what sessions are already doing, or plan and dispatch work to them?
2. **Autonomy.** Suggest only (Ryan approves), or act directly?
3. **Which model runs the supervisor?** Decides the cache-eviction risk.
4. **Additional memory scope.** The implementation uses global plus explicitly mapped project facts. Is a separate per-session layer needed later?

## Not yet checked

- How much the handoff blocks actually repeat each other (only headings were counted).
- The detailed format of the session journals.
- How `state/live/` would be read from inside a tool.

These are checked before steps 2 and 4 are designed in detail.
