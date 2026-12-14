"""Полноэкранный интерфейс vkmsg. Все сетевые операции выполняет vk_core."""
from __future__ import annotations

import asyncio
import shlex
import re
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.widgets import Footer, Header, Input, Label, ListItem, ListView, Static

import vk_core

HELP = """Команды:
  /file путь                 отправить файл (путь с пробелами заключите в кавычки)
  /reply ID текст            ответить на сообщение
  /forward КУДА ID [ID …]    переслать сообщения в указанный peer_id
  /pins                      показать закреплённые сообщения
  /search текст              поиск в текущем диалоге
  /download ID_вложения      сохранить вложение по указанному ref
  /older                     загрузить более старые сообщения
  /refresh                   обновить сообщения и список диалогов
  /help                      показать эту справку
Ctrl+B — показать или скрыть диалоги; Ctrl+R — обновить; Ctrl+Q — выход.
ID сообщения и ref вложения показаны рядом с сообщением. Для обычной отправки введите текст."""


def _safe(value: object) -> str:
    """Keep remote text from controlling the terminal or disguising its direction."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "�", str(value))


def _message_id(message: dict) -> int:
    return int(message.get("cmid") or message.get("id") or 0)


def _line(message: dict) -> Text:
    """Text prevents content from being interpreted as Rich markup."""
    stamp = _safe(message.get("date", ""))
    try:
        stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%d.%m %H:%M")
    except (ValueError, TypeError):
        pass
    marker = "Вы" if message.get("out") else _safe(message.get("sender") or message.get("from_id") or "?")
    result = Text(f"{marker}  ·  {stamp}  ·  ID {_message_id(message) or '?'}\n", style="bold cyan")
    result.append(_safe(message.get("text") or ""))
    for attachment in message.get("attachments") or []:
        result.append(f"\n  📎 {_safe(attachment.get('name') or attachment.get('type') or 'вложение')}  [ref: {_safe(attachment.get('ref', '?'))}]", style="yellow")
    result.append("\n")
    return result


class Messenger(App):
    TITLE = "VK Messenger"
    CSS = """
    Screen { layout: vertical; }
    #body { height: 1fr; }
    #chats { width: 30; min-width: 22; border-right: solid $primary; }
    #chat-title { height: 1; padding-left: 1; text-style: bold; }
    #dialogs { height: 1fr; }
    #dialogs > ListItem { padding: 0 1; height: auto; min-height: 1; }
    #conversation { width: 1fr; }
    #heading { height: 2; padding: 0 1; text-style: bold; }
    #messages { height: 1fr; padding: 0 1; }
    #messages-content { width: 100%; height: auto; }
    #status { height: 1; padding: 0 1; color: $text-muted; }
    #compose { dock: bottom; }
    """
    BINDINGS = [("ctrl+q", "quit", "Выход"), ("ctrl+b", "toggle_chats", "Диалоги"), ("ctrl+r", "refresh_all", "Обновить"), ("pageup", "older", "Ранее")]

    def __init__(self, peer: int | None = None):
        super().__init__()
        self.peer = peer
        self.chat_items: list[dict] = []
        self.messages: dict[int, dict] = {}
        self.drafts: dict[int | None, str] = {}
        self.total = 0
        self.history_lock = asyncio.Lock()
        self.show_chats = True
        self.view_mode = "history"
        self._polling = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="body"):
            with Vertical(id="chats"):
                yield Label("Диалоги", id="chat-title")
                yield ListView(id="dialogs")
            with Vertical(id="conversation"):
                yield Static("Выберите диалог", id="heading", markup=False)
                with VerticalScroll(id="messages"):
                    yield Static("", id="messages-content", markup=False)
                yield Static("/help — справка", id="status", markup=False)
                yield Input(placeholder="Сообщение или /help", id="compose")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#compose", Input).focus()
        self.run_worker(self._initialise(), group="initial")
        self.set_interval(30, self._poll)
        self._adapt(self.size.width)

    async def _initialise(self) -> None:
        await self._chats()
        if self.peer is not None:
            await self._history(self.peer, reset=True)

    def _poll(self) -> None:
        if not self._polling:
            self.run_worker(self._poll_now(), group="poll")

    async def _poll_now(self) -> None:
        self._polling = True
        try:
            await self._chats()
            if self.peer is not None:
                await self._history(self.peer)
        finally:
            self._polling = False

    def _adapt(self, width: int) -> None:
        self.query_one("#chats").display = self.show_chats and width >= 80

    def on_resize(self, event: Resize) -> None:
        if self.is_mounted:
            self._adapt(event.size.width)

    def action_toggle_chats(self) -> None:
        panel = self.query_one("#chats")
        if self.size.width < 80:
            panel.display = not panel.display
        else:
            self.show_chats = not self.show_chats
            panel.display = self.show_chats

    def action_refresh_all(self) -> None:
        self.run_worker(self._poll_now())

    def action_older(self) -> None:
        if self.peer is not None:
            self.run_worker(self._history(self.peer, older=True))

    def _status(self, text: str) -> None:
        self.query_one("#status", Static).update(Text(_safe(text)))

    async def _call(self, op: str, **kwargs) -> dict | None:
        try:
            return await asyncio.to_thread(vk_core.call, op, **kwargs)
        except vk_core.VkError as exc:
            self._status(f"Ошибка: {exc}")
            return None
        except Exception:
            self._status("Не удалось выполнить операцию. Проверьте подключение и повторите попытку.")
            return None

    async def _chats(self) -> None:
        result = await self._call("chats", limit=50, offset=0)
        if result is None:
            return
        items = result.get("items", [])
        if items == self.chat_items:
            return
        self.chat_items = items
        view = self.query_one("#dialogs", ListView)
        # Building labels as Text avoids treating names as markup.
        await view.clear()
        for chat in items:
            unread = f"  ({chat['unread']})" if chat.get("unread") else ""
            label = Text(f"{_safe(chat.get('title') or chat.get('peer_id'))}{unread}\npeer {_safe(chat.get('peer_id'))}")
            await view.append(ListItem(Label(label, markup=False)))
        self._heading()

    def _heading(self) -> None:
        title = next((str(c.get("title") or c["peer_id"]) for c in self.chat_items if c.get("peer_id") == self.peer), str(self.peer) if self.peer is not None else "Выберите диалог")
        suffix = f"  ·  peer {self.peer}" if self.peer is not None else ""
        self.query_one("#heading", Static).update(Text(_safe(title + suffix)))

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        index = event.list_view.index
        if index is None or index >= len(self.chat_items):
            return
        peer = int(self.chat_items[index]["peer_id"])
        if peer != self.peer:
            field = self.query_one("#compose", Input)
            self.drafts[self.peer] = field.value
            self.peer = peer
            field.value = self.drafts.pop(peer, "")
            self.messages = {}
            self.total = 0
            self.view_mode = "history"
            self._heading()
            self._render()
            self.run_worker(self._history(peer, reset=True))
        self.query_one("#compose", Input).focus()

    async def _history(self, peer: int, *, reset: bool = False, older: bool = False) -> None:
        async with self.history_lock:
            if peer != self.peer:
                return
            offset = len(self.messages) if older else 0
            result = await self._call("history", peer=peer, limit=40, offset=offset)
            if result is None or peer != self.peer:
                return
            if reset:
                self.messages = {}
            for msg in result.get("items", []):
                self.messages[_message_id(msg)] = msg
            self.total = int(result.get("total", len(self.messages)))
            if self.view_mode == "history":
                viewport = self.query_one("#messages", VerticalScroll)
                at_bottom = viewport.scroll_y >= viewport.max_scroll_y - 2
                self._render(scroll=reset or (not older and at_bottom))
            self._status(f"Показано {len(self.messages)} из {self.total}. /older — более ранние; /help — справка")

    def _render(self, messages: list[dict] | None = None, *, scroll: bool = False) -> None:
        if messages is None:
            messages = sorted(self.messages.values(), key=lambda m: (str(m.get("date", "")), _message_id(m)))
        body = Text()
        for msg in messages:
            body.append_text(_line(msg))
            body.append("\n")
        if not messages:
            body.append("Нет сообщений" if self.peer is not None else "Выберите диалог в списке слева.")
        self.query_one("#messages-content", Static).update(body)
        if scroll:
            self.call_after_refresh(self.query_one("#messages", VerticalScroll).scroll_end, animate=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        if not value:
            return
        event.input.value = ""
        self.run_worker(self._submit(value, self.peer))

    async def _submit(self, value: str, peer: int | None) -> None:
        command, _, rest = value.partition(" ")
        command = command.lower()
        if command in ("/help", "/?"):
            self.view_mode = "help"
            self.query_one("#messages-content", Static).update(Text(HELP))
            return
        if command == "/refresh":
            self.view_mode = "history"
            await self._poll_now()
            return
        if peer is None:
            self._status("Сначала выберите диалог.")
            self._restore(value, peer)
            return
        if command == "/older":
            self.view_mode = "history"
            await self._history(peer, older=True)
            return
        if command == "/pins":
            result = await self._call("pinned", peer=peer)
            if result is not None and peer == self.peer:
                self.view_mode = "pins"
                self._render(list(reversed(result.get("items", []))), scroll=True)
                self._status("Закреплённые сообщения. /refresh — вернуться к переписке")
            return
        if command == "/search":
            if not rest.strip():
                self._status("Используйте: /search текст")
                self._restore(value, peer)
                return
            result = await self._call("search", peers=[peer], query=rest.strip(), limit=20)
            if result is not None and peer == self.peer:
                self.view_mode = "search"
                self._render(list(reversed(result.get("items", []))), scroll=True)
                self._status("Результаты поиска. /refresh — вернуться к переписке")
            elif result is None:
                self._restore(value, peer)
            return
        if command == "/download":
            if not rest.strip():
                self._status("Используйте: /download ID_вложения")
                self._restore(value, peer)
                return
            result = await self._call("download", ref=rest.strip())
            if result is not None:
                self._status(f"Сохранено: {result.get('path', '')}")
            else:
                self._restore(value, peer)
            return
        try:
            op, kwargs = "send", {"peer": peer, "text": value, "files": [], "reply": None}
            if command == "/file":
                parts = shlex.split(rest)
                if len(parts) != 1:
                    raise ValueError("Используйте: /file путь (путь с пробелами заключите в кавычки)")
                kwargs.update(text="", files=[str(Path(parts[0]).expanduser())])
            elif command == "/reply":
                ident, sep, text = rest.strip().partition(" ")
                if not sep or not text.strip():
                    raise ValueError("Используйте: /reply ID текст")
                kwargs.update(text=text.strip(), reply=int(ident))
            elif command == "/forward":
                parts = rest.split()
                if len(parts) < 2:
                    raise ValueError("Используйте: /forward КУДА ID [ID …]")
                op, kwargs = "forward", {"peer": int(parts[0]), "source": peer, "ids": [int(p) for p in parts[1:]]}
            elif command.startswith("/"):
                raise ValueError("Неизвестная команда. Справка: /help")
        except ValueError as exc:
            self._status(str(exc) or "Неверные параметры команды")
            self._restore(value, peer)
            return
        result = await self._call(op, **kwargs)
        if result is None:
            self._restore(value, peer)
            return
        self._status(f"Отправлено: ID {result.get('id', '?')}")
        if peer == self.peer:
            self.view_mode = "history"
            await self._history(peer)

    def _restore(self, value: str, peer: int | None) -> None:
        if peer != self.peer:
            if not self.drafts.get(peer):
                self.drafts[peer] = value
            else:
                self.drafts[peer] = value + " " + self.drafts[peer]
                self._status("Не отправлено; текст добавлен к черновику исходного диалога.")
            return
        field = self.query_one("#compose", Input)
        if not field.value:
            field.value = value
        else:
            field.value = value + " " + field.value
            self._status("Не отправлено; текст восстановлен в поле ввода.")


def run(peer: int | None = None) -> None:
    Messenger(peer).run()
