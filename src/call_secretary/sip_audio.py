"""Asterisk AudioSocket dialplan audio (8 kHz) to Realtime PCM (24 kHz)."""

import asyncio
import audioop
import logging
from typing import Any

from call_secretary.audio import RATE, AudioError


class SipAudio:
    latency_ms = 20

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        close_writer: bool = True,
    ):
        self.reader, self.writer = reader, writer
        self.close_writer = close_writer
        self.input_state: Any = None
        self.output_state: Any = None

    async def read(self) -> bytes:
        while True:
            kind = await self.reader.read(1)
            if not kind:
                return b""
            header = kind + await self.reader.readexactly(2)
            if header != b"\x03\x00\x01":
                break
            await self.reader.readexactly(1)
        size = int.from_bytes(header[1:], "big")
        if header == bytes(3):
            return b""
        if kind == b"\xff":
            logging.getLogger(__name__).warning("AudioSocket peer signalled a transport error")
            raise AudioError("AudioSocket peer reported an error")
        if header[0] != 0x10 or not 2 <= size <= 1920 or size % 2:
            raise AudioError("Invalid telephone audio frame")
        raw = await self.reader.readexactly(size)
        pcm, self.input_state = audioop.ratecv(raw, 2, 1, 8000, RATE, self.input_state)
        return pcm

    async def write(self, pcm: bytes) -> None:
        raw, self.output_state = audioop.ratecv(pcm, 2, 1, RATE, 8000, self.output_state)
        if raw:
            self.writer.write(b"\x10" + len(raw).to_bytes(2, "big") + raw)
            await self.writer.drain()
        await asyncio.sleep(len(pcm) / (RATE * 2))

    async def interrupt(self) -> None:
        self.output_state = None

    async def close(self) -> None:
        if self.close_writer:
            self.writer.close()
            await self.writer.wait_closed()
