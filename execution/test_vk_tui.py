"""Offline regression tests: the core is replaced before any operation."""
import unittest
from unittest.mock import patch

from textual.widgets import Input, ListView, Static

import vk_tui


class FakeCore:
    def __init__(self):
        self.calls = []
        self.fail = None
        self.chats = [dict(peer_id=10, title='[red]А\x1b[0m\u202e', unread=1),
                      dict(peer_id=-20, title='Б', unread=0)]
        self.messages = {10: [dict(id=11, cmid=1, date='2026-01-01T00:00:00Z', sender='[bold]Имя\x1b', text='[red]текст\x07', attachments=[dict(name='файл\x1b', ref='10:1:0:2')])], -20: []}

    def call(self, op, **kwargs):
        self.calls.append((op, kwargs))
        if self.fail == op:
            raise vk_tui.vk_core.VkError('ошибка [red]\x1b')
        if op == 'chats':
            return {'items': self.chats, 'total': len(self.chats)}
        if op == 'history':
            return {'items': self.messages[kwargs['peer']][kwargs['offset']:], 'total': 1}
        if op in ('search', 'pinned'):
            return {'items': self.messages[10]}
        if op == 'download':
            return {'path': '/tmp/[file]'}
        return {'id': 42, 'peer_id': kwargs['peer']}


class TuiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.core = FakeCore()
        self.patch = patch.object(vk_tui.vk_core, 'call', self.core.call)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    async def test_ui_selection_drafts_and_safe_rendering(self):
        app = vk_tui.Messenger()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            view = app.query_one('#dialogs', ListView)
            view.index = 0
            view.focus()
            await pilot.press('enter')
            await pilot.pause()
            self.assertEqual(app.peer, 10)
            self.assertIn(('history', dict(peer=10, limit=40, offset=0)), self.core.calls)
            text = app.query_one('#messages-content', Static).render()
            self.assertIn('[red]текст', text.plain)
            self.assertNotIn('\x1b', text.plain)
            self.assertNotIn('\x07', text.plain)
            self.assertNotIn('\u202e', app.query_one('#heading', Static).render().plain)
            field = app.query_one('#compose', Input)
            field.value = 'черновик А'
            view.index = 1
            view.focus()
            await pilot.press('enter')
            await pilot.pause()
            self.assertEqual(app.peer, -20)
            field.value = 'черновик Б'
            view.index = 0
            view.focus()
            await pilot.press('enter')
            await pilot.pause()
            self.assertEqual(field.value, 'черновик А')

    async def test_commands_and_errors_offline(self):
        app = vk_tui.Messenger(10)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            field = app.query_one('#compose', Input)
            field.value = 'обычное сообщение'
            field.focus()
            await pilot.press('enter')
            await pilot.pause()
            self.assertIn(('send', dict(peer=10, text='обычное сообщение', files=[], reply=None)), self.core.calls)
            self.assertEqual(field.value, '')
            self.core.messages[10].insert(0, dict(id=12, cmid=2, date='2026-01-02T00:00:00Z', sender='Друг', text='новое', attachments=[]))
            await app._poll_now()
            self.assertIn('новое', app.query_one('#messages-content', Static).render().plain)
            await app._submit('/pins', 10)
            self.assertEqual(app.view_mode, 'pins')
            await app._submit('/file "/tmp/имя файла"', 10)
            self.assertIn(('send', dict(peer=10, text='', files=['/tmp/имя файла'], reply=None)), self.core.calls)
            await app._submit('/reply 11 ответ', 10)
            self.assertIn(('send', dict(peer=10, text='ответ', files=[], reply=11)), self.core.calls)
            await app._submit('/forward -20 11 12', 10)
            self.assertIn(('forward', dict(peer=-20, source=10, ids=[11, 12])), self.core.calls)
            await app._submit('/download 10:1:0:2', 10)
            self.assertIn(('download', dict(ref='10:1:0:2')), self.core.calls)
            self.assertIn('/tmp/[file]', app.query_one('#status', Static).render().plain)
            await app._submit('/search текст', 10)
            self.assertIn(('search', dict(peers=[10], query='текст', limit=20)), self.core.calls)
            self.assertEqual(app.view_mode, 'search')
            await app._submit('/refresh', 10)
            self.assertEqual(app.view_mode, 'history')
            await app._submit('/older', 10)
            self.assertIn(('history', dict(peer=10, limit=40, offset=2)), self.core.calls)
            field = app.query_one('#compose', Input)
            self.core.fail = 'send'
            field.value = 'новый текст'
            await app._submit('старый текст', 10)
            self.assertEqual(field.value, 'старый текст новый текст')
            field.value = ''
            self.core.fail = 'download'
            await app._submit('/download bad', 10)
            self.assertEqual(field.value, '/download bad')
            self.assertNotIn('\x1b', app.query_one('#status', Static).render().plain)
            field.value = ''
            await app._submit('/reply nope текст', 10)
            self.assertEqual(field.value, '/reply nope текст')

    async def test_switch_during_failed_send_restores_original_draft(self):
        app = vk_tui.Messenger(10)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.peer = -20
            app.drafts[10] = 'существующий черновик'
            self.core.fail = 'send'
            await app._submit('не отправлено', 10)
            self.assertEqual(app.drafts[10], 'не отправлено существующий черновик')
            self.assertEqual(app.query_one('#compose', Input).value, '')


if __name__ == '__main__':
    unittest.main()
