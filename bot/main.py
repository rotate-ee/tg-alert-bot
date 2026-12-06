"""
Telegram-бот: знает расписание уроков класса и после отбоя воздушной
тревоги пишет в чат "Відбій тривоги" + текущий/следующий урок со временем.

Запуск:
    python bot/main.py
"""
import asyncio
import io
from html import escape
import logging
import os
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import aiohttp
import api
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BufferedInputFile,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

import alert_stats
import backup
import bell_overrides
import alert_notifications
import cancellations
import config
import early_end
import extra_lessons
import holidays
import notify
import power
import power_notifications
import remote_overrides
import remote_lesson_overrides
import settings
import users
from alerts import AlertWatcher
from lessons import (
    find_current_and_next,
    format_day_schedule_message,
    format_lesson_room,
    format_lesson_time,
    format_status_message,
    format_week_message,
    get_lesson_by_number,
    get_today_lessons,
    lesson_start_datetime,
    is_school_week,
    schedule_ended,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

KYIV_TZ = ZoneInfo("Europe/Kyiv")

# URL міні-застосунку (HTTPS). Порожньо - команда /app вимкнена.
MINIAPP_URL = os.getenv("MINIAPP_URL", "").strip()
# Публічна адреса цього бота (для API міні-застосунку). На Railway береться
# автоматично з RAILWAY_PUBLIC_DOMAIN, якщо там згенеровано домен.
_pub = os.getenv("BOT_PUBLIC_URL", "").strip().rstrip("/")
if not _pub and os.getenv("RAILWAY_PUBLIC_DOMAIN"):
    _pub = "https://" + os.getenv("RAILWAY_PUBLIC_DOMAIN").strip()
BOT_PUBLIC_URL = _pub


APP_BUTTON_TEXT = "📅 Відкрити застосунок"
_bot_info: dict = {}
_power_startup_sync = False


async def _bot_meta() -> dict:
    """Ім'я бота і чи налаштовано в BotFather головний міні-застосунок (кешується після першого успіху)."""
    if "username" not in _bot_info:
        try:
            me = await bot.get_me()
            _bot_info["username"] = me.username
            _bot_info["main_app"] = getattr(me, "has_main_web_app", None)
        except Exception:
            log.warning("Не вдалося отримати дані бота (get_me)")
            return {"username": None, "main_app": None}
    return _bot_info


async def app_keyboard(private: bool) -> InlineKeyboardMarkup | None:
    """Кнопка "Відкрити застосунок" замість згадки команди /app. У приватному чаті - справжня web_app-кнопка,
    у групах (де вони заборонені) - кнопка-посилання на застосунок."""
    if private:
        if not MINIAPP_URL:
            return None
        button = InlineKeyboardButton(text=APP_BUTTON_TEXT, web_app=WebAppInfo(url=_miniapp_url()))
    else:
        link = config.MINIAPP_LINK
        if not link:
            meta = await _bot_meta()
            if not meta["username"] or not MINIAPP_URL:
                return None
            link = f"https://t.me/{meta['username']}" + ("?startapp" if meta["main_app"] else "?start=app")
        button = InlineKeyboardButton(text=APP_BUTTON_TEXT, url=link)
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def _miniapp_url() -> str:
    if not MINIAPP_URL:
        return ""
    from time import time as _now
    from urllib.parse import quote
    sep = "&" if "?" in MINIAPP_URL else "?"
    # v=... обходить кеш Telegram/GitHub Pages: кожне відкриття через /app бере свіжу версію сторінки
    url = f"{MINIAPP_URL}{sep}v={int(_now())}"
    if BOT_PUBLIC_URL:
        url += f"&api={quote(BOT_PUBLIC_URL, safe='')}"
    return url

bot = Bot(token=config.BOT_TOKEN)
dp = Dispatcher()

alert_watcher = AlertWatcher(token=config.ALERTS_TOKEN, region_title=config.REGION_TITLE)
alert_remote_action_lock = asyncio.Lock()
alert_remote_confirmed_days: set[date] = set()


# ---------- команды для ручной проверки в чате ----------

@dp.message(Command("now"))
async def cmd_now(message: Message):
    text = format_status_message("📚 Розклад")
    await message.answer(text, parse_mode=ParseMode.HTML)


@dp.message(Command("today"))
async def cmd_today(message: Message):
    text = format_day_schedule_message("📅 Розклад на сьогодні")
    if text is None:
        text = "Сьогодні уроків немає (вихідний)."
    await message.answer(text, parse_mode=ParseMode.HTML)


@dp.message(Command("week"))
async def cmd_week(message: Message):
    text = format_week_message()
    await message.answer(text, parse_mode=ParseMode.HTML)


@dp.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated):
    """Користувач заблокував або знову розблокував бота (лише приватні чати) - для розсилок і статистики."""
    if event.chat.type == "private":
        users.set_blocked(event.from_user.id, event.new_chat_member.status in ("kicked", "left"))


@dp.message(Command("start", "help"))
async def cmd_help(message: Message):
    if message.chat.type == "private" and message.from_user and (message.text or "").startswith("/start"):
        try:
            users.record_start(message.from_user.model_dump())  # статистика запусків бота
        except Exception:
            log.exception("Не вдалося записати запуск бота")
    private = message.chat.type == "private"
    kb = await app_keyboard(private)
    if private and kb and (message.text or "").split()[1:] == ["app"]:  # посилання t.me/<бот>?start=app
        await message.answer("📅 Розклад, тривоги й графіки світла в застосунку:", reply_markup=kb)
        return
    text = (
        f"👋 <b>Вітаю!</b> Я повідомляю про повітряні тривоги в <b>{escape(config.REGION_TITLE)}</b> "
        "і допомагаю швидко перевірити розклад уроків.\n\n"
        "<b>Швидкі команди</b>\n"
        "<code>/now</code> — поточний або наступний урок\n"
        "<code>/today</code> — розклад на сьогодні\n"
        "<code>/week</code> — розклад на тиждень"
    )
    if message.chat.type == "private" and message.from_user.id in config.ADMIN_IDS:
        text += (
            "\n\n<b>Адміністрування</b> <i>(лише в особистих повідомленнях)</i>\n"
            "<code>/cancel</code> — скасувати урок; можна вказати номер і дату\n"
            "<code>/uncancel</code> — повернути урок у розклад\n"
            "<code>/cancelled</code> — показати скасовані уроки\n"
            "<code>/diag</code> — перевірити збереження даних\n"
            "<code>/settime</code> / <code>/resettime</code> — змінити або відновити час\n"
            "<code>/addlesson</code> / <code>/removelesson</code> — керувати додатковими уроками\n"
            "<code>/announce</code> — надіслати оголошення в чат\n"
            "<code>/endnow</code> / <code>/undoend</code> — керувати позначкою раннього завершення"
        )
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@dp.message(Command("app"))
async def cmd_app(message: Message):
    if not MINIAPP_URL:
        await message.answer("Міні-застосунок не налаштовано (MINIAPP_URL).")
        return
    kb = await app_keyboard(message.chat.type == "private")
    if not kb:
        await message.answer("Міні-застосунок не налаштовано.")
        return
    await message.answer("📅 Розклад, тривоги й графіки світла:", reply_markup=kb)


# ---------- команды отмены уроков (только в ЛС, только для админов) ----------

def _parse_date_arg(arg: str | None) -> date | None:
    if not arg:
        return datetime.now(KYIV_TZ).date()
    try:
        return date.fromisoformat(arg)
    except ValueError:
        return None


def _is_allowed(message: Message) -> bool:
    return message.chat.type == "private" and message.from_user.id in config.ADMIN_IDS


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message):
    if not _is_allowed(message):
        return  # молча игнорируем чужих/групповые чаты

    parts = message.text.split()[1:]
    if not parts:
        await message.answer("Використання: /cancel <номер> [дата РРРР-ММ-ДД]")
        return

    try:
        number = int(parts[0])
    except ValueError:
        await message.answer("Номер уроку має бути числом. Приклад: /cancel 3")
        return

    target_date = _parse_date_arg(parts[1] if len(parts) > 1 else None)
    if target_date is None:
        await message.answer("Невірний формат дати. Приклад: /cancel 3 2026-09-10")
        return

    lesson = get_lesson_by_number(number, target_date)
    if lesson is None:
        await message.answer(f"На {target_date.isoformat()} немає {number}-го уроку за розкладом.")
        return

    cancellations.cancel_lesson(target_date, number)
    await message.answer(
        f"✅ Скасовано: {number}-й урок «{lesson['name']}» ({target_date.isoformat()})"
    )


@dp.message(Command("uncancel"))
async def cmd_uncancel(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split()[1:]
    if not parts:
        await message.answer("Використання: /uncancel <номер> [дата РРРР-ММ-ДД]")
        return

    try:
        number = int(parts[0])
    except ValueError:
        await message.answer("Номер уроку має бути числом. Приклад: /uncancel 3")
        return

    target_date = _parse_date_arg(parts[1] if len(parts) > 1 else None)
    if target_date is None:
        await message.answer("Невірний формат дати. Приклад: /uncancel 3 2026-09-10")
        return

    restored = cancellations.uncancel_lesson(target_date, number)
    if restored:
        await message.answer(f"↩️ Урок {number} знову активний ({target_date.isoformat()})")
    else:
        await message.answer(f"Урок {number} і так не був скасований на {target_date.isoformat()}.")


@dp.message(Command("cancelled"))
async def cmd_cancelled(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split()[1:]
    target_date = _parse_date_arg(parts[0] if parts else None)
    if target_date is None:
        await message.answer("Невірний формат дати. Приклад: /cancelled 2026-09-10")
        return

    numbers = sorted(cancellations.get_cancelled_numbers(target_date))
    if not numbers:
        await message.answer(f"На {target_date.isoformat()} скасованих уроків немає.")
        return

    lines = []
    for n in numbers:
        lesson = get_lesson_by_number(n, target_date)
        name = lesson["name"] if lesson else "?"
        lines.append(f"{n}-й «{name}»")
    await message.answer(f"Скасовано на {target_date.isoformat()}:\n" + "\n".join(lines))


@dp.message(Command("diag"))
async def cmd_diag(message: Message):
    if not _is_allowed(message):
        return
    await message.answer("🔧 Діагностика збереження скасованих уроків:\n\n" + cancellations.diagnostics())


def _parse_hhmm_strict(raw: str) -> str | None:
    """Перевіряє формат ЧЧ:ММ і повертає його ж (нормалізованим) або None, якщо невірний."""
    try:
        h, m = map(int, raw.split(":"))
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return None
        return f"{h:02d}:{m:02d}"
    except ValueError:
        return None


@dp.message(Command("settime"))
async def cmd_settime(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split()[1:]
    if len(parts) < 3:
        await message.answer("Використання: /settime <номер> <початок> <кінець> [дата РРРР-ММ-ДД]\nПриклад: /settime 3 12:50 13:20")
        return

    try:
        number = int(parts[0])
    except ValueError:
        await message.answer("Номер уроку має бути числом. Приклад: /settime 3 12:50 13:20")
        return

    start = _parse_hhmm_strict(parts[1])
    end = _parse_hhmm_strict(parts[2])
    if start is None or end is None:
        await message.answer("Час має бути у форматі ЧЧ:ММ. Приклад: /settime 3 12:50 13:20")
        return

    target_date = _parse_date_arg(parts[3] if len(parts) > 3 else None)
    if target_date is None:
        await message.answer("Невірний формат дати. Приклад: /settime 3 12:50 13:20 2026-09-10")
        return

    lesson = get_lesson_by_number(number, target_date)
    if lesson is None:
        await message.answer(f"На {target_date.isoformat()} немає {number}-го уроку за розкладом.")
        return

    bell_overrides.set_override(target_date, number, start, end)
    await message.answer(
        f"✅ Час змінено: {number}-й урок «{lesson['name']}» тепер {start}–{end} ({target_date.isoformat()})"
    )


@dp.message(Command("addlesson"))
async def cmd_addlesson(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split()[1:]
    if len(parts) < 4:
        await message.answer(
            "Використання: /addlesson <номер> <початок> <кінець> <назва...> [дата РРРР-ММ-ДД]\n"
            "Приклад: /addlesson 0 10:35 11:20 Історія"
        )
        return

    try:
        number = int(parts[0])
    except ValueError:
        await message.answer("Номер уроку має бути числом. Приклад: /addlesson 0 10:35 11:20 Історія")
        return

    start = _parse_hhmm_strict(parts[1])
    end = _parse_hhmm_strict(parts[2])
    if start is None or end is None:
        await message.answer("Час має бути у форматі ЧЧ:ММ. Приклад: /addlesson 0 10:35 11:20 Історія")
        return

    # решта - назва, окрім останнього слова, якщо воно схоже на дату РРРР-ММ-ДД
    rest = parts[3:]
    target_date = None
    if rest and _parse_date_arg(rest[-1]) is not None and len(rest[-1]) == 10 and rest[-1].count("-") == 2:
        target_date = _parse_date_arg(rest[-1])
        rest = rest[:-1]
    if target_date is None:
        target_date = _parse_date_arg(None)  # сьогодні

    name = " ".join(rest).strip()
    if not name:
        await message.answer("Вкажіть назву уроку. Приклад: /addlesson 0 10:35 11:20 Історія")
        return

    extra_lessons.add_extra_lesson(target_date, number, name, start, end)
    await message.answer(
        f"✅ Додано: {number}-й урок «{name}», {start}–{end} ({target_date.isoformat()})"
    )


@dp.message(Command("removelesson"))
async def cmd_removelesson(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split()[1:]
    if not parts:
        await message.answer("Використання: /removelesson <номер> [дата РРРР-ММ-ДД]")
        return

    try:
        number = int(parts[0])
    except ValueError:
        await message.answer("Номер уроку має бути числом. Приклад: /removelesson 0")
        return

    target_date = _parse_date_arg(parts[1] if len(parts) > 1 else None)
    if target_date is None:
        await message.answer("Невірний формат дати. Приклад: /removelesson 0 2026-09-10")
        return

    removed = extra_lessons.remove_extra_lesson(target_date, number)
    if removed:
        await message.answer(f"🗑 Додатковий {number}-й урок прибрано ({target_date.isoformat()})")
    else:
        await message.answer(f"На {target_date.isoformat()} немає додаткового {number}-го уроку.")


@dp.message(Command("announce"))
async def cmd_announce(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Використання: /announce <текст оголошення>\nПриклад: /announce Завтра урок фізкультури скасовано")
        return

    text = parts[1].strip()
    await bot.send_message(
        config.CHAT_ID,
        f"📣 <b>Оголошення</b>\n{escape(text)}",
        parse_mode=ParseMode.HTML,
    )
    await message.answer("✅ Надіслано в чат")


@dp.message(Command("resettime"))
async def cmd_resettime(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split()[1:]
    if not parts:
        await message.answer("Використання: /resettime <номер> [дата РРРР-ММ-ДД]")
        return

    try:
        number = int(parts[0])
    except ValueError:
        await message.answer("Номер уроку має бути числом. Приклад: /resettime 3")
        return

    target_date = _parse_date_arg(parts[1] if len(parts) > 1 else None)
    if target_date is None:
        await message.answer("Невірний формат дати. Приклад: /resettime 3 2026-09-10")
        return

    cleared = bell_overrides.clear_override(target_date, number)
    if cleared:
        await message.answer(f"↩️ Час {number}-го уроку повернуто до стандартного розкладу ({target_date.isoformat()})")
    else:
        await message.answer(f"Для {number}-го уроку на {target_date.isoformat()} і так немає змін часу.")


@dp.message(Command("endnow"))
async def cmd_endnow(message: Message):
    if not _is_allowed(message):
        return

    now = datetime.now(KYIV_TZ)
    today = now.date()
    parts = message.text.split()[1:]

    if parts:
        try:
            number = int(parts[0])
        except ValueError:
            await message.answer("Номер уроку має бути числом. Приклад: /endnow 3 (або просто /endnow - для поточного уроку)")
            return
        lesson = get_lesson_by_number(number, today)
        if lesson is None:
            await message.answer(f"Сьогодні немає {number}-го уроку за розкладом.")
            return
    else:
        current, _, _, _ = find_current_and_next(now)
        if current is None:
            await message.answer("Зараз немає активного уроку. Вкажіть номер вручну: /endnow 3")
            return
        lesson = current

    new_end = now.strftime("%H:%M")
    early_end.mark_early_end(today, lesson["number"], new_end)
    await message.answer(
        f"✅ {lesson['number']}-й урок «{lesson['name']}» позначено завершеним раніше, о {new_end}\n"
        f"(сам розклад дзвінків не змінюється - тільки визначення поточного уроку)"
    )


@dp.message(Command("undoend"))
async def cmd_undoend(message: Message):
    if not _is_allowed(message):
        return

    parts = message.text.split()[1:]
    if not parts:
        await message.answer("Використання: /undoend <номер> [дата РРРР-ММ-ДД]")
        return

    try:
        number = int(parts[0])
    except ValueError:
        await message.answer("Номер уроку має бути числом. Приклад: /undoend 3")
        return

    target_date = _parse_date_arg(parts[1] if len(parts) > 1 else None)
    if target_date is None:
        await message.answer("Невірний формат дати. Приклад: /undoend 3 2026-09-10")
        return

    cleared = early_end.clear_early_end(target_date, number)
    if cleared:
        await message.answer(f"↩️ Позначку про дострокове завершення {number}-го уроку прибрано ({target_date.isoformat()})")
    else:
        await message.answer(f"Для {number}-го уроку на {target_date.isoformat()} і так немає такої позначки.")


# ---------- "Вас відпустили?" - питання адмінам при тривозі ----------

def _alert_dismiss_keyboard(d: date, number: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="Так", callback_data=f"ady:{d.isoformat()}:{number}"),
            InlineKeyboardButton(text="Ні", callback_data="adn"),
        ]]
    )


async def ask_admins_if_dismissed(current_lesson: dict, today: date):
    if not config.ADMIN_IDS:
        return
    text = (
        f"🔴 Тривога. Зараз {current_lesson['number']}-й урок «{current_lesson['name']}».\n"
        "Вас відпустили, і решта уроків сьогодні буде дистанційно?"
    )
    kb = _alert_dismiss_keyboard(today, current_lesson["number"])
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=kb)
        except Exception as e:
            log.warning("Не вдалося надіслати ЛС адміну %s: %s", admin_id, e)


@dp.callback_query(F.data == "adn")
async def cb_alert_dismiss_no(callback: CallbackQuery):
    if callback.from_user.id not in config.ADMIN_IDS:
        await callback.answer()
        return
    await callback.message.edit_text(callback.message.text + "\n\n➖ Відповідь: ні. Нічого не змінюю.")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer()


@dp.callback_query(F.data.startswith("ady:"))
async def cb_alert_dismiss_yes(callback: CallbackQuery):
    if callback.from_user.id not in config.ADMIN_IDS:
        await callback.answer()
        return

    _, date_str, number_str = callback.data.split(":")
    d = date.fromisoformat(date_str)
    number = int(number_str)
    async with alert_remote_action_lock:
        if d in alert_remote_confirmed_days:
            await callback.answer("Решту дня вже позначено дистанційною")
            await callback.message.edit_reply_markup(reply_markup=None)
            return

        current = get_lesson_by_number(number, d)
        current_start = lesson_start_datetime(current, d) if current else None
        now = datetime.now(KYIV_TZ)
        day_lessons = get_today_lessons(datetime.combine(d, time(12, 0), tzinfo=KYIV_TZ))
        future_lessons = []
        for lesson in day_lessons:
            if lesson["cancelled"] or lesson["number"] == number:
                continue
            start = lesson_start_datetime(lesson, d)
            follows_current = (
                lesson["number"] > number if current_start is None or start is None
                else start > current_start
            )
            if follows_current and (start is None or start > now):
                future_lessons.append(lesson)

        for lesson in future_lessons:
            remote_lesson_overrides.set_remote(d, lesson["number"])
            remote_overrides.clear_in_person(d, lesson["number"])

        if future_lessons:
            lesson_lines = "\n".join(
                f"• {lesson['number']}-й урок — {escape(lesson['name'])}"
                + (f" о {lesson['start']}" if lesson["start"] else "")
                for lesson in future_lessons
            )
            announcement = (
                "🏠 <b>Увага! Після повітряної тривоги решта уроків сьогодні проходитиме дистанційно.</b>\n\n"
                f"{lesson_lines}"
            )
        else:
            announcement = (
                "🏠 <b>Увага! Адміністратор підтвердив дистанційний формат до кінця дня.</b>\n"
                "За розкладом майбутніх уроків більше немає."
            )

        try:
            await bot.send_message(config.CHAT_ID, announcement, parse_mode=ParseMode.HTML)
        except Exception:
            log.exception("Не вдалося надіслати оголошення про дистанційні уроки після тривоги")
            await callback.answer("Не вдалося надіслати оголошення в чат")
            return

        alert_remote_confirmed_days.add(d)
        names = ", ".join(f"{lesson['number']}-й {lesson['name']}" for lesson in future_lessons)
        result = "Решту уроків позначено дистанційними" + (f": {names}." if names else ". Майбутніх уроків за розкладом немає.")
        await callback.message.edit_text(callback.message.text + f"\n\n✅ {result}")
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.answer("Оголошення надіслано в чат")


# ---------- "7/8-й урок сьогодні очно?" - щоденне питання в очний день ----------

def _in_person_keyboard(d: date, number: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="Так", callback_data=f"ip:yes:{d.isoformat()}:{number}"),
            InlineKeyboardButton(text="Ні", callback_data=f"ip:no:{d.isoformat()}:{number}"),
        ]]
    )


async def ask_in_person(lesson: dict, d: date):
    if not config.ADMIN_IDS:
        return
    text = f"❓ {lesson['number']}-й урок «{lesson['name']}» сьогодні буде очно чи дистанційно?"
    kb = _in_person_keyboard(d, lesson["number"])
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=kb)
        except Exception as e:
            log.warning("Не вдалося надіслати ЛС адміну %s: %s", admin_id, e)


@dp.callback_query(F.data.startswith("ip:"))
async def cb_in_person(callback: CallbackQuery):
    if callback.from_user.id not in config.ADMIN_IDS:
        await callback.answer()
        return

    _, action, date_str, number_str = callback.data.split(":")
    d = date.fromisoformat(date_str)
    number = int(number_str)
    lesson = get_lesson_by_number(number, d)
    name = lesson["name"] if lesson else "?"

    if action == "yes":
        remote_overrides.mark_in_person(d, number)
        fresh = get_lesson_by_number(number, d)  # перечитуємо, щоб врахувати підтвердження
        await callback.message.edit_text(callback.message.text + "\n\n✅ Так, буде очно.")
        await callback.answer()

        room_part = format_lesson_room(fresh, d) if fresh else ""
        announce = f"🏫 <b>Зміна формату уроку</b>\n{number}-й урок «{escape(name)}» сьогодні відбудеться очно{escape(room_part)}"
        log.info("Оголошую в чаті: %s-й урок сьогодні очно", number)
        await bot.send_message(config.CHAT_ID, announce, parse_mode=ParseMode.HTML)
    else:
        await callback.message.edit_text(callback.message.text + "\n\n➖ Ні, залишається дистанційно.")
        await callback.answer()


# ---------- фоновая задача: ранкова розсилка розкладу ----------

def _parse_digest_time() -> tuple[int, int] | None:
    raw = config.MORNING_DIGEST_TIME
    if not raw or raw.lower() == "off":
        return None
    try:
        h, m = map(int, raw.split(":"))
        return h, m
    except ValueError:
        log.warning("Некоректний MORNING_DIGEST_TIME=%r, розсилку вимкнено", raw)
        return None


async def morning_digest():
    parsed = _parse_digest_time()
    if parsed is None:
        log.info("Ранкова розсилка вимкнена (MORNING_DIGEST_TIME=%r)", config.MORNING_DIGEST_TIME)
        return

    hour, minute = parsed
    while True:
        now = datetime.now(KYIV_TZ)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())

        text = format_day_schedule_message("📅 Розклад на сьогодні")
        if text is not None:
            log.info("Відправляю ранковий розклад")
            await bot.send_message(config.CHAT_ID, text, parse_mode=ParseMode.HTML)
        else:
            log.info("Сьогодні уроків немає (вихідний) - ранкову розсилку пропускаю")


# ---------- фоновая задача: нагадування за N хвилин до уроку ----------

async def _delete_message_later(chat_id: int | str, message_id: int, when: datetime):
    """Чекає до моменту `when` і видаляє повідомлення (нагадування) з чату."""
    delay = (when - datetime.now(KYIV_TZ)).total_seconds()
    if delay > 0:
        await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id, message_id)
        log.info("Видалив нагадування (message_id=%s) - урок почався", message_id)
    except Exception as e:
        log.warning("Не вдалося видалити нагадування message_id=%s: %s", message_id, e)


async def lesson_reminders():
    if config.LESSON_REMINDER_MINUTES is None:
        log.info("Нагадування про уроки вимкнені (LESSON_REMINDER_MINUTES=off)")
        return

    minutes_before = config.LESSON_REMINDER_MINUTES

    while True:
        now = datetime.now(KYIV_TZ)
        today = now.date()
        pending = []
        for lesson in get_today_lessons(now):
            if lesson["cancelled"]:
                continue
            start_dt = lesson_start_datetime(lesson, today)
            if start_dt is None:
                continue
            reminder_dt = start_dt - timedelta(minutes=minutes_before)
            if reminder_dt > now:
                pending.append((reminder_dt, lesson, start_dt))

        if not pending:
            # на сьогодні нагадувати більше нічого - спимо до завтрашнього ранку
            tomorrow = datetime.combine(today + timedelta(days=1), time(0, 1), tzinfo=KYIV_TZ)
            await asyncio.sleep((tomorrow - now).total_seconds())
            continue

        pending.sort(key=lambda triple: triple[0])
        reminder_dt, lesson, start_dt = pending[0]
        await asyncio.sleep((reminder_dt - now).total_seconds())

        # перевіряємо ще раз прямо перед відправкою - раптом урок щойно скасували
        # або якраз зараз триває тривога (тоді нагадування не потрібне - є учні
        # в укритті, після відбою бот сам напише, який урок зараз)
        fresh = get_lesson_by_number(lesson["number"], today)
        if alert_watcher.is_active:
            log.info("Зараз триває тривога - нагадування про %s-й урок пропускаю", lesson["number"])
        elif fresh and not fresh["cancelled"]:
            text = (
                f"⏰ <b>До початку уроку {minutes_before} хв</b>\n"
                f"{fresh['number']}-й урок · <b>{escape(fresh['name'])}</b>\n"
                f"🕒 Початок о <code>{escape(format_lesson_time(fresh, today) + format_lesson_room(fresh, today))}</code>"
            )
            log.info("Надсилаю нагадування про %s-й урок", fresh["number"])
            sent = await bot.send_message(config.CHAT_ID, text, parse_mode=ParseMode.HTML)
            # видалимо це повідомлення, як тільки урок почнеться
            asyncio.create_task(_delete_message_later(config.CHAT_ID, sent.message_id, start_dt))
        else:
            log.info("Урок %s скасовано, нагадування пропускаю", lesson["number"])
        # цикл повториться і сам перерахує наступне найближче нагадування


# ---------- фоновая задача: неділя ввечері - тип наступного тижня ----------

def _parse_hhmm(raw: str) -> tuple[int, int] | None:
    if not raw or raw.lower() == "off":
        return None
    try:
        h, m = map(int, raw.split(":"))
        return h, m
    except ValueError:
        return None


async def week_type_sunday_reminder():
    parsed = _parse_hhmm(config.WEEK_TYPE_REMINDER_TIME)
    if parsed is None:
        log.info("Недільне нагадування про тип тижня вимкнене")
        return

    hour, minute = parsed
    while True:
        now = datetime.now(KYIV_TZ)
        days_until_sunday = (6 - now.weekday()) % 7
        target = (now + timedelta(days=days_until_sunday)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if target <= now:
            target += timedelta(days=7)
        await asyncio.sleep((target - now).total_seconds())

        next_monday = target.date() + timedelta(days=1)
        if schedule_ended(next_monday) or holidays.get_holiday(next_monday):
            continue  # після випуску і на канікулах нагадування не потрібне
        school = is_school_week(next_monday)
        if school is None:
            log.info("SCHOOL_WEEK_ANCHOR_MONDAY не налаштовано - недільне нагадування пропускаю")
            continue

        friday = next_monday + timedelta(days=4)
        week_word = "у школі" if school else "вдома"
        text = f"{next_monday.strftime('%d.%m')} - {friday.strftime('%d.%m')} – {week_word}"

        log.info("Надсилаю недільне нагадування про тип тижня в чат")
        await bot.send_message(config.CHAT_ID, text)


# ---------- фоновая задача: щоденне питання про 7/8 урок в очний день ----------

def _parse_confirm_time() -> tuple[int, int] | None:
    return _parse_hhmm(config.REMOTE_CONFIRM_TIME)


async def remote_confirmation_daily():
    parsed = _parse_confirm_time()
    if parsed is None:
        log.info("Щоденне питання про 7/8 урок вимкнене")
        return

    hour, minute = parsed
    while True:
        now = datetime.now(KYIV_TZ)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())

        today = target.date()
        if today.weekday() >= 5:
            log.info("Вихідний - питання про 7/8 урок не потрібне")
            continue

        school = is_school_week(today)
        if school is False:
            log.info("Тиждень вдома - питання про 7/8 урок не потрібне")
            continue

        for number in (7, 8):
            lesson = get_lesson_by_number(number, today)
            if lesson is None:
                continue  # такого уроку сьогодні немає за розкладом
            if lesson["cancelled"]:
                continue
            if remote_overrides.is_in_person(today, number):
                continue  # вже підтверджено раніше
            log.info("Питаю адмінів про %s-й урок сьогодні", number)
            await ask_in_person(lesson, today)


# ---------- фоновая задача: опрос статуса тревоги ----------

def _level_emoji_and_label(level: str | None) -> tuple[str, str]:
    if level == "red":
        return "🔴", "Червоний рівень"
    if level == "yellow":
        return "🟡", "Жовтий рівень"
    return "🔴", "Рівень не визначено"


def _alert_notifications_enabled() -> bool:
    """Alert notifications run 24/7; only the explicit admin mute can pause them."""
    return not settings.get("alerts_muted")


async def _flush_alert_message_deletions():
    """Retry old status-message deletions until Telegram confirms them."""
    for message_id in alert_notifications.pending_deletions():
        try:
            deleted = await bot.delete_message(config.CHAT_ID, message_id)
        except TelegramBadRequest as e:
            error = str(e).lower()
            if "message to delete not found" not in error:
                log.warning("Telegram відхилив видалення повідомлення про тривогу %s: %s", message_id, e)
            # Either it's already gone or Telegram says it cannot be deleted.
            alert_notifications.mark_deleted(message_id)
        except Exception as e:
            log.warning("Не вдалося видалити старе повідомлення про тривогу %s; повторю спробу: %s", message_id, e)
        else:
            if deleted:
                alert_notifications.mark_deleted(message_id)
            else:
                log.warning("Telegram не подтвердил удаление сообщения про тривогу %s; повторю попытку", message_id)


async def _flush_power_message_deletions():
    """Retry deletion of superseded schedule posts until Telegram confirms."""
    for message_id in power_notifications.pending_deletions():
        try:
            deleted = await bot.delete_message(config.CHAT_ID, message_id)
        except TelegramBadRequest as e:
            if "message to delete not found" in str(e).lower():
                power_notifications.mark_deleted(message_id)
            else:
                log.warning("Telegram відхилив видалення старого повідомлення графіка %s; збережу ID і повторю: %s", message_id, e)
        except Exception as e:
            log.warning("Не вдалося видалити старе повідомлення графіка %s; повторю спробу: %s", message_id, e)
        else:
            if deleted:
                power_notifications.mark_deleted(message_id)


async def notify_admins(text: str) -> None:
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("Не вдалося написати адміну %s: %s", admin_id, e)


async def _personal_alert(event: str, level: str | None) -> None:
    """Особисті сповіщення про тривогу тим, хто підписався в застосунку (незалежно від чату)."""
    try:
        if event == "ended":
            text = format_status_message("🟢 Відбій повітряної тривоги")
        else:
            emoji, label = _level_emoji_and_label(level)
            head = "Тривога" if event == "started" else "Рівень змінився"
            text = f"{emoji} <b>{head} · {escape(config.REGION_TITLE)}</b>\n{escape(label)}"
        await notify.send_to_subscribers(bot, "alerts", text, reply_markup=await app_keyboard(private=True))
    except Exception:
        log.exception("Помилка особистих сповіщень про тривогу")


def _power_silent() -> bool:
    """Уночі повідомлення про графік світла приходять без звуку."""
    hour = datetime.now(KYIV_TZ).hour
    return hour >= 23 or hour < 7


async def _notify_power_change(old, new, change) -> None:
    """Повідомлення в чат класу, коли на сайті ДПЕМ змінився графік відключень світла."""
    if _power_startup_sync or not settings.get("power_notify"):
        return
    text = power.format_change(old, new, change)
    if text:
        markup = await app_keyboard(private=False)
        active_id = power_notifications.active_message_id()
        if active_id is not None:
            try:
                await bot.edit_message_text(
                    text, chat_id=config.CHAT_ID, message_id=active_id,
                    parse_mode=ParseMode.HTML, reply_markup=markup,
                )
                return
            except TelegramBadRequest as e:
                if "message is not modified" in str(e).lower():
                    return
                log.warning("Не вдалося оновити активне повідомлення графіка %s; надішлю нове: %s", active_id, e)
            except Exception as e:
                log.warning("Не вдалося оновити активне повідомлення графіка %s; надішлю нове: %s", active_id, e)
        sent = await bot.send_message(config.CHAT_ID, text, parse_mode=ParseMode.HTML, disable_notification=_power_silent(),
                                      reply_markup=markup)
        message_id = getattr(sent, "message_id", None)
        if isinstance(message_id, int):
            power_notifications.replace_active(message_id)
            await _flush_power_message_deletions()


async def watch_power():
    """Читає графік відключень з сайту ДПЕМ; при зміні пише в чат; при тривалому збої попереджає адмінів."""
    global _power_startup_sync
    _power_startup_sync = True
    power.NOTIFIER = _notify_power_change
    warned = False
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                await power.run_once(session)
                if _power_startup_sync:
                    _power_startup_sync = False
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Графік світла: не вдалося оновити (%s: %s)", type(e).__name__, e)
            try:
                seconds = power.stale_seconds()
                stale = seconds > config.POWER_STALE_SECONDS
                if stale and not warned:
                    warned = True
                    await notify_admins(
                        f"⚠️ <b>Графік відключень світла не оновлюється вже {seconds // 60} хв</b>\n"
                        f"{escape(power.last_error or 'причина невідома')}\n\n"
                        "Сайт ДПЕМ недоступний або змінилась його верстка. У застосунку показується останній відомий графік.")
                elif not stale and warned:
                    warned = False
                    await notify_admins("✅ Графік відключень світла знову оновлюється.")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Помилка перевірки свіжості графіка світла")
            await _flush_power_message_deletions()
            await asyncio.sleep(config.POWER_POLL_SECONDS)


async def watch_staleness():
    """Попереджає адмінів, якщо дані alert.in.ua давно не оновлювались (і коли знову ожили)."""
    warned = False
    while True:
        await asyncio.sleep(30)
        try:
            seconds = alert_watcher.stale_seconds()
            stale = seconds > config.ALERT_STALE_SECONDS
            if stale and not warned:
                warned = True
                reason = escape(alert_watcher.last_error or "причина невідома")
                await notify_admins(
                    f"⚠️ <b>Дані про тривоги не оновлюються вже {seconds // 60} хв</b>\n{reason}\n\n"
                    "Бот може не повідомити про тривогу. Перевіряйте офіційні джерела.")
            elif not stale and warned:
                warned = False
                await notify_admins("✅ Дані про тривоги знову оновлюються.")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Помилка перевірки свіжості даних тривог")


WEEKDAYS_UK = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def _changes_text(date_iso: str, lines: list[str]) -> str:
    d = date.fromisoformat(date_iso)
    return (f"📝 <b>Зміни в розкладі · {d.strftime('%d.%m')} ({WEEKDAYS_UK[d.weekday()]})</b>\n"
            + "\n".join(f"• {escape(line)}" for line in lines))


async def changes_dispatcher():
    """Збирає зміни розкладу з міні-застосунку і шле підписникам одним повідомленням."""
    while True:
        await asyncio.sleep(10)
        try:
            for date_iso, lines, _actors in notify.due_changes():
                await notify.send_to_subscribers(bot, "changes", _changes_text(date_iso, lines),
                                             reply_markup=await app_keyboard(private=True))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Помилка розсилки змін розкладу")


async def _send_backup(chat_id: int, caption: str) -> int:
    payload, name, names = backup.make_zip()
    await bot.send_document(chat_id, BufferedInputFile(payload, filename=name), caption=caption)
    return len(names)


async def weekly_backup():
    """Щонеділі о BACKUP_TIME шле адмінам zip з усіма даними бота."""
    parsed = None if config.BACKUP_TIME.lower() in ("off", "") else _parse_hhmm(config.BACKUP_TIME)
    if not parsed:
        return
    last_sent: date | None = None
    while True:
        await asyncio.sleep(60)
        try:
            now = datetime.now(KYIV_TZ)
            minutes = now.hour * 60 + now.minute - (parsed[0] * 60 + parsed[1])
            if now.weekday() == 6 and 0 <= minutes < 30 and last_sent != now.date():
                last_sent = now.date()
                for admin_id in config.ADMIN_IDS:
                    try:
                        await _send_backup(admin_id, f"🗄 Щотижнева резервна копія ({now.strftime('%d.%m.%Y')}). Відновлення: надішліть цей zip боту з підписом /restore")
                    except Exception as e:
                        log.warning("Не вдалося надіслати резервну копію адміну %s: %s", admin_id, e)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Помилка щотижневої резервної копії")


@dp.message(Command("backup"))
async def cmd_backup(message: Message):
    if not _is_allowed(message):
        return
    try:
        count = await _send_backup(message.chat.id, "🗄 Резервна копія даних бота. Відновлення: надішліть цей zip боту з підписом /restore")
        await message.answer(f"Готово: у архіві файлів: {count}.")
    except Exception:
        log.exception("Резервна копія")
        await message.answer("Не вдалося створити резервну копію.")


RESTORE_ERRORS = {
    "too_big": "Файл завеликий (ліміт 5 МБ).",
    "too_many_files": "В архіві забагато файлів.",
    "duplicate_name": "В архіві повторюється ім’я файлу.",
    "too_much_data": "Розпакований архів перевищує допустимий розмір.",
    "not_zip": "Це не zip-архів.",
    "empty": "В архіві немає файлів.",
    "bad_name": "В архіві є файли з недозволеними іменами (дозволені лише прості *.json).",
    "bad_json": "Один із файлів не є коректним JSON.",
}


@dp.message(F.document, F.caption.startswith("/restore"))
async def cmd_restore(message: Message):
    if not _is_allowed(message):
        return
    doc = message.document
    if (doc.file_size or 0) > backup.MAX_ZIP_BYTES:
        return await message.answer(RESTORE_ERRORS["too_big"])
    try:
        buf = io.BytesIO()
        await bot.download(doc, destination=buf)
        payload = buf.getvalue()
        backup.validate_zip(payload)  # лише перевірка, дані ще не змінено
        # запобіжник: поточний стан повертаємо адміну ДО того, як щось перезаписати
        await _send_backup(message.chat.id, "↩️ Копія стану ДО відновлення (на випадок, якщо архів виявився не тим)")
        names = backup.restore_zip(payload)
    except ValueError as e:
        return await message.answer("❌ " + RESTORE_ERRORS.get(str(e), "Архів не підходить."))
    except Exception:
        log.exception("Відновлення з резервної копії")
        return await message.answer("❌ Не вдалося відновити дані.")
    alert_stats._cache.clear()
    await message.answer(f"✅ Дані відновлено з архіву (файлів: {len(names)}). Зміни вже діють.")


async def watch_alerts():
    pending_notifications: list[tuple[str, str | None]] = []

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                event = await alert_watcher.poll_once(session)
                should_notify = _alert_notifications_enabled()
                if event == "ended" or (event in ("started", "level_changed") and config.NOTIFY_ON_START):
                    asyncio.create_task(_personal_alert(event, alert_watcher.level))

                if event == "ended" and should_notify:
                    pending_notifications.append(("ended", None))
                elif event == "started" and config.NOTIFY_ON_START and should_notify:
                    pending_notifications.append(("started", alert_watcher.level))
                elif event == "level_changed" and config.NOTIFY_ON_START and should_notify:
                    pending_notifications.append(("level_changed", alert_watcher.level))
                elif event in ("started", "ended", "level_changed"):
                    log.info("Сповіщення про %s пропущено: адмін вимкнув їх у застосунку", event)

                if event == "started":
                    current, _, _, _ = find_current_and_next(datetime.now(KYIV_TZ))
                    if current is not None:
                        log.info("Питаю адмінів, чи відпустили з %s-го уроку", current["number"])
                        await ask_admins_if_dismissed(current, datetime.now(KYIV_TZ).date())
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep the monitor alive even if one poll or a related action fails.
                log.exception("Помилка під час перевірки стану тривоги")

            # Do not discard a state change when Telegram is temporarily
            # unavailable. Retry the oldest notification on the next poll.
            if pending_notifications:
                event, level = pending_notifications[0]
                try:
                    if event == "ended":
                        text = format_status_message("🟢 Відбій повітряної тривоги")
                        sent = await bot.send_message(config.CHAT_ID, text, parse_mode=ParseMode.HTML)
                        alert_notifications.replace_active(sent.message_id)
                        log.info("Відбій тривоги надіслано в чат")
                    elif event == "started":
                        emoji, label = _level_emoji_and_label(level)
                        sent = await bot.send_message(
                            config.CHAT_ID,
                            f"{emoji} <b>Тривога · {escape(config.REGION_TITLE)}</b>\n{escape(label)}",
                            parse_mode=ParseMode.HTML,
                        )
                        alert_notifications.replace_active(sent.message_id)
                        log.info("Тривогу надіслано в чат (рівень: %s)", level)
                    else:
                        emoji, label = _level_emoji_and_label(level)
                        sent = await bot.send_message(
                            config.CHAT_ID,
                            f"⚠️ <b>Рівень змінився</b>\n{emoji} {escape(label)} · {escape(config.REGION_TITLE)}",
                            parse_mode=ParseMode.HTML,
                        )
                        alert_notifications.replace_active(sent.message_id)
                        log.info("Оновлений рівень тривоги надіслано в чат: %s", level)
                    pending_notifications.pop(0)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Не вдалося надіслати сповіщення про тривогу; повторю спробу")

            await _flush_alert_message_deletions()
            await asyncio.sleep(config.POLL_INTERVAL_SECONDS)


async def main():
    api.MINIAPP_URL_FN = _miniapp_url
    try:
        added = users.seed_from_activity()
        if added:
            log.info("До реєстру користувачів додано з активності застосунку: %s", added)
    except Exception:
        log.exception("Не вдалося заповнити реєстр користувачів")
    await api.start(bot, alert_watcher)
    asyncio.create_task(watch_alerts())
    asyncio.create_task(watch_staleness())
    if config.POWER_ENABLED:
        asyncio.create_task(watch_power())
    asyncio.create_task(changes_dispatcher())
    asyncio.create_task(weekly_backup())
    asyncio.create_task(morning_digest())
    asyncio.create_task(lesson_reminders())
    asyncio.create_task(week_type_sunday_reminder())
    asyncio.create_task(remote_confirmation_daily())
    if MINIAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Розклад", web_app=WebAppInfo(url=_miniapp_url()))
            )
        except Exception:
            log.exception("Не вдалося встановити кнопку меню міні-застосунку")
    log.info("Бот запущен, слежу за регионом: %s", config.REGION_TITLE)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
