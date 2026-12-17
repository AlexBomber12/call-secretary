import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from call_secretary import outbound, runtime
from call_secretary.config import IngressRoute
from call_secretary.routing import SIP_INGRESS
from call_secretary.storage import Store
from call_secretary.summaries import SummaryWorker
from call_secretary.telegram import BotPoller, Enrollment, TelegramClient


@pytest.fixture
def line(settings):
    p = replace(settings.family.profiles[0], telegram_chat_id="101")
    f = replace(
        settings.family, profiles=(p,), routes=(IngressRoute(SIP_INGRESS, p.id, None, True),)
    )
    settings.env["OUTBOUND_CONTACTS"] = '{"сервис":"+12025550123"}'
    settings.env["LOCAL_STT_URL"] = "http://local"
    return replace(settings, family=f)


def test_owner_confirmation(line, monkeypatch):
    async def scenario(s):
        api = TelegramClient("123456789:" + "A" * 35)
        api.request = AsyncMock()
        b = BotPoller(s, line.family, api, owner_chat="101", settings=line)
        run = AsyncMock()
        monkeypatch.setattr(outbound, "place", run)

        async def send(t, who="101", **msg):
            await b._private_message(who, t, msg)

        await send("Позвони в сервис узнай цену", "102")
        api.request.assert_not_called()
        await send("обычное сообщение")
        await send("Позвони в сервис узнай цену")
        code = b.orders.pending[0]
        await send("/dial_bad")
        run.assert_not_called()
        await send("/dial_" + code)
        await send("/dial_" + code)
        await b.orders.active
        run.assert_awaited_once()
        api.dictation = AsyncMock(return_value="Узнай сервис цену")
        await send("", voice={"file_id": "x"})
        assert "цену" in b.orders.pending[2]
        await send("/cancel")
        assert not b.orders.pending
        await api.close()

    with Store(line.state_dir, mode="live") as s:
        asyncio.run(scenario(s))


def test_failed_dial_is_private(line, monkeypatch):
    with Store(line.state_dir, mode="live") as s:
        Enrollment(s, line.family).import_explicit_destinations()
        s.db.execute(
            "INSERT INTO sip_report_members VALUES(?,?,?,1)",
            (line.family.profiles[0].id, "101", "202"),
        )
        monkeypatch.setattr(outbound, "dial", AsyncMock(side_effect=TimeoutError))
        with pytest.raises(runtime.VoiceError):
            asyncio.run(outbound.place(line, "+12025550123", "Узнай цену"))
        asyncio.run(SummaryWorker(s, line.family).process_one())
        row = s.db.execute("SELECT * FROM outbox").fetchone()
        assert row["chat_id"] == "101" and "Исходящий" in row["text"]


def test_order_errors(line, monkeypatch):
    async def scenario():
        orders = outbound.Orders(line)

        async def send(t):
            return await orders.handle(t, {}, None)

        assert not await send("/start")
        assert "распознать" in await orders.handle("", {"voice": {}}, None)
        assert "700" in await send("/call " + "а" * 800)
        assert "один" in await send("Позвони сервис +12025550124")
        assert "один" in await send("Позвони неизвестно куда")
        assert "номер" in await send("/to bad")
        assert "неизвестно" in await send("/to +12025550123")
        assert "Повторите" in await send("/to +12025550123")
        assert "один" in await send("/call +123 спроси")
        assert "один" in await send("/call +1202555 0123 спроси")
        assert "Подтвердите" in await send("/call +12025550124 узнай цену")
        monkeypatch.setattr(outbound, "place", AsyncMock(side_effect=RuntimeError))
        api = AsyncMock()
        await orders.handle("/dial_" + orders.pending[0], {"chat": {"id": 101}}, api)
        await send("/call +12025550124 test")
        assert "Уже звоню" in await send("/dial_" + orders.pending[0])
        await orders.active
        assert "Сбой звонка" in api.request.call_args.args[1]["text"]
        line.env["OUTBOUND_CONTACTS"] = "[]"
        assert "OUTBOUND_CONTACTS" in await send("Позвони сервис")

    asyncio.run(scenario())


def test_gateway_protocol(monkeypatch):
    from unittest.mock import MagicMock
    from uuid import UUID

    async def scenario():
        monkeypatch.setattr(asyncio, "start_unix_server", None, raising=False)
        with pytest.raises(RuntimeError):
            await outbound.dial("+12025550123")
        callback = None

        async def listen(fn, path):
            nonlocal callback
            callback = fn
            return AsyncMock()

        control = MagicMock()

        async def drain():
            number, key = control.write.call_args.args[0].decode().split()
            assert number == "+12025550123"
            for data in [b"", bytes(19), b"\x01\x00\x10" + UUID(key).bytes]:
                reader = asyncio.StreamReader()
                reader.feed_data(data)
                reader.feed_eof()
                writer = MagicMock()
                await callback(reader, writer)
                assert writer.close.called == (data in [b"", bytes(19)])

        control.drain = drain
        monkeypatch.setattr(asyncio, "start_unix_server", listen, raising=False)
        monkeypatch.setattr(
            asyncio, "open_unix_connection", AsyncMock(return_value=(None, control)), raising=False
        )
        assert isinstance(await outbound.dial("+12025550123"), outbound.SipAudio)
        control.close.assert_called_once()

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["long", "path", "overflow", "ok"])
def test_dictation(case):
    import httpx

    def respond(request):
        if request.url.path.endswith("getFile"):
            path = "../secret" if case == "path" else "voice/file_42.oga"
            return httpx.Response(200, json={"ok": True, "result": {"file_path": path}})
        if request.method == "GET":
            return httpx.Response(200, content=b"audio" if case == "ok" else bytes(3000001))
        assert request.url.host == "local" and b"audio" in request.content
        return httpx.Response(200, json={"text": "Позвони в сервис"})

    async def scenario():
        client = TelegramClient("fake", transport=httpx.MockTransport(respond))
        try:
            op = client.dictation(
                {"duration": 91 if case == "long" else 10, "file_id": "x"}, "http://local"
            )
            if case == "ok":
                assert await op == "Позвони в сервис"
            else:
                with pytest.raises(ValueError):
                    await op
        finally:
            await client.close()

    asyncio.run(scenario())


def test_summary_includes_goal(line, monkeypatch):
    import json

    import httpx

    from call_secretary.summaries import OpenAISummary, fallback, render

    original = httpx.AsyncClient

    def respond(request):
        assert "исходящий" in json.loads(request.content)["input"][0]["content"]
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw)
    )
    asyncio.run(OpenAISummary("fake").generate({"outbound_task": "цена"}, "ru"))
    report = render(
        dict(route_source="outbound", started=1, status="ended", caller_number="+12025550123"),
        None,
        fallback([{"role": "caller", "text": "dieci euro"}]),
        line.family.timezone,
    )
    assert "сохранён локально" in report


def test_worker_from_voice_to_report(line, monkeypatch):
    import re
    from unittest.mock import MagicMock

    from test_voice import Endpoint

    from call_secretary.telegram import run_workers

    async def scenario(s):
        sent = asyncio.Event()
        confirmation = ""

        async def request(method, payload):
            nonlocal confirmation
            if method == "getWebhookInfo":
                return {}
            if method == "sendMessage":
                assert str(payload["chat_id"]) == "101"
                match = re.search(r"/dial_\w+", payload["text"])
                if match:
                    confirmation = match[0]
                if "Исходящий звонок:" in payload["text"]:
                    sent.set()
                return {}
            assert method == "getUpdates"
            n = payload["offset"]
            if n > 1:
                await asyncio.Event().wait()
            message = {"chat": {"type": "private", "id": 101}, "from": {"id": 101}}
            message.update({"text": confirmation} if n else {"voice": {"file_id": "x"}})
            return [{"update_id": n, "message": message}]

        api = AsyncMock()
        api.request = request
        api.dictation.return_value = "Позвони в сервис узнай цену"
        dial = AsyncMock(return_value=Endpoint())
        monkeypatch.setattr(outbound, "dial", dial)
        monkeypatch.setattr(runtime, "connect_api", MagicMock())

        async def converse(session):
            assert "узнай цену" in session.prompt
            assert [t["name"] for t in session.tools] == ["finish_call"]
            await session.hooks.text("answer", "caller", "dieci euro", False, 1)

        monkeypatch.setattr(runtime.Realtime, "run", converse)
        worker = asyncio.create_task(
            run_workers(
                s, line.family, api, SummaryWorker(s, line.family), owner_chat="101", settings=line
            )
        )
        try:
            await asyncio.wait_for(sent.wait(), 4)
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        dial.assert_awaited_once_with("+12025550123")
        assert s.db.execute("SELECT status FROM calls").fetchone()[0] == "ended"

    with Store(line.state_dir, mode="live") as s:
        asyncio.run(scenario(s))
