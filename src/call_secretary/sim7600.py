"""Offline-tested SIM7600 control core; hardware-gated opener/service are in phone.py."""

from __future__ import annotations

import csv
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Protocol

from call_secretary.modem import ModemError
from call_secretary.routing import Incoming

INDEXED_RELEASE = {index: f"AT+CHLD=1{index}" for index in range(1, 10)}
RESPONSE_PREFIXES = {
    "AT+CLCC": "+CLCC:",
    "AT+CPCMFRM?": "+CPCMFRM:",
    "AT+CPCMREG?": "+CPCMREG:",
}
COMMANDS = frozenset(
    {
        "AT",
        "AT+CLCC=0",
        "ATA",
        "AT+CHUP",
        "AT+CPCMREG=0",
        "AT+CPCMREG=1",
        *INDEXED_RELEASE.values(),
        *RESPONSE_PREFIXES,
    }
)
TERMINAL = frozenset({"NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE"})


class CommandRejected(ModemError):
    """A definite modem rejection; unlike a timeout, the outcome is known."""


class SerialPort(Protocol):
    @property
    def in_waiting(self) -> int: ...
    def read(self, size: int) -> bytes: ...
    def write(self, data: bytes) -> int: ...
    def close(self) -> None: ...
    def fileno(self) -> int: ...


@dataclass(frozen=True)
class CurrentCall:
    identity: int
    direction: int
    state: int
    mode: int
    multiparty: int
    number: str | None = field(repr=False)


class VoiceCalls(Protocol):
    def snapshot(self) -> list[CurrentCall]: ...
    def answer(self, identity: int) -> None: ...
    def end(self, identity: int) -> None: ...
    def close(self) -> None: ...


def parse_call(line: str) -> CurrentCall:
    try:
        if not line.startswith("+CLCC:"):
            raise ValueError
        values = next(csv.reader([line[6:].strip()], skipinitialspace=True, strict=True))
        if len(values) not in {5, 7, 8}:
            raise ValueError
        identity, direction, state, mode, multiparty = (int(n) for n in values[:5])
        if (
            not 1 <= identity <= 255
            or direction not in {0, 1}
            or state not in range(7)
            or mode not in {0, 1, 2, 9}
            or multiparty not in {0, 1}
        ):
            raise ValueError
        number = None
        if len(values) >= 7:
            address_type = int(values[6])
            if not 0 <= address_type <= 255:
                raise ValueError
            candidate = values[5]
            if address_type == 145 and candidate.isascii() and candidate.isdecimal():
                candidate = "+" + candidate
            if re.fullmatch(r"\+?[0-9]{3,20}", candidate):
                number = candidate
        return CurrentCall(identity, direction, state, mode, multiparty, number)
    except (ValueError, csv.Error):
        raise ModemError("Malformed current-call metadata") from None


class ATChannel:
    """One transaction owner; the supplied serial endpoint needs a bounded read timeout."""

    def __init__(self, port: SerialPort, *, clock: Callable[[], float] = time.monotonic):
        self._port, self._clock = port, clock
        self._lock = threading.RLock()
        self._buffer = bytearray()
        self._events: deque[str] = deque()
        self._bytes_read = 0
        self.closed = False
        self._claimed = False

    def fileno(self) -> int:
        return self._port.fileno()

    def close(self) -> None:
        with self._lock:
            if not self.closed:
                self.closed = True
                self._buffer.clear()
                try:
                    self._port.close()
                except Exception:
                    raise ModemError("Cannot close selected modem channel") from None

    def events(self) -> list[str]:
        with self._lock:
            result = list(self._events)
            self._events.clear()
            return result

    def _event(self, line: str) -> None:
        if len(self._events) >= 32:
            raise ModemError("Bounded modem event queue exceeded")
        self._events.append(line)

    def _line(self, deadline: float) -> str:
        while self._clock() < deadline:
            delimiter = re.search(rb"[\r\n]", self._buffer)
            if delimiter:
                raw = bytes(self._buffer[: delimiter.start()])
                del self._buffer[: delimiter.end()]
                if len(raw) > 1024:
                    raise ModemError("Modem line exceeds size limit")
                return raw.decode("ascii").strip()
            raw = self._port.read(4096)
            self._bytes_read += len(raw)
            if len(raw) > 4096 or len(self._buffer) + len(raw) > 4096 or self._bytes_read > 16384:
                raise ModemError("Modem response exceeds size limit")
            self._buffer.extend(raw)
        raise ModemError("Modem command outcome is indeterminate")

    def execute(self, command: str, *, timeout: float = 3) -> tuple[str, ...]:
        with self._lock:
            if self.closed:
                raise ModemError("Modem channel is closed")
            if command not in COMMANDS or not math.isfinite(timeout) or not 0 < timeout <= 120:
                raise ModemError("Unsupported modem command or timeout")
            try:
                data = (command + "\r").encode("ascii")
                if self._port.write(data) != len(data):
                    raise ModemError("Modem command write is incomplete")
                deadline = self._clock() + timeout
                self._bytes_read = 0
                lines: list[str] = []
                prefix = RESPONSE_PREFIXES.get(command)
                while True:
                    line = self._line(deadline)
                    if not line or line == command:
                        continue
                    if line == "OK":
                        return tuple(lines)
                    if line == "ERROR" or line.startswith(("+CME ERROR:", "+CMS ERROR:")):
                        if lines:
                            raise ModemError("Modem rejected a partial snapshot")
                        raise CommandRejected("Modem rejected the command")
                    if line in TERMINAL:
                        self._event(line)
                        if command == "ATA":
                            raise CommandRejected("Incoming call is no longer answerable")
                    elif prefix and line.startswith(prefix):
                        lines.append(line)
                    else:
                        self._event(line)
            except CommandRejected:
                raise
            except BaseException as exc:
                try:
                    self.close()
                except Exception:
                    pass
                if not isinstance(exc, Exception):
                    raise
                raise ModemError("Modem command outcome is indeterminate; channel closed") from None


@dataclass(frozen=True)
class ObservedCall:
    """Logical call with its last known caller, distinct from optional snapshot metadata."""

    token: str
    identity: int
    state: int
    number: str | None = field(repr=False)

    def incoming(self, ingress_id: str) -> Incoming:
        # CLCC reports the caller, never the original called family number.
        return Incoming(ingress_id, self.number)


class CallControl:
    def __init__(self, channel: ATChannel, *, voice: VoiceCalls | None = None):
        self.channel, self._voice = channel, voice
        self._current: ObservedCall | None = None
        self._owned = False
        self._other_call = False
        self._waiting_ids: set[int] = set()
        self._pcm_registered = False
        with channel._lock:
            if channel._claimed:
                raise ModemError("A controller already owns this modem channel")
            channel._claimed = True
            try:
                # Avoid mixing automatic CLCC notifications with a requested snapshot.
                if voice is None:
                    channel.execute("AT+CLCC=0")
            except ModemError:
                channel.close()
                raise

    def poll(self) -> ObservedCall | None:
        with self.channel._lock:
            try:
                return self._poll()
            except ModemError:
                self._forget_call()
                raise

    def _forget_call(self) -> None:
        self._current, self._owned, self._other_call = None, False, False

    def _snapshot(self) -> tuple[list[CurrentCall], list[str], bool]:
        if self._voice is not None:
            self.channel.events()  # Discard AT audio-channel indications in QMI mode.
            return self._voice.snapshot(), [], False
        retried = False
        retries_left = 3 if self._current is None else 1
        while True:
            try:
                response = self.channel.execute("AT+CLCC")
            except CommandRejected:
                if retries_left == 0:
                    raise
                # A clean rejection preserves framing. Give the modem time
                # to complete its transition before reading another snapshot.
                retries_left -= 1
                retried = True
                time.sleep(0.5)
            else:
                break
        return [parse_call(line) for line in response], self.channel.events(), retried

    def close(self) -> None:
        with self.channel._lock:
            try:
                if self._voice is not None:
                    self._voice.close()
            finally:
                self.channel.close()

    def _poll(self, *, released_index: int | None = None) -> ObservedCall | None:
        calls, hints, retried = self._snapshot()
        if self._voice is not None:
            self._waiting_ids.intersection_update(row.identity for row in calls)
        ended_hint = any(
            line in TERMINAL or (line.startswith("VOICE CALL") and "END" in line) for line in hints
        )
        if not calls:
            self._forget_call()
            if self._pcm_registered:
                self._unregister_pcm()
            return None
        if len(calls) == 1:
            call = calls[0]
            if call.identity in self._waiting_ids and call.state in {4, 5}:
                self._forget_call()
                return None
        else:
            active = [row for row in calls if row.state == 0]
            waiting = [
                row
                for row in calls
                if row.state in {4, 5}
                and row.direction == 1
                and row.mode == 0
                and not row.multiparty
            ]
            if (
                len(calls) != 2
                or len(active) != 1
                or len(waiting) != 1
                or active[0].identity == waiting[0].identity
            ):
                raise ModemError("Cannot distinguish an active call and one waiting caller")
            call = active[0]
        if call.direction != 1 or call.mode != 0 or call.multiparty:
            raise ModemError("Not a supported incoming voice call")
        if call.state == 5 and released_index is not None and call.identity != released_index:
            # A different voice call can stay waiting after the owned call ends.
            return None
        if call.state not in {0, 4}:
            raise ModemError("Not a supported incoming voice call")
        previous = self._current
        changed_caller = bool(
            previous and previous.number and call.number and previous.number != call.number
        )
        if call.state == 0:
            ringing_hint = any(
                line == "RING" or line.startswith(("+CRING:", "+CCWA:")) for line in hints
            )
            begin_hint = any(line.startswith("VOICE CALL") and "BEGIN" in line for line in hints)
            if (retried and (ended_hint or ringing_hint or begin_hint)) or (
                ended_hint and (ringing_hint or begin_hint)
            ):
                raise ModemError("Cannot confirm call continuity after a boundary indication")
            if (
                previous is None
                or previous.identity != call.identity
                or not self._owned
                or changed_caller
            ):
                raise ModemError("Will not adopt an existing active call")
            # Once a second call has been observed, keep using indexed release for this token.
            self._other_call |= len(calls) > 1 or ringing_hint
            if self._voice is not None:
                self._waiting_ids.update(
                    row.identity for row in calls if row.identity != call.identity
                )
        elif (
            previous is None
            or previous.identity != call.identity
            or previous.state == 0
            or ended_hint
            or changed_caller
        ):
            self._current = ObservedCall(str(uuid.uuid4()), call.identity, 4, call.number)
            self._owned = self._other_call = False
        assert self._current is not None
        self._current = replace(
            self._current, state=call.state, number=call.number or self._current.number
        )
        return self._current

    def _check(self, token: str) -> ObservedCall:
        current = self.poll()
        if current is None or current.token != token:
            raise ModemError("Stale or ended call token")
        return current

    def answer(self, token: str) -> None:
        with self.channel._lock:
            current = self._check(token)
            if current.state != 4 or self._owned:
                raise ModemError("Call is already answered")
            if self._voice is None:
                self.channel.execute("ATA")
            else:
                self._voice.answer(current.identity)
            self._owned = True

    def enable_pcm(self, token: str) -> None:
        with self.channel._lock:
            if self._check(token).state != 0:
                raise ModemError("PCM requires the confirmed active call")
            formats = self.channel.execute("AT+CPCMFRM?")
            if not any(re.fullmatch(r"\+CPCMFRM:\s*0", line) for line in formats):
                raise ModemError("Expected SIM7600 PCM at 8 kHz")
            # Starting USB audio can take longer than regular AT commands.
            self._pcm_registered = self._voice is not None
            self.channel.execute("AT+CPCMREG=1", timeout=8)
            deadline = time.monotonic() + 8
            for _ in range(6):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                states = self.channel.execute("AT+CPCMREG?", timeout=remaining)
                if any(re.fullmatch(r"\+CPCMREG:\s*1", line) for line in states):
                    self._check(token)
                    return
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
            raise ModemError("SIM7600 PCM activation did not confirm")

    def _unregister_pcm(self) -> None:
        self.channel.execute("AT+CPCMREG=0")
        self._pcm_registered = False

    def disable_pcm(self) -> None:
        with self.channel._lock:
            if self._voice is not None:
                if not self._voice.snapshot():
                    self._unregister_pcm()
                return
            if self.poll() is not None:
                raise ModemError("PCM stop requires an idle modem")
            self.channel.execute("AT+CPCMREG=0")

    def hangup(self, token: str) -> ObservedCall | None:
        with self.channel._lock:
            current = self._check(token)
            if current.state != 0:
                raise ModemError("Cannot release a call before confirming it is active")
            if self._voice is not None:
                self._voice.end(current.identity)
                self._forget_call()
                for _ in range(5):
                    calls = self._voice.snapshot()
                    if all(row.identity != current.identity for row in calls):
                        self._waiting_ids.update(
                            row.identity for row in calls if row.state in {4, 5}
                        )
                        return None
                    time.sleep(0.2)
                raise ModemError("QMI did not confirm release of the owned call")
            released_index = current.identity if self._other_call else None
            command = (
                INDEXED_RELEASE.get(released_index) if released_index is not None else "AT+CHUP"
            )
            if command is None:
                raise ModemError("Cannot release this call by index while another call may exist")
            self.channel.execute(command)
            self._forget_call()
            if released_index is not None:
                return self._poll(released_index=released_index)
            return self.poll()
