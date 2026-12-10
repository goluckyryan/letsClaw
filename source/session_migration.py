"""Recoverable, all-or-nothing renames for the session store.

The caller holds the store gate and the session's turn/save locks. A durable
undo journal precedes every mutation. Startup rolls back uncommitted work and
finishes committed work before any live session is loaded.
"""
import hashlib
import json
import os
import re
from pathlib import Path

import paths


def rewrite(value, replacements):
    if isinstance(value, str):
        if not replacements:
            return value
        pattern = '|'.join(re.escape(key) for key in sorted(replacements, key=len, reverse=True))
        return re.sub(pattern, lambda match: replacements[match[0]], value)
    if isinstance(value, list):
        return [rewrite(v, replacements) for v in value]
    if isinstance(value, dict):
        return {k: rewrite(v, replacements) for k, v in value.items()}
    return value


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove(path):
    if path.exists():
        path.unlink()
        _sync_dir(path.parent)


def recover(journal):
    if not journal.exists():
        return
    data = json.loads(journal.read_text())
    committed = data['committed']
    side = 'after' if committed else 'before'
    for item in data['files']:
        if item[side] is not None:
            paths.atomic_write(Path(item['path']), item[side])
    for item in data['files']:
        if item[side] is None:
            _remove(Path(item['path']))
    _remove(journal)


def commit(journal, changes):
    files = [{'path': str(p), 'before': p.read_text() if p.exists() else None,
              'after': text} for p, text in changes.items()]
    record = {'committed': False, 'files': files}
    paths.atomic_write(journal, json.dumps(record, ensure_ascii=False))
    try:
        # Every destination is durable before any source is removed.
        for item in files:
            if item['after'] is not None:
                paths.atomic_write(Path(item['path']), item['after'])
        for item in files:
            if item['after'] is None:
                _remove(Path(item['path']))
        record['committed'] = True
        paths.atomic_write(journal, json.dumps(record, ensure_ascii=False))
    except BaseException:
        recover(journal)
        raise
    # Once committed, cleanup cannot turn success into a reported failure.
    try:
        _remove(journal)
    except OSError:
        pass


def plan(store, payload, old, new, config, behavior_paths):
    sid = payload['session_id']
    live = store.live_dir(config)
    archive = store.sessions_dir(config)
    changes, moves, documents = {}, {}, {}
    new_live = store.live_path(new, config)
    if new_live.exists():
        raise FileExistsError(f'destination live session exists: {new}')
    # The stable id includes archives made under any earlier name. Legacy
    # artifacts are accepted only with exact metadata, never a lossy slug alone.
    for root in {live, archive}:
        if not root.exists():
            continue
        for path in root.iterdir():
            is_json = '.json' in path.suffixes
            if not path.is_file() or not (is_json or '.md' in path.suffixes) or path.name.startswith('.'):
                continue
            text = path.read_text()
            try:
                data = json.loads(text) if is_json else None
            except ValueError:
                if path.name.startswith(sid + '_') or path == store.live_path(old, config):
                    raise
                continue
            owns = (isinstance(data, dict) and
                    (data.get('session_id') == sid or
                     (not data.get('session_id') and
                      (data.get('name') == old or data.get('session') == old))))
            if not is_json:
                header = text.split('## ', 1)[0]
                owns = (f'session_id: `{sid}`' in header or
                        ('session_id:' not in header and text.startswith(f'# {old} — ')))
            documents[path] = (text, data)
            if not owns:
                continue
            old_live = store.live_path(old, config)
            if path == old_live:
                target = new_live
            elif root == live and path.name.startswith(old_live.name + '.'):
                target = path.with_name(new_live.name + path.name[len(old_live.name):])
            elif root == live:
                # Historical live snapshots remain backups, never competing
                # with the canonical live file during startup restore.
                digest = hashlib.sha1(path.name.encode()).hexdigest()[:8]
                target = path.with_name(f'{new_live.name}.previous-{digest}.bak')
            else:
                # Keep timestamp, suffix and uniqueness; do not collapse archives
                # made at the same instant under different historical names.
                match = re.search(r'_(\d{4}-\d\d-\d\dT.*)$', path.name)
                if match:
                    target = path.with_name(f'{sid}_{store._safe(new)}_{match[1]}')
                else:
                    target = path.with_name(f'{sid}_{store._safe(new)}_{path.name}')
                base, number = target, 2
                while target in moves.values():
                    target = base.with_name(f'{base.stem}-{number}{base.suffix}')
                    number += 1
            if target != path and target.exists():
                raise FileExistsError(f'destination artifact exists: {target}')
            moves[path] = target
    b_old, b_new = behavior_paths
    if b_old and b_new and b_old.exists() and b_old != b_new:
        if b_new.exists():
            raise FileExistsError(f'destination behavior exists: {b_new}')
        moves[b_old] = b_new
        documents[b_old] = (b_old.read_text(), None)
    refs = {str(a): str(b) for a, b in moves.items() if a != b}
    # Carryover paths are absolute; index references are handled separately.
    for path, (text, data) in documents.items():
        target = moves.get(path, path)
        if data is not None:
            revised = rewrite(data, refs)
            if path not in moves and revised == data:
                continue
            data = revised
            if path in moves:
                for key in ('name', 'session'):
                    if key in data:
                        data[key] = new
            updated = json.dumps(data, ensure_ascii=False, indent=2)
        else:
            updated = rewrite(text, refs)
            if path in moves and path != b_old and updated.startswith('# '):
                updated = re.sub(r'^# .*? — ', lambda _: f'# {new} — ', updated, count=1)
        if path in moves or updated != text:
            changes[target] = updated
            if target != path:
                changes[path] = None
    payload = rewrite(payload, refs)
    payload['name'] = new
    payload['previous_names'] = list(dict.fromkeys(payload.get('previous_names', []) + [old]))
    changes[new_live] = json.dumps(payload, ensure_ascii=False)
    changes[store.live_path(old, config)] = None
    index = archive / store.INDEX_NAME
    records = [json.loads(line) for line in index.read_text().splitlines()
               if line.strip()] if index.exists() else []
    names = {a.name: b.name for a, b in moves.items()}
    for r in records:
        if r.get('id') == sid or (not r.get('id') and r.get('name') == old):
            if 'name' in r:
                r['name'] = new
            if r.get('file') in names:
                r['file'] = names[r['file']]
    records.append({'t': 'rename', 'id': sid, 'from': old, 'to': new,
                    'at': store.now_stamp()})
    changes[index] = ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records)
    ids = store._read_id_log(store.id_log_path(config))
    ids = [(i, new if i == sid else n, t) for i, n, t in ids]
    if not any(i == sid for i, _, _ in ids):
        ids.append((sid, new, store.now_stamp()))
    changes[store.id_log_path(config)] = '\n'.join(
        [store._ID_LOG_HEADER] + ['\t'.join(r) for r in ids]) + '\n'
    memory = paths.resolve(config.get('memory', {}).get('long_term_file'),
                           store.DEFAULT_LONG_TERM)
    if memory.exists():
        text = memory.read_text()
        updated = rewrite(text, refs)
        # Only headings attached to a moved transcript belong to this session.
        blocks = re.split(r'(?=^## )', updated, flags=re.MULTILINE)
        for i, block in enumerate(blocks):
            if any(str(target) in block for target in moves.values()):
                blocks[i] = block.replace(f'[{old}]', f'[{new}]', 1)
        updated = ''.join(blocks)
        if text != updated:
            changes[memory] = updated
    return changes, payload, refs
