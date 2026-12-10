#!/bin/sh
# Runs from the PostgreSQL entrypoint on a new volume, and again from `make stack-up`: creates each
# database in LEDGER_LAB_DATABASES that is missing, and the `tracing` role, which owns the
# `tracing` database and whose login pg_hba.conf refuses for any other, the ERP's included.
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
	if [ "$name" != tracing ]; then
		echo 'REVOKE CONNECT ON DATABASE :"name" FROM PUBLIC;' | run -v name="$name"
	fi
done

run -v password="$LEDGER_LAB_TRACING_DB_PASSWORD" <<'SQL'
SELECT 'CREATE ROLE tracing LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tracing') \gexec
ALTER ROLE tracing PASSWORD :'password';
ALTER DATABASE tracing OWNER TO tracing;
SQL

hba="$PGDATA/pg_hba.conf"
if ! grep -q '^host tracing tracing ' "$hba"; then
	# The first matching line wins, so these go above the image's own.
	{
		echo 'host tracing tracing all scram-sha-256'
		echo 'local all tracing reject'
		echo 'host all tracing all reject'
		cat "$hba"
	} > "$hba.new"
	mv "$hba.new" "$hba"
	run -c 'SELECT pg_reload_conf();' > /dev/null
fi
