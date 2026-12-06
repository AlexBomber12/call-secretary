"""Accept one call at a time from the dedicated SIP gateway's private Unix socket."""

import asyncio
import logging
from contextlib import suppress
from pathlib import Path

from call_secretary.audio import AudioEndpoint
from call_secretary.config import ConfigError, Settings
from call_secretary.routing import Incoming, Router
from call_secretary.runtime import run_audio_call
from call_secretary.sip_audio import SipAudio

MEDIA_SOCKET = Path("/run/call-secretary-media/agent.sock")


async def run_sip(settings: Settings) -> None:
    settings.validate_live()
    incoming = Incoming("vodafone-sip")
    profile = Router(settings.family).incoming(incoming).profile
    if profile is None or not profile.telegram_chat_id:
        raise ConfigError("Configure a verified dedicated SIP route and a private report chat")

    busy = asyncio.Lock()

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if busy.locked():
                return
            async with busy:
                async with asyncio.timeout(3):
                    if await reader.readexactly(3) != b"\x01\x00\x10":
                        return
                    await reader.readexactly(16)

                async def open_audio() -> AudioEndpoint:
                    return SipAudio(reader, writer)

                await run_audio_call(settings, None, incoming, open_audio)
        except Exception as exc:
            logging.getLogger(__name__).warning("SIP session ended (%s)", type(exc).__name__)
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    start_unix_server = getattr(asyncio, "start_unix_server", None)
    if start_unix_server is None:
        raise ConfigError("SIP service requires a Unix socket on Linux")
    async with await start_unix_server(accept, path=MEDIA_SOCKET) as server:
        await server.serve_forever()
