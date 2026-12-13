import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from test_voice import Endpoint, Socket
from test_voice_edges import done

from call_secretary import runtime, sip
from call_secretary.budget import BudgetError, Ledger
from call_secretary.calls import CallController
from call_secretary.config import ConfigError, IngressRoute
from call_secretary.routing import REPORT_RECIPIENT_CONFLICT, SIP_INGRESS, Incoming
from call_secretary.storage import Store
from call_secretary.summaries import SummaryWorker
from call_secretary.telegram import BotPoller, CapturedTelegram, Enrollment
from call_secretary.voice import Realtime


@pytest.fixture
def line(settings):
    p = replace(settings.family.profiles[0], telegram_chat_id="101")
    f = replace(
        settings.family, profiles=(p,), routes=(IngressRoute(SIP_INGRESS, p.id, None, True),)
    )
    return replace(settings, family=f)


@pytest.mark.parametrize("before", [False, True])
def test_interrupted_conflict_still_blocks_delivery(settings, rates, before):
    async def scenario(s):
        c = CallController(s, settings.family, Incoming("shared"))
        await c.tool("select_recipient", {"profile_id": "member_a"})
        v = Realtime(Socket(), Endpoint(), c, rates, "test", [], "test")
        await v.request_response()
        events = [
            {"type": "response.created", "response": {"id": "r"}},
            {"type": "input_audio_buffer.speech_started", "item_id": "i"},
        ]
        for event in events[::-1] if before else events:
            await v.handle(event)
        await v.handle(
            done(
                output=[
                    dict(type="function_call", name="finish_call", arguments="{}", call_id="end"),
                    dict(
                        type="function_call",
                        name=REPORT_RECIPIENT_CONFLICT,
                        arguments="{}",
                        call_id="hold",
                    ),
                ]
            )
        )
        assert not v.finish_event.is_set()
        c.finish()
        assert await SummaryWorker(s, settings.family).process_one()
        assert s.call(c.cid)["status"] == "recipient_disputed"
        assert not s.db.execute("SELECT 1 FROM outbox").fetchall()

    with Store(settings.state_dir) as store:
        asyncio.run(scenario(store))


def test_sip_recovers_only_its_calls_before_listening(line, monkeypatch):
    with Store(line.state_dir, mode="live") as s:
        c = CallController(s, line.family, Incoming(SIP_INGRESS))
        other = s.create_call("modem")
        c.ledger.reserve(c.cid, Decimal("1"))
        s.utterance(c.cid, "u", "caller", "synthetic")

        async def serve(*args, **kwargs):
            assert s.call(c.cid)["status"] == "interrupted"
            assert s.call(other)["ended"] is None
            return AsyncMock()

        monkeypatch.setattr(asyncio, "start_unix_server", serve, raising=False)
        for _ in range(2):
            asyncio.run(sip.run_sip(line))
        assert s.counts()["summary_pending"] == 1
        assert asyncio.run(SummaryWorker(s, line.family).process_one())
        assert s.transcript(c.cid)[0]["text"] == "synthetic"
        assert c.ledger.status()["committed_eur"] == "1"


def test_expired_sip_creates_local_report_without_paid_work(line, monkeypatch):
    bad = replace(line, env=line.env | {"BILLING_REVIEWED_ON": "2000-01-01"})
    connect = AsyncMock()
    monkeypatch.setattr(runtime, "connect_api", connect)
    audio = AsyncMock()
    with pytest.raises(ConfigError):
        asyncio.run(runtime.run_audio_call(bad, None, Incoming(SIP_INGRESS), audio))
    connect.assert_not_called()
    audio.assert_not_called()
    with Store(line.state_dir, mode="live") as s:
        assert asyncio.run(SummaryWorker(s, line.family).process_one())
        assert not s.db.execute("SELECT 1 FROM budget_reservations").fetchall()
        row = s.db.execute("SELECT * FROM outbox").fetchone()
        assert row["chat_id"] == "101" and "недоступ" in row["text"]
        assert s.call(row["call_id"])["status"] == "voice_unavailable"
    with pytest.raises(ConfigError):
        asyncio.run(runtime.run_microphone(bad, None))
    with Store(line.state_dir) as s:
        assert s.counts()["calls"] == 1


@pytest.mark.parametrize("second", [0, 2])
def test_final_cost_not_duplicated_at_midnight(tmp_path, second):
    with Store(tmp_path / "db") as s:
        ledger = Ledger(s, Decimal(50))
        a = datetime(2026, 11, 30, 22, 59, tzinfo=UTC)
        b = datetime(2026, 11, 30, 23, 1, tzinfo=UTC)
        cid = s.create_call("line", now=a.timestamp())
        ledger.reserve(cid, Decimal(10), now=a)

        def totals():
            return [Decimal(ledger.status(now=d)["accounted_eur"]) for d in (a, b)]

        with pytest.raises(BudgetError, match="usage month"):
            ledger.consume(cid, "voice", Decimal(3), now=a.replace(month=10))
        ledger.consume(cid, "voice", Decimal(3), now=a)
        ledger.consume(cid, "voice", Decimal(3), now=b)
        if second:
            ledger.consume(cid, "summary", Decimal(second), now=b)
        assert totals() == [3, second]
        assert ledger.status(now=b)["committed_eur"] == "10"
        s.end_call(cid, now=(b if second else a).timestamp() + 5)
        s.complete_summary(
            cid,
            s.claim_job("summary_jobs")["lease_token"],
            {"report": "test"},
            None,
            settle_budget=True,
        )
        assert [Decimal(ledger.status(now=d)["committed_eur"]) for d in (a, b)] == [3, second]
        for _ in range(2):
            ledger.reconcile(cid, Decimal(2 * (3 + second)))
            assert totals() == [6, 2 * second]


def test_summary_checkpoint_replay_uses_original_month(line):
    requested = datetime(2025, 11, 30, 22, 59, tzinfo=UTC)
    with Store(line.state_dir) as store:
        c = CallController(store, line.family, Incoming(SIP_INGRESS))
        c.ledger.reserve(c.cid, Decimal(5), now=requested)
        c.finish()
        response = dict(
            id="test", text="{}", tariff={"eur": "1.250001"}, requested_at=requested.isoformat()
        )
        store.db.execute(
            "INSERT INTO metadata VALUES(?,?)",
            ("summary_checkpoint:" + c.cid, json.dumps(response)),
        )
        assert asyncio.run(SummaryWorker(store, line.family).process_one())
        assert c.ledger.status(now=requested)["committed_eur"] == "1.250001"
        assert c.ledger.status(now=requested.replace(hour=23))["committed_eur"] == "0"


def test_revoking_sip_blocks_pinned_jobs_and_keeps_owner(line):
    f = line.family
    with Store(line.state_dir) as s:
        Enrollment(s, f).import_explicit_destinations()
        setup = BotPoller(s, f, CapturedTelegram(), owner_chat="101")._sip_setup

        def tap(target, text):
            return setup(target, text, {})

        def bind(uid):
            setup("101", "", {"users_shared": {"request_id": 73101, "users": [{"user_id": uid}]}})
            assert "Подключено" in tap(str(uid), "Получать отчёты")[0]

        def call():
            return CallController(s, f, Incoming(SIP_INGRESS))

        def summarize(c):
            c.finish()
            assert asyncio.run(SummaryWorker(s, f).process_one())

        owner = call()
        summarize(owner)
        bind(202)
        queued = call()
        summarize(queued)
        active = call()
        revoke = "Отключить получателя"
        assert revoke in str(tap("101", "/start")[1])
        confirm = tap("101", revoke)[1]["keyboard"][0][0]["text"]
        assert "Подтвердить" in confirm
        setup("101", confirm, {"forward_origin": {}})
        assert "Подключено" in tap("202", "/start")[0]
        confirm = tap("101", revoke)[1]["keyboard"][0][0]["text"]
        tap("202", confirm)
        assert "Подключено" in tap("202", "/start")[0]
        assert "отключён" in tap("101", confirm)[0]
        summarize(active)
        summarize(call())
        bind(303)
        tap("101", confirm)
        summarize(call())
        assert [
            tuple(r) for r in s.db.execute("SELECT chat_id,state FROM outbox ORDER BY rowid")
        ] == [
            ("101", "pending"),
            ("202", "blocked"),
            ("", "blocked"),
            ("101", "pending"),
            ("303", "pending"),
        ]
