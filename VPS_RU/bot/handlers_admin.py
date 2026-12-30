import os
import asyncio
import time
import tempfile
from pathlib import Path
import json
from datetime import timedelta, datetime
import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument, InputMediaPhoto
from telegram.ext import ContextTypes
from telegram.constants import ParseMode
from telegram.error import BadRequest

from utils import (
    BACKUP_PASSWORD, request_env_change,
    api_session,
    ADMIN_ID, WG_API_URL, escape_md, state_data, stop_bg_tasks, deregister_menu, 
    safe_delete, get_current_version, get_update_info, broadcast_message, get_moscow_now, ts_to_moscow, dt_to_moscow,
    show_screen,
    DE_AGENT_URL
)
from ui import main_menu
from database import db
from monitor import get_dashboard, notify_admin
from graphs import generate_vpn_graph
from backup_manager import create_backup_async, restore_backup

async def backup_password_gate(context, chat_id, message_id=None) -> bool:
    """Показывает блокирующий экран, если пароль архива не задан.

    Смысл жёсткости: архив уносит приватный ключ сервера и конфиги всех людей — он
    обязан быть зашифрован. При установке пароль можно пропустить, но дальше бот
    настаивает и не пускает к остальным разделам, пока пароль не появится.
    """
    if BACKUP_PASSWORD:
        return False

    text = (
        "🔐 **Задайте пароль для резервных копий**\n\n"
        "Архив содержит приватный ключ сервера и конфигурации всех "
        "пользователей. Без пароля он лежит открытым.\n\n"
        "Пришлите пароль сообщением — он будет записан в `.env` на сервере "
        "и больше нигде не сохранится.\n\n"
        "⚠️ **Сохраните его отдельно.** В базе пароля нет намеренно: иначе он "
        "оказался бы внутри того самого архива, который защищает."
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Задать пароль", callback_data="set_backup_pw")]])
    if message_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id,
                                                text=text, reply_markup=kb,
                                                parse_mode=ParseMode.MARKDOWN)
            return True
        except Exception:
            pass
    await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb,
                                   parse_mode=ParseMode.MARKDOWN)
    return True


async def ask_backup_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    context.user_data["state"] = "awaiting_backup_password"
    await query.edit_message_text(
        "🔑 Пришлите пароль одним сообщением.\n\n"
        "Минимум 8 символов. Сообщение с паролем будет удалено сразу после записи.",
        parse_mode=ParseMode.MARKDOWN)


async def main_menu_view(context=None, chat_id=None):
    """Собирает главное меню: текст сводки и кнопки.

    Одна сборка на два места — экран по кнопке и фоновое обновление.
    Раньше фоновый опрос строил клавиатуру сам и терял счётчик на кнопке
    «Администрирование», а текст сводки не трогал вовсе."""

    
    active_count = 0
    try:
        async with api_session() as session:
            async with session.get(f"{WG_API_URL}/status", timeout=2) as resp:
                if resp.status == 200: active_count = (await resp.json()).get("active_peers", 0)
    except Exception: pass
    
    try:
        support_count = await db.fetch_val("SELECT COUNT(*) FROM support_tickets WHERE status='open'")
        support_count = support_count or 0
    except Exception:
        support_count = 0

    # Пока пароль архива не задан — дальше меню не пускаем.
    try:
        from handlers_service import admin_counter
        admin_count = await admin_counter()
    except Exception:
        admin_count = support_count

    # Короткая сводка вместо одной строки: сразу видно состояние, а заодно
    # сообщение становится шире — Telegram подгоняет кнопки под его ширину.
    try:
        total_keys = await db.fetch_val("SELECT COUNT(*) FROM users") or 0
    except Exception:
        total_keys = 0
    try:
        version = get_current_version()
    except Exception:
        version = ""

    # Ширину клавиатуры Telegram берёт от ширины сообщения, поэтому одна строка
    # статуса сделана плотной и информативной — она же задаёт ширину кнопок.
    try:
        mode = await db.get_setting("pps_mode") or "observe"
    except Exception:
        mode = "observe"
    mode_word = "только наблюдение" if mode != "enforce" else "ограничение включено"

    lines = ["🛡 **Панель управления** · мастер-сервер и клиент-сервер", ""]
    lines.append(f"🟢 На связи: **{active_count}** из {total_keys}")
    # Режим нагрузки — отдельной строкой. Раньше он дописывался в хвост к
    # числам на связи, и строка набирала четыре разных смысла: сколько людей,
    # как они разложены по протоколам и что с ограничением. На телефоне её
    # вдобавок переносило посреди разбивки.
    lines.append(f"🚦 Нагрузка: {mode_word}")
    # Сутки трафика: полезно само по себе и заодно держит ширину сообщения,
    # от которой Telegram считает ширину кнопок.
    try:
        # Без клиент-сервера: он несёт трафик всех остальных, и с ним сводка
        # показывала примерно вдвое больше, а «пик» был не человеком, а
        # суммарным потоком узла.
        row = await db.fetch_all(
            "SELECT COALESCE(SUM(bytes_in+bytes_out),0) AS b, "
            "COALESCE(MAX(peak_pps),0) AS p FROM traffic_hourly "
            "WHERE hour > NOW() - INTERVAL '24 HOURS' "
            f"AND {db.NOT_AGENT}")
        gb = float(row[0]["b"]) / 1024 ** 3 if row else 0
        peak = int(row[0]["p"]) if row else 0
    except Exception:
        gb, peak = 0, 0
    lines.append(f"📊 За сутки: **{gb:.1f}** ГБ · пик {peak} пакетов в секунду")
    if version:
        lines.append(f"📦 Версия: `{version}`")
    lines.append(f"⚙️ Ждёт внимания: **{admin_count}**" if admin_count
                 else "⚙️ Ждёт внимания: нет")
    lines += ["", "Выберите действие:"]
    text = "\n".join(lines)
    markup = main_menu(active_count=active_count, support_count=support_count,
                       admin_count=admin_count)
    return text, markup, admin_count


async def return_to_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, message_id=None, chat_id=None):
    await stop_bg_tasks()
    bot = context.bot

    if not chat_id and update and update.effective_chat:
        chat_id = update.effective_chat.id
    if not message_id and update and update.callback_query:
        message_id = update.callback_query.message.message_id

    # Пока пароль архива не задан — дальше меню не пускаем.
    if await backup_password_gate(context, chat_id, message_id):
        return

    text, markup, _ = await main_menu_view(context, chat_id)
    sent_msg = None

    if not message_id:
        sent_msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)
    else:
        try:
            sent_msg = await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)
        except BadRequest as e:
            if "not modified" in str(e):
                state_data["active_menus"][chat_id] = message_id
                return
            await safe_delete(context, chat_id, message_id)
            sent_msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)

    if sent_msg: state_data["active_menus"][chat_id] = sent_msg.message_id


async def backups_list_screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Что за копии лежат на сервере: когда, целые ли, зашифрованы ли.

    Три вопроса, ради которых в этот список и заглядывают. Проверку целостности
    архива бот умел давно — её просто никто не звал, и о сломанной копии
    узнавали в тот момент, когда она понадобилась.
    """
    from backup_manager import list_backups, BACKUP_PASSWORD
    query = update.callback_query
    await query.answer()

    try:
        items = await asyncio.to_thread(list_backups)
    except Exception as e:
        items = []
        print(f"Копии: список не собрался: {e}")

    lines = ["📦 **Копии на сервере**", ""]
    if not items:
        lines += [
            "Ни одной копии не нашлось.",
            "",
            "_Копия собирается при запуске бота и по кнопке «Копия мастера». "
            "Если её нет совсем — стоит нажать и посмотреть, что скажет._",
        ]
    else:
        whole = sum(1 for i in items if i["ok"])
        lines.append(f"Всего: **{len(items)}**, целых: **{whole}**")
        if not BACKUP_PASSWORD:
            lines.append("⚠️ _Пароль архива не задан — копии лежат "
                         "незашифрованными._")
        lines.append("")
        for item in items[:8]:
            mark = "✅" if item["ok"] else "⚠️"
            when = dt_to_moscow(item["when"]).strftime("%d.%m %H:%M")
            lines.append(f"{mark} {when} · {item['size_mb']} МБ")
            lines.append(f"     `{escape_md(item['name'])}`")
            if not item["ok"]:
                lines.append(f"     _{escape_md(item['note'])}_")
        if len(items) > 8:
            lines.append(f"…и ещё {len(items) - 8}")

    kb = [[InlineKeyboardButton("💾 Сделать копию сейчас", callback_data="backup")],
          [InlineKeyboardButton("🔙 Архивы и база", callback_data="menu_backups")]]
    await show_screen(query, context, "\n".join(lines),
                      reply_markup=InlineKeyboardMarkup(kb),
                      parse_mode=ParseMode.MARKDOWN)

async def update_persistent_backup(context: ContextTypes.DEFAULT_TYPE, force_new: bool = False):
    try:
        archive_path = await create_backup_async()
        if not os.path.exists(archive_path): 
            return False, "Файл архива не создан."

        saved_msg_id = await db.get_setting("backup_message_id")
        caption = f"💾 **Архив системы · мастер**\n📅 Дата (МСК): {get_moscow_now().strftime('%d.%m.%Y %H:%M:%S')}\nℹ️ Сообщение обновляется автоматически."

        if force_new:
            with open(archive_path, "rb") as f:
                msg = await context.bot.send_document(chat_id=ADMIN_ID, document=f, caption=caption, parse_mode=ParseMode.MARKDOWN)
                try: await context.bot.pin_chat_message(chat_id=ADMIN_ID, message_id=msg.message_id)
                except: pass
                await db.set_setting("backup_message_id", str(msg.message_id))
            return True, "Успешно"

        sent_new = False
        if saved_msg_id:
            try:
                with open(archive_path, "rb") as f:
                    await context.bot.edit_message_media(chat_id=ADMIN_ID, message_id=int(saved_msg_id), media=InputMediaDocument(media=f, caption=caption, parse_mode=ParseMode.MARKDOWN))
            except Exception: 
                sent_new = True
        else:
            sent_new = True

        if sent_new:
            if saved_msg_id: 
                await safe_delete(context, ADMIN_ID, int(saved_msg_id))
            with open(archive_path, "rb") as f:
                msg = await context.bot.send_document(chat_id=ADMIN_ID, document=f, caption=caption, parse_mode=ParseMode.MARKDOWN)
                try: await context.bot.pin_chat_message(chat_id=ADMIN_ID, message_id=msg.message_id)
                except: pass
                await db.set_setting("backup_message_id", str(msg.message_id))
                
        return True, "Успешно"
    except Exception as e: 
        print(f"Backup update error: {e}")
        return False, str(e)

async def dashboard_loop(context, chat_id, message_id):
    while state_data["dashboard_running"]:
        try:
            text = await get_dashboard()
            keyboard = [[InlineKeyboardButton("🔙 Главное меню · остановить", callback_data="back_to_main")]]
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=InlineKeyboardMarkup(keyboard))
        except Exception as e:
            if "not found" in str(e):
                state_data["dashboard_running"] = False
                break
        await asyncio.sleep(5)

async def start_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await stop_bg_tasks()
    deregister_menu(query.message.chat_id)
    
    state_data["dashboard_running"] = True
    state_data["dashboard_task"] = asyncio.create_task(dashboard_loop(context, query.message.chat_id, query.message.message_id))

# ==============================================================
# 🇷🇺 УПРАВЛЕНИЕ СЕРВЕРОМ RU (MASTER)
# ==============================================================

async def confirm_reboot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    keyboard = [[InlineKeyboardButton("🚨 Да, перезагрузить", callback_data="do_reboot_server")],[InlineKeyboardButton("🔙 Нет, отмена", callback_data="back_to_main")]]
    await update.callback_query.edit_message_text("⚠️ **Внимание!**\nВы собираетесь перезагрузить **физический сервер в России**.\nВы уверены?", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def do_reboot_server(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await broadcast_message(context.application, "⚠️ **Внимание!**\n\nСервер уходит на перезагрузку. VPN будет недоступен 2-3 минуты.", db)
    await db.log_event("System", "Admin requested RU physical server reboot.")
    await update.callback_query.edit_message_text(
        "🔄 **Команда на перезагрузку отправлена**\n\n"
        "Мастер уходит на перезагрузку, связь вернётся через 2–3 минуты. "
        "Бот перезапустится вместе с ним.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]),
        parse_mode=ParseMode.MARKDOWN)
    
    os.makedirs("/volumes/flags", exist_ok=True)
    with open("/volumes/flags/was_rebooting", "w") as f: f.write("true")
    with open("/volumes/flags/do_reboot", "w") as f: f.write("reboot_requested")


# ==============================================================
# 🇩🇪 УПРАВЛЕНИЕ СЕРВЕРОМ DE (AGENT)
# ==============================================================

async def de_confirm_reboot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    keyboard = [[InlineKeyboardButton("🚨 Да, перезагрузить", callback_data="do_de_reboot_server")],[InlineKeyboardButton("🔙 Нет, отмена", callback_data="back_to_main")]]
    await update.callback_query.edit_message_text("⚠️ **Внимание!**\nВы собираетесь удаленно перезагрузить **ФИЗИЧЕСКИЙ СЕРВЕР В ГЕРМАНИИ (DE Agent)**.\nВы уверены?", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def do_de_reboot_server(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.edit_message_text("🔄 Отправка команды ребута через туннель в Германию...")
    try:
        async with api_session() as session:
            async with session.post(f"{DE_AGENT_URL}/host/reboot", timeout=5) as resp:
                if resp.status == 200:
                    await update.callback_query.edit_message_text("✅ **Команда принята.**\n\nСервер в Германии уходит в ребут (1-2 минуты).", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
                    await db.log_event("System", "Admin requested DE Agent physical reboot via tunnel.")
                else:
                    await update.callback_query.edit_message_text(f"❌ **Ошибка агента:** HTTP {resp.status}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        await update.callback_query.edit_message_text(f"❌ **Ошибка связи с агентом:**\n`{e}`\nВозможно туннель упал.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)

# Строки, которые в журнале только мешают: мастер опрашивает агента каждые
# несколько секунд, и без отсева журнал состоит из них почти целиком.
NOISE = ('"GET /api/', '"POST /api/', "INFO:     10.13.13.1:")


def _useful_lines(raw):
    """Оставляет то, ради чего в журнал и смотрят.

    Возвращает (интересное, сколько отсеяно). Сколько именно — говорим вслух:
    иначе непонятно, то ли событий не было, то ли их спрятали."""
    keep, dropped = [], 0
    for line in (raw or "").splitlines():
        if any(n in line for n in NOISE):
            dropped += 1
            continue
        keep.append(line)
    return keep, dropped


async def de_read_logs(update: Update, context: ContextTypes.DEFAULT_TYPE, full=False):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    await update.callback_query.edit_message_text("⏳ Подключение к агенту в Германии и чтение логов...")
    try:
        async with api_session() as session:
            async with session.get(f"{DE_AGENT_URL}/logs?lines=150", timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    logs = data.get("logs", "")
                    keep, dropped = _useful_lines(logs)
                    body = logs if full else "\n".join(keep)

                    log_path = "/tmp/de_agent_logs.txt"
                    with open(log_path, "w", encoding="utf-8") as f:
                        f.write("Журнал немецкого узла\n")
                        if not full and dropped:
                            f.write(f"(скрыто {dropped} строк опроса панели — "
                                    f"их шлёт мастер каждые несколько секунд)\n")
                        f.write("\n" + (body or "событий не было"))

                    await safe_delete(context, update.callback_query.message.chat_id,
                                      update.callback_query.message.message_id)
                    caption = "📑 **Журнал немецкого узла**\n"
                    caption += ("Полный, со всеми обращениями к панели." if full
                                else f"Событий: {len(keep)}"
                                     + (f", скрыто {dropped} строк опроса панели"
                                        if dropped else ""))
                    kb = []
                    if not full:
                        kb.append([InlineKeyboardButton(
                            "📄 Полный журнал", callback_data="de_read_logs_full")])
                    kb.append([InlineKeyboardButton(
                        "🔙 Клиент-сервер", callback_data="menu_de_server")])
                    await context.bot.send_document(
                        chat_id=update.effective_chat.id,
                        document=open(log_path, "rb"),
                        caption=caption,
                        parse_mode=ParseMode.MARKDOWN,
                        reply_markup=InlineKeyboardMarkup(kb)
                    )
                else:
                    await update.callback_query.edit_message_text(f"❌ **Ошибка API агента:** HTTP {resp.status}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        await update.callback_query.edit_message_text(f"❌ **Ошибка туннеля:**\nНе удалось связаться с агентом.\n`{e}`", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)

async def _get_de_deploy_ts():
    """Текущая метка последнего деплоя DE (unix-ts). 0 если недоступна/не поддерживается."""
    try:
        async with api_session() as session:
            async with session.get(f"{DE_AGENT_URL}/host/deploy_status", timeout=5) as resp:
                if resp.status == 200:
                    return int((await resp.json()).get("ts", 0) or 0)
    except Exception:
        pass
    return 0

async def _watch_de_update(app, pre_ts):
    """После команды обновления DE ждём ПОДТВЕРЖДЕНИЯ, что она реально обновилась: поллим
    /host/deploy_status до ~5 мин и ловим ts новее, чем был до команды (pre_ts). Агент во
    время деплоя пересоздаётся (краткая недоступность) — это нормально, ретраим. По завершении
    шлём админу ✅ с новым commit-hash, либо ⚠️ при таймауте (сборка/pull не удались, или на
    DE ещё старый агент без обратной связи — тогда подтверждение появится со следующего раза)."""
    deadline = time.time() + 300
    while time.time() < deadline:
        await asyncio.sleep(10)
        try:
            async with api_session() as session:
                async with session.get(f"{DE_AGENT_URL}/host/deploy_status", timeout=5) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if int(data.get("ts", 0) or 0) > pre_ts:
                            h = data.get("hash", "") or "?"
                            await db.log_event("System", f"DE update confirmed (commit {h}).")
                            if ADMIN_ID:
                                try: await notify_admin(app, text=f"✅ **Германия обновилась.**\nВерсия (commit): `{h}`\nАгент снова онлайн.", parse_mode=ParseMode.MARKDOWN)
                                except Exception: pass
                            return
        except Exception:
            pass  # агент пересоздаётся — ждём дальше
    await db.log_event("Error", "DE update: подтверждение не пришло за таймаут.")
    if ADMIN_ID:
        try: await notify_admin(app, text="⚠️ **Германия: подтверждение обновления не пришло за ~5 мин.**\nВозможно, сборка/`git pull` не удались, либо на DE ещё старая версия агента без обратной связи (тогда подтверждение появится со следующего обновления). Проверь вручную.", parse_mode=ParseMode.MARKDOWN)
        except Exception: pass

async def de_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    await update.callback_query.edit_message_text("⏳ Передаю команду на обновление агента в Германии (Git Pull)...")
    # запоминаем текущую метку деплоя DE, чтобы потом дождаться НОВОЙ (подтверждение)
    pre_ts = await _get_de_deploy_ts()
    try:
        async with api_session() as session:
            async with session.post(f"{DE_AGENT_URL}/host/update", timeout=5) as resp:
                if resp.status == 200:
                    await update.callback_query.edit_message_text("✅ **Процесс обновления запущен!**\n\nАгент в Германии скачивает новую версию из Git и перезапускает контейнеры (~30-60 секунд).\n\nПришлю отдельное сообщение, когда обновление подтвердится.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
                    await db.log_event("System", "Admin triggered DE Agent update via tunnel.")
                    asyncio.create_task(_watch_de_update(context.application, pre_ts))
                else:
                    await update.callback_query.edit_message_text(f"❌ **Ошибка API агента:** HTTP {resp.status}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        await update.callback_query.edit_message_text(f"❌ **Ошибка связи:**\n`{e}`", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)

async def de_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    await update.callback_query.edit_message_text("⏳ Запрашиваю архив у агента в Германии…")
    try:
        async with api_session() as session:
            async with session.get(f"{DE_AGENT_URL}/backup", timeout=15) as resp:
                if resp.status == 200:
                    backup_path = "/tmp/de_agent_backup_received.tar.gz"
                    with open(backup_path, 'wb') as f:
                        f.write(await resp.read())
                    
                    await safe_delete(context, update.callback_query.message.chat_id, update.callback_query.message.message_id)
                    await context.bot.send_document(
                        chat_id=update.effective_chat.id,
                        document=open(backup_path, "rb"),
                        caption="💾 **Архив настроек немецкого узла**",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]),
                        parse_mode=ParseMode.MARKDOWN
                    )
                else:
                    await update.callback_query.edit_message_text(f"❌ **Ошибка агента:** HTTP {resp.status}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        await update.callback_query.edit_message_text(f"❌ **Ошибка загрузки:**\n`{e}`", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)

async def de_run_audit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    chat_id = update.effective_chat.id
    msg_id = update.callback_query.message.message_id

    await update.callback_query.edit_message_text("⏳ Запускаю аудит на сервере в Германии...")
    
    try:
        async with api_session() as session:
            async with session.post(f"{DE_AGENT_URL}/host/audit", timeout=5) as resp:
                if resp.status != 200:
                    raise Exception(f"HTTP {resp.status}")
    except Exception as e:
        await update.callback_query.edit_message_text(f"❌ **Ошибка запуска аудита:**\n`{e}`", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
        return

    for _ in range(30):
        try:
            async with api_session() as session:
                async with session.get(f"{DE_AGENT_URL}/host/audit_result", timeout=3) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("status") == "done":
                            report = json.loads(data["report"])
                            await send_de_audit_report(context, chat_id, msg_id, report)
                            return
                        elif data.get("status") == "running":
                            step = data.get("step", "...")
                            try:
                                await context.bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=f"🇩🇪 **Аудит Германии...**\nТекущий этап: `{step}`", parse_mode=ParseMode.MARKDOWN)
                            except: pass
        except: pass
        await asyncio.sleep(1.5)
        
    await update.callback_query.edit_message_text("❌ Таймаут ожидания результатов аудита от Германии.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]))

async def send_de_audit_report(context, chat_id, msg_id, report):
    full_report_path = "/tmp/de_audit_detailed.txt"
    with open(full_report_path, "w", encoding="utf-8") as rf:
        rf.write(f"=== АУДИТ DE AGENT ({get_moscow_now().strftime('%d.%m.%Y %H:%M:%S')}) ===\n\n")
        for cat_key, tests in report.items():
            rf.write(f"--- {cat_key.upper()} ---\n")
            for t in tests:
                icon = "[ OK ]" if t["status"] == "ok" else ("[WARN]" if t["status"] == "warning" else "[FAIL]")
                rf.write(f"{icon} {t['name']}: {t['msg']}\n")
            rf.write("\n")

    cat_names = {
        "network": "🌐 Сеть и маршрутизация",
        "host": "💻 Ресурсы сервера",
        "docker": "🐳 Среда Docker",
        "vpn": "🛡 Ядро VPN (exit-нода)",
        "storage": "🗄 Хранилище",
        "security": "🔐 Безопасность",
    }
    total_fails = total_warns = 0
    summary_text = "🇩🇪 **Итоги аудита DE (агент обхода)**\n" + ("━" * 14) + "\n"
    for cat_key, tests in report.items():
        cat_fails = sum(1 for t in tests if t["status"] == "error")
        cat_warns = sum(1 for t in tests if t["status"] == "warning")
        total_fails += cat_fails; total_warns += cat_warns
        cat_icon = "✅"
        if cat_fails > 0: cat_icon = "❌"
        elif cat_warns > 0: cat_icon = "⚠️"
        title = cat_names.get(cat_key, cat_key.capitalize())
        tail = ""
        if cat_fails or cat_warns:
            tail = "  · " + " ".join(([f"❌{cat_fails}"] if cat_fails else []) + ([f"⚠️{cat_warns}"] if cat_warns else []))
        summary_text += f"{cat_icon} **{title}**{tail}\n"

    verdict = "🟢 Всё в норме" if not total_fails and not total_warns else (
        f"🔴 Проблем: {total_fails}" + (f", предупреждений: {total_warns}" if total_warns else "")
        if total_fails else f"🟡 Предупреждений: {total_warns}")
    summary_text += ("━" * 14) + f"\n{verdict}\n📄 _Подробности — в файле._"
    
    await safe_delete(context, chat_id, msg_id)
    kb = [[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]
    with open(full_report_path, "rb") as rf:
        await context.bot.send_document(
            chat_id=chat_id, 
            document=rf, 
            caption=summary_text, 
            reply_markup=InlineKeyboardMarkup(kb), 
            parse_mode=ParseMode.MARKDOWN
        )

# ==============================================================
# ОСТАЛЬНЫЕ ФУНКЦИИ (ГРАФИКИ, ПОЛЬЗОВАТЕЛИ, ОБНОВЛЕНИЯ RU)
# ==============================================================

async def graph_loop(context, chat_id, message_id):
    while state_data["graph_running"]:
        await asyncio.sleep(10)
        if not state_data["graph_running"]: break
        try:
            path = await generate_vpn_graph()
            keyboard = [[InlineKeyboardButton("🔙 Назад · остановить", callback_data="back_to_main")]]
            with open(path, "rb") as f:
                media = InputMediaPhoto(media=f, caption=f"📡 **Трафик в реальном времени**\n⏳ Обновлено: `{get_moscow_now().strftime('%H:%M:%S')} МСК`", parse_mode=ParseMode.MARKDOWN)
                await context.bot.edit_message_media(chat_id=chat_id, message_id=message_id, media=media, reply_markup=InlineKeyboardMarkup(keyboard))
        except BadRequest as e:
            if "not modified" not in str(e): pass
        except Exception: pass

async def send_vpn_graph(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    query = update.callback_query
    await query.answer()
    await safe_delete(context, query.message.chat_id, query.message.message_id)

    try:
        path = await generate_vpn_graph()
        keyboard = [[InlineKeyboardButton("🔙 Назад · остановить", callback_data="back_to_main")]]
        msg = await context.bot.send_photo(chat_id=query.message.chat_id, photo=open(path, "rb"), caption=f"📡 **Трафик в реальном времени**\n⏳ Обновлено: `{get_moscow_now().strftime('%H:%M:%S')} МСК`", parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(keyboard))
        
        state_data["graph_running"] = True
        state_data["graph_task"] = asyncio.create_task(graph_loop(context, query.message.chat_id, msg.message_id))
    except Exception as e:
        await return_to_main_menu(update, context)
        await notify_admin(context.application, text=f"❌ Ошибка графика: {e}")

async def online_users_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    try:
        async with api_session() as session:
            async with session.get(f"{WG_API_URL}/peers", timeout=3) as resp:
                peers_data = await resp.json()

        from monitor import online_since   # старт текущей сессии (не затирается хэндшейками)

        db_users = await db.get_all_users()
        uuid_to_name = {u['uuid']: u['name'] for u in db_users}
        active_list =[]
        now = int(time.time())

        def _fmt_dur(secs):
            secs = int(max(0, secs)); h, rem = divmod(secs, 3600); m, s = divmod(rem, 60)
            return f"{h}ч {m}м" if h else (f"{m}м" if m else f"{s}с")

        seen = set()
        for peer in peers_data:
            last_hs = peer.get('latest_handshake', 0)
            if last_hs > 0 and (now - last_hs) < 180:
                # Старый ключ после перевыпуска — тот же человек, а не
                # «Unknown»; и один раз, даже если в сети оба его ключа.
                from utils import peer_person_uuid
                uuid_val = peer_person_uuid(peer.get('uuid'))
                if uuid_val in seen:
                    continue
                seen.add(uuid_val)
                name = uuid_to_name.get(uuid_val, "Unknown")
                since = online_since.get(uuid_val, last_hs)   # длительность СЕССИИ, а не с хэндшейка
                start_str = ts_to_moscow(since).strftime('%H:%M')
                active_list.append(
                    f"👤 **{escape_md(name)}**\n"
                    f"🟢 В сети `{_fmt_dur(now - since)}` · с {start_str} МСК"
                )

        if active_list:
            text = (f"🟢 **Онлайн: {len(active_list)}**\n" + ("━" * 14) + "\n\n"
                    + "\n\n".join(active_list))
        else:
            text = "💤 **Сейчас никого нет онлайн.**"
    except Exception as e: text = f"⚠️ Ошибка получения данных: {e}"
    
    try:
        await update.callback_query.edit_message_text(text=text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Назад", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            await safe_delete(context, update.effective_chat.id, update.callback_query.message.message_id)
            await context.bot.send_message(chat_id=update.effective_chat.id, text=text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Назад", callback_data="back_to_main")]]), parse_mode=ParseMode.MARKDOWN)

async def check_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    query = update.callback_query
    
    if query.data == "toggle_auto_update":
        local_hash, local_version, remote_hash, remote_version = context.user_data.get("update_info", ("unknown", "unknown", "unknown", "unknown"))
    else:
        await query.edit_message_text("⏳ Проверяю обновления мастера…")
        local_hash, local_version, remote_hash, remote_version = await asyncio.to_thread(get_update_info)
        context.user_data["update_info"] = (local_hash, local_version, remote_hash, remote_version)
        
    is_update_available = False
    if remote_hash != "unknown" and local_hash != "unknown" and remote_hash != local_hash:
        is_update_available = True
        
    safe_local_ver = escape_md(str(local_version))
    safe_remote_ver = escape_md(str(remote_version))
        
    text = "📦 **Обновления**\n" + ("━" * 14) + "\n"
    text += f"🖥 Установлено: `{safe_local_ver}` · `{local_hash}`\n"
    text += f"☁️ В репозитории: `{safe_remote_ver}` · `{remote_hash}`\n\n"

    if is_update_available:
        text += "⚠️ **Доступна новая версия.**\n"
        btn = InlineKeyboardButton("🇷🇺 Обновить RU", callback_data="do_update")
    else:
        text += "✅ Установлена последняя версия.\n"
        btn = InlineKeyboardButton("🇷🇺 Переустановить RU", callback_data="do_update")

    text += "🛡 Любое обновление — с проверкой и авто-откатом при сбое."

    auto_upd = await db.get_setting("auto_update_enabled")
    auto_upd_text = "🔔 Автообновления: ВКЛ" if auto_upd == "true" else "🔕 Автообновления: ВЫКЛ"

    keyboard = [
        [InlineKeyboardButton("🔄 Обновить всё (RU + DE)", callback_data="update_all")],
        [btn, InlineKeyboardButton("🇩🇪 Обновить DE", callback_data="de_update")],
        [InlineKeyboardButton(auto_upd_text, callback_data="toggle_auto_update")],
        [InlineKeyboardButton("📅 Запланировать обновление", callback_data="schedule_update")],
        [InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]
    ]
        
    try:
        await query.edit_message_text(
            text=text, 
            reply_markup=InlineKeyboardMarkup(keyboard), 
            parse_mode=ParseMode.MARKDOWN
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            print(f"Ошибка отрисовки меню обновлений: {e}")

async def toggle_auto_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
        current = await db.get_setting("auto_update_enabled")
        new_state = "false" if current == "true" else "true"
        await db.set_setting("auto_update_enabled", new_state)
        await check_update(update, context)
    except Exception as e:
        print(f"Ошибка переключения автообновления: {e}")
        await query.answer(f"Ошибка: {e}", show_alert=True)

async def schedule_update_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    query = update.callback_query
    keyboard = [[InlineKeyboardButton("🔙 Отмена", callback_data="back_to_main")]]
    await query.edit_message_text(
        "📅 **Планирование автоматического обновления**\n\n"
        "Введите дату и время проведения обновления в формате: `ДД.ММ.ГГГГ ЧЧ:ММ` (По Московскому Времени)\n"
        "Например: `15.05.2024 03:30`\n\n"
        "После сохранения система автоматически оповестит пользователей.",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )
    context.user_data["state"] = "awaiting_schedule_time"
    context.user_data["menu_msg_id"] = query.message.message_id

async def do_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.message.edit_reply_markup(reply_markup=None)
    # Рассылка всем. Здесь важнее не точность, а чтобы человек не дёргался:
    # для него значение имеет только момент обрыва, а он и правда короткий.
    await broadcast_message(
        context.application,
        "⚠️ **Технические работы**\n\nСервер уходит на обновление. "
        "Связь прервётся один раз, меньше чем на минуту, и вернётся сама.", db)
    await db.log_event("System", "Admin triggered system update via Git.")
    
    status_msg = await update.callback_query.message.reply_text("⚙️ Шаг 1/3: архив…")
    try:
        res = await update_persistent_backup(context)
        if isinstance(res, tuple) and not res[0]:
            await status_msg.edit_text(f"⚠️ Не удалось собрать архив: {res[1]}\nПродолжаю обновление...")
        else:
            await status_msg.edit_text("⚙️ Шаг 2/3: архив готов.\n⚙️ Шаг 3/3: Сигнал обновления...")
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Не удалось собрать архив: {e}\nПродолжаю обновление...")

    # Сроки названы по замеру, а не на глаз. На живом узле (одно ядро):
    # сборка образов около четырёх минут, пересоздание и проверка — ещё минута.
    # Связь при этом рвётся только в самом конце и меньше чем на минуту: пока
    # идёт сборка, старые контейнеры продолжают работать.
    #
    # Обещание «вернусь через минуту» было вдвое-впятеро оптимистичнее правды, и
    # это хуже, чем кажется: владелец идёт проверять, что сломалось, там, где
    # всё идёт по плану.
    await status_msg.edit_text(
        "🚀 **Обновление запущено.**\n\n"
        "Займёт около пяти минут: почти всё это время собираются образы, и "
        "старые контейнеры продолжают работать. Связь оборвётся один раз в "
        "самом конце, меньше чем на минуту.\n\n"
        "_Если новая версия окажется нездоровой, выкладка откатится на "
        "предыдущую сама._")

    os.makedirs("/volumes/flags", exist_ok=True)
    # was_updating ставит сам deploy.sh ПОСЛЕ успешного health-check (а на откате — не ставит),
    # поэтому уведомление «✅ Обновление завершено» приходит только на реальный успех.
    with open("/volumes/flags/do_update", "w") as f: f.write("update_requested")

async def update_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обновить ОБЕ ноды разом: сначала DE (по туннелю через агентский API), затем RU
    (флаг do_update; RU перезапустит бота). Подтверждение по каждой ноде приходит отдельно."""
    query = update.callback_query
    await query.message.edit_reply_markup(reply_markup=None)
    status = await query.message.reply_text("⏳ Запускаю обновление обеих нод (RU + DE)…")

    # 1) DE — командой по туннелю + фоновое слежение за завершением
    de_started = False
    pre_ts = await _get_de_deploy_ts()
    try:
        async with api_session() as session:
            async with session.post(f"{DE_AGENT_URL}/host/update", timeout=5) as resp:
                de_started = (resp.status == 200)
        if de_started:
            asyncio.create_task(_watch_de_update(context.application, pre_ts))
    except Exception:
        de_started = False

    # 2) оповещаем пользователей, бэкап, затем сигнал RU (он перезапустит контейнеры/бота)
    await broadcast_message(context.application, "⚠️ **Технические работы**\n\nОбновление серверов. Связь может прерваться на 1–2 минуты.", db)
    try:
        await update_persistent_backup(context)
    except Exception:
        pass
    await db.log_event("System", "Admin triggered UPDATE ALL (RU + DE).")

    de_txt = "🇩🇪 DE — команда отправлена ✅" if de_started else "🇩🇪 DE — агент не ответил ⚠️ (обнови отдельно)"
    await status.edit_text(
        f"🚀 **Обновление запущено на обеих нодах**\n\n{de_txt}\n🇷🇺 RU — сейчас перезапустится\n\n"
        "Бот вернётся через минуту и пришлёт подтверждение по каждой ноде.",
        parse_mode=ParseMode.MARKDOWN
    )

    os.makedirs("/volumes/flags", exist_ok=True)
    with open("/volumes/flags/do_update", "w") as f: f.write("update_requested")

# --- МЕНЮ ТЕХНИЧЕСКОЙ ПОДДЕРЖКИ ---
async def support_admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    query = update.callback_query
    deregister_menu(update.effective_chat.id)
    
    sql = """
        SELECT u.uuid, u.name, COUNT(t.id) as cnt 
        FROM users u 
        JOIN support_tickets t ON u.uuid = t.user_uuid 
        WHERE t.status='open' 
        GROUP BY u.uuid, u.name
    """
    rows = await db.fetch_all(sql)
    
    text = "🆘 **Активные обращения в Поддержку**\n\n"
    keyboard =[]
    
    if not rows:
        text += "✅ Нет открытых обращений. Все тикеты закрыты."
    else:
        text += "Выберите пользователя для просмотра тикетов:"
        for r in rows:
            keyboard.append([InlineKeyboardButton(f"👤 {r['name']} ({r['cnt']} шт)", callback_data=f"supp_usr_{r['uuid']}")])
            
    keyboard.append([InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def support_user_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE, uuid_val: str):
    query = update.callback_query
    user = await db.get_user_by_uuid(uuid_val)
    rows = await db.fetch_all("SELECT id, message, created_at FROM support_tickets WHERE user_uuid=$1 AND status='open' ORDER BY created_at ASC", uuid_val)
    
    name = user['name'] if user else "Неизвестно"
    text = f"👤 **Обращения от: {escape_md(name)}**\n\nВыберите конкретное обращение для ответа:"
    
    keyboard =[]
    for r in rows:
        short_text = r['message'][:20] + "..." if len(r['message']) > 20 else r['message']
        date_str = dt_to_moscow(r['created_at']).strftime('%d.%m %H:%M')
        keyboard.append([InlineKeyboardButton(f"[{date_str}] {short_text}", callback_data=f"supp_tkt_{r['id']}")])
        
    keyboard.append([InlineKeyboardButton("🔙 Назад к списку", callback_data="support_admin_menu")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def support_ticket_detail(update: Update, context: ContextTypes.DEFAULT_TYPE, ticket_id: str):
    query = update.callback_query
    rows = await db.fetch_all("SELECT user_uuid, message, created_at FROM support_tickets WHERE id=$1", int(ticket_id))
    if not rows:
        await query.answer("Обращение уже закрыто или не найдено.")
        return await support_admin_menu(update, context)
        
    t = rows[0]
    user = await db.get_user_by_uuid(t['user_uuid'])
    name = user['name'] if user else "Неизвестно"
    date_str = dt_to_moscow(t['created_at']).strftime('%d.%m.%Y %H:%M')
    
    text = f"🎫 **Обращение #{ticket_id}**\n👤 Пользователь: `{escape_md(name)}`\n🕒 Время: `{date_str}`\n\n📝 **Текст:**\n_{escape_md(t['message'])}_"
    
    keyboard = [
        [InlineKeyboardButton("✍️ Ответить", callback_data=f"supp_rep_{ticket_id}"),
         InlineKeyboardButton("✅ Закрыть без ответа", callback_data=f"supp_clo_{ticket_id}")],
        [InlineKeyboardButton("🔙 К пользователю", callback_data=f"supp_usr_{t['user_uuid']}")],
    ]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def support_reply_start(update: Update, context: ContextTypes.DEFAULT_TYPE, ticket_id: str):
    query = update.callback_query
    context.user_data["state"] = "awaiting_support_reply"
    context.user_data["reply_ticket_id"] = ticket_id
    context.user_data["menu_msg_id"] = query.message.message_id
    
    keyboard = [[InlineKeyboardButton("🔙 Отмена", callback_data=f"supp_tkt_{ticket_id}")]]
    await query.edit_message_text("✍️ **Введите текст ответа:**\n\nЭтот текст будет отправлен пользователю, а само обращение будет автоматически помечено как закрытое.", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def support_close_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE, ticket_id: str):
    query = update.callback_query
    await db.execute("UPDATE support_tickets SET status='closed' WHERE id=$1", int(ticket_id))
    await query.answer("Обращение закрыто!")
    await support_admin_menu(update, context)

# --- BACKUPS AND SYSTEM EXPORTS ---
async def backup_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    msg = await context.bot.send_message(chat_id=ADMIN_ID, text="⏳ **Создаю архив мастера…**\nСохраняю базу данных и ключи, пожалуйста, подождите.", parse_mode=ParseMode.MARKDOWN)
    success, err = await update_persistent_backup(context, force_new=True)
    if success:
        await context.bot.edit_message_text(chat_id=ADMIN_ID, message_id=msg.message_id, text="✅ **Новый архив создан и закреплён в шапке чата.**", parse_mode=ParseMode.MARKDOWN)
        await asyncio.sleep(4)
        await safe_delete(context, ADMIN_ID, msg.message_id)
    else:
        await context.bot.edit_message_text(chat_id=ADMIN_ID, message_id=msg.message_id, text=f"❌ **Не удалось создать архив:**\n`{err}`", parse_mode=ParseMode.MARKDOWN)

async def download_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer("Генерация логов...", show_alert=True)
    try:
        # Раньше выгрузка делала отдельный лист на каждого — тридцать листов, которые
        # никто не открывал. Теперь одна сводная страница с аналитикой.
        path = await db.export_summary_to_excel("/volumes/backups/vpn_summary.xlsx")
        await context.bot.send_document(chat_id=ADMIN_ID, document=open(path, "rb"), caption="📑 Сводка по пользователям (Excel)")
    except Exception as e: await notify_admin(context.application, text=f"❌ Ошибка генерации: {e}")

async def restore_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    keyboard = [[InlineKeyboardButton("🔙 Отмена", callback_data="back_to_main")]]
    await update.callback_query.edit_message_text("📤 **Отправьте боту файл резервной копии** `(.tar.gz или .tar.gz.gpg)`", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)
    context.user_data["state"] = "awaiting_restore_file"
    context.user_data["menu_msg_id"] = update.callback_query.message.message_id

async def restore_file_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from utils import check_admin 
    if not check_admin(update.effective_user.id): return
    if context.user_data.get("state") != "awaiting_restore_file": return
    
    user_msg_id = update.message.message_id
    chat_id = update.message.chat_id
    menu_id = context.user_data.get("menu_msg_id")
    await safe_delete(context, chat_id, user_msg_id)

    try:
        filename = update.message.document.file_name or ""
        if not filename.endswith((".tar.gz", ".tar.gz.gpg")):
            if menu_id:
                await context.bot.edit_message_text(
                    chat_id=chat_id, message_id=menu_id,
                    text="❌ Нужен файл архива `.tar.gz` или `.tar.gz.gpg`. "
                         "Пришлите его сообщением или вернитесь в меню.",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🔙 Главное меню",
                                               callback_data="back_to_main")]]),
                    parse_mode=ParseMode.MARKDOWN)
            return

        file = await context.bot.get_file(update.message.document.file_id)
        with tempfile.TemporaryDirectory(prefix="vpn-upload-") as directory:
            suffix = ".tar.gz.gpg" if filename.endswith(".gpg") else ".tar.gz"
            target = Path(directory) / ("restore" + suffix)
            await file.download_to_drive(target)
            if menu_id: await context.bot.edit_message_text(chat_id=chat_id, message_id=menu_id, text="⏳ Архив загружен. Начинаю восстановление...")
            await restore_backup(str(target))
        
        context.user_data["state"] = None
        await db.log_event("System", "System restored from backup archive.")
        await update_persistent_backup(context)
        await return_to_main_menu(update, context, message_id=menu_id, chat_id=chat_id)
    except Exception as e:
        if menu_id: 
            keyboard = [[InlineKeyboardButton("🔙 Назад", callback_data="back_to_main")]]
            await context.bot.edit_message_text(chat_id=chat_id, message_id=menu_id, text=f"❌ Ошибка восстановления:\n`{e}`", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def export_excel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer("Генерация БД...", show_alert=True)
    try:
        path = await db.export_to_excel("/volumes/backups/users_db.xlsx")
        await context.bot.send_document(chat_id=ADMIN_ID, document=open(path, "rb"), caption="📊 База данных и Логи")
    except Exception as e: await notify_admin(context.application, text=f"❌ Ошибка: {e}")

async def run_audit_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    deregister_menu(update.effective_chat.id)
    query = update.callback_query
    chat_id = query.message.chat_id
    msg_id = query.message.message_id

    await query.answer("Связь с демоном хоста (RU)...")

    flags_dir = "/volumes/flags"
    os.makedirs(flags_dir, exist_ok=True)
    
    status_file = os.path.join(flags_dir, "audit_status")
    report_file = os.path.join(flags_dir, "audit_report.json")
    if os.path.exists(status_file): os.remove(status_file)
    if os.path.exists(report_file): os.remove(report_file)

    with open(os.path.join(flags_dir, "do_audit"), "w") as f:
        f.write("run")

    stages = {
        "network": "🌐 Проверка сети и маршрутизации",
        "host": "💻 Анализ аппаратных ресурсов",
        "docker": "🐳 Проверка среды Docker",
        "vpn": "🛡 Тестирование ядра VPN",
        "storage": "🗄 Диагностика хранилища и БД",
        "security": "🔐 Аудит безопасности",
        "services": "⚙️ Анализ системных логов",
        "done": "✅ Сборка 50 параметров отчета"
    }

    dots_arr =[".  ", ".. ", "..."]
    current_stage = "init"
    
    for i in range(50):
        if os.path.exists(status_file):
            with open(status_file, "r") as f:
                current_stage = f.read().strip()
        
        if current_stage == "done" and os.path.exists(report_file):
            break

        dots = dots_arr[i % 3]
        text = "🛠 **Проверка мастера**\n\nВыполняется глубокая проверка системы:\n\n"
        
        stage_keys = list(stages.keys())
        try:
            cur_idx = stage_keys.index(current_stage) if current_stage in stage_keys else -1
        except ValueError:
            cur_idx = -1
            
        for idx, (k, v) in enumerate(stages.items()):
            if k == "done": continue
            if idx < cur_idx:
                text += f"✅ {v}\n"
            elif idx == cur_idx:
                text += f"🔄 {v}{dots}\n"
            else:
                text += f"⏳ {v}\n"
        
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=text, parse_mode=ParseMode.MARKDOWN)
        except BadRequest:
            pass
        
        await asyncio.sleep(0.6)

    if not os.path.exists(report_file):
        text = "❌ **Ошибка аудита:** Демон хоста не ответил.\nПроверьте: `sudo systemctl status vpn-updater`"
        kb = [[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]
        await context.bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=text, reply_markup=InlineKeyboardMarkup(kb), parse_mode=ParseMode.MARKDOWN)
        return

    try:
        with open(report_file, "r") as f:
            report = json.load(f)
    except Exception as e:
        text = f"❌ **Ошибка парсинга отчета:**\n`{e}`"
        kb = [[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]
        await context.bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=text, reply_markup=InlineKeyboardMarkup(kb), parse_mode=ParseMode.MARKDOWN)
        return

    full_report_path = "/tmp/audit_detailed_report.txt"
    with open(full_report_path, "w", encoding="utf-8") as rf:
        rf.write(f"=== ГЛОБАЛЬНЫЙ АУДИТ СЕРВЕРА RU ({get_moscow_now().strftime('%d.%m.%Y %H:%M:%S')}) ===\n\n")
        for cat_key, tests in report.items():
            cat_name = stages.get(cat_key, cat_key).upper()
            rf.write(f"--- {cat_name} ---\n")
            for t in tests:
                icon = "[ OK ]" if t["status"] == "ok" else ("[WARN]" if t["status"] == "warning" else "[FAIL]")
                rf.write(f"{icon} {t['name']}: {t['msg']}\n")
            rf.write("\n")

    total_tests = sum(len(tests) for tests in report.values())
    summary_text = f"🛡 **Итоги аудита RU · мастер**  ·  {total_tests} проверок\n" + ("━" * 14) + "\n"

    total_fails = 0
    total_warns = 0

    for cat_key, tests in report.items():
        cat_total = len(tests)
        cat_fails = sum(1 for t in tests if t["status"] == "error")
        cat_warns = sum(1 for t in tests if t["status"] == "warning")
        cat_ok = sum(1 for t in tests if t["status"] == "ok")

        total_fails += cat_fails
        total_warns += cat_warns

        cat_icon = "✅"
        if cat_fails > 0: cat_icon = "❌"
        elif cat_warns > 0: cat_icon = "⚠️"

        tail = ""
        if cat_fails or cat_warns:
            tail = "  " + " ".join(([f"❌{cat_fails}"] if cat_fails else []) + ([f"⚠️{cat_warns}"] if cat_warns else []))
        cat_name = stages.get(cat_key, cat_key)
        summary_text += f"{cat_icon} **{cat_name}** `{cat_ok}/{cat_total}`{tail}\n"

    summary_text += ("━" * 14) + "\n"

    if total_fails == 0 and total_warns == 0:
        summary_text += "🟢 **Вердикт:** сервер в идеальном состоянии."
    else:
        summary_text += f"{'🔴' if total_fails else '🟡'} **Вердикт:** ошибок {total_fails}, предупреждений {total_warns}\n"
        summary_text += "📄 _Подробности по каждому тесту — в файле ниже._"

    if len(summary_text) > 1000:
        summary_text = summary_text[:950] + "...\n📄 *Полный отчет в файле.*"

    await safe_delete(context, chat_id, msg_id)
    
    kb = [[InlineKeyboardButton("🔙 Главное меню", callback_data="back_to_main")]]
    with open(full_report_path, "rb") as rf:
        await context.bot.send_document(
            chat_id=chat_id, 
            document=rf, 
            caption=summary_text, 
            reply_markup=InlineKeyboardMarkup(kb), 
            parse_mode=ParseMode.MARKDOWN
        )

async def sub_menu_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stop_bg_tasks()
    query = update.callback_query
    deregister_menu(query.message.chat_id)  # снять с авто-перерисовки, иначе подменю «прыгает» в главное
    from ui import menu_ru_server, menu_de_server, menu_backups
    if query.data == "menu_ru_server":
        await query.edit_message_text("🇷🇺 **Мастер-сервер**\n\nРоссийский узел: ядро VPN, обновления, исключения.", reply_markup=menu_ru_server(), parse_mode=ParseMode.MARKDOWN)
    elif query.data == "menu_de_server":
        await query.edit_message_text("🇩🇪 **Клиент-сервер**\n\nНемецкий узел: через него уходит мировой трафик.", reply_markup=menu_de_server(), parse_mode=ParseMode.MARKDOWN)
    elif query.data == "menu_backups":
        await query.edit_message_text("💾 **Управление резервными копиями и логами**", reply_markup=menu_backups(), parse_mode=ParseMode.MARKDOWN)