import asyncio
import html
import sqlite3
import sys
import time
import os

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)
from aiohttp import web
from aiogram.utils.backoff import BackoffConfig

from api_routes import (
    format_idea_eta_human,
    notify_user_idea_reviewed,
    notify_user_withdraw_done,
    register_api_routes,
)
from config import (
    ADMIN_IDS,
    BOT_TOKEN,
    CHANNEL_USERNAME,
    COOLDOWN_SEC,
    DB_PATH,
    PORT,
    VERCEL_APP_URL,
)
from db import (
    ensure_user,
    connect_db,
    get_idea_by_id,
    get_system_modes,
    init_db,
    mark_request_done,
    normalize_idea_eta,
    review_user_idea,
    set_system_mode,
    set_ui_version,
)
from game_logic import scratch_grant_extra_attempt_in_db

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
_polling_lock_file = None
_polling_lock_handle = None


def acquire_polling_lock() -> bool:
    """Only one long-polling process may use this bot token on a shared disk."""
    global _polling_lock_file, _polling_lock_handle
    try:
        import fcntl  # Linux deployment
        _polling_lock_file = f"{DB_PATH}.polling.lock"
        _polling_lock_handle = open(_polling_lock_file, "a+")
        fcntl.flock(_polling_lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _polling_lock_handle.write(str(os.getpid()))
        _polling_lock_handle.flush()
        return True
    except (ImportError, OSError):
        if _polling_lock_handle:
            try:
                _polling_lock_handle.close()
            except Exception:
                pass
        _polling_lock_handle = None
        return False


def release_polling_lock() -> None:
    global _polling_lock_handle
    if _polling_lock_handle:
        try:
            import fcntl
            fcntl.flock(_polling_lock_handle.fileno(), fcntl.LOCK_UN)
            _polling_lock_handle.close()
        except Exception:
            pass
        _polling_lock_handle = None


class IdeaModerationStates(StatesGroup):
    waiting_stars_amount = State()
    waiting_reject_reason = State()


@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Cache-Control, Pragma"
    return resp


def build_admin_kb(modes: dict) -> InlineKeyboardMarkup:
    rows = []
    if VERCEL_APP_URL:
        rows.append([
            InlineKeyboardButton(text="💡 Идеи игроков", web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/admin_ideas.html")),
            InlineKeyboardButton(text="Открыть WebApp", web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/index.html")),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def reminder_worker() -> None:
    while True:
        try:
            now = int(time.time())
            conn = connect_db()
            cur = conn.cursor()
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE last_free_spin > 0
                  AND (? - last_free_spin) >= ?
                  AND reminded_24h = 0
                """,
                (now, COOLDOWN_SEC),
            )
            rows = cur.fetchall()
            conn.close()

            for (uid,) in rows:
                try:
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [InlineKeyboardButton(text="Открыть GiftezUp", web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/index.html"))]
                        ]
                    )
                    await bot.send_message(
                        chat_id=uid,
                        text="Ежедневный бесплатный кейс в GiftezUp снова доступен!",
                        reply_markup=kb,
                    )
                    c2 = connect_db()
                    c2.execute("UPDATE users SET reminded_24h = 1 WHERE user_id = ?", (uid,))
                    c2.commit()
                    c2.close()
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(30)


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    u = message.from_user
    ensure_user(u.id, u.username or "", u.first_name or "")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть GiftezUp", web_app=WebAppInfo(url=f"{VERCEL_APP_URL}/index.html"))],
            [InlineKeyboardButton(text="Подписаться на канал", url=f"https://t.me/{(CHANNEL_USERNAME or '').lstrip('@')}")],
        ]
    )
    await message.answer(
        f"Привет, {u.first_name or 'игрок'}!\n"
        f"Добро пожаловать в GiftezUp — открывай кейсы, прокачивай звёзды в апгрейдере и выводи награды.\n"
        f"Не забудь подписаться на @{(CHANNEL_USERNAME or '').lstrip('@')}.",
        reply_markup=kb,
    )


@dp.message(Command("cancel"))
async def cmd_cancel_fsm(message: Message, state: FSMContext) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    cur = await state.get_state()
    if cur:
        await state.clear()
        await message.answer("Действие отменено.")


@dp.message(Command("maint"))
async def cmd_toggle_maint(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    cur_modes = get_system_modes()
    new_modes = set_system_mode("maintenance", not cur_modes["maintenance"])
    await message.answer(f"Техработы: {'ВКЛ' if new_modes['maintenance'] else 'ВЫКЛ'}")


@dp.message(Command("update"))
async def cmd_toggle_update(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    cur_modes = get_system_modes()
    new_modes = set_system_mode("update", not cur_modes["update"])
    await message.answer(f"Режим обновления: {'ВКЛ' if new_modes['update'] else 'ВЫКЛ'}")


@dp.message(Command("unlock"))
async def cmd_unlock_all(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    set_system_mode("maintenance", False)
    set_system_mode("update", False)
    await message.answer("✅ Все ограничения сняты: Техработы ВЫКЛ, Обновление ВЫКЛ.")


@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    modes = get_system_modes()
    await message.answer(
        "⚙️ Панель администратора GiftezUp.\nИнтерфейс: <b>v2</b> для всех пользователей.",
        parse_mode="HTML",
        reply_markup=build_admin_kb(modes),
    )

    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, user_id, username, cost_stars, payout_stars, breakdown FROM withdraw_requests WHERE status = 'processing' ORDER BY created_at DESC LIMIT 20"
    )
    rows = cur.fetchall()
    conn.close()

    if not rows:
        await message.answer("Активных заявок на вывод в обработке нет.")
        return

    for req_id, uid, uname, cost_s, pay_s, bdown in rows:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Выдано", callback_data=f"done_claim:{req_id}")]]
        )
        await message.answer(
            f"⭐ Заявка на вывод #{req_id}\n"
            f"Баланс: {cost_s} ★ → К выдаче: {pay_s} ★\n"
            f"Пакеты: {bdown}\n"
            f"Пользователь: @{uname} (ID: {uid})",
            reply_markup=kb,
        )


# ======================== МОДЕРАЦИЯ ИДЕЙ В БОТЕ ========================
@dp.callback_query(F.data.startswith("idea_act:"))
async def on_idea_action_cb(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Недостаточно прав", show_alert=True)
        return

    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer("Некорректные данные", show_alert=True)
        return

    action = parts[1]
    idea_id = int(parts[2])
    idea = get_idea_by_id(idea_id)
    if not idea:
        await callback.answer("Идея не найдена", show_alert=True)
        return
    if idea["status"] != "pending":
        await callback.answer("Эта идея уже рассмотрена", show_alert=True)
        return

    if action == "acc0":
        ok, msg, updated = review_user_idea(idea_id, "accepted", stars_reward=0, eta_updates="в след. обнове")
        if not ok or not updated:
            await callback.answer(msg, show_alert=True)
            return
        await notify_user_idea_reviewed(bot, updated)
        await callback.message.edit_text(
            f"✅ <b>Идея #{idea_id} принята (без начисления ★)</b>\n"
            f"• Автор: @{html.escape(updated['username'])} (ID: <code>{updated['user_id']}</code>)\n"
            f"• Тема: <b>{html.escape(updated['theme'])}</b>\n"
            f"• Ориентир: {format_idea_eta_human(updated['eta_updates'])}.",
            parse_mode="HTML",
        )
        await callback.answer("Идея принята")
        return

    if action == "acc_stars":
        await state.set_state(IdeaModerationStates.waiting_stars_amount)
        await state.update_data(idea_id=idea_id)
        await callback.message.answer(
            f"⭐ Введи награду для идеи <b>#{idea_id}</b> (например: <code>20</code> — выйдет в след. обнове, или <code>20 1-2</code> / <code>25 4</code> — любые цифры обновлений).\n"
            f"Для отмены отправь /cancel",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    if action == "rej0":
        ok, msg, updated = review_user_idea(idea_id, "rejected", reject_reason="")
        if not ok or not updated:
            await callback.answer(msg, show_alert=True)
            return
        await notify_user_idea_reviewed(bot, updated)
        await callback.message.edit_text(
            f"❌ <b>Идея #{idea_id} отклонена (без причины)</b>\n"
            f"• Автор: @{html.escape(updated['username'])} (ID: <code>{updated['user_id']}</code>)\n"
            f"• Тема: <b>{html.escape(updated['theme'])}</b>",
            parse_mode="HTML",
        )
        await callback.answer("Идея отклонена")
        return

    if action == "rej_reason":
        await state.set_state(IdeaModerationStates.waiting_reject_reason)
        await state.update_data(idea_id=idea_id)
        await callback.message.answer(
            f"📝 Напиши причину отказа для идеи <b>#{idea_id}</b> одним сообщением.\n"
            f"Для отмены отправь /cancel",
            parse_mode="HTML",
        )
        await callback.answer()


@dp.message(IdeaModerationStates.waiting_stars_amount)
async def on_idea_stars_input(message: Message, state: FSMContext) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    data = await state.get_data()
    idea_id = int(data.get("idea_id", 0))
    raw = (message.text or "").strip().split(maxsplit=1)
    if not raw or not raw[0].isdigit():
        await message.answer("Укажи число звёзд (например: 20 или 20 1-2) или /cancel")
        return

    stars_val = int(raw[0])
    eta_val = normalize_idea_eta(raw[1]) if len(raw) > 1 else "в след. обнове"

    ok, msg, updated = review_user_idea(idea_id, "accepted", stars_reward=stars_val, eta_updates=eta_val)
    await state.clear()
    if not ok or not updated:
        await message.answer(f"Ошибка: {msg}")
        return

    await notify_user_idea_reviewed(bot, updated)
    await message.answer(
        f"✅ Идея #{idea_id} принята! Начислено <b>+{stars_val} ★</b> (ориентир: {format_idea_eta_human(eta_val)}).",
        parse_mode="HTML",
    )


@dp.message(IdeaModerationStates.waiting_reject_reason)
async def on_idea_reject_reason_input(message: Message, state: FSMContext) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    data = await state.get_data()
    idea_id = int(data.get("idea_id", 0))
    reason_text = (message.text or "").strip()
    if not reason_text:
        await message.answer("Введи текст причины или /cancel")
        return

    ok, msg, updated = review_user_idea(idea_id, "rejected", reject_reason=reason_text)
    await state.clear()
    if not ok or not updated:
        await message.answer(f"Ошибка: {msg}")
        return

    await notify_user_idea_reviewed(bot, updated)
    await message.answer(
        f"❌ Идея #{idea_id} отклонена с причиной: <i>{html.escape(reason_text)}</i>",
        parse_mode="HTML",
    )


@dp.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery) -> None:
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def on_successful_payment(message: Message) -> None:
    sp = message.successful_payment
    if not sp or sp.currency != "XTR":
        return

    payload = sp.invoice_payload or ""
    parts = payload.split(":")
    if len(parts) >= 3 and parts[0] == "topup":
        try:
            uid = int(parts[1])
            stars_added = int(sp.total_amount)
            promo_code = parts[4] if len(parts) > 4 else ""
            promo_pct = int(parts[5] or 0) if len(parts) > 5 else 0
            bonus_added = 0
            conn = connect_db()
            cur = conn.cursor()
            if promo_code and promo_pct > 0:
                pending = cur.execute(
                    "SELECT bonus_pct, max_bonus_stars FROM user_pending_deposit_promo WHERE user_id = ? AND code = ?",
                    (uid, promo_code),
                ).fetchone()
                if pending:
                    actual_pct = int(pending[0] or 0)
                    actual_cap = int(pending[1] or 0)
                    bonus_added = stars_added * actual_pct // 100
                    if actual_cap > 0:
                        bonus_added = min(bonus_added, actual_cap)
                    cur.execute("DELETE FROM user_pending_deposit_promo WHERE user_id = ? AND code = ?", (uid, promo_code))
            total_added = stars_added + bonus_added
            cur.execute(
                """
                UPDATE users
                SET stars_balance = stars_balance + ?,
                    wager_left = wager_left + ?
                WHERE user_id = ?
                """,
                (total_added, total_added, uid),
            )
            cur.execute(
                "INSERT INTO topup_history (user_id, stars, created_at) VALUES (?, ?, ?)",
                (uid, stars_added, int(time.time())),
            )
            conn.commit()
            conn.close()
            bonus_text = f"\\n🎁 Бонус по промокоду {promo_code}: +{bonus_added} ★" if bonus_added > 0 else ""
            await message.answer(
                f"⭐ Баланс GiftezUp пополнен на {stars_added} ★!{bonus_text}\\n"
                f"Для вывода все пополненные и бонусные звёзды нужно отыграть в играх или кейсах."
            )
        except Exception as e:
            print(f"[successful_payment:topup] Ошибка начисления: {e}")

    elif len(parts) >= 3 and parts[0] == "scratch_extra":
        try:
            uid = int(parts[1])
            conn = connect_db()
            scratch_grant_extra_attempt_in_db(conn, uid)
            conn.commit()
            conn.close()
            await message.answer(
                "🎟 Дополнительная попытка в скретч-билете разблокирована! Возвращайся во вкладку «Бонусы» и сотри ещё одну ячейку."
            )
        except Exception as e:
            print(f"[successful_payment:scratch_extra] Ошибка разблокировки: {e}")


@dp.callback_query(F.data.startswith("done_claim:"))
async def on_admin_done_claim(callback: CallbackQuery) -> None:
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    req_id = callback.data.split(":", 1)[1]
    ok, newly_done, info = mark_request_done(req_id)
    if not ok or not info:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    uid, cost_s, pay_s, bdown, uname = info
    if newly_done:
        await notify_user_withdraw_done(bot, req_id, uid, cost_s, pay_s, bdown, uname)
    await callback.message.edit_text(
        f"✅ Выполнено #{req_id}\n"
        f"Списано: {cost_s} ★ → Выдано: {pay_s} ★\n"
        f"Пакеты: {bdown}\n"
        f"Пользователь: @{uname} (ID: {uid})"
    )
    await callback.answer("Статус обновлён: Выполнено")


# ---- Пересылка логов админам в личные сообщения бота ----
_pending_logs: list[str] = []


class _LogTee:
    """Пишет вывод в исходный поток и копит строки для отправки админам."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        self._stream.write(data)
        text = str(data).rstrip("\n")
        if text.strip():
            _pending_logs.append(text)
            if len(_pending_logs) > 500:
                del _pending_logs[:100]
        return len(data)

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


sys.stdout = _LogTee(sys.stdout)
sys.stderr = _LogTee(sys.stderr)


async def _forward_logs_loop() -> None:
    """Раз в 3 секунды отправляет накопленные логи всем админам пачкой."""
    while True:
        await asyncio.sleep(3)
        if not _pending_logs:
            continue
        lines = _pending_logs[:]
        del _pending_logs[:len(lines)]
        text = "\n".join(lines)
        for i in range(0, len(text), 3500):
            chunk = "📋 Лог:\n" + text[i:i + 3500]
            for admin_id in ADMIN_IDS:
                try:
                    await bot.send_message(admin_id, chunk, disable_web_page_preview=True)
                except Exception:
                    pass


async def on_startup(app: web.Application) -> None:
    init_db()
    # Показываем, какой бот реально запущен. Приложение открывается из конкретного бота,
    # и если токен на сервере от другого бота, авторизация Mini App не пройдёт.
    try:
        me = await bot.get_me()
        print(f"[bot] Запущен бот: @{me.username} (id {me.id}). Открывать приложение нужно из него.", flush=True)
    except Exception as exc:
        print(f"[bot] Не удалось получить данные бота (проверь BOT_TOKEN): {exc}", flush=True)
    app["log_forward_task"] = asyncio.create_task(_forward_logs_loop())
    # Do not let a second worker repeatedly call getUpdates with the same token.
    if acquire_polling_lock():
        # Сбой Telegram API при старте не должен ронять весь HTTP-сервер (иначе фронт получает «ошибка связи»).
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except Exception as exc:
            print(f"[startup] delete_webhook не выполнен, продолжаем без него: {exc}")
        app["bot_task"] = asyncio.create_task(
            dp.start_polling(
                bot,
                polling_timeout=20,
                request_timeout=35,
                handle_signals=False,
                backoff_config=BackoffConfig(
                    min_delay=5.0,
                    max_delay=60.0,
                    factor=1.5,
                    jitter=0.2,
                ),
            )
        )
    else:
        app["bot_task"] = None
        print("Telegram polling is already running on this shared database volume; this instance will serve the web API only.")
    app["rem_task"] = asyncio.create_task(reminder_worker())


async def on_cleanup(app: web.Application) -> None:
    for name in ("bot_task", "rem_task"):
        t = app.get(name)
        if t:
            t.cancel()
    release_polling_lock()
    await bot.session.close()


def create_app() -> web.Application:
    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/", lambda r: web.json_response({"ok": True, "service": "giftezup", "modes": get_system_modes()}))

    async def health_check(request: web.Request) -> web.Response:
        """Check API reachability and the SQLite database actually opened by this process."""
        conn = None
        try:
            conn = connect_db()
            integrity = conn.execute("PRAGMA quick_check").fetchone()
            users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            ok = bool(integrity and integrity[0] == "ok")
            total_stars = conn.execute("SELECT COALESCE(SUM(stars_balance), 0) FROM users").fetchone()[0]
            st = os.stat(DB_PATH) if os.path.isfile(DB_PATH) else None
            return web.json_response({
                "ok": ok,
                "service": "giftezup",
                "database": "ok" if ok else "error",
                "users_count": int(users_count),
                "total_stars_balance": int(total_stars),
                "db_path": DB_PATH,
                "db_size_bytes": st.st_size if st else None,
                "db_modified_ts": int(st.st_mtime) if st else None,
                "pid": os.getpid(),
                "host": os.uname().nodename,
            }, status=200 if ok else 500)
        except Exception as exc:
            print(f"[health] Database check failed: {exc}")
            return web.json_response({"ok": False, "service": "giftezup", "database": "error"}, status=500)
        finally:
            if conn is not None:
                conn.close()

    app.router.add_get("/health", health_check)

    app.router.add_route("OPTIONS", "/{tail:.*}", lambda r: web.Response(status=204))

    register_api_routes(app, bot)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)