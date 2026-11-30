import os
from typing import Optional, List, Tuple, Any

from dotenv import load_dotenv
from psycopg import AsyncConnection, Connection

load_dotenv()

class Database:
    def __init__(self):
        # Забираем пароль из сейфа
        self.pass_bd = os.getenv("DB_PASSWORD")
    # 1. Функция с параметрами для коннекта с PostgreSQL
    def _get_db_config(self) -> dict:
            return {
                "dbname": "postgres",
                "user": "postgres",
                "password": self.pass_bd,
                "host": "127.0.0.1",
                "port": "5432"
            }
    # Асинхронная функция для записи данных сразу в три таблицы и возврата всей истории цены
    async def insert_and_retail_data(self, vk_id: int, url: str, sku_id: int, price: float, title: str) -> Optional[List[Tuple[Any, ...]]]:
        # Блокируем запись нулей в цену и id
        if sku_id == 0 or price == 0:
            return None

        # Автоматическое формирование уникального индефекатора товара в зависимости от маркетплейса
        url_lower = url.lower()
        if "cosmetic.magnit" in url_lower:
            marketplace = "MK" # Для Магнита-Косметика
        elif "magnit" in url_lower:
            marketplace = "M" # Для Магнита
        elif "ozon" in url_lower:
            marketplace = "O" # Для Озон
        else:
            marketplace = "U" # Не определено
        product_code = f"{marketplace}_{sku_id}"

        # Асинхронное соединение
        async with await AsyncConnection.connect(**self._get_db_config()) as conn:
            async with conn.cursor() as cursor:

                # Запись или обновление уникального товара
                query_products = """
                    insert into products (product_code, marketplace, sku_id, url, title)
                    values (%s, %s, %s, %s, %s)
                    on conflict (product_code) do update set
                        url = excluded.url,
                        title = excluded.title
                    returning product_code;
                """
                await cursor.execute(query_products, (product_code, marketplace, sku_id, url, title))
                # Забираем id
                p_code_row = await cursor.fetchone()
                if not p_code_row:
                    return None
                db_product_code = p_code_row[0]

                # Привязываем пользователя к уникальному товару
                query_subscriptions = """
                    insert into user_subscriptions (vk_id, product_code)
                    values (%s, %s)
                    on conflict (vk_id, product_code) do nothing;
                """
                await cursor.execute(query_subscriptions, (vk_id, db_product_code))

                # Проверка дубликатов
                query_last_price = """
                    select price
                    from price_history
                    where product_code = %s
                    order by check_date desc
                    limit 1;
                    """
                await cursor.execute(query_last_price, (db_product_code,))
                last_price_row = await cursor.fetchone()
                need_insert = True
                # Если цена совпадает и прошло менее 1 дня, то запись отклоняем
                if last_price_row:
                    last_price = float(last_price_row[0])
                    if last_price == float(price):
                        query_time_check = """
                            select exists (
                                select 1
                                from price_history
                                where product_code = %s
                                    and check_date >= now() - make_interval(days => 1)
                            );
                            """
                        await cursor.execute(query_time_check, (db_product_code,))
                        time_row = await cursor.fetchone()
                        is_recently_checked = time_row[0] if time_row else False
                        if is_recently_checked:
                            need_insert = False
                # Записываем если цена изменилась
                if need_insert:
                    query_price_history = """
                        insert into price_history (product_code, price, check_date)
                        values (%s, %s, now());
                    """
                    await cursor.execute(query_price_history, (db_product_code, price))

                    # Выборка всей накопленной истории цен для анализа
                query_select_history = """
                    select price, to_char(check_date, 'YYYY-MM-DD HH24:MI:SS')
                    from price_history
                    where product_code = %s
                    order by check_date desc;
                """
                await cursor.execute(query_select_history, (db_product_code,))
                # Забираем все строки из базы
                return await cursor.fetchall()

    # 2. Функция чтения данных: берем данные из таблиц(p. h.), сокращяя их названия(p, h)
    # Ищем минимальную цену в таблице 'h' строго для товара который нам нужен
    # Ограничиваем поиск по времени, вместо заглушки '%s' будут наши входные данные и результат присваиваем новой переменной 'min_price'
    # Берем таблицу 'p', присоеденяем к ней таблицу 'h' только по совпадению значений 'product_id'
    # Выбираем только те ссылки где есть наше искомое значение '%s', сортируем по дате, возвращаем одно отсортированное значение
    async def get_product_analytics_data(self, search_word: str, months_limit: int) -> Optional[Tuple[Any, ...]]:
        query_products = """
            select p.url, p.product_code, h.price, 
                (select min(price) from price_history where product_code = p.product_code and check_date >= now() - make_interval (months => %s)) as min_price
            from products p
            join price_history h on p.product_code = h.product_code
            where p.title like %s
            order by h.check_date desc
            limit 1;
        """
        # Ищем фразу в любой части, % % - отсечение лишнего(все что внутри остается) и сохраняем в новую переменную
        formatted_search = f"%{search_word}%"
        async with await AsyncConnection.connect(**self._get_db_config()) as conn:
            async with conn.cursor() as cursor:
                # Передаем значения в базу: 1.Весь запрос. 2.Время в месяцах вместо первой заглушки. 3.Искомое слово вместо второй заглушки
                await cursor.execute(query_products, (months_limit, formatted_search))
                # Забираем эту строку в виде кортежа и возвращаем
                return await cursor.fetchone()

    # 3. Функция для ежедневного обновления по расписанию
    def get_unique_urls_for_update(self) -> List[Tuple[str, str]]:
        # Возвращаем список всех уникальных ссылок для ежедневного парсинига
        query = "select product_code, url from products;"
        with Connection.connect(**self._get_db_config()) as conn:
            with conn.cursor() as cursor:
                cursor.execute(query)
                return cursor.fetchall()
    # 4. Функция выгрузки данных из базы в нейросеть
    async def get_all_products_for_ai(self) -> List[Tuple[Any, ...]]:
        async with await AsyncConnection.connect(**self._get_db_config()) as conn:
            async with conn.cursor() as cursor:
                query_ai = """
                    select product_code, sku_id, title, url
                    from products;
                """
                await cursor.execute(query_ai)
                return await cursor.fetchall()
    # 5. Функция записи новой цены в таблицу при ежедневном обновлении
    def insert_cron_price(self, product_code: str, new_price: float) -> tuple[Any | None, float] | None:
        if new_price == 0:
            return None

        with Connection.connect(**self._get_db_config()) as conn:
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

                # Явно закрываем оба пути: если старая цена была — возвращаем пару, иначе — None
                if old_price is not None:
                    return old_price, float(new_price)
                return None

    # 6. Функция возврата списка пользователей отслеживающих определенный товар
    def get_subscribers_for_product(self, product_code: str) -> List[int]:
        query = "select vk_id from user_subscriptions where product_code =%s;"
        with Connection.connect(**self._get_db_config()) as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (product_code,))
                rows = cursor.fetchall()
                return [int(row[0]) for row in rows if row[0] is not None]









