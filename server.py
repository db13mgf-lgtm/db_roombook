import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from datetime import datetime, time, timedelta
from functools import partial
from pathlib import Path
from aiohttp import web
import aiohttp_cors
import psycopg2

from db import DatabaseManager

# Настройка логирования и путей к файлам проекта
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("roombook.server")

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "index.html"

routes = web.RouteTableDef()
db = DatabaseManager()

# Настройки доступа в админку (берём из окружения, если заданы)
ADMIN_LOGIN = os.getenv("ROOMBOOK_ADMIN_LOGIN", "admin")
ADMIN_PASSWORD = os.getenv("ROOMBOOK_ADMIN_PASSWORD", "admin123")
ADMIN_SECRET = os.getenv("ROOMBOOK_ADMIN_SECRET", "roombook-local-dev-secret-key")
ACTIVE_ADMIN_TOKENS: set[str] = set()

# Разрешаем только кириллицу, пробелы и дефис (для двойных имён/фамилий)
CYRILLIC_NAME_RE = re.compile(r"^[А-ЯЁа-яё]+(?:[\s-][А-ЯЁа-яё]+)*$")


def make_token(login: str) -> str:
    # Подписываем токен сессии HMAC-SHA256
    nonce = secrets.token_hex(16)
    sig = hmac.new(
        ADMIN_SECRET.encode("utf-8"),
        f"{login}:{nonce}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{nonce}.{sig}"


def is_admin_authorized(request) -> bool:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    token = auth.removeprefix("Bearer ").strip()
    return token in ACTIVE_ADMIN_TOKENS


def require_admin(request) -> web.Response | None:
    if not is_admin_authorized(request):
        return json_response(
            {"error": "Требуется вход в учётную запись администратора."},
            status=401,
        )
    return None


def json_dumps_rus(obj, **kwargs):
    # Не экранируем кириллицу и приводим даты/прочее к строке при необходимости
    kwargs.setdefault("ensure_ascii", False)
    kwargs.setdefault("default", str)
    return json.dumps(obj, **kwargs)


json_response = partial(web.json_response, dumps=json_dumps_rus)


def validate_cyrillic_name(value: str, field_label: str, required: bool = True) -> str | None:
    cleaned = re.sub(r"\s+", " ", (value or "").strip())
    if not cleaned:
        if required:
            raise ValueError(f"Поле «{field_label}» обязательно для заполнения.")
        return None
    if not CYRILLIC_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"Поле «{field_label}» должно содержать только русские буквы (для двойных фамилий/имён допускается дефис «-»)."
        )
    return cleaned


def translate_db_error(exc: psycopg2.Error) -> str:
    # Переводим ошибки ограничений и БД в понятные сообщения для фронта
    raw = (exc.pgerror or str(exc) or "").strip()
    first_line = raw.splitlines()[0] if raw else ""
    first_line = re.sub(r"^(?:ОШИБКА|ERROR)\s*:\s*", "", first_line, flags=re.IGNORECASE).strip()

    if "chk_booking_time_range" in raw:
        return "Время окончания бронирования должно быть позже времени начала."
    if "chk_single_bookable_object" in raw or "chk_booking_target" in raw or "exactly one" in raw.lower():
        return "Необходимо выбрать ровно один объект: переговорную, коворкинг целиком или рабочее место."
    if "unique" in raw.lower() or "дубликат" in first_line.lower():
        return "Запись с такими уникальными данными уже существует."
    if "foreign key" in raw.lower() or "внешнего ключа" in first_line.lower():
        return "Выбран несуществующий пользователь или объект пространства."
    if "not-null" in raw.lower() or "null value" in raw.lower():
        return "Не заполнены обязательные поля бронирования."

    return first_line or "Не удалось сохранить данные в базе PostgreSQL."


def normalize_phone(raw_phone: str) -> str:
    # Приводим российский номер к виду +7 (XXX) XXX-XX-XX
    digits = re.sub(r"\D", "", raw_phone or "")
    if len(digits) == 10:
        digits = "7" + digits
    elif len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]

    if len(digits) != 11 or not digits.startswith("7"):
        raise ValueError("Введите корректный номер телефона РФ из 11 цифр (например, +7 (999) 111-22-33).")

    return f"+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def parse_half_hour_slot(date_str: str, slot_str: str, is_end: bool = False) -> datetime:
    d = datetime.strptime(date_str, "%Y-%m-%d").date()
    slot = (slot_str or "").strip()
    if slot == "24:00":
        if not is_end:
            raise ValueError("24:00 можно выбрать только как время окончания.")
        return datetime.combine(d, time(23, 59, 59))
    m = re.fullmatch(r"(\d{2}):(\d{2})", slot)
    if not m:
        raise ValueError("Некорректный формат времени.")
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh < 0 or hh > 23 or mm not in (0, 30):
        raise ValueError("Допустим выбор времени с шагом 30 минут (минуты 00 или 30).")
    return datetime.combine(d, time(hh, mm))


def parse_booking_times(data: dict) -> tuple[datetime, datetime]:
    if data.get("booking_date") and data.get("start_slot") and data.get("end_slot"):
        start_time = parse_half_hour_slot(data["booking_date"], data["start_slot"], is_end=False)
        end_time = parse_half_hour_slot(data["booking_date"], data["end_slot"], is_end=True)
    else:
        start_time = datetime.fromisoformat(data["start_time"])
        end_time = datetime.fromisoformat(data["end_time"])

    if start_time.date() != end_time.date():
        raise ValueError("Бронирование доступно только в пределах одних суток.")
    if end_time <= start_time:
        raise ValueError("Время окончания бронирования должно быть позже времени начала.")
    return start_time, end_time


def find_adjacent_seats(free_seats: list[dict], needed: int) -> list[str]:
    # Пытаемся подобрать подряд идущие номера мест, если есть такая серия
    if needed <= 1 or len(free_seats) < needed:
        return [s["seat_code"] for s in free_seats[:needed]]
    for i in range(len(free_seats) - needed + 1):
        chunk = free_seats[i : i + needed]
        codes = [s["seat_code"] for s in chunk]
        nums = []
        seq_ok = True
        for c in codes:
            m = re.search(r"(\d+)$", c or "")
            if not m:
                seq_ok = False
                break
            nums.append(int(m.group(1)))
        if seq_ok and all(nums[k] + 1 == nums[k + 1] for k in range(len(nums) - 1)):
            return codes
    return [s["seat_code"] for s in free_seats[:needed]]


def find_or_create_user(last_name: str, first_name: str, middle_name: str | None, raw_phone: str) -> dict:
    phone = normalize_phone(raw_phone)
    existing = db.fetch_all(
        """
        SELECT user_id, last_name, first_name, middle_name, phone
        FROM users
        WHERE phone = %s
        LIMIT 1
        """,
        (phone,),
    )
    if existing:
        return existing[0]

    clean_last = validate_cyrillic_name(last_name, "Фамилия", required=True)
    clean_first = validate_cyrillic_name(first_name, "Имя", required=True)
    clean_middle = validate_cyrillic_name(middle_name or "", "Отчество", required=False)

    return db.execute_returning(
        """
        INSERT INTO users (last_name, first_name, middle_name, phone)
        VALUES (%s, %s, %s, %s)
        RETURNING user_id, last_name, first_name, middle_name, phone
        """,
        (clean_last, clean_first, clean_middle, phone),
    )


@routes.get("/ok")
async def healthcheck(request):
    return web.Response(text="RoomBook API is alive!")


@routes.get("/")
async def index_page(request):
    if not INDEX_FILE.exists():
        return web.Response(text="Файл index.html не найден рядом с server.py", status=404)
    return web.Response(text=INDEX_FILE.read_text(encoding="utf-8"), content_type="text/html")


# --- Вход и выход администратора ---

@routes.post("/admin/login")
async def admin_login(request):
    try:
        data = await request.json()
    except Exception:
        return json_response({"error": "Некорректный формат запроса входа."}, status=400)

    login = (data.get("login") or "").strip()
    password = data.get("password") or ""

    if login != ADMIN_LOGIN or password != ADMIN_PASSWORD:
        return json_response({"error": "Неверный логин или пароль администратора."}, status=401)

    token = make_token(login)
    ACTIVE_ADMIN_TOKENS.add(token)
    return json_response({"token": token, "login": login})


@routes.post("/admin/logout")
async def admin_logout(request):
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        ACTIVE_ADMIN_TOKENS.discard(auth.removeprefix("Bearer ").strip())
    return json_response({"ok": True})


# --- Клиенты, помещения, рабочие места и сетка занятости ---

@routes.get("/users")
async def get_users(request):
    denied = require_admin(request)
    if denied:
        return denied
    rows = db.fetch_all("""
        SELECT
            user_id,
            last_name,
            first_name,
            middle_name,
            CONCAT_WS(' ', last_name, first_name, middle_name) AS fio,
            phone
        FROM users
        ORDER BY last_name, first_name, user_id
    """)
    return json_response({"users": rows})


@routes.get("/users/lookup")
async def lookup_user_by_phone(request):
    raw_phone = request.rel_url.query.get("phone", "")
    try:
        phone = normalize_phone(raw_phone)
    except ValueError as exc:
        return json_response({"found": False, "error": str(exc)}, status=400)

    rows = db.fetch_all(
        """
        SELECT
            user_id,
            last_name,
            first_name,
            middle_name,
            CONCAT_WS(' ', last_name, first_name, middle_name) AS fio,
            phone
        FROM users
        WHERE phone = %s
        LIMIT 1
        """,
        (phone,),
    )
    if rows:
        return json_response({"found": True, "phone": phone, "user": rows[0]})
    return json_response({"found": False, "phone": phone, "user": None})


@routes.get("/spaces")
async def get_spaces(request):
    rooms = db.fetch_all("SELECT room_id, name, location, capacity FROM meeting_rooms ORDER BY room_id")
    coworkings = db.fetch_all("SELECT coworking_id, name, location, total_capacity FROM coworkings ORDER BY coworking_id")
    workstations = db.fetch_all("""
        SELECT w.workstation_id, w.coworking_id, c.name AS coworking_name,
               w.seat_code, w.has_pc, w.pc_specs, w.monitors_count, w.extra_equipment
        FROM workstations w
        JOIN coworkings c ON c.coworking_id = w.coworking_id
        ORDER BY w.workstation_id
    """)
    return json_response({
        "meeting_rooms": rooms,
        "coworkings": coworkings,
        "workstations": workstations,
    })


@routes.get("/coworkings/search-seats")
async def search_coworking_seats(request):
    # Подбор коворкингов, где хватает свободных мест на заданный интервал
    q = request.rel_url.query
    try:
        seats_needed = int(q.get("seats_needed") or 2)
        if seats_needed < 1:
            raise ValueError("Количество мест должно быть не менее 1.")
        if q.get("booking_date") and q.get("start_slot") and q.get("end_slot"):
            start_dt = parse_half_hour_slot(q["booking_date"], q["start_slot"], is_end=False)
            end_dt = parse_half_hour_slot(q["booking_date"], q["end_slot"], is_end=True)
        else:
            start_dt = datetime.fromisoformat(q["start_time"])
            end_dt = datetime.fromisoformat(q["end_time"])

        if start_dt.date() != end_dt.date():
            raise ValueError("Подбор доступен только в пределах одних суток.")
        if end_dt <= start_dt:
            raise ValueError("Время окончания должно быть позже времени начала.")
    except (KeyError, TypeError, ValueError) as exc:
        return json_response({"error": str(exc)}, status=400)

    coworkings = db.fetch_all("SELECT coworking_id, name, location, total_capacity FROM coworkings ORDER BY coworking_id")
    all_seats = db.fetch_all("""
        SELECT workstation_id, coworking_id, seat_code, has_pc, pc_specs, monitors_count, extra_equipment
        FROM workstations
        ORDER BY coworking_id, workstation_id
    """)

    whole_busy = db.fetch_all(
        """
        SELECT DISTINCT coworking_id
        FROM bookings
        WHERE status = 'active'
          AND coworking_id IS NOT NULL
          AND %s < end_time AND %s > start_time
        """,
        (start_dt, end_dt),
    )
    whole_busy_ids = {r["coworking_id"] for r in whole_busy}

    busy_seats = db.fetch_all(
        """
        SELECT DISTINCT workstation_id
        FROM bookings
        WHERE status = 'active'
          AND workstation_id IS NOT NULL
          AND %s < end_time AND %s > start_time
        """,
        (start_dt, end_dt),
    )
    busy_seat_ids = {r["workstation_id"] for r in busy_seats}

    seats_by_cw: dict[int, list[dict]] = {}
    for s in all_seats:
        seats_by_cw.setdefault(s["coworking_id"], []).append(s)

    matched = []
    for cw in coworkings:
        cw_id = cw["coworking_id"]
        if cw_id in whole_busy_ids:
            continue
        cw_seats = seats_by_cw.get(cw_id, [])
        free_seats = [s for s in cw_seats if s["workstation_id"] not in busy_seat_ids]
        if len(free_seats) >= seats_needed:
            matched.append({
                "coworking_id": cw_id,
                "name": cw["name"],
                "location": cw["location"],
                "total_seats": len(cw_seats),
                "free_count": len(free_seats),
                "seats_needed": seats_needed,
                "adjacent_seat_codes": find_adjacent_seats(free_seats, seats_needed),
                "free_seats": free_seats,
            })

    return json_response({
        "seats_needed": seats_needed,
        "start_time": start_dt,
        "end_time": end_dt,
        "coworkings": matched,
    })


@routes.get("/availability")
async def get_day_availability(request):
    # Собираем 48 слотов по 30 минут на выбранный день с учётом связи коворкинга и мест
    q = request.rel_url.query
    obj_type = (q.get("obj_type") or "").strip()
    date_str = (q.get("date") or "").strip()
    try:
        obj_id = int(q["obj_id"])
        day_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except (KeyError, TypeError, ValueError):
        return json_response({"error": "Укажите корректный объект и дату."}, status=400)

    day_start = datetime.combine(day_date, time(0, 0, 0))
    day_end = day_start + timedelta(days=1)

    if obj_type == "room":
        conflict_sql = """
            SELECT b.start_time, b.end_time
            FROM bookings b
            WHERE b.status = 'active'
              AND b.room_id = %s
              AND %s < b.end_time AND %s > b.start_time
        """
        params = (obj_id, day_start, day_end)
    elif obj_type == "coworking":
        conflict_sql = """
            SELECT b.start_time, b.end_time
            FROM bookings b
            LEFT JOIN workstations w ON w.workstation_id = b.workstation_id
            WHERE b.status = 'active'
              AND (b.coworking_id = %s OR w.coworking_id = %s)
              AND %s < b.end_time AND %s > b.start_time
        """
        params = (obj_id, obj_id, day_start, day_end)
    elif obj_type == "workstation":
        conflict_sql = """
            SELECT b.start_time, b.end_time
            FROM bookings b
            JOIN workstations target_w ON target_w.workstation_id = %s
            WHERE b.status = 'active'
              AND (b.workstation_id = target_w.workstation_id OR b.coworking_id = target_w.coworking_id)
              AND %s < b.end_time AND %s > b.start_time
        """
        params = (obj_id, day_start, day_end)
    else:
        return json_response({"error": "Неизвестный тип объекта."}, status=400)

    busy_rows = db.fetch_all(conflict_sql, params)

    slots = []
    for idx in range(48):
        s_dt = day_start + timedelta(minutes=30 * idx)
        e_dt = s_dt + timedelta(minutes=30)
        is_busy = any(s_dt < b["end_time"] and e_dt > b["start_time"] for b in busy_rows)
        start_label = f"{(30 * idx) // 60:02d}:{(30 * idx) % 60:02d}"
        end_minutes = 30 * (idx + 1)
        end_label = "24:00" if end_minutes == 1440 else f"{end_minutes // 60:02d}:{end_minutes % 60:02d}"
        slots.append({
            "start": start_label,
            "end": end_label,
            "busy": is_busy,
        })

    return json_response({"date": date_str, "slots": slots})


# --- Работа с бронированиями ---

BASE_BOOKINGS_SELECT = """
    SELECT
        b.booking_id,
        b.user_id,
        CONCAT_WS(' ', u.last_name, u.first_name, u.middle_name) AS client_fio,
        u.phone,
        b.room_id,
        b.coworking_id,
        b.workstation_id,
        CASE
            WHEN b.room_id IS NOT NULL THEN 'Переговорная: ' || COALESCE(mr.name, '')
            WHEN b.coworking_id IS NOT NULL THEN 'Коворкинг целиком: ' || COALESCE(cw.name, '')
            WHEN b.workstation_id IS NOT NULL THEN 'Место ' || COALESCE(ws.seat_code, '') || ' (' || COALESCE(cw_ws.name, '') || ')'
        END AS booked_object,
        b.start_time,
        b.end_time,
        b.meeting_title,
        b.status,
        b.created_at
    FROM bookings b
    JOIN users u ON u.user_id = b.user_id
    LEFT JOIN meeting_rooms mr ON mr.room_id = b.room_id
    LEFT JOIN coworkings cw ON cw.coworking_id = b.coworking_id
    LEFT JOIN workstations ws ON ws.workstation_id = b.workstation_id
    LEFT JOIN coworkings cw_ws ON cw_ws.coworking_id = ws.coworking_id
"""


@routes.get("/bookings")
async def get_bookings(request):
    denied = require_admin(request)
    if denied:
        return denied

    status_filter = request.rel_url.query.get("status")
    where_sql = ""
    params = ()
    if status_filter in ("active", "cancelled"):
        where_sql = "WHERE b.status = %s"
        params = (status_filter,)

    rows = db.fetch_all(
        f"""
        {BASE_BOOKINGS_SELECT}
        {where_sql}
        ORDER BY b.start_time DESC, b.booking_id DESC
        """,
        params,
    )
    return json_response({"bookings": rows})


@routes.post("/bookings")
async def create_booking(request):
    data = await request.json()
    try:
        if data.get("user_id") not in (None, "", 0):
            denied = require_admin(request)
            if denied:
                return denied
            user_id = int(data["user_id"])
            user_phone = None
        else:
            user = find_or_create_user(
                last_name=data.get("last_name", ""),
                first_name=data.get("first_name", ""),
                middle_name=data.get("middle_name"),
                raw_phone=data.get("phone", ""),
            )
            user_id = user["user_id"]
            user_phone = user["phone"]

        start_time, end_time = parse_booking_times(data)
        meeting_title = (data.get("meeting_title") or "").strip()
        if not meeting_title:
            return json_response({"error": "Укажите название встречи."}, status=400)

        # Если передан список мест — оформляем бронь на каждое по очереди; при сбое откатываем уже созданные
        raw_ws_ids = data.get("workstation_ids")
        if raw_ws_ids is not None:
            if not isinstance(raw_ws_ids, list) or len(raw_ws_ids) == 0:
                return json_response({"error": "Выберите хотя бы одно рабочее место."}, status=400)
            ws_ids = [int(x) for x in raw_ws_ids]
            if len(set(ws_ids)) != len(ws_ids):
                return json_response({"error": "Выбраны повторяющиеся рабочие места."}, status=400)

            created_list = []
            try:
                for ws_id in ws_ids:
                    conflict = db.fetch_all(
                        """
                        SELECT 1
                        FROM bookings b
                        JOIN workstations target_w ON target_w.workstation_id = %s
                        WHERE b.status = 'active'
                          AND (b.workstation_id = target_w.workstation_id OR b.coworking_id = target_w.coworking_id)
                          AND %s < b.end_time AND %s > b.start_time
                        LIMIT 1
                        """,
                        (ws_id, start_time, end_time),
                    )
                    if conflict:
                        raise ValueError(f"Рабочее место (ID {ws_id}) уже занято на выбранный интервал.")

                    rec = db.execute_returning(
                        """
                        INSERT INTO bookings (
                            user_id, room_id, coworking_id, workstation_id,
                            start_time, end_time, meeting_title, status
                        )
                        VALUES (%s, NULL, NULL, %s, %s, %s, %s, 'active')
                        RETURNING booking_id, user_id, room_id, coworking_id, workstation_id,
                                  start_time, end_time, meeting_title, status, created_at
                        """,
                        (user_id, ws_id, start_time, end_time, meeting_title),
                    )
                    created_list.append(rec)
            except (ValueError, psycopg2.Error) as exc:
                for item in created_list:
                    db.execute_returning(
                        "UPDATE bookings SET status = 'cancelled' WHERE booking_id = %s RETURNING booking_id",
                        (item["booking_id"],),
                    )
                msg = translate_db_error(exc) if isinstance(exc, psycopg2.Error) else str(exc)
                return json_response({"error": msg}, status=409)

            return json_response(
                {
                    "booking": created_list[0],
                    "bookings": created_list,
                    "booking_ids": [b["booking_id"] for b in created_list],
                    "phone": user_phone,
                },
                status=201,
            )

        room_id = int(data["room_id"]) if data.get("room_id") not in (None, "", 0) else None
        coworking_id = int(data["coworking_id"]) if data.get("coworking_id") not in (None, "", 0) else None
        workstation_id = int(data["workstation_id"]) if data.get("workstation_id") not in (None, "", 0) else None
    except (KeyError, TypeError, ValueError) as exc:
        return json_response({"error": str(exc)}, status=400)

    chosen_count = sum(x is not None for x in (room_id, coworking_id, workstation_id))
    if chosen_count != 1:
        return json_response(
            {"error": "Необходимо выбрать ровно один объект: переговорную, коворкинг целиком или рабочее место."},
            status=400,
        )

    try:
        created = db.execute_returning(
            """
            INSERT INTO bookings (
                user_id, room_id, coworking_id, workstation_id,
                start_time, end_time, meeting_title, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'active')
            RETURNING booking_id, user_id, room_id, coworking_id, workstation_id,
                      start_time, end_time, meeting_title, status, created_at
            """,
            (user_id, room_id, coworking_id, workstation_id, start_time, end_time, meeting_title),
        )
        return json_response({"booking": created, "phone": user_phone}, status=201)
    except psycopg2.Error as exc:
        human_msg = translate_db_error(exc)
        logger.warning("БД отклонила создание брони: %s | raw: %s", human_msg, exc.pgerror or exc)
        return json_response({"error": human_msg}, status=409)


@routes.post("/bookings/{booking_id}/cancel")
async def cancel_booking(request):
    denied = require_admin(request)
    if denied:
        return denied

    booking_id = int(request.match_info["booking_id"])
    updated = db.execute_returning(
        """
        UPDATE bookings
        SET status = 'cancelled'
        WHERE booking_id = %s AND status = 'active'
        RETURNING booking_id, status
        """,
        (booking_id,),
    )
    if not updated:
        return json_response(
            {"error": "Бронирование не найдено или уже отменено."},
            status=404,
        )
    return json_response({"cancelled": updated})


# --- Справки и отчёты (№ 1–7, доступ только администратору) ---

@routes.get("/reports/free-rooms")
async def report_free_rooms(request):
    denied = require_admin(request)
    if denied:
        return denied

    q = request.rel_url.query
    try:
        start_dt = datetime.fromisoformat(q["start_time"])
        end_dt = datetime.fromisoformat(q["end_time"])
        min_capacity = int(q.get("min_capacity") or 1)
    except (KeyError, ValueError):
        return json_response({"error": "Укажите корректные дату/время и минимальную вместимость."}, status=400)

    if end_dt <= start_dt:
        return json_response({"error": "Время окончания должно быть позже времени начала."}, status=400)

    rows = db.fetch_all(
        """
        SELECT mr.room_id, mr.name, mr.location, mr.capacity
        FROM meeting_rooms mr
        WHERE mr.capacity >= %s
          AND NOT EXISTS (
              SELECT 1 FROM bookings b
              WHERE b.status = 'active'
                AND b.room_id = mr.room_id
                AND %s < b.end_time
                AND %s > b.start_time
          )
        ORDER BY mr.capacity ASC, mr.name ASC
        """,
        (min_capacity, start_dt, end_dt),
    )
    return json_response({"rooms": rows})


@routes.get("/reports/free-coworkings-and-seats")
async def report_free_coworkings_and_seats(request):
    denied = require_admin(request)
    if denied:
        return denied

    q = request.rel_url.query
    try:
        start_dt = datetime.fromisoformat(q["start_time"])
        end_dt = datetime.fromisoformat(q["end_time"])
        min_monitors = int(q.get("min_monitors") or 0)
    except (KeyError, ValueError):
        return json_response({"error": "Укажите корректные дату и время."}, status=400)

    if end_dt <= start_dt:
        return json_response({"error": "Время окончания должно быть позже времени начала."}, status=400)

    only_pc = q.get("only_pc") == "true"
    extra_items = [x.strip() for x in (q.get("extra_equipment") or "").split("|") if x.strip()]

    conditions = ["ws.monitors_count >= %s"]
    params: list = [min_monitors]

    if only_pc:
        conditions.append("ws.has_pc = TRUE")
    if extra_items:
        or_clauses = []
        for item in extra_items:
            or_clauses.append("COALESCE(ws.extra_equipment, '') ILIKE %s")
            params.append(f"%{item}%")
        conditions.append("(" + " OR ".join(or_clauses) + ")")

    params.extend([start_dt, end_dt])
    where_extra = " AND ".join(conditions)

    free_workstations = db.fetch_all(
        f"""
        SELECT ws.workstation_id, cw.name AS coworking_name, cw.location,
               ws.seat_code, ws.has_pc, ws.pc_specs, ws.monitors_count, ws.extra_equipment
        FROM workstations ws
        JOIN coworkings cw ON cw.coworking_id = ws.coworking_id
        WHERE {where_extra}
          AND NOT EXISTS (
              SELECT 1 FROM bookings b
              WHERE b.status = 'active'
                AND %s < b.end_time
                AND %s > b.start_time
                AND (b.workstation_id = ws.workstation_id OR b.coworking_id = ws.coworking_id)
          )
        ORDER BY cw.name ASC, ws.seat_code ASC
        """,
        tuple(params),
    )
    return json_response({"workstations": free_workstations})


@routes.get("/reports/schedule")
async def report_schedule(request):
    denied = require_admin(request)
    if denied:
        return denied

    q = request.rel_url.query
    try:
        start_dt = datetime.fromisoformat(q["start_time"])
        end_dt = datetime.fromisoformat(q["end_time"])
    except (KeyError, ValueError):
        return json_response({"error": "Укажите корректные дату и время."}, status=400)

    if end_dt <= start_dt:
        return json_response({"error": "Время окончания должно быть позже времени начала."}, status=400)

    rows = db.fetch_all(
        f"""
        {BASE_BOOKINGS_SELECT}
        WHERE b.status = 'active'
          AND %s < b.end_time
          AND %s > b.start_time
        ORDER BY booked_object ASC, b.start_time ASC
        """,
        (start_dt, end_dt),
    )
    return json_response({"schedule": rows})


@routes.get("/reports/user-active-bookings")
async def report_user_active_bookings(request):
    denied = require_admin(request)
    if denied:
        return denied

    try:
        user_id = int(request.rel_url.query["user_id"])
    except (KeyError, ValueError):
        return json_response({"error": "Выберите пользователя."}, status=400)

    rows = db.fetch_all(
        f"""
        {BASE_BOOKINGS_SELECT}
        WHERE b.user_id = %s AND b.status = 'active'
        ORDER BY b.start_time ASC
        """,
        (user_id,),
    )
    return json_response({"bookings": rows})


@routes.get("/reports/cancelled-bookings")
async def report_cancelled_bookings(request):
    denied = require_admin(request)
    if denied:
        return denied

    q = request.rel_url.query
    try:
        start_dt = datetime.fromisoformat(q["start_time"])
        end_dt = datetime.fromisoformat(q["end_time"])
    except (KeyError, ValueError):
        return json_response({"error": "Укажите корректные дату и время."}, status=400)

    if end_dt <= start_dt:
        return json_response({"error": "Время окончания должно быть позже времени начала."}, status=400)

    rows = db.fetch_all(
        f"""
        {BASE_BOOKINGS_SELECT}
        WHERE b.status = 'cancelled'
          AND %s < b.end_time
          AND %s > b.start_time
        ORDER BY b.start_time DESC
        """,
        (start_dt, end_dt),
    )
    return json_response({"cancelled": rows})


@routes.get("/reports/space-utilization")
async def report_space_utilization(request):
    # Отчёт № 6: сводка по часам и количеству активных броней за период
    denied = require_admin(request)
    if denied:
        return denied

    q = request.rel_url.query
    try:
        start_dt = datetime.fromisoformat(q["start_time"])
        end_dt = datetime.fromisoformat(q["end_time"])
    except (KeyError, ValueError):
        return json_response({"error": "Укажите корректные начало и окончание периода."}, status=400)

    if end_dt <= start_dt:
        return json_response({"error": "Время окончания должно быть позже времени начала."}, status=400)

    rows = db.fetch_all(
        """
        WITH active_items AS (
            SELECT
                CASE
                    WHEN b.room_id IS NOT NULL THEN 'Переговорная комната'
                    WHEN b.coworking_id IS NOT NULL THEN 'Коворкинг (целиком)'
                    WHEN b.workstation_id IS NOT NULL THEN 'Рабочее место'
                END AS object_type,
                CASE
                    WHEN b.room_id IS NOT NULL THEN COALESCE(mr.name, '')
                    WHEN b.coworking_id IS NOT NULL THEN COALESCE(cw.name, '')
                    WHEN b.workstation_id IS NOT NULL THEN COALESCE(cw_ws.name, '') || ' — ' || COALESCE(ws.seat_code, '')
                END AS object_name,
                EXTRACT(EPOCH FROM (b.end_time - b.start_time)) / 3600.0 AS duration_hours
            FROM bookings b
            LEFT JOIN meeting_rooms mr ON mr.room_id = b.room_id
            LEFT JOIN coworkings cw ON cw.coworking_id = b.coworking_id
            LEFT JOIN workstations ws ON ws.workstation_id = b.workstation_id
            LEFT JOIN coworkings cw_ws ON cw_ws.coworking_id = ws.coworking_id
            WHERE b.status = 'active'
              AND %s < b.end_time
              AND %s > b.start_time
        )
        SELECT
            object_type,
            object_name,
            COUNT(*)::int AS bookings_count,
            ROUND(SUM(duration_hours)::numeric, 2) AS total_hours,
            ROUND(AVG(duration_hours)::numeric, 2) AS avg_hours
        FROM active_items
        GROUP BY object_type, object_name
        ORDER BY total_hours DESC, bookings_count DESC, object_name ASC
        """,
        (start_dt, end_dt),
    )
    return json_response({"utilization": rows})


@routes.get("/reports/client-activity")
async def report_client_activity(request):
    # Отчёт № 7: активность клиентов и процент отмен за период
    denied = require_admin(request)
    if denied:
        return denied

    q = request.rel_url.query
    try:
        start_dt = datetime.fromisoformat(q["start_time"])
        end_dt = datetime.fromisoformat(q["end_time"])
        min_bookings = int(q.get("min_bookings") or 0)
    except (KeyError, ValueError):
        return json_response({"error": "Укажите корректные параметры отчёта."}, status=400)

    if end_dt <= start_dt:
        return json_response({"error": "Время окончания должно быть позже времени начала."}, status=400)
    if min_bookings < 0:
        return json_response({"error": "Минимальное число заявок не может быть отрицательным."}, status=400)

    rows = db.fetch_all(
        """
        SELECT
            u.user_id,
            CONCAT_WS(' ', u.last_name, u.first_name, u.middle_name) AS client_fio,
            u.phone,
            COUNT(*) FILTER (WHERE b.status = 'active')::int AS active_count,
            COUNT(*) FILTER (WHERE b.status = 'cancelled')::int AS cancelled_count,
            COUNT(*)::int AS total_count,
            CASE
                WHEN COUNT(*) > 0 THEN ROUND((COUNT(*) FILTER (WHERE b.status = 'cancelled')::numeric / COUNT(*)::numeric) * 100, 1)
                ELSE 0.0
            END AS cancellation_rate
        FROM users u
        JOIN bookings b ON b.user_id = u.user_id
        WHERE %s < b.end_time
          AND %s > b.start_time
        GROUP BY u.user_id, u.last_name, u.first_name, u.middle_name, u.phone
        HAVING COUNT(*) >= %s
        ORDER BY total_count DESC, active_count DESC, u.last_name ASC
        """,
        (start_dt, end_dt, min_bookings),
    )
    return json_response({"clients": rows})


def create_app():
    app = web.Application()
    app.add_routes(routes)

    cors = aiohttp_cors.setup(
        app,
        defaults={
            "*": aiohttp_cors.ResourceOptions(
                allow_credentials=True,
                expose_headers="*",
                allow_headers="*",
            )
        },
    )
    for route in list(app.router.routes()):
        if not isinstance(route.resource, web.StaticResource):
            cors.add(route)
    return app


if __name__ == "__main__":
    host = os.getenv("ROOMBOOK_HOST", "127.0.0.1")
    port = int(os.getenv("ROOMBOOK_PORT", "8080"))
    web.run_app(create_app(), host=host, port=port)
