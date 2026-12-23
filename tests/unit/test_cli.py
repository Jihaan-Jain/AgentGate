"""`agentgate serve` and `agentgate replay` argument handling."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from agentgate import cli


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: calls.append({"app": app, **kw}))
    return calls


def test_serve_defaults(runs: list[dict[str, Any]]) -> None:
    assert cli.main(["serve"]) == 0
    (run,) = runs
    assert (run["host"], run["port"], run["timeout_graceful_shutdown"]) == ("127.0.0.1", 8000, 50)


def test_serve_flags(runs: list[dict[str, Any]]) -> None:
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "9001",  # noqa: S104
                     "--config", "config/agentgate.yaml"]) == 0
    assert (runs[0]["host"], runs[0]["port"]) == ("0.0.0.0", 9001)  # noqa: S104


def test_workers_need_postgres(runs: list[dict[str, Any]],
                               capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["serve", "--workers", "4"]) == 2
    assert runs == [] and "needs trace.backend: postgres" in capsys.readouterr().err


def test_workers_on_postgres_use_the_app_factory(
    runs: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENTGATE_CONFIG", raising=False)
    assert cli.main(["serve", "--workers", "4", "--config", "config/scale.yaml"]) == 0
    (run,) = runs
    assert (run["app"], run["factory"], run["workers"]) == ("agentgate.app:create_app", True, 4)
    assert cli.os.environ["AGENTGATE_CONFIG"] == "config/scale.yaml"


def test_bad_config_exits_before_binding(
    tmp_path: Path, runs: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["serve", "--config", str(tmp_path / "missing.yaml")]) == 2
    assert runs == [] and "cannot read config" in capsys.readouterr().err


def test_command_required() -> None:
    with pytest.raises(SystemExit):
        cli.main([])


REPLAY_URL = "http://gw.test/admin/runs/test-agent/r1/replay"
REPLAY = ["replay", "r1", "--key-id", "test-agent", "--url", "http://gw.test"]


@pytest.fixture
def admin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cli.ADMIN_KEY_ENV, "ag-admin-test")


@pytest.mark.parametrize(
    ("argv", "identical", "code"),
    [
        (REPLAY, True, 0),
        (REPLAY, False, 1),
        ([*REPLAY, "--mode", "rerun", "--model", "cheap"], False, 0),
    ],
)
@respx.mock
def test_replay_exit_codes(
    admin_env: None, argv: list[str], identical: bool, code: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    route = respx.post(REPLAY_URL).respond(200, json={"identical": identical})
    assert cli.main(argv) == code
    sent = route.calls.last.request
    assert sent.headers["authorization"] == "Bearer ag-admin-test"
    mode = "rerun" if "rerun" in argv else "strict"
    assert json.loads(sent.content) == {"mode": mode, "model": "cheap" if "--model" in argv
                                        else None}
    assert json.loads(capsys.readouterr().out) == {"identical": identical}


@respx.mock
def test_replay_http_error(admin_env: None, capsys: pytest.CaptureFixture[str]) -> None:
    respx.post(REPLAY_URL).respond(404, json={"detail": "Run not found."})
    assert cli.main(REPLAY) == 2 and "HTTP 404" in capsys.readouterr().err


@respx.mock
def test_replay_unreachable(admin_env: None, capsys: pytest.CaptureFixture[str]) -> None:
    respx.post(REPLAY_URL).mock(side_effect=httpx.ConnectError("refused"))
    assert cli.main(REPLAY) == 2 and "cannot reach" in capsys.readouterr().err


def test_replay_needs_admin_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(cli.ADMIN_KEY_ENV, raising=False)
    assert cli.main(REPLAY) == 2 and cli.ADMIN_KEY_ENV in capsys.readouterr().err


def test_replay_model_needs_rerun(admin_env: None, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([*REPLAY, "--model", "cheap"]) == 2
    assert "--mode rerun" in capsys.readouterr().err
