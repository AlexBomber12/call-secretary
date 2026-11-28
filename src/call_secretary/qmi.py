"""Bounded QMI voice transport for the dedicated USB SIM7600."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
from pathlib import Path
from typing import Any

from call_secretary.modem import ModemError
from call_secretary.serial_pcm import VoicePorts
from call_secretary.sim7600 import CurrentCall, parse_call

MAX_REPLY = 1024
SYS_CLASS = Path("/sys/class")
DEV = Path("/dev")


def qmi_device(ports: VoicePorts) -> Path:
    ports.validate()
    try:
        tty = Path(ports.control).resolve(strict=True).name
        control = (SYS_CLASS / "tty" / tty / "device").resolve(strict=True)
        usb = control.parent.parent
        props = subprocess.run(
            ["udevadm", "info", "--query=property", "--path", str(usb)],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout
        if "ID_MM_DEVICE_IGNORE=1" not in props.splitlines():
            raise ModemError("Dedicated QMI modem must be isolated from ModemManager")
        devices = []
        for node in (SYS_CLASS / "usbmisc").glob("cdc-wdm*"):
            interface = (node / "device").resolve()
            if interface.parent != usb:
                continue
            if (interface / "bInterfaceNumber").read_text().strip() == "05" and (
                interface / "driver"
            ).resolve().name == "qmi_wwan":
                devices.append(DEV / node.name)
    except (OSError, subprocess.SubprocessError):
        raise ModemError("Cannot identify the SIM7600 QMI interface") from None
    if len(devices) != 1:
        raise ModemError("Expected one QMI interface on the same SIM7600 as the PCM ports")
    return devices[0]


def device_identity(device: Path) -> tuple[int, int, int]:
    try:
        info = device.stat()
    except OSError:
        raise ModemError("SIM7600 QMI node is unavailable") from None
    if not stat.S_ISCHR(info.st_mode):
        raise ModemError("SIM7600 QMI node is not a character device")
    return info.st_dev, info.st_ino, int(getattr(info, "st_rdev", 0))


class QmiVoice:
    def __init__(self, ports: VoicePorts):
        self.device = qmi_device(ports)
        self.identity = device_identity(self.device)
        self.closed = False
        try:
            self.channel, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
        except (OSError, AttributeError):
            raise ModemError("QMI voice requires Linux packet sockets") from None
        try:
            self.channel.settimeout(22)
            self.process = subprocess.Popen(
                [
                    "/usr/bin/python3",
                    "-I",
                    str(Path(__file__).with_name("qmi_worker.py")),
                    str(child.fileno()),
                    os.fspath(self.device),
                    ":".join(map(str, self.identity)),
                ],
                env={"PATH": os.defpath},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(child.fileno(),),
            )
        except OSError:
            self.channel.close()
            raise ModemError("Cannot start QMI voice worker") from None
        finally:
            child.close()

    def _exchange(self, command: bytes) -> bytes:
        if self.closed:
            raise ModemError("QMI voice channel is closed")
        try:
            if device_identity(self.device) != self.identity:
                raise ModemError("SIM7600 QMI device changed")
            self.channel.sendall(command)
            reply = self.channel.recv(MAX_REPLY + 1)
            if not reply or len(reply) > MAX_REPLY:
                raise ModemError("QMI voice reply is unavailable")
            return reply
        except OSError:
            self.close()
            raise ModemError("QMI voice worker disconnected or timed out") from None

    def snapshot(self) -> list[CurrentCall]:
        try:
            lines: Any = json.loads(self._exchange(b"poll"))
            if not isinstance(lines, list) or len(lines) > 8:
                raise ValueError
            result = [parse_call(line) for line in lines]
            if len({call.identity for call in result}) != len(result):
                raise ValueError
            return result
        except (ValueError, AttributeError):
            raise ModemError("Invalid QMI call snapshot") from None

    def _action(self, operation: str, identity: int) -> None:
        if not 1 <= identity <= 255:
            raise ModemError("Invalid QMI call identifier")
        if self._exchange(f"{operation} {identity}".encode("ascii")) != b"ok":
            raise ModemError("QMI voice command failed")

    def answer(self, identity: int) -> None:
        self._action("answer", identity)

    def end(self, identity: int) -> None:
        self._action("end", identity)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.channel.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                raise ModemError("QMI voice worker could not be stopped") from None
