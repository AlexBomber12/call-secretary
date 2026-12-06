import asyncio

import pytest

from call_secretary.audio import AudioError
from call_secretary.sip_audio import SipAudio


class Writer:
    def __init__(self):
        self.data = b""

    def close(self):
        pass

    async def wait_closed(self):
        pass

    def write(self, data):
        self.data += data

    async def drain(self):
        pass


def test_sip_audio_duplex():
    async def run():
        reader = asyncio.StreamReader()
        writer = Writer()
        endpoint = SipAudio(reader, writer)
        reader.feed_data(b"\x03\x00\x011\x03\x00\x01#\x10\x01\x40" + bytes(320) + b"\x00\x00\x00")
        assert 950 <= len(await endpoint.read()) <= 960
        await endpoint.write(bytes(960))
        assert writer.data == b"\x10\x01\x40" + bytes(320)
        await endpoint.write(b"")
        await endpoint.interrupt()
        assert await endpoint.read() == b""
        reader.feed_eof()
        assert await endpoint.read() == b""
        await endpoint.close()

    asyncio.run(run())


@pytest.mark.parametrize("data", [b"\x10", b"\x10\xff\xff", b"\xff\x00\x01\x01", b"\x10\x00\x01x"])
def test_sip_audio_rejects_malformed_frames(data):
    async def run():
        r = asyncio.StreamReader()
        r.feed_data(data)
        r.feed_eof()
        with pytest.raises((AudioError, asyncio.IncompleteReadError)):
            await SipAudio(r, Writer()).read()

    asyncio.run(run())
