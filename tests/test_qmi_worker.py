import runpy
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from call_secretary import qmi_worker as worker


class Error(Exception):
    def __init__(self, field_missing=False):
        self.field_missing = field_missing

    def matches(self, quark, code):
        return self.field_missing


@pytest.fixture
def native():
    glib = NS(MainLoop=Mock(), Error=Error)
    qmi = NS(
        VoiceCallState=NS(
            CONVERSATION=3,
            HOLD=5,
            ORIGINATION=1,
            ALERTING=4,
            INCOMING=2,
            WAITING=7,
            END=9,
            DISCONNECTING=8,
        ),
        VoiceCallDirection=NS(MT=2),
        VoiceCallType=NS(VOICE=0, VOICE_IP=2),
        VoicePresentation=NS(ALLOWED=0),
        CoreError=NS(TLVNOTFOUND=5),
        core_error_quark=lambda: 1,
        Device=NS(),
        Service=NS(VOICE=9),
        CID_NONE=0,
        DeviceOpenFlags=NS(NONE=0),
        DeviceReleaseClientFlags=NS(RELEASE_CID=1),
        MessageVoiceAnswerCallInput=NS(new=Mock(return_value=Mock())),
        MessageVoiceEndCallInput=NS(new=Mock(return_value=Mock())),
    )
    return qmi, glib


def immediate(value):
    return lambda *args: args[-1](None, value)


def test_native_operation_works_with_immediate_and_deferred_callbacks(native):
    _, glib = native
    assert worker.operation(glib, immediate("ready"), str) == "ready"
    callbacks = []
    glib.MainLoop.return_value.run.side_effect = lambda: callbacks[0](None, 3)
    assert worker.operation(glib, callbacks.append, int) == 3
    with pytest.raises(ValueError):
        worker.operation(glib, immediate("invalid int"), int)


def test_native_device_identity_is_rechecked(monkeypatch):
    monkeypatch.setattr(worker.os, "stat", Mock(return_value=NS(st_dev=1, st_ino=2, st_rdev=3)))
    worker.same_device("/dev/cdc-wdm0", "1:2:3")
    with pytest.raises(ValueError, match="changed"):
        worker.same_device("/dev/cdc-wdm0", "1:2:4")


@pytest.mark.parametrize("failed", [False, True])
def test_native_voice_client_releases_and_closes(native, monkeypatch, failed):
    qmi, glib = native
    client = object()
    device = Mock()
    device.open.side_effect = immediate(True)
    device.open_finish.side_effect = bool
    device.allocate_client.side_effect = immediate(client)
    device.allocate_client_finish.side_effect = lambda value: value
    device.release_client.side_effect = immediate(True)
    device.close_async.side_effect = immediate(True)
    qmi.Device.new = immediate(device)
    qmi.Device.new_finish = lambda value: value
    same = Mock()
    monkeypatch.setattr(worker, "same_device", same)
    gio = NS(File=NS(new_for_path=str))
    if failed:
        with pytest.raises(ValueError), worker.voice_client(qmi, gio, glib, "device", "1:2:3"):
            raise ValueError
    else:
        with worker.voice_client(qmi, gio, glib, "device", "1:2:3") as allocated:
            assert allocated is client
    assert same.call_count == 2
    device.release_client_finish.assert_called_once_with(True)
    device.close_finish.assert_called_once_with(True)


def make_call(ident, state=2, kind=2, direction=2, multiparty=False):
    return NS(id=ident, state=state, type=kind, direction=direction, multipart_indicator=multiparty)


def test_native_status_preserves_only_disclosed_valid_caller_numbers(native):
    qmi, glib = native
    output = Mock()
    output.get_call_information.return_value = [
        make_call(1, 3),
        make_call(2, 7),
        make_call(3, 9),
        make_call(4, 8, kind=7, direction=1, multiparty=True),
        make_call(5),
    ]
    output.get_remote_party_number.return_value = [
        NS(id=1, presentation_indicator=0, type="+39000000421"),
        NS(id=2, presentation_indicator=1, type="+39000000422"),
        NS(id=4, presentation_indicator=0, type=34),
        NS(id=5, presentation_indicator=0, type="invalid"),
    ]
    client = NS(get_all_call_info=immediate(output), get_all_call_info_finish=lambda value: value)
    rows = worker.call_info(client, qmi, glib)
    assert rows == {
        1: (1, 0, 0, 0, "+39000000421"),
        2: (1, 5, 0, 0, None),
        4: (0, 6, 9, 1, None),
        5: (1, 4, 0, 0, None),
    }
    data = worker.snapshot_lines(rows)
    assert b"+39000000421" in data and b"+39000000422" not in data
    assert b"+CLCC: 2,1,5,0,0" in data


@pytest.mark.parametrize(
    "rows", [[make_call(1), make_call(1)], [make_call(0)], [make_call(i) for i in range(1, 10)]]
)
def test_native_refuses_invalid_call_info(native, rows):
    qmi, glib = native
    output = NS(
        get_result=Mock(), get_call_information=lambda: rows, get_remote_party_number=lambda: None
    )
    client = NS(get_all_call_info=immediate(output), get_all_call_info_finish=lambda value: value)
    with pytest.raises(ValueError, match="Invalid QMI call list"):
        worker.call_info(client, qmi, glib)


def test_missing_optional_qmi_field_is_distinct_from_transport_failure(native):
    qmi, glib = native
    output = Mock()
    output.get_call_information.side_effect = Error(field_missing=True)
    assert worker.field(output, "get_call_information", qmi, glib) == []
    output.get_call_information.side_effect = Error()
    with pytest.raises(Error):
        worker.field(output, "get_call_information", qmi, glib)


RINGING = (1, 4, 0, 0, None)
ACTIVE = (1, 0, 0, 0, None)
WAITING = (1, 5, 0, 0, None)


def test_worker_answers_and_ends_one_id_without_touching_waiting_peer(native, monkeypatch):
    qmi, glib = native
    channel = Mock()
    channel.recv.side_effect = [b"poll", b"answer 1", b"end 1", b""]
    response = Mock()
    client = NS(
        answer_call=immediate(response),
        answer_call_finish=lambda value: value,
        end_call=immediate(response),
        end_call_finish=lambda value: value,
    )
    monkeypatch.setattr(worker, "same_device", Mock())
    snapshots = Mock(side_effect=[{1: RINGING}, {1: RINGING}, {1: ACTIVE, 2: WAITING}])
    monkeypatch.setattr(worker, "call_info", snapshots)
    worker.serve(channel, client, qmi, glib, "path", "identity")
    qmi.MessageVoiceAnswerCallInput.new.return_value.set_call_id.assert_called_once_with(1)
    qmi.MessageVoiceEndCallInput.new.return_value.set_call_id.assert_called_once_with(1)
    assert [c.args[0] for c in channel.sendall.call_args_list] == [
        b'["+CLCC: 1,1,4,0,0"]',
        b"ok",
        b"ok",
    ]


@pytest.mark.parametrize(
    "commands, snapshots, message",
    [
        ([b"unknown"], [{}], "Invalid QMI worker command"),
        ([b"answer 1"], [{}], "Expected incoming"),
        ([b"answer 1"], [{1: WAITING}], "Expected incoming"),
        ([b"answer 1"], [{1: RINGING, 2: WAITING}], "Ambiguous"),
        ([b"answer 1", b"answer 1"], [{1: RINGING}, {1: RINGING}], "Ambiguous"),
        ([b"end 1"], [{1: ACTIVE}], "unowned"),
        (
            [b"answer 1", b"poll", b"end 1"],
            [{1: RINGING}, {1: (*ACTIVE[:4], "+39000000012")}, {1: (*ACTIVE[:4], "+39000000013")}],
            "unowned",
        ),
        ([b"answer 1", b"poll", b"end 1"], [{1: RINGING}, {}, {1: ACTIVE}], "unowned"),
    ],
)
def test_worker_refuses_ambiguous_or_unowned_actions(
    native, monkeypatch, commands, snapshots, message
):
    qmi, glib = native
    channel = Mock()
    channel.recv.side_effect = commands
    response = Mock()
    client = NS(answer_call=immediate(response), answer_call_finish=lambda value: value)
    monkeypatch.setattr(worker, "same_device", Mock())
    monkeypatch.setattr(worker, "call_info", Mock(side_effect=snapshots))
    with pytest.raises(ValueError, match=message):
        worker.serve(channel, client, qmi, glib, "path", "identity")
    qmi.MessageVoiceEndCallInput.new.assert_not_called()


def test_command_entry_uses_exact_device_and_private_socket(monkeypatch):
    channel = Mock()
    channel.__enter__ = Mock(return_value=channel)
    channel.__exit__ = Mock()
    monkeypatch.setattr(worker.socket, "socket", Mock(return_value=channel))
    gi, qmi, gio, glib = Mock(), Mock(), Mock(), Mock()
    modules = {
        "gi": gi,
        "gi.repository.Qmi": qmi,
        "gi.repository.Gio": gio,
        "gi.repository.GLib": glib,
    }
    importer = Mock(side_effect=modules.__getitem__)
    monkeypatch.setattr(worker, "importlib", NS(import_module=importer))
    client = object()
    opening = Mock()
    opening.return_value.__enter__ = Mock(return_value=client)
    opening.return_value.__exit__ = Mock()
    monkeypatch.setattr(worker, "voice_client", opening)
    serve = Mock()
    monkeypatch.setattr(worker, "serve", serve)
    monkeypatch.setattr(sys, "argv", ["worker", "8", "/dev/cdc-wdm0", "1:2:3"])
    worker.main()
    gi.require_version.assert_called_once_with("Qmi", "1.0")
    opening.assert_called_once_with(qmi, gio, glib, "/dev/cdc-wdm0", "1:2:3")
    serve.assert_called_once_with(channel, client, qmi, glib, "/dev/cdc-wdm0", "1:2:3")


def test_packaged_worker_entry_is_executable(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["qmi_worker.py"])
    with pytest.raises(ValueError):
        runpy.run_path(worker.__file__, run_name="__main__")
