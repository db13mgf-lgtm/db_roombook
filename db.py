import logging
import os
import psycopg2 as pgsql
from psycopg2.extras import RealDictCursor
from psycopg2.extensions import ISOLATION_LEVEL_READ_COMMITTED

logger = logging.getLogger("roombook.db")


def get_db_config() -> dict:
    return {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "database": os.getenv("DB_NAME", "roombook_db"),
        "user": os.getenv("DB_USER", "postgres"),
        "password": os.getenv("DB_PASSWORD", "1234"),
    }


DB_CONFIG = get_db_config()


class DatabaseManager:
    """Singleton для управления подключением к PostgreSQL (roombook_db)."""

    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, config: dict | None = None):
        if self._initialized:
            return
        self.config = config or get_db_config()
        self.connection = None
        self._initialized = True

    def connect(self):
        if self.connection is None or self.connection.closed != 0:
            self.connection = pgsql.connect(**self.config)
            self.connection.set_isolation_level(ISOLATION_LEVEL_READ_COMMITTED)
            logger.info("Подключение к БД %s установлено", self.config.get("database"))
        return self.connection

    def fetch_all(self, query: str, params: tuple | dict | None = None) -> list[dict]:
        conn = self.connect()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, params)
                rows = cur.fetchall()
            conn.commit()
            return [dict(r) for r in rows]
        except Exception as exc:
            conn.rollback()
            logger.error("Ошибка выполнения SELECT: %s", exc)
            raise

    def execute_returning(self, query: str, params: tuple | dict | None = None) -> dict | None:
        conn = self.connect()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            conn.commit()
            return dict(row) if row else None
        except Exception as exc:
            conn.rollback()
            logger.error("Ошибка транзакции записи/обновления: %s", exc)
            raise

    def close(self):
        if self.connection and self.connection.closed == 0:
            self.connection.close()
            logger.info("Подключение к БД закрыто")
