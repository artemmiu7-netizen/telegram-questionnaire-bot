import asyncio
import html
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    FSInputFile,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

# ============================================================
# НАСТРОЙКИ
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID_RAW = os.getenv("ADMIN_ID")
UNIVERSITY_URL = "https://mi.university/"
MOSCOW_TZ = ZoneInfo("Europe/Moscow")
SITE_PHOTO = "university_site.png"
OPEN_DAY_PHOTO = "open_day.png"
MANAGER_USERNAME = "artemMIU"
MANAGER_NAME = "Артем"
MANAGER_URL = f"https://t.me/{MANAGER_USERNAME}"
UNIVERSITY_ADDRESS = "Ленинградский проспект, д. 17"
CONSENT_TEXT = "Я даю согласие на обработку персональных данных."
GOOGLE_SCRIPT_URL = os.getenv("GOOGLE_SCRIPT_URL", "")
GOOGLE_SHEET_SECRET = os.getenv("GOOGLE_SHEET_SECRET", "")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в переменных окружения.")

if not ADMIN_ID_RAW:
    raise RuntimeError("ADMIN_ID не задан в переменных окружения.")

try:
    ADMIN_ID = int(ADMIN_ID_RAW)
except ValueError as exc:
    raise RuntimeError("ADMIN_ID должен быть числом.") from exc


EXAMS = [
    "Обществознание",
    "Математика (профиль)",
    "История",
    "Иностранный язык",
    "Литература",
    "Информатика",
    "География",
    "Физика",
    "Химия",
    "Биология",
]

CAREERS = [
    "Продажи",
    "IT, телеком",
    "Финансы",
    "Туризм, рестораны",
    "Юриспруденция",
    "Искусство, медиа",
    "Госслужба",
]


class Form(StatesGroup):
    consent = State()
    contact = State()
    school = State()
    class_number = State()
    specialty_code = State()
    surname = State()
    name = State()
    patronymic = State()
    student_phone = State()
    exams = State()
    career = State()
    other_career = State()
    summary = State()
    open_day_offer = State()
    open_day_date = State()
    open_day_time = State()


bot = Bot(BOT_TOKEN)
dp = Dispatcher()


def esc(value) -> str:
    return html.escape(str(value or ""))


def normalize_phone(raw) -> str:
    """Приводит номер к виду 7XXXXXXXXXX (для российских номеров)."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 11 and digits[0] in "78":
        return "7" + digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return "7" + digits
    return digits


TEXT_ANSWER_ERROR = (
    "Пожалуйста, введите ответ обычным текстом "
    "(без команд и не длиннее 150 символов)."
)


def clean_text_answer(message: Message, max_len: int = 150):
    """Возвращает текст ответа или None, если ответ не подходит
    (стикер, фото, команда вроде /command1, слишком длинный текст)."""
    text = (message.text or "").strip()
    if not text or text.startswith("/") or len(text) > max_len:
        return None
    return text


NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё '’\-]{1,49}$")
NAME_ERROR = (
    "Пожалуйста, введите только буквы (без цифр и символов), "
    "например: Иванов."
)


def clean_name_answer(message: Message):
    """Фамилия/имя/отчество: только буквы, пробел, дефис, апостроф.
    Возвращает аккуратно отформатированное значение или None."""
    value = clean_text_answer(message, 50)
    if value is None:
        return None
    value = " ".join(value.split())
    if not NAME_RE.match(value):
        return None
    return value.title()


def manager_contact(data: dict):
    """Имя и ссылка закреплённого менеджера (из листа «Менеджеры»).
    Если контакт менеджера не указан — менеджер по умолчанию."""
    contact = (data.get("manager_contact") or "").strip()
    url = ""
    if contact.startswith("@") and len(contact) > 1:
        url = f"https://t.me/{contact[1:]}"
    elif contact.startswith("https://t.me/"):
        url = contact
    elif contact.startswith("t.me/"):
        url = f"https://{contact}"
    if not url:
        return MANAGER_NAME, MANAGER_URL
    name = (data.get("manager_name") or "").strip() or MANAGER_NAME
    return name, url


async def notify_manager(result, text: str):
    """Уведомляет менеджера, чья ссылка использована (Telegram ID берётся
    из листа «Менеджеры» через ответ Apps Script)."""
    if not isinstance(result, dict):
        return
    manager = result.get("manager") or {}
    chat_id = str(manager.get("telegram_id") or "").strip()
    if not chat_id.isdigit() or int(chat_id) == ADMIN_ID:
        return
    try:
        await bot.send_message(int(chat_id), text, parse_mode="HTML")
    except Exception:
        logging.exception("Не удалось отправить уведомление менеджеру %s.", chat_id)


def _send_to_google_sheet(payload: dict) -> bool:
    action = str(payload.get("action", "unknown"))
    uz_code = str(payload.get("uz_code", "") or "")
    logging.info(
        "GS_SYNC_BEGIN action=%s url_configured=%s secret_configured=%s uz_code=%s",
        action,
        bool(GOOGLE_SCRIPT_URL),
        bool(GOOGLE_SHEET_SECRET),
        uz_code or "(none)",
    )

    if not GOOGLE_SCRIPT_URL or not GOOGLE_SHEET_SECRET:
        logging.error(
            "GS_SYNC_CONFIG_MISSING url_configured=%s secret_configured=%s",
            bool(GOOGLE_SCRIPT_URL),
            bool(GOOGLE_SHEET_SECRET),
        )
        return False

    body = json.dumps(
        {**payload, "secret": GOOGLE_SHEET_SECRET},
        ensure_ascii=False,
    ).encode("utf-8")

    request = urllib.request.Request(
        GOOGLE_SCRIPT_URL,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            status_code = getattr(response, "status", None)
            result = response.read().decode("utf-8", errors="replace")

        # Do not log phone numbers, names, or the shared secret.
        logging.info(
            "GS_SYNC_HTTP_RESPONSE action=%s status=%s body=%s",
            action,
            status_code,
            result[:1000],
        )

        try:
            parsed = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            logging.error(
                "GS_SYNC_INVALID_RESPONSE action=%s response_was_not_json",
                action,
            )
            return False

        if not isinstance(parsed, dict) or parsed.get("ok") is not True:
            logging.error(
                "GS_SYNC_REJECTED action=%s error=%s response=%s",
                action,
                parsed.get("error", "unexpected_response") if isinstance(parsed, dict) else "unexpected_response",
                result[:1000],
            )
            return False

        logging.info(
            "GS_SYNC_SUCCESS action=%s row=%s uz_code=%s uz_name=%s",
            action,
            parsed.get("row", ""),
            parsed.get("uz_code", ""),
            parsed.get("uz_name", ""),
        )
        return parsed

    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")[:1000]
        logging.error(
            "GS_SYNC_HTTP_ERROR action=%s status=%s body=%s",
            action,
            exc.code,
            error_body,
        )
        return False
    except (urllib.error.URLError, TimeoutError) as exc:
        logging.exception("GS_SYNC_NETWORK_ERROR action=%s error=%s", action, exc)
        return False
    except Exception:
        logging.exception("GS_SYNC_UNEXPECTED_ERROR action=%s", action)
        return False


async def sync_contact_to_google(
    user, phone: str, source: str = "", uz_code: str = "", manager_code: str = ""
):
    return await asyncio.to_thread(
        _send_to_google_sheet,
        {
            "action": "contact",
            "telegram_id": user.id,
            "username": f"@{user.username}" if user.username else "",
            "first_name": user.first_name or "",
            "last_name": user.last_name or "",
            "phone": phone,
            "consent": "Да",
            "source": source,
            "uz_code": uz_code,
            "manager_code": manager_code,
        },
    )


async def sync_form_to_google(data: dict, user):
    return await asyncio.to_thread(
        _send_to_google_sheet,
        {
            "action": "questionnaire",
            "telegram_id": user.id,
            "username": f"@{user.username}" if user.username else "",
            "first_name": user.first_name or "",
            "last_name": user.last_name or "",
            "consent_phone": data.get("consent_phone", ""),
            "phone": data.get("consent_phone", ""),
            "source": data.get("source", "Не указан"),
            "uz_code": data.get("uz_code", ""),
            "manager_code": data.get("manager_code", ""),
            "school": data.get("school", ""),
            "class_number": data.get("class_number", ""),
            "specialty_code": data.get("specialty_code", ""),
            "surname": data.get("surname", ""),
            "name": data.get("name", ""),
            "patronymic": data.get("patronymic", ""),
            "student_phone": data.get("student_phone", ""),
            "exams": ", ".join(data.get("exams", [])),
            "career": ", ".join(data.get("career", [])),
            "consent": "Да",
        },
    )


async def sync_booking_to_google(user, data: dict, status="Записан на ДОД"):
    # Отправляем оба набора ключей для совместимости с версиями Apps Script.
    return await asyncio.to_thread(
        _send_to_google_sheet,
        {
            "action": "booking",
            "telegram_id": user.id,
            "username": f"@{user.username}" if user.username else "",
            "booking_date": data.get("open_day_date", ""),
            "booking_time": data.get("open_day_time", ""),
            "open_day_date": data.get("open_day_date", ""),
            "open_day_time": data.get("open_day_time", ""),
            "booking_status": status,
            "source": data.get("source", "Не указан"),
            "uz_code": data.get("uz_code", ""),
            "manager_code": data.get("manager_code", ""),
        },
    )


def start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text="✅ Дать согласие",
                callback_data="consent_yes",
            )],
        ]
    )


def phone_share_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(
                text="📱 Поделиться номером Telegram",
                request_contact=True,
            )],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data="back",
            )]
        ]
    )


def class_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🏫 Школа", callback_data="class:11"),
                InlineKeyboardButton(text="🎓 Колледж", callback_data="class:college"),
            ],
            [InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data="back",
            )],
        ]
    )


def exams_keyboard(selected=None) -> InlineKeyboardMarkup:
    selected = selected or []
    rows = []

    for item in EXAMS:
        rows.append([
            InlineKeyboardButton(
                text=f"{'✅' if item in selected else '⬜'} {item}",
                callback_data=f"exam:{item}",
            )
        ])

    rows.append([
        InlineKeyboardButton(text="✅ Готово", callback_data="exam_done")
    ])
    rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data="back")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def careers_keyboard(selected=None) -> InlineKeyboardMarkup:
    selected = selected or []
    rows = []

    for item in CAREERS:
        rows.append([
            InlineKeyboardButton(
                text=f"{'✅' if item in selected else '⬜'} {item}",
                callback_data=f"career:{item}",
            )
        ])

    rows.append([
        InlineKeyboardButton(text="✏️ Другое", callback_data="career_other")
    ])
    rows.append([
        InlineKeyboardButton(text="✅ Готово", callback_data="career_done")
    ])
    rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data="back")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def summary_keyboard(data=None) -> InlineKeyboardMarkup:
    data = data or {}
    rows = [
        [InlineKeyboardButton(text="🏫 Изменить учебное заведение", callback_data="edit:school")],
        [InlineKeyboardButton(text="🎓 Изменить вариант обучения", callback_data="edit:class")],
        [InlineKeyboardButton(text="👤 Изменить ФИО", callback_data="edit:name")],
    ]
    if data.get("class_number") != "Колледж":
        rows.append([InlineKeyboardButton(text="📝 Изменить ЕГЭ", callback_data="edit:exams")])
    rows.extend([
        [InlineKeyboardButton(text="💼 Изменить карьеру", callback_data="edit:career")],
        [InlineKeyboardButton(text="✅ Поделиться анкетой", callback_data="submit_form")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)



async def ask_school_type(message: Message, state: FSMContext):
    await message.answer(
        "🎓 <b>Где вы учитесь?</b>\n\nВыберите школу или колледж:",
        parse_mode="HTML",
        reply_markup=class_keyboard(),
    )
    await state.set_state(Form.class_number)


async def ask_school(message: Message, state: FSMContext):
    data = await state.get_data()
    school_type = data.get("class_number", "Школа")
    label = "школы" if school_type == "Школа" else "колледжа"
    await message.answer(
        f"🏫 <b>Название учебного заведения</b>\n\nВведите название {label}:",
        parse_mode="HTML",
        reply_markup=back_keyboard(),
    )
    await state.set_state(Form.school)


async def ask_surname(message: Message, state: FSMContext):
    await message.answer(
        "👤 <b>ФИО</b>\n\nВведите фамилию:",
        parse_mode="HTML",
        reply_markup=back_keyboard(),
    )
    await state.set_state(Form.surname)


async def ask_name(message: Message, state: FSMContext):
    await message.answer(
        "👤 Теперь введите имя:",
        parse_mode="HTML",
        reply_markup=back_keyboard(),
    )
    await state.set_state(Form.name)


async def ask_patronymic(message: Message, state: FSMContext):
    await message.answer(
        "👤 Теперь введите отчество:",
        parse_mode="HTML",
        reply_markup=back_keyboard(),
    )
    await state.set_state(Form.patronymic)


async def ask_student_phone(message: Message, state: FSMContext):
    # Используем уже подтверждённый контакт Telegram, не просим номер повторно.
    data = await state.get_data()
    await state.update_data(student_phone=data.get("consent_phone", ""))
    if data.get("class_number") == "Колледж":
        await ask_career(message, state)
    else:
        await ask_exams(message, state)


async def ask_exams(message: Message, state: FSMContext):
    data = await state.get_data()
    await message.answer(
        "📝 <b>ЕГЭ</b>\n\n"
        "Выберите один или несколько предметов:",
        parse_mode="HTML",
        reply_markup=exams_keyboard(data.get("exams", [])),
    )
    await state.set_state(Form.exams)


async def ask_career(message: Message, state: FSMContext):
    data = await state.get_data()
    await message.answer(
        "💼 <b>Карьерная сфера</b>\n\n"
        "Выберите один или несколько вариантов:",
        parse_mode="HTML",
        reply_markup=careers_keyboard(data.get("career", [])),
    )
    await state.set_state(Form.career)


async def show_summary(message: Message, state: FSMContext):
    data = await state.get_data()
    exams = "\n".join(f"• {esc(x)}" for x in data.get("exams", [])) or "не выбраны"
    careers = "\n".join(f"• {esc(x)}" for x in data.get("career", [])) or "не выбраны"

    await message.answer(
        "📋 <b>Проверьте анкету</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"🏫 <b>Учебное заведение:</b> {esc(data.get('school'))}\n"
        f"🎓 <b>Вариант обучения:</b> {esc(data.get('class_number'))}\n"
        f"🏷 <b>Код специальности:</b> {esc(data.get('specialty_code') or 'не требуется')}\n\n"
        f"👤 <b>Фамилия:</b> {esc(data.get('surname'))}\n"
        f"👤 <b>Имя:</b> {esc(data.get('name'))}\n"
        f"👤 <b>Отчество:</b> {esc(data.get('patronymic'))}\n\n"
        f"📱 <b>Телефон ученика:</b> {esc(data.get('student_phone'))}\n"
        f"📝 <b>ЕГЭ:</b>\n{exams}\n\n"
        f"💼 <b>Карьера:</b>\n{careers}\n",
        parse_mode="HTML",
        reply_markup=summary_keyboard(data),
    )
    await state.set_state(Form.summary)


def build_admin_message(data, user, consent_phone: str) -> str:
    username = f"@{user.username}" if user.username else "не указан"
    full_name = " ".join(x for x in [user.first_name, user.last_name] if x) or "не указано"

    exams = "\n".join(f"• {esc(x)}" for x in data.get("exams", [])) or "не выбраны"
    careers = "\n".join(f"• {esc(x)}" for x in data.get("career", [])) or "не выбраны"

    return (
        "🆕 <b>НОВЫЙ ЛИД</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"👤 <b>Имя:</b> {esc(full_name)}\n"
        f"💬 <b>Telegram:</b> {esc(username)}\n"
        f"🆔 <b>Telegram ID:</b> {user.id}\n"
        f"📱 <b>Телефон Telegram:</b> {esc(consent_phone)}\n"
        f"📍 <b>Источник:</b> {esc(data.get('source') or 'Не указан')}\n"
        "🔐 <b>Согласие:</b> Да\n"
        f"📅 <b>Время:</b> {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}\n\n"
        "📋 <b>Анкета:</b>\n"
        f"🏫 Учебное заведение: {esc(data.get('school'))}\n"
        f"🎓 Вариант обучения: {esc(data.get('class_number'))}\n"
        f"🏷 Код специальности: {esc(data.get('specialty_code') or 'не требуется')}\n"
        f"👤 {esc(data.get('surname'))} {esc(data.get('name'))} {esc(data.get('patronymic'))}\n"
        f"📱 {esc(data.get('student_phone'))}\n"
        f"📝 {exams}\n"
        f"💼 {careers}"
    )


# ============================================================
# ДЕНЬ ОТКРЫТЫХ ДВЕРЕЙ
# ============================================================
SLOT_MIN_LEAD = timedelta(minutes=30)  # запись минимум за 30 минут до начала


def open_day_hours(day) -> list:
    """Свободные часовые слоты на дату (по Москве).
    Пн–Пт 09:00–19:00, Сб 10:00–16:00, Вс — выходной.
    Для сегодняшнего дня прошедшие слоты не показываются."""
    if day.weekday() < 5:
        hours = list(range(9, 19))  # последний старт 18:00
    elif day.weekday() == 5:
        hours = list(range(10, 16))  # последний старт 15:00
    else:
        return []

    now = datetime.now(MOSCOW_TZ)
    if day < now.date():
        return []
    if day == now.date():
        earliest = now + SLOT_MIN_LEAD
        hours = [
            h for h in hours
            if datetime(day.year, day.month, day.day, h, tzinfo=MOSCOW_TZ) >= earliest
        ]
    return hours


def next_open_days(days_ahead: int = 14):
    """Ближайшие даты со свободными слотами; воскресенье и дни без слотов
    (например, сегодня вечером) не показываются."""
    today = datetime.now(MOSCOW_TZ).date()
    dates = []

    for offset in range(days_ahead):
        day = today + timedelta(days=offset)
        if open_day_hours(day):
            dates.append(day)

    return dates


def open_day_dates_keyboard() -> InlineKeyboardMarkup:
    rows = []
    dates = next_open_days(14)

    weekday_names = [
        "Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"
    ]

    for day in dates:
        label = f"{weekday_names[day.weekday()]} {day.strftime('%d.%m')}"
        rows.append([
            InlineKeyboardButton(
                text=label,
                callback_data=f"open_date:{day.isoformat()}",
            )
        ])

    rows.append([
        InlineKeyboardButton(
            text="⏭️ Не записываться",
            callback_data="open_skip",
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def open_day_times_keyboard(selected_date: datetime.date) -> InlineKeyboardMarkup:
    hours = open_day_hours(selected_date)

    rows = []
    for hour in hours:
        rows.append([
            InlineKeyboardButton(
                text=f"{hour:02d}:00",
                callback_data=f"open_time:{hour:02d}:00",
            )
        ])

    rows.append([
        InlineKeyboardButton(
            text="⬅️ Назад к датам",
            callback_data="open_time_back",
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


async def offer_open_day(message: Message, state: FSMContext):
    caption = (
        "🚪 <b>День открытых дверей</b>\n\n"
        "Хотите записаться на День открытых дверей?\n\n"
        "📅 Пн–Пт: 09:00–19:00\n"
        "📅 Сб: 10:00–16:00\n"
        "📅 Вс: выходной\n\n"
        "Доступны часовые слоты."
    )

    try:
        await message.answer_photo(
            FSInputFile(OPEN_DAY_PHOTO),
            caption=caption,
            parse_mode="HTML",
        )
    except (FileNotFoundError, OSError):
        await message.answer(caption, parse_mode="HTML")

    await message.answer(
        "Выберите действие:",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Записаться", callback_data="open_start")],
                [InlineKeyboardButton(text="⏭️ Не записываться", callback_data="open_skip")],
            ]
        ),
    )
    await state.set_state(Form.open_day_offer)


async def finish_open_day(message: Message, state: FSMContext, user=None):
    data = await state.get_data()
    open_date = data.get("open_day_date")
    open_time = data.get("open_day_time")

    # message здесь — сообщение бота, поэтому пользователя берём из callback.
    # Раньше в таблицу попадали Telegram ID и username самого бота.
    user = user or message.from_user
    manager_name, manager_url = manager_contact(data)
    if open_date and open_time:
        try:
            selected = datetime.fromisoformat(open_date).date()
        except ValueError:
            selected = None

        if selected:
            weekday_names_full = [
                "понедельник", "вторник", "среда",
                "четверг", "пятница", "суббота", "воскресенье"
            ]
            appointment_text = (
                f"{weekday_names_full[selected.weekday()]}, "
                f"{selected.strftime('%d.%m.%Y')} в {open_time}"
            )
        else:
            appointment_text = f"{open_date} {open_time}"

        username = f"@{user.username}" if user.username else "не указан"
        full_name = " ".join(
            x for x in [user.first_name, user.last_name] if x
        ) or "не указано"

        STATS["bookings"] += 1
        try:
            await bot.send_message(
                ADMIN_ID,
                "🚪 <b>ЗАПИСЬ НА ДЕНЬ ОТКРЫТЫХ ДВЕРЕЙ</b>\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"👤 <b>Имя:</b> {esc(full_name)}\n"
                f"💬 <b>Telegram:</b> {esc(username)}\n"
                f"🆔 <b>Telegram ID:</b> {user.id}\n"
                f"📱 <b>Телефон:</b> {esc(data.get('consent_phone') or 'не предоставлен')}\n"
                f"📅 <b>Дата и время:</b> {esc(appointment_text)}\n"
                f"📍 <b>Источник:</b> {esc(data.get('source') or 'Не указан')}",
                parse_mode="HTML",
            )
        except Exception:
            logging.exception("Не удалось отправить уведомление о записи на ДОД.")

        sheet_saved = await sync_booking_to_google(
            user,
            data,
            status="Записан на ДОД",
        )
        await notify_manager(
            sheet_saved,
            "🚪 <b>Запись на День открытых дверей</b>\n\n"
            f"👤 {esc(full_name)} ({esc(username)})\n"
            f"📱 {esc(data.get('consent_phone') or 'не указан')}\n"
            f"📅 {esc(appointment_text)}",
        )
        if not sheet_saved:
            logging.error(
                "Запись на ДОД для Telegram ID %s не подтверждена Google Sheets.",
                user.id,
            )
            try:
                await bot.send_message(
                    ADMIN_ID,
                    "⚠️ <b>ПРОВЕРЬ ЗАПИСЬ НА ДОД ВРУЧНУЮ</b>\n\n"
                    f"Telegram ID: {user.id}\n"
                    f"Дата и время: {esc(appointment_text)}\n"
                    "Google Sheets не подтвердил сохранение.",
                    parse_mode="HTML",
                )
            except Exception:
                logging.exception("Не удалось отправить предупреждение об ошибке записи.")

            user_message = (
                "⚠️ <b>Почти готово!</b>\n"
                f"📅 Вы выбрали: {esc(appointment_text)}\n"
                "Не получилось автоматически подтвердить запись в таблице. "
                "Пожалуйста, напишите менеджеру, чтобы мы закрепили время."
            )
        else:
            user_message = (
                "✅ <b>Вы записаны!</b>\n"
                f"📅 {esc(appointment_text)}\n"
                f"📍 {UNIVERSITY_ADDRESS}\n\n"
                "До встречи!"
            )

        await message.answer(
            user_message,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(
                        text=f"💬 Написать менеджеру ({manager_name})",
                        url=manager_url,
                    )]
                ]
            ),
        )
    else:
        await message.answer(
            "Спасибо! Будем рады видеть вас в Московском международном университете."
        )

    await state.clear()


# ============================================================
# START: СНАЧАЛА СОГЛАСИЕ
# ============================================================
@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    start_arg = parts[1].strip() if len(parts) > 1 else ""

    # Формат персональной ссылки: /start uz_<КОД_УЗ>_mgr_<КОД_МЕНЕДЖЕРА>
    # Сохраняем только коды, а не Telegram ID из пользовательского параметра.
    uz_code = ""
    manager_code = ""
    if start_arg.lower().startswith("uz_"):
        payload = start_arg[3:]
        lower_payload = payload.lower()
        marker = "_mgr_"
        marker_index = lower_payload.find(marker)
        if marker_index >= 0:
            uz_code = payload[:marker_index].strip().upper()
            manager_code = payload[marker_index + len(marker):].strip().upper()
        else:
            uz_code = payload.strip().upper()
        source = f"УЗ:{uz_code}" + (f"; менеджер:{manager_code}" if manager_code else "")
    else:
        source = start_arg or "Не указан"

    await state.update_data(
        consent_phone=None,
        source=source,
        uz_code=uz_code,
        manager_code=manager_code,
    )

    # Сразу уведомляем администратора о запуске бота.
    # Номер телефона без отдельной отправки контакта не доступен.
    user = message.from_user
    STATS["starts"] += 1
    now_ts = time.monotonic()
    last_notify = _last_start_notify.get(user.id)
    if last_notify is None or now_ts - last_notify >= START_NOTIFY_INTERVAL:
        _last_start_notify[user.id] = now_ts
        try:
            await bot.send_message(
                ADMIN_ID,
                (
                    "🟢 <b>Пользователь нажал /start</b>\n\n"
                    f"👤 Имя: {esc(user.first_name or '')} {esc(user.last_name or '')}\n"
                    f"💬 Telegram: {esc('@' + user.username if user.username else 'не указан')}\n"
                    f"🆔 Telegram ID: {user.id}\n"
                    f"📍 Источник: {esc(source)}\n"
                    "📱 Телефон: пока не предоставлен"
                ),
                parse_mode="HTML",
            )
        except Exception:
            logging.exception("Не удалось отправить уведомление о /start администратору.")

    opening_text = (
        "🎓 <b>Добро пожаловать!</b>\n\n"
        "Пройдите короткий опросник ММУ, чтобы мы могли "
        "подобрать для вас полезную информацию об университете."
    )
    site_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🌐 Открыть сайт ММУ", url=UNIVERSITY_URL)
    ]])
    try:
        await message.answer_photo(
            FSInputFile(SITE_PHOTO),
            caption=opening_text,
            parse_mode="HTML",
            reply_markup=site_keyboard,
        )
    except (FileNotFoundError, OSError):
        await message.answer(opening_text, parse_mode="HTML", reply_markup=site_keyboard)

    # Сразу просим номер (отдельного шага согласия нет).
    # Согласие — нажатие кнопки «Поделиться номером», об этом сказано в тексте.
    await message.answer(
        "📱 <b>Поделитесь своим номером телефона</b>\n\n"
        "Нажмите кнопку «📱 Поделиться номером Telegram» внизу экрана.\n\n"
        "<i>Нажимая кнопку, вы даёте согласие на обработку персональных данных.</i>",
        parse_mode="HTML",
        reply_markup=phone_share_keyboard(),
    )
    await state.set_state(Form.contact)


BOT_COMMANDS = [
    BotCommand(command="start", description="Пройти анкету"),
    BotCommand(command="menu", description="Сайт, адрес и связь с менеджером"),
    BotCommand(command="privacy", description="Мои данные и их удаление"),
    BotCommand(command="cancel", description="Отменить заполнение"),
]

# Счётчики с момента запуска (хранятся в памяти, при перезапуске обнуляются).
STATS = {
    "since": datetime.now(MOSCOW_TZ),
    "starts": 0,
    "forms": 0,
    "bookings": 0,
    "errors": 0,
}

# Не чаще раза в 10 минут уведомляем администратора о повторном /start одного человека.
START_NOTIFY_INTERVAL = 600
_last_start_notify: dict = {}


def menu_keyboard(data=None) -> InlineKeyboardMarkup:
    manager_name, manager_url = manager_contact(data or {})
    map_url = (
        "https://yandex.ru/maps/?text="
        + urllib.parse.quote(f"Москва, {UNIVERSITY_ADDRESS}")
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌐 Сайт ММУ", url=UNIVERSITY_URL)],
        [InlineKeyboardButton(text="📍 Как добраться", url=map_url)],
        [InlineKeyboardButton(text=f"💬 Написать менеджеру ({manager_name})", url=manager_url)],
    ])


@dp.message(Command("menu", "help"))
async def menu_command(message: Message, state: FSMContext):
    # Не сбрасываем состояние: можно заглянуть в меню посреди анкеты.
    data = await state.get_data()
    await message.answer(
        "📋 <b>Меню</b>\n\n"
        f"🏛 {esc(UNIVERSITY_ADDRESS)}\n\n"
        "/start — пройти анкету и записаться на День открытых дверей\n"
        "/cancel — отменить заполнение",
        parse_mode="HTML",
        reply_markup=menu_keyboard(data),
    )


@dp.message(Command("privacy"))
async def privacy_command(message: Message):
    await message.answer(
        "🔐 <b>Ваши данные</b>\n\n"
        "Мы храним то, что вы указали в анкете: номер телефона, ФИО, учебное "
        "заведение, выбранные предметы и сферы, запись на День открытых дверей. "
        "Данные нужны только для связи с вами по поступлению.\n\n"
        "Вы можете в любой момент попросить удалить их — нажмите кнопку ниже, "
        "и менеджер свяжется с вами.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="🗑 Попросить удалить мои данные",
                callback_data="privacy_delete",
            )
        ]]),
    )


@dp.callback_query(F.data == "privacy_delete")
async def privacy_delete(callback: CallbackQuery):
    user = callback.from_user
    username = f"@{user.username}" if user.username else "не указан"
    try:
        await bot.send_message(
            ADMIN_ID,
            "🗑 <b>ЗАПРОС НА УДАЛЕНИЕ ДАННЫХ</b>\n\n"
            f"👤 {esc(user.first_name or '')} {esc(user.last_name or '')}\n"
            f"💬 {esc(username)}\n"
            f"🆔 Telegram ID: {user.id}\n\n"
            "Удалите строки этого человека в Google Таблице и свяжитесь с ним.",
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось передать запрос на удаление данных.")
        await callback.answer(
            "Не получилось отправить запрос. Напишите менеджеру через /menu.",
            show_alert=True,
        )
        return
    await callback.answer()
    await callback.message.edit_text(
        "✅ Запрос отправлен. Менеджер удалит ваши данные и свяжется с вами."
    )


@dp.message(Command("stats", "status"), F.from_user.id == ADMIN_ID)
async def admin_status(message: Message):
    since = STATS["since"].strftime("%d.%m.%Y %H:%M")
    await message.answer(
        "📊 <b>Статус бота</b>\n\n"
        f"🕒 Работает с: {since} (МСК)\n"
        f"▶️ Нажали /start: {STATS['starts']}\n"
        f"📋 Анкет отправлено: {STATS['forms']}\n"
        f"🚪 Записей на ДОД: {STATS['bookings']}\n"
        f"⚠️ Ошибок: {STATS['errors']}\n\n"
        f"📄 Google Таблицы: {'подключены' if GOOGLE_SCRIPT_URL and GOOGLE_SHEET_SECRET else 'НЕ настроены'}\n\n"
        "<i>Счётчики обнуляются при перезапуске бота.</i>",
        parse_mode="HTML",
    )


@dp.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "❌ Заполнение отменено.\n\nНажмите /start для нового заполнения.",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.callback_query(Form.consent, F.data == "consent_yes")
async def consent_yes(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text(
        "✅ <b>Согласие получено.</b>\n\n"
        "Московский международный университет — официальный сайт:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🌐 Открыть сайт ММУ", url=UNIVERSITY_URL)
        ]]),
    )
    await callback.message.answer(
        "📱 <b>Поделитесь своим номером телефона</b>\n\n"
        "Чтобы продолжить анкету, нажмите кнопку «Поделиться номером Telegram». "
        "Ручной ввод и пропуск номера недоступны.",
        parse_mode="HTML",
        reply_markup=phone_share_keyboard(),
    )
    await state.set_state(Form.contact)


# ============================================================
# КОНТАКТ СРАЗУ ПОСЛЕ СОГЛАСИЯ
# ============================================================
@dp.message(Form.contact, F.contact)
async def save_contact(message: Message, state: FSMContext):
    contact = message.contact
    user = message.from_user

    # Принимаем только контакт самого пользователя.
    if contact.user_id is not None and contact.user_id != user.id:
        await message.answer(
            "Пожалуйста, отправьте именно свой номер телефона.",
            reply_markup=phone_share_keyboard(),
        )
        return

    phone = normalize_phone(contact.phone_number)
    current_data = await state.get_data()
    source = current_data.get("source", "Не указан")
    uz_code = current_data.get("uz_code", "")
    manager_code = current_data.get("manager_code", "")
    logging.info(
        "CONTACT_HANDLER_STARTED telegram_id=%s source=%s uz_code=%s",
        user.id,
        source,
        uz_code or "(none)",
    )
    await state.update_data(consent_phone=phone)
    sheet_saved = await sync_contact_to_google(
        user, phone, source, uz_code, manager_code
    )
    if isinstance(sheet_saved, dict) and isinstance(sheet_saved.get("manager"), dict):
        await state.update_data(
            manager_name=sheet_saved["manager"].get("name", ""),
            manager_contact=sheet_saved["manager"].get("contact", ""),
        )
    await notify_manager(
        sheet_saved,
        "📩 <b>Новый контакт по вашей ссылке</b>\n\n"
        f"👤 {esc(user.first_name or '')} {esc(user.last_name or '')}\n"
        f"💬 {esc('@' + user.username if user.username else 'username не указан')}\n"
        f"📱 {esc(phone)}\n"
        f"📍 {esc(source)}",
    )
    logging.info(
        "CONTACT_SYNC_RESULT saved=%s telegram_id=%s uz_code=%s",
        bool(sheet_saved),
        user.id,
        uz_code or "(none)",
    )
    if not sheet_saved:
        logging.error(
            "CONTACT_SYNC_FAILED telegram_id=%s uz_code=%s",
            user.id,
            uz_code or "(none)",
        )

    try:
        await bot.send_message(
            ADMIN_ID,
            (
                "📩 <b>Новый контакт</b>\n\n"
                f"👤 Имя: {esc(user.first_name or '')} {esc(user.last_name or '')}\n"
                f"💬 Telegram: {esc('@' + user.username if user.username else 'не указан')}\n"
                f"🆔 Telegram ID: {user.id}\n"
                f"📱 Номер: {esc(phone)}\n"
                f"📍 Источник: {esc(source)}\n"
                "🔐 Согласие: Да"
            ),
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось отправить контакт администратору.")
        await message.answer(
            "⚠️ Не удалось передать номер ответственному сотруднику. "
            "Попробуйте ещё раз.",
            reply_markup=phone_share_keyboard(),
        )
        return

    # Сайт уже показан сразу после согласия; продолжаем анкету без повторного фото/ссылки.
    await message.answer(
        "🎓 <b>Спасибо!</b> Теперь заполним короткую анкету.",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    await ask_school_type(message, state)


@dp.message(Form.contact)
async def contact_not_shared(message: Message, state: FSMContext):
    await message.answer(
        "Чтобы продолжить, нажмите «📱 Поделиться номером Telegram» и отправьте свой контакт.",
        reply_markup=phone_share_keyboard(),
    )


# ============================================================
# АНКЕТА
# ============================================================
@dp.message(Form.school)
async def school(message: Message, state: FSMContext):
    value = clean_text_answer(message)
    if value is None:
        await message.answer(TEXT_ANSWER_ERROR)
        return
    await state.update_data(school=value)
    await ask_surname(message, state)


@dp.callback_query(Form.class_number, F.data.startswith("class:"))
async def class_selected(callback: CallbackQuery, state: FSMContext):
    value = callback.data.split(":", 1)[1]
    display_value = "Колледж" if value == "college" else "Школа"
    await state.update_data(class_number=display_value, exams=[])
    await callback.answer()
    await callback.message.edit_text(f"Вы выбрали: {esc(display_value)}")
    await ask_school(callback.message, state)


@dp.callback_query(Form.class_number, F.data == "back")
async def class_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer("Это первый вопрос анкеты.", show_alert=True)


@dp.message(Form.surname)
async def surname(message: Message, state: FSMContext):
    value = clean_name_answer(message)
    if value is None:
        await message.answer(NAME_ERROR)
        return
    await state.update_data(surname=value)
    await ask_name(message, state)


@dp.message(Form.name)
async def name(message: Message, state: FSMContext):
    value = clean_name_answer(message)
    if value is None:
        await message.answer(NAME_ERROR)
        return
    await state.update_data(name=value)
    await ask_patronymic(message, state)


@dp.message(Form.patronymic)
async def patronymic(message: Message, state: FSMContext):
    value = clean_name_answer(message)
    if value is None:
        await message.answer(NAME_ERROR)
        return
    await state.update_data(patronymic=value)
    await ask_student_phone(message, state)


# Кнопка «⬅️ Назад» на шагах с вводом текста (раньше не работала).
@dp.callback_query(Form.school, F.data == "back")
async def school_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_school_type(callback.message, state)


@dp.callback_query(Form.surname, F.data == "back")
async def surname_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_school(callback.message, state)


@dp.callback_query(Form.name, F.data == "back")
async def name_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_surname(callback.message, state)


@dp.callback_query(Form.patronymic, F.data == "back")
async def patronymic_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_name(callback.message, state)


@dp.callback_query(Form.specialty_code, F.data == "back")
async def specialty_code_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_career(callback.message, state)


@dp.callback_query(Form.exams, F.data.startswith("exam:"))
async def exam_toggle(callback: CallbackQuery, state: FSMContext):
    item = callback.data.split(":", 1)[1]
    data = await state.get_data()
    selected = data.get("exams", [])

    if item in selected:
        selected.remove(item)
    else:
        selected.append(item)

    await state.update_data(exams=selected)
    await callback.message.edit_reply_markup(
        reply_markup=exams_keyboard(selected)
    )
    await callback.answer()


@dp.callback_query(Form.exams, F.data == "exam_done")
async def exams_done(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()

    if not data.get("exams"):
        await callback.answer(
            "Выберите хотя бы один предмет.",
            show_alert=True,
        )
        return

    await callback.answer()
    await callback.message.edit_text("✅ Предметы сохранены.")
    await ask_career(callback.message, state)


@dp.callback_query(Form.exams, F.data == "back")
async def exams_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_student_phone(callback.message, state)


@dp.callback_query(Form.career, F.data.startswith("career:"))
async def career_toggle(callback: CallbackQuery, state: FSMContext):
    item = callback.data.split(":", 1)[1]
    data = await state.get_data()
    selected = data.get("career", [])

    if item in selected:
        selected.remove(item)
    else:
        selected.append(item)

    await state.update_data(career=selected)
    await callback.message.edit_reply_markup(
        reply_markup=careers_keyboard(selected)
    )
    await callback.answer()


@dp.callback_query(Form.career, F.data == "career_other")
async def career_other(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text(
        "✏️ Напишите свой вариант сферы карьеры:",
    )
    await state.set_state(Form.other_career)


@dp.message(Form.other_career)
async def other_career(message: Message, state: FSMContext):
    value = clean_text_answer(message)
    if value is None:
        await message.answer(TEXT_ANSWER_ERROR)
        return

    data = await state.get_data()
    selected = [x for x in data.get("career", []) if not x.startswith("Другое:")]
    selected.append(f"Другое: {value}")
    await state.update_data(career=selected)
    data = await state.get_data()
    if data.get("class_number") == "Колледж":
        await message.answer(
            "🏷 <b>Код специальности</b>\n\nВведите код специальности колледжа:",
            parse_mode="HTML",
            reply_markup=back_keyboard(),
        )
        await state.set_state(Form.specialty_code)
    else:
        await show_summary(message, state)


@dp.callback_query(Form.career, F.data == "career_done")
async def career_done(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()

    if not data.get("career"):
        await callback.answer(
            "Выберите хотя бы один вариант.",
            show_alert=True,
        )
        return

    await callback.answer()
    await callback.message.edit_text("✅ Карьерная сфера сохранена.")
    data = await state.get_data()
    if data.get("class_number") == "Колледж":
        await callback.message.answer(
            "🏷 <b>Код специальности</b>\n\nВведите код специальности колледжа:",
            parse_mode="HTML",
            reply_markup=back_keyboard(),
        )
        await state.set_state(Form.specialty_code)
    else:
        await show_summary(callback.message, state)


@dp.message(Form.specialty_code)
async def specialty_code(message: Message, state: FSMContext):
    value = clean_text_answer(message, 50)
    if value is None:
        await message.answer("Введите код специальности текстом (например, 38.02.01).")
        return
    await state.update_data(specialty_code=value)
    await show_summary(message, state)


@dp.callback_query(Form.career, F.data == "back")
async def career_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_exams(callback.message, state)


# ============================================================
# РЕДАКТИРОВАНИЕ / ОТПРАВКА АНКЕТЫ
# ============================================================
@dp.callback_query(Form.summary, F.data == "edit:school")
async def edit_school(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_school(callback.message, state)


@dp.callback_query(Form.summary, F.data == "edit:class")
async def edit_class(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_school_type(callback.message, state)


@dp.callback_query(Form.summary, F.data == "edit:name")
async def edit_name(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_surname(callback.message, state)


@dp.callback_query(Form.summary, F.data == "edit:phones")
async def edit_phones(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_student_phone(callback.message, state)


@dp.callback_query(Form.summary, F.data == "edit:exams")
async def edit_exams(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_exams(callback.message, state)


@dp.callback_query(Form.summary, F.data == "edit:career")
async def edit_career(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    await ask_career(callback.message, state)


@dp.callback_query(Form.summary, F.data == "submit_form")
async def submit_form(callback: CallbackQuery, state: FSMContext):
    # Защита от двойного нажатия. aiogram определяет состояние ДО блокировки
    # пользователя, поэтому два быстрых клика проходят фильтр оба. Перепроверяем
    # состояние уже внутри обработчика и выходим из него сразу, данные остаются.
    if await state.get_state() != Form.summary.state:
        await callback.answer()
        return
    await state.set_state(None)
    data = await state.get_data()
    user = callback.from_user
    consent_phone = data.get("consent_phone") or data.get("student_phone") or "не указан"

    try:
        await bot.send_message(
            ADMIN_ID,
            build_admin_message(data, user, consent_phone),
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось отправить анкету администратору.")
        await callback.answer()
        await callback.message.edit_text(
            "⚠️ Не удалось отправить анкету. Попробуйте ещё раз."
        )
        await state.clear()
        return

    STATS["forms"] += 1
    await callback.answer("Анкета отправлена!")
    form_result = await sync_form_to_google(data, user)
    await notify_manager(
        form_result,
        build_admin_message(data, user, consent_phone),
    )

    await callback.message.edit_text(
        "✅ <b>Анкета отправлена.</b>\n\n"
        "Спасибо за заполнение!",
        parse_mode="HTML",
    )
    await offer_open_day(callback.message, state)


@dp.callback_query(Form.summary, F.data == "cancel_form")
async def cancel_form(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    await callback.message.edit_text(
        "❌ Заполнение анкеты отменено.\n\n"
        "Чтобы начать снова, нажмите /start."
    )


# ============================================================
# ЗАПИСЬ НА ДЕНЬ ОТКРЫТЫХ ДВЕРЕЙ
# ============================================================
@dp.callback_query(Form.open_day_offer, F.data == "open_start")
async def open_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text(
        "📅 <b>Выберите дату</b>\n\n"
        "Воскресенье — выходной и не предлагается.",
        parse_mode="HTML",
        reply_markup=open_day_dates_keyboard(),
    )
    await state.set_state(Form.open_day_date)


@dp.callback_query(Form.open_day_offer, F.data == "open_skip")
async def open_skip(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text(
        "Спасибо! Вы можете записаться на День открытых дверей сейчас "
        "или вернуться к информации позже."
    )
    await callback.message.answer(
        "Что хотите сделать?",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📅 Записаться на День открытых дверей", callback_data="open_again")],
                [InlineKeyboardButton(text="↩️ Вернуться", callback_data="open_return")],
            ]
        ),
    )
    await state.set_state(Form.open_day_offer)


@dp.callback_query(Form.open_day_offer, F.data == "open_again")
async def open_again(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text(
        "📅 <b>Выберите дату</b>\n\n"
        "Воскресенье — выходной и не предлагается.",
        parse_mode="HTML",
        reply_markup=open_day_dates_keyboard(),
    )
    await state.set_state(Form.open_day_date)


@dp.callback_query(Form.open_day_offer, F.data == "open_return")
async def open_return(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    data = await state.get_data()
    manager_name, manager_url = manager_contact(data)
    await callback.message.edit_text(
        f"👤 <b>Ваш менеджер — {esc(manager_name)}</b>\n"
        f"💬 Telegram: {esc(manager_url)}\n\n"
        "Если захотите записаться позже, можете снова обратиться к менеджеру.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"💬 Написать {manager_name}", url=manager_url)],
        ]),
    )
    await state.clear()


@dp.callback_query(Form.open_day_date, F.data.startswith("open_date:"))
async def open_date_selected(callback: CallbackQuery, state: FSMContext):
    raw_date = callback.data.split(":", 1)[1]

    try:
        selected_date = datetime.fromisoformat(raw_date).date()
    except ValueError:
        await callback.answer("Некорректная дата.", show_alert=True)
        return

    # Дополнительная защита от воскресенья и прошедших дат.
    if not open_day_hours(selected_date):
        await callback.answer(
            "На эту дату свободного времени не осталось. Выберите другую.",
            show_alert=True,
        )
        return

    await state.update_data(open_day_date=selected_date.isoformat())
    await callback.answer()

    weekday_names_full = [
        "понедельник", "вторник", "среда",
        "четверг", "пятница", "суббота", "воскресенье"
    ]

    await callback.message.edit_text(
        f"🗓 <b>{weekday_names_full[selected_date.weekday()]}, "
        f"{selected_date.strftime('%d.%m.%Y')}</b>\n\n"
        "Выберите время проведения:",
        parse_mode="HTML",
        reply_markup=open_day_times_keyboard(selected_date),
    )
    await state.set_state(Form.open_day_time)


@dp.callback_query(Form.open_day_time, F.data == "open_time_back")
async def open_time_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text(
        "📅 <b>Выберите дату</b>",
        parse_mode="HTML",
        reply_markup=open_day_dates_keyboard(),
    )
    await state.set_state(Form.open_day_date)


@dp.callback_query(Form.open_day_time, F.data.startswith("open_time:"))
async def open_time_selected(callback: CallbackQuery, state: FSMContext):
    time_value = callback.data.split(":", 1)[1]

    # Защита от двойного клика (см. submit_form): состояние перепроверяем здесь.
    if await state.get_state() != Form.open_day_time.state:
        await callback.answer()
        return

    # Пока пользователь выбирал, слот мог стать прошедшим.
    data = await state.get_data()
    try:
        chosen_day = datetime.fromisoformat(data.get("open_day_date", "")).date()
        chosen_hour = int(time_value.split(":", 1)[0])
    except (ValueError, TypeError):
        await callback.answer("Некорректное время.", show_alert=True)
        return
    if chosen_hour not in open_day_hours(chosen_day):
        await callback.answer(
            "Это время уже недоступно. Выберите другое.",
            show_alert=True,
        )
        await callback.message.edit_reply_markup(
            reply_markup=open_day_times_keyboard(chosen_day)
        )
        return

    await state.update_data(open_day_time=time_value)
    # Защита от двойного нажатия: повторный клик попадёт в «неактивную кнопку»,
    # а не создаст вторую запись. Данные состояния сохраняются.
    await state.set_state(None)
    await callback.answer()

    await finish_open_day(callback.message, state, callback.from_user)


@dp.message()
async def fallback_message(message: Message, state: FSMContext):
    # Всё, что не подошло ни под один шаг анкеты (последний message-обработчик).
    if await state.get_state() is None:
        data = await state.get_data()
        await message.answer(
            "Нажмите /start, чтобы пройти анкету и записаться на День открытых дверей, "
            "или напишите менеджеру.",
            reply_markup=menu_keyboard(data),
        )
    else:
        await message.answer(
            "Пожалуйста, выберите вариант кнопкой в сообщении выше. "
            "Чтобы начать заново — /start, чтобы отменить — /cancel."
        )


_last_admin_error_alert = 0.0


@dp.error()
async def on_error(event: ErrorEvent):
    global _last_admin_error_alert
    STATS["errors"] += 1
    logging.error("Необработанная ошибка в обработчике", exc_info=event.exception)

    # Пользователю — понятный ответ вместо «зависшей» кнопки.
    try:
        update = event.update
        if update.callback_query:
            await update.callback_query.answer(
                "Что-то пошло не так. Нажмите /start и попробуйте ещё раз.",
                show_alert=True,
            )
        elif update.message:
            await update.message.answer(
                "Что-то пошло не так. Нажмите /start и попробуйте ещё раз."
            )
    except Exception:
        logging.exception("Не удалось сообщить пользователю об ошибке.")

    # Администратору — не чаще раза в минуту, чтобы не засыпать при сбое.
    now = time.monotonic()
    if now - _last_admin_error_alert > 60:
        _last_admin_error_alert = now
        try:
            await bot.send_message(
                ADMIN_ID,
                "⚠️ <b>Ошибка в боте</b>\n"
                f"<code>{esc(type(event.exception).__name__)}: "
                f"{esc(str(event.exception)[:300])}</code>\n"
                "Подробности — в логах Deployka.",
                parse_mode="HTML",
            )
        except Exception:
            logging.exception("Не удалось уведомить администратора об ошибке.")
    return True


@dp.callback_query()
async def stale_button(callback: CallbackQuery, state: FSMContext):
    # Нажата кнопка из старого сообщения — не оставляем «часики».
    await callback.answer(
        "Эта кнопка уже неактивна. Нажмите /start, чтобы начать заново.",
        show_alert=True,
    )


async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    try:
        await bot.set_my_commands(BOT_COMMANDS)
    except Exception:
        logging.exception("Не удалось установить меню команд.")
    print("Telegram questionnaire bot is running")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
