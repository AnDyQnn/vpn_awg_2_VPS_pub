#!/bin/sh
# Прогон тестов проекта.
#
#   tests/run.sh              — бот, узел и Германия
#   tests/run.sh bot          — только бот (нужна база, поднимется сама)
#   tests/run.sh node         — только узел (нужен привилегированный контейнер)
#   tests/run.sh de           — только агент Германии
#   tests/run.sh backup       — отдельный стенд зашифрованного бэкапа
#   tests/run.sh contract     — сверка базы с узлом, на стенде из двух контейнеров
#   tests/run.sh bot verdict_test.py ...   — выборочно
#   tests/run.sh -f bot       — пересоздать базу с нуля
#
# Тесты бота гоняются в образе бота на одноразовой базе: настоящий код,
# настоящие запросы, чистые данные каждый раз. Тесты узла — в привилегированном
# контейнере с настоящим iptables, каждый в своём, чтобы правила одного не
# достались другому.
#
# Проверки контракта живут отдельно, в scripts/contract_check.sh: они не
# поднимают ничего, а смотрят на УЖЕ работающий узел, поэтому запускаются на
# самой ноде — из аудита и из недельной уборки.
set -e
export MSYS_NO_PATHCONV=1
# Match production compose on Linux. On Desktop/Windows the Docker VM supplies its own modules.
MODULES_MOUNT=""
if [ "$(uname -s)" = Linux ] && [ -d /lib/modules ]; then
    MODULES_MOUNT="-v /lib/modules:/lib/modules:ro"
fi

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$TESTS_DIR")"

# Докер под Windows не понимает путей вида /c/Users — переводим в C:/Users.
# На Linux (в том числе на самой ноде) возвращаем путь как есть.
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*)
        dpath() { cygpath -am "$1"; } ;;
    *)
        dpath() { printf '%s' "$1"; } ;;
esac

FRESH=""
if [ "$1" = "-f" ]; then FRESH=1; shift; fi

WHAT="${1:-all}"
case "$WHAT" in bot|node|de|contract|backup|all) shift 2>/dev/null || true;; *) WHAT="all";; esac

PASS=0
FAIL=0
FAILED=""

report() {   # report <имя> <вывод> <код процесса>
    if [ "$3" -eq 0 ] && printf '%s' "$2" | grep -qE "^ВСЁ ПРОШЛО[[:space:]]*$|^ВСЕ ПРОШЛО[[:space:]]*$"; then
        PASS=$((PASS + 1)); echo "  прошёл  $1"
    else
        FAIL=$((FAIL + 1)); FAILED="$FAILED $1"
        echo "  УПАЛ    $1 (exit=$3)"
        printf '%s\n' "$2" | tail -35 | sed 's/^/          /'
    fi
}

# ---------------------------------------------------------------- бот -----
DB_READY=0
ensure_test_db() {
    [ "$DB_READY" -eq 1 ] && return 0
    [ -n "$FRESH" ] && docker rm -f vpntest-db >/dev/null 2>&1 || true
    docker network inspect vpntest >/dev/null 2>&1 || docker network create vpntest >/dev/null
    if ! docker ps --format '{{.Names}}' | grep -qx vpntest-db; then
        docker rm -f vpntest-db >/dev/null 2>&1 || true
        docker run -d --name vpntest-db --network vpntest \
            -e POSTGRES_USER=vpn -e POSTGRES_PASSWORD=vpnpass -e POSTGRES_DB=vpndb \
            -v "$(dpath "$ROOT")/VPS_RU/db/init.sql:/docker-entrypoint-initdb.d/init.sql" \
            postgres:15-alpine >/dev/null
        printf '  жду базу'
        i=0
        while [ $i -lt 60 ]; do
            docker exec vpntest-db pg_isready -U vpn -d vpndb >/dev/null 2>&1 && break
            printf '.'; sleep 1; i=$((i + 1))
        done
        sleep 2; echo ' готова'
    fi
    DB_READY=1
}

run_bot() {
    ensure_test_db
    docker build -q -t vpn-bot-test "$(dpath "$ROOT/VPS_RU/bot")" >/dev/null

    mkdir -p "$TESTS_DIR/out"
    for t in "$@"; do
        rc=0; out=$(docker run --rm --network vpntest --entrypoint python3 \
            -e DATABASE_URL=postgres://vpn:vpnpass@vpntest-db:5432/vpndb \
            -e BOT_TOKEN=test -e ADMIN_ID=1 \
            -v "$(dpath "$TESTS_DIR")/bot/$t:/app/$t" \
            -v "$(dpath "$ROOT")/VPS_RU/ru_wg_api/dnsfilter.py:/app/node_dnsfilter.py" \
            -v "$(dpath "$TESTS_DIR")/out:/out" \
            -v "$(dpath "$TESTS_DIR")/contract/node_contract.py:/app/node_contract.py" \
            -v "$(dpath "$ROOT")/CHANGELOG.md:/app/CHANGELOG.md" \
            -v "$(dpath "$ROOT")/VERSION:/app/VERSION_FILE"             -v "$(dpath "$ROOT")/config/buttons.json:/app/buttons.json:ro" \
            vpn-bot-test "/app/$t" 2>&1) || rc=$?
        report "$t" "$out" "$rc"
    done
}

# --------------------------------------------------------------- узел -----
run_node() {
    docker build -q -t vpn-wg-test "$(dpath "$ROOT/VPS_RU/ru_wg_api")" >/dev/null
    for t in "$@"; do
        rc=0; out=$(docker run --rm --privileged $MODULES_MOUNT --entrypoint sh \
            -v "$(dpath "$TESTS_DIR")/node/$t:/t.py" \
            -v "$(dpath "$ROOT")/scripts:/scripts:ro" \
            -v "$(dpath "$ROOT")/VPS_RU/scripts:/nodescripts:ro" \
            -v "$(dpath "$ROOT")/VPS_DE/scripts:/descripts:ro" -v "$(dpath "$TESTS_DIR")/out:/out" -v "$(dpath "$ROOT")":/repo:ro vpn-wg-test \
            -c "apk add --no-cache -q curl >/dev/null 2>&1;                 PY=/opt/venv/bin/python3; [ -x \$PY ] || PY=python3;                 \$PY /t.py" 2>&1) || rc=$?
        report "$t" "$out" "$rc"
    done
}

# ------------------------------------------------------------ Германия ----
run_de() {
    docker build -q -t vpn-de-test "$(dpath "$ROOT/VPS_DE/de_agent_api")" >/dev/null
    for t in "$@"; do
        # Способ запуска написан в самом файле, второй строкой.
        if head -3 "$TESTS_DIR/de/$t" | grep -q "ЗАПУСК: хост"; then
            rc=0; out=$(cd "$TESTS_DIR/de" && sh "./$t" 2>&1) || rc=$?
        else
            case "$t" in
                *.py) cmd="/opt/venv/bin/python3 -m pip install -q httpx 2>/dev/null; /opt/venv/bin/python3 /t" ;;
                *)    cmd="apk add --no-cache -q curl iptables >/dev/null 2>&1; sh /t" ;;
            esac
            rc=0; out=$(docker run --rm --privileged $MODULES_MOUNT --entrypoint sh                 -v "$(dpath "$TESTS_DIR")/de/$t:/t" vpn-de-test -c "$cmd" 2>&1) || rc=$?
        fi
        report "$t" "$out" "$rc"
    done
}

if [ "$WHAT" = "bot" ] || [ "$WHAT" = "all" ]; then
    echo "=== тесты бота ==="
    if [ $# -gt 0 ] && [ "$WHAT" = "bot" ]; then
        run_bot "$@"
    else
        run_bot $(cd "$TESTS_DIR/bot" && ls *.py)
    fi
fi

if [ "$WHAT" = "node" ] || [ "$WHAT" = "all" ]; then
    echo "=== тесты узла ==="
    if [ $# -gt 0 ] && [ "$WHAT" = "node" ]; then
        run_node "$@"
    else
        run_node $(cd "$TESTS_DIR/node" && ls *.py)
    fi
fi

# ------------------------------------------------------------ сверка -----
run_contract() {
    ensure_test_db
    docker build -q -t vpn-wg-test "$(dpath "$ROOT/VPS_RU/ru_wg_api")" >/dev/null
    docker build -q -t vpn-bot-test "$(dpath "$ROOT/VPS_RU/bot")" >/dev/null
    docker build -q -t vpn-de-test "$(dpath "$ROOT/VPS_DE/de_agent_api")" >/dev/null
    docker rm -f ctr-node ctr-de >/dev/null 2>&1 || true
    cleanup_contract() {
        docker rm -f ctr-node ctr-de >/dev/null 2>&1 || true
        docker exec vpntest-db psql -U vpn -d vpndb -c "DELETE FROM users WHERE uuid='contract-de-fixture' OR name LIKE 'zs-%'" >/dev/null 2>&1 || true
    }
    cleanup_contract
    trap cleanup_contract EXIT
    docker run -d --name ctr-node --privileged $MODULES_MOUNT --network vpntest \
        -e API_TOKEN=contract-fixture -e SERVER_URL=127.0.0.1 vpn-wg-test >/dev/null
    i=0
    while [ $i -lt 30 ]; do
        docker exec ctr-node curl -sf --max-time 2 http://127.0.0.1:8000/api/health >/dev/null 2>&1 && break
        sleep 1; i=$((i + 1))
    done
    [ "$i" -lt 30 ] || { echo "RU стенда не запустился"; exit 1; }
    # Сверка проверяет обе ноды; создаём настоящий DE, а не игнорируем её ошибки.
    docker run -d --name ctr-de --privileged $MODULES_MOUNT --network vpntest \
        -e API_TOKEN=contract-fixture --entrypoint sh vpn-de-test \
        -c 'mkdir -p /etc/amnezia/amneziawg; while [ ! -s /etc/amnezia/amneziawg/wg0.conf ]; do sleep 1; done; exec /run_api.sh' >/dev/null
    node_ip=$(docker inspect -f '{{(index .NetworkSettings.Networks "vpntest").IPAddress}}' ctr-node)
    docker exec ctr-node /opt/venv/bin/python3 -c '
import urllib.request,json,sys
data=json.dumps({"name":"DE_AGENT","uid":"contract-de-fixture"}).encode()
req=urllib.request.Request("http://127.0.0.1:8000/api/peers",data=data,headers={"Content-Type":"application/json","X-Api-Key":"contract-fixture"})
cfg=json.load(urllib.request.urlopen(req,timeout=10))["config"]
print(cfg.replace("Endpoint = 127.0.0.1:","Endpoint = "+sys.argv[1]+":"))
' "$node_ip" | docker exec -i ctr-de sh -c 'cat > /etc/amnezia/amneziawg/wg0.conf'
    i=0
    while [ $i -lt 30 ]; do
        if docker exec ctr-de curl -sf --max-time 2 http://127.0.0.1:8000/api/health >/dev/null 2>&1 &&
           docker exec ctr-de ping -c 1 -W 2 10.13.13.1 >/dev/null 2>&1; then
            break
        fi
        sleep 1; i=$((i + 1))
    done
    [ "$i" -lt 30 ] || { echo "DE стенда не запустился или нет туннеля"; exit 1; }
    docker exec vpntest-db psql -U vpn -d vpndb -c "INSERT INTO users(name,uuid,is_active) VALUES ('DE_AGENT','contract-de-fixture',TRUE) ON CONFLICT(uuid) DO UPDATE SET is_active=TRUE" >/dev/null
    # Сетевое пространство общее с узлом — так же, как в боевом compose.
    contract_rc=0; out=$(docker run --rm --network container:ctr-node --entrypoint python3         -e DATABASE_URL=postgres://vpn:vpnpass@vpntest-db:5432/vpndb         -e BOT_TOKEN=test -e ADMIN_ID=1 -e API_TOKEN=contract-fixture -e BACKUP_PASSWORD=fixture-only         -e WG_API_URL=http://127.0.0.1:8000/api         -v "$(dpath "$TESTS_DIR")/contract/node_contract.py:/app/node_contract.py"         vpn-bot-test /app/node_contract.py 2>&1) || contract_rc=$?
    # Зона имён и фильтры: настоящий бот против настоящего узла — без домена,
    # с доменом и снова без. Адреса пиров вешаем на узел как свои, чтобы
    # спросить DNS «от имени пира»; список категории подкладываем, качать
    # его с GitHub здесь незачем.
    docker exec ctr-node sh -c 'for i in 2 3 4 5; do ip addr add 10.13.13.$i/32 dev lo; done;
        mkdir -p /etc/amnezia/amneziawg/cache/dns;
        for i in $(seq 1 300); do echo "0.0.0.0 facebook.com"; done > /etc/amnezia/amneziawg/cache/dns/social.txt'         >/dev/null 2>&1
    zone_rc=0; zone_out=$(docker run --rm --network container:ctr-node --entrypoint python3         -e DATABASE_URL=postgres://vpn:vpnpass@vpntest-db:5432/vpndb         -e BOT_TOKEN=test -e ADMIN_ID=1 -e API_TOKEN=contract-fixture -e WG_API_URL=http://127.0.0.1:8000/api         -v "$(dpath "$TESTS_DIR")/contract/zone_stand.py:/app/zone_stand.py"         vpn-bot-test /app/zone_stand.py 2>&1) || zone_rc=$?
    cleanup_contract
    trap - EXIT
    echo "$out" | grep -E '^(ok|warning|error)\|' | sed 's/^/    /'
    if [ "$contract_rc" -ne 0 ] || printf '%s\n' "$out" | grep -q '^error|' || ! printf '%s\n' "$out" | grep -q '^ok|'; then
        report "сверка базы с узлом" "$out" 1
    else
        report "сверка базы с узлом" "ВСЁ ПРОШЛО" 0
    fi
    report "зона имён и фильтры: бот + узел" "$zone_out" "$zone_rc"
}

if [ "$WHAT" = "de" ] || [ "$WHAT" = "all" ]; then
    echo "=== тесты агента Германии ==="
    if [ $# -gt 0 ] && [ "$WHAT" = "de" ]; then
        run_de "$@"
    else
        run_de $(cd "$TESTS_DIR/de" && ls *.py *.sh 2>/dev/null)
    fi
fi

if [ "$WHAT" = "contract" ] || [ "$WHAT" = "all" ]; then
    echo "=== сверка базы с узлом (стенд) ==="
    run_contract
fi

if [ "$WHAT" = "backup" ] || [ "$WHAT" = "all" ]; then
    echo "=== резервные копии (изолированный стенд) ==="
    docker build -q -t vpn-bot-test "$(dpath "$ROOT/VPS_RU/bot")" >/dev/null
    rc=0; out=$(sh "$TESTS_DIR/contract/backup_stand.sh" 2>&1) || rc=$?
    report "backup_restore_test.py" "$out" "$rc"
fi

echo "------------------------------------"
echo "прошло: $PASS, упало: $FAIL"
[ "$FAIL" -gt 0 ] && { echo "упали:$FAILED"; exit 1; }
exit 0
