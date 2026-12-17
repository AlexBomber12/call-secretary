"""Private Telegram enrollment and durable delivery. Tokens never enter logs."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import sqlite3
import time
from contextlib import suppress
from typing import Any, Protocol

import httpx

from call_secretary import forwarding, health
from call_secretary.budget import billing_status
from call_secretary.config import ConfigError, Family, Settings, chat_id
from call_secretary.http_io import json_body
from call_secretary.outbound import Orders
from call_secretary.routing import SIP_INGRESS, Incoming, Router
from call_secretary.storage import OPERATOR_ALERT_PROFILE, Store


class TelegramError(RuntimeError):
    def __init__(self, code: int = 0, retry_after: int = 0):
        super().__init__(f"Telegram request failed (code {code})")
        self.code = code
        self.retry_after = min(86400, max(0, retry_after))

    @property
    def transient(self) -> bool:
        return self.code in {0, 429} or self.code >= 500


class TelegramAPI(Protocol):
    async def request(self, method: str, payload: dict[str, Any]) -> Any: ...


class CapturedTelegram:
    """Offline simulation sink, never a Telegram connection."""

    def __init__(self) -> None:
        self.receipts: list[dict[str, Any]] = []

    async def request(self, method: str, payload: dict[str, Any]) -> Any:
        if method != "sendMessage":
            raise RuntimeError("Simulation supports only captured reports")
        self.receipts.append(dict(payload))
        return {"message_id": len(self.receipts)}


def validate_token(token: str) -> None:
    if not token or any(c.isspace() or c in "/?&#" for c in token):
        raise ConfigError("Invalid Telegram token format")


class TelegramClient:
    def __init__(self, token: str, *, transport: httpx.AsyncBaseTransport | None = None):
        validate_token(token)
        self._token = token
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)
        self._http = httpx.AsyncClient(timeout=30, follow_redirects=False, transport=transport)

    def __repr__(self) -> str:
        return "TelegramClient(<redacted>)"

    async def close(self) -> None:
        await self._http.aclose()

    async def request(self, method: str, payload: dict[str, Any]) -> Any:
        if method not in {
            "getFile",
            "getMe",
            "getUpdates",
            "sendMessage",
            "getWebhookInfo",
            "getChat",
        }:
            raise TelegramError(400)
        try:
            async with asyncio.timeout(30):
                async with self._http.stream(
                    "POST", f"https://api.telegram.org/bot{self._token}/{method}", json=payload
                ) as response:
                    body = await json_body(response, 524288)
            if not isinstance(body, dict):
                raise TelegramError(0)
            if response.status_code >= 400 or body.get("ok") is not True:
                code = body.get("error_code", response.status_code)
                parameters = body.get("parameters")
                delay = parameters.get("retry_after", 0) if isinstance(parameters, dict) else 0
                raise TelegramError(
                    code if type(code) is int else 0, delay if type(delay) is int else 0
                )
            return body.get("result")
        except (httpx.HTTPError, ValueError, TypeError, TimeoutError):
            raise TelegramError(0) from None

    async def dictation(self, voice: dict[str, Any], url: str) -> str:
        if not 0 < voice["duration"] <= 90 or voice.get("file_size", 0) > 3000000:
            raise ValueError
        async with asyncio.timeout(45):
            file = await self.request("getFile", {"file_id": voice["file_id"]})
            path = file["file_path"]
            if not re.fullmatch(r"voice/[a-zA-Z0-9_-]+[.](?:oga|ogg)", path):
                raise ValueError
            audio = bytearray()
            async with self._http.stream(
                "GET", f"https://api.telegram.org/file/bot{self._token}/{path}"
            ) as r:
                r.raise_for_status()
                async for chunk in r.aiter_bytes(8192):
                    if len(audio) + len(chunk) > 3000000:
                        raise ValueError
                    audio.extend(chunk)
            async with self._http.stream(
                "POST",
                url,
                files={"file": ("voice.ogg", bytes(audio), "audio/ogg")},
                data={"model": "whisper-1"},
            ) as r:
                r.raise_for_status()
                body = await json_body(r, 16384)
                return str(body["text"]).strip()


class Enrollment:
    def __init__(self, store: Store, family: Family):
        self.store, self.family = store, family

    def invite(
        self,
        profile_id: str,
        *,
        ttl_seconds: int = 3600,
        now: float | None = None,
        require_approval: bool = False,
    ) -> str:
        profile = self.family.profile(profile_id)
        if not 60 <= ttl_seconds <= 86400:
            raise ConfigError("Invitation lifetime must be 60..86400 seconds")
        token = "v1_" + secrets.token_urlsafe(24)
        digest = hashlib.sha256(token.encode()).hexdigest()
        expires = (time.time() if now is None else now) + ttl_seconds
        with self.store.transaction() as db:
            if (
                profile.telegram_chat_id
                or db.execute("SELECT 1 FROM bindings WHERE profile_id=?", (profile_id,)).fetchone()
            ):
                raise ConfigError(
                    "Profile is already bound; explicitly unbind it before reassignment"
                )
            self._delete_invitations(db, profile_id)
            if require_approval:
                db.execute(
                    "INSERT INTO telegram_enrollment_requests(profile_id,token_hash,expires) "
                    "VALUES(?,?,?)",
                    (profile_id, digest, expires),
                )
            else:
                db.execute("INSERT INTO invitations VALUES(?,?,?)", (profile_id, digest, expires))
        return token

    def claim(self, token: str, destination: str, *, now: float | None = None) -> bool:
        target = chat_id(destination, "invitation chat")
        if target is None or not 10 <= len(token) <= 64:
            return False
        digest = hashlib.sha256(token.encode()).hexdigest()
        timestamp = time.time() if now is None else now
        with self.store.transaction() as db:
            invitation = db.execute(
                "SELECT * FROM invitations WHERE token_hash=? AND expires>=?", (digest, timestamp)
            ).fetchone()
            if invitation is None:
                return False
            pid = invitation["profile_id"]
            try:
                self.family.profile(pid)
            except ConfigError:
                db.execute("DELETE FROM invitations WHERE profile_id=?", (pid,))
                return False
            if db.execute(
                "SELECT 1 FROM enrollment_chats WHERE profile_id=? OR chat_id=?", (pid, target)
            ).fetchone():
                return False
            self._bind(db, pid, target)
        return True

    @staticmethod
    def _delete_invitations(db: sqlite3.Connection, pid: str) -> None:
        db.execute("DELETE FROM invitations WHERE profile_id=?", (pid,))
        db.execute("DELETE FROM telegram_enrollment_requests WHERE profile_id=?", (pid,))

    @classmethod
    def _bind(cls, db: sqlite3.Connection, pid: str, target: str) -> None:
        db.execute("INSERT INTO bindings VALUES(?,?,1)", (pid, target))
        cls._delete_invitations(db, pid)
        db.execute(
            "UPDATE outbox SET chat_id=?,state='pending',not_before=0 "
            "WHERE profile_id=? AND state='waiting_destination' AND (chat_id='' OR chat_id=?)",
            (target, pid, target),
        )

    def _approval_available(self, db: sqlite3.Connection, pid: str, target: str) -> bool:
        try:
            profile = self.family.profile(pid)
        except ConfigError:
            self._delete_invitations(db, pid)
            return False
        return (
            profile.telegram_chat_id is None
            and not db.execute(
                "SELECT 1 FROM enrollment_chats WHERE profile_id=? OR chat_id=?", (pid, target)
            ).fetchone()
        )

    def request_approval(
        self, token: str, destination: str, *, now: float | None = None
    ) -> str | None:
        target = chat_id(destination, "invitation chat")
        if target is None or not 10 <= len(token) <= 64:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        timestamp = time.time() if now is None else now
        with self.store.transaction() as db:
            db.execute("DELETE FROM telegram_enrollment_requests WHERE expires<?", (timestamp,))
            invite = db.execute(
                "SELECT profile_id,chat_id FROM telegram_enrollment_requests WHERE token_hash=?",
                (digest,),
            ).fetchone()
            if invite is None or not self._approval_available(db, invite["profile_id"], target):
                return None
            pid = invite["profile_id"]
            if (
                invite["chat_id"] not in {None, target}
                or db.execute(
                    "SELECT 1 FROM telegram_enrollment_requests WHERE chat_id=? AND profile_id!=?",
                    (target, pid),
                ).fetchone()
            ):
                return None
            code = secrets.token_urlsafe(16)
            db.execute(
                "UPDATE telegram_enrollment_requests SET chat_id=?,approval_hash=? "
                "WHERE profile_id=?",
                (target, hashlib.sha256(code.encode()).hexdigest(), pid),
            )
            return code

    def approve(self, code: str, *, now: float | None = None) -> str | None:
        if not 10 <= len(code) <= 64:
            return None
        digest = hashlib.sha256(code.encode()).hexdigest()
        timestamp = time.time() if now is None else now
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT profile_id,chat_id FROM telegram_enrollment_requests "
                "WHERE approval_hash=? AND expires>=?",
                (digest, timestamp),
            ).fetchone()
            if row is None or not self._approval_available(db, row["profile_id"], row["chat_id"]):
                return None
            target: str = row["chat_id"]
            self._bind(db, row["profile_id"], target)
            return target

    def unbind(self, profile_id: str) -> None:
        if self.family.profile(profile_id).telegram_chat_id:
            raise ConfigError("Remove the explicit YAML destination before unbinding this profile")
        with self.store.transaction() as db:
            # Include active calls and jobs whose outbox row does not exist yet.
            # The marker is checked atomically when a summary creates its report.
            db.execute(
                "INSERT OR IGNORE INTO metadata(key,value) "
                "SELECT 'delivery_revoked:' || id,'1' FROM calls WHERE profile_id=?",
                (profile_id,),
            )
            db.execute("DELETE FROM sip_report_members WHERE profile_id=?", (profile_id,))
            db.execute("DELETE FROM bindings WHERE profile_id=?", (profile_id,))
            self._delete_invitations(db, profile_id)
            db.execute(
                "UPDATE outbox SET state='blocked',lease_token=NULL,lease_until=0 "
                "WHERE profile_id=? AND state!='complete'",
                (profile_id,),
            )

    def validate_explicit_destinations(self) -> None:
        """Preflight the YAML addresses without updating the enrollment or delivery queues."""
        with self.store.transaction() as db:
            self._check_explicit_destinations(db)

    def _check_explicit_destinations(self, db: sqlite3.Connection) -> None:
        for profile in self.family.profiles:
            if profile.telegram_chat_id:
                rows = db.execute(
                    "SELECT profile_id,chat_id FROM enrollment_chats "
                    "WHERE (admin=1 AND profile_id=?) OR chat_id=?",
                    (profile.id, profile.telegram_chat_id),
                ).fetchall()
                if any(
                    row["profile_id"] != profile.id or row["chat_id"] != profile.telegram_chat_id
                    for row in rows
                ):
                    raise ConfigError(
                        "Destination differs from enrolled chat; explicit unbind required"
                    )

    def import_explicit_destinations(self) -> None:
        """Import YAML destinations and synchronize all existing private bindings."""
        with self.store.transaction() as db:
            self._check_explicit_destinations(db)
            for p in self.family.profiles:
                if p.telegram_chat_id:
                    db.execute(
                        "INSERT OR IGNORE INTO bindings VALUES(?,?,?)",
                        (p.id, p.telegram_chat_id, int(p.enabled)),
                    )
                db.execute(
                    "UPDATE bindings SET enabled=? WHERE profile_id=?", (int(p.enabled), p.id)
                )
                db.execute(
                    "UPDATE outbox SET chat_id=(SELECT chat_id FROM call_delivery_bindings "
                    "WHERE call_id=outbox.call_id),"
                    "state='pending',not_before=0 WHERE profile_id=? "
                    "AND state='waiting_destination' AND EXISTS "
                    "(SELECT 1 FROM call_delivery_bindings b WHERE b.call_id=outbox.call_id "
                    "AND b.enabled=1 AND b.chat_id IS NOT NULL "
                    "AND (outbox.chat_id='' OR outbox.chat_id=b.chat_id))",
                    (p.id,),
                )


class DeliveryWorker:
    def __init__(
        self,
        store: Store,
        family: Family,
        api: TelegramAPI,
        *,
        operator_chat: str | None = None,
    ):
        self.store, self.family, self.api = store, family, api
        self.operator_chat = chat_id(operator_chat, "Operator chat")

    async def process_one(self, *, now: float | None = None) -> bool:
        row = self.store.claim_job("outbox", now=now)
        if row is None:
            return False
        oid, token = row["id"], row["lease_token"]
        operator = row["profile_id"] == OPERATOR_ALERT_PROFILE
        if operator:
            if not self.operator_chat or row["chat_id"] != self.operator_chat:
                self.store.retry_job("outbox", oid, token, 1, now=now, blocked=True)
                return True
        else:
            try:
                profile = self.family.profile(row["profile_id"])
            except ConfigError:
                self.store.retry_job("outbox", oid, token, 1, now=now, blocked=True)
                return True
            with self.store.transaction() as db:
                binding = db.execute(
                    "SELECT * FROM call_delivery_bindings WHERE profile_id=? AND call_id=?",
                    (profile.id, row["call_id"]),
                ).fetchone()
            if not binding or binding["chat_id"] != row["chat_id"]:
                self.store.retry_job("outbox", oid, token, 1, now=now, blocked=True)
                return True
            if not profile.enabled or not binding["enabled"]:
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE outbox SET state='waiting_destination',lease_token=NULL,"
                        "lease_until=0 WHERE id=? AND lease_token=?",
                        (oid, token),
                    )
                return True
        try:
            if operator:
                await verify_private_chat(self.api, row["chat_id"])
            await self.api.request("sendMessage", {"chat_id": row["chat_id"], "text": row["text"]})
            health.update(self.store, "telegram", "ready")
            self.store.delivery_complete(oid, token)
        except TelegramError as exc:
            health.update(self.store, "telegram", "unavailable")
            delay = max(exc.retry_after, min(3600, 2 ** min(12, row["attempts"])))
            self.store.retry_job(
                "outbox",
                oid,
                token,
                delay,
                now=now,
                blocked=not exc.transient and exc.code not in {401, 409},
            )
            if exc.code in {401, 409}:
                raise
        return True


class BotPoller:
    def __init__(
        self,
        store: Store,
        family: Family,
        api: TelegramAPI,
        *,
        owner_chat: str | None = None,
        settings: Settings | None = None,
    ):
        self.store, self.family, self.api = store, family, api
        self.owner_chat = chat_id(owner_chat, "Enrollment owner chat")
        self._guides: dict[str, tuple[str, str, str]] = {}
        self._revoke_confirmation: tuple[str, str] | None = None
        self.sip_profile = Router(family).incoming(Incoming(SIP_INGRESS)).profile
        self.orders = (
            Orders(settings)
            if (
                settings
                and settings.env.get("OUTBOUND_CONTACTS")
                and self.sip_profile
                and self.owner_chat
                and self.sip_profile.telegram_chat_id == self.owner_chat
            )
            else None
        )

    async def _reply(self, target: str, text: str, **options: Any) -> None:
        try:
            await self.api.request("sendMessage", {"chat_id": target, "text": text, **options})
        except TelegramError:
            pass  # Enrollment is durable even if the acknowledgement was lost.

    async def _start(self, target: str, token: str) -> None:
        enrollment = Enrollment(self.store, self.family)
        if self.owner_chat is None:
            reply = (
                "Collegamento attivato. Riceverai qui i messaggi destinati a te."
                if token and enrollment.claim(token, target)
                else "Apri un invito personale valido del proprietario."
            )
        elif token:
            code = enrollment.request_approval(token, target)
            reply = (
                f"Перешли владельцу эту команду в вашем личном чате: /approve {code}"
                if code
                else "Эта ссылка недоступна. Попроси владельца отправить новую."
            )
        else:
            with self.store.transaction() as db:
                bound = db.execute("SELECT 1 FROM bindings WHERE chat_id=?", (target,)).fetchone()
            if bound:
                reply = "Личный Telegram уже подключён."
            elif target == self.owner_chat:
                reply = "Чтобы подключить члена семьи, открой список профилей командой /profiles."
            else:
                reply = "Попроси владельца прислать личную ссылку для подключения."
        await self._reply(target, reply)

    async def _owner_command(self, target: str, command: str, argument: str) -> None:
        enrollment = Enrollment(self.store, self.family)
        if command == "/profiles":
            with self.store.transaction() as db:
                connected = {row[0] for row in db.execute("SELECT profile_id FROM bindings")}
            items = [
                f"{p.owner_name} ({p.id}) — {'подключён' if p.id in connected else 'свободен'}"
                for p in self.family.profiles
            ]
            await self._reply(target, "\n".join(items) + "\nПриглашение: /invite ID_профиля")
        elif command == "/invite":
            if not argument:
                await self._reply(target, "Выбери профиль в /profiles и введи /invite ID_профиля.")
                return
            try:
                bot = await self.api.request("getMe", {})
            except TelegramError:
                await self._reply(target, "Telegram временно недоступен. Повтори /invite позже.")
                return
            username = bot.get("username") if isinstance(bot, dict) else None
            if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                await self._reply(target, "Telegram не подтвердил имя бота.")
                return
            try:
                token = enrollment.invite(argument, require_approval=True)
            except ConfigError:
                await self._reply(target, "Выбери свободный профиль в /profiles.")
                return
            await self._reply(
                target, f"https://t.me/{username}?start={token}\nСсылка действует час."
            )
        elif command == "/approve":
            approved = enrollment.approve(argument)
            if approved is None:
                await self._reply(
                    target, "Вставь команду /approve с действующим кодом от члена семьи."
                )
                return
            await self._reply(target, "Личный Telegram подтверждён.")
            await self._reply(approved, "Подключено. Здесь будут твои резюме звонков.")

    def _sip_setup(
        self, target: str, text: str, msg: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        profile = self.sip_profile
        if not profile or not self.owner_chat or profile.telegram_chat_id != self.owner_chat:
            return None
        accept = "Получать отчёты"
        label, _, receipt = text.partition(" №")
        manual = forwarding.MANUAL.get(label)
        selecting = "users_shared" in msg
        revoke = "Отключить получателя"
        confirming = text.startswith("Подтвердить отключение ")
        if (
            text not in ("/start", accept, revoke)
            and not confirming
            and not manual
            and text not in forwarding.ACTIONS
            and not selecting
        ):
            return None
        remove = {"remove_keyboard": True}
        request_id = 73101
        selector = {
            "text": "Выбрать получателя",
            "request_users": {"request_id": request_id, "user_is_bot": False, "max_quantity": 1},
        }

        def keyboard(button: dict[str, Any]) -> dict[str, Any]:
            rows = [[button]]
            if button is selector:
                rows.append([{"text": forwarding.GUIDE}])
            return {"keyboard": rows, "resize_keyboard": True}

        with self.store.transaction() as db:
            scope = (profile.id, self.owner_chat)
            if not db.execute(
                "SELECT 1 FROM bindings WHERE profile_id=? AND chat_id=? AND enabled=1", scope
            ).fetchone():
                return "Подключение сейчас недоступно.", remove
            row = db.execute(
                "SELECT * FROM sip_report_members WHERE profile_id=?", (profile.id,)
            ).fetchone()
            if row and row["owner_chat"] != self.owner_chat:
                return "Подключение сейчас недоступно.", remove
            if (manual or text in forwarding.ACTIONS) and (
                target == self.owner_chat or (row and row["accepted"] and target == row["chat_id"])
            ):
                line = forwarding.destination(self.store.path.parent)
                scope_key = (*scope, target, line)
                if manual:
                    if self._guides.get(target) != (line, manual[0], receipt) or (
                        "forward_origin" in msg or "forward_date" in msg
                    ):
                        return (
                            "Откройте свежую инструкцию и проверьте номер перед отметкой.",
                            forwarding.menu(forwarding.VODAFONE),
                        )
                    del self._guides[target]
                    return (
                        forwarding.dashboard(db, scope_key, manual),
                        forwarding.menu(*forwarding.MODES, forwarding.TEST),
                    )
                self._guides.pop(target, None)
                if text in forwarding.MODES and line:
                    receipt = secrets.token_hex(4)
                    self._guides[target] = (line, text, receipt)
                message, markup = forwarding.instructions(text, line, receipt)
                if text == forwarding.VODAFONE:
                    message = forwarding.dashboard(db, scope_key) + "\n\n" + message
                return message, markup
            if target == self.owner_chat:
                if row and row["accepted"]:
                    if text == revoke:
                        confirmation = "Подтвердить отключение " + secrets.token_hex(4)
                        self._revoke_confirmation = (row["chat_id"], confirmation)
                        return (
                            "Новые отчёты будут приходить вам. Неотправленные отчёты "
                            "получателя будут заблокированы. Уже начатую отправку отменить нельзя.",
                            forwarding.menu(confirmation, "/start"),
                        )
                    if self._revoke_confirmation == (row["chat_id"], text) and not (
                        "forward_origin" in msg or "forward_date" in msg
                    ):
                        self._revoke_confirmation = None
                        self._guides.pop(row["chat_id"], None)
                        db.execute(
                            "DELETE FROM sip_report_members WHERE profile_id=?", (profile.id,)
                        )
                        pins = (
                            "SELECT call_id FROM sip_call_chats "
                            "WHERE profile_id=? AND owner_chat=? AND chat_id=?"
                        )
                        params = (*scope, row["chat_id"])
                        db.execute(
                            "INSERT OR IGNORE INTO metadata(key,value) "
                            f"SELECT 'delivery_revoked:' || call_id,'1' FROM ({pins})",
                            params,
                        )
                        db.execute(
                            "UPDATE outbox SET state='blocked',lease_token=NULL,lease_until=0 "
                            f"WHERE state!='complete' AND call_id IN ({pins})",
                            params,
                        )
                        return "Получатель отключён. Новые отчёты приходят вам.", keyboard(selector)
                    self._revoke_confirmation = None
                    return (
                        "Получатель подключён. Отчёты о новых звонках приходят в его личный чат.",
                        forwarding.menu(forwarding.GUIDE, revoke),
                    )
                if selecting:
                    shared = msg["users_shared"]
                    users = shared.get("users") if isinstance(shared, dict) else None
                    if (
                        not isinstance(users, list)
                        or len(users) != 1
                        or not isinstance(users[0], dict)
                        or shared.get("request_id") != request_id
                        or "forward_origin" in msg
                        or "forward_date" in msg
                    ):
                        return "Выберите один аккаунт кнопкой ниже.", keyboard(selector)
                    candidate = users[0].get("user_id")
                    if (
                        type(candidate) is not int
                        or candidate <= 0
                        or db.execute(
                            "SELECT 1 FROM enrollment_chats WHERE chat_id=?", (str(candidate),)
                        ).fetchone()
                    ):
                        return "Выберите другой личный аккаунт.", keyboard(selector)
                    db.execute(
                        "INSERT INTO sip_report_members VALUES(?,?,?,0) ON CONFLICT(profile_id) "
                        "DO UPDATE SET chat_id=excluded.chat_id",
                        (*scope, str(candidate)),
                    )
                    return (
                        "Аккаунт выбран. Передайте получателю имя этого бота. "
                        "До подключения отчёты приходят вам.",
                        keyboard(selector),
                    )
                return (
                    f"Выберите, кто будет получать отчёты о звонках для {profile.owner_name}. "
                    "До подключения отчёты приходят вам.",
                    keyboard(selector),
                )
            if not row or target != row["chat_id"]:
                return "Попросите владельца выбрать ваш аккаунт, затем нажмите /start.", remove
            if row["accepted"]:
                return "Подключено. Отчёты о новых звонках приходят сюда.", forwarding.menu(
                    forwarding.GUIDE
                )
            if text == accept:
                if db.execute(
                    "SELECT 1 FROM enrollment_chats WHERE chat_id=?", (target,)
                ).fetchone():
                    return "Этот чат уже подключён к другому профилю.", remove
                db.execute(
                    "UPDATE sip_report_members SET accepted=1 WHERE profile_id=?", (profile.id,)
                )
                return (
                    "Подключено. Теперь настройте, когда мобильный будет передавать "
                    "звонки секретарю.",
                    forwarding.menu(forwarding.GUIDE),
                )
            return (
                "Секретарь отвечает на переадресованные звонки и присылает вам резюме. "
                "Сначала подключите отчёты, затем бот покажет, что набрать на телефоне.",
                keyboard({"text": accept}),
            )

    def _can_check(self, target: str, line: str) -> bool:
        assert self.sip_profile and self.owner_chat
        return bool(
            line
            and line == forwarding.destination(self.store.path.parent)
            and self.store.db.execute(
                "SELECT 1 FROM bindings b LEFT JOIN sip_report_members m "
                "ON m.profile_id=b.profile_id WHERE b.profile_id=? AND b.chat_id=? "
                "AND b.enabled=1 AND (m.profile_id IS NULL OR m.owner_chat=b.chat_id) "
                "AND (b.chat_id=? OR (m.accepted=1 AND m.chat_id=?))",
                (self.sip_profile.id, self.owner_chat, target, target),
            ).fetchone()
        )

    async def _private_message(self, target: str, text: str, msg: dict[str, Any]) -> None:
        if self.orders and target == self.owner_chat:
            result = await self.orders.handle(text, msg, self.api)
            if result:
                await self._reply(target, result)
                return
        setup = self._sip_setup(target, text, msg)
        if setup:
            guide = self._guides.get(target)
            await self._reply(target, setup[0], reply_markup=setup[1])
            if text in forwarding.MODES and guide and guide[1] == text:
                line = guide[0]
                if not self._can_check(target, line):
                    self._guides.pop(target, None)
                    await self._reply(
                        target,
                        "Настройки изменились. Откройте инструкцию заново.",
                        reply_markup=forwarding.menu(forwarding.GUIDE),
                    )
                    return
                await self._reply(
                    target,
                    "1. Нажмите «📋 Включить».\n"
                    "2. Вставьте код в «Телефон» и нажмите вызов с SIM Vodafone.\n"
                    "3. После ответа оператора нажмите «Я включила» внизу чата.\n\n"
                    "Для проверки или отключения скопируйте нужную команду и наберите её.",
                    reply_markup=forwarding.copy_buttons(text, line),
                )
            return
        parts = text.split(maxsplit=1)
        if not parts:
            return
        command, argument = parts[0], parts[1].strip() if len(parts) == 2 else ""
        if command == "/start":
            await self._start(target, argument)
        elif target == self.owner_chat:
            await self._owner_command(target, command, argument)

    async def poll_once(self) -> None:
        with self.store.transaction() as db:
            cursor = dict(
                db.execute(
                    "SELECT key,value FROM metadata WHERE "
                    "key IN ('telegram_offset','telegram_seen')"
                )
            )
        previous = int(cursor.get("telegram_offset", "0"))
        # Telegram may restart numbering after a week without updates. Empty polls
        # must not extend the cursor lifetime. A legacy cursor has no reliable age.
        age = time.time() - float(cursor.get("telegram_seen", "0"))
        offset = previous if 0 <= age < 5 * 86400 else 0
        try:
            updates = await self.api.request(
                "getUpdates",
                {"offset": offset, "timeout": 20, "limit": 10, "allowed_updates": ["message"]},
            )
        except TelegramError:
            health.update(self.store, "telegram", "unavailable")
            raise
        if not isinstance(updates, list):
            raise TelegramError(0)
        health.update(self.store, "telegram", "ready")
        # On upgrade, the last batch may have been processed but not yet
        # acknowledged. If its high-water mark is present, skip that entire prefix.
        if "telegram_seen" not in cursor:
            for index, item in enumerate(updates):
                if item.get("update_id") == previous - 1:
                    updates = updates[index:]
                    break
        for update in updates:
            uid = update.get("update_id")
            if type(uid) is not int or uid < offset:
                continue
            msg = update.get("message", {})
            chat = msg.get("chat", {})
            author = msg.get("from", {})
            text = msg.get("text", "")
            private = (
                chat.get("type") == "private"
                and type(chat.get("id")) is int
                and chat["id"] > 0
                and type(author.get("id")) is int
                and author.get("id") == chat["id"]
            )
            replay = "telegram_seen" not in cursor and uid == previous - 1
            if private and isinstance(text, str) and not replay:
                await self._private_message(str(chat["id"]), text, msg)
            offset = uid + 1
            with self.store.transaction() as db:
                db.execute(
                    "INSERT INTO metadata VALUES('telegram_offset',?) ON CONFLICT(key) "
                    "DO UPDATE SET value=excluded.value",
                    (str(offset),),
                )
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES('telegram_seen',?)",
                    (str(time.time()),),
                )


async def verify_private_chat(api: TelegramAPI, target: str) -> None:
    chat = await api.request("getChat", {"chat_id": target})
    if not isinstance(chat, dict) or chat.get("type") != "private" or str(chat.get("id")) != target:
        raise TelegramError(400)


async def notify_billing_review(store: Store, api: TelegramAPI, target: str, reviewed: str) -> None:
    policy = billing_status({"BILLING_REVIEWED_ON": reviewed})
    state = policy["state"]
    if state == "current":
        return
    revision = f"{target}:{reviewed}:{state}"
    with store.transaction() as db:
        last = db.execute("SELECT value FROM metadata WHERE key='billing_notice'").fetchone()
    if last and last[0] == revision:
        return
    text = (
        f"Проверьте тарифы голосового API. Текущая проверка действует до {policy['valid_through']}."
        if state == "expires_soon"
        else "Требуется проверка тарифов голосового API. Платные звонки приостановлены."
    )
    await verify_private_chat(api, target)
    await api.request("sendMessage", {"chat_id": target, "text": text})
    with store.transaction() as db:
        db.execute("INSERT OR REPLACE INTO metadata VALUES('billing_notice',?)", (revision,))


async def run_workers(
    store: Store,
    family: Family,
    api: TelegramAPI,
    summary_worker: Any,
    *,
    operator_chat: str | None = None,
    owner_chat: str | None = None,
    billing_reviewed_on: str | None = None,
    settings: Settings | None = None,
) -> None:
    poller = BotPoller(store, family, api, owner_chat=owner_chat, settings=settings)
    backoff = 2
    while True:
        try:
            webhook = await api.request("getWebhookInfo", {})
            break
        except TelegramError as exc:
            health.update(store, "telegram", "unavailable")
            if not exc.transient:
                raise
            await asyncio.sleep(max(backoff, exc.retry_after))
            backoff = min(60, backoff * 2)
    if not isinstance(webhook, dict) or webhook.get("url"):
        raise ConfigError(
            "Use a dedicated bot without an active webhook; existing bot settings are unchanged"
        )
    Enrollment(store, family).import_explicit_destinations()
    health.update(store, "telegram", "ready")
    delivery = DeliveryWorker(store, family, api, operator_chat=operator_chat)

    async def summaries() -> None:
        while True:
            await summary_worker.process_one()
            await asyncio.sleep(0.5)

    async def deliveries() -> None:
        while True:
            await delivery.process_one()
            await asyncio.sleep(0.5)

    async def updates() -> None:
        next_check = 0.0
        target = operator_chat or owner_chat
        while True:
            try:
                if billing_reviewed_on is not None and target and time.monotonic() >= next_check:
                    next_check = time.monotonic() + 3600
                    with suppress(TelegramError):
                        await notify_billing_review(store, api, target, billing_reviewed_on)
                await poller.poll_once()
            except TelegramError as exc:
                if not exc.transient:
                    raise
                await asyncio.sleep(max(2, exc.retry_after))

    async with asyncio.TaskGroup() as group:
        if poller.orders:
            poller.orders.spawn = group.create_task
        group.create_task(summaries())
        group.create_task(deliveries())
        group.create_task(updates())
