#!/bin/sh
# Runs from the PostgreSQL entrypoint on a new volume, and again from `make stack-up`: creates each
# database in LEDGER_LAB_DATABASES that is missing.
set -eu

run() {
	psql -v ON_ERROR_STOP=1 -At --username "$POSTGRES_USER" --dbname postgres "$@"
}

for name in $LEDGER_LAB_DATABASES; do
	# Through stdin: psql quotes a name as an identifier or a literal only there, not with `-c`.
	found=$(echo "SELECT 1 FROM pg_database WHERE datname = :'name';" | run -v name="$name")
	if [ -z "$found" ]; then
		echo 'CREATE DATABASE :"name";' | run -v name="$name"
	fi
	echo 'REVOKE CONNECT ON DATABASE :"name" FROM PUBLIC;' | run -v name="$name"
done
