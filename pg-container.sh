#!/bin/bash
#
# pg-container.sh
#
# Runs a PostgreSQL client tool (pg_dump, pg_restore, psql) from the official
# postgres image instead of the local install. pg_dump refuses servers newer
# than itself and pg_restore cannot read archives from a newer pg_dump; Arch's
# postgresql package lags major releases, so this supplies a new enough tool.
#
# Usage:
#   pg-container.sh [--image IMAGE] TOOL [ARGS...]
#
#   ./pg-container.sh --image docker.io/library/postgres:19 pg_dump -h postgresql.bhenning.com -U henninb -F t -d finance_db > out.tar
#   ./pg-container.sh pg_restore -l finance_db-v19.0-2026-11-27.tar
#
# pgtools.py calls it automatically when the local tool is too old: pg_dump
# gets postgres:<server major>, pg_restore gets postgres:latest.
#
# Image: --image, else $PG_IMAGE, else docker.io/library/postgres:latest.
# Password file: $PGPASSFILE, else ~/.pgpass, mounted read-only if present.
#
# Files named in ARGS are made available inside the container: each existing
# file's directory is mounted read-only at the same absolute path, and the
# argument is rewritten to that absolute path. Output goes to stdout; writing
# to a file with -f FILE is not supported (use -f - and redirect).
#
# --network host lets "localhost" and LAN names resolve as they do for the
# local tools. --userns keep-id runs as your own uid, so libpq accepts the
# 0600 password file. --pull=newer follows new releases of the image tag (a
# cached image is used if the registry cannot be reached).

set -euo pipefail

image="${PG_IMAGE:-docker.io/library/postgres:latest}"
if [ "${1:-}" = "--image" ]; then
  image="${2:?--image needs a value}"
  shift 2
fi

if [ $# -lt 1 ]; then
  echo "usage: $0 [--image IMAGE] pg_dump|pg_dumpall|pg_restore|psql [ARGS...]" >&2
  exit 2
fi

tool="$1"
shift
case "${tool}" in
  pg_dump | pg_dumpall | pg_restore | psql) ;;
  *)
    echo "pg-container.sh: unsupported tool '${tool}'" >&2
    exit 2
    ;;
esac

podman_args=(run --rm -i --pull=newer --network host --userns keep-id)

pgpass="${PGPASSFILE:-${HOME}/.pgpass}"
if [ -f "${pgpass}" ]; then
  podman_args+=(--volume "${pgpass}:/run/pgpass:ro" --env PGPASSFILE=/run/pgpass)
fi
# Forward PGPASSWORD by name only, so its value never appears in podman's arguments.
if [ -n "${PGPASSWORD:-}" ]; then
  podman_args+=(--env PGPASSWORD)
fi

mounted=""
tool_args=()
for arg in "$@"; do
  if [ -f "${arg}" ]; then
    arg="$(realpath -- "${arg}")"
    dir="$(dirname -- "${arg}")"
    case "${mounted}" in
      *"|${dir}|"*) ;;
      *)
        podman_args+=(--volume "${dir}:${dir}:ro")
        mounted="${mounted}|${dir}|"
        ;;
    esac
  fi
  tool_args+=("${arg}")
done

exec podman "${podman_args[@]}" "${image}" "${tool}" "${tool_args[@]}"
