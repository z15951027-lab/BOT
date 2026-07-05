"""
Бот-помощник для Telegram Business (мультиарендная версия).

Как это работает:
- Админ (config.ADMIN_ID) пишет боту кодовое слово из config.ADMIN_KEYWORD
  ("Админ" по умолчанию) и получает панель из двух кнопок: создать новый
  код доступа и посмотреть список "Telegram ID -> выданный код". Больше
  админу в этом боте ничего не нужно и не показывается.
- Клиент получает от админа код доступа, пишет боту /start, отправляет код,
  затем придумывает имя (используется в автоответе "занят"), после чего
  подключает бота в Telegram Business — и дальше пользуется ботом как
  полностью самостоятельным инстансом: свой анти-мат, свой автоответ, свои
  чаты, свой /settings.

Команды владельца (клиента) пишутся прямо в бизнес-чате с собеседником,
начиная с точки (например ".status"). Такое сообщение сразу удаляется, а
результат команды приходит клиенту личным сообщением от бота — собеседник
ничего не видит.

Запуск:
    python bot.py
(токен и путь к БД настраиваются в config.py или через переменные окружения)
"""

import logging
import re
import secrets
import time

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    TypeHandler,
    ContextTypes,
    filters,
)
from telegram.error import TelegramError

import config
import storage
import profanity

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# Алфавит для кодов доступа: без 0/O/1/I, чтобы человек не путал при вводе.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_access_code() -> str:
    groups = ["".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)) for _ in range(3)]
    return "-".join(groups)


def create_unique_access_code(created_by: int) -> str:
    for _ in range(10):
        code = generate_access_code()
        if storage.create_access_code(code, created_by):
            return code
    raise RuntimeError("Не удалось сгенерировать уникальный код доступа")


def is_admin(user_id: int) -> bool:
    return user_id == config.ADMIN_ID


# ---------------------------------------------------------------------------
# Вспомогательная логика (настройки чата/владельца)
# ---------------------------------------------------------------------------

def effective_mat_enabled(owner_user_id: int, business_connection_id: str, chat_id: int, row: dict = None) -> bool:
    row = row or storage.get_chat(business_connection_id, chat_id)
    if row["mat_override"] is None:
        return storage.get_bool_setting(owner_user_id, "mat_global")
    return bool(row["mat_override"])


def effective_busy_enabled(owner_user_id: int, business_connection_id: str, chat_id: int, row: dict = None) -> bool:
    row = row or storage.get_chat(business_connection_id, chat_id)
    if row["busy_skip"]:
        return False
    if row["busy_override"] is None:
        return storage.get_bool_setting(owner_user_id, "busy_global")
    return bool(row["busy_override"])


def is_muted(row: dict) -> bool:
    mu = row["mute_until"]
    if mu is None:
        return False
    if mu == -1:
        return True
    return time.time() < mu


def parse_duration(text: str):
    match = re.match(r"^(\d+)\s*([smhd])$", text.strip().lower())
    if not match:
        return None
    amount, unit = match.groups()
    return int(amount) * DURATION_UNITS[unit]


def format_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} сек"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ч"
    days = hours // 24
    return f"{days} дн"


def chat_label(chat) -> str:
    return chat.first_name or chat.title or chat.username or str(chat.id)


OWNER_COMMANDS_HELP = (
    ".status — статус чата\n"
    ".mat — вкл/выкл анти-мат только в этом чате\n"
    ".busy — вкл/выкл автоответ «занят» только в этом чате\n"
    ".skip — не применять общий режим «занят» к этому чату\n"
    ".mute / .mute 10m|2h|1d — заглушить собеседника\n"
    ".unmute — снять мут\n"
    ".clean 50 — удалить последние 50 сообщений\n\n"
    "Общие настройки — /settings, свой ID — /id."
)


# ---------------------------------------------------------------------------
# Команды владельца внутри бизнес-чата (".status", ".mute 10m" и т.д.)
# ---------------------------------------------------------------------------

async def handle_owner_command(bot, owner_user_id: int, business_connection_id: str, chat, text: str):
    """Возвращает текст ответа владельцу (или None, если это не команда)."""
    parts = text[1:].strip().split(maxsplit=1)
    if not parts or not parts[0]:
        return None
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    chat_id = chat.id
    label = chat_label(chat)

    if cmd == "status":
        row = storage.get_chat(business_connection_id, chat_id)
        mat_on = effective_mat_enabled(owner_user_id, business_connection_id, chat_id, row)
        busy_on = effective_busy_enabled(owner_user_id, business_connection_id, chat_id, row)
        if row["mute_until"] == -1:
            mute_desc = "навсегда"
        elif row["mute_until"] and row["mute_until"] > time.time():
            mute_desc = f"ещё {format_duration(int(row['mute_until'] - time.time()))}"
        else:
            mute_desc = "выкл"
        return (
            f"📊 Статус чата с {label}\n\n"
            f"🧼 Анти-мат: {'вкл' if mat_on else 'выкл'}\n"
            f"⏳ Автоответ «занят»: {'вкл' if busy_on else 'выкл'}"
            + (" (skip для этого чата)" if row["busy_skip"] else "") + "\n"
            f"🔇 Мут собеседника: {mute_desc}\n\n"
            f"Удалено за мат: {row['deleted_mat_count']}\n"
            f"Удалено как заглушенных: {row['deleted_mute_count']}\n"
            f"Очищено вручную: {row['cleaned_count']}"
        )

    if cmd == "busy":
        row = storage.get_chat(business_connection_id, chat_id)
        current = effective_busy_enabled(owner_user_id, business_connection_id, chat_id, row)
        storage.set_chat_field(business_connection_id, chat_id, "busy_override", 0 if current else 1)
        storage.set_chat_field(business_connection_id, chat_id, "busy_skip", 0)
        return f"⏳ Автоответ «занят» для чата с {label}: {'включён' if not current else 'выключен'}"

    if cmd == "skip":
        row = storage.get_chat(business_connection_id, chat_id)
        new_skip = 0 if row["busy_skip"] else 1
        storage.set_chat_field(business_connection_id, chat_id, "busy_skip", new_skip)
        return (
            f"⏭ Общий автоответ «занят» для чата с {label}: "
            + ("отключён (skip)" if new_skip else "снова применяется")
        )

    if cmd == "mat":
        row = storage.get_chat(business_connection_id, chat_id)
        current = effective_mat_enabled(owner_user_id, business_connection_id, chat_id, row)
        storage.set_chat_field(business_connection_id, chat_id, "mat_override", 0 if current else 1)
        return f"🧼 Анти-мат для чата с {label}: {'включён' if not current else 'выключен'}"

    if cmd == "mute":
        if arg:
            seconds = parse_duration(arg)
            if seconds is None:
                return "Не понял длительность. Пример: .mute 10m, .mute 2h, .mute 1d"
            storage.set_chat_field(business_connection_id, chat_id, "mute_until", int(time.time()) + seconds)
            return f"🔇 Чат с {label} заглушен на {format_duration(seconds)}"
        storage.set_chat_field(business_connection_id, chat_id, "mute_until", -1)
        return f"🔇 Чат с {label} заглушен навсегда"

    if cmd == "unmute":
        storage.set_chat_field(business_connection_id, chat_id, "mute_until", None)
        return f"🔊 Мут снят в чате с {label}"

    if cmd == "clean":
        n = 50
        if arg:
            try:
                n = max(1, min(100, int(arg)))
            except ValueError:
                pass
        ids = storage.get_last_message_ids(business_connection_id, chat_id, n)
        if not ids:
            return "Нет сохранённых сообщений для удаления в этом чате."
        try:
            await bot.delete_business_messages(business_connection_id=business_connection_id, message_ids=ids)
            storage.forget_messages(business_connection_id, chat_id, ids)
            storage.increment_chat_counter(business_connection_id, chat_id, "cleaned_count", len(ids))
            return f"🧹 Удалено {len(ids)} сообщений в чате с {label}"
        except TelegramError as exc:
            return (
                f"⚠️ Не получилось удалить сообщения: {exc}\n"
                "Проверьте, что боту выданы права на удаление сообщений в Telegram Business."
            )

    return None


# ---------------------------------------------------------------------------
# Обработчики апдейтов Telegram Business
# ---------------------------------------------------------------------------

async def on_business_connection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bc = update.business_connection

    if not storage.is_active_user(bc.user.id):
        # Подключить бота в Telegram Business может только пользователь,
        # активировавший бота своим кодом доступа (прошедший /start до конца).
        logger.warning("Отклонено business-подключение от неактивированного user_id=%s", bc.user.id)
        try:
            await context.bot.send_message(
                chat_id=bc.user_chat_id,
                text=(
                    "⛔ Этот бот работает только с активированными аккаунтами.\n"
                    "Если у вас есть код доступа, напишите боту /start и введите его."
                ),
            )
        except TelegramError:
            pass
        storage.upsert_connection(bc.id, bc.user.id, bc.user_chat_id, False)
        return

    storage.upsert_connection(bc.id, bc.user.id, bc.user_chat_id, bc.is_enabled)
    if not bc.is_enabled:
        return
    try:
        await context.bot.send_message(
            chat_id=bc.user_chat_id,
            text=(
                "✅ Подключено к вашему аккаунту Telegram Business.\n\n"
                "Команды пишите прямо в чате с собеседником — сообщение с командой "
                "удалится само, а ответ придёт сюда:\n" + OWNER_COMMANDS_HELP
            ),
        )
    except TelegramError:
        logger.exception("Не удалось отправить приветствие владельцу")


async def on_business_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.business_message
    bc_id = msg.business_connection_id

    conn = storage.get_connection(bc_id)
    if conn is None:
        try:
            bc = await context.bot.get_business_connection(bc_id)
            storage.upsert_connection(bc.id, bc.user.id, bc.user_chat_id, bc.is_enabled)
            conn = storage.get_connection(bc_id)
        except TelegramError:
            logger.exception("Не удалось получить business connection %s", bc_id)
            return

    owner_user_id = conn["owner_user_id"]
    owner_chat_id = conn["owner_chat_id"]
    chat = msg.chat
    is_owner = bool(msg.from_user) and msg.from_user.id == owner_user_id
    text = msg.text or msg.caption or ""

    if is_owner:
        if text.startswith("."):
            reply = await handle_owner_command(context.bot, owner_user_id, bc_id, chat, text)
            try:
                await context.bot.delete_business_messages(
                    business_connection_id=bc_id, message_ids=[msg.message_id]
                )
            except TelegramError as exc:
                reply = (reply or "") + f"\n⚠️ Не смог удалить командное сообщение: {exc}"
            if reply:
                try:
                    await context.bot.send_message(chat_id=owner_chat_id, text=reply)
                except TelegramError:
                    logger.exception("Не удалось отправить ответ владельцу")
            return
        storage.record_message(bc_id, chat.id, msg.message_id, chat_label(chat))
        return

    # Сообщение от собеседника
    storage.record_message(bc_id, chat.id, msg.message_id, chat_label(chat))
    row = storage.get_chat(bc_id, chat.id)

    if is_muted(row):
        try:
            await context.bot.delete_business_messages(business_connection_id=bc_id, message_ids=[msg.message_id])
            storage.increment_chat_counter(bc_id, chat.id, "deleted_mute_count")
        except TelegramError:
            logger.exception("Не удалось удалить сообщение заглушенного собеседника")
        return

    if effective_mat_enabled(owner_user_id, bc_id, chat.id, row) and profanity.contains_profanity(text):
        try:
            await context.bot.delete_business_messages(business_connection_id=bc_id, message_ids=[msg.message_id])
            storage.increment_chat_counter(bc_id, chat.id, "deleted_mat_count")
        except TelegramError:
            logger.exception("Не удалось удалить сообщение с матом")
        return

    if effective_busy_enabled(owner_user_id, bc_id, chat.id, row):
        last = row["last_autoreply_ts"] or 0
        if time.time() - last > config.AUTOREPLY_COOLDOWN_SECONDS:
            busy_text = storage.get_setting(owner_user_id, "busy_message")
            try:
                await context.bot.send_message(chat_id=chat.id, business_connection_id=bc_id, text=busy_text)
                storage.set_chat_field(bc_id, chat.id, "last_autoreply_ts", int(time.time()))
            except TelegramError:
                logger.exception("Не удалось отправить автоответ")


async def on_any_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.business_connection:
        await on_business_connection(update, context)
    elif update.business_message:
        await on_business_message(update, context)
    # edited_business_message и deleted_business_messages пока не обрабатываются —
    # при желании их легко добавить по аналогии с on_business_message.


# ---------------------------------------------------------------------------
# Личные команды (пишутся боту напрямую, не в бизнес-чате)
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user_id = update.effective_user.id

    if is_admin(user_id):
        await update.message.reply_text(
            "Привет! Это бот-помощник для Telegram Business.\n\n"
            f"Вы администратор. Отправьте слово «{config.ADMIN_KEYWORD}», чтобы открыть "
            "админ-панель (создание кодов доступа и список выданных ключей)."
        )
        return

    user = storage.get_user(user_id)
    if user and user["status"] == "active":
        await update.message.reply_text(
            "Бот уже активирован для вас.\n\n"
            "Команды в чате с конкретным собеседником пишите с точки в начале:\n"
            ".status .mat .busy .skip .mute .unmute .clean\n\n"
            "Общие настройки — /settings, свой ID — /id."
        )
        return

    storage.start_onboarding(user_id)
    await update.message.reply_text(
        "Привет! Я слежу за твоими чатами в Telegram Business:\n"
        "— удаляю мат от собеседников,\n"
        "— умею заглушать спамеров/нежелательных собеседников,\n"
        "— могу автоотвечать «занят»,\n"
        "— чищу историю чата по команде.\n\n"
        "Чтобы начать, отправьте код доступа, который вам дали."
    )


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    await update.message.reply_text(f"Твой Telegram ID: {update.effective_user.id}")


async def on_private_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обрабатывает обычные текстовые сообщения в личном чате с ботом:
    кодовое слово админа, ввод кода доступа, ввод имени для автоответов."""
    if update.effective_chat.type != "private":
        return
    user_id = update.effective_user.id
    text = (update.message.text or "").strip()

    if is_admin(user_id) and text == config.ADMIN_KEYWORD:
        await update.message.reply_text(_admin_panel_text(), reply_markup=_admin_panel_keyboard())
        return

    if is_admin(user_id):
        # У админа нет пользовательского сценария активации — просто подскажем.
        await update.message.reply_text(
            f"Чтобы открыть админ-панель, отправьте слово «{config.ADMIN_KEYWORD}»."
        )
        return

    user = storage.get_user(user_id)
    status = user["status"] if user else None

    if status == "awaiting_code":
        code_row = storage.redeem_code(text, user_id)
        if code_row is None:
            await update.message.reply_text(
                "Код не найден или уже был использован. Проверьте и отправьте его ещё раз."
            )
            return
        storage.set_user_field(user_id, "code", code_row["code"])
        storage.set_user_field(user_id, "status", "awaiting_name")
        await update.message.reply_text(
            "Код принят ✅\n\nТеперь напишите имя, которое будет использоваться в автоответах "
            "(например, ваше имя или имя компании)."
        )
        return

    if status == "awaiting_name":
        name = text[:64]
        storage.set_user_field(user_id, "display_name", name)
        storage.set_user_field(user_id, "status", "active")
        # Персонализируем автоответ «занят» указанным именем.
        storage.set_setting(
            user_id, "busy_message",
            f"Сейчас {name} занят(а), отвечу вам, как только смогу 🙏",
        )
        await update.message.reply_text(
            f"Готово, {name}! Бот активирован.\n\n"
            "Осталось подключить бота в Telegram Business:\n"
            "Настройки → Telegram Business → Чат-боты → выберите этого бота → включите права "
            "на чтение, отправку и удаление сообщений.\n\n"
            "После подключения команды в чате с конкретным собеседником пишите с точки в начале:\n"
            ".status .mat .busy .skip .mute .unmute .clean\n\n"
            "Общие настройки — /settings, свой ID — /id."
        )
        return

    # status == "active" или пользователь вообще не начинал — обычный текст не ждём.
    if status != "active":
        await update.message.reply_text("Напишите /start, чтобы начать.")


# ---- Админ-панель (кодовое слово в config.ADMIN_KEYWORD) ----

def _admin_panel_text() -> str:
    pending = storage.count_pending_codes()
    return (
        "🔐 Админ-панель\n\n"
        f"Неиспользованных кодов: {pending}\n\n"
        "Здесь можно создать код доступа для нового клиента или посмотреть, "
        "кому какой код уже выдан."
    )


def _admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 Создать новый код", callback_data="admin_gen_code")],
        [InlineKeyboardButton("📋 Список ID и ключей", callback_data="admin_list_keys")],
    ])


# ---- Панель клиента (/settings) ----

def _main_panel_text(owner_user_id: int) -> str:
    mat_on = storage.get_bool_setting(owner_user_id, "mat_global")
    busy_on = storage.get_bool_setting(owner_user_id, "busy_global")
    return (
        "⚙️ Настройки\n\n"
        f"🧼 Анти-мат (по умолчанию для всех чатов): {'вкл' if mat_on else 'выкл'}\n"
        f"⏳ Автоответ «занят» (по умолчанию для всех чатов): {'вкл' if busy_on else 'выкл'}\n\n"
        "Нажимай кнопки ниже — изменения применяются сразу."
    )


def _main_panel_keyboard(owner_user_id: int) -> InlineKeyboardMarkup:
    mat_on = storage.get_bool_setting(owner_user_id, "mat_global")
    busy_on = storage.get_bool_setting(owner_user_id, "busy_global")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Анти-мат во всех чатах: {'вкл' if mat_on else 'выкл'}", callback_data="toggle_mat")],
        [InlineKeyboardButton(f"Автоответ «занят» во всех чатах: {'вкл' if busy_on else 'выкл'}", callback_data="toggle_busy")],
        [InlineKeyboardButton("📋 Список чатов", callback_data="list_chats")],
        [InlineKeyboardButton("📈 Статистика", callback_data="stats")],
        [InlineKeyboardButton("🔄 Обновить", callback_data="back_main")],
    ])


def _chat_list_keyboard(bc_id: str) -> InlineKeyboardMarkup:
    chats = storage.get_all_chats(bc_id, limit=25)
    buttons = []
    for row in chats:
        label = row["chat_name"] or str(row["chat_id"])
        marker = ""
        if row["mute_until"] == -1 or (row["mute_until"] and row["mute_until"] > time.time()):
            marker = "🔇 "
        buttons.append([InlineKeyboardButton(f"{marker}{label}", callback_data=f"chat:{row['chat_id']}")])
    if not buttons:
        buttons.append([InlineKeyboardButton("Пока нет ни одного чата", callback_data="noop")])
    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="back_main")])
    return InlineKeyboardMarkup(buttons)


def _chat_detail_text(owner_user_id: int, bc_id: str, chat_id: int) -> str:
    row = storage.get_chat(bc_id, chat_id)
    label = row["chat_name"] or str(chat_id)
    mat_on = effective_mat_enabled(owner_user_id, bc_id, chat_id, row)
    busy_on = effective_busy_enabled(owner_user_id, bc_id, chat_id, row)
    if row["mute_until"] == -1:
        mute_desc = "навсегда"
    elif row["mute_until"] and row["mute_until"] > time.time():
        mute_desc = f"ещё {format_duration(int(row['mute_until'] - time.time()))}"
    else:
        mute_desc = "выкл"
    return (
        f"💬 Чат: {label}\n\n"
        f"🧼 Анти-мат: {'вкл' if mat_on else 'выкл'}\n"
        f"⏳ Автоответ «занят»: {'вкл' if busy_on else 'выкл'}"
        + (" (skip)" if row["busy_skip"] else "") + "\n"
        f"🔇 Мут: {mute_desc}\n\n"
        f"Удалено за мат: {row['deleted_mat_count']}\n"
        f"Удалено как заглушенных: {row['deleted_mute_count']}\n"
        f"Очищено вручную: {row['cleaned_count']}"
    )


def _chat_detail_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧼 Переключить анти-мат", callback_data=f"chat_mat:{chat_id}")],
        [InlineKeyboardButton("⏳ Переключить автоответ", callback_data=f"chat_busy:{chat_id}")],
        [InlineKeyboardButton("⏭ Переключить skip", callback_data=f"chat_skip:{chat_id}")],
        [
            InlineKeyboardButton("🔇 Мут 1ч", callback_data=f"chat_mute1h:{chat_id}"),
            InlineKeyboardButton("🔇 Мут 1д", callback_data=f"chat_mute1d:{chat_id}"),
            InlineKeyboardButton("🔇 Навсегда", callback_data=f"chat_muteforever:{chat_id}"),
        ],
        [InlineKeyboardButton("🔊 Снять мут", callback_data=f"chat_unmute:{chat_id}")],
        [InlineKeyboardButton("⬅️ К списку чатов", callback_data="list_chats")],
    ])


def _stats_text(bc_id: str) -> str:
    stats = storage.get_aggregate_stats(bc_id)
    return (
        "📈 Статистика по всем чатам\n\n"
        f"Всего чатов: {stats['chats_total'] or 0}\n"
        f"Заглушено сейчас: {stats['chats_muted'] or 0}\n"
        f"Удалено за мат: {stats['deleted_mat_total'] or 0}\n"
        f"Удалено как заглушенных: {stats['deleted_mute_total'] or 0}\n"
        f"Очищено вручную: {stats['cleaned_total'] or 0}"
    )


def _stats_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="back_main")]])


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user_id = update.effective_user.id
    if is_admin(user_id):
        await update.message.reply_text(
            f"У админа нет отдельных настроек — используйте слово «{config.ADMIN_KEYWORD}»."
        )
        return
    if not storage.is_active_user(user_id):
        await update.message.reply_text(
            "Бот ещё не активирован для вас. Напишите /start и введите код доступа."
        )
        return
    await update.message.reply_text(_main_panel_text(user_id), reply_markup=_main_panel_keyboard(user_id))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    data = query.data

    # ---- Админские действия ----
    if data.startswith("admin_"):
        if not is_admin(user_id):
            await query.answer("⛔ Доступно только администратору.", show_alert=True)
            return

        if data == "admin_gen_code":
            code = create_unique_access_code(config.ADMIN_ID)
            await query.answer()
            await query.edit_message_text(
                "✅ Новый код доступа создан:\n\n"
                f"`{code}`\n\n"
                "Отправьте его клиенту вместе с инструкцией: /start в этом боте, "
                "затем отправить код.",
                parse_mode="Markdown",
                reply_markup=_admin_panel_keyboard(),
            )
            return

        if data == "admin_list_keys":
            rows = storage.list_issued_keys()
            if not rows:
                text = "Пока ни один код не был активирован клиентом."
            else:
                lines = ["📋 Telegram ID и их ключи:\n"]
                for r in rows:
                    name = r["display_name"] or "—"
                    mark = "✅" if r["status"] == "active" else "⏳"
                    lines.append(f"{mark} `{r['telegram_id']}` ({name}) — `{r['code']}`")
                text = "\n".join(lines)
            await query.answer()
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=_admin_panel_keyboard())
            return

        await query.answer()
        return

    # ---- Настройки клиента ----
    if not storage.is_active_user(user_id):
        await query.answer("⛔ Бот для вас ещё не активирован.", show_alert=True)
        return

    if data == "toggle_mat":
        storage.set_bool_setting(user_id, "mat_global", not storage.get_bool_setting(user_id, "mat_global"))
        await query.answer()
        await query.edit_message_text(_main_panel_text(user_id), reply_markup=_main_panel_keyboard(user_id))
        return

    if data == "toggle_busy":
        storage.set_bool_setting(user_id, "busy_global", not storage.get_bool_setting(user_id, "busy_global"))
        await query.answer()
        await query.edit_message_text(_main_panel_text(user_id), reply_markup=_main_panel_keyboard(user_id))
        return

    if data == "back_main":
        await query.answer()
        await query.edit_message_text(_main_panel_text(user_id), reply_markup=_main_panel_keyboard(user_id))
        return

    if data == "noop":
        await query.answer()
        return

    conn = storage.get_connection_by_owner(user_id)
    if conn is None:
        await query.answer("Бот пока не подключён к вашему аккаунту Telegram Business.", show_alert=True)
        return
    bc_id = conn["business_connection_id"]

    if data == "list_chats":
        await query.answer()
        await query.edit_message_text("📋 Ваши чаты (по недавней активности):", reply_markup=_chat_list_keyboard(bc_id))
        return

    if data == "stats":
        await query.answer()
        await query.edit_message_text(_stats_text(bc_id), reply_markup=_stats_keyboard())
        return

    if data.startswith("chat:"):
        chat_id = int(data.split(":", 1)[1])
        await query.answer()
        await query.edit_message_text(_chat_detail_text(user_id, bc_id, chat_id), reply_markup=_chat_detail_keyboard(chat_id))
        return

    if ":" in data:
        action, chat_id_str = data.split(":", 1)
        chat_id = int(chat_id_str)
        row = storage.get_chat(bc_id, chat_id)

        if action == "chat_mat":
            current = effective_mat_enabled(user_id, bc_id, chat_id, row)
            storage.set_chat_field(bc_id, chat_id, "mat_override", 0 if current else 1)
        elif action == "chat_busy":
            current = effective_busy_enabled(user_id, bc_id, chat_id, row)
            storage.set_chat_field(bc_id, chat_id, "busy_override", 0 if current else 1)
            storage.set_chat_field(bc_id, chat_id, "busy_skip", 0)
        elif action == "chat_skip":
            storage.set_chat_field(bc_id, chat_id, "busy_skip", 0 if row["busy_skip"] else 1)
        elif action == "chat_mute1h":
            storage.set_chat_field(bc_id, chat_id, "mute_until", int(time.time()) + 3600)
        elif action == "chat_mute1d":
            storage.set_chat_field(bc_id, chat_id, "mute_until", int(time.time()) + 86400)
        elif action == "chat_muteforever":
            storage.set_chat_field(bc_id, chat_id, "mute_until", -1)
        elif action == "chat_unmute":
            storage.set_chat_field(bc_id, chat_id, "mute_until", None)
        else:
            await query.answer()
            return

        await query.answer()
        await query.edit_message_text(_chat_detail_text(user_id, bc_id, chat_id), reply_markup=_chat_detail_keyboard(chat_id))
        return

    await query.answer()


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

def main():
    storage.init_db()
    application = Application.builder().token(config.BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("id", cmd_id))
    application.add_handler(CommandHandler("settings", cmd_settings))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_private_text))
    # Отдельная группа, чтобы ловить business_connection / business_message,
    # не мешая обычным командам выше.
    application.add_handler(TypeHandler(Update, on_any_update), group=1)

    logger.info("Бот запускается...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
