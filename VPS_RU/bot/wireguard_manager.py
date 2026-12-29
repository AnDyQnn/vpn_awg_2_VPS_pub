import os
import qrcode
import aiohttp
import json
import tempfile
from pathlib import Path
from database import db
from utils import WG_API_URL, api_session

CONFIGS_DIR = Path("/volumes/configs")
CONFIGS_DIR.mkdir(parents=True, exist_ok=True)

async def backup_wg_config():
    """Сохраняет резервную копию wg0.conf и ключей сервера в базу данных."""
    try:
        async with api_session() as session:
            async with session.get(f"{WG_API_URL}/backup_config", timeout=5) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    await db.set_setting("wg_config_backup", json.dumps(data))
    except Exception as e:
        print(f"Error backing up wg config: {e}")

async def create_peer(name: str, dns_type: str = "classic", bypass_cidrs=None,
                      uid: str = None):
    if not name or Path(name).name != name or any(c in name for c in "/\\\r\n\x00"):
        raise ValueError("Недопустимое имя файла ключа")
    payload = {"name": name, "dns_type": dns_type}
    if bypass_cidrs:
        payload["bypass_cidrs"] = list(bypass_cidrs)
    # uuid задаётся при перевыпуске: человек остаётся прежним, меняется только
    # пара ключей — и всё, что привязано к нему, остаётся на месте.
    if uid:
        payload["uid"] = uid
    async with api_session() as session:
        async with session.post(f"{WG_API_URL}/peers", json=payload) as resp:
            if resp.status != 200:
                error_text = await resp.text()
                raise Exception(f"Ошибка VPN-сервера: {error_text}")
            data = await resp.json()

    uid = data["uid"]
    # Нормализуем: конфиг должен начинаться строго с [Interface] (без пустой строки),
    # иначе строгий парсер AmneziaWG считает файл некорректным.
    config_full = data["config"].strip() + "\n"

    conf_path = CONFIGS_DIR / f"{name}.conf"
    qr_path = CONFIGS_DIR / f"{name}.png"
    
    # Подписка читает файл одновременно с перевыпуском. Сначала подготовить обе
    # части полностью, затем заменять файлы (без окна пустого/обрезанного .conf).
    tmp_conf = tmp_qr = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIGS_DIR,
                                         prefix=".peer-", delete=False) as f:
            tmp_conf = Path(f.name)
            f.write(config_full)
        with tempfile.NamedTemporaryFile(dir=CONFIGS_DIR, prefix=".peer-", delete=False) as f:
            tmp_qr = Path(f.name)
        qrcode.make(config_full, error_correction=qrcode.constants.ERROR_CORRECT_L).save(tmp_qr, format="PNG")
        os.replace(tmp_qr, qr_path)
        os.replace(tmp_conf, conf_path)
    except Exception:
        # Не оставляем на узле пир, чей конфиг не удалось создать.
        try:
            async with api_session() as session:
                async with session.delete(f"{WG_API_URL}/peers/{uid}") as response:
                    response.raise_for_status()
        except Exception as cleanup:
            print(f"Не удалось убрать невыпущенный пир: {cleanup}")
        raise
    finally:
        for path in (tmp_conf, tmp_qr):
            if path is not None:
                path.unlink(missing_ok=True)
    
    await backup_wg_config()
    
    return uid, str(conf_path), str(qr_path)

async def pause_peer(uuid: str):
    async with api_session() as session:
        async with session.post(f"{WG_API_URL}/peers/{uuid}/pause") as resp:
            if resp.status != 200: raise Exception("Ошибка API паузы")
    await backup_wg_config()

async def resume_peer(uuid: str):
    async with api_session() as session:
        async with session.post(f"{WG_API_URL}/peers/{uuid}/resume") as resp:
            if resp.status != 200: raise Exception("Ошибка API возобновления")
    await backup_wg_config()

async def retire_peer(uuid: str):
    """Помечает старого пира отработавшим, не снимая его.

    Он обязан ещё поработать: пока человек не подключился новым ключом, старый
    держит связь. Но uuid у них теперь общий, поэтому старого помечаем — узел
    станет звать его `retired-<uuid>`.
    """
    async with api_session() as session:
        async with session.post(f"{WG_API_URL}/peers/{uuid}/retire",
                                timeout=15) as resp:
            if resp.status != 200:
                raise RuntimeError(await resp.text())
            return (await resp.json()).get("uid") or f"retired-{uuid}"


async def delete_peer(uuid: str, name: str, purge_files: bool = True):
    """Удаляет пир из ядра/конфига WireGuard. При purge_files=False файлы конфига
    на диске НЕ трогаются — это критично для перевыпуска (config-first): к моменту
    удаления старого пира файлы {name}.conf/.png уже содержат НОВЫЙ конфиг."""
    async with api_session() as session:
        async with session.delete(f"{WG_API_URL}/peers/{uuid}") as resp:
            if resp.status not in [200, 404]:
                error_text = await resp.text()
                raise Exception(f"Ошибка удаления API: {error_text}")

    if not purge_files:
        await backup_wg_config()
        return

    try:
        if (CONFIGS_DIR / f"{name}.conf").exists(): (CONFIGS_DIR / f"{name}.conf").unlink()
        if (CONFIGS_DIR / f"{name}.png").exists(): (CONFIGS_DIR / f"{name}.png").unlink()
        if (CONFIGS_DIR / f"{name}_Full.conf").exists(): (CONFIGS_DIR / f"{name}_Full.conf").unlink()
        if (CONFIGS_DIR / f"{name}_Full.png").exists(): (CONFIGS_DIR / f"{name}_Full.png").unlink()
        if (CONFIGS_DIR / f"{name}_Smart.conf").exists(): (CONFIGS_DIR / f"{name}_Smart.conf").unlink()
        if (CONFIGS_DIR / f"{name}_Smart.png").exists(): (CONFIGS_DIR / f"{name}_Smart.png").unlink()
    except Exception as e:
        print(f"Ошибка удаления файлов: {e}")
        
    await backup_wg_config()