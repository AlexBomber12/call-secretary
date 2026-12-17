from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from call_secretary.audio import AudioEndpoint, FatalAudioError
from call_secretary.budget import CallDurationLimit, Deadline, RateCard
from call_secretary.config import ConfigError, Settings
from call_secretary.isolated_audio import IsolatedAudio
from call_secretary.locking import InstanceLock
from call_secretary.routing import SIP_INGRESS, Incoming
from call_secretary.storage import Store
from call_secretary.voice import Realtime, VoiceError, connect_api


async def run_microphone(settings: Settings, profile_id: str | None) -> str:
    return await run_audio_call(settings, profile_id, Incoming("microphone"), IsolatedAudio.open)


async def run_audio_call(
    settings: Settings,
    profile_id: str | None,
    incoming: Incoming,
    open_audio: Callable[[], Awaitable[AudioEndpoint]],
) -> str:
    from call_secretary.calls import CallController

    if not any(p.enabled for p in settings.family.profiles):
        raise ConfigError("Enable a profile before microphone testing")
    sip_line = incoming.ingress_id == SIP_INGRESS
    if not sip_line:
        settings.validate_live()
    with (
        Store(settings.state_dir, mode="live") as store,
        InstanceLock(store.path.parent / "runtime.lock"),
    ):
        store.recover_calls(ingress_id=SIP_INGRESS if sip_line else None)
        if sip_line:
            try:
                settings.validate_live()
            except ConfigError:
                # The gateway already answered. Pin the destination even for a local refusal.
                CallController(store, settings.family, incoming).finish("voice_unavailable")
                raise
        rates = RateCard.load(settings.env)
        controller = CallController(
            store,
            settings.family,
            incoming,
            rates=rates,
            paid=True,
            operator_profile=profile_id,
        )
        cid = controller.cid
        deadline = Deadline(settings.family.max_duration_seconds, started=controller.started)
        endpoint: AudioEndpoint | None = None
        voice: Realtime | None = None
        closer: asyncio.Task[None] | None = None
        monitor: asyncio.Task[None] | None = None
        status = "interrupted"
        fatal_error: FatalAudioError | None = None
        try:
            endpoint = await open_audio()
            async with connect_api(settings.env["OPENAI_API_KEY"], rates.model) as socket:
                session = Realtime(
                    socket,
                    endpoint,
                    controller,
                    rates,
                    controller.prompt or controller.router.instructions(controller.profile),
                    controller.router.tools(controller.profile),
                    settings.env["REALTIME_VOICE"],
                )
                voice = session

                async def closing() -> None:
                    await asyncio.sleep(max(0, deadline.remaining() - 10))
                    await session.close_soon()

                closer = asyncio.create_task(closing())
                monitor = asyncio.create_task(controller.monitor(session))
                await deadline.run(session.run())
                status = "ended" if session.transcript_complete else "ended_text_incomplete"
        except CallDurationLimit:
            status = "duration_limit"
        except FatalAudioError as exc:
            status = "audio_error"
            fatal_error = exc
        except Exception:
            status = "provider_or_audio_error"
        finally:
            if closer:
                closer.cancel()
                await asyncio.gather(closer, return_exceptions=True)
            if monitor:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
            if endpoint:
                try:
                    await asyncio.wait_for(endpoint.close(), timeout=2)
                except FatalAudioError as exc:
                    status = "audio_error"
                    fatal_error = exc
                except Exception:
                    status = "audio_error"
            complete = False
            try:
                complete = controller.account_voice(voice)
            finally:
                controller.finish(status, usage_complete=complete)
                if fatal_error:
                    raise fatal_error
        if status not in {"ended", "ended_text_incomplete", "duration_limit"}:
            raise VoiceError("Voice prototype interrupted; pending state retained")
        return cid
