import pytest

from call_secretary.config import ConfigError
from call_secretary.sip_profile import configure_recipient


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
        (setup(), ("missing", 1)),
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
