"""Native libqmi side of the private voice channel, run under system Python."""

from __future__ import annotations

import importlib
import json
import os
import re
import socket
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


def operation(glib: Any, start: Callable[..., Any], finish: Callable[..., Any]) -> Any:
    loop = glib.MainLoop()
    outcome: list[Any] = []

    def ready(_source: Any, result: Any, *_: Any) -> None:
        try:
            outcome.append(finish(result))
        except Exception as error:
            outcome.append(error)
        loop.quit()

    start(ready)
    if not outcome:
        loop.run()
    value = outcome[0]
    if isinstance(value, Exception):
        raise value
    return value


def same_device(device: str, expected: str) -> None:
    info = os.stat(device)
    if ":".join(map(str, (info.st_dev, info.st_ino, int(getattr(info, "st_rdev", 0))))) != expected:
        raise ValueError("QMI device changed")


@contextmanager
def voice_client(qmi: Any, gio: Any, glib: Any, path: str, expected: str) -> Iterator[Any]:
    same_device(path, expected)
    device = operation(
        glib,
        lambda cb: qmi.Device.new(gio.File.new_for_path(path), None, cb),
        qmi.Device.new_finish,
    )
    operation(
        glib,
        lambda cb: device.open(qmi.DeviceOpenFlags.NONE, 5, None, cb),
        device.open_finish,
    )
    try:
        same_device(path, expected)
        client = operation(
            glib,
            lambda cb: device.allocate_client(qmi.Service.VOICE, qmi.CID_NONE, 5, None, cb),
            device.allocate_client_finish,
        )
        try:
            yield client
        finally:
            operation(
                glib,
                lambda cb: device.release_client(
                    client, qmi.DeviceReleaseClientFlags.RELEASE_CID, 2, None, cb
                ),
                device.release_client_finish,
            )
    finally:
        operation(glib, lambda cb: device.close_async(2, None, cb), device.close_finish)


def field(output: Any, getter: str, qmi: Any, glib: Any) -> list[Any]:
    try:
        rows: list[Any] = getattr(output, getter)() or []
    except glib.Error as error:
        if not error.matches(qmi.core_error_quark(), qmi.CoreError.TLVNOTFOUND):
            raise
        return []
    return rows


def call_info(client: Any, qmi: Any, glib: Any) -> dict[int, tuple[int, int, int, int, str | None]]:
    output = operation(
        glib,
        lambda cb: client.get_all_call_info(None, 6, None, cb),
        client.get_all_call_info_finish,
    )
    output.get_result()
    states = {
        qmi.VoiceCallState.CONVERSATION: 0,
        qmi.VoiceCallState.HOLD: 1,
        qmi.VoiceCallState.ORIGINATION: 2,
        qmi.VoiceCallState.ALERTING: 3,
        qmi.VoiceCallState.INCOMING: 4,
        qmi.VoiceCallState.WAITING: 5,
    }
    numbers = {
        row.id: row.type
        for row in field(output, "get_remote_party_number", qmi, glib)
        if row.presentation_indicator == qmi.VoicePresentation.ALLOWED
        and isinstance(row.type, str)
        and re.fullmatch(r"\+?[0-9]{3,20}", row.type)
    }
    calls: dict[int, tuple[int, int, int, int, str | None]] = {}
    for row in output.get_call_information() or []:
        if row.state == qmi.VoiceCallState.END:
            continue
        if row.id in calls or not 1 <= row.id <= 255 or len(calls) >= 8:
            raise ValueError("Invalid QMI call list")
        direction = 1 if row.direction == qmi.VoiceCallDirection.MT else 0
        mode = 0 if row.type in {qmi.VoiceCallType.VOICE, qmi.VoiceCallType.VOICE_IP} else 9
        calls[row.id] = (
            direction,
            states.get(row.state, 6),
            mode,
            int(bool(row.multipart_indicator)),
            numbers.get(row.id),
        )
    return calls


def snapshot_lines(calls: dict[int, tuple[int, int, int, int, str | None]]) -> bytes:
    lines = []
    for identity, (direction, state, mode, multiparty, number) in calls.items():
        line = f"+CLCC: {identity},{direction},{state},{mode},{multiparty}"
        if number is not None:
            line += f',"{number}",129'
        lines.append(line)
    return json.dumps(lines).encode("ascii")


def serve(
    channel: socket.socket, client: Any, qmi: Any, glib: Any, path: str, expected: str
) -> None:
    owned: int | None = None
    owned_number: str | None = None
    while packet := channel.recv(64):
        same_device(path, expected)
        calls = call_info(client, qmi, glib)
        if owned is not None:
            current = calls.get(owned)
            if current is None or (owned_number and current[4] and owned_number != current[4]):
                owned, owned_number = None, None
            elif current[4] is not None:
                owned_number = current[4]
        if packet == b"poll":
            channel.sendall(snapshot_lines(calls))
            continue
        command = re.fullmatch(rb"(answer|end) ([1-9][0-9]{0,2})", packet)
        if command is None:
            raise ValueError("Invalid QMI worker command")
        identity = int(command[2])
        call = calls.get(identity)
        answering = command[1] == b"answer"
        state = 4 if answering else 0
        if call is None or call[:4] != (1, state, 0, 0):
            raise ValueError("Expected incoming voice call not available")
        if answering:
            if owned is not None or len(calls) != 1:
                raise ValueError("Ambiguous QMI answer")
            request = qmi.MessageVoiceAnswerCallInput.new()
            start, finish = client.answer_call, client.answer_call_finish
        else:
            if owned != identity:
                raise ValueError("Refusing to end an unowned QMI call")
            request = qmi.MessageVoiceEndCallInput.new()
            start, finish = client.end_call, client.end_call_finish
        request.set_call_id(identity)
        same_device(path, expected)
        operation(
            glib, lambda cb, bound=start, msg=request: bound(msg, 6, None, cb), finish
        ).get_result()
        owned = identity if answering else None
        owned_number = call[4] if answering else None
        channel.sendall(b"ok")


def main() -> None:
    fd, path, identity = sys.argv[1:]
    with socket.socket(fileno=int(fd)) as channel:
        gi = importlib.import_module("gi")
        gi.require_version("Qmi", "1.0")
        qmi = importlib.import_module("gi.repository.Qmi")
        gio = importlib.import_module("gi.repository.Gio")
        glib = importlib.import_module("gi.repository.GLib")
        with voice_client(qmi, gio, glib, path, identity) as client:
            serve(channel, client, qmi, glib, path, identity)


if __name__ == "__main__":
    main()
