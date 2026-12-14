-- =========================================================
-- База данных RoomBook (PostgreSQL)
-- Схема таблиц, ограничения целостности, индексы и триггер
-- =========================================================

DROP TABLE IF EXISTS bookings CASCADE;
DROP TABLE IF EXISTS workstations CASCADE;
DROP TABLE IF EXISTS coworkings CASCADE;
DROP TABLE IF EXISTS meeting_rooms CASCADE;
DROP TABLE IF EXISTS users CASCADE;

-- 1. Пользователи (клиенты)
CREATE TABLE users (
    user_id INT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    last_name VARCHAR(60) NOT NULL,
    first_name VARCHAR(60) NOT NULL,
    middle_name VARCHAR(60),
    phone VARCHAR(30) NOT NULL UNIQUE
);

-- 2. Переговорные комнаты
CREATE TABLE meeting_rooms (
    room_id INT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE,
    location VARCHAR(150) NOT NULL,
    capacity INT NOT NULL CHECK (capacity > 0)
);

-- 3. Коворкинги
CREATE TABLE coworkings (
    coworking_id INT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE,
    location VARCHAR(150) NOT NULL,
    total_capacity INT NOT NULL CHECK (total_capacity > 0)
);

-- 4. Рабочие места в коворкингах
CREATE TABLE workstations (
    workstation_id INT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    coworking_id INT NOT NULL REFERENCES coworkings(coworking_id) ON DELETE CASCADE,
    seat_code VARCHAR(30) NOT NULL,
    has_pc BOOLEAN NOT NULL DEFAULT FALSE,
    pc_specs VARCHAR(200),
    monitors_count INT NOT NULL DEFAULT 0 CHECK (monitors_count >= 0),
    extra_equipment VARCHAR(200),
    CONSTRAINT uq_coworking_seat UNIQUE (coworking_id, seat_code),
    CONSTRAINT chk_pc_specs CHECK (has_pc = TRUE OR pc_specs IS NULL)
);

-- 5. Бронирования
CREATE TABLE bookings (
    booking_id INT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id INT NOT NULL REFERENCES users(user_id),
    room_id INT REFERENCES meeting_rooms(room_id),
    coworking_id INT REFERENCES coworkings(coworking_id),
    workstation_id INT REFERENCES workstations(workstation_id),
    start_time TIMESTAMP NOT NULL,
    end_time TIMESTAMP NOT NULL,
    meeting_title VARCHAR(200) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_booking_time_range CHECK (end_time > start_time),
    CONSTRAINT chk_booking_status CHECK (status IN ('active', 'cancelled')),
    CONSTRAINT chk_single_bookable_object CHECK (
        (room_id IS NOT NULL)::int +
        (coworking_id IS NOT NULL)::int +
        (workstation_id IS NOT NULL)::int = 1
    )
);

-- Индексы
CREATE INDEX idx_workstations_coworking_id ON workstations(coworking_id);
CREATE INDEX idx_bookings_user_id ON bookings(user_id);
CREATE INDEX idx_bookings_room_id ON bookings(room_id) WHERE room_id IS NOT NULL;
CREATE INDEX idx_bookings_coworking_id ON bookings(coworking_id) WHERE coworking_id IS NOT NULL;
CREATE INDEX idx_bookings_workstation_id ON bookings(workstation_id) WHERE workstation_id IS NOT NULL;
CREATE INDEX idx_bookings_time_interval ON bookings(start_time, end_time);

-- Триггерная функция контроля правил бронирования
CREATE OR REPLACE FUNCTION fn_check_booking_rules()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_parent_coworking_id INT;
    v_conflict_count INT;
BEGIN
    IF TG_OP = 'INSERT' AND NEW.status = 'active' AND NEW.start_time < CURRENT_TIMESTAMP THEN
        RAISE EXCEPTION 'Нельзя создать бронирование в прошедшем времени';
    END IF;

    IF NEW.status = 'active' THEN
        IF NEW.room_id IS NOT NULL THEN
            SELECT COUNT(*)
            INTO v_conflict_count
            FROM bookings b
            WHERE b.status = 'active'
              AND b.room_id = NEW.room_id
              AND b.booking_id <> COALESCE(NEW.booking_id, -1)
              AND NEW.start_time < b.end_time
              AND NEW.end_time > b.start_time;

            IF v_conflict_count > 0 THEN
                RAISE EXCEPTION 'Переговорная комната уже забронирована на пересекающийся интервал времени';
            END IF;

        ELSIF NEW.coworking_id IS NOT NULL THEN
            SELECT COUNT(*)
            INTO v_conflict_count
            FROM bookings b
            LEFT JOIN workstations w ON w.workstation_id = b.workstation_id
            WHERE b.status = 'active'
              AND b.booking_id <> COALESCE(NEW.booking_id, -1)
              AND NEW.start_time < b.end_time
              AND NEW.end_time > b.start_time
              AND (
                  b.coworking_id = NEW.coworking_id
                  OR w.coworking_id = NEW.coworking_id
              );

            IF v_conflict_count > 0 THEN
                RAISE EXCEPTION 'Коворкинг недоступен целиком: есть пересекающаяся бронь коворкинга или его рабочих мест';
            END IF;

        ELSIF NEW.workstation_id IS NOT NULL THEN
            SELECT w.coworking_id
            INTO v_parent_coworking_id
            FROM workstations w
            WHERE w.workstation_id = NEW.workstation_id;

            SELECT COUNT(*)
            INTO v_conflict_count
            FROM bookings b
            WHERE b.status = 'active'
              AND b.booking_id <> COALESCE(NEW.booking_id, -1)
              AND NEW.start_time < b.end_time
              AND NEW.end_time > b.start_time
              AND (
                  b.workstation_id = NEW.workstation_id
                  OR b.coworking_id = v_parent_coworking_id
              );

            IF v_conflict_count > 0 THEN
                RAISE EXCEPTION 'Рабочее место занято на указанный интервал или забронирован весь коворкинг целиком';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_check_booking_rules
BEFORE INSERT OR UPDATE ON bookings
FOR EACH ROW
EXECUTE FUNCTION fn_check_booking_rules();

-- =========================================================
-- Начальные справочные данные для демонстрации работы
-- =========================================================

INSERT INTO meeting_rooms (name, location, capacity) VALUES
    ('Переговорная «Альфа»', '2 этаж, крыло А', 6),
    ('Переговорная «Бета»', '2 этаж, крыло Б', 10),
    ('Переговорная «Гамма»', '3 этаж, панорамная зона', 4);

INSERT INTO coworkings (name, location, total_capacity) VALUES
    ('Коворкинг «Север»', '1 этаж, зона North', 6),
    ('Коворкинг «Юг»', '2 этаж, зона South', 4);

INSERT INTO workstations (coworking_id, seat_code, has_pc, pc_specs, monitors_count, extra_equipment) VALUES
    (1, 'N-01', TRUE,  'Intel Core i7, 16 ГБ ОЗУ, SSD 512 ГБ', 2, 'вебкамера, гарнитура, док-станция'),
    (1, 'N-02', TRUE,  'Intel Core i5, 16 ГБ ОЗУ, SSD 512 ГБ', 1, 'вебкамера, кабель / переходник'),
    (1, 'N-03', FALSE, NULL, 1, 'док-станция, кабель / переходник'),
    (1, 'N-04', FALSE, NULL, 0, NULL),
    (1, 'N-05', TRUE,  'AMD Ryzen 7, 32 ГБ ОЗУ, SSD 1 ТБ', 2, 'вебкамера, гарнитура'),
    (1, 'N-06', FALSE, NULL, 1, 'гарнитура'),
    (2, 'S-01', TRUE,  'Intel Core i5, 16 ГБ ОЗУ, SSD 256 ГБ', 1, 'вебкамера, гарнитура'),
    (2, 'S-02', FALSE, NULL, 1, 'док-станция'),
    (2, 'S-03', FALSE, NULL, 0, 'кабель / переходник'),
    (2, 'S-04', TRUE,  'Intel Core i7, 32 ГБ ОЗУ, SSD 1 ТБ', 2, 'вебкамера, гарнитура, док-станция');

INSERT INTO users (last_name, first_name, middle_name, phone) VALUES
    ('Иванова', 'Анна', 'Игоревна', '+7 (999) 111-22-33'),
    ('Петров', 'Дмитрий', 'Олегович', '+7 (999) 222-33-44'),
    ('Смирнова-Волкова', 'Елена', 'Сергеевна', '+7 (999) 333-44-55');
