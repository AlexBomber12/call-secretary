import asyncio
import base64
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from report_helpers import queued_report

from call_secretary import cli, phone
from call_secretary.audio import AudioError, FatalAudioError
from call_secretary.config import ConfigError, IngressRoute
from call_secretary.health import snapshot
from call_secretary.isolated_audio import AudioSpec
from call_secretary.modem import ModemError
from call_secretary.sim7600 import ATChannel, CallControl, ObservedCall
from call_secretary.storage import Store
from call_secretary.summaries import SummaryWorker
from call_secretary.telegram import CapturedTelegram, DeliveryWorker, Enrollment

OPTIONS = phone.PhoneOptions("synthetic-port", "shared", AudioSpec("capture", "playback", 8000))
OBSERVED = ObservedCall("call-token", 1, 4, "+39000000123")
USAGE = {
    "input_tokens": 5,
    "output_tokens": 5,
    "input_token_details": {"audio_tokens": 0},
    "output_token_details": {"audio_tokens": 0},
}


def accepted(settings):
    return replace(
        settings,
        env=settings.env
        | {
            "PHONE_H1_CONFIRMED": "true",
            "MODEM_AUDIO_DEVICE": "dedicated",
            "MODEM_AUDIO_RATE": "8000",
            "PHONE_INGRESS_ID": "shared",
        },
    )


@pytest.mark.parametrize(
    "change",
    [
        {"PHONE_H1_CONFIRMED": "false"},
        {"MODEM_AUDIO_DEVICE": ""},
        {"MODEM_AUDIO_RATE": "oops"},
        {"MODEM_AUDIO_RATE": "44100"},
    ],
)
def test_phone_gate_fails_before_devices_or_external_requests(settings, change, monkeypatch):
    settings = replace(accepted(settings), env=accepted(settings).env | change)
    opener = Mock(side_effect=AssertionError("must not open"))
    monkeypatch.setattr(phone, "open_control", opener)
    with pytest.raises(ConfigError):
        asyncio.run(phone.run_phone(settings))
    opener.assert_not_called()


def test_phone_options_support_distinct_explicit_capture_and_playback(settings):
    settings = accepted(settings)
    options = phone.PhoneOptions.load(
        replace(
            settings,
            env=settings.env
            | {"MODEM_AUDIO_INPUT": "dedicated input", "MODEM_AUDIO_OUTPUT": "dedicated output"},
        )
    )
    assert options.audio == AudioSpec("dedicated input", "dedicated output", 8000)


@pytest.mark.parametrize("rate", ["8000", "16000"])
def test_serial_pcm_does_not_require_sounddevice_and_requires_8khz(settings, rate):
    settings = replace(
        accepted(settings),
        env=accepted(settings).env
        | {"MODEM_PCM_DEVICE": "voice", "MODEM_AUDIO_DEVICE": "", "MODEM_AUDIO_RATE": rate},
    )
    settings.validate_live(modem=True)
    if rate == "8000":
        options = phone.PhoneOptions.load(settings)
        assert options.pcm == phone.VoicePorts(settings.env["MODEM_CONTROL_DEVICE"], "voice")
    else:
        with pytest.raises(ConfigError, match="8 kHz"):
            phone.PhoneOptions.load(settings)


def test_serial_control_uses_a_verified_port_before_probing_the_model(monkeypatch):
    port, control = Mock(), Mock()
    opened = Mock(return_value=port)
    initialize = Mock(return_value=control)
    monkeypatch.setattr(phone.VoicePorts, "open", opened)
    monkeypatch.setattr(phone, "initialize_control", initialize)
    assert phone.open_pcm_control(phone.VoicePorts("control", "voice")) is control
    opened.assert_called_once_with()
    initialize.assert_called_once_with(port)


@pytest.mark.parametrize("model", [["SIMCOM_SIM7600E-H"], ["Quectel EC25"]])
def test_opener_probes_model_before_call_commands_and_closes_rejected_hardware(monkeypatch, model):
    port, control = Mock(), Mock()
    monkeypatch.setattr(phone, "open_serial", lambda device: port)
    monkeypatch.setattr(phone, "at_query", lambda p, cmd: model)
    monkeypatch.setattr(phone, "CallControl", lambda ch: control)
    if "SIM7600" in model[0]:
        assert phone.open_control("synthetic") is control
        port.close.assert_not_called()
    else:
        with pytest.raises(ModemError):
            phone.open_control("synthetic")
        port.close.assert_called_once()


class Endpoint:
    latency_ms = 0

    def __init__(self):
        self.output, self.closed, self.interrupted = [], False, False

    async def read(self):
        await asyncio.Event().wait()

    async def write(self, pcm):
        self.output.append(pcm)

    async def interrupt(self):
        self.interrupted = True

    async def close(self):
        self.closed = True


class Control:
    def __init__(self):
        self.current = OBSERVED
        self.answered, self.hung = [], []

    def answer(self, token):
        self.answered.append(token)
        self.current = replace(self.current, state=0)

    def poll(self):
        return self.current

    def hangup(self, token):
        if self.current is None or self.current.token != token:
            raise ModemError("stale call")
        self.hung.append(token)
        self.current = None


@pytest.mark.parametrize("disable_failure", [False, True])
@pytest.mark.parametrize("qmi", [False, True])
def test_serial_audio_is_activated_after_answer_and_closed_for_local_fallback(
    settings, monkeypatch, disable_failure, qmi
):
    control = Control()
    control.channel = Mock()
    timeline = []

    def enable(token):
        assert token == OBSERVED.token
        assert control.current.state == 0
        timeline.append("enable")

    def disable():
        assert control.current is None
        assert all(endpoint.closed for endpoint in endpoints)
        timeline.append("disable")
        if disable_failure:
            raise ModemError("synthetic disconnect")

    control.enable_pcm, control.disable_pcm = enable, disable
    options = replace(OPTIONS, pcm=phone.VoicePorts("control", "voice"), qmi=qmi)
    endpoints = [Endpoint(), Endpoint()]
    hangup = control.hangup

    def release(token):
        assert endpoints[1].closed is qmi
        hangup(token)

    control.hangup = release

    async def open_pcm(ports, channel):
        assert ports == options.pcm and channel is control.channel
        timeline.append("open")
        if timeline.count("open") == 2:
            assert endpoints[0].closed
            return endpoints[1]
        return endpoints[0]

    @asynccontextmanager
    async def unavailable(key, model):
        raise ConnectionError("synthetic provider outage")
        yield

    monkeypatch.setattr(phone, "open_pcm_audio", open_pcm)
    phrase = bytes(960)
    with Store(settings.state_dir, mode="live") as store:
        asyncio.run(
            phone.handle_call(
                settings, store, options, control, OBSERVED, phrase, connector=unavailable
            )
        )
        if disable_failure:
            assert snapshot(store)["modem"]["state"] == "unavailable"
    assert timeline == ["enable", "open", "open", "disable"]
    assert endpoints[1].output == [phrase]
    assert control.hung == [OBSERVED.token]


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("ok", "ended"),
        ("missing", "ended_text_incomplete"),
        ("connect", "provider_or_audio_error"),
        ("api", "provider_or_audio_error"),
        ("key", "provider_or_audio_error"),
        ("budget", "budget_refused"),
        ("audio", "provider_or_audio_error"),
        ("hangup", "caller_hangup"),
        ("hangup_late", "caller_hangup"),
        ("replacement", "caller_hangup"),
        ("usb", "provider_or_audio_error"),
        ("deadline", "duration_limit"),
        ("closing", "ended"),
        ("answer_delayed", "ended"),
        ("answer_unconfirmed", "provider_or_audio_error"),
        ("answer_lost", "provider_or_audio_error"),
    ],
)
def test_call_lifecycle_limits_fallback_hangup_usb_and_billing(
    settings, tmp_path, monkeypatch, caplog, outcome, expected
):
    control, endpoint, connects = Control(), Endpoint(), []
    if outcome == "hangup_late":
        control.poll = Mock(side_effect=[replace(OBSERVED, state=0), OBSERVED, None])
    if outcome == "answer_delayed":
        control.poll = Mock(side_effect=[OBSERVED, replace(OBSERVED, state=0)])
    if outcome == "answer_unconfirmed":
        control.poll = lambda: OBSERVED
    if outcome == "answer_lost":
        control.poll = lambda: None
    family = replace(settings.family, routes=(IngressRoute("shared", "member_a", None, True),))
    if outcome == "deadline":
        family = replace(family, max_duration_seconds=0.2)
    if outcome == "closing":
        family = replace(family, max_duration_seconds=1)
    if outcome == "budget":
        family = replace(family, monthly_budget_eur=Decimal("1"))
    settings = replace(settings, family=family)
    if outcome == "key":
        settings = replace(settings, env=settings.env | {"OPENAI_API_KEY": ""})

    async def open_audio(spec):
        if outcome == "audio":
            raise RuntimeError("synthetic audio failure")
        return endpoint

    @asynccontextmanager
    async def connect(key, model):
        connects.append(model)
        if outcome == "connect":
            raise OSError("private network error")
        yield "synthetic socket"

    class Session:
        def __init__(self, socket, ep, call, *args):
            self.call = call
            self.input_bytes = 48000
            self.usage_complete = outcome not in {"api", "deadline"}
            self.committed_items = {"caller"}
            self.transcribed_items = set() if outcome == "missing" else {"caller"}

        async def close_soon(self):
            self.closing = True

        @property
        def transcript_complete(self):
            return self.committed_items <= self.transcribed_items

        async def drain_after_disconnect(self):
            pass

        async def run(self):
            await self.call.text("caller", "caller", "Synthetic request", False, 1)
            if outcome in {"hangup", "replacement"}:
                control.current = (
                    None if outcome == "hangup" else replace(OBSERVED, token="replacement")
                )
            if outcome == "usb":
                control.poll = Mock(side_effect=ModemError("USB disconnected"))
                control.hangup = Mock(side_effect=ModemError("USB disconnected"))
            if outcome in {"hangup", "hangup_late", "replacement", "usb", "deadline"}:
                await asyncio.Event().wait()
            if outcome == "api":
                from call_secretary.voice import VoiceError

                raise VoiceError("private provider message", reason="provider_request_rejected")
            await asyncio.sleep(0.01)
            if outcome == "closing":
                assert self.closing

    monkeypatch.setattr(phone, "Realtime", Session)

    async def scenario():
        with Store(tmp_path / "state") as store:
            cid = await phone.handle_call(
                settings,
                store,
                OPTIONS,
                control,
                OBSERVED,
                b"\0" * 1920,
                audio_factory=open_audio,
                connector=connect,
            )
            call = store.call(cid)
            assert call["status"] == expected
            assert call["profile_id"] == "member_a"
            assert store.counts()["summary_pending"] == 1
            if outcome in {"key", "budget", "connect", "api"}:
                assert b"".join(endpoint.output) == b"\0" * 1920 and endpoint.interrupted
            if outcome == "api":
                assert "provider_request_rejected" in caplog.text
                assert "private provider message" not in caplog.text
            if outcome == "connect":
                assert "OSError" in caplog.text
            if outcome in {"key", "budget", "audio", "answer_unconfirmed", "answer_lost"}:
                assert connects == []
            if outcome in {"hangup", "replacement", "usb"}:
                assert control.hung == []  # Never send a global hangup to a replacement.
            elif outcome != "audio":
                assert control.hung == [OBSERVED.token]
            if outcome != "audio":
                assert endpoint.closed
            expected_complete = outcome != "api" and (outcome != "deadline" or not connects)
            assert bool(call["voice_usage_complete"]) == expected_complete
            await SummaryWorker(store, family).process_one()

    asyncio.run(scenario())


@pytest.mark.parametrize("transcription", ["completed", "failed", "socket_lost", "early", "billed"])
def test_caller_hangup_keeps_late_committed_words_and_stops_voice_output(settings, transcription):
    async def scenario():
        control = Control()
        disconnected = asyncio.Event()

        class Audio(Endpoint):
            async def interrupt(self):
                disconnected.set()
                await super().interrupt()

        class ProviderSocket:
            def __init__(self):
                self.sent = []
                self.inputs = iter(
                    [
                        {"type": "session.updated"},
                        {
                            "type": "response.done",
                            "response": {"id": "hello", "status": "completed", "usage": USAGE},
                        },
                        {"type": "input_audio_buffer.committed", "item_id": "message"},
                    ]
                )
                self.reported = False

            async def send(self, message):
                self.sent.append(json.loads(message))

            async def recv(self):
                event = next(self.inputs, None)
                if event is not None:
                    return json.dumps(event)
                if not self.reported:
                    self.reported = True
                    control.current = None
                    await disconnected.wait()
                    if transcription == "billed":
                        self.inputs = iter(
                            [
                                {
                                    "type": "conversation.item.input_audio_transcription.completed",
                                    "item_id": "message",
                                    "transcript": "Final synthetic instruction",
                                }
                            ]
                        )
                        return json.dumps(
                            {
                                "type": "response.done",
                                "response": {
                                    "id": "answer",
                                    "status": "cancelled",
                                    "usage": USAGE,
                                },
                            }
                        )
                    if transcription == "socket_lost":
                        raise OSError("synthetic loss after caller hangup")
                    return json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription." + transcription,
                            "item_id": "message",
                            "transcript": "Final synthetic instruction",
                        }
                    )
                await asyncio.Event().wait()

        endpoint, provider = Audio(), ProviderSocket()

        async def open_audio(spec):
            return endpoint

        @asynccontextmanager
        async def connect(key, model):
            if transcription == "early":
                control.current = None
                await asyncio.Event().wait()
            yield provider

        with Store(settings.state_dir, mode="live") as store:
            cid = await asyncio.wait_for(
                phone.handle_call(
                    settings,
                    store,
                    OPTIONS,
                    control,
                    OBSERVED,
                    bytes(960),
                    audio_factory=open_audio,
                    connector=connect,
                ),
                timeout=3,
            )
            status = (
                "caller_hangup"
                if transcription in {"completed", "early", "billed"}
                else "caller_hangup_text_incomplete"
            )
            call = store.call(cid)
            assert call["status"] == status
            assert bool(call["voice_usage_complete"]) == (transcription in {"early", "billed"})
            assert [row["text"] for row in store.transcript(cid)] == (
                ["Final synthetic instruction"] if transcription in {"completed", "billed"} else []
            )
            assert store.counts()["summary_pending"] == 1
            assert await SummaryWorker(store, settings.family).process_one()
            budget = store.db.execute(
                "SELECT reserved,consumed,closed FROM budget_reservations WHERE call_id=?", (cid,)
            ).fetchone()
            assert budget["reserved"] > budget["consumed"]
            assert bool(budget["closed"]) == (transcription in {"early", "billed"})
        assert endpoint.interrupted == (transcription != "early")
        assert endpoint.closed and not endpoint.output
        expected_events = (
            []
            if transcription == "early"
            else ["session.update", "response.create", "response.create", "response.cancel"]
        )
        assert [event["type"] for event in provider.sent] == expected_events

    asyncio.run(scenario())


def test_fatal_audio_cleanup_failure_keeps_text_job_and_marks_health(settings, monkeypatch):
    class BrokenClose(Endpoint):
        async def close(self):
            raise RuntimeError("synthetic native cleanup failure")

    async def open_audio(spec):
        return BrokenClose()

    settings = replace(settings, env=settings.env | {"OPENAI_API_KEY": ""})

    async def scenario():
        with Store(settings.state_dir) as store:
            with pytest.raises(RuntimeError, match="cleanup"):
                await phone.handle_call(
                    settings, store, OPTIONS, Control(), OBSERVED, b"\0\0", audio_factory=open_audio
                )
            assert store.db.execute("SELECT status FROM calls").fetchone()[0] == "audio_error"
            assert store.counts()["summary_pending"] == 1
            assert snapshot(store)["audio"]["state"] == "unavailable"

    asyncio.run(scenario())


def test_provider_failure_during_output_write_reopens_audio_for_local_phrase(settings):
    """Realtime cleanup cancels playback; a cancelled native lane cannot be reused."""

    async def scenario():
        writing = asyncio.Event()
        old, new = Endpoint(), Endpoint()

        async def blocked_write(pcm):
            writing.set()
            try:
                await asyncio.Event().wait()
            finally:
                old.closed = True  # AudioLane.exchange kills its lane on cancellation.

        async def old_interrupt():
            if old.closed:
                raise AudioError("Audio worker closed")

        old.write, old.interrupt = blocked_write, old_interrupt
        endpoints = []

        async def open_audio(spec):
            result = old if not endpoints else new
            endpoints.append(result)
            return result

        class Socket:
            def __init__(self):
                self.step = 0

            async def send(self, message):
                pass

            async def recv(self):
                self.step += 1
                if self.step == 1:
                    return json.dumps({"type": "session.updated"})
                if self.step == 2:
                    return json.dumps(
                        {
                            "type": "response.output_audio.delta",
                            "item_id": "greeting",
                            "delta": base64.b64encode(b"\0" * 960).decode(),
                        }
                    )
                await writing.wait()
                return json.dumps({"type": "error"})

        @asynccontextmanager
        async def connect(key, model):
            yield Socket()

        with Store(settings.state_dir) as store:
            cid = await phone.handle_call(
                settings,
                store,
                OPTIONS,
                Control(),
                OBSERVED,
                b"\1\0" * 960,
                audio_factory=open_audio,
                connector=connect,
            )
            assert endpoints == [old, new]
            assert b"".join(new.output) == b"\1\0" * 960
            assert old.closed and new.closed
            assert store.call(cid)["status"] == "provider_or_audio_error"
            assert store.call(cid)["voice_usage_complete"] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["initial", "replacement"])
def test_unreapable_audio_startup_is_fatal_even_before_endpoint_assignment(
    settings, monkeypatch, stage
):
    from call_secretary import isolated_audio

    class StartupFailure:
        def __init__(self, direction, spec):
            pass

        async def receive(self, seconds):
            raise AudioError("synthetic open timeout")

        def stop(self):
            raise AudioError("synthetic unreapable worker")

    monkeypatch.setattr(isolated_audio, "AudioLane", StartupFailure)
    opened = []

    async def factory(spec):
        if stage == "replacement" and not opened:
            endpoint = Endpoint()
            opened.append(endpoint)
            return endpoint
        return await isolated_audio.IsolatedAudio.open(spec)

    @asynccontextmanager
    async def connect(key, model):
        raise OSError("synthetic connection failure")
        yield

    async def scenario():
        with Store(settings.state_dir) as store:
            with pytest.raises(AudioError):
                await phone.handle_call(
                    settings,
                    store,
                    OPTIONS,
                    Control(),
                    OBSERVED,
                    b"\0\0",
                    audio_factory=factory,
                    connector=connect,
                )
            call = store.db.execute("SELECT * FROM calls").fetchone()
            assert call["status"] == "audio_error" and call["ended"] is not None
            assert store.counts()["summary_pending"] == 1
            assert snapshot(store)["audio"]["state"] == "unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize("spoken", [False, True])
def test_real_at_controller_realtime_and_workers_form_one_offline_phone_journey(
    settings, monkeypatch, spoken
):
    """Phone orchestrator is real; only serial, audio and network boundaries are scripted."""

    class Port:
        def __init__(self):
            self.state, self.pending, self.writes = 4, b"", []

        def write(self, data):
            self.writes.append(data)
            if data == b"ATA\r":
                self.state = 0
            if data == b"AT+CHUP\r":
                self.state = None
            if data == b"AT+CLCC\r" and self.state is not None:
                self.pending = f'+CLCC: 1,1,{self.state},0,0,"39000000123",145\r\n'.encode()
            self.pending += b"OK\r\n"
            return len(data)

        def read(self, size):
            data, self.pending = self.pending, b""
            return data

        def close(self):
            pass

    class Socket:
        def __init__(self):
            self.events = asyncio.Queue()
            self.responses = 0

        async def send(self, raw):
            event = json.loads(raw)
            if event["type"] == "session.update":
                await self.events.put({"type": "session.updated"})
            if event["type"] == "response.create":
                self.responses += 1
                rid = str(self.responses)
                await self.events.put({"type": "response.created", "response": {"id": rid}})
                if self.responses == 1:
                    await self.events.put(
                        {
                            "type": "response.output_audio.delta",
                            "response_id": rid,
                            "item_id": "greeting",
                            "delta": base64.b64encode(b"\0" * 960).decode(),
                        }
                    )
                    await self.events.put(
                        {
                            "type": "response.done",
                            "response": {
                                "id": rid,
                                "status": "completed",
                                "usage": USAGE,
                                "output": [],
                            },
                        }
                    )
                    await self.events.put(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "caller",
                            "transcript": "Per Persona B. Richiamami domani, messaggio di prova.",
                        }
                    )
                    await self.events.put(
                        {"type": "input_audio_buffer.committed", "item_id": "caller"}
                    )
                else:
                    await self.events.put(
                        {
                            "type": "response.done",
                            "response": {
                                "id": rid,
                                "status": "completed",
                                "usage": USAGE,
                                "output": [
                                    {
                                        "type": "function_call",
                                        "name": "select_recipient"
                                        if spoken and self.responses == 2
                                        else "finish_call",
                                        "arguments": '{"profile_id":"member_b"}'
                                        if spoken and self.responses == 2
                                        else "{}",
                                        "call_id": "finish",
                                    }
                                ],
                            },
                        }
                    )

        async def recv(self):
            return json.dumps(await self.events.get())

    @asynccontextmanager
    async def connect(key, model):
        yield Socket()

    endpoint = Endpoint()

    async def open_audio(spec):
        return endpoint

    family = replace(
        settings.family, routes=() if spoken else (IngressRoute("shared", "member_b", None, True),)
    )
    settings = replace(settings, family=family)

    async def scenario():
        port = Port()
        control = CallControl(ATChannel(port))
        observed = control.poll()
        with Store(settings.state_dir, mode="live") as store:
            enrollment = Enrollment(store, family)
            enrollment.claim(enrollment.invite("member_b"), "102")
            cid = await phone.handle_call(
                settings,
                store,
                OPTIONS,
                control,
                observed,
                b"\0" * 960,
                audio_factory=open_audio,
                connector=connect,
            )
            assert store.call(cid)["status"] == "ended" and endpoint.closed
            assert port.writes.count(b"ATA\r") == port.writes.count(b"AT+CHUP\r") == 1
            await SummaryWorker(store, family).process_one()
            api = CapturedTelegram()
            await DeliveryWorker(store, family, api).process_one()
            assert len(api.receipts) == 1 and api.receipts[0]["chat_id"] == "102"
            assert "Распознанный текст сохранён локально" in api.receipts[0]["text"]
            assert (
                "Richiamami domani" not in api.receipts[0]["text"]
                and queued_report(store, cid) == api.receipts[0]["text"]
            )
            assert store.db.execute("SELECT closed FROM budget_reservations").fetchone()[0] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mode",
    [
        "idle",
        "call",
        "stop_call",
        "cancel",
        "fatal",
        "fatal_close",
        "close_error",
        "reconnect",
        "serial",
        "qmi",
        "not_enrolled",
        "disabled",
    ],
)
def test_service_sigterm_reconnect_and_safe_startup(settings, monkeypatch, mode):
    settings = accepted(settings)
    if mode in {"serial", "qmi"}:
        settings = replace(settings, env=settings.env | {"MODEM_PCM_DEVICE": "voice"})
    if mode == "qmi":
        settings = replace(settings, env=settings.env | {"MODEM_VOICE_TRANSPORT": "qmi"})
    if mode == "disabled":
        settings = replace(
            settings,
            family=replace(
                settings.family,
                profiles=tuple(replace(p, enabled=False) for p in settings.family.profiles),
            ),
        )
    if mode not in {"not_enrolled", "disabled"}:
        with Store(settings.state_dir, mode="live") as store:
            enrollment = Enrollment(store, settings.family)
            for n, profile in enumerate(settings.family.profiles, start=101):
                enrollment.claim(enrollment.invite(profile.id), str(n))
    monkeypatch.setattr(phone, "local_phrase", lambda: b"\0" * 960)
    controls, callbacks = [], []

    async def scenario():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb: callbacks.append(cb))
        removed = Mock()
        monkeypatch.setattr(loop, "remove_signal_handler", removed)
        actual_wait = asyncio.wait_for

        async def short_wait(awaitable, **options):
            return await actual_wait(awaitable, timeout=min(options["timeout"], 0.01))

        proxy = SimpleNamespace(**{name: getattr(asyncio, name) for name in dir(asyncio)})
        proxy.wait_for = short_wait
        monkeypatch.setattr(phone, "asyncio", proxy)
        attempts = []

        class Link:
            def __init__(self):
                self.channel = Mock()
                self.close = Mock()
                if mode in {"fatal_close", "close_error"}:
                    self.channel.close.side_effect = ModemError("synthetic close failure")
                self.polls = 0
                controls.append(self)

            def poll(self):
                self.polls += 1
                if (
                    mode in {"call", "stop_call", "cancel", "fatal", "fatal_close"}
                    and self.polls == 1
                ):
                    return OBSERVED
                if self.polls > 1:
                    callbacks[0]()
                return None

        def opener(device):
            attempts.append(device)
            if mode == "reconnect" and len(attempts) == 1:
                raise ModemError("synthetic disconnection")
            return Link()

        async def handle(*args):
            if mode in {"fatal", "fatal_close"}:
                raise FatalAudioError("synthetic unreapable worker")
            if mode == "cancel":
                raise asyncio.CancelledError
            if mode == "stop_call":
                callbacks[0]()
                await asyncio.Event().wait()
            return "synthetic-call-id"

        monkeypatch.setattr(phone, "open_control", opener)
        monkeypatch.setattr(phone, "open_pcm_control", opener)
        qmi_open = Mock(side_effect=opener)
        monkeypatch.setattr(phone, "open_qmi_control", qmi_open)
        monkeypatch.setattr(phone, "handle_call", handle)
        if mode in {"not_enrolled", "disabled"}:
            with pytest.raises(ConfigError):
                await phone.run_phone(settings)
            assert not attempts
        elif mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await phone.run_phone(settings)
        elif mode in {"fatal", "fatal_close"}:
            with pytest.raises(FatalAudioError):
                await phone.run_phone(settings)
        elif mode == "close_error":
            with pytest.raises(ModemError):
                await phone.run_phone(settings)
        else:
            await asyncio.wait_for(phone.run_phone(settings), 2)
            assert len(attempts) == (2 if mode == "reconnect" else 1)
            if mode in {"serial", "qmi"}:
                assert attempts == [phone.VoicePorts(settings.env["MODEM_CONTROL_DEVICE"], "voice")]
            if mode == "qmi":
                qmi_open.assert_called_once_with(attempts[0])
            with Store(settings.state_dir) as store:
                assert snapshot(store)["modem"]["state"] == "stopped"
        removed.assert_called_once()
        if mode == "qmi":
            assert all(c.close.call_count == 1 for c in controls)
        else:
            assert all(c.channel.close.call_count == 1 for c in controls)

    asyncio.run(scenario())


def test_phone_cli_dispatches_and_hardware_gate_is_not_implicit(settings, monkeypatch):
    monkeypatch.setattr(cli.Settings, "load", lambda *args: settings)
    assert cli.main(["phone-run"]) == 2
    called = []

    async def run(value):
        called.append(value)

    monkeypatch.setattr(phone, "run_phone", run)
    assert cli.main(["phone-run"]) == 0 and called == [settings]


@pytest.mark.parametrize("command", ["phone-run", "modem-audio-test", "voice-prototype"])
def test_cli_fatal_exit_bypasses_executor_join_after_runtime_finalization(
    settings, monkeypatch, capsys, command
):
    from call_secretary import runtime

    monkeypatch.setattr(cli.Settings, "load", lambda *args: settings)
    finalized = False

    async def fatal(*args):
        nonlocal finalized
        try:
            raise FatalAudioError("private backend details")
        finally:
            finalized = True

    def hard_exit(code):
        assert finalized
        assert asyncio.get_running_loop().is_running()
        raise SystemExit(code)

    exit_process = Mock(side_effect=hard_exit)
    monkeypatch.setattr(phone, "run_phone", fatal)
    monkeypatch.setattr(phone, "modem_audio_test", fatal)
    monkeypatch.setattr(runtime, "run_microphone", fatal)
    monkeypatch.setattr(cli.os, "_exit", exit_process)
    extra = ["--control", "at", "--audio", "pcm"] if command == "modem-audio-test" else []
    with pytest.raises(SystemExit) as result:
        cli.main([command, *extra])
    assert result.value.code == 2
    exit_process.assert_called_once_with(2)
    output = capsys.readouterr().out
    assert "Supervisor restart" in output and "private" not in output


def test_invalid_paid_policy_does_not_disable_free_error_reports_or_enrollment(
    settings, monkeypatch
):
    from call_secretary import telegram

    settings = replace(settings, env=settings.env | {"BILLING_REVIEWED_ON": ""})
    monkeypatch.setattr(cli.Settings, "load", lambda *args: settings)

    class Client(CapturedTelegram):
        def __init__(self, token):
            super().__init__()
            self.closed = False

        async def close(self):
            self.closed = True

    clients = []

    def client(token):
        value = Client(token)
        clients.append(value)
        return value

    async def workers(
        store, family, api, summary, *, operator_chat, owner_chat, billing_reviewed_on, settings
    ):
        assert summary.provider is None and summary.rates is None
        enrollment = Enrollment(store, family)
        enrollment.claim(enrollment.invite("member_a"), "101")
        cid = store.create_call("synthetic")
        store.route_call(cid, "member_a", "caller_selected")
        store.end_call(cid, "provider_or_audio_error", voice_usage_complete=True)
        assert await summary.process_one()
        assert await DeliveryWorker(store, family, api).process_one()
        assert len(api.receipts) == 1 and queued_report(store, cid) == api.receipts[0]["text"]

    monkeypatch.setattr(telegram, "TelegramClient", client)
    monkeypatch.setattr(telegram, "run_workers", workers)
    assert cli.main(["worker"]) == 0
    assert clients[0].closed


@pytest.mark.parametrize("stage", ["simultaneous", "cleanup"])
def test_fatal_audio_wins_over_concurrent_caller_or_usb_completion(stage):
    async def operation():
        if stage == "simultaneous":
            raise FatalAudioError("synthetic native failure")
        try:
            await asyncio.Event().wait()
        finally:
            raise FatalAudioError("synthetic fatal cancellation cleanup")

    async def watcher():
        if stage == "simultaneous":
            raise ModemError("synthetic concurrent USB failure")

    async def scenario():
        with pytest.raises(FatalAudioError):
            await phone.race_call(operation(), watcher())

    asyncio.run(scenario())


def test_fatal_audio_during_realtime_skips_fallback_and_propagates(settings):
    endpoints = []

    class FatalInput(Endpoint):
        async def read(self):
            raise FatalAudioError("synthetic fatal native input failure")

    async def open_audio(spec):
        endpoint = FatalInput()
        endpoints.append(endpoint)
        return endpoint

    class Socket:
        def __init__(self):
            self.first = True

        async def send(self, message):
            pass

        async def recv(self):
            if self.first:
                self.first = False
                return json.dumps({"type": "session.updated"})
            await asyncio.Event().wait()

    @asynccontextmanager
    async def connect(key, model):
        yield Socket()

    async def scenario():
        with Store(settings.state_dir) as store:
            with pytest.raises(FatalAudioError):
                await phone.handle_call(
                    settings,
                    store,
                    OPTIONS,
                    Control(),
                    OBSERVED,
                    b"\0\0",
                    audio_factory=open_audio,
                    connector=connect,
                )
            assert len(endpoints) == 1 and endpoints[0].closed
            assert store.db.execute("SELECT status FROM calls").fetchone()[0] == "audio_error"
            assert snapshot(store)["audio"]["state"] == "unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize("close_error", [False, True])
def test_usb_error_during_model_probe_stays_in_reconnect_error_class(monkeypatch, close_error):
    port = Mock()
    if close_error:
        port.close.side_effect = OSError("private close detail")
    monkeypatch.setattr(phone, "open_serial", lambda device: port)
    probe = Mock(side_effect=OSError("private USB detail"))
    monkeypatch.setattr(phone, "at_query", probe)
    with pytest.raises(ModemError) as error:
        phone.open_control("synthetic")
    assert "private" not in str(error.value)
    port.close.assert_called_once()


@pytest.mark.parametrize("transport,pcm", [("unknown", "voice"), ("qmi", "")])
def test_qmi_mode_requires_supported_transport_and_usb_pcm(settings, transport, pcm):
    settings = replace(
        accepted(settings),
        env=accepted(settings).env | {"MODEM_VOICE_TRANSPORT": transport, "MODEM_PCM_DEVICE": pcm},
    )
    with pytest.raises(ConfigError, match="voice transport"):
        phone.PhoneOptions.load(settings)


@pytest.mark.parametrize("failed", [False, True])
def test_qmi_phone_opener_probes_pcm_modem_and_releases_qmi_on_failure(monkeypatch, failed):
    port = Mock()
    voice = Mock()
    ports = Mock()
    ports.open.return_value = port
    monkeypatch.setattr(phone, "QmiVoice", Mock(return_value=voice))
    probe = Mock(return_value=["SIM7600E-H" if not failed else "other"])
    monkeypatch.setattr(phone, "at_query", probe)
    if failed:
        with pytest.raises(ModemError, match="not a SIM7600"):
            phone.open_qmi_control(ports)
        voice.close.assert_called_once_with()
        port.close.assert_called_once_with()
    else:
        opened = phone.open_qmi_control(ports)
        assert opened.channel is not None
        port.write.assert_not_called()
        opened.close()
    probe.assert_called_once_with(port, "AT+CGMM")


def test_qmi_still_releases_owned_call_if_usb_audio_cannot_close(settings, monkeypatch):
    class BrokenClose(Endpoint):
        async def close(self):
            raise FatalAudioError("synthetic PCM close timeout")

    async def open_pcm(ports, channel):
        return BrokenClose()

    control = Control()
    control.channel = Mock()
    control.enable_pcm, control.disable_pcm = Mock(), Mock()
    options = replace(OPTIONS, pcm=phone.VoicePorts("control", "voice"), qmi=True)
    settings = replace(settings, env=settings.env | {"OPENAI_API_KEY": ""})
    monkeypatch.setattr(phone, "open_pcm_audio", open_pcm)

    with Store(settings.state_dir, mode="live") as store:
        with pytest.raises(FatalAudioError, match="PCM close timeout"):
            asyncio.run(phone.handle_call(settings, store, options, control, OBSERVED, b"\0\0"))
        assert store.db.execute("SELECT status FROM calls").fetchone()[0] == "audio_error"
    assert control.hung == [OBSERVED.token]
    control.disable_pcm.assert_called_once_with()
