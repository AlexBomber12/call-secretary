import asyncio
from dataclasses import replace

import pytest

from call_secretary import cli, sip
from call_secretary.config import ConfigError, IngressRoute
from call_secretary.sip_audio import SipAudio


@pytest.mark.parametrize("hung_up", [False, True])
def test_sip_plays_local_prompt_after_paid_session_failure(
    settings, tmp_path, monkeypatch, hung_up
):
    profile = replace(settings.family.profiles[0], telegram_chat_id="123")
    family = replace(
        settings.family,
        profiles=(profile,),
        routes=(IngressRoute("vodafone-sip", profile.id, None, True),),
    )
    phrase = tmp_path / "prompt"
    phrase.write_bytes(bytes(960))
    monkeypatch.setattr(sip, "SERVICE_PROMPT", phrase)

    class Writer:
        data = b""

        def write(self, data):
            self.data += data

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    writer = Writer()

    class Server:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def serve_forever(self):
            pass

    async def serve(handler, *, path):
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x01\x00\x10" + bytes(16))
        if hung_up:
            reader.feed_eof()
        await handler(reader, writer)
        return Server()

    async def fail(s, selected, incoming, open_audio):
        await (await open_audio()).close()
        raise ConfigError("unavailable")

    monkeypatch.setattr(asyncio, "start_unix_server", serve, raising=False)
    monkeypatch.setattr(sip, "run_audio_call", fail)
    asyncio.run(sip.run_sip(replace(settings, family=family)))
    assert writer.data == (b"" if hung_up else b"\x10\x01\x40" + bytes(320))


def test_sip_needs_verified_private_route(settings):
    with pytest.raises(ConfigError, match="dedicated SIP route"):
        asyncio.run(sip.run_sip(settings))


@pytest.mark.parametrize(
    ("wire_number", "expected"),
    [
        ("+12025550123", "+12025550123"),
        ("2025550123", "2025550123"),
        ("02025550123", "02025550123"),
        ("anonymous", None),
        ("+02025550123", None),
    ],
)
def test_sip_cli_only_serves_valid_calls(settings, monkeypatch, wire_number, expected):
    profile = replace(settings.family.profiles[0], telegram_chat_id="123")
    family = replace(
        settings.family,
        profiles=(profile,),
        routes=(IngressRoute("vodafone-sip", profile.id, None, True),),
    )
    settings = replace(settings, family=family)
    accepted = []

    class Writer:
        def close(self):
            self.closed = True

        async def wait_closed(self):
            assert self.closed

    async def serve(handler, *, path):
        async def feed(data):
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            writer = Writer()
            await handler(reader, writer)
            assert writer.closed

        started, end = asyncio.Event(), asyncio.Event()

        async def handle(s, selected, incoming, open_audio):
            assert selected is None and s is settings and incoming.ingress_id == "vodafone-sip"
            assert isinstance(await open_audio(), SipAudio)
            accepted.append(incoming.caller_number)
            started.set()
            await end.wait()

        class Server:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def serve_forever(self):
                await feed(b"bad")
                await feed(b"")
                packet = b"\x01\x00\x10" + bytes(16)
                await feed(b"agi_network: yes\nagi_network_script: bad\n\n")
                prefix = b"agi_network: yes\nagi_network_script: "
                key = b"00000000-0000-0000-0000-000000000000"
                await feed(
                    prefix + key + b"/" + wire_number.encode() + b"\nagi_callerid: ignored\n\n"
                )
                first = asyncio.create_task(feed(packet))
                await started.wait()
                await feed(packet)
                end.set()
                await first
                await feed(packet)

        monkeypatch.setattr(sip, "run_audio_call", handle)
        return Server()

    monkeypatch.setattr(asyncio, "start_unix_server", serve, raising=False)
    monkeypatch.setattr(cli.Settings, "load", lambda *a: settings)
    assert cli.main(["sip-run"]) == 0
    assert accepted == [expected, None]
    monkeypatch.delattr(asyncio, "start_unix_server")
    with pytest.raises(ConfigError, match="Linux"):
        asyncio.run(sip.run_sip(settings))
