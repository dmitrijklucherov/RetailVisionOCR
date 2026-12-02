import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler

import psycopg
from dotenv import load_dotenv

from paths import ENV_FILE, LOG_DIR, BASE_DIR

load_dotenv(ENV_FILE)

SCHEMA_FILE = os.path.join(BASE_DIR, "schema.sql")
STATEMENT_SPLIT = re.compile(r";\s*\n")


def conninfo() -> str:
    return (
        f"host={os.getenv('DB_HOST', '127.0.0.1')} "
        f"port={os.getenv('DB_PORT', '5432')} "
        f"dbname={os.getenv('DB_NAME', 'postgres')} "
        f"user={os.getenv('DB_USER', 'postgres')} "
        f"password={os.getenv('DB_PASSWORD', '')} "
        "connect_timeout=10"
    )


# 1. Применение схемы: каждый шаг идемпотентен, поэтому запуск повторяемый
def apply_schema() -> int:
    with open(SCHEMA_FILE, encoding="utf-8") as schema_file:
        raw_sql = schema_file.read()
    applied = 0
    with psycopg.connect(conninfo(), autocommit=True) as conn:
        for statement in STATEMENT_SPLIT.split(raw_sql):
            body = "\n".join(
                line for line in statement.splitlines() if not line.strip().startswith("--")
            ).strip()
            if not body:
                continue
            try:
                conn.execute(body)
                applied += 1
            except psycopg.Error as sql_error:
                logging.error(f"[Миграция] Шаг отклонён: {sql_error}")
                raise
    logging.info(f"[Миграция] Применено шагов: {applied}")
    return applied


# 2. Проверка, что структура на месте: используется как healthcheck перед стартом сервисов
def verify_schema() -> list:
    missing = []
    checks = {
        "products": ["product_code", "url", "last_checked_at", "next_check_at", "volatility",
                     "fail_count", "is_active", "category"],
        "user_subscriptions": ["vk_id", "product_code", "target_price", "last_alert_at"],
        "price_history": ["product_code", "price", "check_date"],
        "alert_queue": ["vk_id", "product_code", "reason", "status", "attempts"],
        "bot_heartbeat": ["runner", "last_run_at"],
        "query_alias": ["query_norm", "product_code", "hits"],
        "parser_stats": ["marketplace", "avg_ms", "fail_streak"],
    }
    with psycopg.connect(conninfo()) as conn:
        for table, columns in checks.items():
            found = conn.execute(
                "select column_name from information_schema.columns "
                "where table_schema = 'public' and table_name = %s;",
                (table,)
            ).fetchall()
            names = {row[0] for row in found}
            if not names:
                missing.append(table)
                continue
            for column in columns:
                if column not in names:
                    missing.append(f"{table}.{column}")
    return missing


if __name__ == "__main__":
    os.makedirs(LOG_DIR, exist_ok=True)
    # Миграция запускается из ExecStartPre на каждом прогоне крона: лог тоже под ротацию
    logging.basicConfig(
        level=logging.INFO,
        handlers=[RotatingFileHandler(
            os.path.join(LOG_DIR, "migrate.log"),
            maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )],
        format="%(asctime)s - [%(levelname)s] - %(message)s",
    )
    try:
        apply_schema()
        gaps = verify_schema()
        if gaps:
            print("Схема неполная:", ", ".join(gaps))
            sys.exit(1)
        print("Схема применена и проверена: все таблицы и колонки на месте")
    except psycopg.OperationalError as net_error:
        print(f"База недоступна: {net_error}")
        sys.exit(2)
    except psycopg.Error as schema_error:
        print(f"Ошибка миграции: {schema_error}")
        sys.exit(3)
