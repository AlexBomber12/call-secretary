import asyncio
from pathlib import Path

import pytest
import yaml
from test_telegram import API

from call_secretary.calls import CallController
from call_secretary.config import ConfigError, load_family
from call_secretary.routing import Incoming
from call_secretary.sip_profile import configure_recipient
from call_secretary.storage import Store
from call_secretary.summaries import SummaryWorker
from call_secretary.telegram import DeliveryWorker, Enrollment


def setup(chat=None, *, enabled=True):
    return {
        "profiles": [
            {"id": "member", "owner_name": "Original", "telegram_chat_id": chat, "enabled": enabled}
        ]
    }


def test_reuse_verified_owner_binding():
    data = setup()
    configure_recipient(data, "Test", "123", ("member", 1))
    assert len(data["profiles"]) == 1
    (profile,) = data["profiles"]
    assert profile["id"] == "member" and profile["owner_name"] == "Test"
    assert profile["telegram_chat_id"] == "123"
    assert data["ingress_routes"][0]["profile_id"] == "member"


def test_new_sip_profile_and_repeated_install():
    first = setup()
    configure_recipient(first, "Test", "123", None)
    repeated = setup()
    configure_recipient(repeated, "Test", "123", ("sip_recipient", 1))
    assert first == repeated
    assert first["profiles"][0] == setup()["profiles"][0]


def test_yaml_owner_without_binding():
    data = setup("123")
    configure_recipient(data, "Test", "123", None)
    assert data["ingress_routes"][0]["profile_id"] == "member"


@pytest.mark.parametrize(
    "data,binding",
    [
        (setup(), ("missing", 0)),
        (setup(), ("member", 0)),
        (setup(enabled=False), ("member", 1)),
        (setup("321"), ("member", 1)),
        (setup("123"), ("another", 1)),
        ({"profiles": [{"id": "sip_recipient"}]}, None),
        (setup() | {"ingress_routes": [{"ingress_id": "vodafone-sip"}]}, None),
    ],
)
def test_no_implicit_rebinding(data, binding):
    with pytest.raises(ConfigError):
        configure_recipient(data, "Test", "123", binding)


def test_existing_owner_absent_from_source_receives_sip_report(tmp_path):
    source = yaml.safe_load(Path("config/family.example.yaml").read_text())
    original = list(source["profiles"])
    owner = "123"
    with Store(tmp_path / "state", mode="live") as store:
        store.db.execute("INSERT INTO bindings VALUES(?,?,1)", ("previous_owner", owner))
        binding = store.db.execute(
            "SELECT profile_id, enabled FROM bindings WHERE chat_id=?", (owner,)
        ).fetchone()
        configure_recipient(source, "Synthetic", owner, tuple(binding))
        assert source["profiles"][:-1] == original
        path = tmp_path / "overlay.yaml"
        path.write_text(yaml.safe_dump(source), encoding="utf-8")
        family = load_family(path)
        Enrollment(store, family).import_explicit_destinations()
        call = CallController(store, family, Incoming("vodafone-sip"))
        assert call.profile.id == "previous_owner" and "Synthetic" in call.profile.greeting
        call.finish()
        api = API()
        assert asyncio.run(SummaryWorker(store, family).process_one())
        assert asyncio.run(DeliveryWorker(store, family, api).process_one())
        assert [msg["chat_id"] for msg in api.sent] == [owner]
        assert [tuple(row) for row in store.db.execute("SELECT * FROM bindings")] == [
            ("previous_owner", owner, 1)
        ]
