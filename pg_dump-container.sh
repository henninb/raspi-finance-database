#!/bin/sh
#
# pg_dump-container.sh
#
# Runs pg_dump from the official postgres image instead of the local install.
# pg_dump refuses to dump a server newer than itself, and Arch's postgresql
# package lags PostgreSQL major releases, so this provides a matching client.
#
# Takes the same arguments as pg_dump and writes the dump to stdout:
#   ./pg_dump-container.sh -h postgresql.bhenning.com -U henninb -F t -d finance_db > out.tar
#
# Used by run-backup.py automatically when the local pg_dump is older than the server;
# PG_DUMP=./pg_dump-container.sh forces it.
#
# Environment:
#   PG_DUMP_IMAGE  image to take pg_dump from (default docker.io/library/postgres:19.0)
#   PGPASSFILE     password file to mount read-only (default ~/.pgpass)
#
# --network host lets "localhost" and LAN names resolve exactly as they do for
# the local tools. --userns keep-id runs as your own uid, so libpq accepts the
# 0600 password file.

set -eu

image="${PG_DUMP_IMAGE:-docker.io/library/postgres:19.0}"
pgpass="${PGPASSFILE:-${HOME}/.pgpass}"

# Without a password file pg_dump can still run (e.g. --version); connections
# that need a password will then fail, since there is no terminal to prompt on.
if [ -f "${pgpass}" ]; then
  set -- --volume "${pgpass}:/run/pgpass:ro" --env PGPASSFILE=/run/pgpass "${image}" pg_dump "$@"
else
  echo "pg_dump-container.sh: warning: password file not found: ${pgpass}" >&2
  set -- "${image}" pg_dump "$@"
fi

exec podman run --rm -i --network host --userns keep-id "$@"
