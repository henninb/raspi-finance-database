#!/usr/bin/env python3
"""Restore a finance_db backup into finance_db and finance_test_db.

Both databases are DROPPED and recreated from the archive, so the script asks
you to type the server name to confirm (or pass --yes).

Production guard: a server that is, or resolves to the same address as, one of
PRODUCTION_HOSTS is refused unless --production is given, and then the typed
confirmation is always required (--yes does not count for production).

Order of work, so a bad archive never costs you the existing databases:
  1. read the whole archive with pg_restore (pgtools picks the local pg_restore,
     or pg-container.sh when the archive is newer than the local one can read)
  2. confirm
  3. drop, create and restore each database (open connections are terminated)
  4. verify: every table in the archive is counted in both databases, the core
     tables must not be empty, and the two databases must match

Exit status: 0 ok, 1 usage or file problem, 2 tools, 3 connection, 4 drop/create,
5 restore, 6 verification.
"""

import argparse
import logging
import re
import shutil
import socket
import subprocess
import sys
from datetime import date
from pathlib import Path

import pgtools

DEFAULT_SERVER = "localhost"
DEFAULT_PORT = 5432
DEFAULT_USER = "henninb"
TARGETS = ("finance_db", "finance_test_db")
CORE_TABLES = ("t_account", "t_transaction", "t_category", "t_description")
OPTIONAL_TABLES = ("t_medical_provider", "t_family_member", "t_medical_expense")
TIMEOUT = 1800  # seconds per pg_restore call

# The production PostgreSQL, reached through the reverse proxy
# (postgresql.bhenning.com -> 192.168.10.12) or directly on debian-dockerserver
# (finance-db.lan -> 192.168.10.10). Names are also resolved at run time, so an
# alias or IP that reaches the same address is caught too.
PRODUCTION_HOSTS = (
    "postgresql.bhenning.com",
    "finance-db.lan",
    "debian-dockerserver",
    "192.168.10.12",
    "192.168.10.10",
)

TOC_DATA_RE = re.compile(r"^\d+; \d+ \d+ TABLE DATA (?P<schema>\S+) (?P<table>\S+) ")


class RestoreError(Exception):
    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("restore")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    for handler in (logging.FileHandler(f"finance-db-restore-{date.today():%Y-%m-%d}.log"),
                    logging.StreamHandler(sys.stdout)):
        handler.setFormatter(fmt)
        logger.addHandler(handler)
    return logger


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Restore a finance_db backup into finance_db and finance_test_db.")
    p.add_argument("backup", type=Path, help="backup .tar file, e.g. finance_db-v19.0-2026-11-27.tar")
    p.add_argument("server", nargs="?", default=DEFAULT_SERVER, help=f"database server (default {DEFAULT_SERVER})")
    p.add_argument("port", nargs="?", type=int, default=DEFAULT_PORT, help=f"port (default {DEFAULT_PORT})")
    p.add_argument("--user", default=DEFAULT_USER, help=f"database user (default {DEFAULT_USER})")
    p.add_argument("--yes", action="store_true",
                   help="do not ask for confirmation (ignored for production)")
    p.add_argument("--production", action="store_true",
                   help="allow restoring into the production server (still asks for confirmation)")
    return p.parse_args()


def addresses(host: str) -> set[str]:
    try:
        return {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (socket.gaierror, UnicodeError):
        return set()


def is_production(server: str) -> bool:
    """True if server names a production host or resolves to one of its addresses."""
    if server.lower().rstrip(".") in PRODUCTION_HOSTS:
        return True
    production = set().union(*(addresses(h) for h in PRODUCTION_HOSTS))
    return bool(addresses(server) & production)


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def psql(server: str, port: int, user: str, db: str, sql: str) -> str:
    result = subprocess.run(
        ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-h", server, "-p", str(port), "-U", user, "-d", db,
         "-tA", "-F", "|", "-c", sql],
        capture_output=True, text=True, env=pgtools.env_for(server, port, user, db),
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


def table_counts(server: str, port: int, user: str, db: str, tables: list[tuple[str, str]]) -> dict[str, int]:
    sql = " UNION ALL ".join(
        f"SELECT '{s}.{t}', count(*) FROM \"{s}\".\"{t}\"" for s, t in sorted(tables)
    )
    rows = psql(server, port, user, db, sql)
    return {name: int(n) for name, n in (line.split("|") for line in rows.splitlines() if line)}


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------
def check_environment(args: argparse.Namespace, logger: logging.Logger) -> None:
    if not args.backup.is_file() or args.backup.stat().st_size == 0:
        raise RestoreError(
            f"{args.backup} is missing or empty; copy it first, e.g. "
            f"scp pi@raspi:/home/pi/downloads/finance-db-bkp/{args.backup.name} .", 1
        )
    logger.info(f"Backup file: {args.backup} ({args.backup.stat().st_size / 1024 / 1024:.1f} MB)")

    if not shutil.which("psql"):
        raise RestoreError("psql not found; install the PostgreSQL client tools", 2)

    pgpass = Path.home() / ".pgpass"
    if not pgpass.is_file():
        raise RestoreError(
            f"~/.pgpass not found; add a line like {args.server}:{args.port}:*:{args.user}:your_password "
            "and chmod 600 ~/.pgpass", 1
        )
    if oct(pgpass.stat().st_mode)[-3:] != "600":
        raise RestoreError("~/.pgpass must have permissions 600: chmod 600 ~/.pgpass", 1)

    try:
        version = psql(args.server, args.port, args.user, "postgres", "SHOW server_version")
    except RuntimeError as exc:
        raise RestoreError(f"cannot connect to {args.server}:{args.port} as {args.user}: {exc}", 3) from exc
    logger.info(f"Connected to {args.server}:{args.port} (PostgreSQL {version})")


def read_archive(pg_restore: list[str], path: Path, logger: logging.Logger) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Read the TOC and then the whole archive; any damage fails here, before anything is dropped."""
    result = subprocess.run([*pg_restore, "-l", str(path)], capture_output=True, text=True, timeout=TIMEOUT)
    if result.returncode != 0:
        raise RestoreError(f"cannot read {path.name}: {result.stderr.strip()}", 1)
    header: dict[str, str] = {}
    tables: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        if line.startswith(";"):
            key, _, value = line[1:].partition(":")
            if value:
                header[key.strip()] = value.strip()
        elif m := TOC_DATA_RE.match(line):
            tables.append((m["schema"], m["table"]))
    if not tables:
        raise RestoreError(f"{path.name} contains no table data", 1)

    with subprocess.Popen([*pg_restore, "-f", "-", str(path)], stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, text=True) as proc:
        try:
            _, stderr = proc.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RestoreError(f"reading {path.name} did not finish within {TIMEOUT}s (damaged archive?)", 1) from None
    if proc.returncode != 0:
        raise RestoreError(f"{path.name} is damaged: {stderr.strip()}", 1)

    logger.info(
        f"Archive OK: database {header.get('dbname', '?')}, {len(tables)} tables, "
        f"dumped from PostgreSQL {header.get('Dumped from database version', '?')} "
        f"by pg_dump {header.get('Dumped by pg_dump version', '?')}"
    )
    return header, tables


def confirm(
    args: argparse.Namespace, header: dict[str, str], production: bool, logger: logging.Logger
) -> None:
    open_sessions = psql(
        args.server, args.port, args.user, "postgres",
        "SELECT count(*) FROM pg_stat_activity WHERE datname IN ("
        + ", ".join(f"'{t}'" for t in TARGETS) + ") AND pid <> pg_backend_pid()",
    )
    logger.warning(f"This DROPS and recreates {' and '.join(TARGETS)} on {args.server}:{args.port}.")
    logger.warning("All existing data in them will be LOST and replaced from the backup.")
    if open_sessions != "0":
        logger.warning(f"{open_sessions} open connection(s) to these databases will be terminated; "
                       "stop the applications using them first.")
    if header.get("dbname") not in (None, "finance_db"):
        logger.warning(f"The archive was dumped from database '{header['dbname']}', not finance_db.")

    if production:
        logger.warning("THIS IS THE PRODUCTION SERVER: the live finance data will be replaced by this backup.")
        logger.warning("Take a fresh backup first (./run-backup.py) unless that is what failed.")
        if args.yes:
            logger.warning("--yes is ignored for production; typed confirmation is required")
        if not sys.stdin.isatty():
            raise RestoreError("production restore needs a terminal for the typed confirmation; nothing was changed", 1)
        expected = "restore production"
        answer = input(f"Type '{expected}' to replace production finance_db and finance_test_db: ").strip()
        if answer != expected:
            raise RestoreError("not confirmed; nothing was changed", 1)
        logger.info("Production restore confirmed")
        return

    if args.yes:
        logger.info("Confirmation skipped (--yes)")
        return
    if not sys.stdin.isatty():
        raise RestoreError("no terminal to confirm on; rerun with --yes to restore non-interactively", 1)
    answer = input(f"Type the server name ({args.server}) to continue: ").strip()
    if answer != args.server:
        raise RestoreError("not confirmed; nothing was changed", 1)
    logger.info("Restore confirmed")


def restore(args: argparse.Namespace, pg_restore: list[str], db: str, logger: logging.Logger) -> None:
    try:
        psql(args.server, args.port, args.user, "postgres", f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        psql(args.server, args.port, args.user, "postgres", f'CREATE DATABASE "{db}"')
    except RuntimeError as exc:
        raise RestoreError(f"cannot recreate {db}: {exc}", 4) from exc
    logger.info(f"Recreated {db}; restoring...")

    try:
        result = subprocess.run(
            [*pg_restore, "-h", args.server, "-p", str(args.port), "-U", args.user, "-d", db, str(args.backup)],
            capture_output=True, text=True, timeout=TIMEOUT, env=pgtools.env_for(args.server, args.port, args.user, db),
        )
    except subprocess.TimeoutExpired:
        raise RestoreError(f"restore into {db} did not finish within {TIMEOUT}s; {db} is incomplete", 5) from None
    for line in result.stderr.splitlines():
        if "warning" in line.lower():
            logger.warning(f"  {line}")
    if result.returncode != 0:
        errors = [line for line in result.stderr.splitlines() if "error" in line.lower()]
        for line in errors[:10]:
            logger.error(f"  {line}")
        raise RestoreError(f"restore into {db} failed ({len(errors)} error line(s); see the log)", 5)
    logger.info(f"Restored {db}")


def verify(args: argparse.Namespace, tables: list[tuple[str, str]], logger: logging.Logger) -> None:
    problems = 0
    counts = {}
    for db in TARGETS:
        try:
            counts[db] = table_counts(args.server, args.port, args.user, db, tables)
        except RuntimeError as exc:
            raise RestoreError(f"cannot count tables in {db}: {exc}", 6) from exc

    main = counts[TARGETS[0]]
    for table in CORE_TABLES:
        n = main.get(f"public.{table}")
        if n:
            logger.info(f"  {table}: {n} rows")
        else:
            logger.error(f"  {table}: {'missing' if n is None else 'empty'}")
            problems += 1
    for table in OPTIONAL_TABLES:
        n = main.get(f"public.{table}")
        logger.info(f"  {table}: {'not in this backup' if n is None else f'{n} rows'}")

    for db in TARGETS[1:]:
        differing = [t for t in sorted(main) if counts[db].get(t) != main[t]]
        for table in differing:
            logger.error(f"  {table}: {main[table]} rows in {TARGETS[0]}, {counts[db].get(table)} in {db}")
        problems += len(differing)
        if not differing:
            logger.info(f"{db} matches {TARGETS[0]} ({len(main)} tables, {sum(main.values()):,} rows)")

    if problems:
        raise RestoreError(f"verification found {problems} problem(s)", 6)


def main() -> int:
    args = parse_args()
    logger = setup_logging()
    logger.info(f"Restore {args.backup} -> {', '.join(TARGETS)} on {args.server}:{args.port} as {args.user}")
    production = is_production(args.server)
    if production and not args.production:
        logger.error(
            f"{args.server} is the PRODUCTION database server; refusing to drop finance_db there. "
            "Nothing was changed. If you really mean to replace production, rerun with --production."
        )
        return 1
    try:
        check_environment(args, logger)
        try:
            major = pgtools.server_major(args.server, args.port, args.user, "postgres")
            pg_restore = pgtools.pg_restore_for(args.backup, logger, TIMEOUT, server_major=major)
        except pgtools.ToolError as exc:
            raise RestoreError(f"no usable pg_restore: {exc}", 2) from exc
        header, tables = read_archive(pg_restore, args.backup, logger)
        confirm(args, header, production, logger)
        for db in TARGETS:
            restore(args, pg_restore, db, logger)
        verify(args, tables, logger)
    except RestoreError as exc:
        logger.error(str(exc))
        return exc.code
    except (KeyboardInterrupt, EOFError):
        logger.error("interrupted")
        return 1
    logger.info("SUCCESS: restore completed and verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
