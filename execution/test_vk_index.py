import hashlib
import json
import sqlite3
from unittest import mock
from pathlib import Path
import tempfile
import unittest

from vk_index import Index


def message(i, peer=42, **kw):
    m = {'id': i, 'cmid': i, 'peer_id': peer, 'date': '2026-01-02T03:04:05Z',
         'from_id': 7, 'sender': 'User', 'out': False, 'text': f'Текст {i}', 'attachments': []}
    m.update(kw)
    return m


def source(items):
    return lambda offset, limit: {'items': items[offset:offset + limit], 'total': len(items)}


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.index = Index(self.root)

    def tearDown(self):
        self.index.close()
        self.temp.cleanup()

    def test_search_dedup_peers_and_files(self):
        a = message(1, text='Ёлка', attachments=[{'ref': 'x', 'name': 'Чертёж.pdf', 'type': 'doc', 'size': 1}])
        b = message(0, cmid=1, text='ЕЛКА', attachments=[{'ref': 'y', 'name': 'Фото', 'type': 'photo', 'size': 2}])
        self.index.sync(42, source([a, b]))
        self.index.sync(43, source([message(3, peer=43, text='елка')]))
        result = self.index.search([42, 42], 'елка', 1)
        self.assertEqual((len(result['items']), result['total']), (1, 2))
        self.assertEqual(self.index.search([43], 'ёлка')['total'], 1)
        files = self.index.files([42], 'чертеж', kind='DOC', author=7, since='2026-01-02', until='2026-01-02')
        self.assertEqual(files['total'], 1)
        self.assertEqual(files['items'][0]['attachment']['ref'], 'x')
        self.assertEqual(self.index.files([42], author=8)['total'], 0)
        self.assertEqual(self.index.search([], '')['total'], 0)

    def test_fts_substrings_updates_and_pruning(self):
        if not self.index._fts:
            self.skipTest('SQLite trigram FTS unavailable')
        self.index.sync(42, source([message(1, text='Привет Ёлочка!'), message(2, text='особый символ +')]))
        self.index.sync(43, source([message(3, peer=43, text='ёлочка')]))
        self.assertEqual(self.index.search([42], 'ЛОЧ')['total'], 1)
        self.assertEqual(self.index.search([42], 'ёл')['total'], 1)
        self.assertEqual(self.index.search([42], 'символ +')['total'], 1)
        self.assertEqual(self.index.search([42, 43], 'елоч')['total'], 2)
        self.index.sync(42, source([message(1, text='новый текст')]))
        self.assertEqual(self.index.search([42], 'елоч')['total'], 0)
        self.assertEqual(self.index.search([42], 'символ')['total'], 0)
        self.assertEqual(self.index.search([42], 'новый')['total'], 1)
        self.index.close()
        self.index = Index(self.root)
        self.assertEqual(self.index.search([42, 43], 'елоч')['total'], 1)

    def test_migrates_existing_database_and_recovers_missing_index(self):
        self.index.close()
        db = sqlite3.connect(self.root / 'index.sqlite3')
        db.execute('DROP TABLE messages_fts')
        db.execute("INSERT INTO messages VALUES (?,?,?,?)", (42, 'id:1', '2026', json.dumps(message(1, text='Старинная Ёлка'))))
        db.execute("DELETE FROM index_meta")
        db.commit()
        db.close()
        self.index = Index(self.root)
        self.assertEqual(self.index.search([42], 'тарин')['total'], 1)
        self.index.close()
        db = sqlite3.connect(self.root / 'index.sqlite3')
        db.execute('DROP TABLE messages_fts')
        db.commit()
        db.close()
        self.index = Index(self.root)
        self.assertEqual(self.index.search([42], 'елка')['total'], 1)

    def test_unavailable_fts_falls_back_and_rebuilds(self):
        self.index.close()
        original_connect = sqlite3.connect
        class NoFTS(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.startswith('CREATE VIRTUAL TABLE'):
                    raise sqlite3.OperationalError('no such module: fts5')
                return super().execute(sql, *args)
        with mock.patch('vk_index.sqlite3.connect', side_effect=lambda *a, **k: original_connect(*a, factory=NoFTS, **k)):
            self.index = Index(self.root)
            self.assertFalse(self.index._fts)
            self.index.sync(42, source([message(1, text='Привет, Ёлка!')]))
            self.assertEqual(self.index.search([42], 'елка')['total'], 1)
            self.index.close()
        self.index = Index(self.root)
        self.assertEqual(self.index.search([42], 'елка')['total'], 1)
        if self.index._fts:
            self.assertEqual(self.index.db.execute('SELECT count(*) FROM messages_fts').fetchone()[0], 1)

    def test_resume_and_export_incomplete_then_complete(self):
        records = [message(i) for i in range(1, 206)]
        def interrupted(offset, limit):
            if offset >= 200:
                raise ConnectionError('network')
            return source(records)(offset, limit)
        with self.assertRaises(ConnectionError):
            self.index.sync(42, interrupted)
        partial = self.index.export(42)
        self.assertFalse(partial['complete'])
        self.assertEqual(partial['count'], 200)
        self.index.close()
        self.index = Index(self.root)
        self.assertTrue(self.index.sync(42, source(records))['complete'])
        result = self.index.export(42)
        raw = Path(result['path']).read_bytes()
        manifest = json.loads(Path(result['manifest']).read_text())
        self.assertEqual(manifest['sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(len(raw.splitlines()), 205)
        self.assertTrue(result['complete'])
        self.assertEqual(Path(result['path']).stat().st_mode & 0o777, 0o600)

    def test_changed_prefix_restarts_and_prunes(self):
        old = [message(i) for i in range(1, 202)]
        def interrupted(offset, limit):
            if offset: raise ConnectionError()
            return source(old)(offset, limit)
        with self.assertRaises(ConnectionError): self.index.sync(42, interrupted)
        new = [message(i) for i in range(2, 203)]
        self.index.sync(42, source(new))
        ids = {x['id'] for x in self.index.search([42], '', 1000)['items']}
        self.assertEqual(ids, set(range(2, 203)))

    def test_wrong_peer_and_duplicate_are_rejected(self):
        for rows in ([message(1, peer=43)], [message(1), message(1)]):
            with self.assertRaises(ValueError): self.index.sync(42, source(rows))
            self.assertFalse(self.index.export(42)['complete'])
        with self.assertRaises(ValueError): self.index.sync(42, source([message(0, cmid=0)]))

    def test_invalid_page_and_change_during_verification(self):
        with self.assertRaises(ValueError):
            self.index.sync(42, lambda o, l: {'items': [], 'total': 1})
        calls = 0
        def changing(offset, limit):
            nonlocal calls
            calls += 1
            return source([message(calls)])(offset, limit)
        with self.assertRaises(ValueError): self.index.sync(42, changing)
        self.assertFalse(self.index.export(42)['complete'])

    def test_empty_and_isolation(self):
        self.assertTrue(self.index.sync(42, source([]))['complete'])
        self.assertEqual(self.index.export(42)['count'], 0)
        self.assertFalse(self.index.export(43)['complete'])
        with self.assertRaises(ValueError): self.index.search([0], 'x')


if __name__ == '__main__':
    unittest.main()
