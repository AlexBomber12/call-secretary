from collections import deque

import pytest

from call_secretary.modem import ModemError
from call_secretary.sim7600 import ATChannel, CallControl, CurrentCall


class Voice:
    def __init__(self, snapshots):
        self.snapshots = deque(snapshots)
        self.commands = []

    def snapshot(self):
        return list(self.snapshots.popleft())

    def answer(self, identity):
        self.commands.append(("answer", identity))

    def end(self, identity):
        self.commands.append(("end", identity))

    def close(self):
        self.commands.append(("close",))


class PcmCommands:
    def __init__(self):
        self.commands = []
        self.pending = b""

    def write(self, raw):
        self.commands.append(raw)
        self.pending = b"OK\r\n"
        return len(raw)

    def read(self, size):
        result, self.pending = self.pending, b""
        return result

    def close(self):
        pass


def incoming(identity, state=4):
    return CurrentCall(identity, 1, state, 0, 0, None)


def test_qmi_releases_only_owned_a_and_leaves_b_unanswered():
    a, active_a = incoming(1), incoming(1, 0)
    waiting_b, b, another_call = incoming(2, 5), incoming(2), incoming(3)
    voice = Voice(
        [(a,), (a,), (active_a, waiting_b), (active_a, waiting_b), (b,), (b,), (), (another_call,)]
    )
    port = PcmCommands()
    control = CallControl(ATChannel(port), voice=voice)
    token = control.poll().token
    control.answer(token)
    assert control.poll().token == token
    assert control.hangup(token) is None
    assert control.poll() is None
    assert control.poll() is None
    assert control.poll().identity == 3
    control.close()
    assert voice.commands == [("answer", 1), ("end", 1), ("close",)]
    assert not port.commands


def test_qmi_never_adopts_an_already_active_call():
    voice = Voice([(incoming(2, 0),)])
    control = CallControl(ATChannel(PcmCommands()), voice=voice)
    with pytest.raises(ModemError, match="Will not adopt"):
        control.poll()
    assert not voice.commands


def test_qmi_defers_pcm_unregister_until_waiting_peer_ends():
    a, active_a, waiting_b = incoming(1), incoming(1, 0), incoming(2, 5)
    voice = Voice(
        [
            (a,),
            (a,),
            (active_a,),
            (active_a,),
            (active_a, waiting_b),
            (waiting_b,),
            (waiting_b,),
            (waiting_b,),
            (),
        ]
    )
    port = PcmCommands()
    write = port.write

    def frames(command):
        count = write(command)
        if command == b"AT+CPCMFRM?\r":
            port.pending = b"+CPCMFRM: 0\r\nOK\r\n"
        if command == b"AT+CPCMREG?\r":
            port.pending = b"+CPCMREG: 1\r\nOK\r\n"
        return count

    port.write = frames
    control = CallControl(ATChannel(port), voice=voice)
    token = control.poll().token
    control.answer(token)
    control.enable_pcm(token)
    control.hangup(token)
    control.disable_pcm()
    assert control.poll() is None
    assert b"AT+CPCMREG=0\r" not in port.commands
    assert control.poll() is None
    assert port.commands.count(b"AT+CPCMREG=0\r") == 1


def test_qmi_pcm_disable_only_when_idle():
    port = PcmCommands()
    control = CallControl(ATChannel(port), voice=Voice([()]))
    control.disable_pcm()
    assert port.commands == [b"AT+CPCMREG=0\r"]


def test_qmi_requires_confirmation_without_repeating_selective_release(monkeypatch):
    monkeypatch.setattr("call_secretary.sim7600.time.sleep", lambda _: None)
    a, active = incoming(1), incoming(1, 0)
    voice = Voice([(a,), (a,)] + [(active,)] * 6)
    control = CallControl(ATChannel(PcmCommands()), voice=voice)
    token = control.poll().token
    control.answer(token)
    with pytest.raises(ModemError, match="did not confirm release"):
        control.hangup(token)
    assert voice.commands == [("answer", 1), ("end", 1)]


def test_close_without_voice_closes_at_channel():
    control = CallControl(ATChannel(PcmCommands()))
    control.close()
    assert control.channel.closed
