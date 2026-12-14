"""Консольный интерфейс vkmsg; сетевые операции делегируются vk_core."""
from __future__ import annotations

import argparse
import json
import sys
import time
import unicodedata

import vk_core


def _safe(value: object) -> str:
    """Не передавать терминалу управляющие символы, включая bidi и ESC."""
    return ''.join(' ' if unicodedata.category(c).startswith('C') else c for c in str(value))


def _json(value: object, *, pretty: bool = False) -> str:
    # ensure_ascii также экранирует управляющие и bidi-символы в данных.
    return json.dumps(value, ensure_ascii=True, indent=2 if pretty else None)


def _show(result: dict, machine: bool) -> None:
    if machine:
        print(_json(result))
        return
    items = result.get('items')
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                print(_safe(item))
                continue
            if isinstance(item.get('message'), dict) and isinstance(item.get('attachment'), dict):
                message, attachment = item['message'], item['attachment']
                print(f"ID {_safe(message.get('cmid') or message.get('id') or '')}  {_safe(message.get('sender') or message.get('from_id') or '')}  {_safe(message.get('date', ''))}")
                print(f"  Вложение: {_safe(attachment.get('name') or attachment.get('type') or '')}  ref: {_safe(attachment.get('ref', ''))}")
                continue
            if 'peer_id' in item and 'text' not in item and 'attachments' not in item:
                print(f"{_safe(item.get('peer_id', ''))}  {_safe(item.get('title', ''))}")
                continue
            ident = item.get('cmid') or item.get('id') or ''
            sender = item.get('sender') or item.get('from_id') or ''
            print(f"ID {_safe(ident)}  {_safe(sender)}  {_safe(item.get('date', ''))}")
            if item.get('text'):
                print(_safe(item['text']))
            for attachment in item.get('attachments') or []:
                if isinstance(attachment, dict):
                    print(f"  Вложение: {_safe(attachment.get('name') or attachment.get('type') or '')}  ref: {_safe(attachment.get('ref', ''))}")
            # Search/files may expose an attachment directly instead of a message.
            if item.get('ref'):
                print(f"  Вложение: {_safe(item.get('name') or item.get('type') or '')}  ref: {_safe(item['ref'])}")
        if 'total' in result:
            print(f"Всего: {_safe(result['total'])}")
    else:
        print(_json(result, pretty=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='vkmsg', description='VK Messenger — работа с диалогами',
                                     epilog='Параметр --json можно указать до или после команды. Для ответа и пересылки используйте номер в диалоге (cmid).')
    parser.add_argument('--json', action='store_true', help='вывод результата в JSON')
    sub = parser.add_subparsers(dest='command', title='команды', metavar='КОМАНДА')
    def command(name, help):
        return sub.add_parser(name, help=help, description=help)
    def peer(p, name='peer'):
        p.add_argument(name, type=int, metavar='ID')
    def page(p, limit):
        p.add_argument('--limit', type=int, default=limit, help='размер страницы')
        p.add_argument('--offset', type=int, default=0, help='смещение')
    for name, help in [('login', 'Войти в аккаунт'), ('status', 'Состояние доступа'),
                       ('logout', 'Выйти из аккаунта'),
                       ('mcp', 'Запустить MCP-сервер')]:
        command(name, help)
    peer(command("probe", "Проверить границы доступной истории выбранного диалога"))
    p = command('chat', 'Открыть интерфейс переписки'); p.add_argument('peer', type=int, nargs='?', metavar='ID')
    p = command('chats', 'Список диалогов'); page(p, 50)
    p = command('history', 'История диалога'); peer(p); page(p, 40)
    p = command('pinned', 'Закреплённые сообщения'); peer(p)
    for name in ('send', 'reply'):
        p = command(name, 'Отправить сообщение' if name == 'send' else 'Ответить на сообщение')
        peer(p)
        if name == 'reply': p.add_argument('reply', type=int, metavar='ID_СООБЩЕНИЯ')
        p.add_argument('text', nargs='?', default='', metavar='ТЕКСТ')
        p.add_argument('--file', action='append', default=[], metavar='ПУТЬ', help='прикрепить файл; можно повторять')
        p.add_argument('--as-document', action='store_true', help='отправить файлы как документы')
        p.add_argument('--request-id', default='', help='идентификатор запроса')
    p = command('forward', 'Переслать сообщения'); peer(p, 'source'); peer(p)
    p.add_argument('ids', type=int, nargs='+', metavar='ID_СООБЩЕНИЯ')
    p.add_argument('--request-id', default='', help='идентификатор запроса')
    p = command('search', 'Поиск сообщений'); p.add_argument('query', metavar='ЗАПРОС')
    p.add_argument('--peer', dest='peers', type=int, action='append', required=True, metavar='ID')
    p.add_argument('--limit', type=int, default=20)
    p = command('files', 'Поиск вложений')
    p.add_argument('--peer', dest='peers', type=int, action='append', required=True, metavar='ID')
    for flag in ('query', 'kind', 'since', 'until'): p.add_argument('--' + flag, default='')
    p.add_argument('--author', type=int, default=None); p.add_argument('--limit', type=int, default=50)
    p = command('download', 'Скачать вложение'); p.add_argument('ref', metavar='REF'); p.add_argument('--dest', default='', metavar='ПУТЬ')
    p = command('export', 'Экспортировать диалог'); peer(p)
    p = command('updates', 'Новые сообщения после CMID'); peer(p)
    p.add_argument('--after', type=int, required=True, metavar='CMID'); p.add_argument('--limit', type=int, default=50)
    p = command('watch', 'Следить за новыми сообщениями; вывод JSONL'); peer(p)
    return parser


def _watch(peer: int) -> None:
    initial = vk_core.call('history', peer=peer, limit=1, offset=0)
    items = initial.get('items', [])
    if items:
        after = items[0].get('cmid')
        if type(after) is not int or after <= 0:
            raise vk_core.VkError('Не удалось определить последний CMID диалога.')
    else:
        after = 0
    while True:
        time.sleep(6)
        result = vk_core.call('updates', peer=peer, after=after, limit=50)
        messages = result.get('items', [])
        for message in sorted(messages, key=lambda x: x.get('cmid', 0)):
            cmid = message.get('cmid')
            if type(cmid) is not int or cmid <= 0:
                raise vk_core.VkError('Получено сообщение без корректного CMID.')
            if cmid > after:
                print(_json(message), flush=True)
                after = cmid


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # Общий флаг действует в любой позиции, но после -- это уже значение.
    end = args.index('--') if '--' in args else len(args)
    machine = '--json' in args[:end]
    args = [x for i, x in enumerate(args) if i >= end or x != '--json']
    parser = _parser()
    if not args:
        parser.print_help()
        return 0
    ns = parser.parse_args(args)
    op = ns.command
    if not op:
        parser.print_help()
        return 0
    try:
        if op == 'chat':
            import vk_tui
            vk_tui.run(ns.peer)
            return 0
        if op == 'mcp':
            import vk_mcp
            vk_mcp.run()
            return 0
        if op == 'watch':
            _watch(ns.peer)
            return 0
        data = vars(ns).copy()
        data.pop('command'); data.pop('json')
        if op in ('send', 'reply'):
            data['files'] = data.pop('file')
            data.setdefault('reply', None)
            op = 'send'
        result = vk_core.call(op, **data)
        _show(result, machine)
        return 0
    except KeyboardInterrupt:
        return 0
    except vk_core.VkError as exc:
        print(_json({'error': str(exc)}) if machine else 'Ошибка: ' + _safe(exc), file=sys.stderr)
        return 1
    except Exception:
        print(_json({'error': 'Внутренняя ошибка vkmsg.'}) if machine else 'Ошибка: внутренняя ошибка vkmsg.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
