# -*- coding: utf-8 -*-
"""DE: действительный запуск штатного entrypoint и повторный reload в контейнере."""
import os
import subprocess
import time
import urllib.request
from pathlib import Path
import sys
sys.path.insert(0, '/app')
import api

fails = []
def check(label, assertion):
    print(("OK " if assertion else "ПРОВАЛ ") + label)
    if not assertion:
        fails.append(label)

def keypair():
    private = subprocess.check_output(["wg","genkey"],text=True).strip()
    public = subprocess.check_output(["wg","pubkey"],text=True,input=private).strip()
    return private, public

priv,_ = keypair()
_, server1 = keypair()
_, server2 = keypair()
def make(server, port):
    return f"""[Interface]
PrivateKey = {priv}
Address = 10.13.13.254/32
DNS = 1.1.1.1
[Peer]
PublicKey = {server}
AllowedIPs = 10.13.13.0/24
Endpoint = 127.0.0.1:{port}
"""

Path(api.CONF_FILE).write_text(make(server1,51820))
p = subprocess.Popen(["/bin/bash","/run_api.sh"], stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try:
            if urllib.request.urlopen("http://127.0.0.1:8000/api/health",timeout=1).status==200:
                break
        except Exception:
            time.sleep(.15)
    else:
        raise RuntimeError("DE entrypoint did not start")
    check("после штатного запуска wg0.conf остаётся симлинком", Path("/etc/wireguard/wg0.conf").is_symlink())
    api.update_wg_config(api.ConfigData(config_text=make(server2,51821)))
    api.reload_wg()
    endpoints = subprocess.check_output(["wg","show","wg0","endpoints"],text=True)
    check("после обновления DE использует новый конфиг", server2 in endpoints and ":51821" in endpoints)
    api.reload_wg()
    nat = subprocess.check_output(["iptables","-t","nat","-S","POSTROUTING"],text=True)
    check("два reload не дублируют MASQUERADE",sum("-o eth0 -j MASQUERADE" in l for l in nat.splitlines())==1)
finally:
    p.terminate()
    p.wait(timeout=10)
print("ВСЁ ПРОШЛО" if not fails else "ПРОВАЛЫ: "+"; ".join(fails))
raise SystemExit(1 if fails else 0)

