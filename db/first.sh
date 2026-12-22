#!/bin/sh
set -eu
echo 'host replication replica all scram-sha-256' >> "$PGDATA/pg_hba.conf"
# Passwords come from the pod environment, never command-line arguments.
for role in auth product payment management provisioning metrics replica migrator; do
  password=$(printenv "DB_$role")
  opts=''
  if [ "$role" = replica ]; then opts=REPLICATION; fi
  printf "CREATE ROLE %s LOGIN %s PASSWORD '%s';\n" "$role" "$opts" "$password" |
    psql -v ON_ERROR_STOP=1 -U postgres -d hosting
done
psql -v ON_ERROR_STOP=1 -U postgres -d hosting <<'SQL'
GRANT CREATE ON SCHEMA public TO migrator;
SET ROLE migrator;
\i /config/init.sql
RESET ROLE;
\i /config/grants.sql
SQL
