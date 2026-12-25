"""Entry point: `python -m debugarr [--env-file PATH]`."""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import urllib.request
from pathlib import Path
from typing import Optional

from . import __version__
from .bot import run_bot
from .store import data_dir, init_db
from .util import load_env_file

# Read when --env-file is not given; settings can also be plain environment variables.
ENV_FILES = (Path("/run/secrets/debugarr.env"), Path("/run/secrets/debuggarr.env"), Path(".env"))
DOCKER_SOCKET = Path("/var/run/docker.sock")


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="debugarr",
        description="Debugarr: a Discord bug board for a self-hosted media server, with a local-AI issue desk.",
    )
    parser.add_argument("--env-file", type=Path, default=None,
                        help="a dotenv-style settings file (default: the first of "
                             + ", ".join(str(path) for path in ENV_FILES) + " that exists)")
    parser.add_argument("--healthcheck", action="store_true",
                        help="exit 0 when the running bot answers /health, 1 otherwise")
    parser.add_argument("--version", action="version", version=f"debugarr {__version__}")
    return parser


def load_settings(env_file: Optional[Path]) -> Optional[Path]:
    """Load the settings file; the one that was read, or None."""
    if env_file is not None and not env_file.is_file():
        raise SystemExit(f"The settings file {env_file} does not exist")
    path = env_file or next((candidate for candidate in ENV_FILES if candidate.is_file()), None)
    if path is not None:
        load_env_file(path)
    return path


def healthcheck() -> int:
    """For Docker's HEALTHCHECK: whether the bot is up and connected to Discord."""
    host = os.getenv("HTTP_HOST", "").strip()
    host = host if host and host != "0.0.0.0" else "127.0.0.1"
    port = os.getenv("HTTP_PORT") or os.getenv("SEERR_WEBHOOK_PORT") or "8095"
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=5) as response:
            return 0 if response.status == 200 else 1
    except Exception:
        return 1


def drop_privileges() -> None:
    """Started as root (the Docker default), hand the data directory to
    PUID:PGID (1000:1000) and run as that user. A mounted Docker socket stays
    readable through its group. PUID=0 keeps running as root."""
    if os.name != "posix" or os.geteuid() != 0:
        return
    uid, gid = int(os.getenv("PUID") or 1000), int(os.getenv("PGID") or 1000)
    if uid == 0:
        return
    data = data_dir()
    data.mkdir(parents=True, exist_ok=True)
    for folder, folders, files in os.walk(data):
        for path in [folder, *(os.path.join(folder, name) for name in files)]:
            try:
                os.chown(path, uid, gid, follow_symlinks=False)
            except OSError:
                pass
    groups = [gid]
    if DOCKER_SOCKET.exists():
        groups.append(DOCKER_SOCKET.stat().st_gid)
    os.setgroups(groups)
    os.setgid(gid)
    os.setuid(uid)


def main() -> None:
    args = build_argument_parser().parse_args()
    env_file = load_settings(args.env_file)
    if args.healthcheck:
        raise SystemExit(healthcheck())

    print(f"Debugarr {__version__}; settings from {env_file or 'the environment'}")
    if not os.getenv("DISCORD_BOT_TOKEN"):
        raise SystemExit("DISCORD_BOT_TOKEN is required (see .env.example)")
    if not os.getenv("DISCORD_ADMIN_USER_ID"):
        print("DISCORD_ADMIN_USER_ID is not set: nobody gets admin messages or can use the admin commands")

    drop_privileges()
    init_db()
    asyncio.run(run_bot())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Debugarr failed: {exc}", file=sys.stderr)
        raise
