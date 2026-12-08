#!/bin/sh
# Runs once from the PostgreSQL entrypoint: creates each database in LEDGER_LAB_DATABASES.
set -eu

for name in $LEDGER_LAB_DATABASES; do
	# Through stdin: psql quotes the name as an identifier only there, not with `-c`.
	echo 'CREATE DATABASE :"name";' |
		psql -v ON_ERROR_STOP=1 -v name="$name" --username "$POSTGRES_USER" --dbname postgres
done
