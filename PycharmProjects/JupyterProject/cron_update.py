import logging
import os
import random
import time
from logging.handlers import RotatingFileHandler

import requests

from dotenv import load_dotenv
from psycopg import OperationalError, IntegrityError, DataError
from psycopg_pool import PoolTimeout
from vk_api import vk_api
from vk_api.exceptions import ApiError, VkApiError

from paths import ENV_FILE, LOG_DIR
import catalog
from data_base import Database
from alert_rules import decide, build_message, REASON_TARGET
from test_connection import run_parser, reset_browser

load_dotenv(ENV_FILE)
db = Database()

# Пауза между товарами: равномерный ритм без задержек читается сайтами как робот
MIN_DELAY_SEC = int(os.getenv("CRON_MIN_DELAY", "15"))
MAX_DELAY_SEC = int(os.getenv("CRON_MAX_DELAY", "30"))
# Повтор неудачной проверки внутри одного прогона
CHECK_RETRIES = int(os.getenv("CRON_RETRIES", "2"))
# Сколько товаров трогать за один запуск: крон ходит часто и по очереди
PASS_LIMIT = int(os.getenv("CRON_PASS_LIMIT", "40"))
# Просроченные уведомления старше этого количества дней больше не шлём
ALERT_TTL_DAYS = int(os.getenv("CRON_ALERT_TTL_DAYS", "7"))
# Серия ошибок маркетплейса, после которой ветка глушится до следующего окна
DEGRADED_STREAK = int(os.getenv("CRON_DEGRADED_STREAK", "4"))
# Задержка ветки, когда сайт лежит: минуты
DEGRADED_HOLD_MIN = 120
# Доля неудач за прогон, после которой владельцу уходит тревога
FAILURE_ALERT_SHARE = 0.5
# За один прогон разбираем не больше стольких названий: крон и так ходит часто
CATEGORY_BATCH = 100
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(",", " ").split() if x.strip().isdigit()]

# Один прогон = одно состояние, чтобы не читать пул из нескольких мест
vk_session = None


def get_vk():
    global vk_session
    if vk_session is None:
        vk_session = vk_api.VkApi(token=os.getenv("VK_TOKEN"))
    return vk_session.get_api()


# 1. Сообщение владельцу бота: автоматика докладывает сама, без загляда в логи
def notify_owner(text: str) -> None:
    if not ADMIN_IDS:
        logging.info(f"[Отчёт владельцу пропущен, ADMIN_IDS пуст] {text}")
        return
    for vk_id in ADMIN_IDS:
        try:
            get_vk().messages.send(peer_id=vk_id, message=text, random_id=int(time.time() * 1000) % 100000)
        except Exception as send_error:
            logging.error(f"[Отчёт] Не ушло пользователю {vk_id}: {send_error}")


# 2. Разбор одной ссылки с повтором: браузер может упасть на середине, это не потеря товара
def fetch_price(url: str, retries: int = CHECK_RETRIES):
    last_error = "нет попытки"
    for attempt in range(1, retries + 1):
        try:
            price, title, sku = run_parser(url)
            if price is not None:
                return price, title, sku, None
            last_error = str(title)
        except Exception as step_error:
            last_error = f"{type(step_error).__name__}: {step_error}"
            logging.warning(f"[Повтор {attempt}/{retries}] Сбой на {url}: {last_error}")
            # После падения браузера контекст пересоздаётся, иначе вторая попытка упадёт так же
            try:
                reset_browser()
            except Exception as reset_error:
                logging.error(f"[Браузер] Контекст не перезапущен: {reset_error}")
        time.sleep(min(8, 2 * attempt))
    return None, last_error, None, last_error


# 3. Уведомления по товару: причины считает слой правил, здесь только постановка в очередь
def queue_for_product(product_code: str, snapshot, title: str) -> int:
    targets = db.get_alert_targets(product_code)
    queued = 0
    for vk_id, target_price, last_alert_at in targets:
        reasons = decide(snapshot["new_price"], snapshot["old_price"], target_price,
                         snapshot["history"], last_alert_at)
        if not reasons:
            continue
        # Приоритет у заданной пользователем цены: она перебивает прочее в одном письме
        reason = REASON_TARGET if REASON_TARGET in reasons else reasons[0]
        if db.queue_alert(vk_id, product_code, reason, snapshot["new_price"], snapshot["old_price"]):
            queued += 1
            logging.info(f"[Очередь] {product_code} → {vk_id}: {', '.join(reasons)}")
    return queued


# 4. Обход очереди: что прислать. Отказ VK не удаляет письмо, а оставляет на следующий запуск
def deliver_alerts(vk) -> dict:
    # Ключи с префиксом alert_: они сливаются в общую статистику прогона
    # и не должны перекрывать счётчики сбойных товаров
    stats = {"alerts_sent": 0, "alerts_blocked": 0, "alerts_failed": 0, "alerts_retry": 0}
    for row in db.get_pending_alerts(PASS_LIMIT * 3, ALERT_TTL_DAYS):
        alert_id, vk_id, product_code, reason, old_price, new_price, attempts, title, url, target = row
        text = build_message(title or product_code, url, [reason], old_price, new_price, target)
        try:
            vk.messages.send(peer_id=vk_id, message=text, random_id=int(time.time() * 1000) % 100000)
            db.finish_alert(alert_id, True)
            stats["alerts_sent"] += 1
            logging.info(f"[Отправлено] {product_code} → {vk_id} ({reason})")
        # Проблемы:
        # 1. Пользователь запретил сообщения сообщества — повторять бессмысленно
        except ApiError as api_error:
            code = api_error.error.get("error_code")
            message = api_error.error.get("error_msg")
            db.finish_alert(alert_id, False, f"код {code}: {message}")
            if code == 901:
                stats["alerts_blocked"] += 1
            elif code == 6:
                # Удар по лимиту запросов: останавливаем рассылку до следующего запуска
                stats["alerts_retry"] += 1
                logging.warning("[Рассылка] VK лимит запросов, остаток очереди уйдёт в следующем прогоне")
                time.sleep(3)
                break
            else:
                stats["alerts_failed"] += 1
                logging.error(f"[VK] Код {code} для {vk_id}: {message}")
        # 2. Сеть недоступна: очередь переживёт это сама, а прогон обязан дописаться
        except (requests.exceptions.RequestException, VkApiError, OSError) as net_error:
            stats["alerts_retry"] += 1
            logging.warning(f"[Рассылка] Сбой сети, осталось в очереди: {net_error}")
            try:
                db.finish_alert(alert_id, False, str(net_error))
            except (PoolTimeout, OperationalError) as db_error:
                logging.error(f"[Рассылка] Не удалось пометить попытку: {db_error}")
            break
        # 3. База не дала отметить статус
        except (PoolTimeout, OperationalError) as db_error:
            logging.error(f"[Рассылка] База недоступна: {db_error}")
            break
        time.sleep(0.6)
    return stats


# 5. Категории витрины берутся из названия товара, поэтому проставляются без сети.
#    Раньше они не считались вовсе: товар без категории просто висел в «без категории»
def backfill_categories() -> int:
    try:
        rows = db.get_uncategorized(CATEGORY_BATCH)
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[Каталог] Список без категории не получен: {db_error}")
        return 0
    pairs = []
    for product_code, title in rows:
        category = catalog.classify_title(title or "")
        if category:
            pairs.append((product_code, category))
    if not pairs:
        return 0
    try:
        written = db.set_categories(pairs)
        if written:
            logging.info(f"[Каталог] Категории проставлены: {written} из {len(pairs)}")
        return written
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[Каталог] Категории не записаны: {db_error}")
        return 0

# 6. Основной цикл: посмотреть очередные товары, записать, поставить уведомления, разослать
def run_cycle() -> dict:
    logging.info("--- Автономный цикл начат ---")
    started = time.time()
    stats = {"total": 0, "ok": 0, "failed": 0, "queued": 0, "deactivated": []}

    try:
        products = db.get_due_products(PASS_LIMIT)
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[БД] Цикл не получил список товаров: {db_error}")
        notify_owner(f"Бот не смог подключиться к базе: {db_error}")
        return stats

    if not products:
        logging.info("[Обход] Очередь пуста, все товары проверены в срок")
    else:
        # Ветки с полосой ошибок глушим: сайты чинятся, а браузер тратится зря
        health = db.marketplace_health()
        degraded = {m for m, s in health.items() if s["fail_streak"] >= DEGRADED_STREAK}
        for product_code, url, marketplace, title in products:
            if marketplace in degraded:
                db.schedule_product(product_code, DEGRADED_HOLD_MIN)
                logging.warning(f"[Ветка] {marketplace} глушится, {product_code} отложен")
                stats["total"] += 1
                continue
            stats["total"] += 1
            t0 = time.perf_counter()
            price, page_title, sku, error = fetch_price(url)
            elapsed = time.perf_counter() - t0
            try:
                db.record_parse_sample(marketplace, elapsed, price is not None)
                if price is None:
                    stats["failed"] += 1
                    fails = db.register_check_failure(product_code, error or "цена не найдена")
                    if fails >= 14:
                        stats["deactivated"].append(product_code)
                    logging.warning(f"[Пропуск] {product_code}: {error} (подряд {fails})")
                else:
                    snapshot = db.record_price(product_code, price, page_title)
                    if snapshot:
                        stats["ok"] += 1
                        stats["queued"] += queue_for_product(product_code, snapshot, page_title)
            except (PoolTimeout, OperationalError) as db_error:
                logging.error(f"[БД] Пропуск записи для {product_code}: {db_error}")
            except (IntegrityError, DataError) as sql_error:
                logging.error(f"[БД] Данные отклонены для {product_code}: {sql_error}")
            time.sleep(random.randint(MIN_DELAY_SEC, MAX_DELAY_SEC))

    try:
        stats.update(deliver_alerts(get_vk()))
    except (ApiError, VkApiError) as vk_error:
        logging.error(f"[VK] Рассылка не состоялась: {vk_error}")
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[БД] Очередь не выбрана: {db_error}")
    # Любая неожиданность в рассылке не имеет права обрывать прогон:
    # цены уже записаны, а сердцебиение и отчёт пишутся ниже
    except Exception as deliver_error:
        logging.error(f"[Рассылка] Непредвиденный сбой, очередь уйдёт в следующий прогон: {deliver_error}",
                      exc_info=True)
        stats["alerts_retry"] += 1

    stats["runtime"] = round(time.time() - started, 1)
    # Каталог достраиваем после обхода: за прогон могли добавиться новые названия
    stats["categorized"] = backfill_categories()
    summary = (f"Проверено {stats['total']}, читается {stats.get('ok', 0)}, сбой {stats.get('failed', 0)}, "
               f"писем поставлено {stats.get('queued', 0)}, отправлено {stats.get('alerts_sent', 0)}, "
               f"заблокировано {stats.get('alerts_blocked', 0)}, на повторе {stats.get('alerts_retry', 0)}, "
               f"категорий {stats.get('categorized', 0)}, время {stats['runtime']}с")
    try:
        db.heartbeat("cron", summary)
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[БД] Сердцебиение не записано: {db_error}")
    logging.info(f"--- Цикл завершён: {summary} ---")

    # Отчёт владельцу только когда есть что сказать: тихая автоматика не спамит
    problems = []
    if stats["total"] and stats.get("failed", 0) / max(1, stats["total"]) >= FAILURE_ALERT_SHARE:
        problems.append(f"{stats['failed']} из {stats['total']} товаров не читаются")
    if stats.get("deactivated"):
        problems.append("убраны из обхода: " + ", ".join(stats["deactivated"][:5]))
    if stats.get("failed", 0) == stats["total"] and stats["total"]:
        problems.append("похоже, парсер сломан — все проверки пустые")
    if problems:
        notify_owner("Нужен взгляд: " + "; ".join(problems) + f".\n{summary}")
    return stats


# 7. Утренняя сводка: что изменилось, даже если писем не было
def daily_digest() -> None:
    try:
        snap = db.get_health_snapshot()
        hearts = db.get_heartbeats()
        last = hearts[0][1] if hearts else None
        text = (f"Сводка за сутки\n"
                f"Товаров: {snap['products_total']} (активных {snap['products_active']}, "
                f"отложено {snap['products_silent']})\n"
                f"Подписчиков: {snap['subscribers']}, наблюдений цены: {snap['prices']}\n"
                f"Писем отправлено: {snap['alerts_sent']}, в ожидании: {snap['alerts_pending']}, "
                f"не дошло: {snap['alerts_failed']}\n"
                f"Каталог: категорий {snap['catalog_categories']}, без категории {snap['catalog_uncategorized']}\n"
                f"У своей минимумки: {db.count_selection('low')} шт.\n"
                f"Последний прогон: {last}")
        notify_owner(text)
        logging.info("[Сводка] Уходящая владельцу собрана")
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[Сводка] База недоступна: {db_error}")


if __name__ == "__main__":
    os.makedirs(LOG_DIR, exist_ok=True)
    # Прогон выходит каждые ~20 минут: без ротации лог разрастается до сотен мегабайт
    logging.basicConfig(
        level=logging.INFO,
        handlers=[RotatingFileHandler(
            os.path.join(LOG_DIR, "cron_update.log"),
            maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )],
        format="%(asctime)s - [%(levelname)s] - %(message)s",
    )
    mode = (os.getenv("CRON_MODE", "cycle") or "cycle").strip().lower()
    try:
        if mode == "digest":
            daily_digest()
        else:
            run_cycle()
    except KeyboardInterrupt:
        logging.info("Цикл остановлен вручную")
