#!/usr/bin/env python3
"""Изолированная пара RU/DE + реальный mihomo. Только синтетические ключи.
Никаких портов наружу, никаких реальных .env, удалённых серверов или сети интернета.
Usage: python tests/contract/pair_smoke.py RU_IMAGE DE_IMAGE BOT_IMAGE MIHOMO_IMAGE
"""
import ipaddress
import json
import os
import subprocess as sp
import sys
import tempfile
import time
import uuid
from pathlib import Path

ru_image, de_image, bot_image, mihomo_image = sys.argv[1:5]
prefix = "vpnauditpair-" + uuid.uuid4().hex[:8]
network = prefix
ru, de, client = [prefix + "-" + x for x in ("ru", "de", "client")]
token = "fixture-" + uuid.uuid4().hex
created = []
net_created = False
module_mount = (["--mount","type=bind,source=/lib/modules,target=/lib/modules,readonly"]
                if sys.platform.startswith("linux") and Path("/lib/modules").is_dir() else [])

def run(*a, check=True, timeout=60):
    r = sp.run(["docker", *a], text=True, capture_output=True, timeout=timeout)
    if check and r.returncode:
        # Never include response bodies that may contain keys.
        raise RuntimeError(f"docker {a[0]} failed: rc={r.returncode}; stderr={r.stderr[:300]}")
    return r

def start(name, image, *args):
    run("run","-d","--name",name,"--network",network,*args,image)
    created.append(name)

def api(path, body=None, host=ru):
    a = ["exec",host,"curl","-fsS","--max-time","5","-H","X-Api-Key:"+token]
    if body is not None:
        a += ["-H","Content-Type: application/json","-X","POST","-d",json.dumps(body)]
    a += ["http://127.0.0.1:8000"+path]
    return json.loads(run(*a).stdout)

def wait(label, fn, seconds=45):
    end = time.monotonic()+seconds
    while time.monotonic()<end:
        try:
            if fn():
                print("OK", label, flush=True)
                return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError("timeout: "+label)

def handshake(uid):
    return any(p.get("uuid")==uid and int(p.get("latest_handshake") or 0)>0
               for p in api("/api/peers"))

try:
    run("network","create","--internal",network)
    net_created = True
    info=json.loads(run("network","inspect",network).stdout)[0]
    subnet=ipaddress.ip_network(info["IPAM"]["Config"][0]["Subnet"])
    ru_ip=str(subnet.network_address+10)
    de_ip=str(subnet.network_address+20)
    ci_ip=str(subnet.network_address+30)
    with tempfile.TemporaryDirectory(prefix="vpn-pair-") as directory:
        root=Path(directory)
        de_dir=root/"de"; de_dir.mkdir()
        start(ru,ru_image,"--privileged",*module_mount,"--ip",ru_ip,"--network-alias","node.audit.test",
              "-e","SERVER_URL="+ru_ip,"-e","API_TOKEN="+token)
        wait("RU API штатного entrypoint",lambda:api("/api/health").get("status")=="ok")
        cfg_de=api("/api/peers",{"name":"DE_AGENT","uid":"fixture-de"})
        (de_dir/"wg0.conf").write_text(cfg_de["config"],encoding="utf-8")
        start(de,de_image,"--privileged",*module_mount,"--ip",de_ip,"-e","API_TOKEN="+token,
              "--mount",f"type=bind,source={de_dir},target=/etc/amnezia/amneziawg")
        wait("DE API штатного entrypoint",lambda:api("/api/health",host=de).get("status")=="ok")
        wait("RU-DE ping через туннель",lambda:run("exec",de,"ping","-c","1","-W","2","10.13.13.1",check=False).returncode==0)
        wait("реальный handshake RU-DE",lambda:handshake("fixture-de"))
        if run("exec",ru,"ping","-c","1","-W","3","10.13.13.254",check=False).returncode:
            raise RuntimeError("RU -> DE tunnel ping failed")
        print("OK RU -> DE tunnel ping",flush=True)
        run("exec","-d",de,"/opt/venv/bin/python3","-c",
            'from http.server import BaseHTTPRequestHandler,HTTPServer\nclass H(BaseHTTPRequestHandler):\n def do_GET(self):\n  self.send_response(200);self.end_headers();self.wfile.write(b"AUDIT-PAIR-OK")\nHTTPServer(("10.13.13.254",18080),H).serve_forever()')
        cfg=api("/api/peers",{"name":"fixture-client","uid":"fixture-client"})
        for mode, source in [("ip",cfg["config"]),("domain",cfg["config"].replace(ru_ip+":51820","node.audit.test:51820"))]:
            f=root/"client.conf"; f.write_text(source,encoding="utf-8")
            profile=root/(mode+".yaml")
            source_py=("from pathlib import Path; import clashsub as c; "
                       "print(c.build_profile('fixture',c.parse_conf(Path('/tmp/client.conf').read_text()),"
                       "[],'audit.test',self_host="+repr("node.audit.test" if mode=="domain" else ru_ip)+"),end='')")
            generated=run("run","--rm","--network","none","--entrypoint","python",
                "--mount",f"type=bind,source={f},target=/tmp/client.conf,readonly",bot_image,"-c",source_py).stdout
            profile.write_text(generated,encoding="utf-8")
            run("run","--rm","--network","none","--mount",f"type=bind,source={profile},target=/config.yaml,readonly",
                mihomo_image,"-t","-f","/config.yaml","-d","/tmp")
            print("OK mihomo validates profile",mode,flush=True)
            run("run","-d","--name",client,"--privileged","--network",network,"--ip",ci_ip,
                "--mount",f"type=bind,source={profile},target=/config.yaml,readonly",
                mihomo_image,"-f","/config.yaml","-d","/tmp")
            created.append(client)
            # Exact generated profile (TUN and mixed port), actual HTTP through WireGuard to DE node.
            def request():
                r=run("exec",client,"sh","-c","http_proxy=http://127.0.0.1:7890 wget -qO- -T 5 http://10.13.13.254:18080/",check=False,timeout=10)
                return r.returncode==0 and r.stdout=="AUDIT-PAIR-OK"
            wait("mihomo -> RU -> DE HTTP ("+mode+")",request,35)
            wait("RU registered client handshake ("+mode+")",lambda:handshake("fixture-client"))
            run("rm","-f",client)
            created.remove(client)
        print("ВСЁ ПРОШЛО",flush=True)
finally:
    for name in reversed(created):
        run("rm","-f",name,check=False)
    if net_created:
        run("network","rm",network,check=False)

