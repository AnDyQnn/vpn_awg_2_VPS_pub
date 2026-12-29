# -*- coding: utf-8 -*-
"""Регрессии аудита: реальная PostgreSQL и HTTP-стенд на loopback, без боевых ключей."""
import asyncio
import time
from datetime import datetime, timedelta
from unittest.mock import patch
from aiohttp import web
import database
from database import db
import acl, filters, monitor, wireguard_manager

UID = "audit-35-user"
OLD = "retired-" + UID
state = {"peers_ok": True, "handshake": int(time.time()) - 5, "delete_ok": False,
         "writes": [], "deletes": 0}
fails = []


def check(label, assertion):
    print(("OK " if assertion else "ПРОВАЛ ") + label)
    if not assertion:
        fails.append(label)


async def get_peers(request):
    if not state["peers_ok"]:
        return web.Response(status=503)
    return web.json_response([
        {"uuid": UID, "allowed_ips": "10.13.13.7/32", "latest_handshake": state["handshake"]},
        {"uuid": OLD, "allowed_ips": "10.13.13.8/32", "latest_handshake": int(time.time())},
    ])


async def write_policy(request):
    state["writes"].append((request.path, await request.json()))
    return web.json_response({"status": "ok", "peers": 2, "rules": 0})


async def delete(request):
    state["deletes"] += 1
    return web.Response(status=200 if state["delete_ok"] else 503)


async def main():
    await db.connect()
    app = web.Application()
    app.router.add_get("/api/peers", get_peers)
    app.router.add_post("/api/acl", write_policy)
    app.router.add_post("/api/dns/filters", write_policy)
    app.router.add_delete("/api/peers/{uid}", delete)
    app.router.add_get("/api/backup_config", lambda r: web.json_response({}))
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = "http://127.0.0.1:%d/api" % site._server.sockets[0].getsockname()[1]
    acl.WG_API_URL = filters.WG_API_URL = monitor.WG_API_URL = wireguard_manager.WG_API_URL = base
    monitor.ADMIN_ID = 0
    await db.execute("DELETE FROM pending_retire WHERE old_uuid=$1", OLD)
    await db.execute("DELETE FROM users WHERE uuid=$1", UID)
    await db.execute("DELETE FROM roles WHERE name='audit-35-role'")
    await db.execute("INSERT INTO users (name,uuid,is_active) VALUES ('audit-35', $1,TRUE)", UID)
    role = await db.create_role("audit-35-role")
    await db.add_user_role(UID, role)
    await db.execute("INSERT INTO user_filters (user_uuid,category) VALUES ($1,'ads')", UID)
    try:
        # И старый, и новый адрес принадлежат одному человеку во время перевыпуска.
        rules, _ = await acl.build_payload()
        ips = {row["ip"] for row in rules}
        check("ACL сохраняет ограничения обоих адресов", {"10.13.13.7", "10.13.13.8"} <= ips)
        good, _ = await filters.apply_filters("audit fixture")
        payload = state["writes"][-1][1] if state["writes"] else {}
        check("фильтр остаётся на обоих адресах", good and
              {"10.13.13.7", "10.13.13.8"} <= set(payload.get("clients", {})))
        state["writes"].clear()
        state["peers_ok"] = False
        ok_acl, _ = await acl.apply_access_rules("audit failure")
        ok_filter, _ = await filters.apply_filters("audit failure")
        check("при недоступности /peers не стирается ACL", not ok_acl and
              not any(p == "/api/acl" for p, _ in state["writes"]))
        check("при недоступности /peers не стираются фильтры", not ok_filter and
              not any(p == "/api/dns/filters" for p, _ in state["writes"]))
        state["peers_ok"] = True

        # Синхронно оставляем оба старых SELECT без строки — воспроизводим гонку
        # двух первых запросов токена. Запись/ограничение UNIQUE — настоящая БД.
        original = db.fetch_val
        n = 0
        ready = asyncio.Event()
        async def barrier(query, *args):
            nonlocal n
            value = await original(query, *args)
            if query.startswith("SELECT token FROM sub_tokens") and value is None:
                n += 1
                if n == 2: ready.set()
                await asyncio.wait_for(ready.wait(), 3)
            return value
        db.fetch_val = barrier
        try:
            t1, t2 = await asyncio.gather(db.sub_token(UID), db.sub_token(UID))
        finally:
            db.fetch_val = original
        stable = await db.sub_token(UID)
        check("одновременная выдача сохраняет одну ссылку", t1 == t2 == stable)
        rotated = await db.sub_token(UID, rotate=True)
        check("явная ротация действительно меняет ссылку", rotated != stable)

        async def once():
            task = asyncio.create_task(monitor.retire_watch_loop(None))
            await asyncio.sleep(.35)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        await db.queue_retire(OLD, UID, "audit-35")
        # Давно потерянный новый туннель не должен снимать ещё рабочий старый.
        await db.execute("UPDATE pending_retire SET first_handshake_at=$1 WHERE old_uuid=$2",
                         datetime.utcnow() - timedelta(minutes=11), OLD)
        state["handshake"] = int(time.time()) - 3600
        state["deletes"] = 0
        state["delete_ok"] = True
        await once()
        check("устаревшее рукопожатие не снимает старый пир", state["deletes"] == 0 and
              bool(await db.fetch_val("SELECT 1 FROM pending_retire WHERE old_uuid=$1", OLD)))

        await db.queue_retire(OLD, UID, "audit-35")
        await db.execute("UPDATE pending_retire SET first_handshake_at=$1 WHERE old_uuid=$2",
                         datetime.utcnow() - timedelta(minutes=11), OLD)
        state["handshake"] = int(time.time()) - 5
        state["delete_ok"] = False
        state["deletes"] = 0
        await once()
        check("при отказе API снятия запись очереди сохраняется", state["deletes"] == 1 and
              bool(await db.fetch_val("SELECT 1 FROM pending_retire WHERE old_uuid=$1", OLD)))
        state["delete_ok"] = True
        await once()
        check("успешное снятие удаляет задание", not bool(
            await db.fetch_val("SELECT 1 FROM pending_retire WHERE old_uuid=$1", OLD)))

        # Недоступная БД не должна дать боту продолжить запуск.
        unavailable = database.Database()
        unavailable.database_url = "postgres://fixture"
        async def fail_pool(*a, **k):
            raise OSError("fixture: connection refused")
        async def no_wait(*a, **k):
            pass
        raised = False
        with patch.object(database.asyncpg, "create_pool", fail_pool), patch.object(database.asyncio, "sleep", no_wait):
            try:
                await unavailable.connect()
            except Exception:
                raised = True
        check("ошибка подключения БД останавливает запуск", raised)
    finally:
        await db.execute("DELETE FROM pending_retire WHERE old_uuid=$1", OLD)
        await db.execute("DELETE FROM users WHERE uuid=$1", UID)
        await db.execute("DELETE FROM roles WHERE id=$1", role)
        await runner.cleanup()
        await db.pool.close()
    print("ВСЁ ПРОШЛО" if not fails else "ПРОВАЛЫ: " + "; ".join(fails))
    raise SystemExit(1 if fails else 0)


asyncio.run(main())

