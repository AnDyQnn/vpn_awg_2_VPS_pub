# -*- coding: utf-8 -*-
"""Исключения split-tunnel: в коде только имена, подсети находит бот.

В первой версии стартовый список нёс подсети, вписанные руками, и для Госуслуг
там стояла 109.207.0.0/18. Из неё Госуслугам принадлежит одна четверть, а три
другие — хостинги в Великобритании, Сербии и Польше — у всех шли мимо VPN.

Проверяется:
  • старая ручная запись сбрасывается при обновлении, изменённая владельцем — нет;
  • добавляются имена входа в Госуслуги (esia, lk, www);
  • пустые записи заполняются /24 из резолва, версия маршрутизации растёт ОДИН раз;
  • повторный проход ничего не трогает; неразрешившееся имя остаётся пустым.
"""
import asyncio
import sys

sys.path.append("/app")
from database import db                       # noqa: E402
import monitor                                # noqa: E402

FAKE = {
    "gosuslugi.ru": ["198.51.100.7"],
    "www.gosuslugi.ru": ["203.0.113.1", "203.0.113.88", "192.0.2.53"],
    "esia.gosuslugi.ru": ["192.0.2.205"],
    "lk.gosuslugi.ru": ["192.0.2.147"],
}


def fake_analyze(host):
    ips = FAKE.get(host)
    if not ips:
        return {"domain": host, "ips": [], "cidrs": [], "error": "DNS не разрешился"}
    cidrs = sorted({".".join(ip.split(".")[:3]) + ".0/24" for ip in ips})
    return {"domain": host, "ips": ips, "cidrs": cidrs, "error": None}


async def cidrs_of():
    return {r["domain"]: r["cidrs"] for r in await db.get_bypass_exclusions()}


async def main():
    await db.connect()
    monitor.analyze_resource = fake_analyze

    print("=== база со старым стартовым списком ===")
    await db.execute("DELETE FROM bypass_exclusions")
    await db.execute("DELETE FROM settings WHERE key='bypass_names_v1'")
    ins = ("INSERT INTO bypass_exclusions (domain, cidrs, note, source) "
           "VALUES ($1,$2,$3,$4)")
    await db.execute(ins, "gosuslugi.ru", "213.59.252.0/22,109.207.0.0/18", "Госуслуги", "base")
    # владелец уже поправил руками — не трогаем
    await db.execute(ins, "vseinstrumenti.ru", "185.169.155.0/24,198.18.0.0/24", "ВИ", "base")
    await db.execute(ins, "max.ru", "155.212.204.0/24", "добавлено вручную", "manual")

    await db._check_migrations()
    c = await cidrs_of()
    assert c["gosuslugi.ru"] == "", c
    print("  ручная /18 сброшена: ок")
    assert c["vseinstrumenti.ru"] == "185.169.155.0/24,198.18.0.0/24", c
    assert c["max.ru"] == "155.212.204.0/24", c
    print("  изменённое владельцем и ручное — на месте: ок")
    for name in ("www.gosuslugi.ru", "esia.gosuslugi.ru", "lk.gosuslugi.ru"):
        assert c.get(name) == "", (name, c)
    print("  имена входа в Госуслуги добавлены: ок")

    print("\n=== повторный старт миграцию не повторяет ===")
    await db.execute("UPDATE bypass_exclusions SET cidrs=$1 WHERE domain='gosuslugi.ru'",
                     "213.59.252.0/22,109.207.0.0/18")
    await db._check_migrations()
    c = await cidrs_of()
    assert c["gosuslugi.ru"] == "213.59.252.0/22,109.207.0.0/18", c
    await db.execute("UPDATE bypass_exclusions SET cidrs='' WHERE domain='gosuslugi.ru'")
    print("  отметка стоит, второй раз не трогаем: ок")

    print("\n=== пустые заполняются резолвом ===")
    v0 = await db.get_routing_version()
    filled = await monitor.fill_bypass_cidrs()
    c = await cidrs_of()
    v1 = await db.get_routing_version()
    assert c["gosuslugi.ru"] == "198.51.100.0/24", c
    assert c["www.gosuslugi.ru"] == "192.0.2.0/24,203.0.113.0/24", c
    assert len(filled) == 4, filled
    assert v1 == v0 + 1, (v0, v1)
    assert not any("/18" in x or "/22" in x for x in c.values()), c
    print("  /24 из резолва, версия +1 один раз (%s → %s): ок" % (v0, v1))
    all_cidrs = await db.get_all_bypass_cidrs()
    assert "109.207.0.0/18" not in all_cidrs, all_cidrs
    print("  в конфиг /18 больше не попадает: ок")

    print("\n=== повторный проход — тишина ===")
    filled = await monitor.fill_bypass_cidrs()
    assert filled == [] and await db.get_routing_version() == v1
    print("  ничего не тронуто, версия та же: ок")

    print("\n=== не разрешилось — остаётся пустым, версию не трогаем ===")
    await db.execute(ins, "nowhere.example", "", "тест", "base")
    filled = await monitor.fill_bypass_cidrs()
    c = await cidrs_of()
    assert filled == [] and c["nowhere.example"] == "" and await db.get_routing_version() == v1
    print("  ждёт следующего часа: ок")

    print("\n=== чистая установка — только имена ===")
    await db.execute("DELETE FROM bypass_exclusions")
    await db._check_migrations()
    c = await cidrs_of()
    assert c and all(v == "" for v in c.values()), c
    assert "esia.gosuslugi.ru" in c and "max.ru" in c, c
    print("  %d имён, ни одной вписанной подсети: ок" % len(c))

    await db.execute("DELETE FROM bypass_exclusions")
    print("\nВСЁ ПРОШЛО")


asyncio.run(main())
