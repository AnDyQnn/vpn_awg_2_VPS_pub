import os
import json
import uuid
import subprocess
import urllib.request
import re
import time
import ipaddress
import threading
from functools import wraps
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Depends, Request
from pydantic import BaseModel

# --- ДОСТУП К API ---
# Панель управления раздаёт приватный ключ сервера и управляет пирами, поэтому она
# закрыта двумя независимыми рубежами:
#   1) правила файрвола в setup_network() — порт недоступен ни с eth0, ни из туннеля;
#   2) общий токен ниже — на случай, если правила однажды слетят (iptables -F и т.п.).
# Токен НЕОБЯЗАТЕЛЕН: если он не задан (старый .env после обновления), API продолжает
# работать как раньше, но пишет предупреждение. Ломать прод обновлением нельзя, а дыру
# в этом случае всё равно закрывает файрвол.
API_TOKEN = os.getenv("API_TOKEN", "").strip()
# Прошлый ключ действует, пока новый не разошёлся: см. агент узла выхода.
API_TOKEN_PREV = os.getenv("API_TOKEN_PREV", "").strip()
OPEN_PATHS = {"/api/health"}          # health дёргает deploy.sh, секретов не отдаёт


def verify_token(request: Request):
    if not API_TOKEN:
        return
    if request.url.path in OPEN_PATHS:
        return
    if request.headers.get("X-Api-Key", "") != API_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")


app = FastAPI(dependencies=[Depends(verify_token)])

if not API_TOKEN:
    print("⚠️  API_TOKEN не задан — панель защищена только правилами файрвола. "
          "Добавьте API_TOKEN в .env обеих нод.")

# --- КОНФИГУРАЦИЯ ---
ENV_SERVER_URL = os.getenv("SERVER_URL") or os.getenv("SERVER_IP")
# Порт слушателя. После переезда на новый ключ он меняется навсегда, поэтому
# значение из окружения может оказаться устаревшим: файл-переопределение пишется
# в момент завершения переезда и переживает перезапуск контейнера.
PORT_OVERRIDE_FILE = "/etc/amnezia/amneziawg/listen_port"
SERVER_PORT = int(os.getenv("SERVERPORT", "51820"))
try:
    if os.path.exists(PORT_OVERRIDE_FILE):
        with open(PORT_OVERRIDE_FILE) as _f:
            SERVER_PORT = int(_f.read().strip())
except Exception:
    pass
VPN_SUBNET = os.getenv("INTERNAL_SUBNET", "10.13.13.0")

CONF_DIR = "/etc/amnezia/amneziawg" 
CONF_FILE = f"{CONF_DIR}/wg0.conf"
PRIVATE_KEY_FILE = f"{CONF_DIR}/private.key"
PUBLIC_KEY_FILE = f"{CONF_DIR}/public.key"

OBFUSCATION_PARAMS = (
    "Jc = 4\n"
    "Jmin = 40\n"
    "Jmax = 70\n"
    "S1 = 0\n"
    "S2 = 0\n"
    "H1 = 1\n"
    "H2 = 2\n"
    "H3 = 3\n"
    "H4 = 4\n"
)

# --- SPLIT-TUNNEL: дата-центро-враждебные РФ-сервисы ---
# Эти сервисы блокируют IP хостинга/дата-центра (а сервер — это VPS), поэтому через
# туннель они не работают. Их диапазоны ИСКЛЮЧАЮТСЯ из AllowedIPs нового конфига →
# клиент ходит на них через своё домашнее подключение (резидентский IP) → они снова
# работают. Список держим КОМПАКТНЫМ: каждый диапазон раздувает AllowedIPs и QR.
# routing_version в боте должен совпадать с ROUTING_VERSION ниже.
# ВАЖНО: фактический список исключений приходит от бота в запросе POST /peers
# (поле bypass_cidrs) — источник правды это БД бота (таблица bypass_exclusions).
# Своего списка у узла нет. Бот ничего не передал — исключений нет вовсе: лучше
# ключ без обхода, чем с адресами, вписанными руками когда-то. Так здесь жили
# 109.207.0.0/18 «для Госуслуг», из которых три четверти — чужие зарубежные сети.
ROUTING_VERSION = 1
BYPASS_CIDRS = []

# --- GUARD SPLIT-TUNNEL (порт route_safe/keep_direct из OpenWRT-шлюза) ---------
# Bypass-диапазон уходит «напрямую» (исключается из AllowedIPs → мимо DE). Два риска:
#   1) слишком широкий CIDR (напр. 0.0.0.0/1) — увёл бы ПОЧТИ ВЕСЬ трафик мимо DE;
#   2) CIDR, пересекающий служебную/внутреннюю сеть ноды (RFC1918, loopback, CGNAT,
#      внутренняя сеть DE-туннеля 10.13.13.0/24, docker/host-подсеть eth0) — это
#      порвало бы внутренний роутинг/сам туннель.
# Такие кандидаты отбраковываем. Границы служебных сетей ВЫЧИСЛЯЕМ (не только хардкод):
# к спец-диапазонам добавляем реальную connected-подсеть eth0 контейнера.
BYPASS_MIN_PREFIX = 8   # CIDR шире /8 (меньший префикс) — запрещён
_SPECIAL_PROTECTED = [
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
    "224.0.0.0/3", "240.0.0.0/4",
]
_DE_TUNNEL_NET = "10.13.13.0/24"   # внутренняя сеть RU↔DE (входит в 10/8, но явно)

def _protected_nets():
    """Служебные/внутренние сети ноды: спец-диапазоны + ВЫЧИСЛЯЕМАЯ подсеть eth0
    контейнера (docker/host) + сеть DE-туннеля. Возвращает список ip_network."""
    nets = []
    for cidr in _SPECIAL_PROTECTED + [_DE_TUNNEL_NET]:
        try: nets.append(ipaddress.ip_network(cidr))
        except ValueError: pass
    try:
        out = subprocess.run("ip -o -4 addr show dev eth0", shell=True,
                             capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"inet\s+([\d.]+/\d+)", out)
        if m:
            nets.append(ipaddress.ip_network(m.group(1), strict=False))
    except Exception:
        pass
    return nets

def bypass_safe(cidr, min_prefix=BYPASS_MIN_PREFIX):
    """(ok, reason). Порт route_safe: отсекает слишком широкие CIDR и пересечения
    со служебными/внутренними/вычисленными сетями ноды. Идемпотентен, без мутаций."""
    try:
        net = ipaddress.ip_network(str(cidr).strip(), strict=False)
    except ValueError:
        return False, "не IPv4-подсеть"
    if net.version != 4:
        return False, "только IPv4"
    if net.prefixlen < min_prefix:
        return False, f"слишком широкий (/{net.prefixlen} < /{min_prefix}) — увёл бы почти весь трафик мимо DE"
    for p in _protected_nets():
        if net.overlaps(p):
            return False, f"пересекает служебную/внутреннюю сеть {p}"
    return True, "ok"

def build_split_allowed_ips(bypass_cidrs=None):
    """AllowedIPs = весь IPv4 МИНУС bypass-диапазоны, плюс ::/0.
    Клиент гонит в туннель всё, кроме проблемных РФ-сервисов (они идут напрямую).
    bypass_cidrs — список из БД бота; при отсутствии используется фолбэк BYPASS_CIDRS.
    ЗАЩИТА: небезопасные bypass (широкие/служебные) молча отбрасываем — даже кривая
    запись в БД не порвёт роутинг (см. bypass_safe)."""
    cidrs = bypass_cidrs if bypass_cidrs else BYPASS_CIDRS
    cidrs = [c for c in cidrs if bypass_safe(c)[0]]
    nets = [ipaddress.ip_network("0.0.0.0/0")]
    for cidr in cidrs:
        try:
            ex = ipaddress.ip_network(cidr)
        except ValueError:
            continue
        rebuilt = []
        for n in nets:
            if not n.overlaps(ex):
                rebuilt.append(n)
            elif ex.subnet_of(n):
                rebuilt.extend(n.address_exclude(ex))
            # иначе n целиком внутри ex — выкидываем
        nets = rebuilt
    return ", ".join(str(n) for n in nets) + ", ::/0"

if not os.path.exists(CONF_DIR):
    os.makedirs(CONF_DIR, exist_ok=True)

class PeerCreate(BaseModel):
    name: str
    dns_type: str = "classic"
    bypass_cidrs: Optional[List[str]] = None
    # Мастер может задать uuid сам. Нужно для перевыпуска: человек остаётся
    # прежним, меняется только пара ключей, и всё, что к нему привязано —
    # роли, фильтры, история — остаётся на месте.
    uid: Optional[str] = None

class BackupData(BaseModel):
    conf: str
    priv: str
    pub: str

class GhostTarget(BaseModel):
    public_key: str
    purge_config: bool = True

class AclGrant(BaseModel):
    cidr: str
    proto: str = "any"
    port: Optional[int] = None

class AclPeer(BaseModel):
    ip: str
    allow: List[AclGrant] = []

class AclApply(BaseModel):
    peers: List[AclPeer] = []

class DnsFilters(BaseModel):
    clients: dict = {}          # адрес пира -> список категорий
    common: list = []           # категории, включённые сразу всем
    watch: list = []            # мягкий режим: не режем, но отмечаем обращение
    custom: list = []           # свой список доменов владельца
    # Исключения: разрешено вопреки категории. Общие — всем, личные — адресу.
    allow_common: list = []
    allow_clients: dict = {}
    # Кому какие ОБЩИЕ категории не применять. Адрес -> список категорий.
    # Нужно затем, что общая категория иначе не снимается ни для кого: список
    # общих просто складывался со списком личных, и вывести из него одного
    # человека было нечем.
    except_clients: dict = {}
    # Свои пулы: ключ категории -> список доменов. Узел кладёт их в тот же кэш,
    # откуда читает встроенные, и дальше не различает их вовсе.
    # None — бот не смог прочитать группы: файлы групп тогда не трогаем.
    pools: Optional[dict] = None
    bot_link: str = ""          # куда человеку идти с вопросом «почему закрыто»

class DnsNames(BaseModel):
    # Зона имён. Узел кладёт её в новые конфиги поисковым доменом: тогда система
    # достраивает короткое имя до полного сама, и человеку не надо набирать
    # третий уровень руками.
    zone: str = ""
    # имя → адрес в туннеле. Разрешать имена в адреса — дело бота: у него база.
    names: dict = {}
    # адрес человека → верхний DNS, который он выбрал при выдаче ключа.
    # Без этого заворот на узел отнял бы у людей их выбор (например AdGuard).
    upstreams: dict = {}
    fallbacks: dict = {}


class ProtocolSwitch(BaseModel):
    name: str
    enabled: bool = True

def run_cmd(cmd):
    try:
        if isinstance(cmd, list):
            subprocess.run(cmd, check=True, capture_output=True)
        else:
            subprocess.run(cmd, shell=True, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        err_msg = e.stderr.decode().strip() if e.stderr else str(e)
        raise RuntimeError(err_msg)

def wg_feed(subcmd, text):
    """`wg setconf|addconf wg0` без временного файла в /tmp.

    В новых Ubuntu (24.10+) у хоста есть профиль AppArmor для /usr/bin/wg: он
    цепляется к программе по пути, действует и внутри контейнера и не даёт
    `wg` читать файлы вне /etc/wireguard. Узел клал конфиг в /tmp, получал
    «fopen: Permission denied» и падал на старте — вместе с ним и бот.

    Поэтому конфиг отдаём через стандартный ввод — так же, как это делает
    wg-quick, который профиль пропускает. Не вышло и так — пишем файл туда,
    куда профилю wg читать можно, и сразу убираем.
    """
    try:
        subprocess.run(["wg", subcmd, "wg0", "/dev/stdin"], input=text.encode(),
                       check=True, capture_output=True)
        return
    except subprocess.CalledProcessError as e:
        first = (e.stderr or b"").decode().strip()
    os.makedirs("/etc/wireguard", exist_ok=True)
    path = f"/etc/wireguard/wg0_{subcmd}.conf"
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)
    try:
        run_cmd(["wg", subcmd, "wg0", path])
    except RuntimeError as e:
        raise RuntimeError(f"{e} (через stdin: {first})")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def get_public_ip():
    try:
        return urllib.request.urlopen('https://ifconfig.me/ip').read().decode('utf8').strip()
    except Exception:
        return "127.0.0.1"

if ENV_SERVER_URL and ENV_SERVER_URL != "0.0.0.0":
    FINAL_SERVER_IP = ENV_SERVER_URL
else:
    FINAL_SERVER_IP = get_public_ip()

_peer_config_lock = threading.RLock()


def _peer_config_locked(fn):
    @wraps(fn)
    def locked(*args, **kwargs):
        with _peer_config_lock:
            return fn(*args, **kwargs)
    return locked


def _has_uuid(block, uid):
    # UUID is a complete comment value, not a prefix of a different peer.
    match = re.search(r"(?m)^[ \t]*(?:# PAUSED )?# UUID = (\S+)[ \t]*$", block)
    return bool(match and match.group(1) == uid)


def _write_peer_config(content):
    # Same directory: os.replace is atomic; a partial write never replaces wg0.conf.
    import tempfile
    fd, temp = tempfile.mkstemp(prefix=".wg0-", dir=os.path.dirname(CONF_FILE) or ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, CONF_FILE)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_config_blocks():
    if not os.path.exists(CONF_FILE): return[]
    with open(CONF_FILE, 'r') as f: content = f.read()
    pattern = r"(?m)^(?=\[Interface\]|\[Peer\]|# PAUSED \[Peer\])"
    blocks = re.split(pattern, content)
    return [b for b in blocks if b.strip()]

def setup_network():
    print("🔧 Configuring AmneziaWG Interface (RU Master)...")
    
    if not os.path.exists(PRIVATE_KEY_FILE):
        print("🔑 Generating server keys...")
        priv = subprocess.check_output(["wg", "genkey"]).decode().strip()
        with open(PRIVATE_KEY_FILE, "w") as f: f.write(priv)
        proc = subprocess.Popen(["wg", "pubkey"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        pub, _ = proc.communicate(input=priv.encode())
        with open(PUBLIC_KEY_FILE, "w") as f: f.write(pub.decode().strip())

    with open(PRIVATE_KEY_FILE, "r") as f: priv_key = f.read().strip()

    interface_block = f"[Interface]\nPrivateKey = {priv_key}\nListenPort = {SERVER_PORT}\n{OBFUSCATION_PARAMS}\n"
    
    if os.path.exists(CONF_FILE):
        with open(CONF_FILE, "r") as f: current_conf = f.read()
        if "Jc =" not in current_conf or "[Interface]" not in current_conf:
            blocks = read_config_blocks()
            peer_blocks = [b for b in blocks if b.strip().startswith("[Peer]") or b.strip().startswith("# PAUSED")]
            with open(CONF_FILE, "w") as f: f.write(interface_block + "\n" + "\n".join(peer_blocks))
    else:
        with open(CONF_FILE, "w") as f: f.write(interface_block)

    subprocess.run(["ip", "link", "delete", "wg0"], stderr=subprocess.DEVNULL)
    subprocess.Popen(["wireguard-go", "wg0"])
    time.sleep(1)

    server_ip_cidr = f"{VPN_SUBNET.rsplit('.', 1)[0]}.1/24"
    run_cmd(["ip", "address", "add", server_ip_cidr, "dev", "wg0"])
    
    wg_feed("setconf", interface_block)
    run_cmd(["ip", "link", "set", "mtu", "1280", "up", "dev", "wg0"])

    # --- ФИКС rp_filter ДЛЯ АСИММЕТРИЧНОЙ МАРШРУТИЗАЦИИ ---
    # Отключаем строгую проверку обратного пути, чтобы ядро не уничтожало
    # ответы из внешнего интернета, которые приходят через туннель wg0.
    subprocess.run("sysctl -w net.ipv4.conf.all.rp_filter=0", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("sysctl -w net.ipv4.conf.default.rp_filter=0", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("sysctl -w net.ipv4.conf.eth0.rp_filter=0", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("sysctl -w net.ipv4.conf.wg0.rp_filter=0", shell=True, stderr=subprocess.DEVNULL)

    # Очистка таблиц iptables и маршрутов
    run_cmd("iptables -t nat -F")
    run_cmd("iptables -t mangle -F")
    run_cmd("iptables -F")
    subprocess.run("ip rule del fwmark 200 table 200", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("ip route flush table 200", shell=True, stderr=subprocess.DEVNULL)

    # Базовая логика для хождения в интернет
    run_cmd("iptables -P FORWARD ACCEPT")
    # eth0 валиден внутри контейнера Docker
    run_cmd("iptables -t nat -A POSTROUTING -o eth0 -j MASQUERADE")
    
    # Маскарадинг для самого интерфейса wg0
    run_cmd("iptables -t nat -A POSTROUTING -o wg0 -j MASQUERADE")
    
    run_cmd("iptables -A FORWARD -i wg0 -j ACCEPT")
    run_cmd("iptables -A FORWARD -o wg0 -j ACCEPT")

    # --- MSS CLAMPING (фикс «интернет периодически тупит» на крупных пакетах) ---
    # Двойной туннель (клиент → RU → DE) с MTU 1280. Крупные TCP-сегменты с DF-битом
    # (полноразмерные 1500Б от серверов/CDN) не влезают в туннель, а при заблокированном
    # ICMP «fragmentation needed» (частый случай у операторов/CDN) PMTU Discovery не
    # срабатывает → пакеты молча теряются, соединение виснет и «тупит» на крупных
    # передачах (страницы грузятся наполовину, видео буферизует, закачки встают), хотя
    # мелкие запросы проходят. Подрезаем MSS в SYN/SYN-ACK под реальный PMTU туннеля
    # (1280-40=1240), чтобы конечные хосты не слали сегменты крупнее, чем туннель несёт.
    # Правило ловит ОБЕ стороны рукопожатия (флаг SYN есть и в SYN, и в SYN-ACK), а через
    # FORWARD проходит и клиент→DE, и обратный трафик DE→клиент — значит обе стороны
    # клиентских TCP-сессий получают корректный MSS.
    # НЕфатально (как правила blocked_nets ниже): если на ядре нет модуля xt_TCPMSS,
    # нода всё равно поднимется на базовой логике, а не уйдёт в отказ на старте.
    subprocess.run("iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu", shell=True, stderr=subprocess.DEVNULL)

    # --- УМНАЯ МАРШРУТИЗАЦИЯ И ИЗОЛЯЦИЯ ---
    
    # 1. Исключения: Локальные сети и Docker-сети не отправляем в Германию
    for subnet in ["127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]:
        run_cmd(f"iptables -t mangle -A PREROUTING -d {subnet} -j RETURN")
        run_cmd(f"iptables -t mangle -A OUTPUT -d {subnet} -j RETURN")

    # 2. ИСКЛЮЧЕНИЕ ПЕТЛИ: Не маркировать трафик, который пришел ИЗ Германии
    run_cmd("iptables -t mangle -A PREROUTING -i wg0 -s 10.13.13.254 -j RETURN")
    
    # 3. ИСКЛЮЧЕНИЕ ПЕТЛИ 2: Зашифрованный трафик самого WireGuard идет мимо туннеля
    run_cmd("iptables -t mangle -A OUTPUT -p udp --sport 51820 -j RETURN")
    run_cmd("iptables -t mangle -A OUTPUT -p udp --dport 51820 -j RETURN")

    # Гарантируем существование наборов (наполняются скриптом update_ru_ips.sh):
    #   ru_nets      — гео-IP РФ (идут напрямую)
    #   blocked_nets — блокировки РКН (antifilter, принудительно в Германию)
    subprocess.run("ipset create ru_nets hash:net family inet hashsize 4096 maxelem 1000000 -exist", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("ipset create blocked_nets hash:net family inet hashsize 4096 maxelem 1000000 -exist", shell=True, stderr=subprocess.DEVNULL)

    # 3.4 ОТВЕТЫ НА ВХОДЯЩИЕ ОСТАЮТСЯ НА ТОМ ЖЕ ПУТИ, ПО КОТОРОМУ ПРИШЛИ.
    #
    # Правила ниже отправляют в Германию всё, что идёт не на российский адрес.
    # Задумано это про исходящий трафик — но под него попадали и ОТВЕТЫ на
    # входящие соединения. Человек с зарубежного адреса стучится на узел, сервис
    # отвечает, ответ видит «адрес не российский» и уходит в туннель. Клиент
    # не получает ничего: рукопожатие не складывается никогда.
    #
    # Снаружи это выглядело так, будто порты закрыты. Проверено с немецкого
    # узла: SSH (он живёт на хосте, мимо этих правил) отвечает, а 443, 2053,
    # 2083 и 2096 — нет. Российские адреса при этом подключаются нормально,
    # поэтому годами никто и не замечал.
    #
    # Лечится пометкой самого соединения: то, что пришло снаружи, помечаем, а
    # на исходящих пакетах такую метку узнаём и в Германию не отправляем.
    # Клиентский трафик (он приходит с wg0) этих правил не касается вовсе.
    # Первым правилом, а не последним. Выше по цепочке стоят RETURN для частных
    # сетей, и адрес самого контейнера (172.20.0.6) попадает в 172.16.0.0/12 —
    # входящий пакет выходил из цепочки раньше, чем доходил до пометки.
    # Проверено счётчиком: ноль пакетов.
    #
    # Ставить первым безопасно: пометка сама по себе ничего не маршрутизирует,
    # её только читает исключение в OUTPUT.
    run_cmd("iptables -t mangle -I PREROUTING 1 ! -i wg0 -m conntrack "
            "--ctstate NEW -j CONNMARK --set-mark 100")
    run_cmd("iptables -t mangle -I OUTPUT 1 -m connmark --mark 100 -j RETURN")

    # 3.5 ПРИНУДИТЕЛЬНЫЙ ОБХОД: заблокированные РКН ресурсы всегда уходят в Германию,
    #     даже если они размещены на российских IP (повышает качество обхода блокировок).
    #     Делаем НЕфатально: если blocked_nets недоступен, узел всё равно поднимется
    #     на базовой гео-логике, а не уйдёт в полный отказ.
    subprocess.run("iptables -t mangle -A PREROUTING -i wg0 -m set --match-set blocked_nets dst -j MARK --set-mark 200", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("iptables -t mangle -A OUTPUT -m set --match-set blocked_nets dst -j MARK --set-mark 200", shell=True, stderr=subprocess.DEVNULL)

    # 4. Маркируем трафик клиентов (VPN) для отправки в Германию, если это не РУ-сегмент
    run_cmd("iptables -t mangle -A PREROUTING -i wg0 -m set ! --match-set ru_nets dst -j MARK --set-mark 200")

    # 5. Маркируем локальный трафик бота (который живет в одной сети с API)
    run_cmd("iptables -t mangle -A OUTPUT -m set ! --match-set ru_nets dst -j MARK --set-mark 200")
    
    # Создаем отдельную таблицу маршрутизации
    subprocess.run("ip rule add fwmark 200 table 200", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("ip route add default dev wg0 table 200", shell=True, stderr=subprocess.DEVNULL)

    # --- БЕЗОПАСНОСТЬ: панель управления недоступна никому, кроме самого бота ---
    # Бот живёт в сетевом пространстве этого контейнера и ходит через 127.0.0.1, поэтому
    # порт 8000 можно закрыть и снаружи, и со стороны туннеля.
    # ВАЖНО: правила пишутся здесь, а не руками на сервере — setup_network() делает
    # iptables -F при каждом старте контейнера и снесла бы всё, добавленное вручную.
    run_cmd("iptables -A INPUT -i eth0 -p tcp --dport 8000 -j DROP")
    # Страница отказа живёт ТОЛЬКО внутри туннеля. Наружу её порты и так не
    # опубликованы, но закрываем явно: заглушка — вещь внутренняя, в интернете
    # ей делать нечего.
    run_cmd("iptables -A INPUT -i eth0 -p tcp --dport 80 -j DROP")
    # 443 снаружи НЕ закрываем: там слушает подписка для клиентов на mihomo
    # (бот, clashsub.py). Без сертификата бот порт не открывает вовсе, так
    # что без него снаружи там просто пусто. Страница отказа при этом живёт
    # на 8443 и наружу не опубликована.
    # Раньше закрывался только eth0, а клиенты приходят по wg0 — и любой пир мог забрать
    # приватный ключ сервера через /api/backup_config. Это и есть та самая дыра.
    run_cmd("iptables -A INPUT -i wg0 -p tcp --dport 8000 -j DROP")
    # Доступ к панели немецкого агента разрешён только с адреса мастера.
    # Перед общим ACCEPT, а не в конец: выше стоит «-i wg0 -j ACCEPT», и
    # правило в конце цепочки не срабатывало ни разу — счётчик был ноль.
    _insert_before_accept(
        "FORWARD", "-i wg0 -o wg0 -p tcp --dport 8000 ! -s 10.13.13.1 -j DROP")
    # Внутренние сети Docker — не для пиров. За ними база (172.20.0.5:5432) и
    # сам хост через шлюз Docker; узел выпускал туда трафик туннеля, и любой
    # пир доставал до базы — держал только пароль. Проверено с пира. Бот и
    # узел ходят туда сами (OUTPUT), им это правило не мешает.
    _insert_before_accept(
        "FORWARD", "-i wg0 -d 172.16.0.0/12 -j REJECT --reject-with icmp-net-prohibited")

    # --- УПРАВЛЕНИЕ ПЕРЕГРУЗКОЙ TCP ВНУТРИ КОНТЕЙНЕРА ---------------------
    # Настройка на хосте сюда НЕ доходит: у контейнера своё сетевое
    # пространство, и способ управления перегрузкой у него свой. Проверено на
    # боевом узле: на хосте bbr, внутри cubic.
    #
    # Соединения, которые рождаются здесь же (бот, страница отказа, резолвер),
    # идут по правилам этого пространства, а не хоста.
    #
    # Нефатально: нет модуля в ядре хоста — остаёмся на прежнем способе.
    subprocess.run("sysctl -w net.ipv4.tcp_congestion_control=bbr",
                   shell=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    try:
        with open("/proc/sys/net/ipv4/tcp_congestion_control") as f:
            print(f"Управление перегрузкой TCP: {f.read().strip()}", flush=True)
    except Exception:
        pass

    restore_peers()
    rebuild_accounting()
    rebuild_acl()
    rebuild_dns_filters()
    # Обход фильтра через чужой DNS закрываем всегда: фильтр без этого держится
    # на честном слове телефона, а телефон по умолчанию спрашивает мимо нас.
    try:
        n = doh_block_apply(True)
        print(f"Обход фильтра через чужой DNS закрыт, правил: {n}", flush=True)
    except Exception as e:
        print(f"Запрет обходного DNS не встал: {e}", flush=True)

# --- УЧЁТ ПАКЕТОВ ПО ПИРАМ -------------------------------------------------
# WireGuard считает по пирам только БАЙТЫ — пакетов он не отдаёт вовсе. А упирается
# узел именно в пакеты: на клиентский пакет уходит ~130 мкс процессорного времени,
# то есть потолок около 7-8 тысяч пакетов в секунду независимо от ширины канала.
# Поэтому заводим собственный учёт: отдельная цепочка с парой правил на каждого пира
# (входящее и исходящее направление). Правила без действия — они только считают и
# пропускают пакет дальше. Отсюда же берутся данные для лимитов, графиков и аналитики.
ACCT_CHAIN = "PEER_ACCT"


def _acct_ensure_chain(flush=True):
    """Создаёт цепочку учёта и вешает её первой в FORWARD, OUTPUT и INPUT.

    `flush=False` — когда надо лишь убедиться, что цепочка на месте, и добавить
    в неё пару счётчиков. С очисткой это обнулило бы учёт всех остальных.
    Первой — потому что ниже стоят правила ACCEPT, после которых до нас не дошло бы.

    Трёх точек не бывает много: пакет проходит ЛИБО через FORWARD (трафик пира
    идёт транзитом), ЛИБО через OUTPUT/INPUT (обращения к самому узлу и его
    ответы). Дважды один пакет не посчитается.

    В цепочке нет действий — только счёт, поэтому её появление в INPUT и OUTPUT
    ничего не решает и ничего не рвёт."""
    subprocess.run(f"iptables -N {ACCT_CHAIN}", shell=True, stderr=subprocess.DEVNULL)
    if flush:
        subprocess.run(f"iptables -F {ACCT_CHAIN}", shell=True, stderr=subprocess.DEVNULL)
    for chain in ("FORWARD", "OUTPUT", "INPUT"):
        check = subprocess.run(f"iptables -C {chain} -j {ACCT_CHAIN}", shell=True,
                               stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        if check.returncode != 0:
            subprocess.run(f"iptables -I {chain} 1 -j {ACCT_CHAIN}", shell=True,
                           stderr=subprocess.DEVNULL)


def acct_add(ip):
    """Два счётчика на пира: что он отправил и что получил."""
    for spec in (f"-s {ip}", f"-d {ip}"):
        check = subprocess.run(f"iptables -C {ACCT_CHAIN} {spec}", shell=True,
                               stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        if check.returncode != 0:
            subprocess.run(f"iptables -A {ACCT_CHAIN} {spec}", shell=True,
                           stderr=subprocess.DEVNULL)


def acct_del(ip):
    for spec in (f"-s {ip}", f"-d {ip}"):
        subprocess.run(f"iptables -D {ACCT_CHAIN} {spec}", shell=True,
                       stderr=subprocess.DEVNULL)


def rebuild_accounting():
    """Пересобирает счётчики по списку пиров из конфига (после рестарта контейнера)."""
    _acct_ensure_chain()
    for b in read_config_blocks():
        m = re.search(r"AllowedIPs\s*=\s*([\d.]+)/32", b)
        if m:
            acct_add(m.group(1))


def read_accounting():
    """Снимок счётчиков: адрес → отправлено/получено в пакетах и байтах.

    Мгновенной скорости здесь нет и быть не может — это накопительные значения.
    Пакеты в секунду считает тот, кто снимает два замера подряд (сборщик в боте)."""
    out = subprocess.run(f"iptables -nvxL {ACCT_CHAIN}", shell=True,
                         capture_output=True, text=True).stdout
    stats = {}
    for line in out.splitlines():
        parts = line.split()
        # Формат строки: pkts bytes target prot opt in out source destination.
        # У наших правил ДЕЙСТВИЯ НЕТ (они только считают), поэтому колонка target
        # пустая и полей получается восемь, а не девять — на этом парсер и спотыкался.
        if len(parts) < 8 or not parts[0].isdigit():
            continue
        pkts, byts, src, dst = int(parts[0]), int(parts[1]), parts[-2], parts[-1]
        if src != "0.0.0.0/0":                       # правило -s: это отдача пира
            ip = src.split("/")[0]
            rec = stats.setdefault(ip, {"tx_packets": 0, "tx_bytes": 0,
                                        "rx_packets": 0, "rx_bytes": 0})
            rec["tx_packets"], rec["tx_bytes"] = pkts, byts
        elif dst != "0.0.0.0/0":                     # правило -d: это приём пира
            ip = dst.split("/")[0]
            rec = stats.setdefault(ip, {"tx_packets": 0, "tx_bytes": 0,
                                        "rx_packets": 0, "rx_bytes": 0})
            rec["rx_packets"], rec["rx_bytes"] = pkts, byts
    return stats


# --- ДОСТУПЫ ВНУТРИ ТУННЕЛЯ (РОЛИ) ----------------------------------------
# Роли ограничивают только одно: кто из пиров к кому ходит ВНУТРИ туннеля.
# Интернета это не касается вовсе, и вот почему важно не перепутать: «мировой»
# трафик клиента тоже идёт через wg0 — он уходит в клиент-сервер 10.13.13.254.
# Поэтому цепочка вешается не на весь wg0→wg0, а только на адреса самого туннеля,
# и адрес агента из неё исключён первым правилом. Иначе роль отрезала бы человеку
# интернет вместо домашнего сервиса.
#
# Ключ доступа — адрес пира: WireGuard сам сверяет ключ с AllowedIPs (/32),
# подделать адрес источника клиент не может.
#
# Разрешение — RETURN, а не ACCEPT: ACCEPT оборвал бы обход FORWARD целиком,
# и ниже перестало бы работать правило, закрывающее панель агента от пиров.
ACL_CHAIN = "WG_ACL"
ACL_STATE_FILE = f"{CONF_DIR}/acl.json"
TUNNEL_NET = f"{VPN_SUBNET}/24"
DE_AGENT_IP = "10.13.13.254"
# Сам узел. Роль не имеет права его закрывать: на нём живут резолвер и страница
# отказа. Человек с ролью, которому закрыли узел, терял бы разрешение имён
# целиком: подключение вставало, но ничего не грузилось.
NODE_IP = f"{VPN_SUBNET.rsplit('.', 1)[0]}.1"


# --- ОБХОД ФИЛЬТРА ЧЕРЕЗ DNS ПОВЕРХ HTTPS И TLS ---------------------------
# Фильтр сайтов держится на том, что имена спрашивают у нас. Заворот на 53-м
# порту это обеспечивал — но только для обычного DNS.
#
# А телефон и браузер по умолчанию спрашивают иначе:
#
#   «Приватный DNS» в Android и iOS — это DNS поверх TLS, порт 853;
#   Chrome и Firefox — DNS поверх HTTPS, порт 443 к известным резолверам.
#
# Оба пути идут мимо нас, и фильтр выглядит сломанным, хотя он исправен:
# проверено на узле, запрещённое имя он отдаёт страницей отказа. Просто его не
# спрашивают.
#
# Закрываем оба. Отказ мгновенный, а не молчаливый: приложение, получив отказ,
# возвращается к обычному DNS — то есть к нам. Молчание же заставило бы его
# ждать таймаут и выглядело бы как «интернет тупит».
DOH_CHAIN = "DNS_BYPASS"
DOH_SET = "doh_nets"
# Кого закрывать. Ровно тех, чей DNS узел забирает себе (заворот DNS_REDIR):
# у них обычный DNS идёт к нам, и обходной путь надо закрыть. У остальных
# обычный DNS идёт к 1.1.1.1 напрямую — закрой им его, и интернет встанет.
# Цепочку собирает rebuild_dns_chain вместе с заворотом, из тех же данных.
DOH_SEL = "DNS_BYPASS_SEL"


def _insert_before_accept(chain, spec):
    """Ставит правило перед первым общим ACCEPT цепочки.

    В FORWARD узла стоят «-i wg0 -j ACCEPT» и «-o wg0 -j ACCEPT» — всё, что
    ниже них, до транзита пиров не доходит. Запрет обхода DNS и замок панели
    агента стояли ниже и не срабатывали ни разу. Место считаем по факту, а не
    номером: над ACCEPT могут быть учёт и доступы, и их порядок не трогаем."""
    rules = [l for l in subprocess.run(
        f"iptables -S {chain}", shell=True, capture_output=True,
        text=True).stdout.splitlines() if l.startswith("-A ")]
    # Уже стоит — снимаем и ставим заново: могло остаться ниже ACCEPT от
    # прежней версии, а -C место не проверяет.
    while subprocess.run(f"iptables -C {chain} {spec}", shell=True,
                         stderr=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL).returncode == 0:
        subprocess.run(f"iptables -D {chain} {spec}", shell=True,
                       stderr=subprocess.DEVNULL)
        rules = [l for l in subprocess.run(
            f"iptables -S {chain}", shell=True, capture_output=True,
            text=True).stdout.splitlines() if l.startswith("-A ")]
    pos = next((i + 1 for i, l in enumerate(rules) if l.endswith("-j ACCEPT")), None)
    if pos:
        subprocess.run(f"iptables -I {chain} {pos} {spec}", shell=True,
                       stderr=subprocess.DEVNULL)
    else:
        subprocess.run(f"iptables -A {chain} {spec}", shell=True,
                       stderr=subprocess.DEVNULL)
# Известные резолверы DNS поверх HTTPS. Список намеренно короткий: сюда входят
# только адреса, которые кроме DNS ничего не отдают, — закрыть их на 443 ничего
# больше не ломает.
DOH_ADDRS = [
    "1.1.1.1", "1.0.0.1", "1.1.1.2", "1.0.0.2", "1.1.1.3", "1.0.0.3",
    "8.8.8.8", "8.8.4.4",
    "9.9.9.9", "9.9.9.10", "9.9.9.11", "149.112.112.112",
    "94.140.14.14", "94.140.15.15", "94.140.14.15", "94.140.15.16",
    "208.67.222.222", "208.67.220.220",
    "45.90.28.0/24", "45.90.30.0/24",
    "76.76.2.0/24", "76.76.10.0/24",
]


def doh_block_apply(enabled=True):
    """Собирает цепочку запрета обходных путей к чужому DNS.

    Вешается на те же две точки, что и правила ролей: транзит пиров и трафик,
    рождающийся на узле."""
    subprocess.run(f"ipset create {DOH_SET} hash:net family inet -exist",
                   shell=True, stderr=subprocess.DEVNULL)
    subprocess.run(f"ipset flush {DOH_SET}", shell=True, stderr=subprocess.DEVNULL)
    for addr in DOH_ADDRS:
        subprocess.run(f"ipset add {DOH_SET} {addr} -exist", shell=True,
                       stderr=subprocess.DEVNULL)

    subprocess.run(f"iptables -N {DOH_CHAIN}", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run(f"iptables -F {DOH_CHAIN}", shell=True, stderr=subprocess.DEVNULL)

    subprocess.run(f"iptables -N {DOH_SEL}", shell=True, stderr=subprocess.DEVNULL)
    hook = f"-s {TUNNEL_NET} -j {DOH_CHAIN}"
    sel_hook = f"-s {TUNNEL_NET} -j {DOH_SEL}"
    # Прежняя версия вешала запрет в FORWARD напрямую и в конец — под общий
    # ACCEPT, где он не срабатывал. Снимаем, если остался.
    while subprocess.run(f"iptables -C FORWARD {hook}", shell=True,
                         stderr=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL).returncode == 0:
        subprocess.run(f"iptables -D FORWARD {hook}", shell=True,
                       stderr=subprocess.DEVNULL)
    have = subprocess.run(f"iptables -C OUTPUT {hook}", shell=True,
                          stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    if enabled:
        # Транзит пиров — через выбор «кого», и выше общего ACCEPT.
        _insert_before_accept("FORWARD", sel_hook)
        if have.returncode != 0:
            subprocess.run(f"iptables -A OUTPUT {hook}", shell=True,
                           stderr=subprocess.DEVNULL)
    else:
        subprocess.run(f"iptables -D FORWARD {sel_hook}", shell=True,
                       stderr=subprocess.DEVNULL)
        if have.returncode == 0:
            subprocess.run(f"iptables -D OUTPUT {hook}", shell=True,
                           stderr=subprocess.DEVNULL)
        return 0

    rules = [
        # DNS поверх TLS: «Приватный DNS» в телефоне.
        f"-p tcp --dport 853 -j REJECT --reject-with tcp-reset",
        f"-p udp --dport 853 -j REJECT --reject-with icmp-port-unreachable",
        # DNS поверх HTTPS у известных резолверов — и по TCP, и по QUIC.
        f"-p tcp --dport 443 -m set --match-set {DOH_SET} dst "
        f"-j REJECT --reject-with tcp-reset",
        f"-p udp --dport 443 -m set --match-set {DOH_SET} dst "
        f"-j REJECT --reject-with icmp-port-unreachable",
        # Обычный DNS к чужим резолверам: заворот на 53 уже есть, но он в nat, а
        # его можно обойти, если резолвер слушает нестандартный порт. Здесь
        # закрываем сам факт похода к известному резолверу мимо нас.
        f"-p udp --dport 53 -m set --match-set {DOH_SET} dst "
        f"! -d {NODE_IP} -j REJECT --reject-with icmp-port-unreachable",
    ]
    for spec in rules:
        subprocess.run(f"iptables -A {DOH_CHAIN} {spec}", shell=True,
                       stderr=subprocess.DEVNULL)
    return len(rules)


def _hook_after_accounting(chain, spec):
    """Вешает правило сразу после цепочки учёта.

    Порядок важен: учёт должен посчитать пакет до того, как мы его отбросим.
    Но если цепочка пуста, вставлять «вторым номером» нельзя — iptables просто
    откажет. Поэтому позиция считается по факту."""
    have = subprocess.run(f"iptables -S {chain}", shell=True,
                          capture_output=True, text=True).stdout.splitlines()
    # первая строка — политика цепочки (-P), правила идут за ней
    rules = [l for l in have if l.startswith("-A ")]
    pos = 2 if rules else 1
    subprocess.run(f"iptables -I {chain} {pos} {spec}", shell=True,
                   stderr=subprocess.DEVNULL)


def _acl_ensure_chain():
    subprocess.run(f"iptables -N {ACL_CHAIN}", shell=True, stderr=subprocess.DEVNULL)
    # Без привязки к интерфейсу: адрес назначения из туннельной сети однозначно
    # говорит, что это свои.
    hook = f"-d {TUNNEL_NET} -j {ACL_CHAIN}"
    # FORWARD — транзит пиров. OUTPUT — пакеты, рождённые на узле.
    #
    # INPUT намеренно не трогаем: в него приходят обращения пиров к самому
    # узлу — к странице отказа, DNS и панели. Правила ролей отрезали бы их
    # человеку, у которого роль есть.
    for chain in ("FORWARD", "OUTPUT"):
        check = subprocess.run(f"iptables -C {chain} {hook}", shell=True,
                               stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        if check.returncode != 0:
            _hook_after_accounting(chain, hook)


def _acl_rule_spec(ip, grant):
    """Строит спецификацию правила. Порт без протокола бессмыслен, поэтому при
    указанном порте протокол обязателен — иначе правило молча не добавится."""
    import ipaddress
    ip = str(ipaddress.IPv4Address(ip))
    cidr = str(ipaddress.IPv4Network(grant["cidr"], strict=False))
    spec = f"-s {ip} -d {cidr}"
    proto = (grant.get("proto") or "any").lower()
    port = grant.get("port")
    if proto not in ("any", "tcp", "udp"):
        raise ValueError("unsupported ACL protocol")
    if port is not None and (proto not in ("tcp", "udp") or not 1 <= int(port) <= 65535):
        raise ValueError("invalid ACL port")
    if proto in ("tcp", "udp"):
        spec += f" -p {proto}"
        if port is not None:
            spec += f" --dport {int(port)}"
    return spec


def apply_acl(peers):
    """Пересобирает цепочку целиком: список пиров с ограничениями и что каждому можно.
    Пира нет в списке — правил на него нет, и он ходит куда угодно (роли не назначены)."""
    import ipaddress
    # Build and validate the entire policy before touching the live table.
    rules = [
        f"-d {DE_AGENT_IP} -j RETURN",
        f"-d {NODE_IP} -p tcp --dport 8000 -j REJECT --reject-with tcp-reset",
        f"-d {NODE_IP} -j RETURN",
        "-m conntrack --ctstate ESTABLISHED,RELATED -j RETURN",
    ]
    applied = 0
    for peer in peers:
        ip = str(ipaddress.IPv4Address(peer["ip"]))
        for grant in peer.get("allow", []):
            rules.append(f"{_acl_rule_spec(ip, grant)} -j RETURN")
            applied += 1
        rules += [f"-s {ip} -p tcp -j REJECT --reject-with tcp-reset",
                  f"-s {ip} -j REJECT --reject-with icmp-port-unreachable"]
    _acl_ensure_chain()
    payload = "\n".join(["*filter", f"-F {ACL_CHAIN}"] +
                        [f"-A {ACL_CHAIN} {r}" for r in rules] + ["COMMIT", ""])
    # Atomic commit: if iptables rejects a rule, previous rules remain active.
    subprocess.run(["iptables-restore", "--noflush", "--wait", "5"], input=payload,
                   text=True, check=True, capture_output=True, timeout=10)
    return applied


ACL_WEB_CHAIN = "WG_ACL_WEB"
# Куда уводить веб-запрос к закрытому сервису: порт клиента → порт страницы.
# 443 отдельно, потому что там нужен TLS, и отвечать по нему должен слушатель
# с сертификатом, а не обычный HTTP.
# Слева — порт, на который стучится человек, справа — порт страницы отказа.
# 443 уводится на 8443: там слушает страница отказа с сертификатом.
ACL_WEB_PORTS = {80: 80, 8080: 80, 8096: 80, 3000: 80, 443: 8443}
BLOCK_PAGE_IP = "10.13.13.1"            # страница отказа живёт на самом узле


def _acl_web_ensure_chain():
    subprocess.run(f"iptables -t nat -N {ACL_WEB_CHAIN}", shell=True,
                   stderr=subprocess.DEVNULL)
    hook = f"-d {TUNNEL_NET} -j {ACL_WEB_CHAIN}"
    # PREROUTING — для пиров, OUTPUT — для запросов, рождённых на узле.
    for chain in ("PREROUTING", "OUTPUT"):
        check = subprocess.run(f"iptables -t nat -C {chain} {hook}", shell=True,
                               stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        if check.returncode != 0:
            subprocess.run(f"iptables -t nat -A {chain} {hook}", shell=True,
                           stderr=subprocess.DEVNULL)


def apply_acl_web(peers):
    """Веб-запрос к закрытому сервису уводит на страницу отказа.

    Зеркалит разрешения из основной цепочки: сначала RETURN для всего, что роль
    открыла, и только потом заворот. Иначе человек, которому сервис РАЗРЕШЁН,
    попал бы на страницу отказа вместо самого сервиса.

    Запрос после заворота адресован уже самому узлу и уходит в INPUT, поэтому
    запрет в FORWARD его не касается — порядок таблиц тут работает на нас."""
    import ipaddress
    rules = [f"-d {BLOCK_PAGE_IP} -j RETURN"]
    for peer in peers:
        ip = str(ipaddress.IPv4Address(peer["ip"]))
        for grant in peer.get("allow", []):
            rules.append(f"{_acl_rule_spec(ip, grant)} -j RETURN")
        for port, target in ACL_WEB_PORTS.items():
            rules.append(f"-s {ip} -p tcp --dport {port} -j DNAT "
                         f"--to-destination {BLOCK_PAGE_IP}:{target}")
    _acl_web_ensure_chain()
    payload = "\n".join(["*nat", f"-F {ACL_WEB_CHAIN}"] +
                        [f"-A {ACL_WEB_CHAIN} {r}" for r in rules] + ["COMMIT", ""])
    subprocess.run(["iptables-restore", "--noflush", "--wait", "5"], input=payload,
                   text=True, check=True, capture_output=True, timeout=10)


def save_acl_state(peers):
    try:
        with open(ACL_STATE_FILE, "w") as f:
            json.dump({"peers": peers, "saved_at": int(time.time())}, f)
    except Exception as e:
        print(f"ACL state save warning: {e}")


def rebuild_acl():
    """Восстанавливает доступы после перезапуска контейнера: setup_network() чистит
    таблицы при каждом старте, поэтому состояние держим на диске, рядом с конфигом."""
    peers = []
    try:
        if os.path.exists(ACL_STATE_FILE):
            with open(ACL_STATE_FILE) as f:
                peers = (json.load(f) or {}).get("peers", [])
    except Exception as e:
        print(f"ACL state read warning: {e}")
    apply_acl(peers)
    apply_acl_web(peers)


# --- ФИЛЬТРАЦИЯ САЙТОВ ПО КАТЕГОРИЯМ --------------------------------------
# Фильтрует отдельный процесс (dnsfilter.py), здесь только две вещи: состояние
# на диске и заворот 53-го порта на себя для тех, у кого фильтры включены.
#
# Заворот нужен потому, что в уже выданных конфигах записан внешний DNS. Менять
# их означало бы перевыпуск всем — вместо этого узел молча забирает запросы себе,
# и только у тех, кого это касается. Ни один существующий конфиг не меняется.
DNS_CHAIN = "DNS_REDIR"
DNS_STATE_FILE = f"{CONF_DIR}/dns_filter.json"
DNS_LOCAL_IP = "10.13.13.1"


def ensure_block_page_reachable():
    """Заворот 443 → 8443 для самого узла.

    Резолвер отвечает на закрытый домен адресом узла. По 80 браузер попадает на
    страницу отказа, а по 443 — сюда: HTTPS-страница отказа слушает 8443.

    Раньше этот заворот жил в цепочке доступов и строился по людям с ролями.
    У остальных — то есть у всех, кому включены только фильтры, — человек
    получал ошибку соединения вместо объяснения, почему сайт закрыт.

    Правило безопасно: на 10.13.13.1:443 нет ничего, кроме страницы отказа.
    """
    for chain in ("PREROUTING", "OUTPUT"):
        rule = (f"-d {BLOCK_PAGE_IP} -p tcp --dport 443 "
                f"-j REDIRECT --to-ports 8443")
        check = subprocess.run(f"iptables -t nat -C {chain} {rule}", shell=True,
                               stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        if check.returncode != 0:
            subprocess.run(f"iptables -t nat -A {chain} {rule}", shell=True,
                           stderr=subprocess.DEVNULL)


def _dns_ensure_chain():
    subprocess.run(f"iptables -t nat -N {DNS_CHAIN}", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run(f"iptables -t nat -F {DNS_CHAIN}", shell=True, stderr=subprocess.DEVNULL)
    hook = f"-i wg0 -j {DNS_CHAIN}"
    check = subprocess.run(f"iptables -t nat -C PREROUTING {hook}", shell=True,
                           stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    if check.returncode != 0:
        subprocess.run(f"iptables -t nat -I PREROUTING 1 {hook}", shell=True,
                       stderr=subprocess.DEVNULL)
    # Заворот страницы — рядом: он нужен ровно тем же людям и по тому же поводу.
    ensure_block_page_reachable()


def read_dns_full_state():
    """Всё сохранённое состояние фильтров целиком."""
    try:
        with open(DNS_STATE_FILE) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def read_dns_clients():
    """Кому включена фильтрация — из сохранённого состояния."""
    try:
        with open(DNS_STATE_FILE) as f:
            return (json.load(f) or {}).get("clients", {})
    except Exception:
        return {}


def rebuild_dns_chain(clients=None, names=None, everyone=None):
    """Пересобирает цепочку заворота DNS ЦЕЛИКОМ.

    Источников два — фильтрация по людям и свои имена, — а цепочка одна.
    Раньше каждый пересобирал её сам и стирал чужие правила: включили фильтр —
    перестали отвечать имена, завели имя — перестала работать фильтрация.
    Поэтому единственная сборка, и она всегда учитывает оба источника.

    Что не передали — берётся с диска: вызывающему не нужно знать про чужое
    состояние, чтобы не затереть его."""
    if clients is None:
        clients = read_dns_clients()
    if names is None:
        names = read_dns_names()
    if everyone is None:
        state = read_dns_full_state()
        everyone = bool(state.get("common") or state.get("custom"))

    _dns_ensure_chain()
    redirected = 0
    # Сначала адресные правила фильтрации: они уже, и должны стоять выше.
    for ip, cats in (clients or {}).items():
        if not cats:
            continue
        for proto in ("udp", "tcp"):
            subprocess.run(
                f"iptables -t nat -A {DNS_CHAIN} -s {ip} -p {proto} --dport 53 "
                f"-j DNAT --to-destination {DNS_LOCAL_IP}:53",
                shell=True, stderr=subprocess.DEVNULL)
        redirected += 1

    # Затем общий заворот: он нужен и ради имён, и ради общих правил
    # фильтрации — и то и другое действует на всех.
    if names or everyone:
        for proto in ("udp", "tcp"):
            subprocess.run(
                f"iptables -t nat -A {DNS_CHAIN} -s {VPN_SUBNET}/24 -p {proto} "
                f"--dport 53 -j DNAT --to-destination {DNS_LOCAL_IP}:53",
                shell=True, stderr=subprocess.DEVNULL)

    # Запрет обходного DNS — тем же адресам, что и заворот. Чей DNS мы
    # забираем, тому закрываем и путь мимо нас (DNS поверх TLS и HTTPS):
    # телефон по умолчанию спрашивает именно так, и фильтр без этого не
    # видит ни одного запроса. Остальных не трогаем: их обычный DNS идёт к
    # 1.1.1.1 напрямую, и закрыть его значило бы выключить им интернет.
    for chain in (DOH_SEL, DOH_CHAIN):
        subprocess.run(f"iptables -N {chain}", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run(f"iptables -F {DOH_SEL}", shell=True, stderr=subprocess.DEVNULL)
    # Агент в Германии — не человек, его путь не трогаем.
    subprocess.run(f"iptables -A {DOH_SEL} -s {DE_AGENT_IP} -j RETURN",
                   shell=True, stderr=subprocess.DEVNULL)
    if names or everyone:
        sources = [f"{VPN_SUBNET}/24"]
    else:
        sources = [ip for ip, cats in (clients or {}).items() if cats]
    for src in sources:
        subprocess.run(f"iptables -A {DOH_SEL} -s {src} -j {DOH_CHAIN}",
                       shell=True, stderr=subprocess.DEVNULL)
    return redirected


def apply_dns_filters(clients, everyone=False):
    """clients: {адрес: [категории]}. Пустой список категорий = фильтров нет.

    `everyone` — когда есть общие правила: тогда через узел должен идти DNS
    всей туннельной сети, иначе общий запрет не действовал бы ни на кого,
    кроме тех, кому и так включили личные категории."""
    return rebuild_dns_chain(clients=clients, everyone=everyone)


DNS_NAMES_FILE = f"{CONF_DIR}/dns_names.json"


def apply_dns_names(names, upstreams=None, zone=None, fallbacks=None):
    """Записывает таблицу имён и пересобирает заворот DNS.

    Заворот общий, а не по адресам: имя должно работать у всех, иначе «зайди на
    дом.vpn» превращается в «зайди, если тебе включили». Пока имён нет ни одного,
    ничего не заворачиваем — поведение остаётся прежним, как было до этой
    возможности."""
    with open(DNS_NAMES_FILE, "w") as f:
        json.dump({"names": names or {}, "upstreams": upstreams or {},
                   "fallbacks": fallbacks or {},
                   "zone": zone or "", "saved_at": int(time.time())}, f)
    rebuild_dns_chain(names=names)
    return len(names or {})


def dns_search_zone():
    """Зона имён, если она есть. Идёт в новые конфиги поисковым доменом.

    Смысл в одном: человек набирает «homelab», а система сама достраивает до
    «homelab.имя-узла». Без этого третий уровень приходится набирать руками
    каждый раз, а это ровно та мелочь, из-за которой удобной вещью перестают
    пользоваться.
    """
    try:
        with open(DNS_NAMES_FILE) as f:
            return str(json.load(f).get("zone") or "").strip().lower()
    except Exception:
        return ""


def read_dns_names():
    try:
        with open(DNS_NAMES_FILE) as f:
            return (json.load(f) or {}).get("names", {})
    except Exception:
        return {}


def _pool_net(entry):
    """Подсеть IPv4 из строки группы — или None, если это домен."""
    try:
        net = ipaddress.ip_network(str(entry).strip(), strict=False)
    except ValueError:
        return None
    return str(net) if net.version == 4 else None


MASK_PREFIXES = ("маска:", "mask:")


def _pool_mask(entry):
    """Имя-маска из строки группы («маска:nalog.ru») — или None."""
    e = str(entry).strip().lower()
    for p in MASK_PREFIXES:
        if e.startswith(p):
            name = e[len(p):].strip().strip(".")
            if re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", name) and len(name) < 200:
                return name
    return None


def save_pool_list(key, entries):
    """Свой пул — обычный файл категории в кэше узла.

    Так резолверу не нужно знать, что пул чем-то отличается от встроенной
    категории: он и не отличается, кроме того, что список пришёл от владельца,
    а не скачан.

    Подсети из той же группы лежат отдельным файлом <ключ>.nets: их режет не
    резолвер, а файрвол. Нужно для приложений, которые при закрытом DNS идут
    на зашитые в них адреса, — Likee так и делает.

    Маски («маска:nalog.ru») — в файле <ключ>.masks. Это имя, которым
    приложение представляется в начале шифрованного соединения, хотя идёт на
    свой сервер: Likee называет себя nalog.ru и ya.ru на портах вроде 21278.
    Настоящие сайты так не делают — они на 443.
    """
    safe = "".join(c for c in key if c.isalnum() or c in "-_")[:40]
    if not safe:
        return
    nets = sorted({n for n in (_pool_net(e) for e in entries) if n})
    masks = sorted({m for m in (_pool_mask(e) for e in entries) if m})
    domains = [e for e in entries if not _pool_net(e) and not _pool_mask(e)
               and not str(e).strip().lower().startswith(MASK_PREFIXES)]
    path = f"{CONF_DIR}/cache/dns/{safe}.txt"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(domains))
        for ext, items in (("nets", nets), ("masks", masks)):
            xpath = f"{CONF_DIR}/cache/dns/{safe}.{ext}"
            if items:
                with open(xpath, "w", encoding="utf-8") as f:
                    f.write("\n".join(items))
            elif os.path.exists(xpath):
                os.remove(xpath)
    except OSError as e:
        print(f"Свой пул {safe}: {e}")


POOL_NET_CHAIN = "FLT_NETS"


def _pool_set_name(key):
    """Имя ipset для группы: у ipset предел 31 знак, ключ бывает длиннее."""
    import hashlib
    return "fn_" + hashlib.blake2b(key.encode(), digest_size=6).hexdigest()


def _read_pool_files(ext, valid):
    """Ключ группы → строки из её файла <ключ>.<ext>, прошедшие проверку."""
    cache = f"{CONF_DIR}/cache/dns"
    out = {}
    try:
        names = os.listdir(cache)
    except OSError:
        return out
    for fn in names:
        if not fn.endswith("." + ext):
            continue
        try:
            with open(os.path.join(cache, fn), encoding="utf-8") as f:
                items = [l.strip() for l in f if valid(l.strip())]
        except OSError:
            continue
        if items:
            out[fn[:-len(ext) - 1]] = items
    return out


def read_pool_nets():
    """Ключ группы → её подсети, как они лежат в кэше."""
    return _read_pool_files("nets", _pool_net)


def read_pool_masks():
    """Ключ группы → её маски (имена без приставки)."""
    return _read_pool_files(
        "masks", lambda s: bool(re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", s)))


# Сколько доменов группы ловить ещё и по имени в начале соединения. Больше —
# много правил на одно ядро; свои группы обычно десятки строк, не тысячи.
SNI_MAX_DOMAINS = 300


def read_pool_domains():
    """Ключ группы → её домены (для ловли по имени), только небольшие группы.

    Читаем только файлы своих групп: списки встроенных категорий лежат рядом
    и весят сотни мегабайт — разбирать их на каждое применение нельзя."""
    cache = f"{CONF_DIR}/cache/dns"
    out = {}
    try:
        names = [fn for fn in os.listdir(cache)
                 if fn.startswith("pool_") and fn.endswith(".txt")]
    except OSError:
        return out
    for fn in names:
        try:
            with open(os.path.join(cache, fn), encoding="utf-8") as f:
                items = [l.strip() for l in f
                         if re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", l.strip())
                         and not _pool_net(l.strip())]
        except OSError:
            continue
        if items and len(items) <= SNI_MAX_DOMAINS:
            out[fn[:-4]] = items
    return out


def _sni_spec(domain):
    """Имя домена в первых пакетах соединения — на любом адресе и порту.

    Фильтр по DNS не видит приложение со своим резолвером: Likee узнаёт адреса
    через собственный HTTP DNS и идёт, например, в общий CloudFront. Но в
    начале шифрованного соединения он всё равно называет настоящее имя
    (bstream.…, *.likee.video) — по нему и ловим. Смотрим только первые
    пакеты соединения: дальше имени не бывает, а одно ядро узла не тратится
    на разбор всего потока."""
    return ("-p tcp -m connbytes --connbytes 0:5 --connbytes-dir original "
            "--connbytes-mode packets -m string --algo bm --from 40 --to 1500 "
            f"--string '{domain}'")


def _mask_spec(name):
    """Совпадение «соединение не на 443 представляется этим именем».

    Имя ищется в начале TLS ровно в том виде, в каком оно лежит в поле SNI:
    тип 0, два байта длины, само имя. Так «ya.ru» не совпадёт с «maya.ru»."""
    return ("-p tcp ! --dport 443 -m string --algo bm --from 40 --to 1500 "
            f"--hex-string '|00 00 {len(name):02x}|{name}'")


def apply_pool_nets(clients, common=None, except_clients=None):
    """Закрывает подсети групп по IP тем, кому группа включена.

    Фильтр по DNS не видит приложение, которое ходит на зашитые адреса:
    Likee при закрытых доменах подключается к сети Bigo напрямую. Здесь те же
    люди, что под группой в DNS, получают запрет и на её подсети. Исключения
    из общей категории действуют и тут.

    Маски группы режут здесь же: соединение не на 443, которое в начале
    называет себя именем из маски, сбрасывается. Это бьёт по маскировке,
    а не по хостингу: сервер Likee может переехать на любую машину в облаке,
    а представляться nalog.ru на порту 21278 будет всё так же. Возвращает
    число правил."""
    nets = read_pool_nets()
    masks = read_pool_masks()
    snis = read_pool_domains()
    common = [c for c in (common or []) if c in nets or c in masks or c in snis]
    except_clients = except_clients or {}

    subprocess.run(f"iptables -N {POOL_NET_CHAIN}", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run(f"iptables -F {POOL_NET_CHAIN}", shell=True, stderr=subprocess.DEVNULL)

    for key, lst in nets.items():
        name = _pool_set_name(key)
        batch = [f"create {name} hash:net -exist", f"flush {name}"]
        batch += [f"add {name} {n} -exist" for n in lst]
        subprocess.run("ipset restore", shell=True, input="\n".join(batch) + "\n",
                       text=True, stderr=subprocess.DEVNULL)

    rules = 0

    def add(spec):
        nonlocal rules
        subprocess.run(f"iptables -A {POOL_NET_CHAIN} {spec}", shell=True,
                       stderr=subprocess.DEVNULL)
        rules += 1

    # Клиент-сервер несёт трафик всех остальных — его не трогаем никогда.
    add(f"-s {DE_AGENT_IP} -j RETURN")
    def specs(key):
        """Совпадения группы: её подсети и её маски."""
        out = []
        if key in nets:
            out.append((f"-m set --match-set {_pool_set_name(key)} dst", "REJECT"))
        for m in masks.get(key, []):
            out.append((_mask_spec(m), "REJECT --reject-with tcp-reset"))
        for d in snis.get(key, []):
            out.append((_sni_spec(d), "REJECT --reject-with tcp-reset"))
        return out

    for ip, cats in (clients or {}).items():
        for key in cats:
            for spec, verdict in specs(key):
                add(f"-s {ip} {spec} -j {verdict}")
    for key in common:
        for spec, verdict in specs(key):
            for ip, cats in except_clients.items():
                if key in cats:
                    add(f"-s {ip} {spec} -j RETURN")
            add(f"-s {TUNNEL_NET} {spec} -j {verdict}")

    _insert_before_accept("FORWARD", f"-i wg0 -j {POOL_NET_CHAIN}")

    # Наборы групп, которых больше нет, — после того как на них не осталось правил.
    live = {_pool_set_name(k) for k in nets}
    sets = subprocess.run("ipset list -n", shell=True, capture_output=True,
                          text=True).stdout.split()
    for name in sets:
        if name.startswith("fn_") and name not in live:
            subprocess.run(f"ipset destroy {name}", shell=True, stderr=subprocess.DEVNULL)
    return rules


def gc_dns_cache(pool_keys):
    """Уборщик кэша списков. Удаляет:
      • списки и сборки своих групп, которых больше нет;
      • списки категорий, которых нет в коде (слитые в 8.66.6: scam,
        ransomware, tracking — и что будет слито потом);
      • сборки с устаревшим довеском (в имени отпечаток довеска);
      • временные файлы сборки, брошенные больше часа назад.
    Трогает только файлы кэша и только эти расширения. Возвращает список
    удалённого."""
    import dnsfilter
    cache = f"{CONF_DIR}/cache/dns"
    keep = set(dnsfilter.CATEGORIES) | {str(k) for k in (pool_keys or [])}
    removed = []
    try:
        names = os.listdir(cache)
    except OSError:
        return removed
    now = time.time()
    for fn in names:
        path = os.path.join(cache, fn)
        if not os.path.isfile(path):
            continue
        drop = False
        if fn.endswith(".tmp"):
            try:
                drop = now - os.path.getmtime(path) > 3600
            except OSError:
                drop = False
        elif fn.endswith(".txt") or fn.endswith(".src"):
            # .src — откуда скачан список категории; уходит вместе с ним.
            drop = fn[:-4] not in keep
        elif fn.endswith(".nets"):
            drop = fn[:-5] not in keep
        elif fn.endswith(".masks"):
            drop = fn[:-6] not in keep
        elif fn.endswith(".bin"):
            cat = fn.split(".", 1)[0]
            drop = cat not in keep or path != dnsfilter._bin_path_in(cache, cat)
        if drop:
            try:
                os.remove(path)
                removed.append(fn)
            except OSError:
                pass
    if removed:
        print(f"Кэш списков: убрано {len(removed)} — {', '.join(removed[:10])}")
    return removed


def save_dns_state(clients, bot_link="", common=None, custom=None,
                   allow_common=None, allow_clients=None, except_clients=None,
                   watch=None):
    try:
        with open(DNS_STATE_FILE, "w") as f:
            json.dump({"clients": clients, "bot_link": bot_link,
                       "common": list(common or []), "custom": list(custom or []),
                       "watch": list(watch or []),
                       # Разрешения проверяются раньше запретов: исключение,
                       # которое смотрят после, исключением не является.
                       "allow_common": list(allow_common or []),
                       "allow_clients": {k: list(v) for k, v in
                                         (allow_clients or {}).items()},
                       "except_clients": {k: list(v) for k, v in
                                          (except_clients or {}).items()},
                       "saved_at": int(time.time())}, f)
    except Exception as e:
        print(f"DNS state save warning: {e}")


def read_dns_state():
    try:
        if os.path.exists(DNS_STATE_FILE):
            with open(DNS_STATE_FILE) as f:
                return (json.load(f) or {}).get("clients", {})
    except Exception as e:
        print(f"DNS state read warning: {e}")
    return {}


def refresh_dns_lists(clients, common=None, watch=None):
    """Тянет списки только включённых категорий, в фоне — загрузка не должна
    задерживать ответ панели.

    Общие категории сюда тоже входят: без их списков общий запрет не сработал
    бы, а причина была бы не видна — фильтр просто не нашёл бы доменов."""
    cats = sorted({c for v in (clients or {}).values() for c in v}
                  | set(common or []) | set(watch or []))
    if not cats:
        return
    subprocess.Popen(f"bash /app/update_dns_lists.sh '{' '.join(cats)}'",
                     shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def rebuild_dns_filters():
    state = read_dns_full_state()
    apply_dns_filters(read_dns_state(),
                      everyone=bool(state.get("common") or state.get("custom")
                                    or state.get("watch")))
    # Подсети групп — тоже из сохранённого: после перезапуска контейнера
    # правил файрвола нет, а запрет должен остаться.
    apply_pool_nets(read_dns_state(), state.get("common") or [],
                    state.get("except_clients") or {})
    # Файл состояния читает и сам процесс фильтра — ссылка на бота лежит там же
    # и переживает перезапуск вместе с раскладкой.


# --- ПРОТОКОЛЫ -----------------------------------------------------------
# Свой вход у узла один — AmneziaWG. Состояние выключателя лежит на диске,
# чтобы решение владельца переживало перезапуск контейнера.
PROTO_STATE = f"{CONF_DIR}/protocols.json"


def proto_state():
    """Включён ли AmneziaWG. Нет файла — включён.

    В старом файле мог остаться ключ второго протокола — он больше ничего не
    значит и не читается."""
    try:
        if os.path.exists(PROTO_STATE):
            with open(PROTO_STATE) as f:
                s = json.load(f) or {}
                return {"awg": bool(s.get("awg", True))}
    except Exception as e:
        print(f"Состояние протоколов не читается: {e}")
    return {"awg": True}


def save_proto_state(state):
    try:
        with open(PROTO_STATE, "w") as f:
            json.dump(state, f)
    except Exception as e:
        print(f"Состояние протоколов не сохранилось: {e}")


def awg_up():
    setup_network()


def restore_peers():
    if not os.path.exists(CONF_FILE): return
    try:
        blocks = read_config_blocks()
        wg_feed("addconf", "".join(b for b in blocks if b.strip().startswith("[Peer]")))
    except Exception as e:
        print(f"Restore warning: {e}")

setup_network()

def get_server_pubkey():
    if os.path.exists(PUBLIC_KEY_FILE):
        with open(PUBLIC_KEY_FILE, "r") as f: return f.read().strip()
    return "UNKNOWN"

def get_next_ip():
    used_ips = set(["1", "254"]) # Резервируем .1 (RU) и .254 (DE)
    blocks = read_config_blocks()
    for b in blocks:
        ip_match = re.search(r"AllowedIPs\s*=\s*[\d\.]+\.(\d+)/32", b)
        if ip_match: used_ips.add(ip_match.group(1))

    for i in range(2, 253):
        if str(i) not in used_ips:
            base = VPN_SUBNET.rsplit('.', 1)[0]
            return f"{base}.{i}"
    raise Exception("IP Limit Reached")

# --- API ENDPOINTS ---

@app.get("/api/backup_config")
@_peer_config_locked
def get_backup_config():
    try:
        conf, priv, pub = "", "", ""
        if os.path.exists(CONF_FILE):
            with open(CONF_FILE, "r") as f: conf = f.read()
        if os.path.exists(PRIVATE_KEY_FILE):
            with open(PRIVATE_KEY_FILE, "r") as f: priv = f.read()
        if os.path.exists(PUBLIC_KEY_FILE):
            with open(PUBLIC_KEY_FILE, "r") as f: pub = f.read()
        return {"wg0.conf": conf, "private.key": priv, "public.key": pub}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/restore_config")
@_peer_config_locked
def restore_backup_config(data: BackupData):
    try:
        with open(CONF_FILE, "w") as f: f.write(data.conf)
        with open(PRIVATE_KEY_FILE, "w") as f: f.write(data.priv)
        with open(PUBLIC_KEY_FILE, "w") as f: f.write(data.pub)
        setup_network()
        return {"status": "restored"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/health")
def health_check():
    try:
        subprocess.run(["ip", "link", "show", "wg0"], check=True, capture_output=True)
        return {"status": "ok", "role": "RU_Master"}
    except Exception:
        raise HTTPException(status_code=500, detail="Interface wg0 is down")

@app.get("/api/status")
def status():
    try:
        output = subprocess.check_output(["wg", "show", "wg0", "dump"]).decode().strip().split('\n')
        total_peers, active_peers = 0, 0
        now = int(time.time())

        blocks = read_config_blocks()
        for b in blocks:
            if b.strip().startswith("[Peer]"): total_peers += 1

        if len(output) > 1:
            for line in output[1:]:
                parts = line.split('\t')
                if len(parts) >= 5:
                    try:
                        handshake = int(parts[4])
                        if handshake > 0 and (now - handshake) < 180: active_peers += 1
                    except ValueError: pass
        return {"peers_count": total_peers, "active_peers": active_peers, "status": "ok"}
    except Exception as e:
        return {"peers_count": 0, "active_peers": 0, "status": "error", "detail": str(e)}

@app.get("/api/peers")
@_peer_config_locked
def get_peers():
    try:
        output = subprocess.check_output(["wg", "show", "wg0", "dump"]).decode().strip().split('\n')
        pubkey_to_uuid = {}
        
        blocks = read_config_blocks()
        for b in blocks:
            uuid_match = re.search(r"# UUID = (\S+)", b)
            pub_match = re.search(r"PublicKey\s*=\s*(\S+)", b)
            if uuid_match and pub_match:
                pubkey_to_uuid[pub_match.group(1)] = uuid_match.group(1)

        peers =[]
        if len(output) > 1:
            for line in output[1:]:
                parts = line.split('\t')
                if len(parts) >= 7:
                    pubkey, endpoint = parts[0], parts[2]
                    # четвёртое поле wg-дампа — адрес пира в туннеле. Раньше просто
                    # выбрасывалось, из-за чего адрес негде было показать.
                    allowed = parts[3].split(",")[0].strip()
                    handshake = int(parts[4]) if parts[4].isdigit() else 0
                    rx, tx = int(parts[5]) if parts[5].isdigit() else 0, int(parts[6]) if parts[6].isdigit() else 0
                    peers.append({
                        "uuid": pubkey_to_uuid.get(pubkey, pubkey),
                        "public_key": pubkey,
                        "endpoint": endpoint,
                        "allowed_ips": allowed,
                        "latest_handshake": handshake,
                        "rx": rx, "tx": tx
                    })
        return peers
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/accounting")
def get_accounting():
    """Накопительные счётчики пакетов и байтов по адресам пиров.

    Мгновенной нагрузки здесь нет: пакеты в секунду считает сборщик в боте по
    разнице двух замеров. Так узел не хранит истории и остаётся без состояния."""
    try:
        return {"ts": int(time.time()), "peers": read_accounting()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/acl")
@_peer_config_locked
def set_acl(req: AclApply):
    """Принимает готовый список ограничений и применяет его целиком.

    Узел намеренно ничего не знает про роли: считать объединение прав — дело бота,
    у которого есть база. Сюда приходит уже готовый ответ на вопрос «кому куда можно»,
    а узел только раскладывает его в правила и запоминает на диск."""
    try:
        peers = [p.model_dump() if hasattr(p, "model_dump") else p.dict()
                 for p in req.peers]
        rules = apply_acl(peers)
        apply_acl_web(peers)
        save_acl_state(peers)
        return {"status": "ok", "peers": len(peers), "rules": rules}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/acl")
def get_acl():
    """Что реально стоит в правилах прямо сейчас — для аудита и сверки с базой."""
    try:
        out = subprocess.run(f"iptables -nvL {ACL_CHAIN}", shell=True,
                             capture_output=True, text=True).stdout
        state = {}
        if os.path.exists(ACL_STATE_FILE):
            with open(ACL_STATE_FILE) as f:
                state = json.load(f) or {}
        return {"saved_at": state.get("saved_at"),
                "peers": state.get("peers", []),
                "chain": out}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- ПОИСК МАСОК -------------------------------------------------------------
# Приложение, которое прячет свой трафик, в начале шифрованного соединения
# называет чужой сайт (Likee — nalog.ru, ya.ru) и идёт при этом не на 443, а на
# порт вроде 21278. Узел минуту смотрит на начала соединений одного устройства
# и отдаёт такие имена — владелец добавляет их в группу масками одной кнопкой.
#
# Что видно и что нет. Смотрятся только первые пакеты новых соединений, и
# отдаются только имена на нестандартных портах — обычные сайты на 443 в ответ
# не попадают вовсе. Ни содержимого, ни истории.

# Порты, где имя чужого сайта — норма, а не маскировка: почта, DNS поверх TLS,
# пуш-уведомления Google и Apple, второй HTTPS.
SNIFF_SKIP_PORTS = {80, 443, 853, 993, 995, 465, 587, 5223, 5228, 5229, 5230, 8443}
SNIFF_MAX_SECONDS = 90
_sniff_busy = {"on": False}


class SniffReq(BaseModel):
    ip: str
    seconds: int = 60


def _hello_sni(payload):
    """Имя из начала TLS (ClientHello) — или None."""
    import struct
    try:
        if payload[0] != 0x16 or payload[5] != 1:
            return None
        i = 9 + 2 + 32
        i += 1 + payload[i]
        i += 2 + struct.unpack("!H", payload[i:i + 2])[0]
        i += 1 + payload[i]
        end = i + 2 + struct.unpack("!H", payload[i:i + 2])[0]
        i += 2
        while i + 4 <= end:
            t, ln = struct.unpack("!HH", payload[i:i + 4])
            i += 4
            if t == 0:
                n = struct.unpack("!H", payload[i + 3:i + 5])[0]
                return payload[i + 5:i + 5 + n].decode("ascii", "replace").lower()
            i += ln
    except Exception:
        return None
    return None


def sniff_masks(ip, seconds, iface="wg0"):
    """Имена на нестандартных портах из начал соединений устройства ip."""
    import socket
    import struct
    src = socket.inet_aton(ip)
    found = {}
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    try:
        s.bind((iface, 0))
        s.settimeout(1)
        end = time.time() + seconds
        while time.time() < end:
            try:
                p = s.recv(65535)
            except socket.timeout:
                continue
            if len(p) < 40 or p[0] >> 4 != 4 or p[9] != 6 or p[12:16] != src:
                continue
            ihl = (p[0] & 15) * 4
            dport = struct.unpack("!H", p[ihl + 2:ihl + 4])[0]
            if dport in SNIFF_SKIP_PORTS:
                continue
            name = _hello_sni(p[ihl + ((p[ihl + 12] >> 4) * 4):])
            if not name or not re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", name):
                continue
            rec = found.setdefault(name, {"hits": 0, "ports": set()})
            rec["hits"] += 1
            rec["ports"].add(dport)
    finally:
        s.close()
    return [{"name": n, "hits": r["hits"], "ports": sorted(r["ports"])[:5]}
            for n, r in sorted(found.items(), key=lambda kv: -kv[1]["hits"])]


@app.post("/api/dns/sniff")
def sniff_endpoint(req: SniffReq):
    """Ищет маски у одного устройства. Одновременно — только один поиск."""
    try:
        addr = ipaddress.ip_address(req.ip)
    except ValueError:
        raise HTTPException(status_code=400, detail="не адрес")
    if addr not in ipaddress.ip_network(TUNNEL_NET) or str(addr) == DE_AGENT_IP:
        raise HTTPException(status_code=400, detail="адрес не из туннеля")
    if _sniff_busy["on"]:
        raise HTTPException(status_code=409, detail="поиск уже идёт")
    _sniff_busy["on"] = True
    try:
        seconds = max(10, min(int(req.seconds or 60), SNIFF_MAX_SECONDS))
        return {"status": "ok", "seconds": seconds,
                "candidates": sniff_masks(str(addr), seconds)}
    finally:
        _sniff_busy["on"] = False


@app.post("/api/dns/filters")
def set_dns_filters(req: DnsFilters):
    """Принимает готовую раскладку «кому какие категории» и применяет её.

    Узел не знает ни про людей, ни про роли — только про адреса: кто есть кто,
    знает бот, у которого база. Здесь заворачивается порт и сохраняется состояние,
    а сам разбор запросов делает отдельный процесс."""
    try:
        clients = {str(k): list(v) for k, v in (req.clients or {}).items()}
        # Сохраняем ДО применения: состояние на диске — источник правды для
        # пересборки цепочки, и если применить раньше, пересборка ради имён
        # прочитает старое и сотрёт только что поставленные правила.
        common = [str(c) for c in (req.common or [])]
        custom = [str(d).lower().strip().strip(".") for d in (req.custom or []) if d]
        allow_common = [str(d).lower().strip().strip(".")
                        for d in (req.allow_common or []) if d]
        allow_clients = {str(k): [str(d).lower().strip().strip(".") for d in v if d]
                         for k, v in (req.allow_clients or {}).items()}
        except_clients = {str(k): [str(c) for c in v if c]
                          for k, v in (req.except_clients or {}).items()}
        watch = [str(c) for c in (req.watch or [])]
        # Свои пулы пишем в кэш до применения: резолвер читает списки оттуда,
        # и категории без файла он считает пустыми.
        for key, domains in (req.pools or {}).items():
            save_pool_list(str(key), [str(d) for d in domains if d])
        # Заодно убираем мусор кэша: здесь, и только здесь, узел знает
        # актуальный список своих групп. Не прислали список (бот не смог его
        # прочитать) — группы не трогаем, иначе снесли бы их все.
        if req.pools is not None:
            gc_dns_cache(list(req.pools.keys()))

        save_dns_state(clients, req.bot_link or "", common, custom,
                       allow_common, allow_clients, except_clients, watch)
        # Общие правила, свой список и мягкий режим действуют на всех, поэтому
        # заворачивать DNS надо всем, а не только тем, у кого включены личные
        # категории: без заворота узел не увидит ни запрета, ни обращения.
        count = apply_dns_filters(clients, everyone=bool(common or custom or watch))
        apply_pool_nets(clients, common, except_clients)
        refresh_dns_lists(clients, common, watch)
        return {"status": "ok", "filtered": count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/dns/names")
def set_dns_names(req: DnsNames):
    """Принимает готовую таблицу «имя → адрес».

    Узел не знает ни про людей, ни про то, чьё это имя: адрес подставляет бот,
    у которого база. Поэтому перевыпуск ключа имя не ломает — просто приедет
    новая пара."""
    try:
        names = {str(k).lower().rstrip("."): str(v)
                 for k, v in (req.names or {}).items() if v}
        ups = {str(k): str(v) for k, v in (req.upstreams or {}).items() if v}
        fallbacks = {}
        for k, v in (getattr(req, "fallbacks", None) or {}).items():
            k = str(k)
            try:
                value = str(ipaddress.IPv4Address(str(v)))
            except ipaddress.AddressValueError:
                continue
            if k in ups and value != ups[k]:
                fallbacks[k] = value
        count = apply_dns_names(names, ups, (req.zone or "").strip().lower(), fallbacks)
        return {"status": "ok", "names": count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/dns/names")
def get_dns_names():
    try:
        return {"names": read_dns_names()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/dns/filters")
def get_dns_filters():
    """Что стоит сейчас: раскладка по адресам и размеры загруженных списков."""
    try:
        lists = {}
        cache = f"{CONF_DIR}/cache/dns"
        if os.path.isdir(cache):
            for name in os.listdir(cache):
                if name.endswith(".txt"):
                    path = os.path.join(cache, name)
                    with open(path, encoding="utf-8", errors="ignore") as f:
                        lists[name[:-4]] = sum(1 for line in f
                                               if line.strip() and not line.startswith("#"))
        return {"clients": read_dns_state(), "lists": lists}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/dns/hits")
def get_dns_hits(since: int = 0, limit: int = 500):
    """Попытки достучаться до закрытого — новее указанного времени.

    Узел знает только адрес в туннеле: кто за ним стоит и с какого внешнего
    адреса пришёл, знает бот. Поэтому здесь голые факты, а разбор — у него.
    """
    try:
        from dnsfilter import read_hits
        return {"hits": read_hits(since=since, limit=limit)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/dns/bypass-status")
def api_dns_bypass_status():
    """Сколько правил запрета обходного DNS стоит сейчас.

    Нужна сверке: без этого запрета фильтр держится на честном слове телефона,
    а телефон по умолчанию спрашивает имена мимо нас."""
    out = subprocess.run(f"iptables -S {DOH_CHAIN}", shell=True,
                         capture_output=True, text=True).stdout
    rules = [l for l in out.splitlines() if l.startswith("-A ")]
    hooked = 0
    for chain in ("FORWARD", "OUTPUT"):
        body = subprocess.run(f"iptables -S {chain}", shell=True,
                              capture_output=True, text=True).stdout
        if DOH_CHAIN in body:
            hooked += 1
    return {"rules": len(rules), "hooked": hooked}


@app.get("/api/awg/status")
def api_awg_status():
    """Состояние AmneziaWG — для экрана администрирования."""
    try:
        state = proto_state()
        awg_up_now = subprocess.run("ip link show wg0 up", shell=True,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL).returncode == 0
        # Порт и обфускация лежат в конфиге интерфейса — читаем оттуда, а не
        # держим вторую копию в настройках: копия однажды разойдётся с правдой.
        port, obf = 0, {}
        try:
            head = read_config_blocks()[0]
            m = re.search(r"ListenPort\s*=\s*(\d+)", head)
            if m:
                port = int(m.group(1))
            for key in ("Jc", "Jmin", "Jmax", "S1", "S2", "H1", "H2", "H3", "H4"):
                m = re.search(rf"^{key}\s*=\s*(\S+)", head, re.MULTILINE)
                if m:
                    obf[key] = m.group(1)
        except Exception:
            pass

        # Онлайн — по свежему рукопожатию, тем же мерилом, что и везде.
        online = 0
        try:
            now = int(time.time())
            dump = subprocess.run("wg show wg0 dump", shell=True,
                                  capture_output=True, text=True).stdout.splitlines()
            for line in dump[1:]:
                parts = line.split("	")
                if len(parts) >= 5 and parts[4].isdigit():
                    hs = int(parts[4])
                    if hs and now - hs < 180:
                        online += 1
        except Exception:
            online = -1

        return {
            "awg": {"enabled": state["awg"], "up": awg_up_now,
                    "peers": len(read_config_blocks()) - 1,
                    "port": port, "obfuscation": obf, "online": online}
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/protocols")
def api_protocols(req: ProtocolSwitch):
    """Включение AmneziaWG.

    Выключить единственный вход нельзя: узел остался бы без связи, а вернуть
    его можно было бы только руками по SSH."""
    try:
        if req.name != "awg":
            raise RuntimeError("неизвестный протокол")
        if not req.enabled:
            raise RuntimeError("AmneziaWG — единственный вход узла, выключать его нельзя")
        state = proto_state()
        state["awg"] = True
        save_proto_state(state)
        awg_up()
        return {"status": "ok", "state": state, "note": "поднят"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/reload")
@_peer_config_locked
def reload_vpn():
    try:
        setup_network()
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- DE-FAILOVER (порт vpn-watchdog из OpenWRT) --------------------------------
# table 200 в норме = `default dev wg0` → мир/РКН-трафик уходит в Германию.
# Если DE лёг, этот трафик попадает в чёрную дыру. Fallback = зеркалим основной
# default-маршрут в table 200 → мир-трафик выходит НАПРЯМУЮ через eth0 (NAT уже есть),
# юзер не теряет интернет (РКН-сайты недоступны, пока DE не вернётся). Restore
# возвращает `default dev wg0`. Переключение атомарное и полностью обратимое.
DE_ROUTE_MODE_FILE = "/run/de_route_mode"

def _main_default_route():
    """Первый default-маршрут основной таблицы (в контейнере: 'via <docker-gw> dev eth0')."""
    out = subprocess.run("ip route show default", shell=True,
                         capture_output=True, text=True).stdout.strip()
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("default") and "wg0" not in line:
            return line
    return ""

def _set_de_route(mode):
    """mode='fallback' → мир-трафик напрямую через eth0; mode='vpn' → через DE (wg0)."""
    if mode == "fallback":
        dr = _main_default_route()
        if not dr:
            return False, "не нашёл основной default-маршрут"
        spec = dr[len("default"):].strip()   # 'via X dev eth0'
        subprocess.run(f"ip route replace default {spec} table 200",
                       shell=True, stderr=subprocess.DEVNULL)
    else:
        # Германия всегда на wg0: второго интерфейса (переезд на новый ключ)
        # больше нет.
        subprocess.run("ip route replace default dev wg0 table 200",
                       shell=True, stderr=subprocess.DEVNULL)
        mode = "vpn"
    try:
        with open(DE_ROUTE_MODE_FILE, "w") as f: f.write(mode)
    except Exception:
        pass
    return True, mode

@app.post("/routing/de-fallback")
def de_fallback():
    ok, detail = _set_de_route("fallback")
    if not ok:
        raise HTTPException(status_code=500, detail=detail)
    return {"ok": True, "mode": "fallback", "detail": detail}

@app.post("/routing/de-restore")
def de_restore():
    ok, detail = _set_de_route("vpn")
    return {"ok": ok, "mode": "vpn", "detail": detail}

@app.get("/routing/de-mode")
def de_mode():
    try:
        with open(DE_ROUTE_MODE_FILE) as f:
            return {"mode": f.read().strip() or "vpn"}
    except Exception:
        return {"mode": "vpn"}

class BypassCheck(BaseModel):
    cidrs: List[str]

@app.post("/routing/bypass-check")
def bypass_check(req: BypassCheck):
    """Валидация bypass-кандидатов (guard из OpenWRT): бот зовёт перед сохранением,
    чтобы отбраковать широкие/служебные CIDR с понятной причиной."""
    return {"results": [
        {"cidr": c, "ok": (r := bypass_safe(c))[0], "reason": r[1]}
        for c in req.cidrs
    ]}

@app.post("/api/peers")
@_peer_config_locked
def create_peer(req: PeerCreate):
    try:
        priv_key = subprocess.check_output(["wg", "genkey"]).decode().strip()
        proc = subprocess.Popen(["wg", "pubkey"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        pub_key, _ = proc.communicate(input=priv_key.encode())
        pub_key = pub_key.decode().strip()
        
        server_pub = get_server_pubkey()
        
        is_de_agent = (req.name == "DE_AGENT")
        client_ip = "10.13.13.254" if is_de_agent else get_next_ip()
        # Свой uuid выдумываем, только если мастер не дал своего.
        uid = (req.uid or "").strip() or str(uuid.uuid4())
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid) or any(c in req.name for c in "\r\n"):
            raise HTTPException(status_code=400, detail="Invalid peer identity")
        if any(_has_uuid(b, uid) for b in read_config_blocks()):
            raise HTTPException(status_code=409, detail="Peer UUID already exists")

        target_dns = "94.140.14.14, 94.140.15.15" if req.dns_type == "adblock" else "1.1.1.1, 1.0.0.1"

        # Поисковый домен. Клиенты WireGuard понимают в строке DNS не только
        # адреса: имя без точек-адреса они кладут в список поиска системы. Тогда
        # короткое «homelab» достраивается до полного самой системой — надёжнее,
        # чем если бы это делали мы.
        #
        # Агенту не нужен: он не человек и в адресную строку ничего не набирает.
        _zone = "" if is_de_agent else dns_search_zone()
        search_suffix = (", " + _zone) if _zone else ""

        client_allowed_ips = "10.13.13.0/24" if is_de_agent else build_split_allowed_ips(req.bypass_cidrs)

        server_allowed_ips = "0.0.0.0/0, 10.13.13.254/32" if is_de_agent else f"{client_ip}/32"

        config_content = f"""
[Interface]
PrivateKey = {priv_key}
Address = {client_ip}/32
DNS = {target_dns}{search_suffix}
MTU = 1280
{OBFUSCATION_PARAMS}

[Peer]
PublicKey = {server_pub}
Endpoint = {FINAL_SERVER_IP}:{SERVER_PORT}
AllowedIPs = {client_allowed_ips}
PersistentKeepalive = 25"""

        peer_block = f"\n[Peer]\n# Name = {req.name}\n# UUID = {uid}\nPublicKey = {pub_key}\nAllowedIPs = {server_allowed_ips}\n"
        
        # First apply the kernel change; only a successfully created peer is persisted.
        run_cmd(["wg", "set", "wg0", "peer", pub_key, "allowed-ips", server_allowed_ips])
        try:
            _write_peer_config("".join(read_config_blocks()) + peer_block)
        except Exception:
            run_cmd(["wg", "set", "wg0", "peer", pub_key, "remove"])
            raise
        if not is_de_agent:
            acct_add(client_ip)

        return {"uid": uid, "config": config_content, "client_ip": client_ip}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/kill_ghost")
@_peer_config_locked
def kill_ghost(target: GhostTarget):
    try:
        run_cmd(["wg", "set", "wg0", "peer", target.public_key, "remove"])
        if target.purge_config:
            blocks = read_config_blocks()
            new_blocks =[]
            for b in blocks:
                if (b.strip().startswith("[Peer]") or b.strip().startswith("# PAUSED")) and f"PublicKey = {target.public_key}" in b:
                    continue 
                new_blocks.append(b)
            _write_peer_config("".join(new_blocks))
        return {"status": "killed"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/peers/{uid}/pause")
@_peer_config_locked
def pause_peer(uid: str):
    try:
        blocks = read_config_blocks()
        new_blocks =[]
        found = False
        for b in blocks:
            if _has_uuid(b, uid):
                found = True
                if b.strip().startswith("# PAUSED"):
                    new_blocks.append(b)
                    continue
                pub_match = re.search(r"PublicKey\s*=\s*(\S+)", b)
                if pub_match:
                    run_cmd(["wg", "set", "wg0", "peer", pub_match.group(1).strip(), "remove"])
                paused_b = "\n".join([f"# PAUSED {line}" if line.strip() else line for line in b.splitlines()]) + "\n"
                new_blocks.append(paused_b)
            else:
                new_blocks.append(b)

        if not found: raise HTTPException(status_code=404, detail="Peer not found")
        _write_peer_config("".join(new_blocks))
        return {"status": "paused"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/peers/{uid}/resume")
@_peer_config_locked
def resume_peer(uid: str):
    try:
        blocks = read_config_blocks()
        new_blocks =[]
        found = False
        for b in blocks:
            if _has_uuid(b, uid):
                found = True
                if not b.strip().startswith("# PAUSED"):
                    # Ключ, выпущенный, пока человек стоял на паузе: в файле он
                    # рабочий, а из туннеля его снял сторож. Раньше снятие паузы
                    # его пропускало — пауза снята, а ключ так и не подключался
                    # до перезапуска узла. Возвращаем и его.
                    new_blocks.append(b)
                    pub_match = re.search(r"PublicKey\s*=\s*(\S+)", b)
                    ip_match = re.search(r"AllowedIPs\s*=\s*(\S+)", b)
                    if pub_match and ip_match:
                        run_cmd(["wg", "set", "wg0", "peer", pub_match.group(1).strip(), "allowed-ips", ip_match.group(1).strip()])
                    continue
                active_b = "\n".join([line.replace("# PAUSED ", "", 1) for line in b.splitlines()]) + "\n"
                new_blocks.append(active_b)
                pub_match = re.search(r"PublicKey\s*=\s*(\S+)", active_b)
                ip_match = re.search(r"AllowedIPs\s*=\s*(\S+)", active_b)
                if pub_match and ip_match:
                    run_cmd(["wg", "set", "wg0", "peer", pub_match.group(1).strip(), "allowed-ips", ip_match.group(1).strip()])
            else:
                new_blocks.append(b)

        if not found: raise HTTPException(status_code=404, detail="Paused peer not found")
        _write_peer_config("".join(new_blocks))
        return {"status": "resumed"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/peers/{uid}/retire")
@_peer_config_locked
def retire_peer(uid: str):
    """Помечает пира отработавшим, НЕ снимая его.

    При перевыпуске старый ключ обязан работать, пока человек не подключился
    новым: иначе перевыпуск рвёт связь. Но uuid у них теперь общий — человек
    ведь тот же, — и различать их надо. Помеченный возит трафик как прежде, а
    в списке выглядит как `retired-<uuid>`.

    Снимает его потом обычное удаление, по этому же помеченному имени.
    """
    try:
        blocks = read_config_blocks()
        old_uid = f"retired-{uid}"
        active = [b for b in blocks if _has_uuid(b, uid)]
        retired = [b for b in blocks if _has_uuid(b, old_uid)]
        if retired:
            if active:
                raise HTTPException(status_code=409, detail="Previous reissue is still pending")
            return {"status": "retired", "uid": old_uid}
        if len(active) != 1:
            raise HTTPException(status_code=404, detail="Peer not found")
        out = [re.sub(r"(?m)(# UUID = )" + re.escape(uid) + r"(?=[ \t]*$)",
                      lambda m: m.group(1) + old_uid, b, count=1)
               if _has_uuid(b, uid) else b for b in blocks]
        _write_peer_config("".join(out))
        return {"status": "retired", "uid": f"retired-{uid}"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/peers/{uid}")
@_peer_config_locked
def delete_peer(uid: str):
    try:
        blocks = read_config_blocks()
        new_blocks =[]
        found = False
        for b in blocks:
            if _has_uuid(b, uid):
                found = True
                pub_match = re.search(r"PublicKey\s*=\s*(\S+)", b)
                if pub_match:
                    run_cmd(["wg", "set", "wg0", "peer", pub_match.group(1).strip(), "remove"])
                ip_match = re.search(r"AllowedIPs\s*=\s*([\d.]+)/32", b)
                if ip_match:
                    acct_del(ip_match.group(1))     # счётчик уходит вместе с пиром
                continue 
            new_blocks.append(b)

        if not found: raise HTTPException(status_code=404, detail="Peer not found")
        _write_peer_config("".join(new_blocks))
        return {"status": "deleted"}
    except HTTPException: raise
    except Exception as e: raise HTTPException(status_code=500, detail=str(e))