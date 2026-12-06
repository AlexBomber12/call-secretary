import asyncio
from dataclasses import replace

from call_secretary.calls import CallController
from call_secretary.config import IngressRoute
from call_secretary.routing import SIP_INGRESS, Incoming
from call_secretary.storage import Store
from call_secretary.summaries import SummaryWorker
from call_secretary.telegram import BotPoller, DeliveryWorker, Enrollment


def test_forwarding_walkthrough(tmp_path, family):
    p = replace(family.profiles[0], telegram_chat_id="101")
    f = replace(family, profiles=(p,), routes=(IngressRoute(SIP_INGRESS, p.id, None, True),))
    with Store(tmp_path / "state") as store:
        Enrollment(store, f).import_explicit_destinations()
        setup = BotPoller(store, f, API(), owner_chat="101")._sip_setup

        def tap(action, who="101"):
            result = setup(who, action, {})
            return result[0], [b["text"] for r in result[1].get("keyboard", []) for b in r]

        assert "Настроить переадресацию" in tap("/start")[1]
        assert "Vodafone Italia" in tap("Настроить переадресацию")[1]
        assert "Если не отвечаю" in tap("Vodafone Italia")[1]
        line = "+390000000000"
        path = store.path.parent / "sip-forward-to"
        for value in (None, "invalid"):
            if value:
                path.write_text(value)
            assert "номер линии" in tap("Если не отвечаю")[0]
        path.write_text(line)
        store.db.execute("INSERT INTO sip_report_members VALUES(?,?,?,1)", (p.id, "101", "202"))
        for label, code in [
            ("Если не отвечаю", "61"),
            ("Если занято", "67"),
            ("Если вне сети", "62"),
            ("Все звонки", "21"),
        ]:
            message, buttons = tap(label, "202")
            for command in [f"*{code}*{line}#", f"*#{code}#", f"##{code}#"]:
                assert command in message
            assert "Проверить звонком" in buttons
            assert ("#43#" in message and "*43#" in message) == (code == "67")
            assert line not in tap(label, "303")[0]
        assert "другого телефона" in tap("Проверить звонком", "202")[0]
        assert line in tap("Другой оператор", "202")[0]
        assert "Настроить переадресацию" in tap("/start", "202")[1]


class API:
    def __init__(self):
        self.updates = []
        self.sent = []

    async def request(self, method, payload):
        if method == "getUpdates":
            updates, self.updates = self.updates, []
            return updates
        assert method == "sendMessage"
        self.sent.append(payload)


def test_bot_name_only_enrollment_and_delayed_delivery(tmp_path, family):
    p = replace(family.profiles[0], telegram_chat_id="101")
    f = replace(family, profiles=(p,), routes=(IngressRoute(SIP_INGRESS, p.id, None, True),))
    api = API()

    async def scenario():
        with Store(tmp_path / "state") as store:
            Enrollment(store, f).import_explicit_destinations()
            bot = BotPoller(store, f, api, owner_chat="101")
            seq = 0

            async def visit(sender, **data):
                nonlocal seq
                seq += 1
                api.updates.append(
                    {
                        "update_id": seq,
                        "message": {
                            "from": {"id": sender},
                            "chat": {"id": sender, "type": "private"},
                            **data,
                        },
                    }
                )
                await bot.poll_once()

            await visit(101, text="/start")
            button = api.sent[-1]["reply_markup"]["keyboard"][0][0]
            req = button["request_users"]["request_id"]
            user = {"request_id": req, "users": [{"user_id": 202}]}
            await visit(303, users_shared=user)
            await visit(101, users_shared=user)
            await visit(303, text="Получать отчёты")
            early = CallController(store, f, Incoming(SIP_INGRESS))
            await visit(202, text="/start")
            assert api.sent[-1]["reply_markup"]["keyboard"][0][0]["text"] == "Получать отчёты"
            await visit(202, text="Получать отчёты")
            assert "Подключено" in api.sent[-1]["text"]
            early.finish()
            late = CallController(store, f, Incoming(SIP_INGRESS))
            late.finish()
            await visit(101, users_shared={"request_id": req, "users": [{"user_id": 303}]})
            await visit(202, text="/start")
            assert "подключ" in api.sent[-1]["text"].lower()

        with Store(tmp_path / "state") as store:
            Enrollment(store, f).import_explicit_destinations()
            for cid, target in [(early.cid, "101"), (late.cid, "202")]:
                assert await SummaryWorker(store, f).process_one()
                assert await DeliveryWorker(store, f, api).process_one()
                assert api.sent[-1]["chat_id"] == target
                assert (
                    store.db.execute(
                        "SELECT chat_id FROM outbox WHERE call_id=?", (cid,)
                    ).fetchone()[0]
                    == target
                )

    asyncio.run(scenario())


def test_recipient_checks_and_reselection(tmp_path, family):
    p = replace(family.profiles[0], telegram_chat_id="101")
    f = replace(family, profiles=(p,), routes=(IngressRoute(SIP_INGRESS, p.id, None, True),))
    with Store(tmp_path / "state") as store:
        setup = BotPoller(store, f, API(), owner_chat="101")._sip_setup
        assert setup("101", "/profiles", {}) is None
        assert "недоступно" in setup("101", "/start", {})[0]
        Enrollment(store, f).import_explicit_destinations()
        request = setup("101", "/start", {})[1]["keyboard"][0][0]["request_users"]["request_id"]

        def select(who, **extra):
            return setup(
                "101",
                "",
                {"users_shared": {"request_id": request, "users": [{"user_id": who}]}, **extra},
            )[0]

        assert "один аккаунт" in select(202, forward_origin={})
        assert "один аккаунт" in select(202, forward_date=1)
        for invalid in [None, {}, {"users": []}, {"users": [None]}, {"users": [{}]}]:
            assert "один аккаунт" in select(202, users_shared=invalid)
        for invalid in [True, -1, 101]:
            assert "другой личный" in select(invalid)
        assert "выбран" in select(202)
        assert "выбран" in select(303)
        assert "владельца" in setup("202", "Получать отчёты", {})[0]
        store.db.execute("INSERT INTO bindings VALUES('other','303',1)")
        assert "другому профилю" in setup("303", "Получать отчёты", {})[0]
        store.db.execute("UPDATE sip_report_members SET owner_chat='999'")
        assert "недоступно" in setup("303", "/start", {})[0]
