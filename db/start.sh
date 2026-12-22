#!/bin/sh
set -eu
mkdir -p "$PGDATA"
chown postgres:postgres "$PGDATA"
chmod 700 "$PGDATA"
if [ -n "${SOURCE:-}" ] && [ ! -s "$PGDATA/PG_VERSION" ]; then
    # Connection string is saved by -R. Never log the password.
    export PGPASSWORD="$DB_replica"
    for attempt in $(seq 1 45); do
        if pg_isready -h "$SOURCE" -U replica -d hosting -t 2; then break; fi
        sleep 2
    done
    gosu postgres pg_basebackup -h "$SOURCE" -U replica -D "$PGDATA" -R -X stream
fi
exec docker-entrypoint.sh postgres -c log_statement=none -c log_min_error_statement=panic -c log_error_verbosity=terse
