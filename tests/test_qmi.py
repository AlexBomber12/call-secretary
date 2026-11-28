import socket
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from call_secretary import qmi
from call_secretary.modem import ModemError


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    sys_class = tmp_path / "class"
    dev = tmp_path / "dev"
    radio = tmp_path / "usb-modem"
    control = radio / "interface-02" / "ttyUSB2"
    voice = radio / "interface-05"
    other = tmp_path / "other-modem" / "interface-04"
    for directory in (
        control,
        voice,
        other,
        sys_class / "usbmisc" / "cdc-wdm0",
        sys_class / "usbmisc" / "cdc-wdm2",
    ):
        directory.mkdir(parents=True)
    (voice / "bInterfaceNumber").write_text("05")
    aliases = {
        dev / "control": dev / "ttyUSB2",
        sys_class / "tty" / "ttyUSB2" / "device": control,
        sys_class / "usbmisc" / "cdc-wdm0" / "device": voice,
        sys_class / "usbmisc" / "cdc-wdm2" / "device": other,
        voice / "driver": tmp_path / "qmi_wwan",
    }
    resolve = Path.resolve

    def resolve_path(path, *, strict=False):
        if path in aliases:
            return aliases[path]
        return resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_path)
    monkeypatch.setattr(qmi, "SYS_CLASS", sys_class)
    monkeypatch.setattr(qmi, "DEV", dev)
    command = Mock(return_value=SimpleNamespace(stdout="ID_MM_DEVICE_IGNORE=1\n"))
    monkeypatch.setattr(qmi.subprocess, "run", command)
    return SimpleNamespace(
        ports=SimpleNamespace(validate=Mock(), control=str(dev / "control")),
        dev=dev,
        voice=voice,
        aliases=aliases,
        command=command,
        sys_class=sys_class,
    )


@pytest.mark.parametrize(
    "mode", ["ok", "missing", "driver", "ignored", "udev_error", "os_error", "duplicate"]
)
def test_discover_qmi_only_for_verified_dedicated_modem(sysfs, mode):
    if mode == "ignored":
        sysfs.command.return_value.stdout = "ID_MM_DEVICE_IGNORE=0\n"
    elif mode == "udev_error":
        sysfs.command.side_effect = subprocess.TimeoutExpired("udevadm", 2)
    elif mode == "os_error":
        (sysfs.voice / "bInterfaceNumber").unlink()
    elif mode == "missing":
        (sysfs.voice / "bInterfaceNumber").write_text("02")
    elif mode == "driver":
        sysfs.aliases[sysfs.voice / "driver"] = Path("other")
    elif mode == "duplicate":
        extra = sysfs.sys_class / "usbmisc" / "cdc-wdm3"
        extra.mkdir()
        sysfs.aliases[extra / "device"] = sysfs.voice
    if mode == "ok":
        assert qmi.qmi_device(sysfs.ports) == sysfs.dev / "cdc-wdm0"
    else:
        with pytest.raises(ModemError):
            qmi.qmi_device(sysfs.ports)
    sysfs.ports.validate.assert_called_once_with()


@pytest.mark.parametrize("mode", ["missing", "file", "char"])
def test_qmi_device_stat_checks(mode):
    device = Mock(spec=Path)
    if mode == "missing":
        device.stat.side_effect = OSError
    else:
        device.stat.return_value = SimpleNamespace(
            st_mode=stat.S_IFCHR if mode == "char" else stat.S_IFREG, st_dev=1, st_ino=2, st_rdev=3
        )
    if mode == "char":
        assert qmi.device_identity(device) == (1, 2, 3)
    else:
        with pytest.raises(ModemError):
            qmi.device_identity(device)


@pytest.fixture
def sockets(monkeypatch):
    device = Path("/dev/cdc-wdm0")
    monkeypatch.setattr(qmi, "qmi_device", Mock(return_value=device))
    identity = Mock(return_value=(1, 2, 3))
    monkeypatch.setattr(qmi, "device_identity", identity)
    parent, child, process = Mock(), Mock(), Mock()
    child.fileno.return_value = 44
    parent.recv.return_value = b'["+CLCC: 1,1,4,0,0"]'
    sockpair = Mock(return_value=(parent, child))
    monkeypatch.setattr(socket, "SOCK_SEQPACKET", 5, raising=False)
    monkeypatch.setattr(socket, "socketpair", sockpair)
    launch = Mock(return_value=process)
    monkeypatch.setattr(subprocess, "Popen", launch)
    return SimpleNamespace(
        parent=parent,
        child=child,
        process=process,
        identity=identity,
        sockpair=sockpair,
        launch=launch,
    )


@pytest.mark.parametrize("mode", ["ok", "socket", "launch"])
def test_qmi_worker_launch_is_scoped_and_closes_child_socket(sockets, mode):
    if mode == "socket":
        sockets.sockpair.side_effect = OSError
    if mode == "launch":
        sockets.launch.side_effect = OSError
    if mode != "ok":
        with pytest.raises(ModemError):
            qmi.QmiVoice(Mock())
        if mode == "launch":
            sockets.parent.close.assert_called_once_with()
            sockets.child.close.assert_called_once_with()
        return
    transport = qmi.QmiVoice(Mock())
    assert transport.snapshot()[0].identity == 1
    args, kwargs = sockets.launch.call_args
    assert args[0][0] == "/usr/bin/python3"
    assert args[0][-2:] == [str(transport.device), "1:2:3"]
    assert kwargs["pass_fds"] == (44,)
    sockets.child.close.assert_called_once_with()
    sockets.parent.recv.return_value = b"ok"
    transport.answer(1)
    transport.end(1)
    assert [c.args[0] for c in sockets.parent.sendall.call_args_list] == [
        b"poll",
        b"answer 1",
        b"end 1",
    ]
    transport.close()
    transport.close()
    sockets.parent.close.assert_called_once_with()
    with pytest.raises(ModemError, match="closed"):
        transport.snapshot()


@pytest.mark.parametrize(
    "reply", [b"", b"x" * 1025, b"x", b"null", b"[1]", b'["+CLCC: 1,1,4,0,0","+CLCC: 1,1,4,0,0"]']
)
def test_qmi_invalid_snapshot_is_refused(sockets, reply):
    transport = qmi.QmiVoice(Mock())
    sockets.parent.recv.return_value = reply
    with pytest.raises(ModemError):
        transport.snapshot()


def test_qmi_changed_device_disconnect_and_rejected_action(sockets):
    transport = qmi.QmiVoice(Mock())
    sockets.identity.return_value = (2, 2, 3)
    with pytest.raises(ModemError, match="changed"):
        transport.end(1)
    sockets.parent.sendall.assert_not_called()
    sockets.identity.return_value = (1, 2, 3)
    with pytest.raises(ModemError, match="identifier"):
        transport.end(0)
    with pytest.raises(ModemError, match="command failed"):
        transport.end(1)
    sockets.parent.recv.side_effect = TimeoutError
    with pytest.raises(ModemError, match="disconnected or timed out"):
        transport.snapshot()
    assert transport.closed


@pytest.mark.parametrize("reaped", [True, False])
def test_qmi_worker_bounded_cleanup(sockets, reaped):
    transport = qmi.QmiVoice(Mock())
    timeout = subprocess.TimeoutExpired("worker", 5)
    sockets.process.wait.side_effect = [timeout, 0 if reaped else timeout]
    if reaped:
        transport.close()
    else:
        with pytest.raises(ModemError, match="could not be stopped"):
            transport.close()
    sockets.process.kill.assert_called_once_with()
