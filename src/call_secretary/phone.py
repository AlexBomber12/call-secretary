"""Hardware-gated phone service; injectable transports permit complete offline journeys."""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from call_secretary import health
from call_secretary.audio import FRAME_BYTES, AudioEndpoint, FatalAudioError
from call_secretary.budget import BudgetError, RateCard
from call_secretary.calls import CallController
from call_secretary.config import ConfigError, Settings
from call_secretary.fallback_audio import local_phrase
from call_secretary.isolated_audio import AudioSpec, IsolatedAudio
from call_secretary.locking import InstanceLock
from call_secretary.modem import ModemError, at_query, open_serial
from call_secretary.qmi import QmiVoice
from call_secretary.routing import Router
from call_secretary.serial_pcm import SerialPcm, VoicePorts, open_pcm_audio
from call_secretary.sim7600 import ATChannel, CallControl, ObservedCall, SerialPort, VoiceCalls
from call_secretary.storage import Store
from call_secretary.summaries import destination
from call_secretary.voice import Realtime, VoiceError, connect_api

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PhoneOptions:
    device: str
    ingress: str
    audio: AudioSpec
    pcm: VoicePorts | None = None
    qmi: bool = False

    @classmethod
    def load(cls, settings: Settings) -> PhoneOptions:
        env = settings.env
        if env.get("PHONE_H1_CONFIRMED") != "true":
            raise ConfigError("Phone service requires recorded H1 hardware acceptance")
        device = env.get("MODEM_CONTROL_DEVICE", "").strip()
        audio = env.get("MODEM_AUDIO_DEVICE", "").strip()
        ingress = env.get("PHONE_INGRESS_ID", "").strip()
        pcm = env.get("MODEM_PCM_DEVICE", "").strip()
        transport = env.get("MODEM_VOICE_TRANSPORT", "").strip() or "at"
        if transport not in {"at", "qmi"} or (transport == "qmi" and not pcm):
            raise ConfigError("Select at or qmi voice transport; qmi requires USB PCM")
        if not device or not ingress or not (audio or pcm):
            raise ConfigError("Set explicit accepted modem, audio path or name, and ingress")
        try:
            rate = int(env.get("MODEM_AUDIO_RATE", ""))
        except ValueError:
            raise ConfigError("Set the H1 verified mono PCM16 sample rate") from None
        if rate not in {8000, 16000, 24000, 48000}:
            raise ConfigError("Unsupported phone audio sample rate")
        if pcm and rate != 8000:
            raise ConfigError("SIM7600 Serial PCM requires an accepted 8 kHz configuration")
        return cls(
            device,
            ingress,
            AudioSpec(
                env.get("MODEM_AUDIO_INPUT") or audio, env.get("MODEM_AUDIO_OUTPUT") or audio, rate
            ),
            VoicePorts(device, pcm) if pcm else None,
            transport == "qmi",
        )


def open_control(device: str) -> CallControl:
    return initialize_control(open_serial(device))


def initialize_control(port: SerialPort, *, voice: VoiceCalls | None = None) -> CallControl:
    channel = ATChannel(port)
    try:
        if not any("SIM7600" in line for line in at_query(port, "AT+CGMM")):
            raise ModemError("Selected device is not a SIM7600; no call commands sent")
        return CallControl(channel) if voice is None else CallControl(channel, voice=voice)
    except OSError:
        with suppress(ModemError):
            channel.close()
        raise ModemError("Modem disconnected during model probe") from None
    except BaseException:
        channel.close()
        raise


def open_pcm_control(ports: VoicePorts) -> CallControl:
    return initialize_control(ports.open())


def open_qmi_control(ports: VoicePorts) -> CallControl:
    voice = QmiVoice(ports)
    try:
        return initialize_control(ports.open(), voice=voice)
    except BaseException:
        voice.close()
        raise


async def answer_confirmed(control: CallControl, token: str) -> None:
    await asyncio.to_thread(control.answer, token)
    for _ in range(6):
        current = await asyncio.to_thread(control.poll)
        if current is None or current.token != token:
            raise ModemError("Answered call ended or was replaced")
        if current.state == 0:
            return
        await asyncio.sleep(0.1)
    raise ModemError("Modem did not confirm an active answered call")


async def modem_audio_test(ports: VoicePorts) -> int:
    """One explicitly requested, memory-only record/playback acceptance call."""
    control = await asyncio.to_thread(open_pcm_control, ports)
    observed: ObservedCall | None = None
    endpoint: SerialPcm | None = None
    activating = False
    fatal: FatalAudioError | None = None
    try:
        try:
            print("Call the dedicated modem now. Wait for the recording prompt.", flush=True)
            async with asyncio.timeout(60):
                observed = await asyncio.to_thread(control.poll)
                while observed is None:
                    await asyncio.sleep(0.2)
                    observed = await asyncio.to_thread(control.poll)
            await answer_confirmed(control, observed.token)
            activating = True
            await asyncio.to_thread(control.enable_pcm, observed.token)
            endpoint = await open_pcm_audio(ports, control.channel)
            async with asyncio.timeout(18):
                print("Speak now for five seconds.", flush=True)
                recording = [await endpoint.read() for _ in range(250)]
                print("Listen for your recorded phrase.", flush=True)
                for frame in recording:
                    await endpoint.write(frame)
                await endpoint.drain()
            return sum(map(len, recording))
        finally:
            if endpoint is not None:
                await endpoint.close()
    except FatalAudioError as exc:
        fatal = exc
        raise
    finally:
        try:
            try:
                if observed is not None:
                    try:
                        await asyncio.to_thread(control.hangup, observed.token)
                    finally:
                        if activating:
                            await asyncio.to_thread(control.disable_pcm)
            finally:
                await asyncio.to_thread(control.channel.close)
        except ModemError:
            if fatal is not None:
                raise fatal from None
            raise


async def race_call(operation: Coroutine[Any, Any, None], watch: Coroutine[Any, Any, None]) -> None:
    tasks = [asyncio.create_task(operation), asyncio.create_task(watch)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, FatalAudioError):
                raise result  # Fatal cleanup outranks caller/USB completion.


async def handle_call(
    settings: Settings,
    store: Store,
    options: PhoneOptions,
    control: CallControl,
    observed: ObservedCall,
    phrase: bytes,
    *,
    audio_factory: Callable[[AudioSpec], Awaitable[AudioEndpoint]] = IsolatedAudio.open,
    connector: Any = connect_api,
) -> str:
    call = CallController(store, settings.family, observed.incoming(options.ingress))
    endpoint: AudioEndpoint | None = None
    voice: Realtime | None = None
    attempted = False
    pcm_attempted = False
    caller_left = False
    audio_ok = False
    status = "interrupted"
    deadline = call.started + settings.family.max_duration_seconds

    async def watch() -> None:
        nonlocal caller_left
        while True:
            await asyncio.sleep(0.5)
            current = await asyncio.to_thread(control.poll)
            health.update(store, "modem", "active")
            if current is None or current.token != observed.token:
                caller_left = True
                if voice is not None:
                    await voice.drain_after_disconnect()
                return

    async def open_audio() -> AudioEndpoint:
        if options.pcm is not None:
            return await open_pcm_audio(options.pcm, control.channel)
        return await audio_factory(options.audio)

    async def converse() -> None:
        nonlocal voice, attempted, status, endpoint, pcm_attempted
        if options.pcm is None:
            endpoint = await open_audio()
        await answer_confirmed(control, observed.token)
        if endpoint is None:
            pcm_attempted = True
            await asyncio.to_thread(control.enable_pcm, observed.token)
            endpoint = await open_audio()
        health.update(store, "audio", "active")
        try:
            settings.require("OPENAI_API_KEY", "REALTIME_MODEL", "REALTIME_VOICE")
            rates = RateCard.load(settings.env)
            call.ledger.reserve(
                call.cid,
                rates.reservation(
                    call.router.max_prompt_bytes(), settings.family.max_duration_seconds
                ),
                horizon_seconds=settings.family.max_duration_seconds + 60,
            )
            call.paid, call.rates = True, rates
            attempted = True
            health.update(store, "voice", "starting")
            async with connector(settings.env["OPENAI_API_KEY"], rates.model) as socket:
                router = Router(settings.family)
                voice = Realtime(
                    socket,
                    endpoint,
                    call,
                    rates,
                    router.instructions(call.profile),
                    router.tools(call.profile),
                    settings.env["REALTIME_VOICE"],
                )
                health.update(store, "voice", "active")

                async def closing() -> None:
                    await asyncio.sleep(max(0, deadline - time.monotonic() - 10))
                    assert voice is not None
                    await voice.close_soon()

                closer = asyncio.create_task(closing())
                monitor = asyncio.create_task(call.monitor(voice))
                try:
                    await voice.run()
                    status = "ended" if voice.transcript_complete else "ended_text_incomplete"
                finally:
                    closer.cancel()
                    monitor.cancel()
                    await asyncio.gather(closer, monitor, return_exceptions=True)
        except FatalAudioError:
            raise  # Never recover while a native worker may still own hardware.
        except Exception as exc:
            if caller_left:
                return
            status = "budget_refused" if isinstance(exc, BudgetError) else "provider_or_audio_error"
            LOGGER.warning(
                "Voice fallback stage=%s reason=%s",
                "dialogue" if voice is not None else "startup",
                exc.reason if isinstance(exc, VoiceError) else type(exc).__name__,
            )
            health.update(store, "voice", "unavailable")
            # The watcher remains active while the local prompt plays.
            if attempted:
                # Realtime cancellation may have killed a native output lane.
                # Cleanup must succeed before opening replacement workers; an
                # unreaped native failure stays fatal through final cleanup.
                await endpoint.close()
                endpoint = await open_audio()
            await endpoint.interrupt()
            for offset in range(0, len(phrase), FRAME_BYTES):
                await endpoint.write(phrase[offset : offset + FRAME_BYTES])
            await asyncio.sleep(min(2, endpoint.latency_ms / 1000))

    async def release_owned_call() -> None:
        try:
            await asyncio.to_thread(control.hangup, observed.token)
        except ModemError:
            health.update(store, "modem", "unavailable")

    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            await race_call(converse(), watch())
            if caller_left:
                status = (
                    "caller_hangup_text_incomplete"
                    if voice is not None and not voice.transcript_complete
                    else "caller_hangup"
                )
    except TimeoutError:
        status = "duration_limit"
    except FatalAudioError:
        status = "audio_error"
        raise
    except Exception:
        status = "provider_or_audio_error"
    finally:
        if not options.qmi:
            await release_owned_call()
        try:
            if endpoint:
                await endpoint.close()
                audio_ok = True
        except Exception:
            status = "audio_error"
            raise
        finally:
            if options.qmi:
                # Stop PCM streaming before releasing its call with the other transport.
                await release_owned_call()
            if pcm_attempted:
                try:
                    await asyncio.to_thread(control.disable_pcm)
                except ModemError:
                    health.update(store, "modem", "unavailable")
            complete = False
            try:
                complete = call.account_voice(voice)
            finally:
                call.finish(status, usage_complete=complete)
                health.update(
                    store,
                    "audio",
                    "idle" if audio_ok and status != "audio_error" else "unavailable",
                )
                if status in {
                    "ended",
                    "ended_text_incomplete",
                    "caller_hangup",
                    "caller_hangup_text_incomplete",
                    "duration_limit",
                }:
                    health.update(store, "voice", "idle")
    return call.cid


async def run_phone(settings: Settings) -> None:
    options = PhoneOptions.load(settings)  # Gate before opening devices or generating speech.
    settings.require("TELEGRAM_BOT_TOKEN")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        phrase = await asyncio.to_thread(local_phrase)
        with (
            Store(settings.state_dir, mode="live") as store,
            InstanceLock(settings.state_dir / "runtime.lock"),
        ):
            if not any(p.enabled for p in settings.family.profiles) or not all(
                destination(store, p) for p in settings.family.profiles if p.enabled
            ):
                raise ConfigError("Enable and enroll phone recipients first")
            store.recover_calls()
            while not stop.is_set():
                control = None
                fatal_error = None
                try:
                    health.update(store, "modem", "starting")
                    if options.pcm is None:
                        control = await asyncio.to_thread(open_control, options.device)
                    else:
                        opener = open_qmi_control if options.qmi else open_pcm_control
                        control = await asyncio.to_thread(opener, options.pcm)
                    while not stop.is_set():
                        health.update(store, "modem", "ready")
                        observed = await asyncio.to_thread(control.poll)
                        if observed:
                            task = asyncio.create_task(
                                handle_call(settings, store, options, control, observed, phrase)
                            )
                            stopping = asyncio.create_task(stop.wait())
                            try:
                                await asyncio.wait(
                                    (task, stopping), return_when=asyncio.FIRST_COMPLETED
                                )
                                if stopping.done():
                                    task.cancel()
                                await task
                            except asyncio.CancelledError:
                                if not stop.is_set():
                                    raise
                            finally:
                                task.cancel()
                                stopping.cancel()
                                results = await asyncio.gather(
                                    task, stopping, return_exceptions=True
                                )
                                for result in results:
                                    if isinstance(result, FatalAudioError):
                                        raise result
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=0.5)
                        except TimeoutError:
                            pass
                except FatalAudioError as exc:
                    fatal_error = exc
                    raise
                except ModemError:
                    health.update(store, "modem", "unavailable")
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=5)
                    except TimeoutError:
                        pass
                finally:
                    if control:
                        try:
                            await asyncio.to_thread(
                                control.close if options.qmi else control.channel.close
                            )
                        except ModemError:
                            health.update(store, "modem", "unavailable")
                            if fatal_error is not None:
                                raise fatal_error from None
                            raise
            for component in ("modem", "audio", "voice"):
                health.update(store, component, "stopped")
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
