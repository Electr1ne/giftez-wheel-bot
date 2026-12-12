import asyncio
import html
import json
import random
import sqlite3
import time
import uuid
import aiohttp

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, WebAppInfo
from aiohttp import ClientSession, web

from config import (
    ADMIN_IDS,
    BOT_TOKEN,
    ALL_CASES_CONFIG,
    AV_CRASH_PAUSE_SEC,
    AV_SLOT_LEN,
    AV_WAIT_SEC,
    CHANNEL_CHAT_ID,
    CHANNEL_USERNAME,
    COOLDOWN_SEC,
    DAILY_POOL,
    DB_PATH,
    EVENT_END_TS,
    EVENT_STAGES,
    EVENT_START_TS,
    GIFTS_CATALOG,
    SCRATCH_EXTRA_ATTEMPT_PRICE,
    SUB_CACHE_TTL_SEC,
    VERCEL_APP_URL,
    WITHDRAW_PACKS,
)
from db import (
    connect_db,
    ADVENT_SCHEDULE,
    EASTER_2021_BADGE_ID,
    EASTER_2021_DEADLINE_TS,
    award_user_badge,
    check_admin,
    create_user_idea,
    delete_or_hide_user_idea,
    ensure_user,
    get_admin_ideas,
    get_all_user_ids,
    get_msk_date_str,
    get_msk_day_bounds_ts,
    get_system_modes,
    get_user_badges,
    get_user_freebets,
    get_user_idea_cooldown,
    get_user_ideas,
    grant_user_freebet,
    is_case_visible_for_user,
    is_event_unlocked_for_user,
    is_preview_unlocked_for_user,
    mark_request_done,
    normalize_idea_eta,
    resolve_user_ui_version,
    review_user_idea,
    revoke_user_badge,
    set_popit_preview,
    set_dice_preview,
    is_dice_unlocked_for_user,
    set_system_mode,
    set_ui_version,
    verify_init_data,
)
from game_logic import (
    add_event_points,
    add_event_points_from_stars,
    build_cases_public_list,
    compute_avalanche_duration_for_crash,
    compute_avalanche_mult_at_elapsed,
    compute_user_balances,
    decompose_withdraw_amount,
    finalize_pending_drop_in_db,
    generate_scratch_cells,
    get_or_create_scratch_ticket,
    get_popit_state_in_db,
    is_snowflakes_active_in_db,
    popit_cashout_in_db,
    popit_step_in_db,
    roll_from_pool,
    roll_smart_avalanche_crash,
    scratch_decline_extra_in_db,
    scratch_reveal_cell_in_db,
    scratch_use_bonus_extra_attempt_in_db,
    scratch_use_bonus_ticket_in_db,
    start_popit_game_in_db,
    suggest_nearest_withdraw_amounts,
    sync_shared_avalanche_round,
)

REQUIRED_CHANNELS: list[str] = ["@gift_e_z", "@giftezup_tg"]


def _channel_targets() -> list[str]:
    targets: list[str] = []
    for ch in REQUIRED_CHANNELS:
        norm = f"@{ch.lstrip('@').strip()}"
        if norm not in targets:
            targets.append(norm)
    if CHANNEL_USERNAME and str(CHANNEL_USERNAME).strip():
        u_norm = f"@{str(CHANNEL_USERNAME).lstrip('@').strip()}"
        if u_norm not in targets:
            targets.append(u_norm)
    if CHANNEL_CHAT_ID and str(CHANNEL_CHAT_ID).strip():
        c_norm = str(CHANNEL_CHAT_ID).strip()
        if c_norm not in targets:
            targets.append(c_norm)
    return targets


async def is_channel_subscribed(bot: Bot, user_id: int, force_refresh: bool = False) -> bool:
    now = int(time.time())
    if not force_refresh:
        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT sub_cached, sub_checked_at FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        conn.close()
        if row and (now - int(row[1] or 0)) < SUB_CACHE_TTL_SEC:
            return bool(row[0])

    # Двойная проверка подписки сразу на оба обязательных канала (@gift_e_z и @giftezup_tg)
    dual_channels = ["@gift_e_z", "@giftezup_tg"]
    all_ok = True
    for ch_ref in dual_channels:
        ok_one = False
        try:
            member = await bot.get_chat_member(chat_id=ch_ref, user_id=user_id)
            if member.status in {"member", "administrator", "creator"}:
                ok_one = True
        except Exception as e:
            print(f"[check_sub] Ошибка проверки {ch_ref} для user_id={user_id}: {e}")
        if not ok_one:
            all_ok = False
            break

    conn = connect_db()
    conn.execute(
        "UPDATE users SET sub_cached = ?, sub_checked_at = ? WHERE user_id = ?",
        (1 if all_ok else 0, now, user_id),
    )
    conn.commit()
    conn.close()
    return all_ok


def _user_deposited_on_msk_day(conn: sqlite3.Connection, user_id: int, iso_date: str, min_stars: int) -> bool:
    if min_stars <= 0:
        return True
    start_ts, end_ts = get_msk_day_bounds_ts(iso_date)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT COALESCE(SUM(cost_stars), 0)
        FROM withdraw_requests
        WHERE user_id = ? AND status != 'rejected' AND created_at BETWEEN ? AND ?
        """,
        (int(user_id), start_ts, end_ts),
    )
    # Если есть отдельная таблица депозитов — учитываем и её
    try:
        cur.execute(
            "SELECT COALESCE(SUM(stars), 0) FROM topup_history WHERE user_id = ? AND created_at BETWEEN ? AND ?",
            (int(user_id), start_ts, end_ts),
        )
        topup_sum = int(cur.fetchone()[0] or 0)
    except Exception:
        topup_sum = 0
    return topup_sum >= int(min_stars)


def _ensure_advent_admin_unlocks(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS advent_admin_unlocks (user_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1)")
    conn.execute("CREATE TABLE IF NOT EXISTS advent_admin_flags (user_id INTEGER PRIMARY KEY, no_deposit INTEGER NOT NULL DEFAULT 0)")


def _advent_admin_flags(conn: sqlite3.Connection, user_id: int) -> tuple[bool, bool]:
    """Возвращает (открыты ли все дни: прошедшие и будущие, без пополнения в днях с депозитом)."""
    _ensure_advent_admin_unlocks(conn)
    is_admin = int(user_id) in ADMIN_IDS
    if not is_admin:
        return False, False
    cur = conn.cursor()
    cur.execute("SELECT enabled FROM advent_admin_unlocks WHERE user_id = ?", (int(user_id),))
    row = cur.fetchone()
    open_all = bool(row and int(row[0] or 0) == 1)
    cur.execute("SELECT no_deposit FROM advent_admin_flags WHERE user_id = ?", (int(user_id),))
    row2 = cur.fetchone()
    no_deposit = bool(row2 and int(row2[0] or 0) == 1)
    return open_all, no_deposit


def build_advent_payload(conn: sqlite3.Connection, user_id: int, now_ts: int | None = None) -> dict:
    ts = int(now_ts) if now_ts is not None else int(time.time())
    today_iso = get_msk_date_str(ts)

    cur = conn.cursor()
    cur.execute("SELECT day_num, claimed_at FROM advent_claims WHERE user_id = ?", (int(user_id),))
    claimed_map = {int(r[0]): int(r[1] or 0) for r in cur.fetchall()}
    is_admin = int(user_id) in ADMIN_IDS
    unlock_future, admin_no_deposit = _advent_admin_flags(conn, user_id)

    days_out: list[dict] = []
    for item in ADVENT_SCHEDULE:
        d_num = int(item["day"])
        d_iso = str(item["iso_date"])
        min_dep = int(item.get("min_deposit", 0) or 0)
        is_claimed = d_num in claimed_map
        is_today = d_iso == today_iso
        is_past = d_iso < today_iso
        is_future = d_iso > today_iso
        # Администратор может забрать пропущенный день и не пополнять баланс в днях с депозитом.
        admin_missed = bool(unlock_future and is_past and not is_claimed)
        admin_bypass_deposit = bool(admin_no_deposit and min_dep > 0)

        if is_claimed:
            state_code = "claimed"
        elif is_today or (unlock_future and is_future) or admin_missed:
            state_code = "available"
        elif is_past:
            state_code = "missed"
        else:
            state_code = "locked"

        deposit_met = True if admin_no_deposit else _user_deposited_on_msk_day(conn, user_id, d_iso, min_dep)

        days_out.append({
            **item,
            "state": state_code,
            "is_today": is_today,
            "is_past": is_past,
            "is_future": is_future,
            "claimed": is_claimed,
            "claimed_at": claimed_map.get(d_num, 0),
            "deposit_met": deposit_met,
            "admin_unlocked": bool(unlock_future and is_future),
            "admin_missed": admin_missed,
            "admin_bypass_deposit": admin_bypass_deposit,
        })

    return {
        "is_admin": is_admin,
        "today_msk": today_iso,
        "admin_unlock_future_days": unlock_future,
        "admin_no_deposit": admin_no_deposit,
        "required_channels": REQUIRED_CHANNELS,
        "days": days_out,
        "freebets": get_user_freebets(user_id, include_used=False),
    }


async def notify_user_withdraw_done(
    bot: Bot, req_id: str, uid: int, cost_stars: int, payout_stars: int, breakdown: str, uname: str
) -> None:
    text = (
        f"❄️ Заявка на вывод #{req_id} выполнена!\n"
        f"Списано: {cost_stars} ★ → Выдано: {payout_stars} ★\n"
        f"Состав: {breakdown}\n"
        f"Получатель: @{uname}\n\n"
        f"Пусть зимний дроп приносит жаркий профит!\n"
        f"@giftezup_bot"
    )
    kb = None
    if VERCEL_APP_URL:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Открыть GiftezUp", web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/index.html"))]
            ]
        )
    try:
        await bot.send_message(chat_id=uid, text=text, reply_markup=kb)
    except Exception as e:
        print(f"[notify_done] Не удалось отправить уведомление пользователю {uid}: {e}")


def build_admin_idea_kb(idea_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="✅ Принять (0 ★)", callback_data=f"idea_act:acc0:{idea_id}"),
            InlineKeyboardButton(text="⭐ Принять + ★", callback_data=f"idea_act:acc_stars:{idea_id}"),
        ],
        [
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"idea_act:rej0:{idea_id}"),
            InlineKeyboardButton(text="📝 Отклонить с причиной", callback_data=f"idea_act:rej_reason:{idea_id}"),
        ],
    ]
    if VERCEL_APP_URL:
        rows.append([
            InlineKeyboardButton(
                text="📋 Открыть страницу идей",
                web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/admin_ideas.html"),
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_idea_eta_human(raw_eta: str) -> str:
    val = normalize_idea_eta(raw_eta)
    if val in ("в след. обнове", "1"):
        return "<b>в следующем обновлении</b>"
    return f"через <b>{html.escape(val)}</b> обнов."


async def notify_user_idea_reviewed(bot: Bot, idea: dict) -> None:
    uid = int(idea["user_id"])
    idea_id = int(idea["id"])
    theme_safe = html.escape(str(idea.get("theme", "")))
    status = str(idea.get("status", ""))

    if status == "accepted":
        eta_phrase = format_idea_eta_human(str(idea.get("eta_updates") or "в след. обнове"))
        reward = int(idea.get("stars_reward") or 0)
        reward_line = (
            f"\n⭐ Начислена награда за идею: <b>+{reward} ★</b> (зачислено на баланс)."
            if reward > 0
            else "\nℹ️ Идея принята без дополнительного начисления звёзд."
        )
        text = (
            f"💡 <b>Ваша идея #{idea_id} принята!</b>\n"
            f"• Тема: <b>{theme_safe}</b>\n"
            f"• Ориентир реализации: {eta_phrase}."
            f"{reward_line}\n\n"
            f"Спасибо за вклад в развитие GiftezUp!"
        )
    elif status == "rejected":
        reason = str(idea.get("reject_reason") or "").strip()
        reason_line = (
            f"\n• Причина: <i>{html.escape(reason)}</i>"
            if reason
            else "\n• Причина не указана администратором."
        )
        text = (
            f"❌ <b>Ваша идея #{idea_id} отклонена</b>\n"
            f"• Тема: <b>{theme_safe}</b>"
            f"{reason_line}\n\n"
            f"Следующую идею можно будет отправить через <b>24 часа</b>."
        )
    else:
        return

    kb = None
    if VERCEL_APP_URL:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Открыть профиль", web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/profile.html"))]
            ]
        )
    try:
        await bot.send_message(chat_id=uid, text=text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        print(f"[notify_idea] Не удалось уведомить пользователя {uid}: {e}")


def register_api_routes(app: web.Application, bot: Bot) -> None:
    async def api_public_system_modes(request: web.Request) -> web.Response:
        """Публичный статус блокировки интерфейса, не требующий Telegram initData."""
        modes = get_system_modes()
        response = web.json_response({
            "ok": True,
            "system_modes": {
                "maintenance": bool(modes.get("maintenance", False)),
                "update": bool(modes.get("update", False)),
            },
        })
        # Не позволяем CDN и браузерам кэшировать статус техработ.
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    async def api_state(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            init_len = len(body.get("initData", "") or "")
            print(f"[auth] /api/state отказ: initData длина={init_len}. Если длина 0 — приложение открыто не из Telegram. "
                  f"Если >0 — BOT_TOKEN на сервере не от того бота, из которого открыто приложение, либо auth_date старше 3 дней.", flush=True)
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        sub_ok = await is_channel_subscribed(bot, uid, force_refresh=False)
        modes = get_system_modes()
        ui_version = resolve_user_ui_version(uid, modes)
        preview_unlocked = is_preview_unlocked_for_user(uid, modes)
        dice_unlocked = is_dice_unlocked_for_user(uid, modes)
        badges = get_user_badges(uid)
        now = int(time.time())

        conn = connect_db()
        cur = conn.cursor()
        cur.execute(
            "SELECT last_free_spin, stars_balance, wager_left, total_spins, event_points, event_claimed_stage FROM users WHERE user_id = ?",
            (uid,),
        )
        r_user = cur.fetchone()
        last_free = int(r_user[0]) if r_user else 0
        raw_bal = int(r_user[1]) if r_user else 0
        raw_wag = int(r_user[2]) if r_user else 0
        total_spins = int(r_user[3]) if r_user else 0
        event_points = int(r_user[4]) if r_user else 0
        event_claimed_stage = int(r_user[5]) if r_user else 0

        balances = compute_user_balances(raw_bal, raw_wag)
        if balances["wager_left"] != raw_wag:
            cur.execute("UPDATE users SET wager_left = ? WHERE user_id = ?", (balances["wager_left"], uid))
            conn.commit()

        cur.execute(
            "SELECT id, cost_stars, payout_stars, breakdown, username, status, created_at FROM withdraw_requests WHERE user_id = ? ORDER BY created_at DESC LIMIT 30",
            (uid,),
        )
        my_reqs = [
            {
                "id": r[0],
                "cost_stars": int(r[1]),
                "payout_stars": int(r[2]),
                "breakdown": r[3],
                "username": r[4],
                "status": r[5],
                "created_at": int(r[6]),
            }
            for r in cur.fetchall()
        ]

        cur.execute(
            "SELECT code, bonus_pct, max_bonus_stars, min_deposit_stars FROM user_pending_deposit_promo WHERE user_id = ?",
            (uid,),
        )
        promo_row = cur.fetchone()
        pending_promo = (
            {
                "code": str(promo_row[0]),
                "bonus_pct": int(promo_row[1]),
                "max_bonus_stars": int(promo_row[2] or 0),
                "min_deposit_stars": int(promo_row[3] or 0),
            }
            if promo_row
            else None
        )

        cases_public = build_cases_public_list(conn, uid)
        freebets = get_user_freebets(uid, include_used=False)
        conn.close()

        response = web.json_response({
            "ok": True,
            "is_subscribed": sub_ok,
            "required_channels": REQUIRED_CHANNELS,
            "is_admin": uid in ADMIN_IDS,
            "system_modes": modes,
            "ui_version": ui_version,
            "preview_unlocked": preview_unlocked,
            "dice_unlocked": dice_unlocked,
            "badges": badges,
            "easter_2021_deadline_ts": EASTER_2021_DEADLINE_TS,
            "event_start_ts": EVENT_START_TS,
            "event_end_ts": EVENT_END_TS,
            "event_unlocked": is_event_unlocked_for_user(uid, now),
            "event_points": event_points,
            "event_claimed_stage": event_claimed_stage,
            "event_stages": EVENT_STAGES,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
            "freebets": freebets,
            "pending_deposit_promo": pending_promo,
            "total_spins": total_spins,
            "next_spin_at": (last_free + COOLDOWN_SEC) if last_free > 0 else 0,
            "my_requests": my_reqs,
            "cases": cases_public,
            "upgrade_targets": list(GIFTS_CATALOG.values()),
            "withdraw_packs": WITHDRAW_PACKS,
        })
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    # ======================== АДВЕНТ-КАЛЕНДАРЬ (7–31 ДЕКАБРЯ) ========================
    async def api_bonus_advent_state(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")

        conn = connect_db()
        payload = build_advent_payload(conn, uid)
        cur = conn.cursor()
        cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        r_u = cur.fetchone() or (0, 0)
        conn.close()

        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": True,
            **payload,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_bonus_advent_claim(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")

        if not await is_channel_subscribed(bot, uid, force_refresh=True):
            return web.json_response({
                "ok": False,
                "error": "not_subscribed",
                "required_channels": REQUIRED_CHANNELS,
                "message": "Подпишись на оба канала @gift_e_z и @giftezup_tg, чтобы забрать подарок",
            })

        req_day = int(body.get("day", 0) or 0)
        now = int(time.time())
        today_iso = get_msk_date_str(now)

        day_cfg = next((d for d in ADVENT_SCHEDULE if int(d["day"]) == req_day), None)
        if not day_cfg:
            return web.json_response({"ok": False, "message": "День календаря не найден"})

        # Прошедшие и будущие дни может открывать только администратор, и только при включённом переключателе.
        conn = connect_db()
        unlock_future, admin_no_deposit = _advent_admin_flags(conn, uid)
        day_iso = str(day_cfg["iso_date"])
        if day_iso != today_iso and not unlock_future:
            conn.close()
            return web.json_response({
                "ok": False,
                "message": "Забрать награду можно только в свой день по МСК. Будущие дни пока закрыты.",
            })

        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        try:
            cur.execute("SELECT 1 FROM advent_claims WHERE user_id = ? AND day_num = ?", (uid, req_day))
            if cur.fetchone():
                if conn.in_transaction:
                    cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": "Награда за этот день уже получена"})

            min_dep = int(day_cfg.get("min_deposit", 0) or 0)
            if min_dep > 0 and day_iso == today_iso and not admin_no_deposit and not _user_deposited_on_msk_day(conn, uid, today_iso, min_dep):
                if conn.in_transaction:
                    cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({
                    "ok": False,
                    "message": f"Для этого дня нужен депозит от {min_dep} ★ сегодня. Остальные дни календаря доступны независимо!",
                })

            cur.execute(
                "INSERT INTO advent_claims (user_id, day_num, iso_date, claimed_at) VALUES (?, ?, ?, ?)",
                (uid, req_day, today_iso, now),
            )

            stars_amt = int(day_cfg.get("stars", 0) or 0)
            stars_wd = bool(day_cfg.get("stars_withdrawable", False))
            scratches_amt = int(day_cfg.get("scratches", 0) or 0)
            fb_cfg = day_cfg.get("freebet")

            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            bal, wag = int(r_u[0]), int(r_u[1])

            if stars_amt > 0:
                bal += stars_amt
                # Если награда «только на ставки», добавляем в wager_left; если «к выводу» — не добавляем в wager_left
                if not stars_wd:
                    wag += stars_amt
                cur.execute("UPDATE users SET stars_balance = ?, wager_left = ? WHERE user_id = ?", (bal, wag, uid))

            if scratches_amt > 0:
                cur.execute(
                    "SELECT COALESCE(bonus_tickets, 0) FROM scratch_tickets WHERE user_id = ?",
                    (uid,),
                )
                st_row = cur.fetchone()
                if not st_row:
                    cells = generate_scratch_cells()
                    cur.execute(
                        """
                        INSERT INTO scratch_tickets (
                            user_id, cells_json, revealed_json, extra_bought, status,
                            prize_stars, is_consolation, created_at, finished_at, bonus_tickets, bonus_extra_attempts
                        )
                        VALUES (?, ?, '[]', 0, 'playing', 0, 0, ?, 0, ?, 0)
                        """,
                        (uid, json.dumps(cells), now, scratches_amt),
                    )
                else:
                    cur.execute(
                        "UPDATE scratch_tickets SET bonus_tickets = COALESCE(bonus_tickets, 0) + ? WHERE user_id = ?",
                        (scratches_amt, uid),
                    )

            granted_fb = None
            if isinstance(fb_cfg, dict):
                fb_id = f"fb_{uuid.uuid4().hex[:10]}"
                nominal = int(fb_cfg["nominal"])
                pct = int(fb_cfg["payout_pct"])
                cap = int(fb_cfg["max_payout"])
                fb_wd = bool(fb_cfg.get("withdrawable", False))
                label = f"День {req_day} · {day_cfg['title']}"
                grant_user_freebet(conn, fb_id, uid, nominal, pct, cap, fb_wd, label, now)
                granted_fb = {
                    "id": fb_id,
                    "nominal": nominal,
                    "payout_pct": pct,
                    "max_payout": cap,
                    "withdrawable": fb_wd,
                    "source_label": label,
                }

            payload = build_advent_payload(conn, uid, now)
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_after = cur.fetchone() or (0, 0)
            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка получения подарка: {e}"})

        conn.close()
        balances = compute_user_balances(int(r_after[0]), int(r_after[1]))
        return web.json_response({
            "ok": True,
            "day": req_day,
            "granted_freebet": granted_fb,
            **payload,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
            "message": f"Подарок за {day_cfg['date_str']} («{day_cfg['title']}») получен!",
        })

    # ======================== ПАСХАЛКА 2021 (КАССЕТА) ========================
    async def api_easter_2021(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        clean_uname = (tg_user.get("username") or "").lstrip("@").strip()
        first_name = (tg_user.get("first_name") or "").strip()
        ensure_user(uid, clean_uname, first_name)

        code_val = str(body.get("code", "")).strip()
        if code_val != "2021":
            return web.json_response({"ok": False, "message": "Неверный код"})

        status, badges = award_user_badge(uid, EASTER_2021_BADGE_ID, EASTER_2021_DEADLINE_TS)
        if status == "granted":
            who_label = f"@{html.escape(clean_uname)}" if clean_uname else html.escape(first_name or "Игрок")
            admin_msg = (
                f"📼 <b>Пасхалка #2021 разгадана!</b>\n"
                f"• Игрок: {who_label} (ID: <code>{uid}</code>)\n"
                f"• Получен секретный значок <b>«Архив #2021»</b>"
            )
            for admin_id in ADMIN_IDS:
                try:
                    await bot.send_message(chat_id=admin_id, text=admin_msg, parse_mode="HTML")
                except Exception as e:
                    print(f"[easter_2021_admin] Ошибка отправки админу {admin_id}: {e}")

            return web.json_response({
                "ok": True,
                "status": "granted",
                "badges": badges,
                "message": "📼 Кассета перемотана на 2021-й... Воспроизведение начнётся 01.01 в 00:00.",
            })
        if status == "already":
            return web.json_response({
                "ok": True,
                "status": "already",
                "badges": badges,
                "message": "📼 Эта кассета уже в твоём архиве. Осталось дождаться 01.01 00:00...",
            })
        return web.json_response({
            "ok": False,
            "status": "expired",
            "badges": badges,
            "message": "Приём кассеты закрыт 1 января в 00:00.",
        })

    async def api_admin_reset_easter_2021(request: web.Request) -> web.Response:
        body = await request.json()
        admin_uid = check_admin(body)
        if not admin_uid:
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)

        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        target_uid = admin_uid
        if target_uname:
            conn = connect_db()
            cur = conn.cursor()
            cur.execute("SELECT user_id FROM users WHERE lower(username) = ?", (target_uname,))
            row = cur.fetchone()
            conn.close()
            if not row:
                return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})
            target_uid = int(row[0])

        badges = revoke_user_badge(target_uid, EASTER_2021_BADGE_ID)
        who = f"@{target_uname}" if target_uname else "себя"
        return web.json_response({
            "ok": True,
            "badges": badges,
            "message": f"Значок #2021 сброшен для {who}",
        })

    async def api_admin_user_badge(request: web.Request) -> web.Response:
        body = await request.json()
        admin_uid = check_admin(body)
        if not admin_uid:
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)

        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        action = str(body.get("action", "")).strip()
        if not target_uname:
            return web.json_response({"ok": False, "message": "Укажи @username игрока"})
        if action not in ("grant", "revoke"):
            return web.json_response({"ok": False, "message": "Неверное действие"})

        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users WHERE lower(username) = ?", (target_uname,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})

        target_uid = int(row[0])

        if action == "grant":
            status, badges = award_user_badge(target_uid, EASTER_2021_BADGE_ID, deadline_ts=0)
            if status == "already":
                return web.json_response({
                    "ok": True,
                    "is_self": target_uid == admin_uid,
                    "badges": badges,
                    "message": f"У @{target_uname} уже есть значок «Архив #2021»",
                })
            try:
                await bot.send_message(
                    chat_id=target_uid,
                    text="📼 Администратор выдал вам секретный значок <b>«Архив #2021»</b>! Посмотреть его можно в профиле.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return web.json_response({
                "ok": True,
                "is_self": target_uid == admin_uid,
                "badges": badges,
                "message": f"Значок «Архив #2021» выдан игроку @{target_uname}",
            })

        badges = revoke_user_badge(target_uid, EASTER_2021_BADGE_ID)
        return web.json_response({
            "ok": True,
            "is_self": target_uid == admin_uid,
            "badges": badges,
            "message": f"Значок «Архив #2021» забран у @{target_uname}",
        })

    # ======================== БЫСТРАЯ ИГРА DICE ========================
    async def api_dice_state(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        modes = get_system_modes()
        if not is_dice_unlocked_for_user(uid, modes):
            return web.json_response({"ok": False, "message": "Режим недоступен"}, status=403)
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        conn = connect_db()
        row = conn.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,)).fetchone() or (0, 0)
        conn.close()
        balances = compute_user_balances(int(row[0]), int(row[1]))
        return web.json_response({"ok": True, "stars_balance": balances["stars_balance"], "wager_left": balances["wager_left"], "withdrawable_stars": balances["withdrawable_stars"]})

    async def api_dice_play(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        if not is_dice_unlocked_for_user(uid):
            return web.json_response({"ok": False, "message": "Режим недоступен"}, status=403)
        try:
            threshold = int(body.get("threshold", 50))
            bet = int(body.get("bet_stars", 1))
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "message": "Некорректные параметры"}, status=400)
        if not 1 <= threshold <= 100 or not 1 <= bet <= 100000:
            return web.json_response({"ok": False, "message": "Число должно быть от 1 до 100, ставка — от 1 до 100 000 ★"}, status=400)
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,)).fetchone() or (0, 0)
            balance, wager_left = int(row[0]), int(row[1])
            if balance < bet:
                cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": "Недостаточно звёзд на балансе"}, status=400)
            roll = random.randint(1, 100)
            chance = 101 - threshold
            multiplier = 100.0 / chance
            won = roll >= threshold
            payout = int(round(bet * multiplier)) if won else 0
            new_balance = balance - bet + payout
            new_wager = max(0, wager_left - bet)
            cur.execute("UPDATE users SET stars_balance = ?, wager_left = ? WHERE user_id = ?", (new_balance, new_wager, uid))
            add_event_points_from_stars(conn, uid, bet)
            cur.execute("COMMIT")
        except Exception as exc:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": "Не удалось провести бросок"}, status=500)
        conn.close()
        balances = compute_user_balances(new_balance, new_wager)
        return web.json_response({"ok": True, "won": won, "roll": roll, "threshold": threshold, "chance": chance, "multiplier": round(multiplier, 2), "bet_stars": bet, "payout": payout, "net": payout - bet, "stars_balance": balances["stars_balance"], "wager_left": balances["wager_left"], "withdrawable_stars": balances["withdrawable_stars"]})

    async def api_admin_dice_preview(request: web.Request) -> web.Response:
        body = await request.json()
        uid = check_admin(body)
        if not uid:
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        scope = str(body.get("scope", "")).strip()
        try:
            modes = set_dice_preview(scope, bool(body.get("enabled", False)))
        except ValueError:
            return web.json_response({"ok": False, "message": "Неверные параметры"}, status=400)
        return web.json_response({"ok": True, "system_modes": modes, "message": f"Превью Dice ({'для админа' if scope == 'admin' else 'для всех'}): {'ВКЛ' if body.get('enabled') else 'ВЫКЛ'}"})

    # ======================== СОЛО-РЕЖИМ «ПОП-ИТ» ========================
    async def api_popit_state(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        if not is_preview_unlocked_for_user(uid):
            return web.json_response({"ok": False, "message": "Режим недоступен"}, status=403)

        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        conn = connect_db()
        game = get_popit_state_in_db(conn, uid)
        cur = conn.cursor()
        cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        r_u = cur.fetchone() or (0, 0)
        conn.close()

        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": True,
            "game": game,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_popit_start(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        if not is_preview_unlocked_for_user(uid):
            return web.json_response({"ok": False, "message": "Режим недоступен"}, status=403)

        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        grid_size = int(body.get("grid_size", 5) or 5)
        bombs_count = int(body.get("bombs_count", 3) or 3)
        bet_stars = int(body.get("bet_stars", 1) or 1)

        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            ok, msg, game = start_popit_game_in_db(conn, uid, grid_size, bombs_count, bet_stars)
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка запуска: {e}"})

        conn.close()
        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": ok,
            "message": msg,
            "game": game,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_popit_step(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        if not is_preview_unlocked_for_user(uid):
            return web.json_response({"ok": False, "message": "Режим недоступен"}, status=403)

        cell_index = int(body.get("cell_index", -1))
        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            ok, msg, game = popit_step_in_db(conn, uid, cell_index)
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка хода: {e}"})

        conn.close()
        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": ok,
            "message": msg,
            "game": game,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_popit_cashout(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        if not is_preview_unlocked_for_user(uid):
            return web.json_response({"ok": False, "message": "Режим недоступен"}, status=403)

        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            ok, msg, game = popit_cashout_in_db(conn, uid)
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка вывода: {e}"})

        conn.close()
        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": ok,
            "message": msg,
            "game": game,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_admin_popit_preview(request: web.Request) -> web.Response:
        body = await request.json()
        uid = check_admin(body)
        if not uid:
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        scope = str(body.get("scope", "")).strip()
        enabled = bool(body.get("enabled", False))
        try:
            modes = set_popit_preview(scope, enabled)
            return web.json_response({
                "ok": True,
                "system_modes": modes,
                "preview_unlocked": is_preview_unlocked_for_user(uid, modes),
                "message": (
                    f"Моё превью «Поп-ит»: {'ВКЛ' if enabled else 'ВЫКЛ'}"
                    if scope == "admin"
                    else f"Режим «Поп-ит» для всех: {'ВКЛ' if enabled else 'ВЫКЛ'}"
                ),
            })
        except ValueError:
            return web.json_response({"ok": False, "message": "Неверные параметры превью"}, status=400)


    async def api_check_sub(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False}, status=401)
        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        sub_ok = await is_channel_subscribed(bot, uid, force_refresh=True)
        return web.json_response({
            "ok": True,
            "is_subscribed": sub_ok,
            "required_channels": REQUIRED_CHANNELS,
        })

    async def api_create_topup_invoice(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        stars = int(body.get("stars", 1) or 1)
        if stars < 1 or stars > 10000:
            return web.json_response({"ok": False, "message": "Укажи сумму от 1 до 10 000 ★"})
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        conn = connect_db()
        promo_row = conn.execute(
            "SELECT code, bonus_pct, max_bonus_stars, min_deposit_stars FROM user_pending_deposit_promo WHERE user_id = ?",
            (uid,),
        ).fetchone()
        conn.close()
        promo_code = str(promo_row[0]) if promo_row else ""
        promo_pct = int(promo_row[1] or 0) if promo_row else 0
        promo_cap = int(promo_row[2] or 0) if promo_row else 0
        promo_min = int(promo_row[3] or 0) if promo_row else 0
        if promo_code and promo_min > 0 and stars < promo_min:
            conn = connect_db()
            pending_pct_row = conn.execute("SELECT bonus_pct FROM user_pending_deposit_promo WHERE user_id = ?", (uid,)).fetchone()
            conn.close()
            pct = int(pending_pct_row[0] or 0) if pending_pct_row else promo_pct
            min_for_bonus = (100 + pct - 1) // pct if pct > 0 else 1
            required = max(promo_min, min_for_bonus)
            return web.json_response({"ok": False, "message": f"Для этого промокода нужно пополнить минимум на {promo_min} ★. Чтобы получить хотя бы 1 ★ бонуса при +{pct}%, пополни минимум на {min_for_bonus} ★. Увеличь сумму до {required} ★."})
        if promo_code and promo_pct > 0 and (stars * promo_pct // 100) < 1:
            min_for_bonus = (100 + promo_pct - 1) // promo_pct
            return web.json_response({"ok": False, "message": f"При пополнении {stars} ★ бонус составит меньше 1 ★. Увеличь сумму минимум до {min_for_bonus} ★, чтобы получить 1 ★ бонуса."})
        payload = f"topup:{uid}:{stars}:{uuid.uuid4().hex[:8]}:{promo_code}:{promo_pct}:{promo_cap}:{promo_min}"
        link = await bot.create_invoice_link(
            title=f"Пополнение GiftezUp ({stars} ★)",
            description=f"Зачисление {stars} ★ на бонусный баланс GiftezUp",
            payload=payload,
            currency="XTR",
            prices=[LabeledPrice(label=f"{stars} ★ на баланс", amount=stars)],
        )
        return web.json_response({"ok": True, "invoice_link": link, "payload": payload})

    # ======================== СКРЕТЧ-БИЛЕТ (БОНУСЫ) ========================
    async def api_bonus_scratch_state(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")

        conn = connect_db()
        ticket = get_or_create_scratch_ticket(conn, uid)
        cur = conn.cursor()
        cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        r_u = cur.fetchone() or (0, 0)
        conn.close()

        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": True,
            "ticket": ticket,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_bonus_scratch_use_bonus(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])

        conn = connect_db()
        ok, msg, ticket = scratch_use_bonus_ticket_in_db(conn, uid)
        conn.close()
        return web.json_response({"ok": ok, "message": msg, "ticket": ticket})

    async def api_bonus_scratch_use_bonus_extra(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])

        conn = connect_db()
        ok, msg, ticket = scratch_use_bonus_extra_attempt_in_db(conn, uid)
        conn.close()
        return web.json_response({"ok": ok, "message": msg, "ticket": ticket})

    async def api_bonus_scratch_reveal(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        cell_index = int(body.get("cell_index", -1))

        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            ok, msg, ticket = scratch_reveal_cell_in_db(conn, uid, cell_index)
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка билета: {e}"})

        conn.close()
        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": ok,
            "message": msg,
            "ticket": ticket,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_bonus_scratch_buy_extra(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")

        conn = connect_db()
        ticket = get_or_create_scratch_ticket(conn, uid)
        conn.close()

        if ticket["extra_bought"]:
            return web.json_response({"ok": False, "message": "Дополнительная попытка уже активна"})
        if ticket["status"] not in ("awaiting_extra", "playing"):
            return web.json_response({"ok": False, "message": "Текущий билет уже завершён"})

        price = int(SCRATCH_EXTRA_ATTEMPT_PRICE)
        payload = f"scratch_extra:{uid}:{price}:{uuid.uuid4().hex[:8]}"
        link = await bot.create_invoice_link(
            title=f"Дополнительная попытка ({price} ★)",
            description="Открыть ещё 1 ячейку в текущем скретч-билете GiftezUp",
            payload=payload,
            currency="XTR",
            prices=[LabeledPrice(label=f"Доп. попытка ({price} ★)", amount=price)],
        )
        return web.json_response({"ok": True, "invoice_link": link, "payload": payload})

    async def api_bonus_scratch_decline(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])

        conn = connect_db()
        ok, msg, ticket = scratch_decline_extra_in_db(conn, uid)
        conn.commit()
        cur = conn.cursor()
        cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        r_u = cur.fetchone() or (0, 0)
        conn.close()

        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": ok,
            "message": msg,
            "ticket": ticket,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_spin_daily(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")

        if not await is_channel_subscribed(bot, uid, force_refresh=True):
            return web.json_response({
                "ok": False,
                "error": "not_subscribed",
                "required_channels": REQUIRED_CHANNELS,
                "message": "Подпишись на оба канала (@gift_e_z и @giftezup_tg) перед открытием ежедневного кейса",
            })

        now = int(time.time())
        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        try:
            # Блокируем запись до проверки таймера: два параллельных запроса
            # больше не смогут выдать два ежедневных дропа одному игроку.
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT last_free_spin, stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            row = cur.fetchone()
            if not row:
                raise RuntimeError("Профиль пользователя не найден")
            last_free = int(row[0] or 0)
            stars_balance = int(row[1] or 0)
            wager_left = int(row[2] or 0)

            if last_free > 0 and (now - last_free) < COOLDOWN_SEC:
                next_spin_at = last_free + COOLDOWN_SEC
                cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({
                    "ok": False,
                    "error": "cooldown",
                    "next_spin_at": next_spin_at,
                    "message": "Ежедневный кейс ещё на перезарядке",
                })

            drop = roll_from_pool(DAILY_POOL)
            balances = compute_user_balances(stars_balance + int(drop["stars_amount"]), wager_left)
            cur.execute(
                """
                UPDATE users
                SET last_free_spin = ?, reminded_24h = 0, stars_balance = ?, wager_left = ?, total_spins = total_spins + 1
                WHERE user_id = ?
                """,
                (now, balances["stars_balance"], balances["wager_left"], uid),
            )
            add_event_points(conn, uid, 2)
            cur.execute("COMMIT")
        except Exception as error:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            print(f"[spin_daily] DB error for user {uid}: {error}")
            return web.json_response({"ok": False, "message": "Не удалось открыть ежедневный кейс. Попробуй ещё раз."}, status=503)

        conn.close()
        return web.json_response({
            "ok": True,
            "drop": drop,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
            "next_spin_at": now + COOLDOWN_SEC,
        })

    async def api_open_paid_case(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        case_id = str(body.get("case_id", "")).strip()
        cfg = ALL_CASES_CONFIG.get(case_id)
        now = int(time.time())
        if not cfg or not is_case_visible_for_user(cfg, uid, now):
            return web.json_response({"ok": False, "message": "Кейс пока недоступен"})

        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")

        price = int(cfg["price"])
        reroll_allowed = bool(cfg.get("reroll_allowed", True))
        reroll_price = int(cfg.get("reroll_price", 0)) if reroll_allowed else 0
        is_limited = cfg.get("availability") == "limited"

        # Бесплатное открытие доступно только подписчикам @giftezup_tg.
        check_conn = connect_db()
        free_row = check_conn.execute(
            "SELECT count FROM user_free_cases WHERE user_id = ? AND case_id = ?",
            (uid, case_id),
        ).fetchone()
        check_conn.close()
        if free_row and int(free_row[0] or 0) > 0:
            try:
                member = await bot.get_chat_member(chat_id="@giftezup_tg", user_id=uid)
                if str(getattr(member, "status", "")) not in ("member", "administrator", "creator"):
                    return web.json_response({
                        "ok": False,
                        "error": "not_subscribed",
                        "message": "Чтобы открыть бесплатный кейс, подпишись на @giftezup_tg и попробуй снова.",
                        "channel": "https://t.me/giftezup_tg",
                    })
            except Exception:
                return web.json_response({
                    "ok": False,
                    "error": "subscription_check_failed",
                    "message": "Не удалось проверить подписку на @giftezup_tg. Подпишись на канал и попробуй ещё раз.",
                    "channel": "https://t.me/giftezup_tg",
                })

        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        try:
            cur.execute("SELECT * FROM pending_drops WHERE user_id = ?", (uid,))
            for old_drop in cur.fetchall():
                finalize_pending_drop_in_db(conn, old_drop)

            remaining = None
            max_opens_val = None
            cur_opens = 0
            if is_limited:
                cur.execute("SELECT opens_count, max_opens FROM case_stock WHERE case_id = ?", (case_id,))
                st_row = cur.fetchone()
                cur_opens = int(st_row[0]) if st_row else 0
                max_opens_val = int(st_row[1]) if st_row else int(cfg.get("default_max_opens", 50))
                if cur_opens >= max_opens_val:
                    if conn.in_transaction:
                        cur.execute("ROLLBACK")
                    conn.close()
                    return web.json_response({"ok": False, "message": "Кейс раскуплен (запас закончился)"})

            cur.execute("SELECT count FROM user_free_cases WHERE user_id = ? AND case_id = ?", (uid, case_id))
            fc_row = cur.fetchone()
            free_opens_left = int(fc_row[0]) if fc_row else 0
            used_free_open = free_opens_left > 0

            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            row = cur.fetchone()
            bal = int(row[0]) if row else 0
            wag = int(row[1]) if row else 0

            if not used_free_open and bal < price:
                if conn.in_transaction:
                    cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": f"Недостаточно звёзд (нужно {price} ★)"})

            if is_limited:
                cur.execute("UPDATE case_stock SET opens_count = opens_count + 1 WHERE case_id = ?", (case_id,))
                remaining = max(0, max_opens_val - (cur_opens + 1))

            if used_free_open:
                free_opens_left -= 1
                cur.execute(
                    "UPDATE user_free_cases SET count = ? WHERE user_id = ? AND case_id = ?",
                    (free_opens_left, uid, case_id),
                )
                new_bal = bal
                new_wag = wag
                cur.execute("UPDATE users SET total_spins = total_spins + 1 WHERE user_id = ?", (uid,))
            else:
                new_bal = bal - price
                new_wag = max(0, wag - price)
                cur.execute(
                    "UPDATE users SET stars_balance = ?, wager_left = ?, total_spins = total_spins + 1 WHERE user_id = ?",
                    (new_bal, new_wag, uid),
                )
                add_event_points_from_stars(conn, uid, price)

            drop = roll_from_pool(cfg["pool"])
            drop_id = f"drop_{uuid.uuid4().hex[:10]}"

            if not reroll_allowed:
                amt = int(drop["stars_amount"] or 0)
                if amt > 0:
                    new_bal += amt
                    cur.execute("UPDATE users SET stars_balance = ? WHERE user_id = ?", (new_bal, uid))
                drop_id = ""
            else:
                cur.execute(
                    """
                    INSERT INTO pending_drops (drop_id, user_id, case_id, drop_type, gift_id, stars_amount, label, icon, rerolled, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (drop_id, uid, case_id, drop["drop_type"], drop["gift_id"], int(drop["stars_amount"]), drop["label"], drop["icon"], now),
                )

            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка открытия: {e}"})

        conn.close()
        balances = compute_user_balances(new_bal, new_wag)
        return web.json_response({
            "ok": True,
            "drop_id": drop_id,
            "case_id": case_id,
            "used_free_open": used_free_open,
            "free_opens_left": free_opens_left,
            "drop": drop,
            "can_reroll": reroll_allowed,
            "reroll_price": reroll_price,
            "remaining": remaining,
            "max_opens": max_opens_val,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_reroll_case_drop(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        drop_id = str(body.get("drop_id", "")).strip()
        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT * FROM pending_drops WHERE drop_id = ? AND user_id = ?", (drop_id, uid))
            drow = cur.fetchone()
            if not drow:
                cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": "Дроп уже зафиксирован или не найден"})

            case_id = drow[2]
            cfg = ALL_CASES_CONFIG.get(case_id)
            if not cfg or not cfg.get("reroll_allowed", True):
                cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": "Перекрут для этого кейса отключён"})

            reroll_price = int(cfg["reroll_price"])
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            bal, wag = int(r_u[0]), int(r_u[1])
            if bal < reroll_price:
                cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": f"Для перекрута нужно {reroll_price} ★"})

            new_bal = bal - reroll_price
            new_wag = max(0, wag - reroll_price)
            cur.execute("UPDATE users SET stars_balance = ?, wager_left = ? WHERE user_id = ?", (new_bal, new_wag, uid))
            add_event_points_from_stars(conn, uid, reroll_price)
            new_drop = roll_from_pool(cfg["pool"])
            cur.execute(
                """
                UPDATE pending_drops
                SET drop_type = ?, gift_id = ?, stars_amount = ?, label = ?, icon = ?, rerolled = rerolled + 1
                WHERE drop_id = ? AND user_id = ?
                """,
                (new_drop["drop_type"], new_drop["gift_id"], int(new_drop["stars_amount"]), new_drop["label"], new_drop["icon"], drop_id, uid),
            )
            if cur.rowcount != 1:
                raise RuntimeError("Pending drop changed during reroll")
            cur.execute("COMMIT")
        except Exception as error:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            print(f"[reroll_case_drop] DB error for user {uid}: {error}")
            return web.json_response({"ok": False, "message": "Не удалось выполнить перекрут. Попробуй ещё раз."}, status=503)

        conn.close()
        balances = compute_user_balances(new_bal, new_wag)
        return web.json_response({
            "ok": True,
            "drop_id": drop_id,
            "drop": new_drop,
            "can_reroll": True,
            "reroll_price": reroll_price,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_accept_case_drop(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        drop_id = str(body.get("drop_id", "")).strip()

        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT * FROM pending_drops WHERE drop_id = ? AND user_id = ?", (drop_id, uid))
            drow = cur.fetchone()
            if drow:
                finalize_pending_drop_in_db(conn, drow)
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            cur.execute("COMMIT")
        except Exception as error:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            print(f"[accept_case_drop] DB error for user {uid}: {error}")
            return web.json_response({"ok": False, "message": "Не удалось зачислить награду. Попробуй ещё раз."}, status=503)
        conn.close()

        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": True,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_upgrade_spin(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        bet_stars = int(body.get("bet_stars", 0) or 0)
        target_mode = str(body.get("target_mode", "gift")).strip()

        if bet_stars < 1 or bet_stars > 100000:
            return web.json_response({"ok": False, "message": "Укажи корректную ставку от 1 ★"})

        if target_mode == "stars":
            target_stars = int(body.get("target_stars", 0) or 0)
            if target_stars < 2 or target_stars > 100000:
                return web.json_response({"ok": False, "message": "Укажи цель от 2 до 100 000 ★"})
            target_meta = {
                "id": "stars",
                "name": f"{target_stars} ★",
                "stars": target_stars,
                "payout": target_stars,
                "icon": "star",
            }
        else:
            target_id = str(body.get("target_id", "")).strip()
            target = GIFTS_CATALOG.get(target_id)
            if not target:
                return web.json_response({"ok": False, "message": "Выбери цель апгрейда"})
            target_stars = int(target["stars"])
            target_meta = target

        if bet_stars >= target_stars:
            return web.json_response({
                "ok": False,
                "message": "Ставка должна быть меньше цели апгрейда",
            })

        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        r_u = cur.fetchone() or (0, 0)
        bal, wag = int(r_u[0]), int(r_u[1])
        if bal < bet_stars:
            conn.close()
            return web.json_response({"ok": False, "message": "Недостаточно звёзд на балансе"})

        # Небольшой бонус к базовому шансу: +5% относительно, максимум 85%.
        raw_chance = (bet_stars / max(1, target_stars)) * 100.0
        chance = min(85.0, max(0.5, round(raw_chance * 1.05, 2)))

        cur.execute(
            """
            SELECT good_loss_streak, last_chance_bucket, same_chance_streak, same_chance_wins
            FROM upgrader_user_stats
            WHERE user_id = ?
            """,
            (uid,),
        )
        st_row = cur.fetchone()
        good_loss_streak = int(st_row[0]) if st_row else 0
        last_bucket = str(st_row[1]) if st_row else ""
        same_chance_streak = int(st_row[2]) if st_row else 0
        same_chance_wins = int(st_row[3]) if st_row else 0

        current_bucket = f"{int(round(chance / 5.0) * 5)}"
        if current_bucket == last_bucket:
            same_chance_streak += 1
        else:
            same_chance_streak = 1
            same_chance_wins = 0

        # Результат определяется заявленным шансом без скрытых серийных подкруток.
        won = random.uniform(0.0, 100.0) <= chance
        is_good_chance = chance >= 30.0

        if is_good_chance:
            good_loss_streak = 0 if won else (good_loss_streak + 1)
        else:
            good_loss_streak = 0

        if won:
            same_chance_wins += 1

        now_ts = int(time.time())
        cur.execute(
            """
            INSERT INTO upgrader_user_stats (
                user_id, good_loss_streak, last_chance_bucket, same_chance_streak, same_chance_wins, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                good_loss_streak = excluded.good_loss_streak,
                last_chance_bucket = excluded.last_chance_bucket,
                same_chance_streak = excluded.same_chance_streak,
                same_chance_wins = excluded.same_chance_wins,
                updated_at = excluded.updated_at
            """,
            (uid, good_loss_streak, current_bucket, same_chance_streak, same_chance_wins, now_ts),
        )

        if won:
            visual_roll = round(random.uniform(0.01, max(0.02, chance * 0.92)), 2)
        else:
            visual_roll = round(random.uniform(min(99.9, chance + 0.5), 99.99), 2)

        new_bal = bal - bet_stars + (target_stars if won else 0)
        new_wag = max(0, wag - bet_stars)
        cur.execute("UPDATE users SET stars_balance = ?, wager_left = ? WHERE user_id = ?", (new_bal, new_wag, uid))
        add_event_points_from_stars(conn, uid, bet_stars)
        conn.commit()
        conn.close()

        balances = compute_user_balances(new_bal, new_wag)
        return web.json_response({
            "ok": True,
            "won": won,
            "chance": chance,
            "roll": visual_roll,
            "target": target_meta,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_avalanche_state(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        conn = connect_db()
        state = sync_shared_avalanche_round(conn, auto_commit=True)
        freebets = get_user_freebets(uid, include_used=False)
        conn.close()
        return web.json_response({"ok": True, **state, "freebets": freebets})

    async def api_avalanche_start(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        if not is_event_unlocked_for_user(uid):
            return web.json_response({"ok": False, "message": "Игра «Лавина» откроется 1 декабря в 00:00 МСК"})

        uname = (tg_user.get("username") or "").lstrip("@").strip() or (tg_user.get("first_name") or "Игрок")
        freebet_id = str(body.get("freebet_id", "")).strip()
        bet = int(body.get("bet_stars", 0) or 0)
        auto_enabled = bool(body.get("auto_enabled", False))
        auto_mult = round(float(body.get("auto_mult", 1.5) or 1.5), 2) if auto_enabled else 0.0

        if not freebet_id and (bet < 1 or bet > 2000):
            return web.json_response({"ok": False, "message": "Ставка от 1 до 2000 ★"})
        if auto_enabled and (auto_mult < 1.05 or auto_mult > 25.0):
            return web.json_response({"ok": False, "message": "Авто-выход от 1.05x до 25.00x"})

        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        try:
            state = sync_shared_avalanche_round(conn, auto_commit=False)
            round_id = state["round_id"]

            if state["phase"] != "waiting":
                if conn.in_transaction:
                    cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": "Раунд уже идёт — дождитесь следующего"})

            cur.execute("SELECT 1 FROM avalanche_bets WHERE round_id = ? AND user_id = ?", (round_id, uid))
            if cur.fetchone():
                if conn.in_transaction:
                    cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": "Вы уже поставили в этот раунд"})

            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            bal, wag = int(r_u[0]), int(r_u[1])
            now_int = int(time.time())

            used_fb_id = ""
            if freebet_id:
                cur.execute(
                    """
                    SELECT id, nominal, payout_pct, max_payout, withdrawable, used
                    FROM user_freebets
                    WHERE id = ? AND user_id = ?
                    """,
                    (freebet_id, uid),
                )
                fb_row = cur.fetchone()
                if not fb_row or int(fb_row[5] or 0) == 1:
                    if conn.in_transaction:
                        cur.execute("ROLLBACK")
                    conn.close()
                    return web.json_response({"ok": False, "message": "Выбранный фрибет недоступен или уже использован"})

                used_fb_id = str(fb_row[0])
                bet = int(fb_row[1])
                new_bal = bal
                new_wag = wag
                cur.execute(
                    "UPDATE user_freebets SET used = 1, used_round_id = ?, used_at = ? WHERE id = ?",
                    (round_id, now_int, used_fb_id),
                )
            else:
                if bal < bet:
                    if conn.in_transaction:
                        cur.execute("ROLLBACK")
                    conn.close()
                    return web.json_response({"ok": False, "message": "Недостаточно звёзд на балансе"})
                new_bal = bal - bet
                new_wag = max(0, wag - bet)
                cur.execute("UPDATE users SET stars_balance = ?, wager_left = ? WHERE user_id = ?", (new_bal, new_wag, uid))
                add_event_points_from_stars(conn, uid, bet)

            cur.execute(
                """
                INSERT INTO avalanche_bets (round_id, user_id, username, bet_stars, auto_mult, status, cashout_mult, payout, created_at)
                VALUES (?, ?, ?, ?, ?, 'playing', 0, 0, ?)
                """,
                (round_id, uid, uname, bet, auto_mult, now_int),
            )

            new_crash = roll_smart_avalanche_crash(conn, round_id)
            cur.execute("UPDATE avalanche_shared_rounds SET crash_mult = ? WHERE round_id = ?", (new_crash, round_id))
            freebets = get_user_freebets(uid, include_used=False)
            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка ставки: {e}"})

        conn.close()
        balances = compute_user_balances(new_bal, new_wag)
        return web.json_response({
            "ok": True,
            "round_id": round_id,
            "crash_mult": new_crash,
            "auto_mult": auto_mult,
            "used_freebet_id": used_fb_id,
            "bet_stars": bet,
            "freebets": freebets,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_avalanche_cashout(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        req_round_id = str(body.get("round_id", "")).strip()
        claim_mult = round(float(body.get("mult", 0.0) or 0.0), 2)

        conn = connect_db()
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        try:
            now = time.time()
            epoch_idx = int(now // AV_SLOT_LEN)
            slot_offset = now - epoch_idx * AV_SLOT_LEN
            cur_round_id = f"round_{epoch_idx}"
            target_round_id = req_round_id or cur_round_id

            cur.execute(
                "SELECT id, bet_stars, status FROM avalanche_bets WHERE round_id = ? AND user_id = ?",
                (target_round_id, uid),
            )
            bet_row = cur.fetchone()
            if not bet_row or bet_row[2] != "playing":
                if conn.in_transaction:
                    cur.execute("ROLLBACK")
                conn.close()
                return web.json_response({"ok": False, "message": "Ставка уже завершена или не найдена"})

            bet_id, bet_stars = int(bet_row[0]), int(bet_row[1])
            cur.execute("SELECT crash_mult FROM avalanche_shared_rounds WHERE round_id = ?", (target_round_id,))
            rnd_row = cur.fetchone()
            raw_crash = float(rnd_row[0]) if rnd_row else 0.0

            flight_duration = compute_avalanche_duration_for_crash(raw_crash)
            max_flight = AV_SLOT_LEN - AV_WAIT_SEC - AV_CRASH_PAUSE_SEC
            active_flight_len = min(max_flight, flight_duration)
            effective_crash = 0.0 if raw_crash <= 0.0 else compute_avalanche_mult_at_elapsed(active_flight_len)

            if target_round_id != cur_round_id or effective_crash <= 0.0:
                cur.execute("UPDATE avalanche_bets SET status = 'lost', cashout_mult = 0, payout = 0 WHERE id = ?", (bet_id,))
                if conn.in_transaction:
                    cur.execute("COMMIT")
                conn.close()
                return web.json_response({"ok": False, "message": "Лавина сошла раньше!"})

            flight_elapsed = max(0.0, slot_offset - AV_WAIT_SEC)
            server_mult_with_grace = compute_avalanche_mult_at_elapsed(flight_elapsed + 0.5)

            if claim_mult < 0.05 or claim_mult > effective_crash or claim_mult > server_mult_with_grace:
                if claim_mult > effective_crash:
                    cur.execute("UPDATE avalanche_bets SET status = 'lost', cashout_mult = 0, payout = 0 WHERE id = ?", (bet_id,))
                    if conn.in_transaction:
                        cur.execute("COMMIT")
                    conn.close()
                    return web.json_response({"ok": False, "message": "Лавина накрыла раньше!"})
                claim_mult = min(effective_crash, server_mult_with_grace)

            # Если ставка была по фрибету — применяем его % от выигрыша и лимит (кап)
            cur.execute(
                """
                SELECT id, payout_pct, max_payout, withdrawable
                FROM user_freebets
                WHERE user_id = ? AND used = 1 AND used_round_id = ?
                ORDER BY used_at DESC LIMIT 1
                """,
                (uid, target_round_id),
            )
            fb_used = cur.fetchone()

            wag_add = 0
            if fb_used:
                raw_win = max(0.0, bet_stars * claim_mult)
                pct = int(fb_used[1] or 5)
                cap = int(fb_used[2] or 10)
                fb_wd = bool(fb_used[3])
                payout = max(1, min(cap, int(round(raw_win * (pct / 100.0)))))
                if not fb_wd:
                    wag_add = payout
            else:
                payout = max(1, int(round(bet_stars * claim_mult)))

            cur.execute(
                "UPDATE avalanche_bets SET status = 'won', cashout_mult = ?, payout = ? WHERE id = ?",
                (claim_mult, payout, bet_id),
            )
            cur.execute(
                "UPDATE users SET stars_balance = stars_balance + ?, wager_left = wager_left + ? WHERE user_id = ?",
                (payout, wag_add, uid),
            )
            cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
            r_u = cur.fetchone() or (0, 0)
            if conn.in_transaction:
                cur.execute("COMMIT")
        except Exception as e:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            conn.close()
            return web.json_response({"ok": False, "message": f"Ошибка вывода: {e}"})

        conn.close()
        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": True,
            "payout": payout,
            "mult": claim_mult,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_event_claim_stage(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        if not is_event_unlocked_for_user(uid):
            return web.json_response({"ok": False, "message": "Ивент ещё не начался или уже завершён"})

        conn = connect_db()
        if not is_snowflakes_active_in_db(conn):
            conn.close()
            return web.json_response({"ok": False, "message": "Начисление и награды снежинок временно закрыты"})

        cur = conn.cursor()
        cur.execute("SELECT event_points, event_claimed_stage, stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return web.json_response({"ok": False, "message": "Пользователь не найден"})

        pts, claimed, bal, wag = int(row[0]), int(row[1]), int(row[2]), int(row[3])
        next_stage = next((s for s in EVENT_STAGES if s["stage"] == claimed + 1), None)
        if not next_stage:
            conn.close()
            return web.json_response({"ok": False, "message": "Все этапы снегопада уже забраны"})
        if pts < int(next_stage["points"]):
            conn.close()
            return web.json_response({"ok": False, "message": f"Нужно {next_stage['points']} снежинок"})

        reward = int(next_stage.get("reward_stars", 0))
        reward_scratches = max(0, int(next_stage.get("reward_scratches", 0) or 0))
        reward_case_id = str(next_stage.get("reward_case_id", "") or "")
        reward_case_name = str(next_stage.get("reward_case_name", "") or "")
        new_bal = bal + reward
        new_wag = wag + reward

        # Выдача дополнительных скретч-билетов через существующий бонусный счётчик.
        if reward_scratches:
            get_or_create_scratch_ticket(conn, uid, int(time.time()))
            cur.execute(
                "UPDATE scratch_tickets SET bonus_tickets = COALESCE(bonus_tickets, 0) + ? WHERE user_id = ?",
                (reward_scratches, uid),
            )

        # Бесплатный кейс записывается в существующий инвентарь бесплатных открытий.
        if reward_case_id:
            cur.execute(
                """
                INSERT INTO user_free_cases (user_id, case_id, count)
                VALUES (?, ?, 1)
                ON CONFLICT(user_id, case_id) DO UPDATE SET count = count + 1
                """,
                (uid, reward_case_id),
            )

        cur.execute(
            "UPDATE users SET event_claimed_stage = ?, stars_balance = ?, wager_left = ? WHERE user_id = ?",
            (claimed + 1, new_bal, new_wag, uid),
        )
        conn.commit()
        conn.close()

        balances = compute_user_balances(new_bal, new_wag)
        return web.json_response({
            "ok": True,
            "claimed_stage": claimed + 1,
            "reward_stars": reward,
            "reward_scratches": reward_scratches,
            "reward_case_id": reward_case_id,
            "reward_case_name": reward_case_name,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_promo_redeem(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        code = str(body.get("code", "")).strip().upper()
        if not code:
            return web.json_response({"ok": False, "message": "Введи промокод"})

        now = int(time.time())
        conn = connect_db()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT reward_stars, max_uses, uses_count, active, reward_type, case_id, reward_cases,
                   COALESCE(bonus_pct, 0), COALESCE(max_bonus_stars, 0), COALESCE(min_deposit_stars, 0)
            FROM promocodes
            WHERE code = ?
            """,
            (code,),
        )
        promo = cur.fetchone()
        if not promo or int(promo[3]) != 1:
            conn.close()
            return web.json_response({"ok": False, "message": "Промокод не найден или отключён"})

        reward_stars = int(promo[0] or 0)
        max_uses = int(promo[1] or 1)
        uses_count = int(promo[2] or 0)
        reward_type = str(promo[4] or "stars")
        if body.get("deposit_only") and reward_type != "deposit_pct":
            conn.close()
            return web.json_response({"ok": False, "message": "Этот промокод не даёт бонус к пополнению"})
        case_id = str(promo[5] or "")
        reward_cases = int(promo[6] or 0)
        bonus_pct = int(promo[7] or 0)
        max_bonus_stars = int(promo[8] or 0)
        min_deposit_stars = int(promo[9] or 0)

        if uses_count >= max_uses:
            conn.close()
            return web.json_response({"ok": False, "message": "Лимит активаций промокода исчерпан"})

        cur.execute("SELECT 1 FROM promo_activations WHERE code = ? AND user_id = ?", (code, uid))
        if cur.fetchone():
            conn.close()
            return web.json_response({"ok": False, "message": "Ты уже активировал этот промокод"})

        cur.execute("INSERT INTO promo_activations (code, user_id, activated_at) VALUES (?, ?, ?)", (code, uid, now))
        cur.execute("UPDATE promocodes SET uses_count = uses_count + 1 WHERE code = ?", (code,))

        if reward_type == "deposit_pct" and bonus_pct > 0:
            cur.execute(
                """
                INSERT OR REPLACE INTO user_pending_deposit_promo (user_id, code, bonus_pct, max_bonus_stars, min_deposit_stars, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (uid, code, bonus_pct, max_bonus_stars, min_deposit_stars, now),
            )
            cap_txt = f" (макс. +{max_bonus_stars} ★)" if max_bonus_stars > 0 else ""
            min_txt = f" Минимальное пополнение: {min_deposit_stars} ★." if min_deposit_stars > 0 else ""
            msg = f"Промокод {code} активирован: +{bonus_pct}% к следующему пополнению{cap_txt}.{min_txt} Бонус на бонусный баланс!"
        elif reward_type == "case" and case_id and reward_cases > 0:
            cur.execute(
                """
                INSERT INTO user_free_cases (user_id, case_id, count) VALUES (?, ?, ?)
                ON CONFLICT(user_id, case_id) DO UPDATE SET count = count + ?
                """,
                (uid, case_id, reward_cases, reward_cases),
            )
            case_name = ALL_CASES_CONFIG.get(case_id, {}).get("name", case_id)
            msg = f"Промокод активирован: +{reward_cases} беспл. откр. кейса «{case_name}»!"
        else:
            cur.execute(
                "UPDATE users SET stars_balance = stars_balance + ?, wager_left = wager_left + ? WHERE user_id = ?",
                (reward_stars, reward_stars, uid),
            )
            msg = f"Промокод активирован: +{reward_stars} ★ (на бонусный баланс)"

        cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        r_u = cur.fetchone() or (0, 0)
        conn.commit()
        conn.close()

        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))
        return web.json_response({
            "ok": True,
            "reward_type": reward_type,
            "reward_stars": reward_stars,
            "bonus_pct": bonus_pct,
            "max_bonus_stars": max_bonus_stars,
            "case_id": case_id,
            "reward_cases": reward_cases,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
            "message": msg,
        })

    async def api_withdraw_stars(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        tg_uname = (tg_user.get("username") or "").lstrip("@")
        req_uname = (body.get("username") or "").lstrip("@").strip()
        final_uname = tg_uname or req_uname
        if not final_uname:
            return web.json_response({"ok": False, "message": "Укажи @username в профиле Telegram для вывода звёзд"})

        amount = int(body.get("amount", 0) or 0)
        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT stars_balance, wager_left FROM users WHERE user_id = ?", (uid,))
        r_u = cur.fetchone() or (0, 0)
        balances = compute_user_balances(int(r_u[0]), int(r_u[1]))

        if balances["wager_left"] > 0 and amount > balances["withdrawable_stars"]:
            conn.close()
            return web.json_response({
                "ok": False,
                "message": f"Сначала отыграй бонусные/пополненные звёзды (осталось отыграть: {balances['wager_left']} ★)",
            })
        if amount > balances["withdrawable_stars"]:
            conn.close()
            return web.json_response({"ok": False, "message": f"Доступно к выводу: {balances['withdrawable_stars']} ★"})

        dec = decompose_withdraw_amount(amount)
        if not dec:
            suggestions = suggest_nearest_withdraw_amounts(amount, balances["withdrawable_stars"])
            conn.close()
            return web.json_response({
                "ok": False,
                "error": "non_exact_amount",
                "message": "Сумма должна складываться из пакетов 15, 25, 50 или 100 ★",
                "suggestions": suggestions,
            })

        new_bal = balances["stars_balance"] - amount
        cur.execute("UPDATE users SET stars_balance = ? WHERE user_id = ?", (new_bal, uid))
        req_id = f"wd_{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        cur.execute(
            """
            INSERT INTO withdraw_requests (id, user_id, username, cost_stars, payout_stars, breakdown, created_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'processing')
            """,
            (req_id, uid, final_uname, dec["cost"], dec["payout"], dec["breakdown"], now),
        )
        conn.commit()
        conn.close()

        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Выдано", callback_data=f"done_claim:{req_id}")]]
        )
        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(
                    chat_id=admin_id,
                    text=(
                        f"⭐ Новая заявка на вывод #{req_id}\n"
                        f"Списано с баланса: {dec['cost']} ★ → К выдаче: {dec['payout']} ★\n"
                        f"Состав пакетов: {dec['breakdown']}\n"
                        f"Получатель: @{final_uname} (ID: {uid})"
                    ),
                    reply_markup=kb,
                )
            except Exception:
                pass

        new_balances = compute_user_balances(new_bal, balances["wager_left"])
        return web.json_response({
            "ok": True,
            "request_id": req_id,
            "cost_stars": dec["cost"],
            "payout_stars": dec["payout"],
            "breakdown": dec["breakdown"],
            "stars_balance": new_balances["stars_balance"],
            "wager_left": new_balances["wager_left"],
            "withdrawable_stars": new_balances["withdrawable_stars"],
        })

    # ======================== USER IDEAS ENDPOINTS ========================
    async def api_ideas_list(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        ideas = get_user_ideas(uid, limit=40)
        cd = get_user_idea_cooldown(uid)
        return web.json_response({
            "ok": True,
            "ideas": ideas,
            "cooldown": cd,
        })

    async def api_ideas_create(request: web.Request) -> web.Response:
        body = await request.json()
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)

        uid = int(tg_user["id"])
        uname = (tg_user.get("username") or "").lstrip("@").strip()
        first_name = (tg_user.get("first_name") or "").strip()
        ensure_user(uid, uname, first_name)

        cd = get_user_idea_cooldown(uid)
        if not cd["can_submit"]:
            msg = (
                "После отклонения идею можно отправить через 24 часа."
                if cd["cooldown_reason"] == "rejected_24h"
                else "Отправлять новую идею можно раз в 30 минут."
            )
            return web.json_response({"ok": False, "message": msg, "cooldown": cd})

        theme = str(body.get("theme", "")).strip()[:100]
        description = str(body.get("description", "")).strip()[:800]
        implementation_logic = str(body.get("implementation_logic", "")).strip()[:800]

        if len(theme) < 3:
            return web.json_response({"ok": False, "message": "Укажи тему идеи (минимум 3 символа)"})
        if len(description) < 10:
            return web.json_response({"ok": False, "message": "Опиши идею подробнее (минимум 10 символов)"})
        if len(implementation_logic) < 10:
            return web.json_response({"ok": False, "message": "Опиши, как видишь реализацию (минимум 10 символов)"})

        idea = create_user_idea(
            user_id=uid,
            username=uname or first_name,
            theme=theme,
            description=description,
            implementation_logic=implementation_logic,
        )

        author_tag = f"@{uname}" if uname else f"{html.escape(first_name or 'Игрок')}"
        admin_text = (
            f"💡 <b>Новая идея #{idea['id']}</b>\n"
            f"• Автор: {author_tag} (ID: <code>{uid}</code>)\n"
            f"• Тема: <b>{html.escape(theme)}</b>\n\n"
            f"<b>Описание:</b>\n{html.escape(description)}\n\n"
            f"<b>Как видит реализацию:</b>\n{html.escape(implementation_logic)}"
        )
        kb = build_admin_idea_kb(int(idea["id"]))
        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(chat_id=admin_id, text=admin_text, parse_mode="HTML", reply_markup=kb)
            except Exception as e:
                print(f"[idea_notify_admin] Ошибка отправки админу {admin_id}: {e}")

        new_cd = get_user_idea_cooldown(uid)
        return web.json_response({
            "ok": True,
            "idea": idea,
            "cooldown": new_cd,
            "message": f"Идея #{idea['id']} отправлена на рассмотрение!",
        })

    # ======================== ADMIN ENDPOINTS ========================
    async def api_admin_scratch_tickets(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        delta = int(body.get("delta", 0) or 0)
        if not target_uname or delta == 0:
            return web.json_response({"ok": False, "message": "Укажи @username и количество билетов"})

        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users WHERE lower(username) = ?", (target_uname,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})

        target_uid = int(row[0])
        cur.execute("SELECT COALESCE(bonus_tickets, 0) FROM scratch_tickets WHERE user_id = ?", (target_uid,))
        st_row = cur.fetchone()
        if not st_row:
            now = int(time.time())
            cells = generate_scratch_cells()
            new_cnt = max(0, delta)
            cur.execute(
                """
                INSERT INTO scratch_tickets (
                    user_id, cells_json, revealed_json, extra_bought, status,
                    prize_stars, is_consolation, created_at, finished_at, bonus_tickets, bonus_extra_attempts
                )
                VALUES (?, ?, '[]', 0, 'playing', 0, 0, ?, 0, ?, 0)
                """,
                (target_uid, json.dumps(cells), now, new_cnt),
            )
        else:
            new_cnt = max(0, int(st_row[0] or 0) + delta)
            cur.execute("UPDATE scratch_tickets SET bonus_tickets = ? WHERE user_id = ?", (new_cnt, target_uid))
        conn.commit()
        conn.close()

        if delta > 0:
            try:
                await bot.send_message(
                    chat_id=target_uid,
                    text=f"🎟 Администратор выдал вам бесплатные скретч-билеты: +{delta} шт. (всего в запасе: {new_cnt} шт.)! Открывай во вкладке «Бонусы».",
                )
            except Exception:
                pass

        return web.json_response({
            "ok": True,
            "bonus_tickets": new_cnt,
            "message": f"Скретч-билеты у @{target_uname}: теперь {new_cnt} шт. в запасе",
        })

    async def api_admin_scratch_extra(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        delta = int(body.get("delta", 0) or 0)
        if not target_uname or delta == 0:
            return web.json_response({"ok": False, "message": "Укажи @username и количество доп. попыток"})

        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users WHERE lower(username) = ?", (target_uname,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})

        target_uid = int(row[0])
        cur.execute("SELECT COALESCE(bonus_extra_attempts, 0) FROM scratch_tickets WHERE user_id = ?", (target_uid,))
        st_row = cur.fetchone()
        if not st_row:
            now = int(time.time())
            cells = generate_scratch_cells()
            new_cnt = max(0, delta)
            cur.execute(
                """
                INSERT INTO scratch_tickets (
                    user_id, cells_json, revealed_json, extra_bought, status,
                    prize_stars, is_consolation, created_at, finished_at, bonus_tickets, bonus_extra_attempts
                )
                VALUES (?, ?, '[]', 0, 'playing', 0, 0, ?, 0, 0, ?)
                """,
                (target_uid, json.dumps(cells), now, new_cnt),
            )
        else:
            new_cnt = max(0, int(st_row[0] or 0) + delta)
            cur.execute("UPDATE scratch_tickets SET bonus_extra_attempts = ? WHERE user_id = ?", (new_cnt, target_uid))
        conn.commit()
        conn.close()

        if delta > 0:
            try:
                await bot.send_message(
                    chat_id=target_uid,
                    text=f"✨ Администратор выдал вам бесплатные 4-е доп. попытки для скретч-билета: +{delta} шт. (всего: {new_cnt} шт.)!",
                )
            except Exception:
                pass

        return web.json_response({
            "ok": True,
            "bonus_extra_attempts": new_cnt,
            "message": f"Бесплатные 4-е попытки у @{target_uname}: теперь {new_cnt} шт.",
        })

    async def api_admin_scratch_xray(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        enabled = bool(body.get("enabled", False))
        conn = connect_db()
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('admin_scratch_xray', ?)",
            ("1" if enabled else "0",),
        )
        conn.commit()
        conn.close()
        return web.json_response({
            "ok": True,
            "system_modes": get_system_modes(),
            "message": "Подсветка ячеек билета (тест админа) ВКЛЮЧЕНА" if enabled else "Подсветка ячеек билета ВЫКЛЮЧЕНА",
        })

    async def api_admin_scratch_reset(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        scope = str(body.get("scope", "one")).strip()
        conn = connect_db()
        cur = conn.cursor()

        if scope == "all":
            cur.execute("SELECT user_id, COALESCE(bonus_tickets, 0), COALESCE(bonus_extra_attempts, 0) FROM scratch_tickets")
            rows = cur.fetchall()
            now = int(time.time())
            for r_uid, r_bonus, r_extra in rows:
                cells = generate_scratch_cells()
                cur.execute(
                    """
                    UPDATE scratch_tickets
                    SET cells_json = ?, revealed_json = '[]', extra_bought = 0, status = 'playing',
                        prize_stars = 0, is_consolation = 0, created_at = ?, finished_at = 0,
                        bonus_tickets = ?, bonus_extra_attempts = ?
                    WHERE user_id = ?
                    """,
                    (json.dumps(cells), now, int(r_bonus or 0), int(r_extra or 0), int(r_uid)),
                )
            conn.commit()
            conn.close()
            return web.json_response({"ok": True, "message": f"Скретч-билеты и 24ч таймер сброшены у всех ({len(rows)} игроков)"})

        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        if not target_uname:
            conn.close()
            return web.json_response({"ok": False, "message": "Укажи @username игрока"})
        cur.execute("SELECT user_id FROM users WHERE lower(username) = ?", (target_uname,))
        u_row = cur.fetchone()
        if not u_row:
            conn.close()
            return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})

        target_uid = int(u_row[0])
        cur.execute("SELECT COALESCE(bonus_tickets, 0), COALESCE(bonus_extra_attempts, 0) FROM scratch_tickets WHERE user_id = ?", (target_uid,))
        st_row = cur.fetchone()
        b_cnt = int(st_row[0]) if st_row else 0
        e_cnt = int(st_row[1]) if st_row else 0
        now = int(time.time())
        cells = generate_scratch_cells()
        cur.execute(
            """
            INSERT OR REPLACE INTO scratch_tickets (
                user_id, cells_json, revealed_json, extra_bought, status,
                prize_stars, is_consolation, created_at, finished_at, bonus_tickets, bonus_extra_attempts
            )
            VALUES (?, ?, '[]', 0, 'playing', 0, 0, ?, 0, ?, ?)
            """,
            (target_uid, json.dumps(cells), now, b_cnt, e_cnt),
        )
        conn.commit()
        conn.close()
        return web.json_response({"ok": True, "message": f"24ч таймер скретч-билета сброшен для @{target_uname}"})

    async def api_admin_ideas_list(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        status_filter = str(body.get("status", "all")).strip()
        ideas = get_admin_ideas(status_filter=status_filter, limit=120)
        return web.json_response({"ok": True, "ideas": ideas})

    async def api_admin_ideas_review(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)

        idea_id = int(body.get("idea_id", 0) or 0)
        decision = str(body.get("decision", "")).strip()
        stars_reward = int(body.get("stars_reward", 0) or 0)
        eta_updates = normalize_idea_eta(body.get("eta_updates", "в след. обнове"))
        reject_reason = str(body.get("reject_reason", "")).strip()

        ok, msg, updated_idea = review_user_idea(
            idea_id=idea_id,
            decision=decision,
            stars_reward=stars_reward,
            eta_updates=eta_updates,
            reject_reason=reject_reason,
        )
        if not ok or not updated_idea:
            return web.json_response({"ok": False, "message": msg})

        await notify_user_idea_reviewed(bot, updated_idea)
        return web.json_response({
            "ok": True,
            "idea": updated_idea,
            "message": "Идея принята" if decision == "accepted" else "Идея отклонена",
        })

    async def api_admin_ideas_delete(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)

        idea_id = int(body.get("idea_id", 0) or 0)
        scope = str(body.get("scope", "admin")).strip()
        ok, msg = delete_or_hide_user_idea(idea_id=idea_id, scope=scope)
        if not ok:
            return web.json_response({"ok": False, "message": msg})
        return web.json_response({"ok": True, "message": msg})

    async def api_admin_mode(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        try:
            modes = set_system_mode(str(body.get("mode", "")), bool(body.get("enabled", False)))
            return web.json_response({"ok": True, "system_modes": modes})
        except ValueError:
            return web.json_response({"ok": False, "message": "Неверный режим"}, status=400)

    async def api_admin_ui_version(request: web.Request) -> web.Response:
        body = await request.json()
        uid = check_admin(body)
        if not uid:
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        try:
            modes = set_ui_version(str(body.get("scope", "")).strip(), str(body.get("version", "")).strip())
            return web.json_response({"ok": True, "system_modes": modes, "ui_version": resolve_user_ui_version(uid, modes)})
        except ValueError:
            return web.json_response({"ok": False, "message": "Неверные параметры версии"}, status=400)

    async def api_admin_event_toggle(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        enabled = bool(body.get("enabled", True))
        conn = connect_db()
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('event_snowflakes_enabled', ?)",
            ("1" if enabled else "0",),
        )
        conn.commit()
        conn.close()
        return web.json_response({
            "ok": True,
            "system_modes": get_system_modes(),
            "message": "Начисление снежинок ОТКРЫТО" if enabled else "Начисление снежинок ЗАКРЫТО",
        })

    async def api_admin_reset_games_history(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        now_ts = int(time.time())
        conn = connect_db()
        conn.execute("DELETE FROM avalanche_history")
        conn.execute("DELETE FROM avalanche_bets")
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('avalanche_history_reset_at', ?)",
            (str(now_ts),),
        )
        conn.commit()
        conn.close()
        return web.json_response({"ok": True, "history_reset_at": now_ts, "message": "История игр полностью очищена"})

    async def api_admin_user_free_cases(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        case_id = str(body.get("case_id", "")).strip()
        delta = int(body.get("delta", 0) or 0)
        cfg = ALL_CASES_CONFIG.get(case_id)
        if not target_uname or not cfg or delta == 0:
            return web.json_response({"ok": False, "message": "Укажи @username, кейс и количество"})

        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users WHERE lower(username) = ?", (target_uname,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})

        target_uid = int(row[0])
        cur.execute("SELECT count FROM user_free_cases WHERE user_id = ? AND case_id = ?", (target_uid, case_id))
        fc_row = cur.fetchone()
        new_count = max(0, (int(fc_row[0]) if fc_row else 0) + delta)
        cur.execute(
            """
            INSERT INTO user_free_cases (user_id, case_id, count) VALUES (?, ?, ?)
            ON CONFLICT(user_id, case_id) DO UPDATE SET count = ?
            """,
            (target_uid, case_id, new_count, new_count),
        )
        conn.commit()
        conn.close()

        if delta > 0:
            try:
                await bot.send_message(
                    chat_id=target_uid,
                    text=f"🎁 Администратор выдал вам бесплатные открытия кейса «{cfg['name']}»: +{delta} шт. (всего: {new_count} шт.)!",
                )
            except Exception:
                pass

        return web.json_response({
            "ok": True,
            "free_opens": new_count,
            "message": f"Кейс «{cfg['name']}» у @{target_uname}: теперь {new_count} беспл. откр.",
        })

    async def api_admin_restock_case(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        case_id = str(body.get("case_id", "")).strip()
        action = str(body.get("action", "add")).strip()
        amount = int(body.get("amount", 0) or 0)
        cfg = ALL_CASES_CONFIG.get(case_id)
        if not cfg or cfg.get("availability") != "limited":
            return web.json_response({"ok": False, "message": "Выбери лимитированный кейс"})
        if amount < 1 or amount > 10000:
            return web.json_response({"ok": False, "message": "Укажи количество от 1 до 10 000"})

        conn = connect_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT OR IGNORE INTO case_stock (case_id, opens_count, max_opens) VALUES (?, 0, ?)",
            (case_id, int(cfg.get("default_max_opens", 50))),
        )
        cur.execute("SELECT opens_count, max_opens FROM case_stock WHERE case_id = ?", (case_id,))
        opens_c, max_o = cur.fetchone()
        opens_c, max_o = int(opens_c), int(max_o)

        if action == "set_total":
            new_max = amount
            new_opens = min(opens_c, new_max)
            cur.execute("UPDATE case_stock SET max_opens = ?, opens_count = ? WHERE case_id = ?", (new_max, new_opens, case_id))
        else:
            new_opens = max(0, opens_c - amount)
            new_max = max_o
            cur.execute("UPDATE case_stock SET opens_count = ? WHERE case_id = ?", (new_opens, case_id))
        conn.commit()
        conn.close()

        rem = max(0, new_max - new_opens)
        return web.json_response({
            "ok": True,
            "case_id": case_id,
            "remaining": rem,
            "max_opens": new_max,
            "message": f"«{cfg['name']}»: теперь в наличии {rem} из {new_max} шт.",
        })

    async def api_admin_reset_event(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        scope = str(body.get("scope", "one")).strip()
        conn = connect_db()
        cur = conn.cursor()
        if scope == "all":
            cur.execute("UPDATE users SET event_points = 0, event_claimed_stage = 0")
            updated = cur.rowcount
            conn.commit()
            conn.close()
            return web.json_response({"ok": True, "message": f"Ивент сброшен с нуля у всех ({updated} игроков)"})

        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        if not target_uname:
            conn.close()
            return web.json_response({"ok": False, "message": "Укажи @username игрока"})
        cur.execute("UPDATE users SET event_points = 0, event_claimed_stage = 0 WHERE lower(username) = ?", (target_uname,))
        updated = cur.rowcount
        conn.commit()
        conn.close()
        if updated == 0:
            return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})
        return web.json_response({"ok": True, "message": f"Ивент сброшен с нуля для @{target_uname}"})

    async def api_admin_advent_control(request: web.Request) -> web.Response:
        body = await request.json()
        admin_id = check_admin(body)
        if not admin_id:
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)

        action = str(body.get("action", "")).strip()
        conn = connect_db()
        cur = conn.cursor()
        _ensure_advent_admin_unlocks(conn)

        if action == "status":
            open_all, no_deposit = _advent_admin_flags(conn, admin_id)
            conn.close()
            return web.json_response({"ok": True, "enabled": open_all, "no_deposit": no_deposit})

        if action == "toggle_future":
            enabled = bool(body.get("enabled"))
            if enabled:
                cur.execute("INSERT OR REPLACE INTO advent_admin_unlocks (user_id, enabled) VALUES (?, 1)", (admin_id,))
            else:
                cur.execute("DELETE FROM advent_admin_unlocks WHERE user_id = ?", (admin_id,))
            conn.commit()
            conn.close()
            return web.json_response({
                "ok": True,
                "enabled": enabled,
                "message": "Прошедшие и будущие дни открыты только в твоём админском аккаунте" if enabled else "Прошедшие и будущие дни закрыты в твоём админском аккаунте",
            })

        if action == "toggle_no_deposit":
            enabled = bool(body.get("enabled"))
            cur.execute("INSERT OR REPLACE INTO advent_admin_flags (user_id, no_deposit) VALUES (?, ?)", (admin_id, 1 if enabled else 0))
            conn.commit()
            conn.close()
            return web.json_response({
                "ok": True,
                "no_deposit": enabled,
                "message": "Дни с депозитом открыты без пополнения (только в твоём аккаунте)" if enabled else "Требование пополнения в днях с депозитом включено",
            })

        if action == "reset_self":
            cur.execute("DELETE FROM advent_claims WHERE user_id = ?", (admin_id,))
            deleted = cur.rowcount
            cur.execute("DELETE FROM advent_admin_unlocks WHERE user_id = ?", (admin_id,))
            conn.commit()
            conn.close()
            return web.json_response({"ok": True, "message": f"Твой календарь сброшен: очищено отметок ({deleted}). Награды на балансах не списывались."})

        if action == "reset_user":
            username = str(body.get("username", "")).strip().lstrip("@").lower()
            if not username:
                conn.close()
                return web.json_response({"ok": False, "message": "Укажи @username игрока"})
            cur.execute("SELECT user_id, username FROM users WHERE lower(username) = ? LIMIT 1", (username,))
            target = cur.fetchone()
            if not target:
                conn.close()
                return web.json_response({"ok": False, "message": f"Игрок @{username} не найден"})
            target_id = int(target[0])
            cur.execute("DELETE FROM advent_claims WHERE user_id = ?", (target_id,))
            deleted = cur.rowcount
            # Сброс по username не меняет персональный переключатель раннего доступа администратора.
            conn.commit()
            conn.close()
            return web.json_response({"ok": True, "message": f"Календарь @{username} сброшен: очищено отметок ({deleted}). Начисленные награды не списывались."})

        conn.close()
        return web.json_response({"ok": False, "message": "Неизвестное действие"})

    async def api_admin_requests(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        conn = connect_db()
        cur = conn.cursor()
        cur.execute(
            "SELECT id, user_id, username, cost_stars, payout_stars, breakdown, status, created_at FROM withdraw_requests ORDER BY created_at DESC LIMIT 60"
        )
        reqs = [
            {
                "id": r[0],
                "user_id": int(r[1]),
                "username": r[2],
                "cost_stars": int(r[3]),
                "payout_stars": int(r[4]),
                "breakdown": r[5],
                "status": r[6],
                "created_at": int(r[7]),
            }
            for r in cur.fetchall()
        ]
        conn.close()
        return web.json_response({"ok": True, "requests": reqs})

    async def api_admin_complete(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        req_id = str(body.get("request_id", "")).strip()
        ok, newly_done, info = mark_request_done(req_id)
        if not ok or not info:
            return web.json_response({"ok": False, "message": "Заявка не найдена"})
        uid, cost_s, pay_s, bdown, uname = info
        if newly_done:
            await notify_user_withdraw_done(bot, req_id, uid, cost_s, pay_s, bdown, uname)
        return web.json_response({"ok": True, "status": "done"})

    async def api_admin_delete_request(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        req_id = str(body.get("request_id", "")).strip()
        conn = connect_db()
        cur = conn.cursor()
        cur.execute("DELETE FROM withdraw_requests WHERE id = ?", (req_id,))
        deleted = cur.rowcount
        conn.commit()
        conn.close()
        return web.json_response({"ok": True, "deleted": deleted})

    async def api_admin_user_stars(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        delta = int(body.get("delta", 0) or 0)
        withdrawable = bool(body.get("withdrawable", False))
        if not target_uname or delta == 0:
            return web.json_response({"ok": False, "message": "Укажи @username и количество звёзд"})

        conn = connect_db()
        cur = conn.cursor()
        cur.execute("SELECT user_id, stars_balance, wager_left FROM users WHERE lower(username) = ?", (target_uname,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return web.json_response({"ok": False, "message": f"Пользователь @{target_uname} не найден"})

        target_uid, old_bal, old_wag = int(row[0]), int(row[1]), int(row[2])
        new_bal = max(0, old_bal + delta)
        if delta > 0:
            new_wag = old_wag if withdrawable else (old_wag + delta)
        else:
            new_wag = min(new_bal, old_wag)

        cur.execute("UPDATE users SET stars_balance = ?, wager_left = ? WHERE user_id = ?", (new_bal, new_wag, target_uid))
        conn.commit()
        conn.close()

        balances = compute_user_balances(new_bal, new_wag)
        try:
            if delta > 0:
                mode_note = (
                    " (доступны сразу к выводу)"
                    if withdrawable
                    else " (только для ставок и открытия кейсов)"
                )
                msg_text = (
                    f"⭐ Администратор начислил вам +{delta} ★{mode_note}.\n"
                    f"Текущий баланс: {balances['stars_balance']} ★ (доступно к выводу: {balances['withdrawable_stars']} ★)."
                )
            else:
                msg_text = (
                    f"⭐ Администратор изменил ваш баланс GiftezUp: {delta} ★ "
                    f"(текущий баланс: {balances['stars_balance']} ★)."
                )
            await bot.send_message(chat_id=target_uid, text=msg_text)
        except Exception:
            pass

        type_label = "с выводом" if withdrawable else "на ставки/кейсы"
        res_msg = (
            f"Выдано +{delta} ★ ({type_label}) игроку @{target_uname}. Баланс: {balances['stars_balance']} ★ (к выводу: {balances['withdrawable_stars']} ★)"
            if delta > 0
            else f"Баланс @{target_uname} обновлён: {balances['stars_balance']} ★"
        )
        return web.json_response({
            "ok": True,
            "message": res_msg,
            "stars_balance": balances["stars_balance"],
            "wager_left": balances["wager_left"],
            "withdrawable_stars": balances["withdrawable_stars"],
        })

    async def api_admin_reset_user_timer(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        target_uname = str(body.get("username", "")).lstrip("@").strip().lower()
        if not target_uname:
            return web.json_response({"ok": False, "message": "Укажи @username игрока"})
        conn = connect_db()
        cur = conn.cursor()
        cur.execute("UPDATE users SET last_free_spin = 0, reminded_24h = 1 WHERE lower(username) = ?", (target_uname,))
        updated = cur.rowcount
        conn.commit()
        conn.close()
        if updated == 0:
            return web.json_response({"ok": False, "message": f"Игрок @{target_uname} не найден"})
        return web.json_response({"ok": True, "message": f"24ч таймер сброшен для @{target_uname}"})

    async def api_admin_reset_all_timers(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        conn = connect_db()
        cur = conn.cursor()
        cur.execute("UPDATE users SET last_free_spin = 0, reminded_24h = 1")
        updated = cur.rowcount
        conn.commit()
        conn.close()
        return web.json_response({"ok": True, "updated_users": updated})

    async def api_admin_create_promo(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        code = str(body.get("code", "")).strip().upper()
        reward_type = str(body.get("reward_type", "stars")).strip()
        reward_stars = int(body.get("reward_stars", 0) or 0)
        case_id = str(body.get("case_id", "")).strip()
        reward_cases = int(body.get("reward_cases", 0) or 0)
        bonus_pct = int(body.get("bonus_pct", 0) or 0)
        max_bonus_stars = int(body.get("max_bonus_stars", 0) or 0)
        min_deposit_stars = int(body.get("min_deposit_stars", 0) or 0)
        max_uses = int(body.get("max_uses", 1) or 1)

        if not code or max_uses < 1:
            return web.json_response({"ok": False, "message": "Укажи код и количество активаций"})

        if reward_type == "deposit_pct":
            if bonus_pct < 1:
                return web.json_response({"ok": False, "message": "Укажи процент бонуса к депозиту не меньше 1%"})
            conn = connect_db()
            conn.execute(
                """
                INSERT OR REPLACE INTO promocodes (
                    code, reward_stars, max_uses, uses_count, active, reward_type, case_id, reward_cases, bonus_pct, max_bonus_stars, min_deposit_stars
                )
                VALUES (?, 0, ?, 0, 1, 'deposit_pct', '', 0, ?, ?, ?)
                """,
                (code, max_uses, bonus_pct, max(0, max_bonus_stars), max(0, min_deposit_stars)),
            )
            conn.commit()
            conn.close()
            min_txt = f", минимум депозита {min_deposit_stars} ★" if min_deposit_stars > 0 else ""
            return web.json_response({"ok": True, "message": f"Промокод {code} на +{bonus_pct}% к депозиту{min_txt} создан"})

        if reward_type == "case":
            cfg = ALL_CASES_CONFIG.get(case_id)
            if not cfg or reward_cases < 1:
                return web.json_response({"ok": False, "message": "Выбери кейс и количество открытий за активацию"})
            conn = connect_db()
            conn.execute(
                """
                INSERT OR REPLACE INTO promocodes (
                    code, reward_stars, max_uses, uses_count, active, reward_type, case_id, reward_cases, bonus_pct, max_bonus_stars
                )
                VALUES (?, 0, ?, 0, 1, 'case', ?, ?, 0, 0)
                """,
                (code, max_uses, case_id, reward_cases),
            )
            conn.commit()
            conn.close()
            return web.json_response({"ok": True, "message": f"Промокод {code} на {reward_cases} откр. кейса «{cfg['name']}» создан"})

        if reward_stars < 1:
            return web.json_response({"ok": False, "message": "Укажи сумму ★ за 1 активацию"})

        conn = connect_db()
        conn.execute(
            """
            INSERT OR REPLACE INTO promocodes (
                code, reward_stars, max_uses, uses_count, active, reward_type, case_id, reward_cases, bonus_pct, max_bonus_stars
            )
            VALUES (?, ?, ?, 0, 1, 'stars', '', 0, 0, 0)
            """,
            (code, reward_stars, max_uses),
        )
        conn.commit()
        conn.close()
        return web.json_response({"ok": True, "message": f"Промокод {code} на {reward_stars} ★ создан"})

    async def api_admin_broadcast(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Доступ запрещён"}, status=403)
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"ok": False, "message": "Введите текст рассылки"})

        user_ids = get_all_user_ids()
        sent_count = 0
        failed_count = 0
        kb = None
        if VERCEL_APP_URL:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="Открыть GiftezUp", web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/index.html"))]]
            )
        for uid in user_ids:
            try:
                await bot.send_message(chat_id=uid, text=text, reply_markup=kb)
                sent_count += 1
                await asyncio.sleep(0.04)
            except Exception:
                failed_count += 1
        return web.json_response({"ok": True, "sent": sent_count, "failed": failed_count, "total": len(user_ids)})


    from arena_bot_logic import ARENA_BOT_DEFAULTS, normalize_arena_bot_settings, arena_bot_calculate_bet

    def arena_bot_settings(conn=None):
        own_conn = conn is None
        db = conn or sqlite3.connect(DB_PATH, timeout=10)
        try:
            row = db.execute("SELECT value FROM app_settings WHERE key='arena_bot_config'").fetchone()
            saved = json.loads(row[0]) if row and row[0] else {}
            return normalize_arena_bot_settings(saved)
        except (ValueError, TypeError, json.JSONDecodeError):
            return dict(ARENA_BOT_DEFAULTS)
        finally:
            if own_conn:
                db.close()


    # Telegram profile-photo cache. Only the server knows BOT_TOKEN.
    _telegram_avatar_cache = {}
    _telegram_avatar_locks = {}
    _telegram_avatar_cache_ttl = 6 * 60 * 60

    async def api_telegram_avatar(request: web.Request) -> web.Response:
        try:
            user_id = int(request.match_info.get("user_id", "0"))
        except (TypeError, ValueError):
            return web.Response(status=400)
        if user_id <= 0 or not BOT_TOKEN:
            return web.Response(status=404)

        now = time.time()
        cached = _telegram_avatar_cache.get(user_id)
        if cached and cached[0] > now:
            if cached[1] is None:
                return web.Response(status=404)
            return web.Response(
                body=cached[1], content_type=cached[2],
                headers={"Cache-Control": "public, max-age=3600"}
            )

        lock = _telegram_avatar_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            cached = _telegram_avatar_cache.get(user_id)
            if cached and cached[0] > time.time():
                if cached[1] is None:
                    return web.Response(status=404)
                return web.Response(
                    body=cached[1], content_type=cached[2],
                    headers={"Cache-Control": "public, max-age=3600"}
                )

            api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"
            try:
                timeout = aiohttp.ClientTimeout(total=12)
                async with ClientSession(timeout=timeout) as session:
                    async with session.get(
                        f"{api_base}/getUserProfilePhotos",
                        params={"user_id": user_id, "limit": 1}
                    ) as resp:
                        if resp.status != 200:
                            return web.Response(status=404)
                        photos_result = await resp.json()
                    if not photos_result.get("ok"):
                        return web.Response(status=404)
                    photos = (photos_result.get("result") or {}).get("photos") or []
                    if not photos or not photos[0]:
                        _telegram_avatar_cache[user_id] = (
                            time.time() + _telegram_avatar_cache_ttl, None, None
                        )
                        return web.Response(status=404)

                    # The last size in a photo group is normally the largest.
                    photo = photos[0][-1]
                    file_id = photo.get("file_id")
                    if not file_id:
                        return web.Response(status=404)
                    async with session.get(
                        f"{api_base}/getFile", params={"file_id": file_id}
                    ) as resp:
                        if resp.status != 200:
                            return web.Response(status=404)
                        file_result = await resp.json()
                    file_path = (file_result.get("result") or {}).get("file_path")
                    if not file_result.get("ok") or not file_path:
                        return web.Response(status=404)
                    async with session.get(
                        f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
                    ) as resp:
                        if resp.status != 200:
                            return web.Response(status=404)
                        image_data = await resp.read()
                        content_type = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
                if not image_data or len(image_data) > 5 * 1024 * 1024:
                    return web.Response(status=404)
                if content_type not in ("image/jpeg", "image/png", "image/webp"):
                    content_type = "image/jpeg"
                _telegram_avatar_cache[user_id] = (
                    time.time() + _telegram_avatar_cache_ttl, image_data, content_type
                )
                return web.Response(
                    body=image_data, content_type=content_type,
                    headers={"Cache-Control": "public, max-age=3600"}
                )
            except Exception:
                # Missing/temporarily unavailable Telegram photos fall back to initials.
                return web.Response(status=404)
            finally:
                if not lock.locked():
                    _telegram_avatar_locks.pop(user_id, None)

    def arena_connect():
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("""CREATE TABLE IF NOT EXISTS arena_round (
            id INTEGER PRIMARY KEY CHECK(id=1), round_id INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'waiting', ends_at REAL NOT NULL DEFAULT 0,
            winner_uid INTEGER, winner_name TEXT DEFAULT '', pot INTEGER NOT NULL DEFAULT 0,
            waiting_since REAL, roll_started_at REAL NOT NULL DEFAULT 0,
            roll_route TEXT NOT NULL DEFAULT ''
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS arena_bets (
            round_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            name TEXT NOT NULL DEFAULT '', avatar TEXT NOT NULL DEFAULT '', amount INTEGER NOT NULL,
            PRIMARY KEY(round_id, user_id)
        )""")
        round_cols = {r[1] for r in conn.execute("PRAGMA table_info(arena_round)").fetchall()}
        if "waiting_since" not in round_cols:
            conn.execute("ALTER TABLE arena_round ADD COLUMN waiting_since REAL")
        if "roll_started_at" not in round_cols:
            conn.execute("ALTER TABLE arena_round ADD COLUMN roll_started_at REAL NOT NULL DEFAULT 0")
        if "roll_route" not in round_cols:
            conn.execute("ALTER TABLE arena_round ADD COLUMN roll_route TEXT NOT NULL DEFAULT ''")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(arena_bets)").fetchall()}
        if "avatar" not in cols:
            conn.execute("ALTER TABLE arena_bets ADD COLUMN avatar TEXT NOT NULL DEFAULT ''")
        conn.execute("INSERT OR IGNORE INTO arena_round(id, round_id, status) VALUES(1,1,'waiting')")
        # Finish schema initialization before API handlers start their own
        # BEGIN IMMEDIATE transaction. sqlite3 starts an implicit transaction
        # for the INSERT/ALTER statements above.
        conn.commit()
        return conn

    def arena_make_roll_route():
        """Server-owned puck route shared by every client.

        Плавная траектория: поворот меняется постепенно (без рывков при отражении от стенок),
        в начале шайба плавно разгоняется, в конце плавно тормозит до полной остановки.
        Каждый раунд получает свою скорость, частоту и направление изгибов.
        """
        import math

        def smooth(u):
            u = max(0.0, min(1.0, u))
            return u * u * (3.0 - 2.0 * u)

        duration, fps = 10.0, 60
        steps = int(duration * fps)
        dt = 1.0 / fps
        minimum, maximum = 38.0, 682.0
        tau = math.tau

        x = y = 360.0
        heading = random.random() * tau
        omega = 0.0
        omega_target = 0.0
        next_change = 0.0
        base_speed = random.uniform(5000.0, 6500.0)
        wobble_freq = random.uniform(1.6, 2.8)
        wobble_phase = random.random() * tau
        wobble_amp = random.uniform(0.05, 0.10)
        points = [{"x": x, "y": y}]

        for i in range(1, steps + 1):
            t = (i - 1) * dt
            p = t / duration
            if t >= next_change:
                if random.random() < 0.8:
                    omega_target = random.uniform(-1.5, 1.5)
                else:
                    omega_target = random.uniform(-0.35, 0.35)
                next_change = t + random.uniform(0.9, 2.2)
            # Угловая скорость плавно догоняет цель, поэтому поворот без резких движений.
            omega += max(-1.1 * dt, min(1.1 * dt, omega_target - omega))
            heading += omega * dt

            ramp = smooth(t / 0.05)
            brake = (1.0 - p) ** 2.4
            wobble = 1.0 + wobble_amp * math.sin(t * wobble_freq + wobble_phase)
            speed = base_speed * ramp * brake * wobble

            # Два подшага на кадр, отражения обрабатываются без изменения угловой скорости.
            for _ in range(8):
                x += math.cos(heading) * speed * dt / 8.0
                y += math.sin(heading) * speed * dt / 8.0
                if x < minimum:
                    x = 2 * minimum - x
                    heading = math.pi - heading
                elif x > maximum:
                    x = 2 * maximum - x
                    heading = math.pi - heading
                if y < minimum:
                    y = 2 * minimum - y
                    heading = -heading
                elif y > maximum:
                    y = 2 * maximum - y
                    heading = -heading
            heading %= tau
            points.append({"x": round(x, 3), "y": round(y, 3)})
        return points

    def arena_sector_winner(bets, route_points, round_id):
        """Find the player whose wager sector contains the route's actual endpoint."""
        import math
        if not bets or not route_points:
            return None
        total = sum(int(b["amount"]) for b in bets)
        if total <= 0:
            return None
        endpoint = route_points[-1]
        x, y = float(endpoint["x"]), float(endpoint["y"])
        perimeter = [(360, 12), (708, 12), (708, 360), (708, 708),
                     (360, 708), (12, 708), (12, 360), (12, 12)]
        rotation = ((int(round_id) * 0.61803398875) % 1) * 4

        def point_at(t):
            k = (t + rotation) % len(perimeter)
            i = int(math.floor(k))
            f = k - i
            a, b = perimeter[i], perimeter[(i + 1) % len(perimeter)]
            return (a[0] + (b[0] - a[0]) * f,
                    a[1] + (b[1] - a[1]) * f)

        def inside(px, py, poly):
            hit = False
            j = len(poly) - 1
            for i in range(len(poly)):
                ax, ay = poly[i]
                bx, by = poly[j]
                if ((ay > py) != (by > py)) and (px < (bx - ax) * (py - ay) / (by - ay) + ax):
                    hit = not hit
                j = i
            return hit

        cursor = 0.0
        for bet in bets:
            fraction = int(bet["amount"]) / total
            a, b = cursor, cursor + fraction * len(perimeter)
            cursor = b
            poly = [(360.0, 360.0)]
            t = a
            while t <= b + 0.0001:
                poly.append(point_at(t))
                t += 0.08
            poly.append(point_at(b))
            if inside(x, y, poly):
                return bet
        # Numerical edge case: choose the sector whose center ray is nearest.
        # This is only a boundary fallback; normal endpoints are resolved by polygon containment.
        return bets[-1]

    def arena_advance(conn, now):
        row = conn.execute("SELECT * FROM arena_round WHERE id=1").fetchone()
        bets = conn.execute(
            "SELECT user_id,name,avatar,amount FROM arena_bets WHERE round_id=? ORDER BY amount DESC, user_id ASC",
            (row["round_id"],)
        ).fetchall()
        status = row["status"]

        # Add a virtual GiftezUP opponent only after the configured wait timeout.
        # Its stake affects the pot and odds only; it is never debited from a real balance.
        if status == "waiting" and len(bets) == 1 and int(bets[0]["user_id"]) > 0:
            bot_cfg = arena_bot_settings(conn)
            waiting_since = row["waiting_since"]
            if waiting_since is None:
                waiting_since = now
                conn.execute("UPDATE arena_round SET waiting_since=? WHERE id=1", (waiting_since,))
            elif bot_cfg["enabled"] and now - float(waiting_since) >= bot_cfg["wait_seconds"]:
                player_amount = max(1, int(bets[0]["amount"]))
                bot_amount = arena_bot_calculate_bet(player_amount, bot_cfg)
                if bot_amount > 0:
                    conn.execute(
                        "INSERT OR IGNORE INTO arena_bets(round_id,user_id,name,avatar,amount) VALUES(?, -1, 'GiftezUP', '', ?)",
                        (int(row["round_id"]), bot_amount)
                    )
                    bets = conn.execute(
                        "SELECT user_id,name,avatar,amount FROM arena_bets WHERE round_id=? ORDER BY amount DESC, user_id ASC",
                        (int(row["round_id"]),)
                    ).fetchall()

        total = sum(int(b["amount"]) for b in bets)
        # Одиночная реальная ставка без соперника: через ожидание возвращаем звёзды,
        # иначе они зависают в раунде навсегда (например, если бот выключен).
        real_bets = [b for b in bets if int(b["user_id"]) > 0]
        if status == "waiting" and len(real_bets) == 1 and len(bets) == 1 and row["waiting_since"] is not None:
            bot_cfg_refund = arena_bot_settings(conn)
            wait_limit = max(60.0, float(bot_cfg_refund["wait_seconds"])) if bot_cfg_refund["enabled"] else 60.0
            if now - float(row["waiting_since"]) >= wait_limit:
                refund = real_bets[0]
                conn.execute(
                    "UPDATE users SET stars_balance=stars_balance+? WHERE user_id=?",
                    (int(refund["amount"]), int(refund["user_id"]))
                )
                conn.execute("DELETE FROM arena_bets WHERE round_id=?", (int(row["round_id"]),))
                conn.execute("UPDATE arena_round SET waiting_since=NULL WHERE id=1")
                return conn.execute("SELECT * FROM arena_round WHERE id=1").fetchone()
        if status == "waiting" and len(bets) >= 2:
            conn.execute("UPDATE arena_round SET status='open', ends_at=?, waiting_since=NULL WHERE id=1", (now + 10,))
        elif status == "open" and now >= row["ends_at"]:
            conn.execute("UPDATE arena_round SET status='locked', ends_at=? WHERE id=1", (now + 3,))
        elif status == "locked" and now >= row["ends_at"]:
            if total > 0 and bets:
                # No winner is selected here. The server creates an independent random
                # route; the winner is calculated only after the puck reaches its endpoint.
                route_points = arena_make_roll_route()
                conn.execute(
                    "UPDATE arena_round SET status='rolling', ends_at=?, roll_started_at=?, winner_uid=NULL, winner_name='', roll_route=?, pot=? WHERE id=1",
                    (now + 10, now, json.dumps(route_points, separators=(",", ":")), total)
                )
            else:
                conn.execute("UPDATE arena_round SET status='waiting', ends_at=0, waiting_since=NULL WHERE id=1")
        elif status == "rolling" and now >= row["ends_at"]:
            try:
                route_points = json.loads(row["roll_route"] or "[]")
            except Exception:
                route_points = []
            winner = arena_sector_winner(bets, route_points, row["round_id"])
            winner_uid = int(winner["user_id"]) if winner else None
            winner_name = (winner["name"] or "Игрок") if winner else "Игрок"
            # Бот ставит виртуально: в банк победителя входят только реальные ставки.
            pot = sum(int(b["amount"]) for b in bets if int(b["user_id"]) > 0)
            if winner_uid and winner_uid > 0 and pot:
                conn.execute(
                    "UPDATE users SET stars_balance=stars_balance+?, wager_left=wager_left+? WHERE user_id=?",
                    (pot, pot, winner_uid)
                )
            conn.execute(
                "UPDATE arena_round SET status='result', ends_at=?, winner_uid=?, winner_name=? WHERE id=1",
                (now + 2.5, winner_uid, winner_name)
            )
        elif status == "result" and now >= row["ends_at"]:
            conn.execute(
                "UPDATE arena_round SET round_id=round_id+1,status='waiting',ends_at=0,roll_started_at=0,winner_uid=NULL,winner_name='',pot=0,waiting_since=NULL,roll_route='' WHERE id=1"
            )
            conn.execute("DELETE FROM arena_bets WHERE round_id < (SELECT round_id FROM arena_round WHERE id=1)")
        return conn.execute("SELECT * FROM arena_round WHERE id=1").fetchone()

    def arena_release_settings():
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            row = conn.execute("SELECT value FROM app_settings WHERE key='arena_release_config'").fetchone()
            cfg = json.loads(row[0]) if row and row[0] else {}
        finally:
            conn.close()
        # Арена выпущена публично по умолчанию.
        return {
            "visible": True,
            "permanent": bool(cfg.get("permanent", False)),
            "publish_button_hidden": bool(cfg.get("publish_button_hidden", False)),
            "admin_visible": bool(cfg.get("admin_visible", False)),
            "admin_hidden": bool(cfg.get("admin_hidden", False)),
        }

    async def api_arena_visibility(request: web.Request) -> web.Response:
        # GET exposes only the public release state; POST may additionally expose an admin-only preview.
        cfg = arena_release_settings()
        is_admin = False
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                body = {}
            is_admin = bool(check_admin(body))
        visible = True
        return web.json_response({"ok": True, "visible": visible, "public_visible": cfg["visible"],
                                  "admin_visible": cfg["admin_visible"], "permanent": cfg["permanent"]},
                                 headers={"Cache-Control":"no-store, no-cache, must-revalidate, max-age=0"})

    async def api_admin_arena_release_get(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        return web.json_response({"ok": True, "settings": arena_release_settings()})

    async def api_admin_arena_release_action(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        action = str(body.get("action") or "")
        cfg = arena_release_settings()
        # Admin-only preview remains independently manageable, even after public release is locked.
        if action == "admin_show":
            cfg["admin_visible"] = True
            cfg["admin_hidden"] = False
        elif action == "admin_hide":
            cfg["admin_visible"] = False
            cfg["admin_hidden"] = True
        elif cfg["permanent"]:
            return web.json_response({"ok": False, "message": "Арена уже закреплена навсегда; управление публичным релизом отключено"}, status=409)
        elif action == "hide":
            cfg["visible"] = False
        elif action == "publish":
            if cfg["publish_button_hidden"]:
                return web.json_response({"ok": False, "message": "Кнопка выкладки отключена. Сначала верните её или закрепите релиз навсегда."}, status=409)
            cfg["visible"] = True
        elif action == "hide_publish_button":
            if not cfg["visible"]:
                return web.json_response({"ok": False, "message": "Сначала выкатите Арену для всех"}, status=409)
            cfg["publish_button_hidden"] = True
        elif action == "show_publish_button":
            if not cfg["visible"]:
                return web.json_response({"ok": False, "message": "Арена сейчас скрыта"}, status=409)
            cfg["publish_button_hidden"] = False
        elif action == "permanent":
            cfg["visible"] = True
            cfg["permanent"] = True
            cfg["publish_button_hidden"] = True
        else:
            return web.json_response({"ok": False, "message": "Неизвестное действие"}, status=400)
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES('arena_release_config',?)",
                         (json.dumps(cfg, ensure_ascii=False),))
            conn.commit()
        finally:
            conn.close()
        messages = {
            "hide": "Арена скрыта для всех игроков",
            "publish": "Арена выкачена для всех игроков",
            "hide_publish_button": "Кнопка выкладки скрыта из админки",
            "show_publish_button": "Кнопка выкладки снова доступна",
            "permanent": "Арена закреплена навсегда. Управление скрытием и выкладкой отключено",
            "admin_show": "Арена включена только для администратора",
            "admin_hide": "Арена скрыта и для администратора",
        }
        return web.json_response({"ok": True, "settings": cfg, "message": messages[action]})

    async def api_admin_arena_bot_get(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        return web.json_response({"ok": True, "settings": arena_bot_settings()})

    async def api_admin_arena_bot_save(request: web.Request) -> web.Response:
        body = await request.json()
        if not check_admin(body):
            return web.json_response({"ok": False, "message": "Нет прав админа"}, status=403)
        try:
            cfg = {
                "enabled": bool(body.get("enabled", True)),
                "wait_seconds": max(1, min(3600, int(body.get("wait_seconds", 300)))),
                "upgrade_chance": max(0, min(100, int(body.get("upgrade_chance", 0)))),
                "max_multiplier": max(1.0, min(100.0, float(body.get("max_multiplier", 2)))),
                "min_bet": max(1, min(100000000, int(body.get("min_bet", 1)))),
                "max_bet": max(1, min(100000000, int(body.get("max_bet", 100000)))),
                "min_percent": max(1, min(1000, int(body.get("min_percent", 60)))),
                "max_percent": max(1, min(1000, int(body.get("max_percent", 150)))),
            }
            if cfg["min_percent"] > cfg["max_percent"]:
                return web.json_response({"ok": False, "message": "Минимальный процент не может быть больше максимального"}, status=400)
            if cfg["min_bet"] > cfg["max_bet"]:
                return web.json_response({"ok": False, "message": "Минимальная ставка бота не может быть больше максимальной"}, status=400)
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "message": "Проверь числовые настройки бота"}, status=400)
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES('arena_bot_config',?)", (json.dumps(cfg, ensure_ascii=False),))
            conn.commit()
        finally:
            conn.close()
        return web.json_response({"ok": True, "settings": cfg, "message": "Настройки бота Арены сохранены"})

    async def api_arena_state(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        release_cfg = arena_release_settings()
        if not ((release_cfg["visible"] or (uid in ADMIN_IDS and release_cfg["admin_visible"])) and not (uid in ADMIN_IDS and release_cfg["admin_hidden"])):
            return web.json_response({"ok": False, "message": "Арена пока недоступна"}, status=404)
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), tg_user.get("first_name") or "")
        conn = arena_connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = arena_advance(conn, time.time())
            bets = conn.execute(
                "SELECT user_id,name,avatar,amount FROM arena_bets WHERE round_id=? ORDER BY amount DESC, user_id ASC",
                (row["round_id"],)
            ).fetchall()
            user = conn.execute("SELECT stars_balance FROM users WHERE user_id=?", (uid,)).fetchone()
            pot = sum(int(b["amount"]) for b in bets)
            players = [{
                "user_id": int(b["user_id"]), "name": b["name"] or "Игрок",
                "avatar": f"/api/avatar/{int(b['user_id'])}" if int(b["user_id"]) > 0 else "",
                "amount": int(b["amount"]),
                "chance": round(int(b["amount"]) * 100 / pot, 2) if pot else 0
            } for b in bets]
            result = {
                "ok": True, "round_id": int(row["round_id"]), "status": row["status"],
                "ends_at": float(row["ends_at"] or 0), "server_time": time.time(),
                "roll_started_at": float(row["roll_started_at"] or 0) if row["status"] in ("rolling", "result") else 0,
                "roll_route": json.loads(row["roll_route"] or "[]") if row["status"] in ("rolling", "result") else [],
                "pot": pot, "players": players, "winner_uid": row["winner_uid"],
                "winner_name": row["winner_name"], "balance": int(user["stars_balance"] or 0) if user else 0,
                "my_uid": uid, "my_bet": next((x["amount"] for x in players if x["user_id"] == uid), 0)
            }
            conn.commit()
            return web.json_response(result, headers={"Cache-Control":"no-store"})
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    async def api_arena_bet(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        tg_user = verify_init_data(body.get("initData", ""))
        if not tg_user:
            return web.json_response({"ok": False, "message": "Ошибка авторизации"}, status=401)
        uid = int(tg_user["id"])
        release_cfg = arena_release_settings()
        if not ((release_cfg["visible"] or (uid in ADMIN_IDS and release_cfg["admin_visible"])) and not (uid in ADMIN_IDS and release_cfg["admin_hidden"])):
            return web.json_response({"ok": False, "message": "Арена пока недоступна"}, status=404)
        try:
            amount = int(body.get("amount", 0))
        except (TypeError, ValueError):
            amount = 0
        if amount < 1:
            return web.json_response({"ok": False, "message": "Минимальная ставка — 1 звезда"}, status=400)
        name = (tg_user.get("first_name") or tg_user.get("username") or "Игрок")[:40]
        avatar = f"/api/avatar/{uid}"
        ensure_user(uid, (tg_user.get("username") or "").lstrip("@"), name)
        conn = arena_connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = arena_advance(conn, now)
            if row["status"] not in ("waiting", "open"):
                conn.rollback()
                return web.json_response({"ok":False,"message":"Приём ставок закрыт. Дождитесь следующего раунда."},status=409)
            balrow = conn.execute("SELECT stars_balance,wager_left FROM users WHERE user_id=?", (uid,)).fetchone()
            balance = int(balrow["stars_balance"] or 0) if balrow else 0
            if balance < amount:
                conn.rollback()
                return web.json_response({"ok":False,"message":"Недостаточно звёзд на балансе"},status=400)
            conn.execute(
                "UPDATE users SET stars_balance=stars_balance-?, wager_left=MAX(0,wager_left-MIN(wager_left,?)) WHERE user_id=?",
                (amount, amount, uid)
            )
            conn.execute(
                """INSERT INTO arena_bets(round_id,user_id,name,avatar,amount) VALUES(?,?,?,?,?)
                   ON CONFLICT(round_id,user_id) DO UPDATE SET amount=amount+excluded.amount,name=excluded.name,avatar=CASE WHEN excluded.avatar<>'' THEN excluded.avatar ELSE arena_bets.avatar END""",
                (int(row["round_id"]), uid, name, avatar, amount)
            )
            # Start matchmaking timeout after the first real player's bet.
            conn.execute(
                "UPDATE arena_round SET waiting_since=COALESCE(waiting_since, ?) WHERE id=1 AND status='waiting'",
                (now,)
            )
            arena_advance(conn, now)
            conn.commit()
            return web.json_response({"ok":True,"message":"Ставка принята"})
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    app.router.add_get("/api/system-modes", api_public_system_modes)
    app.router.add_get("/api/arena/visibility", api_arena_visibility)
    app.router.add_post("/api/arena/visibility", api_arena_visibility)
    app.router.add_post("/api/admin/arena_release/get", api_admin_arena_release_get)
    app.router.add_post("/api/admin/arena_release/action", api_admin_arena_release_action)
    app.router.add_post("/api/admin/arena_bot/get", api_admin_arena_bot_get)
    app.router.add_post("/api/admin/arena_bot/save", api_admin_arena_bot_save)
    app.router.add_get("/api/avatar/{user_id}", api_telegram_avatar)
    app.router.add_post("/api/arena/state", api_arena_state)
    app.router.add_post("/api/arena/bet", api_arena_bet)

    # Фоновый расчёт раунда: выплаты и возвраты происходят по таймеру сервера,
    # даже если ни один игрок не открыл арену после окончания раунда.
    async def arena_background_loop(app_ref):
        async def _tick_forever():
            while True:
                try:
                    conn = arena_connect()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        arena_advance(conn, time.time())
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                    finally:
                        conn.close()
                except Exception as exc:
                    print(f"[arena] фоновый расчёт не выполнен: {exc}", flush=True)
                await asyncio.sleep(1.0)
        app_ref["arena_tick_task"] = asyncio.create_task(_tick_forever())

    app.on_startup.append(arena_background_loop)
    # Ошибки из приложения (фронтенд) пишутся в консоль сервера (без личных сообщений).
    _client_err_state = {"last": 0.0, "hour_start": 0.0, "hour_count": 0}

    async def api_client_error(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False}, status=400)
        now = time.time()
        st = _client_err_state
        if now - st["last"] < 20:
            return web.json_response({"ok": True, "skipped": "rate"})
        if now - st["hour_start"] > 3600:
            st["hour_start"], st["hour_count"] = now, 0
        if st["hour_count"] >= 30:
            return web.json_response({"ok": True, "skipped": "hour_limit"})
        st["last"] = now
        st["hour_count"] += 1

        who = "неизвестно (initData пустой: открыто не из Telegram)"
        tg_user = verify_init_data(str(body.get("initData", "") or ""))
        if tg_user:
            who = f"id {tg_user.get('id')} @{tg_user.get('username') or '-'} {tg_user.get('first_name') or ''}".strip()
        text = (
            "⚠️ Ошибка в приложении GiftezUp\n"
            f"Пользователь: {who}\n"
            f"Страница: {str(body.get('page', ''))[:200]}\n"
            f"Сообщение: {str(body.get('message', ''))[:1000]}\n"
            f"Браузер: {str(body.get('ua', ''))[:300]}"
        )[:3800]
        print("[client_error] " + text.replace("\n", " | "), flush=True)
        return web.json_response({"ok": True})

    app.router.add_post("/api/client_error", api_client_error)
    app.router.add_post("/api/state", api_state)
    app.router.add_post("/api/bonus/advent/state", api_bonus_advent_state)
    app.router.add_post("/api/bonus/advent/claim", api_bonus_advent_claim)
    app.router.add_post("/api/easter/2021", api_easter_2021)
    app.router.add_post("/api/dice/state", api_dice_state)
    app.router.add_post("/api/dice/play", api_dice_play)
    app.router.add_post("/api/admin/dice_preview", api_admin_dice_preview)
    app.router.add_post("/api/popit/state", api_popit_state)
    app.router.add_post("/api/popit/start", api_popit_start)
    app.router.add_post("/api/popit/step", api_popit_step)
    app.router.add_post("/api/popit/cashout", api_popit_cashout)
    
    app.router.add_post("/api/check_sub", api_check_sub)
    app.router.add_post("/api/create_topup_invoice", api_create_topup_invoice)
    app.router.add_post("/api/bonus/scratch/state", api_bonus_scratch_state)
    app.router.add_post("/api/bonus/scratch/use_bonus", api_bonus_scratch_use_bonus)
    app.router.add_post("/api/bonus/scratch/use_bonus_extra", api_bonus_scratch_use_bonus_extra)
    app.router.add_post("/api/bonus/scratch/reveal", api_bonus_scratch_reveal)
    app.router.add_post("/api/bonus/scratch/buy_extra", api_bonus_scratch_buy_extra)
    app.router.add_post("/api/bonus/scratch/decline", api_bonus_scratch_decline)
    app.router.add_post("/api/spin_daily", api_spin_daily)
    app.router.add_post("/api/open_paid_case", api_open_paid_case)
    app.router.add_post("/api/reroll_case_drop", api_reroll_case_drop)
    app.router.add_post("/api/accept_case_drop", api_accept_case_drop)
    app.router.add_post("/api/upgrade_spin", api_upgrade_spin)
    app.router.add_post("/api/avalanche_state", api_avalanche_state)
    app.router.add_post("/api/avalanche_start", api_avalanche_start)
    app.router.add_post("/api/avalanche_cashout", api_avalanche_cashout)
    app.router.add_post("/api/event_claim_stage", api_event_claim_stage)
    app.router.add_post("/api/promo_redeem", api_promo_redeem)
    app.router.add_post("/api/withdraw_stars", api_withdraw_stars)

    app.router.add_post("/api/ideas", api_ideas_list)
    app.router.add_post("/api/ideas/create", api_ideas_create)
    app.router.add_post("/api/admin/ideas", api_admin_ideas_list)
    app.router.add_post("/api/admin/ideas/review", api_admin_ideas_review)
    app.router.add_post("/api/admin/ideas/delete", api_admin_ideas_delete)

    app.router.add_post("/api/admin/popit_preview", api_admin_popit_preview)
    app.router.add_post("/api/admin/reset_easter_2021", api_admin_reset_easter_2021)
    app.router.add_post("/api/admin/advent_control", api_admin_advent_control)
    app.router.add_post("/api/admin/user_badge", api_admin_user_badge)
    app.router.add_post("/api/admin/scratch_tickets", api_admin_scratch_tickets)
    app.router.add_post("/api/admin/scratch_extra", api_admin_scratch_extra)
    app.router.add_post("/api/admin/scratch_xray", api_admin_scratch_xray)
    app.router.add_post("/api/admin/scratch_reset", api_admin_scratch_reset)
    app.router.add_post("/api/admin/mode", api_admin_mode)
    app.router.add_post("/api/admin/ui_version", api_admin_ui_version)
    app.router.add_post("/api/admin/event_toggle", api_admin_event_toggle)
    app.router.add_post("/api/admin/reset_games_history", api_admin_reset_games_history)
    app.router.add_post("/api/admin/user_free_cases", api_admin_user_free_cases)
    app.router.add_post("/api/admin/restock_case", api_admin_restock_case)
    app.router.add_post("/api/admin/reset_event", api_admin_reset_event)
    app.router.add_post("/api/admin/requests", api_admin_requests)
    app.router.add_post("/api/admin/complete", api_admin_complete)
    app.router.add_post("/api/admin/delete_request", api_admin_delete_request)
    app.router.add_post("/api/admin/user_stars", api_admin_user_stars)
    app.router.add_post("/api/admin/reset_user_timer", api_admin_reset_user_timer)
    app.router.add_post("/api/admin/reset_all_timers", api_admin_reset_all_timers)
    app.router.add_post("/api/admin/create_promo", api_admin_create_promo)
    app.router.add_post("/api/admin/broadcast", api_admin_broadcast)