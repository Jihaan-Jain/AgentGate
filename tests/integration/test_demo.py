"""`agentgate seed` and the shipped config files."""

from pathlib import Path

import pytest
import yaml

from agentgate import cli
from agentgate.config import load_config
from agentgate.trace.store import TraceStore


def shipped(tmp_path: Path, name: str = "config/agentgate.yaml") -> Path:
    data = yaml.safe_load(Path(name).read_text(encoding="utf-8"))
    data["trace"]["db_path"] = str(tmp_path / "demo.db")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("name", ["config/agentgate.yaml", "config/docker.yaml",
                                  "config/scale.yaml",
                                  "bench/bench.yaml", "bench/bench.real.example.yaml",
                                  "bench/bench.ollama.yaml"])
def test_shipped_configs_are_valid(name: str) -> None:
    load_config(name)


def test_seed_records_demo_runs_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = shipped(tmp_path)
    assert cli.main(["seed", "--config", str(config)]) == 0
    assert "seeded demo runs: demo-support-ticket, demo-policy-denied, replay-" in (
        capsys.readouterr().out)
    steps = TraceStore(str(tmp_path / "demo.db")).fetch_steps()
    by_run: dict[str, list[str]] = {}
    for step in steps:
        by_run.setdefault(step["run_id"], []).append(step["status"])
    assert by_run.pop("demo-support-ticket") == ["ok", "ok", "ok", "ok"]
    assert by_run.pop("demo-policy-denied") == ["policy_denied"]
    (replay,) = by_run.values()
    assert replay == ["ok", "ok", "ok", "ok"]
    assert {s["route_rule"] for s in steps if s["run_id"] == "demo-support-ticket"} == {
        "default", "tool-use", "hard-task-words"}
    assert "jane.doe@example.com" not in str(steps)
    assert cli.main(["seed", "--config", str(config)]) == 0
    assert "nothing seeded" in capsys.readouterr().out


@pytest.mark.parametrize(("argv", "message"), [
    (["--config", "missing.yaml"], "cannot read config"),
    (["--key-id", "nobody"], "unknown gateway key id"),
])
def test_seed_errors(argv: list[str], message: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["seed", *argv]) == 2 and message in capsys.readouterr().err


def test_helm_values_config_is_valid(tmp_path: Path) -> None:
    values = yaml.safe_load(Path("deploy/helm/agentgate/values.yaml").read_text(encoding="utf-8"))
    path = tmp_path / "helm.yaml"
    path.write_text(values["config"], encoding="utf-8")
    config = load_config(path)
    assert config.trace.db_path == "/data/agentgate.db"
