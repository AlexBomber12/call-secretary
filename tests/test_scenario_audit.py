"""Offline end-to-end regression scenarios with synthetic calls and Telegram chats."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from test_voice import Endpoint, Socket

from call_secretary import cli, forwarding, runtime, sip
from call_secretary.budget import Ledger
from call_secretary.calls import CallController
from call_secretary.config import IngressRoute
from call_secretary.routing import REPORT_RECIPIENT_CONFLICT, SIP_INGRESS, Incoming
from call_secretary.storage import Store
from call_secretary.summaries import SummaryWorker, fallback
from call_secretary.telegram import (
    BotPoller,
    CapturedTelegram,
    DeliveryWorker,
    Enrollment,
    TelegramError,
)
from call_secretary.voice import TRANSCRIPTION_DONE, Realtime

run = asyncio.run


@pytest.fixture
def line(settings):
    p = replace(settings.family.profiles[0], telegram_chat_id="101")
    f = replace(
        settings.family, profiles=(p,), routes=(IngressRoute(SIP_INGRESS, p.id, None, True),)
    )
    return replace(settings, family=f)


@pytest.fixture
def db(line):
    with Store(line.state_dir, mode="live") as s:
        Enrollment(s, line.family).import_explicit_destinations()
        yield s


class Bot(CapturedTelegram):
    def __init__(self):
        super().__init__()
        self.inbox = []
        self.fail = 0
        self.offsets = []

    async def request(self, method, payload):
        if method == "getUpdates":
            offset = payload["offset"]
            self.offsets.append(offset)
            self.inbox = [u for u in self.inbox if u["update_id"] >= offset]
            return self.inbox[:10]
        if self.fail:
            raise TelegramError(self.fail)
        return await super().request(method, payload)


@pytest.fixture
def chat(db, line):
    api = Bot()
    bot = BotPoller(db, line.family, api, owner_chat="101")

    def visit(sender, text="", uid=None, **extra):
        i = uid if uid is not None else (max([u["update_id"] for u in api.inbox] + [0]) + 1)
        api.inbox.append(
            {
                "update_id": i,
                "message": {
                    "from": {"id": sender},
                    "chat": {"id": sender, "type": "private"},
                    "text": text,
                    **extra,
                },
            }
        )
        count = len(api.receipts)
        run(bot.poll_once())
        return api.receipts[count:]

    return api, visit


def bind(visit, who):
    markup = visit(101, "/start")[0]["reply_markup"]
    rid = markup["keyboard"][0][0]["request_users"]["request_id"]
    visit(101, users_shared={"request_id": rid, "users": [{"user_id": who}]})
    visit(who, "/start")
    visit(who, "Получать отчёты")


def incoming(db, line):
    return CallController(db, line.family, Incoming(SIP_INGRESS, "+12025550123"))


class Provider:
    def __init__(self, **fields):
        self.payload = None
        self.fields = fields

    async def generate(self, payload, language):
        self.payload = payload
        data = fallback([]) | self.fields
        return {
            "id": "test",
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "text": json.dumps(data),
        }


def report(db, line, provider=None, rates=None):
    assert run(SummaryWorker(db, line.family, provider=provider, rates=rates).process_one())
    return db.db.execute("SELECT text FROM outbox ORDER BY rowid DESC LIMIT 1").fetchone()[0]


@pytest.mark.parametrize("kind", ["refused", "connect_timeout", "handshake_timeout"])
def test_sip_unavailable(line, db, kind):
    @asynccontextmanager
    async def connect(*args):
        if kind == "connect_timeout":
            raise TimeoutError
        if kind == "refused":
            raise ConnectionError
        socket = AsyncMock()
        socket.recv.side_effect = asyncio.Event().wait
        yield socket

    async def serve(handler, **kwargs):
        reader = asyncio.StreamReader()
        reader.feed_data(bytes([1, 0, 16]) + bytes(16))
        w = AsyncMock()
        w.close = Mock()
        await handler(reader, w)
        return AsyncMock()

    timeout = asyncio.timeout

    def short_ack(seconds):
        return timeout(0.01 if seconds == 15 else seconds)

    with (
        patch.object(asyncio, "timeout", short_ack),
        patch.object(asyncio, "start_unix_server", serve, create=True),
        patch.object(runtime, "connect_api", connect),
        patch.object(sip, "SERVICE_PROMPT"),
        patch.object(sip, "play_phrase") as phrase,
    ):
        run(sip.run_sip(line))
    text = report(db, line)
    status = db.db.execute("SELECT status FROM calls").fetchone()[0]
    assert (status, phrase.await_count) == ("provider_or_audio_error", 1), (
        status,
        phrase.await_count,
        text,
    )


@pytest.mark.parametrize("status", ["completed", "cancelled"])
def test_interrupted_recipient_correction(db, line, rates, status):
    f = replace(
        line.family,
        profiles=(
            *line.family.profiles,
            replace(
                line.family.profiles[0],
                id="member_b",
                owner_name="Persona B",
                aliases=("Persona B",),
                telegram_chat_id="102",
            ),
        ),
        routes=(),
    )
    Enrollment(db, f).import_explicit_destinations()
    c = CallController(db, f, Incoming("shared"))
    run(c.tool("select_recipient", {"profile_id": f.profiles[0].id}))
    db.utterance(c.cid, "u", "caller", "Mi correggo, il messaggio è per Persona B.")

    async def events():
        v = Realtime(
            Socket(),
            Endpoint(),
            c,
            rates,
            c.router.instructions(c.profile),
            c.router.tools(c.profile),
            "marin",
        )
        await v.request_response()
        await v.handle({"type": "response.created", "response": {"id": "r"}})
        await v.handle({"type": "input_audio_buffer.speech_started", "item_id": "new"})
        output = dict(
            type="function_call",
            name=REPORT_RECIPIENT_CONFLICT,
            arguments="{}",
            call_id="hold",
            status="completed",
        )
        await v.handle(
            {
                "type": "response.done",
                "response": {
                    "id": "r",
                    "status": status,
                    "status_details": {"reason": "turn_detected"}
                    if status == "cancelled"
                    else None,
                    "usage": {},
                    "output": [output],
                },
            }
        )

        assert "contestato" in v.prompt
        assert [tool["name"] for tool in v.tools] == ["finish_call"]

    run(events())
    c.finish()
    provider = Provider(narrative="Сообщение для другого получателя.")
    assert run(SummaryWorker(db, f, provider=provider, rates=rates).process_one())
    api = CapturedTelegram()
    run(DeliveryWorker(db, f, api).process_one())
    assert not api.receipts, (db.call(c.cid)["status"], api.receipts)


@pytest.mark.parametrize("content", ["", "   ", "per favore richiamami"])
def test_speech_completion(db, line, rates, content):
    c = incoming(db, line)

    async def conversation():
        v = Realtime(Socket(), Endpoint(), c, rates, "prompt", [], "marin")
        for kind in ("speech_started", "speech_stopped", "committed"):
            await v.handle({"type": "input_audio_buffer." + kind, "item_id": "u"})
        await v.handle({"type": TRANSCRIPTION_DONE, "item_id": "u", "transcript": content})
        c.finish("ended" if v.transcript_complete else "ended_text_incomplete")

    run(conversation())
    text = report(db, line)
    if content.strip():
        assert db.transcript(c.cid)[0]["text"] == content
    else:
        assert "не распознана" in text, text


@pytest.mark.parametrize(
    "field,expected",
    [
        ("urgency", "сроч"),
        ("language", "итальян"),
        ("next_step", "17:00"),
        ("callback", "+12025550124"),
    ],
)
def test_report_facts(db, line, rates, field, expected):
    c = incoming(db, line)
    db.utterance(
        c.cid, "u", "caller", "Sono Chiara. È urgente, richiama prima delle 17:00 al +12025550124."
    )
    c.finish()
    p = Provider(
        narrative="Chiara просит перезвонить.",
        caller_name="Chiara",
        language="итальянский",
        urgency="urgent",
        next_step="Позвонить до 17:00.",
        callback="+12025550124",
    )
    report(db, line, p, rates)
    api = CapturedTelegram()
    assert run(DeliveryWorker(db, line.family, api).process_one())
    text = api.receipts[0]["text"]
    assert "+12025550123" in text and api.receipts[0]["chat_id"] == "101"
    assert expected in text.lower(), (field, text)


def test_late_correction_in_long_call(db, line, rates):
    c = incoming(db, line)
    db.utterance(c.cid, "first", "caller", "Встреча в 15:00. " + "подробности встречи " * 525)
    for i in range(3):
        db.utterance(c.cid, "s" + str(i), "assistant", "уточнение " * 500)
    db.utterance(c.cid, "last", "caller", "Поправка. Встреча в 18:30.")
    c.finish()

    class Corrected(Provider):
        async def generate(self, payload, language):
            self.fields["narrative"] = (
                "Встреча в 18:30." if "18:30" in payload["caller_text"] else "Встреча в 15:00."
            )
            return await super().generate(payload, language)

    p = Corrected()
    text = report(db, line, p, rates)
    assert "18:30" in db.transcript(c.cid)[-1]["text"]
    assert "только часть" in text and "18:30" in text and "15:00" not in text
    assert "18:30" in json.dumps(p.payload), (list(p.payload), len(p.payload["caller_text"]), text)


@pytest.mark.parametrize("failure", [429, 500, 403])
def test_delivery_after_reopening(db, line, chat, failure):
    api, visit = chat
    bind(visit, 202)
    c = incoming(db, line)
    c.finish()
    report(db, line)
    api.fail = failure
    run(DeliveryWorker(db, line.family, api).process_one())
    api.fail = 0
    visit(202, "/start")
    with Store(line.state_dir, mode="live") as s:
        Enrollment(s, line.family).import_explicit_destinations()
        worker = DeliveryWorker(s, line.family, api)
        count = len(api.receipts)
        run(worker.process_one(now=10**10))
        actual = s.db.execute("SELECT state FROM outbox").fetchone()[0]
        if failure == 403:
            assert actual == "blocked" and len(api.receipts) == count
        else:
            assert actual == "complete" and api.receipts[-1]["chat_id"] == "202"


def test_revoke_after_retry(db, line, chat):
    api, visit = chat
    bind(visit, 202)
    c = incoming(db, line)
    c.finish()
    report(db, line)
    api.fail = 429
    run(DeliveryWorker(db, line.family, api).process_one())
    api.fail = 0
    confirm = visit(101, "Отключить получателя")[0]["reply_markup"]["keyboard"][0][0]["text"]
    visit(101, confirm)
    bind(visit, 303)
    assert not run(DeliveryWorker(db, line.family, api).process_one(now=10**10))
    assert tuple(db.db.execute("SELECT state,chat_id FROM outbox").fetchone()) == ("blocked", "202")
    incoming(db, line).finish()
    report(db, line)
    assert run(DeliveryWorker(db, line.family, api).process_one())
    assert api.receipts[-1]["chat_id"] == "303"


def test_first_message_after_long_idle(db, line, chat, monkeypatch):
    api, visit = chat
    visit(101, "/start", uid=1000)
    import time

    future = time.time() + 9 * 86400
    monkeypatch.setattr(time, "time", lambda: future)
    api.inbox.clear()  # The old update is no longer retained after nine days.
    result = visit(101, "/start", uid=30)
    assert result, (api.offsets, api.inbox)
    assert visit(101, "/start", uid=31) and api.offsets[-1] == 31


def test_operator_can_find_blocked_summary(db, line, monkeypatch, capsys):
    c = incoming(db, line)
    c.finish()
    absent = replace(
        line.family,
        profiles=(replace(line.family.profiles[0], id="other", telegram_chat_id="102"),),
        routes=(),
    )
    assert run(SummaryWorker(db, absent).process_one())
    assert db.db.execute("SELECT state FROM summary_jobs").fetchone()[0] == "blocked"
    monkeypatch.setattr(cli.Settings, "load", lambda *a: line)
    assert cli.main(["review"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in listing["blocked_summaries"]] == [c.cid]


def test_manual_mark_belongs_to_number_shown(db, chat):
    api, visit = chat
    bind(visit, 202)
    path = db.path.parent / "sip-forward-to"
    path.write_text("+390000000000")
    messages = visit(202, "Если занято")
    confirm = messages[0]["reply_markup"]["keyboard"][0][0]["text"]
    assert (
        "+390000000000" in messages[1]["reply_markup"]["inline_keyboard"][1][0]["copy_text"]["text"]
    )
    path.write_text("+390000000001")
    visit(202, confirm)
    dashboard = visit(202, "Vodafone Italia")[0]["text"]
    assert "✅" not in dashboard, dashboard


@pytest.mark.parametrize("stage", ["active", "ended", "queued", "leased", "retry", "sent"])
@pytest.mark.parametrize("change", ["owner_to_member", "revoke", "replace", "same_user_back"])
def test_cutover_matrix(db, line, chat, stage, change):
    api, visit = chat
    pinned = change != "owner_to_member"
    if pinned:
        bind(visit, 202)
    c = incoming(db, line)
    db.utterance(c.cid, "u", "caller", "Проверочное сообщение.")
    summary = SummaryWorker(db, line.family)
    output = CapturedTelegram()
    if stage != "active":
        c.finish()
    if stage not in ("active", "ended"):
        assert run(summary.process_one())
    if stage == "leased":
        assert db.claim_job("outbox", now=1, lease_seconds=10)
    if stage == "retry":
        api.fail = 429
        assert run(DeliveryWorker(db, line.family, api).process_one(now=1))
        api.fail = 0
    if stage == "sent":
        assert run(DeliveryWorker(db, line.family, output).process_one())
    if pinned:
        button = visit(101, "Отключить получателя")[0]["reply_markup"]["keyboard"][0][0]["text"]
        visit(101, button)
    if change != "revoke":
        bind(visit, 303 if change == "replace" else 202)
    if stage == "active":
        c.finish()
    with Store(line.state_dir, mode="live") as other:
        Enrollment(other, line.family).import_explicit_destinations()
        run(SummaryWorker(other, line.family).process_one())
        worker = DeliveryWorker(other, line.family, output)
        run(worker.process_one(now=10**10))
        run(worker.process_one(now=10**10 + 500))
        expected = [] if pinned and stage != "sent" else ["202" if pinned else "101"]
        assert [x["chat_id"] for x in output.receipts] == expected
        row = other.db.execute("SELECT state FROM outbox WHERE call_id=?", (c.cid,)).fetchone()
        assert row[0] == ("complete" if expected else "blocked")


@pytest.mark.parametrize(
    "text", ["Позвоните завтра.", "Please call tomorrow.", "Mi richiami domani."]
)
def test_synthetic_end_to_end(line, db, chat, rates, text):
    api, visit = chat
    bind(visit, 202)
    c = incoming(db, line)

    async def conversation():
        v = Realtime(
            Socket(),
            Endpoint(),
            c,
            rates,
            c.router.instructions(c.profile),
            c.router.tools(c.profile),
            "marin",
        )
        for kind in ("speech_started", "speech_stopped", "committed"):
            await v.handle({"type": "input_audio_buffer." + kind, "item_id": "u"})
        await v.handle({"type": TRANSCRIPTION_DONE, "item_id": "u", "transcript": text})
        await v.handle(
            {
                "type": "response.done",
                "response": {
                    "id": "r",
                    "usage": {},
                    "status": "completed",
                    "output": [
                        dict(
                            type="function_call", name="finish_call", arguments="{}", call_id="end"
                        )
                    ],
                },
            }
        )
        await asyncio.wait_for(v.finish_event.wait(), 1)
        assert v.transcript_complete

    run(conversation())
    c.finish()
    p = Provider(narrative="Просит позвонить завтра.")
    report(db, line, p, rates)
    assert p.payload["utterances"][0]["text"] == text
    assert run(DeliveryWorker(db, line.family, api).process_one())
    assert api.receipts[-1]["chat_id"] == "202"
    assert "Просит позвонить завтра." in api.receipts[-1]["text"]


def test_contact_changed_during_copy(db, chat):
    api, visit = chat
    bind(visit, 202)
    path = db.path.parent / "sip-forward-to"
    path.write_text("+390000000000")
    request = api.request

    async def update(method, payload):
        result = await request(method, payload)
        if method == "sendMessage":
            path.write_text("+390000000001")
        return result

    api.request = update
    messages = visit(202, "Если занято")
    assert len(messages) == 2
    assert "inline_keyboard" not in messages[1]["reply_markup"]
    assert "заново" in messages[1]["text"]


@pytest.mark.parametrize("code", ["61", "67", "62", "21"])
def test_mode_codes(line, db, chat, code):
    api, visit = chat
    bind(visit, 202)
    mode = next(m for m, v in forwarding.MODES.items() if v[0] == code)
    path = db.path.parent / "sip-forward-to"
    number = "+390000000000"
    path.write_text(number)
    for who in (101, 202, 303):
        messages = visit(who, mode)
        assert (number in str(messages)) == (who != 303)
        if who == 303:
            continue
        commands = [f"*#{code}#", f"*{code}*{number}#", f"##{code}#"]
        assert all(c in messages[0]["text"] for c in commands)
        keys = messages[1]["reply_markup"]["inline_keyboard"]
        assert [r[0]["copy_text"]["text"] for r in keys][:3] == commands


@pytest.mark.parametrize("month", range(1, 13))
def test_month_rollover_with_retry_and_reconciliation(db, line, month):
    boundary = datetime(2026, month, 1, tzinfo=ZoneInfo("Europe/Rome")).astimezone(UTC)
    a = boundary - timedelta(seconds=5)
    b = boundary + timedelta(seconds=5)
    ledger = Ledger(db, Decimal("50"))
    cid = db.create_call(SIP_INGRESS, now=a.timestamp())
    ledger.reserve(cid, Decimal("7"), now=a)
    ledger.consume(cid, "voice", Decimal("0.8"), now=a)
    ledger.consume(cid, "voice", Decimal("0.8"), now=b)
    ledger.consume(cid, "summary", Decimal("0.2"), now=b)
    db.end_call(cid, now=b.timestamp())
    db.complete_summary(cid, db.claim_job("summary_jobs")["lease_token"], {"report": "test"}, None)
    assert [ledger.status(now=d)["committed_eur"] for d in (a, b)] == ["7", "7"]
    with Store(line.state_dir, mode="live") as other:
        after = Ledger(other, Decimal("50"))
        assert [after.status(now=d)["accounted_eur"] for d in (a, b)] == ["0.8", "0.2"]
        for _ in range(2):
            after.reconcile(cid, Decimal("1.000001"))
            assert sum(Decimal(after.status(now=d)["committed_eur"]) for d in (a, b)) == Decimal(
                "1.000001"
            )


@pytest.mark.parametrize(
    "words",
    ["Перезвонить после 18:30.", "А" * 8000 + "18:30", "\0" * 15000 + "18:30"],
    ids=["short", "long", "escaped"],
)
def test_summary_payload_survives_escaping_and_long_assistant_turns(db, line, rates, words):
    c = incoming(db, line)
    for i in range(3):
        db.utterance(c.cid, f"assistant-{i}", "assistant", "А" * 14000)
    db.utterance(c.cid, "caller", "caller", words)
    c.finish()
    provider = Provider(narrative="Просит позвонить после 18:30.")
    report(db, line, provider, rates)
    value = provider.payload["caller_text"]
    assert value.endswith("18:30" if not words.endswith(".") else "18:30.")
    assert len(json.dumps(provider.payload, ensure_ascii=False).encode()) <= 48000
    if len(words) <= 10000:
        assert value == words
    else:
        assert "пропуск" in value and value.startswith(words[:100])


def test_report_avoids_repeating_a_complete_step(db, line, rates):
    c = incoming(db, line)
    db.utterance(c.cid, "u", "caller", "Urgente")
    c.finish()
    provider = Provider(
        narrative="Срочно перезвонить до 17:00.",
        language="it",
        next_step="Перезвонить до 17:00.",
        urgency="urgent",
    )
    text = report(db, line, provider, rates)
    assert text.count("17:00") == text.lower().count("сроч") == 1
    assert "Язык разговора: итальянский" in text


def test_legacy_cursor_does_not_repeat_unconfirmed_batch(db, line):
    db.db.execute("INSERT INTO metadata VALUES('telegram_offset','104')")
    api = Bot()
    api.inbox = [
        {
            "update_id": i,
            "message": {
                "from": {"id": 101},
                "chat": {"id": 101, "type": "private"},
                "text": "/start",
            },
        }
        for i in range(101, 105)
    ]
    for _ in range(2):
        run(BotPoller(db, line.family, api, owner_chat="101").poll_once())
    assert len(api.receipts) == 1 and api.offsets == [0, 105]


@pytest.mark.parametrize(
    "scenario", ["reuse", "restart", "forward", "change_mode", "rebind", "old_label"]
)
def test_manual_checklist_rejects_stale_or_forwarded_buttons(db, line, chat, scenario):
    api, visit = chat
    bind(visit, 202)
    (db.path.parent / "sip-forward-to").write_text("+390000000000")
    keyboard = visit(202, "Если занято")[0]["reply_markup"]["keyboard"]
    button = keyboard[0][0]["text"]
    if scenario == "reuse":
        assert "✅" in visit(202, button)[0]["text"]
        button = keyboard[1][0]["text"]
    if scenario == "change_mode":
        visit(202, "Все звонки")
    if scenario == "rebind":
        confirmation = visit(101, "Отключить получателя")[0]["reply_markup"]["keyboard"][0][0][
            "text"
        ]
        visit(101, confirmation)
        bind(visit, 202)
    if scenario == "old_label":
        button = "Я включила · Если занято"
    if scenario == "restart":
        bot = BotPoller(db, line.family, api, owner_chat="101")
        run(bot._private_message("202", button, {}))
    else:
        visit(202, button, **({"forward_origin": {}} if scenario == "forward" else {}))
    assert "инструкцию" in api.receipts[-1]["text"]
    dashboard = visit(202, "Vodafone Italia")[0]["text"]
    assert ("✅" in dashboard) == (scenario == "reuse")
