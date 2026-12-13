import asyncio
from dataclasses import replace

from call_secretary import forwarding
from call_secretary.config import IngressRoute
from call_secretary.routing import SIP_INGRESS
from call_secretary.storage import Store
from call_secretary.telegram import BotPoller, Enrollment


def test_private_copy_buttons_and_manual_checklist(tmp_path, family):
    profile = replace(family.profiles[0], telegram_chat_id="101")
    f = replace(
        family, profiles=(profile,), routes=(IngressRoute(SIP_INGRESS, profile.id, None, True),)
    )
    sent = []

    class Bot:
        async def request(self, method, payload):
            assert method == "sendMessage"
            sent.append(payload)

    async def scenario():
        with Store(tmp_path / "state") as store:
            Enrollment(store, f).import_explicit_destinations()
            store.db.execute(
                "INSERT INTO sip_report_members VALUES(?,?,?,1)", (profile.id, "101", "202")
            )
            bot = BotPoller(store, f, Bot(), owner_chat="101")

            async def visit(text, who="202"):
                await bot._private_message(who, text, {})
                return sent[-1]

            path = store.path.parent / "sip-forward-to"
            line = "+390000000000"
            path.write_text(line)
            assert "inline_keyboard" not in (await visit("Если занято", "303"))["reply_markup"]
            for mode, (code, _) in forwarding.MODES.items():
                buttons = (await visit(mode))["reply_markup"]["inline_keyboard"]
                codes = [r[0]["copy_text"]["text"] for r in buttons]
                assert codes[:3] == [f"*#{code}#", f"*{code}*{line}#", f"##{code}#"]
                assert codes[3:] == (["#43#", "*43#"] if code == "67" else [])

            async def mark(mode, index):
                await visit(mode)
                label = sent[-2]["reply_markup"]["keyboard"][index][0]["text"]
                return (await visit(label))["text"]

            count = len(sent)
            await bot._private_message("202", "", {"photo": [{"file_id": "ignored"}]})
            assert len(sent) == count
            assert "✅" not in (await visit(forwarding.VODAFONE))["text"]
            assert "✅" in await mark("Если занято", 0)
            assert "✅" not in (await visit(forwarding.VODAFONE, "101"))["text"]
            assert (await mark("Если вне сети", 0)).count("✅") == 2
            assert (await mark("Если занято", 1)).count("✅") == 1
            path.write_text("+390000000001")
            assert "✅" not in (await visit(forwarding.VODAFONE))["text"]

    asyncio.run(scenario())
