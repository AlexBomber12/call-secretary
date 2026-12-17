"""Single-use owner instructions for the dedicated SIP line."""

import asyncio
import json
import re
import secrets
import time
from collections.abc import Callable, Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from call_secretary.config import Settings
from call_secretary.routing import SIP_INGRESS, Incoming
from call_secretary.runtime import run_audio_call
from call_secretary.sip_audio import SipAudio

DIRECTORY = Path("/run/secretary-out")
NUMBER = r"\+[1-9][0-9]{5,14}"


async def dial(number: str) -> SipAudio:
    listen = getattr(asyncio, "start_unix_server", None)
    connect = getattr(asyncio, "open_unix_connection", None)
    if not listen or not connect:
        raise RuntimeError("Outbound calls require Linux")
    key = uuid4()
    ready: asyncio.Future[SipAudio] = asyncio.get_running_loop().create_future()

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(3):
                header = await reader.readexactly(19)
        except (TimeoutError, asyncio.IncompleteReadError):
            writer.close()
            return
        if header != b"\x01\x00\x10" + key.bytes or ready.done():
            writer.close()
            return
        ready.set_result(SipAudio(reader, writer))

    async with (
        asyncio.timeout(45),
        await listen(accept, path=DIRECTORY / "media.sock"),
    ):
        _, control = await connect(DIRECTORY / "dial.sock")
        try:
            control.write(f"{number} {key}\n".encode())
            await control.drain()
        finally:
            control.close()
        return await ready


async def place(settings: Settings, number: str, task: str) -> None:
    settings.validate_live()
    await run_audio_call(
        settings, None, Incoming(SIP_INGRESS, number, task=task), lambda: dial(number)
    )


class Orders:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.unresolved: tuple[str, float] | None = None
        self.spawn: Callable[[Coroutine[Any, Any, None]], asyncio.Task[None]] = asyncio.create_task
        self.active: asyncio.Task[None] | None = None
        self.pending: tuple[str, str, str, float] | None = None

    async def handle(self, text: str, msg: dict[str, Any], api: Any) -> str | None:
        if text == "/cancel":
            self.unresolved = None
            self.pending = None
            return "Черновик удалён. Начатый звонок продолжится."
        if text.startswith("/dial_"):
            order = self.pending
            if not order or text != "/dial_" + order[0] or time.monotonic() >= order[3]:
                return "Нет такого активного поручения."
            self.pending = None
            if self.active and not self.active.done():
                return "Уже звоню. Повторите поручение после завершения разговора."

            async def perform(number: str, task: str) -> None:
                try:
                    await place(self.settings, number, task)
                except Exception:
                    with suppress(Exception):
                        await api.request(
                            "sendMessage",
                            {
                                "chat_id": msg["chat"]["id"],
                                "text": "Сбой звонка. Проверьте отчёт и линию.",
                            },
                        )

            self.active = self.spawn(perform(order[1], order[2]))
            return "Начинаю звонок. Результат пришлю в этот чат."
        if text.startswith("/to "):
            if not self.unresolved or time.monotonic() >= self.unresolved[1]:
                return "Повторите поручение целиком."
            number = text[4:].strip()
            if not re.fullmatch(NUMBER, number):
                return "Введите /to и один номер без пробелов с кодом страны."
            text = self.unresolved[0]
            self.unresolved = None
            return self.preview(number, text)
        if "voice" in msg:
            self.unresolved = None
            self.pending = None
            try:
                text = await api.dictation(msg["voice"], self.settings.env["LOCAL_STT_URL"])
            except Exception:
                return "Не удалось распознать голос. Отправьте поручение текстом."
        elif not re.match(r"(?i)^(?:/call|позвони(?:те)?)\b", text):
            return None
        self.pending = None
        self.unresolved = None
        if not 5 <= len(text.strip()) <= 700:
            return "Укажите контакт и задачу в пределах 700 символов."
        try:
            contacts = json.loads(self.settings.env["OUTBOUND_CONTACTS"])
            if not isinstance(contacts, dict) or not all(
                k.strip() and isinstance(v, str) and re.fullmatch(NUMBER, v)
                for k, v in contacts.items()
            ):
                raise ValueError
        except ValueError:
            return "Проверьте настройку OUTBOUND_CONTACTS."
        numbers = {
            v
            for k, v in contacts.items()
            if re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", text, re.I)
        }
        numbers.update(re.findall(r"\+[0-9]+", text))
        if re.search(r"\+[0-9]+[ ()-]+[0-9]", text):
            numbers.add("")
        if len(numbers) != 1 or not re.fullmatch(NUMBER, next(iter(numbers))):
            self.unresolved = (text, time.monotonic() + 300)
            return (
                f"Поручение: {text}\nУкажите один номер в течение 5 минут "
                "командой /to +кодномер или повторите поручение."
            )
        return self.preview(numbers.pop(), text)

    def preview(self, number: str, text: str) -> str:
        code = secrets.token_hex(4)
        self.pending = (code, number, text, time.monotonic() + 300)
        return (
            f"Исходящий звонок на {number}\n{text}\n\n"
            f"Подтвердите в течение 5 минут командой /dial_{code}\nОтмена /cancel"
        )
