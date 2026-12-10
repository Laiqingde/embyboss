"""
替身 Telegram 客户端：把 Pyrogram Client 实例上与 Telegram 通信的方法换成本地记录器，不连接 Telegram。

面板处理器收到的是真实的 pyrogram.types.CallbackQuery / Message 对象（client 指向被替换的 Bot 实例），
所以 Message.edit / delete / reply、CallbackQuery.answer、pyromod 的 chat.ask 都走 Pyrogram 自己的代码，
最后落到这里的记录方法上。驱动脚本通过 events 检查「发了什么、编辑了什么、删了哪条消息」。

pyromod 的 ask（等待用户输入）改为从预先排好的回复队列里取：script(tg, "文本")。
"""
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Deque, Dict, List, Optional

from pyrogram import enums
from pyrogram.types import CallbackQuery, Chat, Message, User

BOT_USER_ID = 999000001


@dataclass
class Event:
    kind: str                      # send / photo / edit / caption / delete / answer / ask
    chat_id: Optional[int]
    text: str = ""
    buttons: List[tuple] = field(default_factory=list)   # [(文字, callback_data 或 url)]
    message_ids: List[int] = field(default_factory=list)
    message: Any = None
    extra: Dict[str, Any] = field(default_factory=dict)


def _buttons(markup) -> List[tuple]:
    rows = getattr(markup, "inline_keyboard", None) or []
    return [(b.text, b.callback_data or b.url) for row in rows for b in row]


class FakeTelegram:
    PATCHED = ("send_message", "send_photo", "edit_message_text", "edit_message_caption",
               "edit_message_reply_markup", "delete_messages", "answer_callback_query", "get_chat", "ask",
               "set_bot_commands", "delete_bot_commands", "get_me", "get_chat_member", "send_document")

    def __init__(self, client):
        self.client = client
        self.events: List[Event] = []
        self._next_id = 1000
        self._replies: Dict[int, Deque[str]] = defaultdict(deque)

    def install(self) -> None:
        for name in self.PATCHED:
            setattr(self.client, name, getattr(self, f"_{name}"))

    # ---------- 构造对象 ----------
    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def user(self, tg: int) -> User:
        return User(id=tg, is_bot=False, first_name=f"e2e{tg}", client=self.client)

    def chat(self, tg: int) -> Chat:
        return Chat(id=tg, type=enums.ChatType.PRIVATE, first_name=f"e2e{tg}", client=self.client)

    def bot_message(self, chat_id: int, text: str = "", markup=None, photo=None) -> Message:
        return Message(id=self._id(), chat=self.chat(chat_id), from_user=User(id=BOT_USER_ID, is_bot=True,
                       first_name="bot", client=self.client), text=None if photo else text,
                       caption=text if photo else None, photo=photo, reply_markup=markup, date=datetime.now(),
                       outgoing=True, client=self.client)

    def user_message(self, tg: int, text: str) -> Message:
        return Message(id=self._id(), chat=self.chat(tg), from_user=self.user(tg), text=text, date=datetime.now(),
                       outgoing=False, client=self.client)

    def call(self, tg: int, data: str, message: Optional[Message] = None) -> CallbackQuery:
        return CallbackQuery(client=self.client, id=str(self._id()), from_user=self.user(tg), chat_instance="e2e",
                             message=message or self.bot_message(tg, "面板"), data=data)

    def script(self, tg: int, *texts: str) -> None:
        self._replies[tg].extend(texts)

    # ---------- 查询记录 ----------
    def of(self, chat_id: int, kind: Optional[str] = None) -> List[Event]:
        return [e for e in self.events if e.chat_id == chat_id and (kind is None or e.kind == kind)]

    def texts(self, chat_id: int) -> List[str]:
        return [e.text for e in self.of(chat_id) if e.kind in ("send", "photo", "edit", "caption", "ask")]

    def count(self, chat_id: int, needle: str) -> int:
        return sum(needle in t for t in self.texts(chat_id))

    def last(self, chat_id: int, needle: str, kinds=("send", "photo", "edit", "caption", "ask")) -> Optional[Event]:
        for e in reversed(self.events):
            if e.chat_id == chat_id and e.kind in kinds and needle in e.text:
                return e
        return None

    def answers(self) -> List[str]:
        return [e.text for e in self.events if e.kind == "answer"]

    def all_text(self) -> str:
        return "\n".join(f"{e.text} {e.buttons}" for e in self.events)

    # ---------- 被替换的方法 ----------
    async def _send_message(self, chat_id, text, *args, reply_markup=None, **kwargs):
        msg = self.bot_message(chat_id, text, reply_markup)
        self.events.append(Event("send", chat_id, text, _buttons(reply_markup), [msg.id], msg))
        return msg

    async def _send_photo(self, chat_id, photo, caption=None, *args, reply_markup=None, **kwargs):
        size = len(photo.getvalue()) if hasattr(photo, "getvalue") else 0
        is_png = hasattr(photo, "getvalue") and photo.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"
        msg = self.bot_message(chat_id, caption or "", reply_markup, photo=SimpleNamespace(file_id="fake-photo"))
        self.events.append(Event("photo", chat_id, caption or "", _buttons(reply_markup), [msg.id], msg,
                                 {"bytes": size, "png": is_png, "photo": photo if isinstance(photo, str) else None}))
        return msg

    async def _send_document(self, chat_id, document, *args, caption=None, reply_markup=None, **kwargs):
        msg = self.bot_message(chat_id, caption or "", reply_markup)
        self.events.append(Event("send", chat_id, caption or "", _buttons(reply_markup), [msg.id], msg))
        return msg

    async def _edit_message_text(self, chat_id, message_id, text, *args, reply_markup=None, **kwargs):
        msg = self.bot_message(chat_id, text, reply_markup)
        msg.id = message_id
        self.events.append(Event("edit", chat_id, text, _buttons(reply_markup), [message_id], msg))
        return msg

    async def _edit_message_caption(self, chat_id, message_id, caption, *args, reply_markup=None, **kwargs):
        msg = self.bot_message(chat_id, caption, reply_markup, photo=SimpleNamespace(file_id="fake-photo"))
        msg.id = message_id
        self.events.append(Event("caption", chat_id, caption, _buttons(reply_markup), [message_id], msg))
        return msg

    async def _edit_message_reply_markup(self, chat_id, message_id, reply_markup=None, *args, **kwargs):
        self.events.append(Event("markup", chat_id, "", _buttons(reply_markup), [message_id]))
        return self.bot_message(chat_id, "", reply_markup)

    async def _delete_messages(self, chat_id, message_ids, revoke=True, *args, **kwargs):
        ids = list(message_ids) if isinstance(message_ids, (list, tuple, set)) else [message_ids]
        self.events.append(Event("delete", chat_id, "", [], ids))
        return len(ids)

    async def _answer_callback_query(self, callback_query_id, text=None, show_alert=None, *args, **kwargs):
        self.events.append(Event("answer", None, text or "", extra={"alert": bool(show_alert)}))
        return True

    async def _get_chat(self, chat_id, *args, **kwargs):
        return self.chat(int(chat_id)) if str(chat_id).lstrip("-").isdigit() else self.chat(0)

    async def _get_me(self, *args, **kwargs):
        return User(id=BOT_USER_ID, is_bot=True, first_name="bot", username="e2e_bot", client=self.client)

    async def _get_chat_member(self, chat_id, user_id, *args, **kwargs):
        return SimpleNamespace(status=enums.ChatMemberStatus.MEMBER, user=self.user(int(user_id)))

    async def _set_bot_commands(self, *args, **kwargs):
        return True

    async def _delete_bot_commands(self, *args, **kwargs):
        return True

    # pyromod：chat.ask(text) → client.ask(chat_id, text, ...)：先「发出」提示，再从回复队列取用户输入
    async def _ask(self, chat_id, text, *args, **kwargs):
        prompt = self.bot_message(chat_id, text, kwargs.get("reply_markup"))
        self.events.append(Event("ask", chat_id, text, _buttons(kwargs.get("reply_markup")), [prompt.id], prompt))
        if not self._replies[chat_id]:
            from pyromod.exceptions import ListenerTimeout
            raise ListenerTimeout(kwargs.get("timeout"))
        reply = self.user_message(chat_id, self._replies[chat_id].popleft())
        reply.sent_message = prompt
        return reply
