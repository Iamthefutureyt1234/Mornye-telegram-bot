"""Shared fixtures: app wiring with the fake Mornye adapter and a recording
Telegram session.  Nothing here touches the network or real credentials."""

from __future__ import annotations

import asyncio
import datetime
import itertools
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    EditMessageText,
    GetChat,
    GetMe,
    SendDocument,
    SendMessage,
    TelegramMethod,
)
from aiogram.types import Update

from bot.config import load_config
from bot.db import open_database
from bot.delivery import TelegramDelivery
from bot.handlers import build_dispatcher
from bot.repo import Repository
from bot.service import JobService
from bot.worker import Worker
from tests.fakes import FakeMornye

OWNER = 100
USER2 = 200
OUTSIDER = 666
BOT_ID = 54321  # matches the test token's numeric prefix

_counter = itertools.count(5000)


def _next_update_id() -> int:
    return next(_counter)


def make_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    base = {
        "TELEGRAM_BOT_TOKEN": "54321:TEST_TOKEN_abcdefghijklmnop",
        "ALLOWED_TELEGRAM_USER_IDS": f"{OWNER},{USER2}",
        "DATABASE_PATH": str(tmp_path / "bot.sqlite3"),
        "DOWNLOAD_TEMP_DIR": str(tmp_path / "tmp"),
        "MORNYE_CONFIG_DIR": str(tmp_path / "mornye"),
        "TELEGRAM_UPLOAD_LIMIT_MB": "50",
        "SHUTDOWN_GRACE_S": "0.2",
    }
    base.update(overrides)
    return base


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class RecordingSession(BaseSession):
    """A Telegram session that records API calls and returns canned results.

    ``fail_send_document`` makes every document upload raise the given
    exception constructor (message), simulating Telegram rejecting a file.
    """

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[TelegramMethod] = []
        self.fail_send_document_message: str | None = None

    async def close(self) -> None:
        return None

    async def stream_content(
        self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True
    ):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        if isinstance(method, SendDocument) and self.fail_send_document_message:
            from aiogram.exceptions import TelegramBadRequest

            raise TelegramBadRequest(method=method, message=self.fail_send_document_message)
        if isinstance(method, SendDocument):
            # Consume the upload stream like aiohttp would, so counting
            # input files report real upload progress in tests.
            document = method.document
            read = getattr(document, "read", None)
            if read is not None:
                async for _chunk in read(bot):
                    pass
        return _canned_result(bot, method)


def _canned_result(bot, method):
    from aiogram.types import Document, Message, User

    if isinstance(method, (SendMessage, EditMessageText, SendDocument)):
        payload = {
            "message_id": 9000 + _next_update_id() % 1000,
            "date": _now(),
            "chat": {"id": getattr(method, "chat_id", 0) or 0, "type": "private"},
            "text": getattr(method, "text", "") or "",
        }
        if isinstance(method, SendDocument):
            payload["document"] = Document(
                file_id="FAKE_FILE_ID",
                file_unique_id="FAKE_FILE_UNIQUE",
                file_name=getattr(method.document, "filename", None) or "audio.flac",
                file_size=getattr(method.document, "chunk_size", None),
            ).model_dump()
        return Message.model_validate(payload)
    if isinstance(method, GetChat):
        from aiogram.types import Chat

        return Chat.model_validate(
            {"id": BOT_ID, "type": "private", "username": "mornye_test_bot"}
        )
    if isinstance(method, GetMe):
        return User.model_validate(
            {
                "id": BOT_ID,
                "is_bot": True,
                "first_name": "TestBot",
                "username": "mornye_test_bot",
            }
        )
    # AnswerCallbackQuery, SetMyCommands, EditMessageReplyMarkup, ... -> True
    return True


def _chat(chat_id: int, chat_type: str = "private") -> dict:
    return {"id": chat_id, "type": chat_type, "title": "Group" if chat_type != "private" else None}


def _user(user_id: int) -> dict:
    return {"id": user_id, "is_bot": False, "first_name": f"User{user_id}"}


def make_message_update(
    user_id: int,
    text: str,
    *,
    chat_id: int | None = None,
    chat_type: str = "private",
    reply_to_bot: bool = False,
) -> Update:
    chat_id = user_id if chat_id is None else chat_id
    chat = {"id": chat_id, "type": chat_type}
    if chat_type != "private":
        chat["title"] = "Test Group"
    message: dict = {
        "message_id": 4000 + _next_update_id() % 1000,
        "date": int(time.time()),
        "chat": chat,
        "from": _user(user_id),
        "text": text,
    }
    if reply_to_bot:
        message["reply_to_message"] = {
            "message_id": 3001,
            "date": int(time.time()),
            "chat": chat,
            "from": {"id": BOT_ID, "is_bot": True, "first_name": "TestBot"},
            "text": "previous bot message",
        }
    return Update.model_validate({"update_id": _next_update_id(), "message": message})


def make_callback_update(
    user_id: int,
    data: str,
    *,
    chat_id: int | None = None,
    chat_type: str = "private",
    message_text: str = "settings",
    button_datas: list[str] | None = None,
    message_id: int | None = None,
) -> Update:
    chat_id = user_id if chat_id is None else chat_id
    chat = {"id": chat_id, "type": chat_type}
    if chat_type != "private":
        chat["title"] = "Test Group"
    message: dict = {
        "message_id": message_id or (4100 + _next_update_id() % 1000),
        "date": int(time.time()),
        "chat": chat,
        "text": message_text,
    }
    if button_datas is not None:
        message["reply_markup"] = {
            "inline_keyboard": [
                [{"text": "دکمه", "callback_data": d}] for d in button_datas
            ]
        }
    return Update.model_validate(
        {
            "update_id": _next_update_id(),
            "callback_query": {
                "id": f"cbq-{_next_update_id()}",
                "from": _user(user_id),
                "message": message,
                "data": data,
                "chat_instance": "test-instance",
            },
        }
    )


def make_non_text_update(
    user_id: int,
    *,
    chat_id: int | None = None,
    chat_type: str = "private",
    reply_to_bot: bool = False,
) -> Update:
    chat_id = user_id if chat_id is None else chat_id
    chat = {"id": chat_id, "type": chat_type}
    if chat_type != "private":
        chat["title"] = "Test Group"
    message: dict = {
        "message_id": 4000 + _next_update_id() % 1000,
        "date": int(time.time()),
        "chat": chat,
        "from": _user(user_id),
        "sticker": {
            "file_id": "STICKER",
            "file_unique_id": "STICKER_U",
            "type": "regular",
            "width": 100,
            "height": 100,
            "is_animated": False,
            "is_video": False,
        },
    }
    if reply_to_bot:
        message["reply_to_message"] = {
            "message_id": 3001,
            "date": int(time.time()),
            "chat": chat,
            "from": {"id": BOT_ID, "is_bot": True, "first_name": "TestBot"},
            "text": "previous bot message",
        }
    return Update.model_validate({"update_id": _next_update_id(), "message": message})


class FakeDelivery:
    """In-memory delivery double capturing texts, edits and documents."""

    def __init__(self) -> None:
        self.texts: list[tuple[int, str]] = []
        self.documents: list[tuple[int, Path, str, str]] = []
        self.edits: list[tuple[int, int, str, object]] = []
        self.markups: list[object] = []
        self.events: list[tuple] = []
        self.fail_documents = False
        self.fail_texts = False
        self.fail_edits = False
        self._next_id = 7000

    @property
    def texts_text(self) -> list[str]:
        return [text for _, text in self.texts]

    @property
    def all_text(self) -> list[str]:
        return self.texts_text + [t for _, _, t, _ in self.edits]

    async def send_text(self, chat_id: int, text: str, reply_markup=None) -> int:
        if self.fail_texts:
            from bot.delivery import DeliveryError
            raise DeliveryError("Telegram refused a status message.")
        self._next_id += 1
        self.texts.append((chat_id, text))
        self.markups.append(reply_markup)
        self.events.append(("send", chat_id, self._next_id, text))
        return self._next_id

    async def edit_text(self, chat_id: int, message_id: int, text: str, reply_markup=None) -> None:
        if self.fail_edits:
            from bot.delivery import DeliveryError
            raise DeliveryError("edit failed", permanent=True)
        self.edits.append((chat_id, message_id, text, reply_markup))
        self.events.append(("edit", chat_id, message_id, text))

    async def send_document(
        self, chat_id: int, path: Path, filename: str, caption: str, *, on_progress=None
    ) -> int:
        if on_progress is not None:
            try:
                size = Path(path).stat().st_size
            except OSError:
                size = 0
            if size:
                on_progress(size // 2, size)
                on_progress(size, size)
        if self.fail_documents:
            from bot.delivery import DeliveryError
            raise DeliveryError(
                "Telegram rejected the upload of the finished file "
                "(for example: file too large or not permitted)."
            )
        self._next_id += 1
        self.documents.append((chat_id, Path(path), filename, caption))
        self.events.append(("document", chat_id, self._next_id, caption))
        return self._next_id


@pytest.fixture
async def app(tmp_path, request):
    """A fully wired bot with fakes: config, db, fake adapter, delivery,
    service, worker (not started) and dispatcher + recording bot.

    Pass ``indirect=["app"]`` with a dict of env overrides to customize
    configuration per test.
    """
    overrides = getattr(request, "param", {})
    cfg = load_config(make_env(tmp_path, **overrides))
    cfg.download_temp_dir.mkdir(parents=True, exist_ok=True)
    database = await open_database(cfg.database_path)
    repo = Repository(database)
    fake = FakeMornye(cfg.download_temp_dir)
    delivery = FakeDelivery()
    service = JobService(repo, fake, cfg)
    from bot.cards import CardEditor
    cards = CardEditor(repo, delivery)
    worker = Worker(repo, fake, delivery, cfg, cards=cards)
    service.bind_worker(worker)
    dp = build_dispatcher(cfg, service, cards=cards, notifier=worker.notifier)
    session = RecordingSession()
    bot = Bot(token=cfg.telegram_bot_token, session=session)
    try:
        yield SimpleNamespace(
            cfg=cfg,
            repo=repo,
            fake=fake,
            delivery=delivery,
            service=service,
            worker=worker,
            cards=cards,
            dp=dp,
            session=session,
            bot=bot,
            db=database,
        )
    finally:
        try:
            await worker.stop(0.1)
        except Exception:
            pass
        loop_task = worker._loop_task
        if loop_task is not None:
            try:
                await asyncio.wait_for(loop_task, timeout=3)
            except TimeoutError:
                loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)
        await repo.close()


@pytest.fixture
async def live_app(tmp_path, request):
    """Same wiring, but the worker delivers through a real aiogram Bot with
    the recording session (exercises TelegramDelivery + FSInputFile)."""
    overrides = getattr(request, "param", {})
    cfg = load_config(make_env(tmp_path, **overrides))
    cfg.download_temp_dir.mkdir(parents=True, exist_ok=True)
    database = await open_database(cfg.database_path)
    repo = Repository(database)
    fake = FakeMornye(cfg.download_temp_dir)
    session = RecordingSession()
    bot = Bot(token=cfg.telegram_bot_token, session=session)
    delivery = TelegramDelivery(bot)
    service = JobService(repo, fake, cfg)
    from bot.cards import CardEditor
    cards = CardEditor(repo, delivery)
    worker = Worker(repo, fake, delivery, cfg, cards=cards)
    service.bind_worker(worker)
    dp = build_dispatcher(cfg, service, cards=cards, notifier=worker.notifier)
    try:
        yield SimpleNamespace(
            cfg=cfg,
            repo=repo,
            fake=fake,
            delivery=delivery,
            service=service,
            worker=worker,
            cards=cards,
            dp=dp,
            session=session,
            bot=bot,
            db=database,
        )
    finally:
        try:
            await worker.stop(0.1)
        except Exception:
            pass
        loop_task = worker._loop_task
        if loop_task is not None:
            try:
                await asyncio.wait_for(loop_task, timeout=3)
            except TimeoutError:
                loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)
        await repo.close()
        await session.close()


# ---------------------------------------------------------------------------
# helpers used across test modules
# ---------------------------------------------------------------------------


async def send_message(app, user_id: int, text: str, **kwargs) -> None:
    await app.dp.feed_update(app.bot, make_message_update(user_id, text, **kwargs))


async def send_callback(app, user_id: int, data: str, **kwargs) -> None:
    await app.dp.feed_update(app.bot, make_callback_update(user_id, data, **kwargs))


def sent_texts(app, chat_id: int | None = None) -> list[str]:
    return [
        m.text
        for m in app.session.requests
        if isinstance(m, SendMessage) and (chat_id is None or m.chat_id == chat_id)
    ]


def edited_texts(app) -> list[str]:
    return [m.text for m in app.session.requests if isinstance(m, EditMessageText)]


def sent_documents(app, chat_id: int | None = None) -> list:
    return [
        m
        for m in app.session.requests
        if isinstance(m, SendDocument) and (chat_id is None or m.chat_id == chat_id)
    ]


async def run_worker_until_done(app, max_iterations: int = 50) -> None:
    """Drive the worker synchronously until it runs out of work."""
    for _ in range(max_iterations):
        if not await app.worker.run_once():
            return


async def wait_for(condition, timeout: float = 5.0, interval: float = 0.02) -> None:
    """Poll a sync or async callable until it returns a truthy value."""
    import inspect

    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = condition()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        await asyncio.sleep(interval)
    raise TimeoutError("condition not met within timeout")
