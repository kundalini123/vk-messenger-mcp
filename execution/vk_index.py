"""Local, account-scoped VK message index. No network access is performed here.

Messages with a nonzero global id use that id; otherwise a positive cmid is
used in a separate namespace. The two forms cannot collide.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unicodedata
from datetime import datetime, timezone


def _key(message):
    ident, cmid = message.get('id', 0), message.get('cmid', 0)
    if type(ident) is not int or type(cmid) is not int or ident < 0 or cmid < 0:
        raise ValueError('Invalid message identifier')
    if ident:
        return f'id:{ident}'
    if cmid:
        return f'cmid:{cmid}'
    raise ValueError('Message has no identifier')


def _norm(value):
    return unicodedata.normalize('NFC', str(value)).casefold().replace('ё', 'е')


def _peer(peer):
    if type(peer) is not int or peer == 0:
        raise ValueError('Invalid peer')
    return peer


def _peers(peers):
    if not isinstance(peers, list):
        raise ValueError('Invalid peers')
    return list(dict.fromkeys(_peer(p) for p in peers))


def _limit(limit):
    if type(limit) is not int or limit < 1:
        raise ValueError('Invalid limit')
    return limit


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class Index:
    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        db_path = self.root / 'index.sqlite3'
        if db_path.is_symlink():
            raise ValueError('Unsafe index path')
        self.db = sqlite3.connect(db_path)
        os.chmod(db_path, 0o600)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS messages (
                peer INTEGER NOT NULL, key TEXT NOT NULL, date TEXT NOT NULL,
                body TEXT NOT NULL, PRIMARY KEY (peer, key));
            CREATE TABLE IF NOT EXISTS state (
                peer INTEGER PRIMARY KEY, complete INTEGER NOT NULL DEFAULT 0,
                expected INTEGER, offset INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS pages (
                peer INTEGER NOT NULL, offset INTEGER NOT NULL, signature TEXT NOT NULL,
                count INTEGER NOT NULL, PRIMARY KEY(peer, offset));
        ''')
        self.db.execute('CREATE TABLE IF NOT EXISTS index_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.db.commit()
        self._fts = False
        try:
            with self.db:
                existed = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'").fetchone()
                self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(text, tokenize='trigram')")
                if not existed or not self.db.execute("SELECT 1 FROM index_meta WHERE name='fts_ready' AND value='1'").fetchone():
                    self.db.execute('DELETE FROM messages_fts')
                    rows = self.db.execute('SELECT rowid, body FROM messages').fetchall()
                    self.db.executemany('INSERT INTO messages_fts(rowid,text) VALUES (?,?)',
                                        ((rowid, _norm(json.loads(body).get('text', ''))) for rowid, body in rows))
                    self.db.execute("INSERT OR REPLACE INTO index_meta VALUES ('fts_ready','1')")
            self._fts = True
        except sqlite3.OperationalError:
            # Older SQLite builds can lack FTS5 or the trigram tokenizer.
            self.db.rollback()
            self._invalidate_fts()
            self.db.commit()

    def _invalidate_fts(self):
        self._fts = False
        self.db.execute("INSERT OR REPLACE INTO index_meta VALUES ('fts_ready','0')")

    def _update_fts(self, operation):
        if not self._fts:
            return
        self.db.execute('SAVEPOINT update_fts')
        try:
            operation()
            self.db.execute('RELEASE update_fts')
        except sqlite3.OperationalError:
            self.db.execute('ROLLBACK TO update_fts')
            self.db.execute('RELEASE update_fts')
            self._invalidate_fts()

    def close(self):
        self.db.close()

    def sync(self, peer: int, fetch):
        peer = _peer(peer)
        if not callable(fetch):
            raise ValueError('Invalid fetch function')
        # A previous complete result is no longer asserted once refresh begins.
        with self.db:
            self.db.execute('INSERT INTO state(peer,complete) VALUES (?,0) '
                            'ON CONFLICT(peer) DO UPDATE SET complete=0', (peer,))
        # Revalidate persisted prefixes on resume; a shifted history restarts once.
        for attempt in range(2):
            old = {r[0]: (r[1], r[2]) for r in self.db.execute(
                'SELECT offset,signature,count FROM pages WHERE peer=?', (peer,))}
            state = self.db.execute('SELECT expected FROM state WHERE peer=?', (peer,)).fetchone()
            expected = state[0] if old else None
            seen, offset, restart = set(), 0, False
            while True:
                page = fetch(offset, 200)  # Network exceptions intentionally propagate.
                if not isinstance(page, dict) or type(page.get('total')) is not int or page['total'] < 0 or not isinstance(page.get('items'), list):
                    raise ValueError('Invalid history page')
                total, items = page['total'], page['items']
                if len(items) > 200 or offset + len(items) > total or (not items and offset < total):
                    raise ValueError('Invalid history pagination')
                if expected is not None and total != expected:
                    restart = True
                    break
                expected = total
                rows, keys = [], []
                for message in items:
                    if not isinstance(message, dict) or message.get('peer_id') != peer or type(message.get('peer_id')) is not int:
                        raise ValueError('History contains a different peer')
                    key = _key(message)
                    if key in seen:
                        raise ValueError('Duplicate message in history')
                    seen.add(key)
                    keys.append(key)
                    try:
                        body = _json(message)
                    except (TypeError, ValueError):
                        raise ValueError('Invalid message data') from None
                    date = message.get('date', '')
                    if not isinstance(date, str):
                        raise ValueError('Invalid message date')
                    rows.append((peer, key, date, body))
                # Include the body: changed edits also invalidate the prefix.
                signature = hashlib.sha256(_json([r[3] for r in rows]).encode()).hexdigest()
                if offset in old and old[offset] != (signature, len(items)):
                    restart = True
                    break
                if offset not in old and any(pos > offset for pos in old):
                    restart = True
                    break
                with self.db:
                    self.db.executemany('INSERT INTO messages(peer,key,date,body) VALUES (?,?,?,?) '
                                        'ON CONFLICT(peer,key) DO UPDATE SET date=excluded.date,body=excluded.body', rows)
                    def update_fts():
                        for _, key, _, body in rows:
                            rowid = self.db.execute('SELECT rowid FROM messages WHERE peer=? AND key=?', (peer, key)).fetchone()[0]
                            self.db.execute('DELETE FROM messages_fts WHERE rowid=?', (rowid,))
                            self.db.execute('INSERT INTO messages_fts(rowid,text) VALUES (?,?)',
                                            (rowid, _norm(json.loads(body).get('text', ''))))
                    self._update_fts(update_fts)
                    self.db.execute('INSERT OR REPLACE INTO pages VALUES (?,?,?,?)', (peer, offset, signature, len(items)))
                    self.db.execute('UPDATE state SET expected=?,offset=? WHERE peer=?', (total, offset + len(items), peer))
                offset += len(items)
                if offset == total:
                    # A second pass detects shifts and edits during the first traversal.
                    verify_offset = 0
                    for saved_offset, saved_signature, saved_count in self.db.execute(
                            'SELECT offset,signature,count FROM pages WHERE peer=? ORDER BY offset', (peer,)).fetchall():
                        check = fetch(verify_offset, 200)
                        if (not isinstance(check, dict) or check.get('total') != total
                                or not isinstance(check.get('items'), list)
                                or len(check['items']) != saved_count or saved_offset != verify_offset):
                            restart = True
                            break
                        try:
                            check_signature = hashlib.sha256(_json([_json(m) for m in check['items']]).encode()).hexdigest()
                        except (TypeError, ValueError):
                            raise ValueError('Invalid message data') from None
                        if check_signature != saved_signature:
                            restart = True
                            break
                        verify_offset += saved_count
                    if restart or verify_offset != total:
                        restart = True
                        break
                    # Prune only after an uninterrupted, validated traversal.
                    with self.db:
                        self.db.execute('CREATE TEMP TABLE IF NOT EXISTS current_keys (key TEXT PRIMARY KEY)')
                        self.db.execute('DELETE FROM current_keys')
                        self.db.executemany('INSERT INTO current_keys VALUES (?)', ((k,) for k in seen))
                        self._update_fts(lambda: self.db.execute(
                            'DELETE FROM messages_fts WHERE rowid IN '
                            '(SELECT rowid FROM messages WHERE peer=? AND key NOT IN (SELECT key FROM current_keys))', (peer,)))
                        self.db.execute('DELETE FROM messages WHERE peer=? AND key NOT IN (SELECT key FROM current_keys)', (peer,))
                        self.db.execute('UPDATE state SET complete=1 WHERE peer=?', (peer,))
                        self.db.execute('DELETE FROM pages WHERE peer=?', (peer,))
                    return {'peer': peer, 'count': len(seen), 'total': total, 'complete': True}
            if restart:
                with self.db:
                    self.db.execute('DELETE FROM pages WHERE peer=?', (peer,))
                    self.db.execute('UPDATE state SET expected=NULL,offset=0 WHERE peer=?', (peer,))
        raise ValueError('History changed during synchronization')

    def _messages(self, peers):
        peers = _peers(peers)
        if not peers:
            return []
        marks = ','.join('?' for _ in peers)
        return [json.loads(row[0]) for row in self.db.execute(
            f'SELECT body FROM messages WHERE peer IN ({marks}) ORDER BY date DESC, peer, key', peers)]

    def search(self, peers: list[int], query: str, limit: int = 20):
        _limit(limit)
        if not isinstance(query, str):
            raise ValueError('Invalid query')
        needle = _norm(query)
        peers = _peers(peers)
        candidates = None
        if self._fts and len(needle) >= 3 and needle.isalnum() and peers:
            marks = ','.join('?' for _ in peers)
            try:
                candidates = [json.loads(row[0]) for row in self.db.execute(
                    f'SELECT m.body FROM messages_fts JOIN messages m ON m.rowid=messages_fts.rowid '
                    f'WHERE messages_fts MATCH ? AND m.peer IN ({marks}) ORDER BY m.date DESC, m.peer, m.key',
                    [f'"{needle}"', *peers])]
            except sqlite3.OperationalError:
                with self.db:
                    self._invalidate_fts()
        if candidates is None:
            candidates = self._messages(peers)
        found = [m for m in candidates if needle in _norm(m.get('text', ''))]
        return {'items': found[:limit], 'total': len(found)}

    def files(self, peers: list[int], query: str = '', kind: str = '', author: int | None = None,
              since: str = '', until: str = '', limit: int = 50):
        _limit(limit)
        if not all(isinstance(s, str) for s in (query, kind, since, until)) or (author is not None and type(author) is not int):
            raise ValueError('Invalid file filter')
        bounds = []
        for value in (since, until):
            if value:
                try:
                    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
                    bounds.append(parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc))
                except ValueError:
                    raise ValueError('Invalid date filter') from None
            else:
                bounds.append(None)
        if since and until and bounds[0] > bounds[1] and len(until) > 10 or since and until and since[:10] > until[:10]:
            raise ValueError('Invalid date range')
        found = []
        for m in self._messages(peers):
            date = m.get('date', '')
            if author is not None and m.get('from_id') != author:
                continue
            if since or until:
                try:
                    stamp = datetime.fromisoformat(date.replace('Z', '+00:00'))
                    stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
                except (ValueError, AttributeError):
                    continue
                if since and (stamp < bounds[0] if len(since) > 10 else stamp.date() < bounds[0].date()):
                    continue
                if until and (stamp > bounds[1] if len(until) > 10 else stamp.date() > bounds[1].date()):
                    continue
            attachments = m.get('attachments', [])
            if not isinstance(attachments, list):
                continue
            for a in attachments:
                if not isinstance(a, dict) or (kind and _norm(a.get('type', '')) != _norm(kind)):
                    continue
                if _norm(query) not in _norm(' '.join(str(x) for x in (a.get('name', ''), a.get('caption', ''), m.get('text', '')))):
                    continue
                found.append({'message': m, 'attachment': a})
        return {'items': found[:limit], 'total': len(found)}

    def export(self, peer: int):
        peer = _peer(peer)
        self.db.execute('BEGIN')
        try:
            row = self.db.execute('SELECT complete,expected,offset FROM state WHERE peer=?', (peer,)).fetchone()
            messages = self._messages([peer])
        finally:
            self.db.rollback()
        complete = bool(row and row[0])
        base = self.root / 'exports'
        if base.is_symlink():
            raise ValueError('Unsafe export path')
        base.mkdir(mode=0o700, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=f'{peer}-', dir=base))
        records = folder / 'records.jsonl'
        manifest = folder / 'manifest.json'
        digest = hashlib.sha256()
        with records.open('wb') as out:
            os.chmod(records, 0o600)
            for message in messages:
                line = (_json(message) + '\n').encode('utf-8')
                out.write(line)
                digest.update(line)
            out.flush()
            os.fsync(out.fileno())
        data = {'peer': peer, 'count': len(messages), 'complete': complete,
                'sha256': digest.hexdigest(), 'file': 'records.jsonl',
                'expected': row[1] if row else None, 'offset': row[2] if row else 0}
        with manifest.open('x', encoding='utf-8') as out:
            os.chmod(manifest, 0o600)
            out.write(_json(data) + '\n')
            out.flush()
            os.fsync(out.fileno())
        return {'path': str(records), 'manifest': str(manifest), 'count': len(messages), 'complete': complete}
