import atexit
import os
import threading
from typing import Optional, List, Tuple, Any

from dotenv import load_dotenv
from psycopg_pool import ConnectionPool

load_dotenv()

# Префикс маркетплейса в составном идентификаторе товара
def build_product_code(url: str, sku_id: int) -> str:
    url_lower = url.lower()
    if "cosmetic.magnit" in url_lower:
        marketplace = "MK" # Для Магнита-Косметика
    elif "magnit" in url_lower:
        marketplace = "M" # Для Магнита
    elif "ozon" in url_lower:
        marketplace = "O" # Для Озон
    elif "wildberries" in url_lower or "/wb/" in url_lower:
        marketplace = "W" # Для Вайлдберриз
    else:
        marketplace = "U" # Не определено
    return f"{marketplace}_{sku_id}"

class Database:
    def __init__(self):
        # Пул открывается лениво, поэтому сбой БД не ломает импорт модуля
        self._pool = ConnectionPool(
            conninfo=(
                f"host={os.getenv('DB_HOST', '127.0.0.1')} "
                f"port={os.getenv('DB_PORT', '5432')} "
                f"dbname={os.getenv('DB_NAME', 'postgres')} "
                f"user={os.getenv('DB_USER', 'postgres')} "
                f"password={os.getenv('DB_PASSWORD', '')} "
                "connect_timeout=10"
            ),
            min_size=1,
            max_size=4,
            timeout=10,
            open=False,
        )
        self._started = False
        self._start_lock = threading.Lock()
        # Иначе при остановке процесса пул роняет PythonFinalizationError в stderr
        atexit.register(self._pool.close)

    # Пул поднимается при первом запросе: сбой БД не должен ломать импорт модуля
    def _conn(self):
        if not self._started:
            with self._start_lock:
                if not self._started:
                    self._pool.open(wait=False)
                    self._started = True
        return self._pool.connection()

    # 1. Функция записи данных сразу в три таблицы и возврата всей истории цены
    def insert_and_retail_data(self, vk_id: int, url: str, sku_id: int, price: float, title: str) -> Optional[List[Tuple[Any, ...]]]:
        # Блокируем запись нулей в цену и id
        if not sku_id or not price:
            return None

        product_code = build_product_code(url, sku_id)

        with self._conn() as conn:
            with conn.cursor() as cursor:

                # Запись или обновление уникального товара
                query_products = """
                    insert into products (product_code, marketplace, sku_id, url, title)
                    values (%s, %s, %s, %s, %s)
                    on conflict (product_code) do update set
                        url = excluded.url,
                        title = excluded.title
                    returning product_code;
                """
                marketplace = product_code.split("_")[0]
                cursor.execute(query_products, (product_code, marketplace, sku_id, url, title))
                # Забираем id
                p_code_row = cursor.fetchone()
                if not p_code_row:
                    conn.rollback()
                    return None
                db_product_code = p_code_row[0]

                # Привязываем пользователя к уникальному товару
                query_subscriptions = """
                    insert into user_subscriptions (vk_id, product_code)
                    values (%s, %s)
                    on conflict (vk_id, product_code) do nothing;
                """
                cursor.execute(query_subscriptions, (vk_id, db_product_code))

                # Проверка дубликатов
                query_last_price = """
                    select price
                    from price_history
                    where product_code = %s
                    order by check_date desc
                    limit 1;
                    """
                cursor.execute(query_last_price, (db_product_code,))
                last_price_row = cursor.fetchone()
                need_insert = True
                # Если цена совпадает и прошло менее 1 дня, то запись отклоняем
                if last_price_row:
                    if float(last_price_row[0]) == float(price):
                        query_time_check = """
                            select exists (
                                select 1
                                from price_history
                                where product_code = %s
                                    and check_date >= now() - make_interval(days => 1)
                            );
                            """
                        cursor.execute(query_time_check, (db_product_code,))
                        time_row = cursor.fetchone()
                        if time_row and time_row[0]:
                            need_insert = False
                # Записываем если цена изменилась
                if need_insert:
                    query_price_history = """
                        insert into price_history (product_code, price, check_date)
                        values (%s, %s, now());
                    """
                    cursor.execute(query_price_history, (db_product_code, price))

                # Выборка всей накопленной истории цен для анализа
                query_select_history = """
                    select price, to_char(check_date, 'YYYY-MM-DD HH24:MI:SS')
                    from price_history
                    where product_code = %s
                    order by check_date desc;
                """
                cursor.execute(query_select_history, (db_product_code,))
                history = cursor.fetchall()
                conn.commit()
                return history

    # 2. Функция сводки цен за выбранную глубину: наблюдений, минимум, максимум, первая и последняя цена
    def get_price_analytics(self, product_code: str, days_depth: int) -> Optional[Tuple[Any, ...]]:
        query = """
            select count(*),
                   min(price),
                   max(price),
                   (array_agg(price order by check_date asc))[1] as first_price,
                   (array_agg(price order by check_date desc))[1] as last_price
            from price_history
            where product_code = %s
                and check_date >= now() - make_interval(days => %s);
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (product_code, days_depth))
                row = cursor.fetchone()
                # count = 0 означает, что наблюдений за период не было
                if not row or not row[0]:
                    return None
                return row

    # 3. Функция для ежедневного обновления по расписанию
    def get_unique_urls_for_update(self) -> List[Tuple[str, str]]:
        # Возвращаем список всех уникальных ссылок для ежедневного парсинга
        query = "select product_code, url from products;"
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query)
                return cursor.fetchall()

    # 4. Функция выгрузки данных из базы в нейросеть
    def get_all_products_for_ai(self) -> List[Tuple[Any, ...]]:
        query_ai = """
            select product_code, sku_id, title, url
            from products;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query_ai)
                return cursor.fetchall()

    # 5. Функция записи новой цены в таблицу при ежедневном обновлении
    def insert_cron_price(self, product_code: str, new_price: float) -> Optional[Tuple[float, float]]:
        if not new_price:
            return None

        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "select price from price_history where product_code = %s order by check_date desc limit 1;",
                    (product_code,)
                )
                last_row = cursor.fetchone()

                old_price: Optional[float] = None
                if last_row is not None and last_row[0] is not None:
                    old_price = float(last_row[0])

                # Если цена не изменилась — сразу выходим из функции
                if old_price is not None and old_price == float(new_price):
                    return None

                # Записываем новую цену в историю
                cursor.execute(
                    "insert into price_history (product_code, price, check_date) values (%s, %s, now());",
                    (product_code, new_price)
                )
                conn.commit()

                # Явно закрываем оба пути: если старая цена была — возвращаем пару, иначе — None
                if old_price is not None:
                    return old_price, float(new_price)
                return None

    # 6. Функция возврата списка пользователей отслеживающих определенный товар
    def get_subscribers_for_product(self, product_code: str) -> List[int]:
        query = "select vk_id from user_subscriptions where product_code = %s;"
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (product_code,))
                rows = cursor.fetchall()
                return [int(row[0]) for row in rows if row[0] is not None]
