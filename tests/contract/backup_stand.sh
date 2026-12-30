#!/bin/sh
# Real encrypted backup/restore on its own disposable database.
set -eu
export MSYS_NO_PATHCONV=1
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
case "$(uname -s)" in
 MINGW*|MSYS*|CYGWIN*) dpath() { cygpath -am "$1"; };;
 *) dpath() { printf '%s' "$1"; };;
esac
net="backup-audit-$$"
db="backup-audit-db-$$"
db_started=0
net_started=0
cleanup() {
    [ "$db_started" -eq 0 ] || docker rm -fv "$db" >/dev/null 2>&1 || true
    [ "$net_started" -eq 0 ] || docker network rm "$net" >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker network create "$net" >/dev/null
net_started=1
docker run -d --name "$db" --network "$net" --network-alias backup-audit-db \
    -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixturepass -e POSTGRES_DB=vpndb \
    -v "$(dpath "$ROOT/VPS_RU/db/init.sql"):/docker-entrypoint-initdb.d/init.sql:ro" postgres:15-alpine >/dev/null
db_started=1
i=0
while [ "$i" -lt 60 ]; do
    docker exec "$db" pg_isready -h 127.0.0.1 -U fixture -d vpndb >/dev/null 2>&1 && break
    sleep 1
    i=$((i + 1))
done
[ "$i" -lt 60 ] || { echo "Backup fixture database did not start"; exit 1; }
docker run --rm --network "$net" --entrypoint python3 \
    -e DATABASE_URL=postgres://fixture:fixturepass@backup-audit-db:5432/vpndb \
    -e BOT_TOKEN=test -e ADMIN_ID=1 -e BACKUP_PASSWORD=fixture-only-passphrase \
    -v "$(dpath "$ROOT/tests/contract/backup_restore_test.py"):/app/backup_restore_test.py:ro" \
    vpn-bot-test /app/backup_restore_test.py
