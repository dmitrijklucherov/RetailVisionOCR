import atexit
import logging
import os
import threading
from datetime import datetime
from typing import Optional, List, Tuple, Any, Dict

from dotenv import load_dotenv
from psycopg_pool import ConnectionPool

from paths import ENV_FILE
from catalog import MIN_SAMPLES_FOR_CARD, UNSET_CATEGORY
from learning import next_check_delay_minutes, update_volatility

# Явный путь к файлу: поиск от текущей директории ломается при запуске из cron
load_dotenv(ENV_FILE)

# После стольких неудачных проверок подряд товар убирается из обхода:
# страница могла удалиться, и гонять браузер за 404 каждый день бессмысленно
MAX_FAILED_CHECKS = 14
# Товар всегда возвращается в обход не позже, чем через это время,
# иначе раз деактивированный, он не вернётся никогда
MAX_RECHECK_DELAY_HOURS = 72
# Больше стольких попыток уведомление не отправляем: пользователь отписался от сообщений
MAX_ALERT_ATTEMPTS = 5
# Уведомлений за один прогон: рассылка не должна растягивать крон на часы
ALERT_BATCH = 60
# Просроченные уведомления не отправляем: цена уже изменилась, письмо только запутает
ALERT_TTL_DAYS = 7
# Сколько последних цен участвует в расчёте волатильности и порога низкой цены
HISTORY_WINDOW = 40
# Окно витрины: старше него цену уже нельзя называть «своей текущей планкой»
CATALOG_WINDOW_DAYS = 30
# Карточек в выдаче витрины: сообщение длиннее этого в переписке режут
CATALOG_LIMIT = 8

# Общий срез истории для всех запросов витрины: последняя цена и агрегат по окну.
# Держится одной строкой, чтобы «цена сейчас» везде считалась одинаково
PRICE_CTES = """
with last_price as (
    select distinct on (product_code) product_code, price
    from price_history
    order by product_code, check_date desc
),
window_stats as (
    select product_code,
           min(price) as min_price,
           max(price) as max_price,
           (array_agg(price order by check_date asc))[1] as first_price,
           count(*) as samples
    from price_history
    where check_date >= now() - make_interval(days => %s)
    group by product_code
)
"""
# Пустая строка в категории для базы то же самое, что «без категории» для пользователя
CATEGORY_EXPR = f"coalesce(nullif(btrim(p.category), ''), %s)"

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
    def insert_and_retail_data(self, vk_id: int, url: str, sku_id: int, price: float,
                               title: str, target_price: Optional[float] = None) -> Optional[List[Tuple[Any, ...]]]:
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
                        title = excluded.title,
                        is_active = true,
                        fail_count = 0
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

                # Целевая цена 0 означает «снять ограничение», поэтому проверяем на None
                target = float(target_price) if target_price else None
                query_subscriptions = """
                    insert into user_subscriptions (vk_id, product_code, target_price)
                    values (%s, %s, %s)
                    on conflict (vk_id, product_code) do update set
                        target_price = coalesce(excluded.target_price, user_subscriptions.target_price);
                """
                cursor.execute(query_subscriptions, (vk_id, db_product_code, target))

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

    # 3. Товары, чей срок проверки наступил: очередность считается самим ботом
    def get_due_products(self, limit: Optional[int] = None) -> List[Tuple[str, str, str, str]]:
        query = """
            select product_code, url, marketplace, title
            from products
            where is_active
              and (next_check_at is null or next_check_at <= now())
            order by next_check_at nulls first
        """
        params: List[Any] = []
        if limit:
            query += " limit %s"
            params.append(int(limit))
        query += ";"
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, params)
                return cursor.fetchall()

    # 4. Отложенные товары: возвращаются в обход принудительно, с указанной причиной
    def schedule_product(self, product_code: str, minutes: int, deactivate: Optional[bool] = None) -> None:
        delay = max(1, min(int(minutes), MAX_RECHECK_DELAY_HOURS * 60))
        with self._conn() as conn:
            with conn.cursor() as cursor:
                if deactivate is None:
                    cursor.execute(
                        "update products set next_check_at = now() + make_interval(mins => %s) "
                        "where product_code = %s;",
                        (delay, product_code)
                    )
                else:
                    cursor.execute(
                        "update products set next_check_at = now() + make_interval(mins => %s), "
                        "is_active = %s where product_code = %s;",
                        (delay, deactivate, product_code)
                    )
                conn.commit()

    # 5. Функция выгрузки данных из базы в нейросеть
    def get_all_products_for_ai(self) -> List[Tuple[Any, ...]]:
        query_ai = """
            select product_code, sku_id, title, url
            from products;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query_ai)
                return cursor.fetchall()

    # 6. Регистрация увиденной цены: пишет наблюдение, обновляет волатильность и
    #    следующий срок проверки. Возвращает снимок, по которому крон решает о письме
    def record_price(self, product_code: str, new_price: float,
                     title: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not new_price:
            return None

        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    select price from price_history
                    where product_code = %s order by check_date desc limit 1;
                    """,
                    (product_code,)
                )
                row = cursor.fetchone()
                old_price = float(row[0]) if row and row[0] is not None else None

                cursor.execute(
                    """
                    select price from price_history
                    where product_code = %s order by check_date asc limit %s;
                    """,
                    (product_code, HISTORY_WINDOW)
                )
                # История от старых к новым: именно в таком порядке считается ход цены
                history = [float(r[0]) for r in cursor.fetchall()]

                cursor.execute("select volatility from products where product_code = %s;", (product_code,))
                vol_row = cursor.fetchone()
                current_vol = float(vol_row[0]) if vol_row and vol_row[0] is not None else None

                changed = old_price is None or float(new_price) != old_price
                if changed:
                    cursor.execute(
                        "insert into price_history (product_code, price, check_date) values (%s, %s, now());",
                        (product_code, new_price)
                    )
                    history.append(float(new_price))

                volatility = update_volatility(current_vol, history[-HISTORY_WINDOW:])
                next_delay = next_check_delay_minutes(volatility)

                update_query = """
                    update products
                    set last_checked_at = now(),
                        fail_count = 0,
                        is_active = true,
                        next_check_at = now() + make_interval(mins => %s),
                        volatility = %s
                """
                params: List[Any] = [next_delay, volatility]
                if title:
                    update_query += ", title = %s"
                    params.append(title)
                update_query += " where product_code = %s;"
                params.append(product_code)
                cursor.execute(update_query, params)
                conn.commit()

                # Снимок для слоя правил: сам расчёт причин в базе не живёт
                return {
                    "old_price": old_price,
                    "new_price": float(new_price),
                    "history": history,
                    "volatility": volatility,
                    "next_delay_min": next_delay,
                }

    # 7. Неудача проверки: считаем полосу и убираем товар из обхода при исчерпании
    def register_check_failure(self, product_code: str, reason: str) -> int:
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute("select fail_count from products where product_code = %s;", (product_code,))
                row = cursor.fetchone()
                fails = int(row[0]) + 1 if row and row[0] is not None else 1
                deactivate = fails >= MAX_FAILED_CHECKS
                # Сбой — не повод молчать сутки: пробуем раньше, но без гонок
                delay = 180 if not deactivate else 60 * 24
                cursor.execute(
                    """
                    update products
                    set fail_count = %s,
                        is_active = %s,
                        last_checked_at = now(),
                        next_check_at = now() + make_interval(mins => %s)
                    where product_code = %s;
                    """,
                    (fails, not deactivate, delay, product_code)
                )
                conn.commit()
                if deactivate:
                    logging.warning(f"[Обход] Товар {product_code} убран из обхода после {fails} неудач: {reason}")
                return fails

    # 8. Подписчики товара с их целевыми ценами и временем последней весточки
    def get_alert_targets(self, product_code: str) -> List[Tuple[int, Optional[float], Optional[datetime]]]:
        query = """
            select vk_id, target_price, last_alert_at
            from user_subscriptions
            where product_code = %s;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (product_code,))
                rows = cursor.fetchall()
                return [
                    (int(r[0]), float(r[1]) if r[1] is not None else None, r[2])
                    for r in rows if r[0] is not None
                ]

    # 9. Постановка уведомления в очередь. Дубль той же причины не копится:
    #    частичный уникальный индекс покрывает только pending
    def queue_alert(self, vk_id: int, product_code: str, reason: str,
                    new_price: float, old_price: Optional[float] = None) -> bool:
        query = """
            insert into alert_queue (vk_id, product_code, reason, old_price, new_price)
            values (%s, %s, %s, %s, %s)
            on conflict (vk_id, product_code, reason) where status = 'pending'
            do update set new_price = excluded.new_price,
                          old_price = excluded.old_price,
                          created_at = now();
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (vk_id, product_code, reason, old_price, new_price))
                conn.commit()
                return True

    # 10. Очередь на отправку: старые уведомления идут первыми, просроченные отсекаются
    def get_pending_alerts(self, limit: int = ALERT_BATCH, max_age_days: int = ALERT_TTL_DAYS) -> List[Tuple[Any, ...]]:
        query = """
            select a.alert_id, a.vk_id, a.product_code, a.reason, a.old_price, a.new_price,
                   a.attempts, p.title, p.url, t.target_price
            from alert_queue a
            join products p on p.product_code = a.product_code
            left join user_subscriptions t on t.vk_id = a.vk_id and t.product_code = a.product_code
            where a.status = 'pending' and a.attempts < %s
              and a.created_at >= now() - make_interval(days => %s)
            order by a.created_at asc
            limit %s;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (MAX_ALERT_ATTEMPTS, int(max_age_days), int(limit)))
                rows = cursor.fetchall()
                return [
                    (int(r[0]), int(r[1]), r[2], r[3],
                     float(r[4]) if r[4] is not None else None, float(r[5]), int(r[6]),
                     r[7], r[8], float(r[9]) if r[9] is not None else None)
                    for r in rows
                ]

    # 11. Итог отправки. Отказ не удаляет строку: статус решается числом попыток
    def finish_alert(self, alert_id: int, delivered: bool, error: Optional[str] = None) -> str:
        with self._conn() as conn:
            with conn.cursor() as cursor:
                if delivered:
                    cursor.execute(
                        "update alert_queue set status = 'sent', sent_at = now(), attempts = attempts + 1, "
                        "last_error = null where alert_id = %s;",
                        (alert_id,)
                    )
                    cursor.execute(
                        "update user_subscriptions set last_alert_at = now() "
                        "where vk_id = (select vk_id from alert_queue where alert_id = %s) "
                        "and product_code = (select product_code from alert_queue where alert_id = %s);",
                        (alert_id, alert_id)
                    )
                    status = "sent"
                else:
                    cursor.execute(
                        "update alert_queue set attempts = attempts + 1, last_error = %s where alert_id = %s "
                        "returning attempts;",
                        ((error or "")[:300], alert_id)
                    )
                    attempts_row = cursor.fetchone()
                    attempts = int(attempts_row[0]) if attempts_row else MAX_ALERT_ATTEMPTS
                    # Сообщения от сообщества заблокированы — повторять бессмысленно
                    blocked = bool(error and "901" in error)
                    status = "blocked" if blocked else ("failed" if attempts >= MAX_ALERT_ATTEMPTS else "pending")
                    cursor.execute(
                        "update alert_queue set status = %s where alert_id = %s;",
                        (status, alert_id)
                    )
                conn.commit()
                return status

    # 12. Целевая цена подписки: None снимает ограничение
    def set_target_price(self, vk_id: int, product_code: str, target_price: Optional[float]) -> bool:
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "update user_subscriptions set target_price = %s where vk_id = %s and product_code = %s "
                    "returning subscriptions_id;",
                    (target_price, vk_id, product_code)
                )
                row = cursor.fetchone()
                conn.commit()
                return row is not None

    # 13. Подписка пользователя на товары с ценами: отвечает на «за чем я слежу»
    def get_user_products(self, vk_id: int) -> List[Tuple[Any, ...]]:
        query = """
            select p.product_code, p.title, p.url, s.target_price,
                   (select price from price_history h where h.product_code = p.product_code
                    order by h.check_date desc limit 1) as last_price,
                   p.last_checked_at, p.fail_count, p.is_active, p.category
            from user_subscriptions s
            join products p on p.product_code = s.product_code
            where s.vk_id = %s
            order by s.subscribed_at desc;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (vk_id,))
                return cursor.fetchall()

    # 14. Сердцебиение прогона: по нему видно, что автоматика жива, без захода на сервер
    def heartbeat(self, runner: str, note: str) -> None:
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    insert into bot_heartbeat (runner, last_run_at, note)
                    values (%s, now(), %s)
                    on conflict (runner) do update set last_run_at = now(), note = excluded.note;
                    """,
                    (runner, note[:300])
                )
                conn.commit()

    def get_heartbeats(self) -> List[Tuple[str, datetime, Optional[str]]]:
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute("select runner, last_run_at, note from bot_heartbeat order by runner;")
                return cursor.fetchall()

    # 15. Статистика парсера по маркетплейсу: среднее время, самое медленное и полоса ошибок
    def record_parse_sample(self, marketplace: str, elapsed_sec: float, success: bool) -> Dict[str, Any]:
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute("select samples, avg_ms, fail_streak from parser_stats where marketplace = %s;",
                               (marketplace,))
                row = cursor.fetchone()
                samples = int(row[0]) if row else 0
                avg_ms = int(row[1]) if row else 0
                streak = int(row[2]) if row else 0

                ms = int(max(0, float(elapsed_sec)) * 1000)
                # Скользящее среднее по счётчику: без пересчёта всей истории
                new_avg = ms if samples == 0 else int((avg_ms * samples + ms) / (samples + 1))
                new_streak = 0 if success else streak + 1
                cursor.execute(
                    """
                    insert into parser_stats (marketplace, samples, avg_ms, slow_ms, fail_streak, updated_at)
                    values (%s, %s, %s, %s, %s, now())
                    on conflict (marketplace) do update set
                        samples = parser_stats.samples + 1,
                        avg_ms = excluded.avg_ms,
                        slow_ms = greatest(parser_stats.slow_ms, excluded.slow_ms),
                        fail_streak = excluded.fail_streak,
                        updated_at = now();
                    """,
                    (marketplace, samples + 1, new_avg, ms, new_streak)
                )
                conn.commit()
                return {"avg_ms": new_avg, "samples": samples + 1, "fail_streak": new_streak}

    # 16. Временное отключение ветки: после серии ошибок маркетплейс пропускаем
    def marketplace_health(self) -> Dict[str, Dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "select marketplace, samples, avg_ms, fail_streak, updated_at from parser_stats;")
                return {
                    str(r[0]): {"samples": int(r[1]), "avg_ms": int(r[2]),
                                "fail_streak": int(r[3]), "updated_at": r[4]}
                    for r in cursor.fetchall()
                }

    # 17. Накопленный спрос: запрос пользователя закрепляется за товаром и усиливается
    def register_demand(self, query_norm: str, product_code: str) -> None:
        if not query_norm or not product_code:
            return
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    insert into query_alias (query_norm, product_code, hits, updated_at)
                    values (%s, %s, 1, now())
                    on conflict (query_norm, product_code)
                    do update set hits = query_alias.hits + 1, updated_at = now();
                    """,
                    (query_norm[:200], product_code)
                )
                conn.commit()

    # 18. Веса для поиска: то, что пользователи уже выбирали по похожему запросу
    def get_demand_weights(self, query_norm: str) -> Dict[str, float]:
        query = """
            select product_code, hits,
                   (select count(*) from query_alias q2 where q2.query_norm = query_alias.query_norm) as total
            from query_alias
            where query_norm = %s;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (query_norm[:200],))
                weights = {}
                for product_code, hits, total in cursor.fetchall():
                    weights[str(product_code)] = min(1.0, int(hits) / max(1, int(total)))
                return weights

    # 19. Метрики состояния для отчёта и для команды ###
    def get_health_snapshot(self) -> Dict[str, Any]:
        queries = {
            "products_total": "select count(*) from products;",
            "products_active": "select count(*) from products where is_active;",
            "products_silent": "select count(*) from products where not is_active;",
            "subscribers": "select count(*) from user_subscriptions;",
            "prices": "select count(*) from price_history;",
            "alerts_pending": "select count(*) from alert_queue where status = 'pending';",
            "alerts_sent": "select count(*) from alert_queue where status = 'sent';",
            "alerts_failed": "select count(*) from alert_queue where status in ('failed', 'blocked');",
            "last_drop": "select product_code, new_price, created_at from alert_queue "
                         "where status = 'sent' order by sent_at desc limit 1;",
            "catalog_categories": "select count(distinct nullif(btrim(category), '')) from products "
                                  "where is_active;",
            "catalog_uncategorized": "select count(*) from products where nullif(btrim(category), '') is null;",
        }
        snapshot: Dict[str, Any] = {}
        with self._conn() as conn:
            with conn.cursor() as cursor:
                for key, sql in queries.items():
                    cursor.execute(sql)
                    row = cursor.fetchone()
                    snapshot[key] = row[0] if row and len(row) == 1 else row
            conn.commit()
        return snapshot

    # ---------------------------------------------------------------------
    # 20. Витрина. Категории и подборки читаются из того, что бот уже накопил,
    #     поэтому наполняются сами по мере обхода товаров
    def get_uncategorized(self, limit: int = 200) -> List[Tuple[str, str]]:
        query = """
            select product_code, title
            from products
            where nullif(btrim(category), '') is null
            order by product_code
            limit %s;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (int(limit),))
                return cursor.fetchall()

    # 21. Проставка категорий пачкой в одной транзакции. Уже категоризованный товар
    #     не перезаписывается: решение, принятое однажды, не должно меняться на каждый чих
    def set_categories(self, pairs) -> int:
        written = 0
        if not pairs:
            return written
        with self._conn() as conn:
            with conn.cursor() as cursor:
                for product_code, category in pairs:
                    if not product_code or not category:
                        continue
                    cursor.execute(
                        "update products set category = %s where product_code = %s "
                        "and nullif(btrim(category), '') is null;",
                        (category[:60], product_code)
                    )
                    written += cursor.rowcount
                conn.commit()
        return written

    # 22. Покрытие каталога: (всего активных, с категорией)
    def category_coverage(self) -> Tuple[int, int]:
        query = """
            select count(*), count(nullif(btrim(category), ''))
            from products
            where is_active;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query)
                row = cursor.fetchone()
                return (int(row[0]), int(row[1])) if row else (0, 0)

    def known_categories(self) -> List[str]:
        query = """
            select distinct btrim(category)
            from products
            where nullif(btrim(category), '') is not null
            order by 1;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query)
                return [str(row[0]) for row in cursor.fetchall()]

    # 23. Индекс категорий: сколько товаров и сколько из них встали на свою минимумку
    def get_category_overview(self, days: int = CATALOG_WINDOW_DAYS) -> List[Tuple[Any, ...]]:
        query = PRICE_CTES + f"""
            select {CATEGORY_EXPR} as category,
                   count(*) as items,
                   count(l.price) as priced,
                   count(*) filter (where l.price is not null and w.min_price is not null
                                          and l.price <= w.min_price) as at_min
            from products p
            left join last_price l on l.product_code = p.product_code
            left join window_stats w on w.product_code = p.product_code
            where p.is_active
            group by 1
            order by at_min desc, items desc, category asc;
        """
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (int(days), UNSET_CATEGORY))
                return [
                    (str(r[0]), int(r[1]), int(r[2]), int(r[3]))
                    for r in cursor.fetchall()
                ]

    # 24. Товары категории: сначала те, что у своей минимумки, затем по цене
    def get_category_items(self, category: str, days: int = CATALOG_WINDOW_DAYS,
                           limit: int = CATALOG_LIMIT) -> List[Tuple[Any, ...]]:
        if category == UNSET_CATEGORY:
            predicate = "(p.category is null or btrim(p.category) = '')"
            params: List[Any] = [int(days)]
        else:
            predicate = "btrim(p.category) = %s"
            params = [int(days), category]
        query = PRICE_CTES + f"""
            select p.product_code, p.title, p.url, l.price, w.min_price, w.max_price, w.samples
            from products p
            left join last_price l on l.product_code = p.product_code
            left join window_stats w on w.product_code = p.product_code
            where p.is_active and {predicate}
            order by (l.price is not null and w.min_price is not null
                      and l.price <= w.min_price) desc nulls last,
                     l.price asc nulls last,
                     p.title asc
            limit %s;
        """
        params.append(int(limit))
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, params)
                return cursor.fetchall()

    # 25. Подборка по имени. Метрика в последней колонке: для low и drop это доля
    #     снижения в процентах, для demand — число раз, когда товар выбирали
    def get_selection(self, kind: str, days: int = CATALOG_WINDOW_DAYS,
                      limit: int = CATALOG_LIMIT) -> List[Tuple[Any, ...]]:
        body = {
            "low": """
                select p.product_code, p.title, p.url, l.price, w.min_price, w.max_price, w.samples,
                       (w.max_price - l.price) / nullif(w.max_price, 0) * 100 as metric
                from products p
                join last_price l on l.product_code = p.product_code
                join window_stats w on w.product_code = p.product_code
                where p.is_active and w.samples >= %s and l.price <= w.min_price
                order by metric desc nulls last, p.title asc
                limit %s;
            """,
            "drop": """
                select p.product_code, p.title, p.url, l.price, w.min_price, w.max_price, w.samples,
                       (w.first_price - l.price) / nullif(w.first_price, 0) * 100 as metric
                from products p
                join last_price l on l.product_code = p.product_code
                join window_stats w on w.product_code = p.product_code
                where p.is_active and w.samples >= %s and w.first_price > l.price
                order by metric desc nulls last, p.title asc
                limit %s;
            """,
            "demand": """
                select p.product_code, p.title, p.url, l.price, w.min_price, w.max_price, w.samples,
                       sum(q.hits) as metric
                from query_alias q
                join products p on p.product_code = q.product_code
                left join last_price l on l.product_code = p.product_code
                left join window_stats w on w.product_code = p.product_code
                where p.is_active and q.updated_at >= now() - make_interval(days => %s)
                group by p.product_code, p.title, p.url, l.price, w.min_price, w.max_price, w.samples
                order by metric desc nulls last, p.title asc
                limit %s;
            """,
        }.get(kind)
        if not body:
            return []
        # Спрос считают по свежим закреплениям: старое желание уже не актуально
        params: List[Any] = [int(days), int(days) if kind == "demand" else MIN_SAMPLES_FOR_CARD, int(limit)]
        with self._conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(PRICE_CTES + body, params)
                return [
                    (r[0], r[1], r[2], r[3], r[4], r[5], int(r[6] or 0),
                     float(r[7]) if r[7] is not None else None)
                    for r in cursor.fetchall()
                ]

    # 26. Сколько позиций попало бы в подборку: нужно для её списка, без самих карточек
    def count_selection(self, kind: str, days: int = CATALOG_WINDOW_DAYS) -> int:
        rows = self.get_selection(kind, days=days, limit=1000)
        return len(rows)
