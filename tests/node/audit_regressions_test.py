# -*- coding: utf-8 -*-
"""Аудит узла: настоящие wg/iptables в изолированном контейнере; фиктивные ключи."""
import concurrent.futures
import os
import subprocess
import tempfile
import time
from pathlib import Path
import sys
sys.path.insert(0, '/app')
import api

fails = []
def check(label, assertion):
    print(("OK " if assertion else "ПРОВАЛ ") + label)
    if not assertion:
        fails.append(label)

def sh(*args):
    return subprocess.check_output(args, text=True).strip()

with tempfile.TemporaryDirectory() as tmp:
    api.CONF_FILE = str(Path(tmp) / "wg0.conf")
    api.PRIVATE_KEY_FILE = str(Path(tmp) / "private.key")
    api.PUBLIC_KEY_FILE = str(Path(tmp) / "public.key")
    priv = sh("wg", "genkey")
    pub = subprocess.check_output(["wg", "pubkey"], input=priv, text=True).strip()
    Path(api.PRIVATE_KEY_FILE).write_text(priv)
    Path(api.PUBLIC_KEY_FILE).write_text(pub)
    Path(api.CONF_FILE).write_text("[Interface]\nPrivateKey = " + priv + "\n")
    subprocess.run(["ip", "link", "delete", "wg0"], capture_output=True)
    if subprocess.run(["ip", "link", "add", "wg0", "type", "wireguard"], capture_output=True).returncode:
        subprocess.run(["wireguard-go", "wg0"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["wg", "set", "wg0", "private-key", api.PRIVATE_KEY_FILE], check=True)

    def req(uid):
        return api.PeerCreate(name=uid, uid=uid)

    original = api.get_next_ip
    def race():
        ip = original()
        time.sleep(.2)
        return ip
    api.get_next_ip = race
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        a, b = list(pool.map(lambda x: api.create_peer(req(x)), ["audit-1", "audit-10"]))
    api.get_next_ip = original
    check("одновременная выдача двух пиров назначает разные IP", a["client_ip"] != b["client_ip"])

    api.delete_peer("audit-1")
    peers = {p["uuid"] for p in api.get_peers()}
    check("удаление UUID не затрагивает ключ с общим префиксом", "audit-10" in peers and "audit-1" not in peers)

    c = api.create_peer(req("audit-fail"))
    original_cmd = api.run_cmd
    def fail_remove(cmd):
        if isinstance(cmd, list) and "remove" in cmd:
            raise RuntimeError("fixture: wg remove failed")
        return original_cmd(cmd)
    api.run_cmd = fail_remove
    raised = False
    try:
        api.delete_peer("audit-fail")
    except Exception:
        raised = True
    finally:
        api.run_cmd = original_cmd
    check("ошибка wg remove не выдаётся за удаление", raised and
          "# UUID = audit-fail\n" in Path(api.CONF_FILE).read_text())

    # Две таблицы правил: ошибочный порт не должен ни сбросить предыдущую ACL,
    # ни отчитаться об успехе. Изначальная политика реально стоит в iptables.
    peers = [{"ip":"10.13.13.7","allow":[{"cidr":"10.13.13.5/32","proto":"tcp","port":22}]}]
    bad = [{"ip":"10.13.13.7","allow":[{"cidr":"10.13.13.5/32","proto":"tcp","port":70000}]}]
    api.apply_acl(peers)
    api.apply_acl_web(peers)
    before = sh("iptables", "-S", api.ACL_CHAIN)
    before_web = sh("iptables", "-t", "nat", "-S", api.ACL_WEB_CHAIN)
    for name, func, cmd, expected in (
        ("ACL",api.apply_acl,("iptables","-S",api.ACL_CHAIN),before),
        ("NAT страницы отказа",api.apply_acl_web,("iptables","-t","nat","-S",api.ACL_WEB_CHAIN),before_web),
    ):
        rejected = False
        try:
            func(bad)
        except Exception:
            rejected = True
        check(name + ": неверное правило отвергнуто, старые правила сохранены",
              rejected and sh(*cmd) == expected)
    subprocess.run(["ip","link","delete","wg0"],capture_output=True)

print("ВСЁ ПРОШЛО" if not fails else "ПРОВАЛЫ: " + "; ".join(fails))
raise SystemExit(1 if fails else 0)

