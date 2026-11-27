# on MacOS
createuser postgres

## restart
brew services restart postgres

## auto commit
\echo :AUTOCOMMIT
\set AUTOCOMMIT off

## select reoccurring transactions
select account_name_owner, description, category, count(description) from t_transaction where transaction_date > '2020-01-01' and transaction_date < '2020-12-31' and reoccurring=true group by account_name_owner, description,category order by description;

## select by month for bill_pay
select * from t_transaction where category ='bill_pay' and transaction_date > '2020-08-01' and transaction_date < '2020-08-31' and account_name_owner = 'bcu-checking_brian';

## clone a row
insert into t_transaction(account_id, account_type, account_name_owner, guid, transaction_date, description, category, amount, cleared, reoccurring, notes) SELECT account_id, account_type, account_name_owner, uuid_generate_v4(), '2020-08-31', description, category, 0.00, -1, reoccurring, notes FROM t_transaction where guid='9a88f2a8-5c99-49a3-9c9a-348cd770579a';

## lower case constraints
UPDATE t_transaction SET category = LOWER(category) WHERE category != LOWER(category);
UPDATE t_transaction SET description = LOWER(description) WHERE description != LOWER(description);
UPDATE t_transaction SET notes = LOWER(notes) WHERE notes != LOWER(notes);
UPDATE t_account SET account_name_owner = LOWER(account_name_owner) WHERE account_name_owner != LOWER(account_name_owner);

ALTER TABLE t_transaction ADD CONSTRAINT t_transaction_description_lowercase_ck CHECK (description = lower(description));
ALTER TABLE t_transaction ADD CONSTRAINT t_transaction_category_lowercase_ck CHECK (category = lower(category));
ALTER TABLE t_transaction ADD CONSTRAINT t_transaction_notes_lowercase_ck CHECK (notes = lower(notes));
ALTER TABLE t_account ADD CONSTRAINT t_account_account_name_owner_lowercase_ck CHECK (account_name_owner = lower(account_name_owner));
ALTER TABLE t_account ADD CONSTRAINT t_account_account_type_lowercase_ck CHECK (account_type = lower(account_type));

## Validating a backup

```bash
./validate-backup.py finance_db-v18.4-2026-09-21.tar             # newest older backup alongside is the comparison
./validate-backup.py finance_db-v18.4-2026-09-21.tar --live <server>   # also compare row counts with the running database
./validate-backup.py finance_db-v18.4-2026-09-21.tar --restore-test localhost   # also restore into a temporary database
```

It reads the archive with `pg_restore` only (no database, password or temp database needed) and checks:

- the tar is complete and `pg_restore` can read every section (a truncated backup fails fast)
- the schema inside the backup matches `finance_fresh_db-create.sql`
- every table has a data section, and no table has gone empty or shrunk more than `--max-drop` (default 10%, tables under `--min-rows` = 100 are only checked for emptying) compared with the previous backup
- with `--live`, row counts against the running database (small differences are warnings, since data changes after a backup)
- with `--restore-test SERVER`, restores into a temporary database on that server (`finance_db_restore_test_<timestamp>`), checks restored row counts against the archive, looks for orphaned transaction categories and receipt images, reports the transaction date range, then drops the temporary database

Exit status is 0 on pass (warnings allowed), 1 on failure, 2 on a usage or environment problem.
Validation failing on schema means `finance_fresh_db-create.sql` or the backup is out of date; regenerate the schema file (the instructions are in its header comment).

## Restoring a backup

```bash
./run-restore.py finance_db-v19.0-2026-11-27.tar                 # into localhost:5432
./run-restore.py finance_db-v19.0-2026-11-27.tar <server> 5432   # into another server
```

This DROPS and recreates `finance_db` and `finance_test_db` from the archive (open
connections to them are terminated, so stop the applications first). Before anything is
dropped, the whole archive is read back, so a damaged backup never costs you the existing
databases. You confirm by typing the server name (`--yes` skips this). Afterwards every
table is counted in both databases: the core tables must not be empty and the two
databases must match.

Production guard: the production server (`postgresql.bhenning.com`, `finance-db.lan`,
`debian-dockerserver`, 192.168.10.12, 192.168.10.10, or any name resolving to those) is
refused unless you pass `--production`, and then you must type `restore production`;
`--yes` does not skip that. The list is `PRODUCTION_HOSTS` in `run-restore.py`.

Exit status: 0 ok, 1 usage or file problem, 2 tools, 3 connection, 4 drop/create,
5 restore, 6 verification.

## PostgreSQL client versions

`pg_dump` refuses to dump a server newer than itself, and `pg_restore` cannot read an
archive written by a newer `pg_dump`. Arch's `postgresql` package lags major releases, so
the scripts pick their tools through `pgtools.py`:

- `pg_dump` (`run-backup.py`): the local one if its major version is at least the
  server's, otherwise `pg-container.sh` with `docker.io/library/postgres:<server major>`
- `pg_restore` (`validate-backup.py`, `run-restore.py`): the local one if it can read the
  archive, otherwise `pg-container.sh` with `docker.io/library/postgres:latest`

`pg-container.sh` needs podman; it mounts `~/.pgpass` and any files named in its arguments
read-only. Set `PG_DUMP` / `PG_RESTORE` to force a specific command, or `PG_IMAGE` to pick
the fallback image. Once Arch ships the new major version, the local tools are used again.
