"""Command line: `agentgate serve`, `agentgate replay <run>`, `agentgate seed` (demo data)."""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from urllib.parse import quote

import httpx
import uvicorn

from agentgate.app import DEFAULT_CONFIG, create_app
from agentgate.config import ConfigError, load_config
from agentgate.demo import seed

ADMIN_KEY_ENV = "AGENTGATE_ADMIN_KEY"  # never a flag: flags end up in shell history


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentgate")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="start the gateway")
    serve.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    serve.add_argument("--config", default=DEFAULT_CONFIG,
                       help=f"config file (default {DEFAULT_CONFIG})")
    serve.add_argument("--workers", type=int, default=1,
                       help="worker processes (default 1); more than 1 needs trace.backend "
                            "postgres, where all state is shared")
    replay = commands.add_parser(
        "replay", help="replay a recorded run through a running gateway",
        description=f"Needs the admin key in ${ADMIN_KEY_ENV}. Exit 0: done (strict: identical);"
                    " 1: strict replay differed; 2: error.")
    replay.add_argument("run_id")
    replay.add_argument("--key-id", required=True, help="gateway key id that owns the run")
    replay.add_argument("--mode", choices=["strict", "rerun"], default="strict")
    replay.add_argument("--model", help="rerun only: send to this model alias")
    replay.add_argument("--url", default="http://127.0.0.1:8000", help="gateway base URL")
    seed_cmd = commands.add_parser("seed", help="record demo traces if the trace DB has none")
    seed_cmd.add_argument("--config", default=DEFAULT_CONFIG)
    seed_cmd.add_argument("--key-id", default="demo-agent", help="gateway key id to record under")
    return parser


def _serve(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except ConfigError as exc:  # fail before binding, with the line-numbered message
        print(exc, file=sys.stderr)
        return 2
    # On SIGTERM uvicorn stops accepting, lets in-flight requests finish (up to the timeout),
    # then the lifespan flushes queued traces and budget settlements before exit.
    common = {"host": args.host, "port": args.port,
              "timeout_graceful_shutdown": config.server.shutdown_timeout_seconds}
    if args.workers == 1:
        uvicorn.run(create_app(config), **common)
        return 0
    if args.workers < 1 or config.trace.backend != "postgres":
        print("--workers > 1 needs trace.backend: postgres (SQLite keeps budgets in "
              "one process's memory; see docs/SCALING.md)", file=sys.stderr)
        return 2
    os.environ["AGENTGATE_CONFIG"] = args.config  # each worker builds its own app from it
    uvicorn.run("agentgate.app:create_app", factory=True, workers=args.workers, **common)
    return 0


def _seed(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.key_id not in {k.id for k in config.gateway_keys}:
        print(f"unknown gateway key id '{args.key_id}'", file=sys.stderr)
        return 2

    async def run() -> list[str]:
        app = create_app(config)
        async with app.router.lifespan_context(app):
            return await seed(app.state.gateway, args.key_id)

    runs = asyncio.run(run())
    print(f"seeded demo runs: {', '.join(runs)}" if runs
          else "trace DB already has runs; nothing seeded")
    return 0


def _replay(args: argparse.Namespace) -> int:
    admin_key = os.environ.get(ADMIN_KEY_ENV)
    if not admin_key:
        print(f"set {ADMIN_KEY_ENV} to the admin key", file=sys.stderr)
        return 2
    if args.model is not None and args.mode != "rerun":
        print("--model needs --mode rerun", file=sys.stderr)
        return 2
    path = f"/admin/runs/{quote(args.key_id, safe='')}/{quote(args.run_id, safe='')}/replay"
    body = {"mode": args.mode, "model": args.model}

    async def post() -> httpx.Response:
        async with httpx.AsyncClient(base_url=args.url, timeout=600) as client:
            return await client.post(path, json=body,
                                     headers={"Authorization": f"Bearer {admin_key}"})

    try:
        response = asyncio.run(post())
    except httpx.HTTPError as exc:
        print(f"cannot reach {args.url}: {type(exc).__name__}", file=sys.stderr)
        return 2
    if response.status_code != 200:
        print(f"replay failed: HTTP {response.status_code} {response.text}", file=sys.stderr)
        return 2
    result = response.json()
    print(json.dumps(result, indent=2))
    return 0 if args.mode == "rerun" or result["identical"] else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    commands = {"serve": _serve, "replay": _replay, "seed": _seed}
    return commands[args.command](args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
