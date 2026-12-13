import asyncio
import json
import subprocess
from dataclasses import replace

import httpx
import pytest

from call_secretary import forwarding as guide
from call_secretary.config import IngressRoute
from call_secretary.routing import SIP_INGRESS
from call_secretary.storage import Store
from call_secretary.telegram import BotPoller, Enrollment, TelegramClient, TelegramError

LINE = "+390000000000"
MODE = "Если не отвечаю"


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "Voice Call Forwarding When Unanswered\nForwards to +39 000 000 0000\nEnabled\n"
            "Data Call Forwarding When Unanswered Disabled",
            "on",
        ),
        ("Переадресация вызовов Голосовая связь При отсутствии ответа Включено на " + LINE, "on"),
        ("Inoltro chiamate voce se non rispondi Disattivato", "off"),
        ("Inoltro chiamate voce se non rispondi Attivato " + LINE, "on"),
        ("Deviazione chiamate vocali se non rispondi Attivata " + LINE, "on"),
        ("Inoltro chiamate voce se non rispondi Non attivato " + LINE, None),
        ("Voice Call Forwarding When Unanswered Disabled", "off"),
        ("Voice Call Forwarding When Unanswered Enabled", None),
        ("Voice Call Forwarding When Unanswered Enabled +390000000001", "other"),
        ("Voice Call Forwarding When Busy Enabled " + LINE, None),
        ("Voice Call Forwarding When Unanswered Disabled Enabled " + LINE, None),
        ("Voice Call Forwarding When Unanswered Disabled " + LINE, None),
        ("Voice Call Forwarding When Unanswered Enabled " + LINE + " +390000000001", None),
        ("Voice Call Forwarding When Unanswered Failed Enabled " + LINE, None),
        ("Data Call Forwarding When Unanswered Enabled " + LINE, None),
        ("", None),
    ],
)
def test_read_voice_status(text, expected):
    assert guide.recognize(text, MODE, LINE) == expected


def test_copy_and_photo_flow(tmp_path, family, monkeypatch):
    profile = replace(family.profiles[0], telegram_chat_id="101")
    f = replace(
        family, profiles=(profile,), routes=(IngressRoute(SIP_INGRESS, profile.id, None, True),)
    )
    sent = []
    downloads = []
    photo = {"photo": [{"file_id": "sample"}]}

    def handler(req):
        if req.method == "GET":
            downloads.append(1)
            return httpx.Response(200, content=b"\xff\xd8\xffsynthetic-image")
        payload = json.loads(req.content)
        if req.url.path.endswith("getFile"):
            if payload["file_id"] == "bad":
                return httpx.Response(400, json={"ok": False})
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "photos/file_1.jpg"}}
            )
        sent.append(payload)
        return httpx.Response(200, json={"ok": True, "result": {}})

    async def scenario():
        client = TelegramClient("synthetic", transport=httpx.MockTransport(handler))
        with Store(tmp_path / "state") as store:
            Enrollment(store, f).import_explicit_destinations()
            store.db.execute(
                "INSERT INTO sip_report_members VALUES(?,?,?,1)", (profile.id, "101", "202")
            )
            bot = BotPoller(store, f, client, owner_chat="101")

            async def visit(text="", msg=None, who="202"):
                await bot._private_message(who, text, msg or {})
                return sent[-1]

            path = store.path.parent / "sip-forward-to"
            path.write_text(LINE)
            assert "inline_keyboard" not in (await visit(MODE, who="303"))["reply_markup"]
            await visit(msg=photo, who="303")
            buttons = (await visit(MODE))["reply_markup"]["inline_keyboard"]
            assert [r[0]["copy_text"]["text"] for r in buttons] == [
                "*#61#",
                f"*61*{LINE}#",
                "##61#",
            ]
            assert len(guide.copy_buttons("Если занято", LINE)["inline_keyboard"]) == 5
            await visit(msg={"photo": []})
            assert "свежий" in (await visit(msg={**photo, "forward_origin": {}}))["text"]
            assert "получить" in (await visit(msg={"photo": [{"file_id": "bad"}]}))["text"]
            path.write_text("+390000000001")
            await visit(msg=photo)
            assert not downloads
            path.write_text(LINE)

            def fail(*args, **kw):
                raise subprocess.TimeoutExpired("ocr", 14)

            monkeypatch.setattr(guide.subprocess, "run", fail)
            assert "Не удалось проверить" in (await visit(msg=photo))["text"]

            def read(*args, **kw):
                assert kw["input"] == b"\xff\xd8\xffsynthetic-image"
                return subprocess.CompletedProcess(
                    [], 0, stdout=("Voice Call Forwarding When Unanswered Enabled " + LINE).encode()
                )

            monkeypatch.setattr(guide.subprocess, "run", read)
            assert "✅" in (await visit(msg=photo))["text"]
            assert "✅" in (await visit(guide.VODAFONE))["text"]
            assert "✅" not in (await visit(guide.VODAFONE, who="101"))["text"]
            assert "вручную" in (await visit("Отключено · " + MODE))["text"]
            await visit(MODE)

            def revoke(data):
                path.write_text("+390000000002")
                return "Voice Call Forwarding When Unanswered Enabled " + LINE

            monkeypatch.setattr(guide, "read_image", revoke)
            count = len(sent)
            await visit(msg=photo)
            assert len(sent) == count
        await client.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["path", "oversize", "http", "timeout"])
def test_failed_photo_download(case):
    def handler(req):
        if req.method == "POST":
            path = "../outside" if case == "path" else "photos/file_2.jpg"
            return httpx.Response(200, json={"ok": True, "result": {"file_path": path}})
        if case == "timeout":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(404 if case == "http" else 200, content=b"x" * 4000001)

    async def scenario():
        client = TelegramClient("synthetic", transport=httpx.MockTransport(handler))
        with pytest.raises(TelegramError):
            await client.photo("photo-id")
        await client.close()

    asyncio.run(scenario())


def test_reject_text_as_photo():
    assert guide.read_image(b"invalid image") == ""


@pytest.mark.parametrize(
    "mode,condition",
    [
        ("Все звонки", "All Calls"),
        ("Если занято", "When Busy"),
        ("Если вне сети", "When Unreachable"),
    ],
)
def test_separate_conditions(mode, condition):
    assert (
        guide.recognize("Voice Call Forwarding " + condition + " Enabled " + LINE, mode, LINE)
        == "on"
    )
