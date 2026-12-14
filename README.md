# RoomBook — сервис круглосуточного бронирования пространств (24/7)

Клиент-серверное веб-приложение для онлайн-бронирования переговорных комнат, коворкингов целиком и отдельных рабочих мест с разделением ролей («Клиент» и «Администратор»), проверкой правил пересечения на уровне PostgreSQL и формированием 7 выходных документов/справок.

## Состав проекта

- `server.py` — HTTP-сервер и REST API на базе `aiohttp` (`aiohttp-cors`)
- `db.py` — модуль подключения к PostgreSQL (`psycopg2`)
- `index.html` — веб-интерфейс (режим клиента и панель администратора)
- `schema.sql` — SQL-скрипт создания таблиц, индексов, триггера `fn_check_booking_rules()` и тестовых данных
- `requirements.txt` — зависимости Python
- `.env.example` — пример переменных окружения

## Быстрый запуск

### 1. Подготовка базы данных PostgreSQL

Создайте базу данных `roombook_db` и выполните скрипт `schema.sql`:

```bash
psql -U postgres -c "CREATE DATABASE roombook_db;"
psql -U postgres -d roombook_db -f schema.sql
```

### 2. Установка зависимостей Python

Рекомендуется использовать виртуальное окружение:

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

### 3. Настройка параметров подключения (при необходимости)

По умолчанию используются настройки:
- PostgreSQL: `localhost:5432`, БД `roombook_db`, пользователь `postgres`, пароль `1234`
- Вход в панель администратора: логин `admin`, пароль `admin123`

При необходимости переопределите их через переменные окружения (см. `.env.example`), например в Windows PowerShell:

```powershell
$env:DB_PASSWORD="ваш_пароль_от_postgres"
```

### 4. Запуск сервера

```bash
python server.py
```

После запуска откройте в браузере: `http://127.0.0.1:8080`
