# Supervisor — what is left

Status: **supervision and curated-memory writing are implemented** — see
[architecture.md § Supervisor](architecture.md#supervisor) and the README's
[The supervisor session](../README.md#the-supervisor-session). What remains is
the trigger and the judgement: nothing hands the supervisor an event to react
to, and it curates only when asked to.

## Built

| piece | where |
|---|---|
| Curated facts read back into the prompt, bounded and opt-in | `memory.curated_dir`, `memory.projects`, `memory.curated()` |
| Keyword recall of the handoff journal and session index | the `recall` tool |
| A session that can list, read, steer, task and stop the others | `supervisor.sessions`, `supervisor.build_supervisor_tools` |
| Move a supervised session onto another model, keeping its conversation | `session_set_model` → `Session.switch_model` |
| Its own model, so watching does not evict the supervised sessions' prefix caches | `supervisor.model` |
| A per-supervisor hourly budget on writes | `supervisor.writes_per_hour`, `supervisor.State` |
| The only writer of the curated files | `memory_edit` |

`supervisor: {sessions: [name], model: name}` is the whole setup; the tools
exist for that name and for no other session.

## Open work

### 1. Events — the thing that makes it a supervisor rather than a command

Today it runs when a person submits something to it. Timed polling is out: it
spends tokens on nothing. The shape that fits the existing design is an event
queue on the manager — turn end, rollover, error, a turn that has run past a
threshold — drained in batches when the supervisor is next idle.

Three problems to solve in one change, and they are the reason this is not
already in:

- **Feedback loops.** A supervisor's submit starts a turn, whose turn-end event
  reaches the supervisor, which submits again. Events caused by a turn whose
  `origin` is the supervisor must not enqueue anything. The origin rides
  `turn_start` and `start_turn`, so the information is there; the queue must use
  it.
- **Where the queue lives.** The core has no scheduler. A rollover already runs
  inline in the turn that triggers it, which is the precedent — but a batch of
  five finished turns is a new turn started in a session nobody asked anything
  of, and it must not be able to interleave with a turn a person is waiting on.
  `start_turn` already refuses when busy, which is the right default: drop the
  batch and let the next one carry it, rather than queue work behind a person.
- **Cost per event.** One supervisor turn per event is expensive. The queue
  exists so that several finished turns are reviewed in one turn, which means
  the batch has to be summarised cheaply before it reaches the model —
  `sessions_list` plus one line per event, not five `session_read` calls.

### 2. Consolidation — proposing facts, not just writing them

`memory_edit` can add, update and retire a fact; nothing decides *when* a fact
is worth adding. The intended source is the handoff journal: at rollover, the
supervisor reads the new handoff block and proposes edits to `global.md` or the
project file.

Design constraints that the write path already enforces and the judgement step
must not fight:

- Each curated file has a 4,000-character injection ceiling, and
  `memory_edit` refuses a write that would breach it. A consolidator that only
  adds fills the file and then fails; it has to retire as readily as it adds.
- The journal stays append-only. Consolidation reads it and writes the curated
  file; it never rewrites history.
- A fact is prose with a date and its source session, never an instruction —
  it is injected into a system prompt.

The open question is authority. A supervisor that edits shared memory
unattended can retire a fact Ryan still wants; the same tool asked for by name
cannot. The likely answer is a `memory.consolidate: ask|auto` split — `ask`
writes a proposal into a file for a person to approve, `auto` writes the facts —
rather than a choice made once at config time.

### 3. Relieving an over-full session

A session whose window has run past its budget is visible in `sessions_list` and
nothing a supervisor can do about it. `dudus-den-analysis_11c` sits at 226% of a
100k window over 716 messages: the trip fired, the window kept going, and the
only tools that answer are `/compact`, a rollover, or a bigger model — none of
which a supervisor holds.

`session_set_model` is the first third of that relief and deliberately not the
rest: moving a full session onto a larger window is the cheapest fix when one is
configured, and it is already there. The missing siblings are a
`session_rollover` (the `/rollover` command's body, which already returns a
clean error when it cannot archive) and possibly a per-session window resize.
Neither is built, and `session_rollover` should not be added casually: a
rollover writes a handoff summarised by a model, so it costs a turn of the
target's model to save a turn of the supervisor's. Decide whether that is
charged to the supervisor's budget or exempt, and whether a supervisor may
trigger it unattended, before writing it.

### 4. Smaller items, each needing no design

- **`/sessions` as a command**, not just a tool: `SessionManager.describe()`
  already returns the rows, and the WebUI sidebar already draws them. A
  supervisor would get the same view without paying for a tool round.
- **Per-session memory scope.** Facts are global or project-level, and a project
  is a hand-written `memory.projects` entry. Whether a third scope earns its
  prompt cost is unmeasured.
- **Supervising another core.** The tools read `manager.sessions`, so a remote
  core is out of reach; the WebUI already speaks to one remote core at a time,
  and there is no reason to merge the two views.

## Questions the implementation answered

- **"Guide" means what?** Both halves exist and are separately usable: read
  (`sessions_list`, `session_read`) and correct (`session_steer`,
  `session_stop`, `session_submit`). Plan-and-dispatch is a prompt, not a
  feature.
- **Autonomy.** Direct, but bounded: the hourly budget is the ceiling, and a
  refused write tells the supervisor to report instead of doing.
- **Which model?** `supervisor.model`, because a different model is a different
  prefix-cache slot — and now also `session_set_model`, which moves a session
  it supervises onto any configured model, so the fleet can be split across
  servers without anyone typing `/model` in each session.
