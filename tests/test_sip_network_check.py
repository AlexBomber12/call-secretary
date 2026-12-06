import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


def test_probe_has_only_the_explicit_external_network() -> None:
    config = yaml.safe_load((DEPLOY / "compose.sip-check.yaml").read_text())
    service = config["services"]["sip-check"]
    assert set(config["services"]) == {"sip-check"}
    assert config["networks"]["vodafone"]["external"] is True
    assert set(service["networks"]) == {"vodafone"}
    assert "${SIP_LAN_IP:?" in service["networks"]["vodafone"]["ipv4_address"]
    assert "${SIP_LAN_MAC:?" in service["networks"]["vodafone"]["mac_address"]
    assert not ({"devices", "ports", "privileged", "env_file", "secrets"} & service.keys())
    assert service["cap_drop"] == ["ALL"]
    assert service["read_only"]
    assert service["volumes"] == ["./sip-network-check.sh:/check.sh:ro"]


@pytest.mark.parametrize("scenario,ok", [("pass", True), ("empty", False), ("missing-a", False)])
def test_resolve_current_sip_targets(tmp_path: Path, scenario: str, ok: bool) -> None:
    lookup = tmp_path / "nslookup"
    lookup.write_bytes(
        b"#!/bin/sh\n"
        b'[ "$3" = 192.0.2.53 ] || exit 9\n'
        b'case "$1/$2" in\n'
        b"  -type=SRV/_sip._udp.proxy.example.)\n"
        b'    [ "$SCENARIO" != empty ] || exit 0\n'
        b'    echo "proxy service = 10 5 5060 first.example"\n'
        b'    echo "proxy service = 20 1 5070 next.example" ;;\n'
        b"  -type=A/first.example.|-type=A/next.example.)\n"
        b'    echo "Server: dns"; echo "Address: 192.0.2.53:53"\n'
        b'    [ "$SCENARIO/$2" != missing-a/next.example. ] || exit 0\n'
        b'    echo "Name: $2"; echo "Address: 192.0.2.5" ;;\n'
        b"  *) exit 8 ;; esac\n"
    )
    lookup.chmod(0o755)
    shell = (
        str(Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe")
        if os.name == "nt"
        else shutil.which("sh")
    )
    assert shell
    run = subprocess.run(
        [shell, str(DEPLOY / "sip-network-check.sh")],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "SCENARIO": scenario,
            "SIP_PROXY": "proxy.example",
            "SIP_DNS": "192.0.2.53",
        },
        capture_output=True,
        text=True,
    )
    assert (run.returncode == 0) == ok, (run.stdout, run.stderr)
    if ok:
        assert "first.example" in run.stdout
        assert "next.example" in run.stdout
        assert "5070" in run.stdout
