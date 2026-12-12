import hashlib
import hmac
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from config import (
    ADMIN_IDS,
    ALL_CASES_CONFIG,
    BOT_TOKEN,
    DB_PATH,
    EVENT_START_TS,
    EVENT_END_TS,
    POPIT_RELEASE_TS,
)

def connect_db() -> sqlite3.Connection:
    """Open the configured database with sane wait limits for concurrent API requests."""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


IDEA_COOLDOWN_NORMAL_SEC = 30 * 60
IDEA_COOLDOWN_REJECTED_SEC = 24 * 60 * 60

# 01.01.2027 00:00:00 МСК (UTC+3) = 2026-12-31 21:00:00 UTC
EASTER_2021_DEADLINE_TS = 1798750800
EASTER_2021_BADGE_ID = "retro_2021"
EASTER_2021_BADGE_ICON = "./badge.png"

MSK_TZ = timezone(timedelta(hours=3))

# Сетка 25 дней адвент-календаря (7–31 декабря)
# ~50/50 по доступности к выводу; 31 декабря крупные награды только на ставки, небольшие — к выводу
ADVENT_SCHEDULE: list[dict] = [
    {"day": 1,  "date_str": "7 дек",  "iso_date": "2026-12-07", "title": "Первый снег",        "stars": 5,  "stars_withdrawable": True,  "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "5 ★ к выводу"},
    {"day": 2,  "date_str": "8 дек",  "iso_date": "2026-12-08", "title": "Морозный билет",      "stars": 0,  "stars_withdrawable": False, "scratches": 1, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "1 скретч (на ставки)"},
    {"day": 3,  "date_str": "9 дек",  "iso_date": "2026-12-09", "title": "Искры гирлянды",     "stars": 5,  "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "5 ★ на ставки"},
    {"day": 4,  "date_str": "10 дек", "iso_date": "2026-12-10", "title": "Лавинный старт",     "stars": 0,  "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": {"nominal": 75,  "payout_pct": 5,  "max_payout": 10, "withdrawable": True},  "min_deposit": 0,  "hot": False, "note": "Фрибет 75 ★ (5%, кап 10 ★ → вывод)"},
    {"day": 5,  "date_str": "11 дек", "iso_date": "2026-12-11", "title": "Пятничный старт",    "stars": 5,  "stars_withdrawable": True,  "scratches": 1, "scratches_withdrawable": False, "freebet": None, "min_deposit": 5,  "hot": True,  "note": "Деп от 5 ★ · 5 ★ вывод + скретч ставки"},
    {"day": 6,  "date_str": "12 дек", "iso_date": "2026-12-12", "title": "Субботний мороз",    "stars": 7,  "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "7 ★ на ставки"},
    {"day": 7,  "date_str": "13 дек", "iso_date": "2026-12-13", "title": "Первая неделя",      "stars": 0,  "stars_withdrawable": False, "scratches": 1, "scratches_withdrawable": True,  "freebet": None, "min_deposit": 0,  "hot": False, "note": "1 скретч (выигрыш к выводу)"},
    {"day": 8,  "date_str": "14 дек", "iso_date": "2026-12-14", "title": "Снежный ком",        "stars": 8,  "stars_withdrawable": True,  "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "8 ★ к выводу"},
    {"day": 9,  "date_str": "15 дек", "iso_date": "2026-12-15", "title": "Тонкий лёд",         "stars": 10, "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": {"nominal": 100, "payout_pct": 5,  "max_payout": 15, "withdrawable": True},  "min_deposit": 10, "hot": True,  "note": "Деп от 10 ★ · 10 ★ ставки + фрибет 100 ★"},
    {"day": 10, "date_str": "16 дек", "iso_date": "2026-12-16", "title": "Десятка зимы",       "stars": 0,  "stars_withdrawable": False, "scratches": 2, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "2 скретча (на ставки)"},
    {"day": 11, "date_str": "17 дек", "iso_date": "2026-12-17", "title": "Хрустальный звон",   "stars": 10, "stars_withdrawable": True,  "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "10 ★ к выводу"},
    {"day": 12, "date_str": "18 дек", "iso_date": "2026-12-18", "title": "Середина пути",      "stars": 0,  "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": {"nominal": 125, "payout_pct": 6,  "max_payout": 18, "withdrawable": False}, "min_deposit": 0,  "hot": False, "note": "Фрибет 125 ★ (6%, кап 18 ★ → ставки)"},
    {"day": 13, "date_str": "19 дек", "iso_date": "2026-12-19", "title": "Секрет вьюги",       "stars": 10, "stars_withdrawable": False, "scratches": 1, "scratches_withdrawable": False, "freebet": None, "min_deposit": 10, "hot": True,  "note": "Деп от 10 ★ · 10 ★ + скретч на ставки"},
    {"day": 14, "date_str": "20 дек", "iso_date": "2026-12-20", "title": "Северное сияние",    "stars": 12, "stars_withdrawable": True,  "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "12 ★ к выводу"},
    {"day": 15, "date_str": "21 дек", "iso_date": "2026-12-21", "title": "Зимний трофей",      "stars": 0,  "stars_withdrawable": False, "scratches": 2, "scratches_withdrawable": True,  "freebet": None, "min_deposit": 0,  "hot": False, "note": "2 скретча (выигрыш к выводу)"},
    {"day": 16, "date_str": "22 дек", "iso_date": "2026-12-22", "title": "Предчувствие чуда",  "stars": 12, "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "12 ★ на ставки"},
    {"day": 17, "date_str": "23 дек", "iso_date": "2026-12-23", "title": "Новогодний экспресс","stars": 15, "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": {"nominal": 150, "payout_pct": 7,  "max_payout": 20, "withdrawable": True},  "min_deposit": 15, "hot": True,  "note": "Деп от 15 ★ · 15 ★ ставки + фрибет 150 ★"},
    {"day": 18, "date_str": "24 дек", "iso_date": "2026-12-24", "title": "Предпраздничный",    "stars": 0,  "stars_withdrawable": False, "scratches": 2, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "2 скретча (на ставки)"},
    {"day": 19, "date_str": "25 дек", "iso_date": "2026-12-25", "title": "Неделя до курантов", "stars": 15, "stars_withdrawable": True,  "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "15 ★ к выводу"},
    {"day": 20, "date_str": "26 дек", "iso_date": "2026-12-26", "title": "Мандариновый запас", "stars": 10, "stars_withdrawable": True,  "scratches": 0, "scratches_withdrawable": False, "freebet": {"nominal": 175, "payout_pct": 7,  "max_payout": 25, "withdrawable": False}, "min_deposit": 0,  "hot": False, "note": "10 ★ вывод + фрибет 175 ★ (на ставки)"},
    {"day": 21, "date_str": "27 дек", "iso_date": "2026-12-27", "title": "Золотая снежинка",   "stars": 15, "stars_withdrawable": False, "scratches": 2, "scratches_withdrawable": False, "freebet": None, "min_deposit": 15, "hot": True,  "note": "Деп от 15 ★ · 15 ★ + 2 скретча на ставки"},
    {"day": 22, "date_str": "28 дек", "iso_date": "2026-12-28", "title": "Ледяной сейф",       "stars": 10, "stars_withdrawable": True,  "scratches": 2, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "10 ★ вывод + 2 скретча на ставки"},
    {"day": 23, "date_str": "29 дек", "iso_date": "2026-12-29", "title": "Почти финал",        "stars": 20, "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": None, "min_deposit": 0,  "hot": False, "note": "20 ★ на ставки"},
    {"day": 24, "date_str": "30 дек", "iso_date": "2026-12-30", "title": "Канун Нового года",  "stars": 20, "stars_withdrawable": False, "scratches": 0, "scratches_withdrawable": False, "freebet": {"nominal": 220, "payout_pct": 8,  "max_payout": 30, "withdrawable": True},  "min_deposit": 15, "hot": True,  "note": "Деп от 15 ★ · 20 ★ ставки + фрибет 220 ★"},
    {
        "day": 25,
        "date_str": "31 дек",
        "iso_date": "2026-12-31",
        "title": "Главная ёлка GiftezUp",
        "stars": 50,
        "stars_withdrawable": False,
        "scratches": 3,
        "scratches_withdrawable": True,
        "freebet": {"nominal": 300, "payout_pct": 10, "max_payout": 50, "withdrawable": False},
        "min_deposit": 0,
        "hot": True,
        "note": "50 ★ и фрибет 300 ★ на ставки · 3 скретча к выводу",
    },
]


def get_msk_now(now_ts: int | None = None) -> datetime:
    ts = int(now_ts) if now_ts is not None else int(time.time())
    return datetime.fromtimestamp(ts, tz=MSK_TZ)


def get_msk_date_str(now_ts: int | None = None) -> str:
    return get_msk_now(now_ts).strftime("%Y-%m-%d")


def get_msk_day_bounds_ts(iso_date: str) -> tuple[int, int]:
    dt = datetime.strptime(iso_date, "%Y-%m-%d").replace(tzinfo=MSK_TZ)
    start_ts = int(dt.timestamp())
    end_ts = int((dt + timedelta(days=1)).timestamp()) - 1
    return start_ts, end_ts


def init_db() -> None:
    # WAL improves reliability when the web API and background workers access SQLite together.
    conn = connect_db()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA wal_autocheckpoint = 1000")
    integrity = conn.execute("PRAGMA quick_check").fetchone()
    if not integrity or str(integrity[0]).lower() != "ok":
        conn.close()
        raise RuntimeError(f"SQLite integrity check failed for {DB_PATH}: {integrity}")
    print(f"[database] SQLite ready: {DB_PATH} | integrity={integrity[0]} | journal=WAL")
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            last_free_spin INTEGER DEFAULT 0,
            reminded_24h INTEGER DEFAULT 1,
            stars_balance INTEGER DEFAULT 0,
            wager_left INTEGER DEFAULT 0,
            total_spins INTEGER DEFAULT 0,
            sub_cached INTEGER DEFAULT 0,
            sub_checked_at INTEGER DEFAULT 0,
            event_points INTEGER DEFAULT 0,
            event_claimed_stage INTEGER DEFAULT 0,
            badges_json TEXT DEFAULT '[]'
        )
    """)

    cur.execute("PRAGMA table_info(users)")
    existing_cols = {row[1] for row in cur.fetchall()}
    for col_sql in [
        "ALTER TABLE users ADD COLUMN stars_balance INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN wager_left INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN total_spins INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN sub_cached INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN sub_checked_at INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN event_points INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN event_claimed_stage INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN badges_json TEXT DEFAULT '[]'",
    ]:
        col_name = col_sql.split("ADD COLUMN ")[1].split()[0]
        if col_name not in existing_cols:
            cur.execute(col_sql)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('maintenance_mode', '0')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('update_mode', '0')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('ui_public_version', 'v2')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('ui_admin_version', 'v2')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('event_snowflakes_enabled', '1')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('avalanche_history_reset_at', '0')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('admin_scratch_xray', '0')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('popit_preview_admin', '0')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('popit_preview_public', '0')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('dice_preview_admin', '0')")
    cur.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('dice_preview_public', '0')")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS popit_games (
            user_id INTEGER PRIMARY KEY,
            grid_size INTEGER NOT NULL DEFAULT 5,
            bombs_count INTEGER NOT NULL DEFAULT 3,
            bet_stars INTEGER NOT NULL DEFAULT 1,
            bombs_json TEXT NOT NULL DEFAULT '[]',
            opened_json TEXT NOT NULL DEFAULT '[]',
            current_mult REAL NOT NULL DEFAULT 1.0,
            status TEXT NOT NULL DEFAULT 'playing',
            payout INTEGER NOT NULL DEFAULT 0,
            hit_bomb_index INTEGER NOT NULL DEFAULT -1,
            created_at INTEGER NOT NULL DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS upgrader_user_stats (
            user_id INTEGER PRIMARY KEY,
            good_loss_streak INTEGER NOT NULL DEFAULT 0,
            last_chance_bucket TEXT NOT NULL DEFAULT '',
            same_chance_streak INTEGER NOT NULL DEFAULT 0,
            same_chance_wins INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS case_stock (
            case_id TEXT PRIMARY KEY,
            opens_count INTEGER DEFAULT 0,
            max_opens INTEGER DEFAULT 50
        )
    """)
    for cid, cfg in ALL_CASES_CONFIG.items():
        if cfg.get("availability") == "limited":
            cur.execute(
                "INSERT OR IGNORE INTO case_stock (case_id, opens_count, max_opens) VALUES (?, 0, ?)",
                (cid, int(cfg.get("default_max_opens", 50))),
            )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_free_cases (
            user_id INTEGER NOT NULL,
            case_id TEXT NOT NULL,
            count INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, case_id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS avalanche_shared_rounds (
            round_id TEXT PRIMARY KEY,
            epoch_idx INTEGER NOT NULL,
            crash_mult REAL NOT NULL,
            started_at INTEGER NOT NULL,
            finalized INTEGER DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS avalanche_bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT DEFAULT '',
            bet_stars INTEGER NOT NULL,
            auto_mult REAL DEFAULT 0,
            status TEXT DEFAULT 'playing',
            cashout_mult REAL DEFAULT 0,
            payout INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL,
            UNIQUE(round_id, user_id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS avalanche_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id TEXT UNIQUE NOT NULL,
            crash_mult REAL NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS withdraw_requests (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            cost_stars INTEGER NOT NULL,
            payout_stars INTEGER NOT NULL,
            breakdown TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            status TEXT DEFAULT 'processing'
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS promocodes (
            code TEXT PRIMARY KEY,
            reward_stars INTEGER NOT NULL DEFAULT 0,
            max_uses INTEGER NOT NULL DEFAULT 1,
            uses_count INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1,
            reward_type TEXT DEFAULT 'stars',
            case_id TEXT DEFAULT '',
            reward_cases INTEGER DEFAULT 0,
            bonus_pct INTEGER DEFAULT 0,
            max_bonus_stars INTEGER DEFAULT 0,
            min_deposit_stars INTEGER DEFAULT 0
        )
    """)
    cur.execute("PRAGMA table_info(promocodes)")
    promo_cols = {row[1] for row in cur.fetchall()}
    for col_sql in [
        "ALTER TABLE promocodes ADD COLUMN reward_type TEXT DEFAULT 'stars'",
        "ALTER TABLE promocodes ADD COLUMN case_id TEXT DEFAULT ''",
        "ALTER TABLE promocodes ADD COLUMN reward_cases INTEGER DEFAULT 0",
        "ALTER TABLE promocodes ADD COLUMN bonus_pct INTEGER DEFAULT 0",
        "ALTER TABLE promocodes ADD COLUMN max_bonus_stars INTEGER DEFAULT 0",
        "ALTER TABLE promocodes ADD COLUMN min_deposit_stars INTEGER DEFAULT 0",
    ]:
        col_name = col_sql.split("ADD COLUMN ")[1].split()[0]
        if col_name not in promo_cols:
            cur.execute(col_sql)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS promo_activations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            activated_at INTEGER NOT NULL,
            UNIQUE(code, user_id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_pending_deposit_promo (
            user_id INTEGER PRIMARY KEY,
            code TEXT NOT NULL,
            bonus_pct INTEGER NOT NULL,
            max_bonus_stars INTEGER DEFAULT 0,
            min_deposit_stars INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL
        )
    """)

    cur.execute("PRAGMA table_info(user_pending_deposit_promo)")
    pending_promo_cols = {row[1] for row in cur.fetchall()}
    if "min_deposit_stars" not in pending_promo_cols:
        cur.execute("ALTER TABLE user_pending_deposit_promo ADD COLUMN min_deposit_stars INTEGER DEFAULT 0")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS pending_drops (
            drop_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            case_id TEXT NOT NULL,
            drop_type TEXT NOT NULL,
            gift_id TEXT DEFAULT '',
            stars_amount INTEGER DEFAULT 0,
            label TEXT DEFAULT '',
            icon TEXT DEFAULT '',
            rerolled INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_ideas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT DEFAULT '',
            theme TEXT NOT NULL,
            description TEXT NOT NULL,
            implementation_logic TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            stars_reward INTEGER DEFAULT 0,
            eta_updates TEXT DEFAULT '',
            reject_reason TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            reviewed_at INTEGER DEFAULT 0,
            hidden_admin INTEGER DEFAULT 0,
            hidden_user INTEGER DEFAULT 0
        )
    """)
    cur.execute("PRAGMA table_info(user_ideas)")
    idea_cols = {row[1] for row in cur.fetchall()}
    for col_sql in [
        "ALTER TABLE user_ideas ADD COLUMN hidden_admin INTEGER DEFAULT 0",
        "ALTER TABLE user_ideas ADD COLUMN hidden_user INTEGER DEFAULT 0",
    ]:
        col_name = col_sql.split("ADD COLUMN ")[1].split()[0]
        if col_name not in idea_cols:
            cur.execute(col_sql)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS scratch_tickets (
            user_id INTEGER PRIMARY KEY,
            cells_json TEXT NOT NULL,
            revealed_json TEXT NOT NULL,
            extra_bought INTEGER DEFAULT 0,
            status TEXT DEFAULT 'playing',
            prize_stars INTEGER DEFAULT 0,
            is_consolation INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL,
            finished_at INTEGER DEFAULT 0,
            bonus_tickets INTEGER DEFAULT 0,
            bonus_extra_attempts INTEGER DEFAULT 0
        )
    """)
    cur.execute("PRAGMA table_info(scratch_tickets)")
    scratch_cols = {row[1] for row in cur.fetchall()}
    for col_sql in [
        "ALTER TABLE scratch_tickets ADD COLUMN bonus_tickets INTEGER DEFAULT 0",
        "ALTER TABLE scratch_tickets ADD COLUMN bonus_extra_attempts INTEGER DEFAULT 0",
    ]:
        col_name = col_sql.split("ADD COLUMN ")[1].split()[0]
        if col_name not in scratch_cols:
            cur.execute(col_sql)

    # 25-дневный Адвент-календарь:Claims и бессрочные индивидуальные фрибеты
    cur.execute("""
        CREATE TABLE IF NOT EXISTS advent_claims (
            user_id INTEGER NOT NULL,
            day_num INTEGER NOT NULL,
            iso_date TEXT NOT NULL,
            claimed_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, day_num)
        )
    """)

    # История пополнений Stars (нужна для дней Адвента с условием депозита)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS topup_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            stars INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_topup_history_user_time ON topup_history (user_id, created_at)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_freebets (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            nominal INTEGER NOT NULL,
            payout_pct INTEGER NOT NULL DEFAULT 5,
            max_payout INTEGER NOT NULL DEFAULT 10,
            withdrawable INTEGER NOT NULL DEFAULT 0,
            source_label TEXT DEFAULT 'Адвент-календарь',
            used INTEGER NOT NULL DEFAULT 0,
            used_round_id TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            used_at INTEGER DEFAULT 0
        )
    """)

    conn.commit()
    conn.close()


def get_user_freebets(user_id: int, include_used: bool = False) -> list[dict]:
    conn = connect_db()
    cur = conn.cursor()
    if include_used:
        cur.execute(
            """
            SELECT id, nominal, payout_pct, max_payout, withdrawable, source_label, used, created_at, used_at
            FROM user_freebets
            WHERE user_id = ?
            ORDER BY nominal ASC, created_at ASC
            """,
            (int(user_id),),
        )
    else:
        cur.execute(
            """
            SELECT id, nominal, payout_pct, max_payout, withdrawable, source_label, used, created_at, used_at
            FROM user_freebets
            WHERE user_id = ? AND used = 0
            ORDER BY nominal ASC, created_at ASC
            """,
            (int(user_id),),
        )
    rows = cur.fetchall()
    conn.close()
    return [
        {
            "id": str(r[0]),
            "nominal": int(r[1]),
            "payout_pct": int(r[2]),
            "max_payout": int(r[3]),
            "withdrawable": bool(r[4]),
            "source_label": str(r[5] or ""),
            "used": bool(r[6]),
            "created_at": int(r[7] or 0),
            "used_at": int(r[8] or 0),
        }
        for r in rows
    ]


def grant_user_freebet(
    conn: sqlite3.Connection,
    freebet_id: str,
    user_id: int,
    nominal: int,
    payout_pct: int,
    max_payout: int,
    withdrawable: bool,
    source_label: str,
    now_ts: int | None = None,
) -> None:
    ts = now_ts if now_ts is not None else int(time.time())
    conn.execute(
        """
        INSERT INTO user_freebets (
            id, user_id, nominal, payout_pct, max_payout, withdrawable, source_label, used, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            freebet_id,
            int(user_id),
            int(nominal),
            int(payout_pct),
            int(max_payout),
            1 if withdrawable else 0,
            str(source_label or "Бонус")[:80],
            ts,
        ),
    )


def get_system_modes() -> dict:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT key, value FROM app_settings
        WHERE key IN (
            'maintenance_mode', 'update_mode', 'ui_public_version',
            'ui_admin_version', 'event_snowflakes_enabled', 'avalanche_history_reset_at',
            'admin_scratch_xray', 'popit_preview_admin', 'popit_preview_public',
            'dice_preview_admin', 'dice_preview_public'
        )
        """
    )
    rows = dict(cur.fetchall())
    conn.close()
    return {
        "maintenance": rows.get("maintenance_mode", "0") == "1",
        "update": rows.get("update_mode", "0") == "1",
        "ui_public_version": rows.get("ui_public_version", "v2"),
        "ui_admin_version": rows.get("ui_admin_version", "v2"),
        "event_snowflakes_enabled": rows.get("event_snowflakes_enabled", "1") == "1",
        "avalanche_history_reset_at": int(rows.get("avalanche_history_reset_at", "0") or "0"),
        "admin_scratch_xray": rows.get("admin_scratch_xray", "0") == "1",
        "popit_preview_admin": rows.get("popit_preview_admin", "0") == "1",
        "popit_preview_public": rows.get("popit_preview_public", "0") == "1",
        "dice_preview_admin": rows.get("dice_preview_admin", "0") == "1",
        "dice_preview_public": rows.get("dice_preview_public", "0") == "1",
    }


def set_system_mode(mode: str, enabled: bool) -> dict:
    key_map = {"maintenance": "maintenance_mode", "update": "update_mode"}
    if mode not in key_map:
        raise ValueError("Invalid mode")
    conn = connect_db()
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
        (key_map[mode], "1" if enabled else "0"),
    )
    conn.commit()
    conn.close()
    return get_system_modes()


def set_popit_preview(scope: str, enabled: bool) -> dict:
    if scope not in ("admin", "public"):
        raise ValueError("Invalid preview scope")
    db_key = "popit_preview_admin" if scope == "admin" else "popit_preview_public"
    conn = connect_db()
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
        (db_key, "1" if enabled else "0"),
    )
    conn.commit()
    conn.close()
    return get_system_modes()


def set_dice_preview(scope: str, enabled: bool) -> dict:
    if scope not in ("admin", "public"):
        raise ValueError("Invalid preview scope")
    db_key = "dice_preview_admin" if scope == "admin" else "dice_preview_public"
    conn = connect_db()
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
        (db_key, "1" if enabled else "0"),
    )
    conn.commit()
    conn.close()
    return get_system_modes()


def is_dice_unlocked_for_user(uid: int, modes: dict | None = None) -> bool:
    m = modes or get_system_modes()
    return bool(m.get("dice_preview_public", False) or (int(uid) in ADMIN_IDS and m.get("dice_preview_admin", False)))


def is_preview_unlocked_for_user(uid: int, modes: dict | None = None) -> bool:
    m = modes or get_system_modes()
    now = int(time.time())
    # Автоматический релиз для игроков в полночь 1 января по Москве.
    if now >= POPIT_RELEASE_TS:
        return True
    if m.get("popit_preview_public", False):
        return True
    if int(uid) in ADMIN_IDS and m.get("popit_preview_admin", False):
        return True
    return False



def set_ui_version(scope: str, version: str) -> dict:
    if scope not in ("public", "admin") or version not in ("v1", "v2"):
        raise ValueError("Invalid ui version params")
    db_key = "ui_public_version" if scope == "public" else "ui_admin_version"
    conn = connect_db()
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)", (db_key, version))
    conn.commit()
    conn.close()
    return get_system_modes()


def resolve_user_ui_version(uid: int, modes: dict | None = None) -> str:
    m = modes or get_system_modes()
    if uid in ADMIN_IDS:
        return m.get("ui_admin_version", "v2")
    return m.get("ui_public_version", "v2")


def is_event_unlocked_for_user(uid: int, now_ts: int | None = None) -> bool:
    now = now_ts if now_ts is not None else int(time.time())
    # После дедлайна ивент закрыт для всех, включая администратора.
    if now >= EVENT_END_TS:
        return False
    if now >= EVENT_START_TS:
        return True
    if uid in ADMIN_IDS and resolve_user_ui_version(uid) == "v2":
        return True
    return False


def is_case_visible_for_user(cfg: dict, uid: int, now_ts: int) -> bool:
    if not cfg.get("is_winter_new"):
        return True

    starts_at = int(cfg.get("starts_at", 0) or 0)
    if starts_at > 0 and now_ts < starts_at:
        return False

    # Временные кейсы остаются доступны до общего окончания сезона:
    # 1 января 2027 года, 00:00 по Москве.
    ends_at = int(cfg.get("ends_at", 0) or 0)
    if not ends_at and cfg.get("availability") == "timed":
        ends_at = EVENT_END_TS
    if ends_at > 0 and now_ts >= ends_at:
        return False

    return True


def _parse_badges_raw(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        arr = json.loads(raw)
        if isinstance(arr, list):
            return [str(x) for x in arr if x]
    except Exception:
        pass
    return []


def get_user_badges(user_id: int) -> list[str]:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute("SELECT COALESCE(badges_json, '[]') FROM users WHERE user_id = ?", (int(user_id),))
    row = cur.fetchone()
    conn.close()
    return _parse_badges_raw(row[0] if row else "[]")


def award_user_badge(
    user_id: int,
    badge_id: str = EASTER_2021_BADGE_ID,
    deadline_ts: int = EASTER_2021_DEADLINE_TS,
) -> tuple[str, list[str]]:
    now = int(time.time())
    conn = connect_db()
    cur = conn.cursor()
    cur.execute("SELECT COALESCE(badges_json, '[]') FROM users WHERE user_id = ?", (int(user_id),))
    row = cur.fetchone()
    badges = _parse_badges_raw(row[0] if row else "[]")

    if badge_id in badges:
        conn.close()
        return "already", badges

    if deadline_ts > 0 and now >= deadline_ts:
        conn.close()
        return "expired", badges

    badges.append(badge_id)
    cur.execute(
        "UPDATE users SET badges_json = ? WHERE user_id = ?",
        (json.dumps(badges, ensure_ascii=False), int(user_id)),
    )
    conn.commit()
    conn.close()
    return "granted", badges


def revoke_user_badge(user_id: int, badge_id: str = EASTER_2021_BADGE_ID) -> list[str]:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute("SELECT COALESCE(badges_json, '[]') FROM users WHERE user_id = ?", (int(user_id),))
    row = cur.fetchone()
    badges = [b for b in _parse_badges_raw(row[0] if row else "[]") if b != badge_id]
    cur.execute(
        "UPDATE users SET badges_json = ? WHERE user_id = ?",
        (json.dumps(badges, ensure_ascii=False), int(user_id)),
    )
    conn.commit()
    conn.close()
    return badges


def ensure_user(user_id: int, username: str, first_name: str) -> None:
    clean_uname = (username or "").lstrip("@").strip()
    conn = connect_db()
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if not row:
        cur.execute(
            """
            INSERT INTO users (
                user_id, username, first_name, last_free_spin, reminded_24h,
                stars_balance, wager_left, total_spins, sub_cached, sub_checked_at,
                event_points, event_claimed_stage, badges_json
            )
            VALUES (?, ?, ?, 0, 1, 0, 0, 0, 0, 0, 0, 0, '[]')
            """,
            (user_id, clean_uname, first_name),
        )
    else:
        cur.execute(
            "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
            (clean_uname, first_name, user_id),
        )
    conn.commit()
    conn.close()


def get_all_user_ids() -> list[int]:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users")
    rows = [int(r[0]) for r in cur.fetchall()]
    conn.close()
    return rows


def verify_init_data(init_data: str) -> dict | None:
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None

    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        return None

    try:
        auth_date = int(parsed.get("auth_date", "0") or "0")
    except (TypeError, ValueError):
        return None

    now = int(time.time())
    # Не принимаем подпись с датой из будущего (допуск 60 секунд на рассинхронизацию часов).
    if auth_date > now + 60 or now - auth_date > 86400 * 3:
        return None

    user_raw = parsed.get("user")
    if not user_raw:
        return None
    try:
        return json.loads(user_raw)
    except Exception:
        return None


def check_admin(body: dict) -> int | None:
    tg_user = verify_init_data(body.get("initData", ""))
    if not tg_user:
        return None
    uid = int(tg_user["id"])
    return uid if uid in ADMIN_IDS else None


def mark_request_done(req_id: str) -> tuple[bool, bool, tuple | None]:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, cost_stars, payout_stars, breakdown, username, status FROM withdraw_requests WHERE id = ?",
        (req_id,),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return False, False, None
    uid, cost_s, pay_s, bdown, uname, st = int(row[0]), int(row[1]), int(row[2]), row[3], row[4], row[5]
    already_done = st == "done"
    if not already_done:
        cur.execute("UPDATE withdraw_requests SET status = 'done' WHERE id = ?", (req_id,))
        conn.commit()
    conn.close()
    return True, not already_done, (uid, cost_s, pay_s, bdown, uname)


# ======================== ИДЕИ ИГРОКОВ ========================
def _row_to_idea_dict(r: tuple) -> dict:
    return {
        "id": int(r[0]),
        "user_id": int(r[1]),
        "username": r[2] or "",
        "theme": r[3] or "",
        "description": r[4] or "",
        "implementation_logic": r[5] or "",
        "status": r[6] or "pending",
        "stars_reward": int(r[7] or 0),
        "eta_updates": r[8] or "",
        "reject_reason": r[9] or "",
        "created_at": int(r[10] or 0),
        "reviewed_at": int(r[11] or 0),
        "hidden_admin": int(r[12] or 0) if len(r) > 12 else 0,
        "hidden_user": int(r[13] or 0) if len(r) > 13 else 0,
    }


def normalize_idea_eta(raw_eta: str | None) -> str:
    val = str(raw_eta or "").strip().replace("-", "–")[:32]
    if not val:
        return "в след. обнове"
    low = val.lower()
    if low in ("next", "след", "в след", "в след. обнове", "следующее", "в следующем обновлении"):
        return "в след. обнове"
    return val


def get_user_idea_cooldown(user_id: int, now_ts: int | None = None) -> dict:
    if int(user_id) in ADMIN_IDS:
        return {"can_submit": True, "next_allowed_at": 0, "cooldown_reason": ""}

    now = now_ts if now_ts is not None else int(time.time())
    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT status, created_at, reviewed_at
        FROM user_ideas
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (user_id,),
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        return {"can_submit": True, "next_allowed_at": 0, "cooldown_reason": ""}

    last_status = str(row[0] or "pending")
    created_at = int(row[1] or 0)
    reviewed_at = int(row[2] or 0)

    if last_status == "rejected":
        base_ts = reviewed_at if reviewed_at > 0 else created_at
        next_at = base_ts + IDEA_COOLDOWN_REJECTED_SEC
        if now < next_at:
            return {
                "can_submit": False,
                "next_allowed_at": next_at,
                "cooldown_reason": "rejected_24h",
            }
    else:
        next_at = created_at + IDEA_COOLDOWN_NORMAL_SEC
        if now < next_at:
            return {
                "can_submit": False,
                "next_allowed_at": next_at,
                "cooldown_reason": "normal_30m",
            }

    return {"can_submit": True, "next_allowed_at": 0, "cooldown_reason": ""}


def create_user_idea(
    user_id: int,
    username: str,
    theme: str,
    description: str,
    implementation_logic: str,
) -> dict:
    now = int(time.time())
    clean_uname = (username or "").lstrip("@").strip()
    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO user_ideas (
            user_id, username, theme, description, implementation_logic,
            status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
            hidden_admin, hidden_user
        )
        VALUES (?, ?, ?, ?, ?, 'pending', 0, '', '', ?, 0, 0, 0)
        """,
        (user_id, clean_uname, theme, description, implementation_logic, now),
    )
    idea_id = int(cur.lastrowid)
    cur.execute(
        """
        SELECT id, user_id, username, theme, description, implementation_logic,
               status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
               hidden_admin, hidden_user
        FROM user_ideas WHERE id = ?
        """,
        (idea_id,),
    )
    idea = _row_to_idea_dict(cur.fetchone())
    conn.commit()
    conn.close()
    return idea


def get_user_ideas(user_id: int, limit: int = 30) -> list[dict]:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, user_id, username, theme, description, implementation_logic,
               status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
               hidden_admin, hidden_user
        FROM user_ideas
        WHERE user_id = ? AND COALESCE(hidden_user, 0) = 0
        ORDER BY id DESC
        LIMIT ?
        """,
        (user_id, limit),
    )
    rows = [_row_to_idea_dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def get_idea_by_id(idea_id: int) -> dict | None:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, user_id, username, theme, description, implementation_logic,
               status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
               hidden_admin, hidden_user
        FROM user_ideas
        WHERE id = ?
        """,
        (idea_id,),
    )
    row = cur.fetchone()
    conn.close()
    return _row_to_idea_dict(row) if row else None


def get_admin_ideas(status_filter: str = "all", limit: int = 100) -> list[dict]:
    conn = connect_db()
    cur = conn.cursor()
    if status_filter in ("pending", "accepted", "rejected"):
        cur.execute(
            """
            SELECT id, user_id, username, theme, description, implementation_logic,
                   status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
                   hidden_admin, hidden_user
            FROM user_ideas
            WHERE status = ? AND COALESCE(hidden_admin, 0) = 0
            ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC
            LIMIT ?
            """,
            (status_filter, limit),
        )
    else:
        cur.execute(
            """
            SELECT id, user_id, username, theme, description, implementation_logic,
                   status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
                   hidden_admin, hidden_user
            FROM user_ideas
            WHERE COALESCE(hidden_admin, 0) = 0
            ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC
            LIMIT ?
            """,
            (limit,),
        )
    rows = [_row_to_idea_dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def review_user_idea(
    idea_id: int,
    decision: str,
    stars_reward: int = 0,
    eta_updates: str = "в след. обнове",
    reject_reason: str = "",
) -> tuple[bool, str, dict | None]:
    if decision not in ("accepted", "rejected"):
        return False, "Неверное решение", None

    now = int(time.time())
    stars_val = max(0, min(10000, int(stars_reward or 0)))
    eta_val = normalize_idea_eta(eta_updates) if decision == "accepted" else ""
    reason_val = (reject_reason or "").strip()[:400] if decision == "rejected" else ""

    conn = connect_db()
    conn.isolation_level = None
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")

    try:
        cur.execute(
            """
            SELECT id, user_id, username, theme, description, implementation_logic,
                   status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
                   hidden_admin, hidden_user
            FROM user_ideas WHERE id = ?
            """,
            (idea_id,),
        )
        row = cur.fetchone()
        if not row:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return False, "Идея не найдена", None

        cur_status = str(row[6] or "pending")
        if cur_status != "pending":
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return False, "Эта идея уже рассмотрена", _row_to_idea_dict(row)

        target_uid = int(row[1])
        reward_to_grant = stars_val if decision == "accepted" else 0

        cur.execute(
            """
            UPDATE user_ideas
            SET status = ?,
                stars_reward = ?,
                eta_updates = ?,
                reject_reason = ?,
                reviewed_at = ?
            WHERE id = ?
            """,
            (decision, reward_to_grant, eta_val, reason_val, now, idea_id),
        )

        if reward_to_grant > 0:
            cur.execute(
                """
                UPDATE users
                SET stars_balance = stars_balance + ?,
                    wager_left = wager_left + ?
                WHERE user_id = ?
                """,
                (reward_to_grant, reward_to_grant, target_uid),
            )

        cur.execute(
            """
            SELECT id, user_id, username, theme, description, implementation_logic,
                   status, stars_reward, eta_updates, reject_reason, created_at, reviewed_at,
                   hidden_admin, hidden_user
            FROM user_ideas WHERE id = ?
            """,
            (idea_id,),
        )
        updated_idea = _row_to_idea_dict(cur.fetchone())
        if conn.in_transaction:
            cur.execute("COMMIT")
    except Exception as e:
        if conn.in_transaction:
            cur.execute("ROLLBACK")
        conn.close()
        return False, f"Ошибка БД: {e}", None

    conn.close()
    return True, "OK", updated_idea


def delete_or_hide_user_idea(idea_id: int, scope: str) -> tuple[bool, str]:
    if scope not in ("admin", "user", "both"):
        return False, "Неверный режим удаления"

    conn = connect_db()
    cur = conn.cursor()
    cur.execute("SELECT hidden_admin, hidden_user FROM user_ideas WHERE id = ?", (idea_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return False, "Идея не найдена"

    if scope == "both":
        cur.execute("DELETE FROM user_ideas WHERE id = ?", (idea_id,))
        conn.commit()
        conn.close()
        return True, "Идея удалена из базы у обоих"

    if scope == "admin":
        if int(row[1] or 0) == 1:
            cur.execute("DELETE FROM user_ideas WHERE id = ?", (idea_id,))
        else:
            cur.execute("UPDATE user_ideas SET hidden_admin = 1 WHERE id = ?", (idea_id,))
        conn.commit()
        conn.close()
        return True, "Идея скрыта из админки"

    if int(row[0] or 0) == 1:
        cur.execute("DELETE FROM user_ideas WHERE id = ?", (idea_id,))
    else:
        cur.execute("UPDATE user_ideas SET hidden_user = 1 WHERE id = ?", (idea_id,))
    conn.commit()
    conn.close()
    return True, "Идея удалена из списка игрока"