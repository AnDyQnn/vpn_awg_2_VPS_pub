# -*- coding: utf-8 -*-
"""Real PostgreSQL, GPG and tar lifecycle; isolated Docker fixture only."""
import asyncio
import io
import os
import sys
import tarfile
from pathlib import Path
from aiohttp import web
import backup_manager as bm
import handlers_admin as ha
from database import db

ok = True

def check(label, condition):
    global ok
    ok = ok and bool(condition)
    print(("PASS " if condition else "FAIL ") + label)

def archive(path, sql, bad=None):
    with tarfile.open(path, "w:gz") as t:
        for name, data in [("backups/db_dump.sql", sql), ("wireguard/fixture.bin", os.urandom(4096))]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
        if bad:
            info = tarfile.TarInfo(bad)
            info.size = 3
            t.addfile(info, io.BytesIO(b"bad"))

async def main():
    assert "backup-audit-db" in os.getenv("DATABASE_URL", "")
    await db.connect()
    try:
        # Plain archive is intentionally syntactically valid tar but invalid SQL.
        invalid = bm.BACKUP_DIR / "invalid.tar.gz"
        archive(invalid, b"CREATE TABLE users (id integer); SELECT missing_column FROM users;")
        try:
            result = await bm.test_restore(invalid)
            check("SQL error is detected", not result[0])
        except Exception:
            check("SQL error yields a result, not an exception", False)
        malicious = bm.BACKUP_DIR / "invalid-path.tar.gz"
        archive(malicious, b"CREATE TABLE users (id integer);", "configs/../../outside")
        check("path traversal archive rejected", not bm.verify_archive(malicious)[0])
        # Guard test fixture against a real deployment.
        assert os.getenv("DATABASE_URL", "").find("backup-audit-db") >= 0
        for path in (Path("/volumes/configs"), Path("/volumes/wireguard")):
            path.mkdir(parents=True, exist_ok=True)
        secret = Path("/volumes/wireguard/fixture.bin")
        secret.write_bytes(os.urandom(8192))
        baseline = secret.read_bytes()
        conflict = Path("/volumes/configs/conflict")
        conflict.write_bytes(b"fixture config")
        await db.set_setting("backup_fixture", "before")
        bm.BACKUP_PASSWORD = "fixture-only-passphrase"
        try:
            path = Path(await asyncio.to_thread(bm.create_backup))
            check("encrypted backup created and valid", path.suffix==".gpg" and bm.verify_archive(path)[0])
            probe = await bm.test_restore(path)
            check("encrypted SQL restored into probe database", probe[0])
            bm.BACKUP_PASSWORD = "fixture-only-wrong"
            try:
                wrong = await bm.test_restore(path)
                check("wrong password returns a clean failure", not wrong[0])
            except Exception:
                check("wrong password returns a clean failure", False)
            bm.BACKUP_PASSWORD = "fixture-only-passphrase"
            await db.set_setting("backup_fixture", "after")
            secret.write_bytes(b"modified")
            try:
                await bm.restore_backup(str(invalid))
                check("invalid SQL cannot restore over live files", False)
            except Exception:
                check("invalid SQL cannot restore over live files", secret.read_bytes() == b"modified" and await db.get_setting("backup_fixture") == "after")
            conflict.unlink()
            conflict.mkdir()
            try:
                await bm.restore_backup(str(path))
                check("file conflict rolls back changed files", False)
            except RuntimeError:
                check("file conflict rolls back changed files",
                      secret.read_bytes() == b"modified" and await db.get_setting("backup_fixture") == "after")
            conflict.rmdir()
            reloads = []
            status = 200
            entered, release = asyncio.Event(), asyncio.Event()
            hold_reload = False
            async def reload(request):
                reloads.append(True)
                if hold_reload:
                    entered.set()
                    await release.wait()
                return web.json_response({"status":"ok"}, status=status)
            app = web.Application()
            app.router.add_post("/reload", reload)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner,"127.0.0.1",18877)
            await site.start()
            bm.WG_API_URL = "http://127.0.0.1:18877"
            try:
                await bm.restore_backup(str(path))
                check("live fixture database restored", await db.get_setting("backup_fixture")=="before")
                check("fixture file restored", secret.read_bytes()==baseline)
                check("live fixture requested reload", len(reloads)==1)
                hold_reload = True
                restore_task = asyncio.create_task(bm.restore_backup(str(path)))
                await asyncio.wait_for(entered.wait(), timeout=20)
                backup_task = asyncio.create_task(bm.create_backup_async())
                await asyncio.sleep(.2)
                check("automatic backup waits for restore", not backup_task.done())
                release.set()
                await restore_task
                await backup_task
                hold_reload = False
                status = 503
                try:
                    await bm.restore_backup(str(path))
                    check("reload error cannot report success", False)
                except RuntimeError as err:
                    check("reload error cannot report success", "снимок:" in str(err) and len(list(bm.ARCHIVE_DIR.glob("before_restore_*"))) >= 2)
            finally:
                await runner.cleanup()
            before = len(list(bm.ARCHIVE_DIR.glob("backup_*")))
            await asyncio.gather(asyncio.to_thread(bm.create_backup), asyncio.to_thread(bm.create_backup))
            check("simultaneous backups generate distinct history", len(list(bm.ARCHIVE_DIR.glob("backup_*"))) == before+2)
        except Exception as e:
            print("Lifecycle failed:", type(e).__name__, str(e)[:200])
            check("backup lifecycle", False)
        # Exercise the actual Telegram handler without sending anything.
        accepted=[]
        class File:
            async def download_to_drive(self, name):
                Path(name).write_bytes(b"fixture")
        class Bot:
            async def get_file(self, file_id): return File()
            async def edit_message_text(self, **kw): pass
        class Context:
            bot=Bot()
            user_data={"state":"awaiting_restore_file", "menu_msg_id":1}
        class Doc:
            file_name="backup.tar.gz.gpg"
            file_id="fixture"
        class U:
            effective_user=type("User", (), {"id":1})()
            message=type("Msg", (), {"message_id":2,"chat_id":1,"document":Doc()})()
        async def fake_restore(name):
            accepted.append(Path(name).suffix)
        async def nop(*a, **k): pass
        ha.restore_backup=fake_restore
        ha.safe_delete=nop
        ha.update_persistent_backup=nop
        ha.return_to_main_menu=nop
        await ha.restore_file_handler(U(),Context())
        check("Telegram accepts encrypted archive", accepted==[".gpg"])
    finally:
        await db.close()

asyncio.run(main())
print("ВСЁ ПРОШЛО" if ok else "ЕСТЬ ПРОВАЛЫ")
sys.exit(0 if ok else 1)
