import os
import asyncio
import tempfile
import threading
import uuid
from urllib.parse import urlsplit, urlunsplit
import hashlib
import shutil
import subprocess
import tarfile
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp

from utils import get_moscow_now, WG_API_URL, api_session
from database import db

BACKUP_DIR = Path("/volumes/backups")
BACKUP_DIR.mkdir(parents=True, exist_ok=True)
ARCHIVE_DIR = BACKUP_DIR / "archive"          # здесь лежат копии за прошлые дни
ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
BACKUP_FILE = BACKUP_DIR / "backup_latest.tar.gz"
DB_URL = os.getenv("DATABASE_URL")

# Пароль архива. Живёт ТОЛЬКО в .env на хосте и НИКОГДА в базе: попав в базу, он
# оказался бы внутри того самого архива, который защищает — потеряв сервер, ты получил
# бы зашифрованную копию и пароль внутри неё. В архив .env не входит.
BACKUP_PASSWORD = os.getenv("BACKUP_PASSWORD", "").strip()

# Сколько копий держим. Раньше копия была ровно одна: файл перезаписывался, а в
# Telegram сообщение редактировалось на месте. Испортился архив — откатываться некуда.
KEEP_DAILY = 7          # ежедневные за неделю
KEEP_WEEKLY = 4         # воскресные за месяц
_backup_lock = threading.Lock()
_restore_lock = asyncio.Lock()
MIN_ARCHIVE_BYTES = 2048   # меньше — значит собралось что-то пустое


def password_tag():
    """Короткая метка пароля в имени файла. Пароль сменили — старые копии остались
    на старом, и по метке видно, каким из них какой архив открывать."""
    if not BACKUP_PASSWORD:
        return "plain"
    return "p" + hashlib.sha256(BACKUP_PASSWORD.encode()).hexdigest()[:8]


def _encrypt(src: Path) -> Path:
    """Симметричное шифрование стандартным gpg — чтобы архив можно было открыть
    руками одной командой, когда бота уже нет:
        gpg --batch --passphrase '<пароль>' -o backup.tar.gz -d backup.tar.gz.gpg
    """
    dst = Path(str(src) + ".gpg")
    proc = subprocess.run(
        ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--symmetric", "--cipher-algo", "AES256",
         "--passphrase-fd", "0", "-o", str(dst), str(src)],
        input=BACKUP_PASSWORD.encode(), capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Шифрование не удалось: {proc.stderr.decode()[:200]}")
    src.unlink(missing_ok=True)
    return dst


def _decrypt(src: Path, dst: Path) -> Path:
    proc = subprocess.run(
        ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--passphrase-fd", "0", "-o", str(dst), "-d", str(src)],
        input=BACKUP_PASSWORD.encode(), capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError("Не удалось расшифровать архив — не тот пароль?")
    return dst


def _archive_members(tar):
    """Only our data directories and exact database dump; no links or special files."""
    members = tar.getmembers()
    seen = set()
    for member in members:
        name = member.name.rstrip("/")
        bits = name.split("/")
        if not name or any(bit in ("", ".", "..") for bit in bits) or name in seen:
            raise ValueError("Недопустимый путь или повтор в архиве")
        seen.add(name)
        allowed = bits[0] in ("wireguard", "configs") or name in ("backups", "backups/db_dump.sql")
        if not allowed or not (member.isfile() or member.isdir()):
            raise ValueError("Архив содержит недопустимый файл или ссылку")
        if name in ("wireguard", "configs", "backups") and not member.isdir():
            raise ValueError("Недопустимый каталог в архиве")
        if name == "backups/db_dump.sql" and (not member.isfile() or member.size == 0):
            raise ValueError("Дамп базы отсутствует или пуст")
    if "backups/db_dump.sql" not in seen:
        raise ValueError("В архиве нет дампа базы")
    return members


def _check_plain(path):
    with tarfile.open(path, "r:gz") as tar:
        return len(_archive_members(tar))


def verify_archive(path: Path) -> tuple:
    """Check the actual decrypted tar structure, not merely the GPG packet."""
    try:
        if path.stat().st_size < MIN_ARCHIVE_BYTES:
            return False, f"архив подозрительно мал ({path.stat().st_size} байт)"
        if path.suffix == ".gpg":
            with tempfile.TemporaryDirectory(prefix="verify-", dir=BACKUP_DIR) as directory:
                count = _check_plain(_decrypt(path, Path(directory) / "plain.tar.gz"))
            return True, f"ок, расшифровывается; файлов внутри: {count}"
        return True, f"ок, файлов внутри: {_check_plain(path)}"
    except Exception as e:
        return False, f"не читается: {e}"


def _rotate():
    """Оставляем ежедневные за неделю и воскресные за месяц, остальное удаляем.
    Без этого ротация превратила бы диск в свалку — на немецкой ноде его всего 10 ГБ."""
    files = sorted(ARCHIVE_DIR.glob("backup_*"), key=lambda p: p.stat().st_mtime, reverse=True)
    keep, now = set(), datetime.now()
    daily, weekly = 0, 0
    for f in files:
        when = datetime.fromtimestamp(f.stat().st_mtime)
        age_days = (now - when).days
        if age_days <= KEEP_DAILY and daily < KEEP_DAILY:
            keep.add(f)
            daily += 1
        elif when.weekday() == 6 and weekly < KEEP_WEEKLY and age_days <= KEEP_WEEKLY * 7:
            keep.add(f)
            weekly += 1
    removed = 0
    for f in files:
        if f not in keep:
            f.unlink(missing_ok=True)
            removed += 1
    return len(keep), removed


def create_backup(*, safety=False):
    """Build in an isolated directory and publish only a complete archive."""
    with _backup_lock, tempfile.TemporaryDirectory(prefix="build-", dir=BACKUP_DIR) as directory:
        work = Path(directory)
        timestamp = get_moscow_now().strftime("%Y%m%d_%H%M%S_%f")
        prefix = "before_restore" if safety else "backup"
        plain = work / f"{prefix}_{timestamp}.tar.gz"
        (work / "backups").mkdir()
        db_dump = work / "backups" / "db_dump.sql"
        with db_dump.open("wb") as stream:
            subprocess.run(["pg_dump", "--clean", "--if-exists", "-O", "-x", DB_URL],
                           stdout=stream, check=True)
        subprocess.run(["tar", "-czf", str(plain), "--exclude=wireguard/cache",
                        "-C", "/volumes", "wireguard", "configs",
                        "-C", str(work), "backups/db_dump.sql"], check=True)
        ok, why = verify_archive(plain)
        if not ok:
            raise RuntimeError(f"Архив не прошёл проверку: {why}")
        final = _encrypt(plain) if BACKUP_PASSWORD else plain
        archive = ARCHIVE_DIR / final.name.replace(".tar", f"_{password_tag()}.tar")
        final.chmod(0o600)
        os.replace(final, archive)
        if safety:
            return str(archive)
        latest = Path(str(BACKUP_FILE) + (".gpg" if BACKUP_PASSWORD else ""))
        candidate = work / latest.name
        shutil.copyfile(archive, candidate)
        candidate.chmod(0o600)
        os.replace(candidate, latest)
        # Keep previous valid latest until the replacement exists.
        for old in BACKUP_DIR.glob("backup_latest.tar.gz*"):
            if old != latest:
                old.unlink(missing_ok=True)
        _rotate()
        return str(latest)


async def create_backup_async():
    # An automatic/manual backup must not take a mixed snapshot while files and
    # SQL are being restored. The safety snapshot is created inside restore itself.
    async with _restore_lock:
        return await asyncio.to_thread(create_backup)


def list_backups():
    """Список копий с результатом проверки — для экрана бэкапов в админке."""
    out = []
    for f in sorted(ARCHIVE_DIR.glob("backup_*"), key=lambda p: p.stat().st_mtime, reverse=True):
        ok, why = verify_archive(f)
        out.append({
            "name": f.name,
            "size_mb": round(f.stat().st_size / 1024 / 1024, 2),
            "when": datetime.fromtimestamp(f.stat().st_mtime),
            "ok": ok,
            "note": why,
        })
    return out


async def fetch_de_backup(de_url: str, timeout: int = 20):
    """Бэкап немецкой ноды. Ручка у агента была всегда, но по расписанию её никто
    не дёргал — конфиги агента не сохранялись вообще."""
    dst = ARCHIVE_DIR / f"de_agent_{get_moscow_now().strftime('%Y%m%d_%H%M%S')}.tar.gz"
    async with api_session() as session:
        async with session.get(f"{de_url}/backup", timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Агент ответил {resp.status}")
            dst.write_bytes(await resp.read())
    # держим столько же копий агента, сколько и своих ежедневных
    older = sorted(ARCHIVE_DIR.glob("de_agent_*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in older[KEEP_DAILY:]:
        f.unlink(missing_ok=True)
    return str(dst)


def _db_url_for(name):
    parts = urlsplit(DB_URL)
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def _psql(url, *args, **kwargs):
    return subprocess.run(["psql", "-X", "-v", "ON_ERROR_STOP=1", url, *args],
                          check=True, capture_output=True, **kwargs)


def _probe_dump(dump):
    """Restore into a uniquely named disposable database and require SQL success."""
    probe = "vpn_restore_" + uuid.uuid4().hex
    admin = _db_url_for("postgres")
    created = False
    try:
        _psql(admin, "-c", f"CREATE DATABASE {probe}")
        created = True
        _psql(_db_url_for(probe), "--single-transaction", "-f", str(dump))
        users = _psql(_db_url_for(probe), "-At", "-c", "SELECT COUNT(*) FROM users",
                      text=True).stdout.strip()
        return users
    finally:
        if created:
            _psql(admin, "-c", f"DROP DATABASE {probe}")


def _compatible_dump(dump):
    # Existing archives may have been produced by pg_dump 17 from PostgreSQL 15.
    # This one session SET did not exist before 17. Remove it only from the
    # pg_dump prologue, never from row data or arbitrary SQL further in the file.
    version = int(_psql(DB_URL, "-At", "-c", "SHOW server_version_num",
                        text=True).stdout.strip())
    if version >= 170000:
        return
    candidate = dump.with_name("compatible.sql")
    removed = False
    with dump.open("rb") as src, candidate.open("wb") as dst:
        for _ in range(64):
            line = src.readline()
            if not line:
                break
            if line.strip() == b"SET transaction_timeout = 0;":
                removed = True
                continue
            dst.write(line)
            if line.startswith((b"-- Name:", b"CREATE ", b"ALTER ", b"COPY ", b"INSERT ", b"DROP ")):
                break
        shutil.copyfileobj(src, dst)
    if removed:
        os.replace(candidate, dump)
    else:
        candidate.unlink()


def _stage_archive(target, directory):
    work = _decrypt(target, directory / "plain.tar.gz") if target.suffix == ".gpg" else target
    staged = directory / "data"
    staged.mkdir()
    with tarfile.open(work, "r:gz") as tar:
        members = _archive_members(tar)
        tar.extractall(staged, members=members, filter="data")
    _compatible_dump(staged / "backups/db_dump.sql")
    return staged


async def test_restore(sample: Path = None):
    target = sample or Path(str(BACKUP_FILE) + (".gpg" if BACKUP_PASSWORD else ""))
    if not target.exists():
        return False, "нет свежего архива"
    try:
        with tempfile.TemporaryDirectory(prefix="probe-", dir=BACKUP_DIR) as directory:
            staged = await asyncio.to_thread(_stage_archive, target, Path(directory))
            users = await asyncio.to_thread(_probe_dump, staged / "backups/db_dump.sql")
        return True, f"дамп восстановился, пользователей в копии: {users}"
    except Exception:
        return False, "архив не читается или дамп не восстанавливается"


async def restore_backup(path: str):
    """Preflight the archive and SQL before touching the live directories/database."""
    src = Path(path)
    async with _restore_lock:
        with tempfile.TemporaryDirectory(prefix="restore-", dir=BACKUP_DIR) as directory:
            staged = await asyncio.to_thread(_stage_archive, src, Path(directory))
            dump = staged / "backups/db_dump.sql"
            await asyncio.to_thread(_probe_dump, dump)
            # Do not continue if a complete recovery copy cannot be created.
            safety = await asyncio.to_thread(create_backup, safety=True)
            print(f"🛟 Снимок до восстановления: {Path(safety).name}")
            # Do not replace the root directories: they are bind-mounted by the node.
            # Retain original overlay semantics; no deletion of unrelated files.
            touched = []
            rollback = Path(directory) / "rollback"
            rollback.mkdir()
            volumes = Path("/volumes")
            def replace_file(source, dest):
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
                    candidate = Path(tmp.name)
                try:
                    shutil.copy2(source, candidate)
                    os.replace(candidate, dest)
                finally:
                    candidate.unlink(missing_ok=True)
            def apply_files():
                for top in ("wireguard", "configs"):
                    source = staged / top
                    if not source.exists():
                        continue
                    for item in sorted(source.rglob("*"), key=lambda p: len(p.parts)):
                        rel = item.relative_to(staged)
                        dest = volumes / rel
                        if dest.is_symlink() or any(parent.is_symlink() for parent in dest.parents if parent != volumes.parent):
                            raise RuntimeError("Обнаружена ссылка в целевом каталоге")
                        if item.is_dir():
                            if not dest.exists():
                                dest.mkdir()
                                touched.append((dest, None, True))
                            elif not dest.is_dir():
                                raise RuntimeError("Конфликт пути при восстановлении")
                            continue
                        prior = None
                        if dest.exists():
                            if not dest.is_file():
                                raise RuntimeError("Конфликт пути при восстановлении")
                            prior = rollback / rel
                            prior.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(dest, prior)
                        touched.append((dest, prior, False))
                        replace_file(item, dest)
            def rollback_files():
                for dest, prior, is_dir in reversed(touched):
                    if is_dir:
                        dest.rmdir()
                    elif prior is None:
                        dest.unlink(missing_ok=True)
                    else:
                        replace_file(prior, dest)
            try:
                await asyncio.to_thread(apply_files)
                await db.close()
                await asyncio.to_thread(_psql, DB_URL, "--single-transaction", "-f", str(dump))
            except Exception:
                await asyncio.to_thread(rollback_files)
                await db.connect()
                raise
            try:
                await db.connect()
                async with api_session() as session:
                    async with session.post(f"{WG_API_URL}/reload", timeout=10) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"Узел вернул HTTP {resp.status}")
            except Exception as e:
                # The DB transaction has committed. Do not silently report success.
                # Recovery point survives for an explicit retry/rollback by the owner.
                raise RuntimeError(f"Данные восстановлены, но запуск не подтверждён; снимок: {Path(safety).name}") from e
            print("✅ WireGuard перезапущен.")
