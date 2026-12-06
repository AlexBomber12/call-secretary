from pathlib import Path

import yaml


def test_workers_share_one_locally_built_agent_image():
    repo = Path(__file__).resolve().parents[1]
    services = yaml.safe_load((repo / "deploy/compose.sip.yaml").read_text())["services"]
    agent, reports = services["agent"], services["reports"]
    assert agent["image"] == reports["image"]
    assert agent["build"]["dockerfile"] == "deploy/sip/agent.Dockerfile"
    assert "build" not in reports
    assert reports["pull_policy"] == "never"


def test_gateway_health_requires_pjsip_channel_technology():
    repo = Path(__file__).resolve().parents[1]
    gateway = yaml.safe_load((repo / "deploy/compose.sip.yaml").read_text())["services"]["gateway"]
    _, check = gateway["healthcheck"]["test"]
    assert "core show channeltypes" in check
    assert "^PJSIP[[:space:]]" in check
    assert "pjsip show registrations" in check


def test_single_channel_admission_precedes_answer_and_enabled_units_prevent_start():
    repo = Path(__file__).resolve().parents[1]
    script = (repo / "deploy/sip/gateway.sh").read_text()
    assert script.index("TRYLOCK") < script.index("Answer()")
    assert "Busy(" in script and "require=func_lock.so" in script
    assert "systemctl is-enabled" in (repo / "deploy/start-sip.sh").read_text()
