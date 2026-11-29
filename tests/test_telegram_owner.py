import asyncio
from dataclasses import replace

from test_telegram import API

from call_secretary.config import ConfigError
from call_secretary.storage import Store
from call_secretary.telegram import BotPoller, Enrollment, TelegramError


class FamilyAPI(API):
    async def request(self, method, payload):
        if method == "getMe":
            return {"username": "SyntheticBot"}
        return await super().request(method, payload)


def message(uid, chat, text, *, kind="private", sender=None):
    return {
        "update_id": uid,
        "message": {
            "chat": {"id": chat, "type": kind},
            "from": {"id": chat if sender is None else sender},
            "text": text,
        },
    }


def test_owner_invites_and_approves_family_member_entirely_in_bot(tmp_path, family):
    async def scenario():
        with Store(tmp_path / "state") as store:
            api = FamilyAPI()
            poller = BotPoller(store, family, api, owner_chat="101")
            api.updates = [
                message(1, 111, "/profiles"),
                message(2, 111, "/invite member_a"),
                message(3, -50, "/invite member_a", kind="group", sender=101),
                message(4, 101, "/invite member_a", sender=102),
                message(5, 101, "/profiles"),
                message(6, 101, "/invite member_a"),
            ]
            await poller.poll_once()
            assert len(api.sent) == 2 and {row["chat_id"] for row in api.sent} == {"101"}
            assert "member_a" in api.sent[0]["text"]
            token = api.sent[1]["text"].split("?start=")[1].split()[0]
            api.updates = [message(7, 102, "/start " + token)]
            await poller.poll_once()
            reply = api.sent[-1]
            assert reply["chat_id"] == "102"
            code = reply["text"].split("/approve ")[1].split()[0]
            assert store.db.execute("SELECT COUNT(*) FROM bindings").fetchone()[0] == 0
            api.updates = [message(8, 115, "/approve " + code)]
            await poller.poll_once()
            assert store.db.execute("SELECT COUNT(*) FROM bindings").fetchone()[0] == 0
            api.updates = [message(9, 101, "/approve " + code)]
            await poller.poll_once()
            assert [row["chat_id"] for row in api.sent[-2:]] == ["101", "102"]
            assert tuple(
                store.db.execute("SELECT profile_id,chat_id FROM bindings").fetchone()
            ) == (
                "member_a",
                "102",
            )
            api.updates = [message(10, 101, "/approve " + code), message(11, 102, "/start")]
            await poller.poll_once()
            assert "уже подключён" in api.sent[-1]["text"]
            assert store.db.execute("SELECT COUNT(*) FROM bindings").fetchone()[0] == 1

    asyncio.run(scenario())


def test_pairing_preserves_invitation_and_destination_boundaries(tmp_path, family):
    with Store(tmp_path / "state") as store:
        enroll = Enrollment(store, family)
        expired = enroll.invite("member_a", ttl_seconds=60, now=10, require_approval=True)
        assert enroll.request_approval(expired, "102", now=71) is None
        legacy = enroll.invite("member_a", now=100)
        first = enroll.invite("member_a", now=100, require_approval=True)
        assert not enroll.claim(legacy, "102", now=101)
        assert not enroll.claim(first, "102", now=101)
        assert enroll.request_approval(first, "", now=101) is None
        assert enroll.request_approval("bogus", "102", now=101) is None
        assert enroll.approve("bogus", now=101) is None
        code = enroll.request_approval(first, "102", now=101)
        assert code
        assert code not in repr(
            [tuple(row) for row in store.db.execute("SELECT * FROM telegram_enrollment_requests")]
        )
        assert enroll.request_approval(first, "103", now=101) is None
        other = enroll.invite("member_b", now=100, require_approval=True)
        assert enroll.request_approval(other, "102", now=101) is None
        renewed = enroll.request_approval(first, "102", now=102)
        assert renewed and renewed != code and enroll.approve(code, now=103) is None
        fresh = enroll.invite("member_a", now=103, require_approval=True)
        assert enroll.approve(renewed, now=104) is None
        active = enroll.request_approval(fresh, "102", now=104)
        assert active
        assert enroll.approve(active, now=105) == "102"
        assert enroll.approve(active, now=106) is None
        assert enroll.request_approval(other, "102", now=106) is None


def test_owner_invitation_cannot_be_used_when_owner_mode_is_disabled(tmp_path, family):
    async def scenario():
        path = tmp_path / "state"
        with Store(path) as store:
            token = Enrollment(store, family).invite("member_a", require_approval=True)
        with Store(path) as store:
            api = FamilyAPI()
            api.updates = [message(1, 102, "/start " + token)]
            await BotPoller(store, family, api).poll_once()
            assert not store.db.execute("SELECT 1 FROM bindings").fetchone()
            api.updates = [message(2, 102, "/start " + token)]
            await BotPoller(store, family, api, owner_chat="101").poll_once()
            assert "/approve " in api.sent[-1]["text"]
            assert not store.db.execute("SELECT 1 FROM bindings").fetchone()

    asyncio.run(scenario())


def test_deleted_and_explicit_profiles_cannot_be_approved(tmp_path, family):
    with Store(tmp_path / "state") as store:
        enroll = Enrollment(store, family)
        first = enroll.invite("member_a", require_approval=True, now=1)
        code = enroll.request_approval(first, "102", now=2)
        assert code
        deleted = replace(family, profiles=family.profiles[1:])
        assert Enrollment(store, deleted).approve(code, now=3) is None
        assert enroll.approve(code, now=3) is None
        second = enroll.invite("member_a", require_approval=True, now=4)
        explicit = replace(
            family,
            profiles=(replace(family.profiles[0], telegram_chat_id="127"), *family.profiles[1:]),
        )
        assert Enrollment(store, explicit).request_approval(second, "102", now=5) is None
        assert store.db.execute("SELECT COUNT(*) FROM bindings").fetchone()[0] == 0


def test_owner_mode_rejects_bad_or_unavailable_requests(tmp_path, family):
    class NoUsername(FamilyAPI):
        async def request(self, method, payload):
            if method == "getMe":
                raise TelegramError()
            return await super().request(method, payload)

    async def scenario():
        with Store(tmp_path / "state") as store:
            api = NoUsername()
            poller = BotPoller(store, family, api, owner_chat="101")
            api.updates = [
                message(1, 102, "/start"),
                message(2, 102, "/start " + "x" * 20),
                message(3, 101, "/invite"),
                message(4, 101, "/invite member_a"),
                message(5, 101, "/approve"),
                message(6, 101, "/ignored"),
                message(7, 101, " "),
            ]
            await poller.poll_once()
            assert len(api.sent) == 5
            assert "личную ссылку" in api.sent[0]["text"]
            assert "ссылка" in api.sent[1]["text"].lower()
            assert "invite" in api.sent[2]["text"]
            assert "Telegram" in api.sent[3]["text"]
            assert "approve" in api.sent[4]["text"]
            assert store.db.execute("SELECT COUNT(*) FROM invitations").fetchone()[0] == 0
            assert store.db.execute("SELECT COUNT(*) FROM bindings").fetchone()[0] == 0
            try:
                BotPoller(store, family, api, owner_chat="-1001")
            except ConfigError:
                pass
            else:
                raise AssertionError("A group cannot approve family accounts")

    asyncio.run(scenario())


def test_owner_gets_setup_help_and_no_invite_for_an_unknown_profile(tmp_path, family):
    class BrokenBot(FamilyAPI):
        async def request(self, method, payload):
            if method == "getMe":
                return None
            return await super().request(method, payload)

    async def scenario():
        with Store(tmp_path / "state") as store:
            api = BrokenBot()
            api.updates = [message(1, 101, "/start"), message(2, 101, "/invite member_a")]
            await BotPoller(store, family, api, owner_chat="101").poll_once()
            assert "/profiles" in api.sent[0]["text"]
            assert "не подтвердил имя бота" in api.sent[1]["text"]
            api = FamilyAPI()
            api.updates = [message(3, 101, "/invite unknown")]
            await BotPoller(store, family, api, owner_chat="101").poll_once()
            assert "Выбери свободный профиль" in api.sent[0]["text"]
            assert not store.db.execute("SELECT 1 FROM telegram_enrollment_requests").fetchone()

    asyncio.run(scenario())
