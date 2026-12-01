"""Opt-in curated facts and bounded, keyword-only recall of existing records."""

from collections import deque
import re

import paths
import session as store

MAX_CURATED_CHARS = 4000  # per file; reject, never inject a partial fact

# shortcut: recall scans recent tails only; add an index when older hits matter.
MAX_SCAN_BYTES = 2 * 1024 * 1024  # per source, newest bytes
MAX_LINE_CHARS = 600
MEMORY_MARKER = "\n\n=== MEMORY ===\n"


def curated(config, session_name):
    """Global plus explicitly mapped project facts; no inferred cross-session scope."""
    cfg = config.get("memory") or {}
    if not cfg.get("curated_dir"):
        return ""
    if not isinstance(cfg["curated_dir"], str):
        return "[memory unavailable: memory.curated_dir must be a directory path]"
    try:
        root = paths.resolve(cfg["curated_dir"]).resolve()
    except (OSError, ValueError) as e:
        return f"[memory unavailable: {e}]"
    projects = cfg.get("projects") or {}
    if not isinstance(projects, dict):
        return "[memory unavailable: memory.projects must map session names to projects]"
    project = projects.get(session_name)
    names = ["global"]
    warnings = []
    if project is not None:
        if (not isinstance(project, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project)
                or project == "global"):
            warnings.append("[project memory skipped: invalid project name]")
        else:
            names.append(project)
    blocks = []
    for name in names:
        try:
            path = (root / f"{name}.md").resolve()
            if path.parent != root:
                raise ValueError("symlink leaves curated directory")
            with path.open(encoding="utf-8") as f:
                text = f.read(MAX_CURATED_CHARS + 1)
            if len(text) > MAX_CURATED_CHARS:
                raise ValueError(f"exceeds {MAX_CURATED_CHARS} characters")
            if any(marker in text for marker in
                   ("=== CONTINUED SESSION ===", "=== MEMORY ===")):
                raise ValueError("contains a reserved prompt marker")
            if text.strip():
                blocks.append(f"### {name} ({path})\n{text.strip()}")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError, ValueError) as e:
            warnings.append(f"[memory {name} skipped: {e}]")
    return "\n\n".join(blocks + warnings)


def recall(config, query, limit=5):
    """Search the handoff journal and session index; return lines with provenance."""
    if not isinstance(query, str) or not query.strip() or len(query) > 512:
        raise ValueError("query must be nonempty text, at most 512 characters")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("limit must be an integer from 1 to 20 (per source)")
    terms = query.casefold().split()
    cfg = config.get("memory") or {}
    sources = [paths.resolve(cfg.get("long_term_file"), store.DEFAULT_LONG_TERM),
               store.sessions_dir(config) / store.INDEX_NAME]
    output = []
    for path in sources:
        try:
            with path.open("rb") as f:
                size = f.seek(0, 2)
                start = max(0, size - MAX_SCAN_BYTES)
                f.seek(start)
                data = f.read(MAX_SCAN_BYTES)
            if start:
                # A partial first line is not a valid record or source heading.
                data = data.partition(b"\n")[2]
                output.append(f"{path}: searched newest {MAX_SCAN_BYTES} bytes only")
            text = data.decode("utf-8", errors="replace")
            matches = deque(maxlen=limit)
            heading = ""
            for number, line in enumerate(text.splitlines(), 1):
                if re.match(r"^## \d{4}-\d{2}-\d{2}.*\[.+\]", line):
                    heading = line[:MAX_LINE_CHARS]
                folded = line.casefold()
                if all(term in folded for term in terms):
                    # Tail scans cannot claim absolute line numbers.
                    where = f"tail line {number}" if start else f"line {number}"
                    at = folded.find(terms[0])
                    lo = max(0, at - 120)
                    snippet = line[lo:lo + MAX_LINE_CHARS]
                    if lo:
                        snippet = "…" + snippet
                    if lo + MAX_LINE_CHARS < len(line):
                        snippet += "…"
                    matches.append(f"{path} ({where})\n{heading}\n{snippet}".strip())
            output.extend(reversed(matches))
        except FileNotFoundError:
            continue
        except OSError as e:
            output.append(f"{path}: could not read: {e}")
    return "\n\n".join(output) or "No matching memory records."
