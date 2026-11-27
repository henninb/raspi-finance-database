"""Pick PostgreSQL client tools that can handle the server or archive at hand.

pg_dump refuses to dump a server newer than itself, and pg_restore cannot read
an archive written by a newer pg_dump. Arch's postgresql package lags major
releases, so when the local tool is too old these helpers fall back to
pg-container.sh, which runs the same tool from the official postgres image:

  pg_dump     needs >= the server's major version -> postgres:<server major>
  pg_restore  needs to read the archive           -> postgres:latest

Environment overrides:
  PG_DUMP, PG_RESTORE  force a specific command (no fallback if it is too old)
  PG_IMAGE             image pg-container.sh uses for the fallback
"""

import logging
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

WRAPPER = Path(__file__).resolve().parent / "pg-container.sh"
IMAGE_REPO = "docker.io/library/postgres"


class ToolError(RuntimeError):
    """No suitable client tool is available."""


def pg_env() -> dict[str, str]:
    """Environment for client tools: use ~/.pgpass unless PGPASSFILE points at a real file."""
    env = dict(os.environ)
    if not Path(env.get("PGPASSFILE", "")).is_file():
        pgpass = Path.home() / ".pgpass"
        if pgpass.is_file():
            env["PGPASSFILE"] = str(pgpass)
    return env


def _pgpass_fields(line: str) -> list[str]:
    """Split a .pgpass line on unescaped colons (\\: and \\\\ are escapes)."""
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":" and len(fields) < 4:
            fields.append("".join(current))
            current = []
        else:
            current.append(ch)
    fields.append("".join(current))
    return fields


def pgpass_password(host: str, port: int, user: str, db: str) -> str | None:
    """The password libpq would take from the password file for this connection, if any."""
    path = Path(pg_env().get("PGPASSFILE", ""))
    if not path.is_file():
        return None
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = _pgpass_fields(line)
        if len(fields) == 5 and all(p in ("*", v) for p, v in zip(fields[:4], (host, str(port), db, user))):
            return fields[4]
    return None


def env_for(host: str, port: int, user: str, db: str) -> dict[str, str]:
    """pg_env() for connecting to db, which may have no password-file entry of its own.

    A database this script just created (a restore-test copy) is not listed in
    ~/.pgpass, so libpq would find no password; in that case the password of
    the server's "postgres" entry is supplied via PGPASSWORD (never on a
    command line; pg-container.sh forwards it by name).
    """
    env = pg_env()
    if pgpass_password(host, port, user, db) is None:
        password = pgpass_password(host, port, user, "postgres")
        if password is not None:
            env["PGPASSWORD"] = password
    return env


def _local(tool: str) -> tuple[list[str], bool]:
    """(command, forced): the local command, or the one forced via PG_DUMP / PG_RESTORE."""
    var = tool.upper()
    return shlex.split(os.environ.get(var, tool)), var in os.environ


def _container(tool: str, tag: str) -> list[str]:
    if not WRAPPER.is_file():
        raise ToolError(f"fallback {WRAPPER.name} not found next to {Path(__file__).name}")
    if not shutil.which("podman"):
        raise ToolError(f"fallback {WRAPPER.name} needs podman, which is not installed")
    return [str(WRAPPER), "--image", os.environ.get("PG_IMAGE", f"{IMAGE_REPO}:{tag}"), tool]


def describe(cmd: list[str]) -> str:
    if cmd and cmd[0] == str(WRAPPER):
        return f"{WRAPPER.name} {' '.join(cmd[1:])}"
    return " ".join(cmd)


def tool_major(cmd: list[str]) -> int | None:
    """Major version of the tool cmd runs, or None if it cannot be determined."""
    if not shutil.which(cmd[0]):
        return None
    try:
        result = subprocess.run([*cmd, "--version"], capture_output=True, text=True, env=pg_env())
    except OSError:
        return None
    match = re.search(r"\)\s*(\d+)", result.stdout)
    return int(match.group(1)) if result.returncode == 0 and match else None


def server_major(host: str, port: int, user: str, db: str) -> int:
    result = subprocess.run(
        ["psql", "-X", "-h", host, "-p", str(port), "-U", user, "-d", db, "-tA", "-c", "SHOW server_version_num"],
        capture_output=True, text=True, env=pg_env(),
    )
    try:
        return int(result.stdout.strip()) // 10000
    except ValueError:
        raise ToolError(f"cannot determine server version of {host}:{port}: {result.stderr.strip()}") from None


def pg_dump_for(major: int, logger: logging.Logger) -> list[str]:
    """A pg_dump whose major version is at least the server's."""
    cmd, forced = _local("pg_dump")
    local = tool_major(cmd)
    if local is not None and local >= major:
        logger.info(f"pg_dump {local} matches server {major}: using {describe(cmd)}")
        return cmd
    if forced:
        raise ToolError(f"PG_DUMP={os.environ['PG_DUMP']} is pg_dump {local}, older than server {major}")

    container = _container("pg_dump", str(major))
    got = tool_major(container)
    if got is None or got < major:
        raise ToolError(
            f"{describe(container)} gives pg_dump {got}, not >= server {major} (image missing, or registry unreachable?)"
        )
    logger.info(f"Local pg_dump {local} is older than server {major}: using {describe(container)} (pg_dump {got})")
    return container


def pg_restore_for(
    archive: Path, logger: logging.Logger, timeout: int = 600, server_major: int | None = None
) -> list[str]:
    """A pg_restore that can read the archive and, if server_major is given, restore into that server.

    Like pg_dump, pg_restore refuses to connect to a server newer than itself,
    so restoring into a database (-d) needs server_major; reading an archive
    (-l, -f -) does not. The local pg_restore is kept unless it is missing, is
    older than server_major, or rejects the archive as too new; any other
    failure (a damaged archive) is left for the caller to report, since a newer
    pg_restore would not help.
    """
    cmd, forced = _local("pg_restore")
    if shutil.which(cmd[0]):
        local = tool_major(cmd)
        try:
            result = subprocess.run([*cmd, "-l", str(archive)], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return cmd  # the caller's own read will time out and report it
        readable = result.returncode == 0 or "unsupported version" not in result.stderr
        new_enough = server_major is None or (local is not None and local >= server_major)
        if readable and new_enough:
            logger.info(f"Using {describe(cmd)} (pg_restore {local})")
            return cmd
        if not readable:
            reason = f"local pg_restore {local} cannot read it ({result.stderr.strip()})"
        else:
            reason = f"local pg_restore {local} is older than server {server_major}"
    else:
        reason = f"{cmd[0]} is not installed"
    if forced:
        raise ToolError(f"PG_RESTORE={os.environ['PG_RESTORE']}: {reason}")

    container = _container("pg_restore", "latest")
    got = tool_major(container)
    if server_major is not None and (got is None or got < server_major):
        raise ToolError(
            f"{describe(container)} gives pg_restore {got}, not >= server {server_major} "
            "(image missing, or registry unreachable?)"
        )
    logger.info(f"{archive.name}: {reason}; using {describe(container)} (pg_restore {got})")
    return container
