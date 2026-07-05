"""
Хранилище на SQLite.

Бот многопользовательский: каждый клиент активирует бота своим кодом доступа
и дальше работает со своим собственным Telegram Business подключением и
своими настройками (анти-мат/автоответ/мут и т.д. — раздельно для каждого
владельца). Админ в этой схеме отдельного "рабочего" функционала не имеет —
только создаёт коды и смотрит, кому какой код выдан.
"""

import sqlite3
import time
from contextlib import closing

from config import DB_PATH, MESSAGE_HISTORY_LIMIT, DEFAULT_BUSY_MESSAGE

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    owner_user_id INTEGER,
    key TEXT,
    value TEXT,
    PRIMARY KEY (owner_user_id, key)
);

CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    status TEXT,            -- 'awaiting_code' | 'awaiting_name' | 'active'
    code TEXT,               -- какой код доступа активировал пользователя
    display_name TEXT,       -- имя, которое пользователь указал для автоответов
    created_at INTEGER,
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS access_codes (
    code TEXT PRIMARY KEY,
    created_by INTEGER,
    created_at INTEGER,
    used_by INTEGER,
    used_at INTEGER
);

CREATE TABLE IF NOT EXISTS connections (
    business_connection_id TEXT PRIMARY KEY,
    owner_user_id INTEGER,
    owner_chat_id INTEGER,
    is_enabled INTEGER
);

CREATE TABLE IF NOT EXISTS chats (
    business_connection_id TEXT,
    chat_id INTEGER,
    chat_name TEXT,
    mat_override INTEGER,      -- NULL = наследовать настройку владельца, 0/1 = свой режим
    busy_override INTEGER,     -- NULL = наследовать настройку владельца, 0/1 = свой режим
    busy_skip INTEGER DEFAULT 0,  -- 1 = игнорировать общий автоответ в этом чате
    mute_until INTEGER,        -- NULL = не заглушен, -1 = заглушен навсегда, иначе unix-время
    last_autoreply_ts INTEGER,
    last_seen_ts INTEGER,
    deleted_mat_count INTEGER DEFAULT 0,
    deleted_mute_count INTEGER DEFAULT 0,
    cleaned_count INTEGER DEFAULT 0,
    PRIMARY KEY (business_connection_id, chat_id)
);

CREATE TABLE IF NOT EXISTS messages (
    business_connection_id TEXT,
    chat_id INTEGER,
    message_id INTEGER,
    ts INTEGER
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(business_connection_id, chat_id, ts);
"""

_DEFAULT_SETTINGS = {
    "mat_global": "1",
    "busy_global": "0",
    "busy_message": DEFAULT_BUSY_MESSAGE,
}


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_columns(conn, table: str):
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def init_db():
    with closing(_connect()) as conn, conn:
        # Мягкая миграция со старой (одно-пользовательской) схемы settings:
        # раньше PRIMARY KEY был просто key, без owner_user_id. Такую таблицу
        # переиспользовать нельзя (составной ключ поменялся), поэтому уводим
        # её в архив и создаём новую — глобальные тумблеры в этом случае
        # один раз сбросятся к значениям по умолчанию для каждого владельца.
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='settings'"
        ).fetchone()
        if existing:
            cols = _table_columns(conn, "settings")
            if "owner_user_id" not in cols:
                conn.execute("ALTER TABLE settings RENAME TO settings_legacy_single_owner")

        conn.executescript(_SCHEMA)

        # Мягкая миграция для баз, созданных предыдущей версией схемы
        # (SQLite не поддерживает "ADD COLUMN IF NOT EXISTS", поэтому просто
        # игнорируем ошибку, если колонка уже есть).
        for ddl in (
            "ALTER TABLE chats ADD COLUMN chat_name TEXT",
            "ALTER TABLE chats ADD COLUMN last_seen_ts INTEGER",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass


# ---------- Настройки владельца (анти-мат/автоответ по умолчанию) ----------
# Каждый клиент (owner_user_id) хранит свои собственные "глобальные" тумблеры,
# которые по умолчанию применяются ко всем его чатам (можно переопределить
# на уровне отдельного чата через chats.mat_override / busy_override).

def get_setting(owner_user_id: int, key: str) -> str:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE owner_user_id = ? AND key = ?",
            (owner_user_id, key),
        ).fetchone()
        return row["value"] if row else _DEFAULT_SETTINGS.get(key)


def set_setting(owner_user_id: int, key: str, value):
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO settings (owner_user_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(owner_user_id, key) DO UPDATE SET value = excluded.value",
            (owner_user_id, key, str(value)),
        )


def get_bool_setting(owner_user_id: int, key: str) -> bool:
    return get_setting(owner_user_id, key) == "1"


def set_bool_setting(owner_user_id: int, key: str, value: bool):
    set_setting(owner_user_id, key, "1" if value else "0")


# ---------- Пользователи (клиенты, прошедшие/проходящие активацию) ----------

def get_user(telegram_id: int):
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        return dict(row) if row else None


def start_onboarding(telegram_id: int):
    """Создаёт (или сбрасывает в начальное состояние) запись пользователя."""
    now = int(time.time())
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO users (telegram_id, status, code, display_name, created_at, updated_at) "
            "VALUES (?, 'awaiting_code', NULL, NULL, ?, ?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET status = 'awaiting_code', updated_at = excluded.updated_at",
            (telegram_id, now, now),
        )


def set_user_field(telegram_id: int, field: str, value):
    assert field in {"status", "code", "display_name"}
    with closing(_connect()) as conn, conn:
        conn.execute(
            f"UPDATE users SET {field} = ?, updated_at = ? WHERE telegram_id = ?",
            (value, int(time.time()), telegram_id),
        )


def is_active_user(telegram_id: int) -> bool:
    user = get_user(telegram_id)
    return bool(user and user["status"] == "active")


# ---------- Коды доступа ----------

def create_access_code(code: str, created_by: int) -> bool:
    """Возвращает False, если такой код уже существует (коллизия)."""
    now = int(time.time())
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(
                "INSERT INTO access_codes (code, created_by, created_at, used_by, used_at) "
                "VALUES (?, ?, ?, NULL, NULL)",
                (code, created_by, now),
            )
        return True
    except sqlite3.IntegrityError:
        return False


def redeem_code(code: str, telegram_id: int):
    """Пытается погасить код доступа за данным пользователем.

    Возвращает dict с данными кода при успехе, иначе None (код не найден
    или уже использован).
    """
    code = code.strip().upper()
    with closing(_connect()) as conn, conn:
        row = conn.execute(
            "SELECT * FROM access_codes WHERE code = ?", (code,)
        ).fetchone()
        if row is None or row["used_by"] is not None:
            return None
        now = int(time.time())
        conn.execute(
            "UPDATE access_codes SET used_by = ?, used_at = ? WHERE code = ?",
            (telegram_id, now, code),
        )
        result = dict(row)
        result["used_by"] = telegram_id
        result["used_at"] = now
        return result


def list_issued_keys():
    """Список активированных пользователей вместе с их кодом — для админа."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT telegram_id, code, display_name, status FROM users "
            "WHERE code IS NOT NULL ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def count_pending_codes() -> int:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM access_codes WHERE used_by IS NULL"
        ).fetchone()
        return row["c"]


# ---------- Business connection (кто владелец аккаунта) ----------

def upsert_connection(business_connection_id: str, owner_user_id: int, owner_chat_id: int, is_enabled: bool):
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO connections (business_connection_id, owner_user_id, owner_chat_id, is_enabled) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(business_connection_id) DO UPDATE SET "
            "owner_user_id = excluded.owner_user_id, "
            "owner_chat_id = excluded.owner_chat_id, "
            "is_enabled = excluded.is_enabled",
            (business_connection_id, owner_user_id, owner_chat_id, int(is_enabled)),
        )


def get_connection(business_connection_id: str):
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM connections WHERE business_connection_id = ?",
            (business_connection_id,),
        ).fetchone()
        return dict(row) if row else None


def get_connection_by_owner(owner_user_id: int):
    """Возвращает самое свежее активное подключение для данного владельца."""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM connections WHERE owner_user_id = ? AND is_enabled = 1 "
            "ORDER BY rowid DESC LIMIT 1",
            (owner_user_id,),
        ).fetchone()
        return dict(row) if row else None


# ---------- Настройки конкретного чата ----------

def _ensure_chat_row(conn, business_connection_id: str, chat_id: int):
    conn.execute(
        "INSERT OR IGNORE INTO chats (business_connection_id, chat_id) VALUES (?, ?)",
        (business_connection_id, chat_id),
    )


def get_chat(business_connection_id: str, chat_id: int) -> dict:
    with closing(_connect()) as conn, conn:
        _ensure_chat_row(conn, business_connection_id, chat_id)
        row = conn.execute(
            "SELECT * FROM chats WHERE business_connection_id = ? AND chat_id = ?",
            (business_connection_id, chat_id),
        ).fetchone()
        return dict(row)


def set_chat_field(business_connection_id: str, chat_id: int, field: str, value):
    assert field in {
        "mat_override", "busy_override", "busy_skip", "mute_until",
        "last_autoreply_ts", "deleted_mat_count", "deleted_mute_count", "cleaned_count",
    }
    with closing(_connect()) as conn, conn:
        _ensure_chat_row(conn, business_connection_id, chat_id)
        conn.execute(
            f"UPDATE chats SET {field} = ? WHERE business_connection_id = ? AND chat_id = ?",
            (value, business_connection_id, chat_id),
        )


def increment_chat_counter(business_connection_id: str, chat_id: int, field: str, by: int = 1):
    with closing(_connect()) as conn, conn:
        _ensure_chat_row(conn, business_connection_id, chat_id)
        conn.execute(
            f"UPDATE chats SET {field} = {field} + ? WHERE business_connection_id = ? AND chat_id = ?",
            (by, business_connection_id, chat_id),
        )


# ---------- История сообщений (для .clean) ----------

def record_message(business_connection_id: str, chat_id: int, message_id: int, chat_name: str = None):
    now = int(time.time())
    with closing(_connect()) as conn, conn:
        _ensure_chat_row(conn, business_connection_id, chat_id)
        if chat_name:
            conn.execute(
                "UPDATE chats SET chat_name = ?, last_seen_ts = ? "
                "WHERE business_connection_id = ? AND chat_id = ?",
                (chat_name, now, business_connection_id, chat_id),
            )
        else:
            conn.execute(
                "UPDATE chats SET last_seen_ts = ? WHERE business_connection_id = ? AND chat_id = ?",
                (now, business_connection_id, chat_id),
            )
        conn.execute(
            "INSERT INTO messages (business_connection_id, chat_id, message_id, ts) VALUES (?, ?, ?, ?)",
            (business_connection_id, chat_id, message_id, now),
        )
        # Подчищаем старые записи сверх лимита, чтобы таблица не росла бесконечно.
        conn.execute(
            """
            DELETE FROM messages
            WHERE business_connection_id = ? AND chat_id = ? AND message_id NOT IN (
                SELECT message_id FROM messages
                WHERE business_connection_id = ? AND chat_id = ?
                ORDER BY ts DESC LIMIT ?
            )
            """,
            (business_connection_id, chat_id, business_connection_id, chat_id, MESSAGE_HISTORY_LIMIT),
        )


def get_last_message_ids(business_connection_id: str, chat_id: int, limit: int):
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT message_id FROM messages WHERE business_connection_id = ? AND chat_id = ? "
            "ORDER BY ts DESC LIMIT ?",
            (business_connection_id, chat_id, limit),
        ).fetchall()
        return [r["message_id"] for r in rows]


def get_all_chats(business_connection_id: str, limit: int = 25):
    """Список чатов, отсортированный по недавней активности — для панели клиента."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM chats WHERE business_connection_id = ? "
            "ORDER BY COALESCE(last_seen_ts, 0) DESC LIMIT ?",
            (business_connection_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_aggregate_stats(business_connection_id: str) -> dict:
    with closing(_connect()) as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS chats_total,
                SUM(CASE WHEN mute_until = -1 OR mute_until > strftime('%s','now') THEN 1 ELSE 0 END) AS chats_muted,
                COALESCE(SUM(deleted_mat_count), 0) AS deleted_mat_total,
                COALESCE(SUM(deleted_mute_count), 0) AS deleted_mute_total,
                COALESCE(SUM(cleaned_count), 0) AS cleaned_total
            FROM chats WHERE business_connection_id = ?
            """,
            (business_connection_id,),
        ).fetchone()
        return dict(row)


def forget_messages(business_connection_id: str, chat_id: int, message_ids):
    with closing(_connect()) as conn, conn:
        conn.executemany(
            "DELETE FROM messages WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?",
            [(business_connection_id, chat_id, mid) for mid in message_ids],
        )
