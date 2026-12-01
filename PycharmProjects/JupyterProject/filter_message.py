import logging
import os
import re
import threading
import time

from pydantic import BaseModel, Field, field_validator
from typing import List, Optional

from dotenv import load_dotenv
from paths import ENV_FILE
from psycopg import OperationalError, IntegrityError, DataError
from psycopg_pool import PoolTimeout
from test_connection import run_parser
import catalog
from data_base import Database, build_product_code, CATALOG_LIMIT
from ai_search import AISearch
from alert_rules import format_value
from learning import normalize_query

load_dotenv(ENV_FILE)

db = Database()
ai = AISearch()

# Значения по умолчанию, если пользователь не указал глубину или лимит
DEFAULT_DAYS = 30
DEFAULT_TOP = 5
# Цель дешевле этой суммы бессмысленна: почти наверняка это дни или лимит выдачи
MIN_TARGET_PRICE = 5.0
# Сколько минут помним, что показали пользователю в поиске, чтобы его подписка
# закрепила запрос за товаром
OFFER_TTL_SEC = 900
# Кому разрешена команда состояния: без этого диагностика утекает всем подписчикам
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(",", " ").split() if x.strip().isdigit()]

# 1. Формируем модель данных
class FilterMessage(BaseModel):
    product_id: List[int] = Field(default=[], description="Полученный ID товара")
    link: List[str] = Field(default=[], description="Все найденные ссылки")
    top_limit: Optional[int] = Field(default=None, ge=1, le=5, description="Лимит вывода товаров(от 1 до 5)")
    days_depth: Optional[int] = Field(default=None, ge=6, le=99, description="Глубина истории(от 6 до 99)")
    target_price: Optional[float] = Field(default=None, description="Целевая цена подписки")
    clear_target: bool = Field(default=False, description="Пользователь попросил цель снять")
    price: Optional[float] = Field(default=None, description="Актуальная цена")
    title: Optional[str] = Field(default=None, description="Название товара")
    clean_text: str = Field(default="", description="Весь чистый текст")

    # Защита от записи нуля в top_limit и days_depth
    @field_validator('top_limit', 'days_depth')
    @classmethod
    def prevent_zero(cls, value: Optional[int]) -> Optional[int]:
        if value == 0:
            return None
        return value


# Регулярные выражения создаются один раз при запуске модуля для ускорения процесса
URL_PATTERN = re.compile(r'\bhttps?://[^\s,]+')
NUMBER_PATTERN = re.compile(r'\b\d{1,2}\b')
# Цель по слову («до 600», «не дороже 90») или по валюте («600 руб», «999₽»)
TARGET_PATTERN = re.compile(
    r'(?:\b(?:до|ниже|не дороже|не выше|макс(?:имум)?)\s+(\d[\d ]{0,9}\d|\d)(?![,.\d])'
    r'|(?<![\d,.])(\d[\d ]{0,9}\d|\d)(?![,.\d])\s*(?:руб|₽))',
    re.IGNORECASE
)
TARGET_CLEAR = re.compile(r'(?:без цели|снять цель|убрать цель|любую цену)', re.IGNORECASE)

# Витрина вызывается словами: кнопка VK просто присылает тот же текст.
# Хвост после слова — аргумент («каталог молочка»), его забирает группа 1
CATALOG_TRIGGER = re.compile(r'^(?:каталог|витрина)\b[:\s,.-]*(.*)$', re.IGNORECASE | re.DOTALL)
SELECTION_TRIGGER = re.compile(r'^(?:подборк\w*|выборк\w*)\b[:\s,.-]*(.*)$', re.IGNORECASE | re.DOTALL)
MY_SUBS_TRIGGER = re.compile(r'^(?:мои подписки|мой список|подписки|список)\b[:\s,.-]*(.*)$',
                             re.IGNORECASE | re.DOTALL)
HELP_TRIGGER = re.compile(r'^(?:помощь|помощи|help|start|меню|команды|что умеешь)\b', re.IGNORECASE)
# «каталог 3» означает лимит, а не категорию из трёх букв
SIZE_ONLY = re.compile(r'^\d+\s*$')

# Память последних выдач поиска по пользователю: (нормазапрос, [коды], время)
_offers: dict = {}
_offers_lock = threading.Lock()


def _remember_offers(peer_id: int, query_norm: str, codes: List[str]) -> None:
    with _offers_lock:
        _offers[peer_id] = (query_norm, codes, time.time())


def _learn_from_offer(peer_id: int, product_code: str) -> None:
    # Подписка на товар из недавней выдачи = подтверждение, что искали именно это
    with _offers_lock:
        offer = _offers.get(peer_id)
        if not offer:
            return
        query_norm, codes, seen_at = offer
        if time.time() - seen_at > OFFER_TTL_SEC:
            del _offers[peer_id]
            return
        if product_code not in codes:
            return
        del _offers[peer_id]
    try:
        db.register_demand(query_norm, product_code)
        logging.info(f"[Обучение] Запрос «{query_norm}» закреплён за {product_code}")
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[Обучение] Спрос не записан: {db_error}")


# 2. Функция определения и распределения полученной ссылки
def filter_url(raw_text: str, current_model: FilterMessage) -> Optional[FilterMessage]:
    found_links = URL_PATTERN.findall(raw_text)
    if not found_links:
        return None

    if len(found_links) > 1:
        current_model.clean_text = "Ошибка! Я могу обработать только одну ссылку!"
        return current_model

    target_url = found_links[0]
    logging.info(f"В сообщении обнаружена ссылка: {target_url}")
    # Браузер живёт в своем потоке, поэтому вызов выглядит обычным синхронным
    price_report, title, parsed_sku = run_parser(target_url)
    current_model.link = [target_url]
    current_model.product_id = [parsed_sku] if parsed_sku is not None else []
    current_model.price = price_report
    current_model.title = title
    logging.debug(f"Модель после разбора ссылки: {current_model}")
    return current_model

# 3. Функция приема спецкоманд
def filter_command(raw_text: str, peer_id: int) -> Optional[str]:
    try:
        cleaned_text = raw_text.strip()
        raw_commands = os.getenv("SPECIAL_COMMANDS", "")
        special_commands = [cmd.strip() for cmd in raw_commands.split(",") if cmd.strip()]
        # Сгенерированные в список команды перебираем и сравниваем с данными из .env
        for cmd in special_commands:
            if not cleaned_text.startswith(cmd):
                continue
            rest = cleaned_text[len(cmd):].strip().lower()
            logging.info(f"Сработал секретный ключ: {cmd} от {peer_id}")
            if cmd == "###":
                # Диагностика бота доступна только владельцу из ADMIN_IDS
                if peer_id not in ADMIN_IDS:
                    logging.warning(f"[Команда] Состояние запросил не владелец: {peer_id}")
                    return "Команда состояния доступна владельцу бота (заполни ADMIN_IDS в .env)"
                return status_report(rest)
            if cmd == "@@@":
                return my_list_report(peer_id)
    # Перехватываем системные ошибки, такие как сбой доступа к окружению
    except OSError as sys_error:
        logging.error(f"Критическая ошибка операционной системы: {sys_error}")
        return "Внутренняя системная ошибка при обработке команды"
    # Перехватываем ошибки неверных типов данных, если .env поврежден
    except (ValueError, KeyError, TypeError) as config_error:
        logging.error(f"Ошибка конфигурации ли типов данных: {config_error}")
        return "Ошибка конфигурации"
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[Команда] База недоступна: {db_error}")
        return "База данных сейчас недоступна"
    return None

# 4. Отчёт о состоянии автоматики: заменяет доступ к серверу для владельца
def status_report(scope: str = "") -> str:
    snap = db.get_health_snapshot()
    lines = [
        "Состояние бота",
        f"Товаров: {snap['products_total']} (в обходе {snap['products_active']}, "
        f"отложено {snap['products_silent']})",
        f"Подписок: {snap['subscribers']}, наблюдений цены: {snap['prices']}",
        f"Писем: отправлено {snap['alerts_sent']}, в очереди {snap['alerts_pending']}, "
        f"не дошло {snap['alerts_failed']}",
        f"Каталог: категорий {snap['catalog_categories']}, без категории {snap['catalog_uncategorized']}",
    ]
    for runner, ran_at, note in db.get_heartbeats():
        age_hours = (time.time() - ran_at.timestamp()) / 3600 if ran_at else None
        human = f"{round(age_hours, 1)} ч назад" if age_hours is not None else "никогда"
        lines.append(f"{runner}: последний запуск {human}")
        if note:
            lines.append(f"   {note}")
    health = db.marketplace_health()
    if health:
        lines.append("Ветки парсера:")
        for marketplace, data in sorted(health.items()):
            state = "глушится" if data["fail_streak"] >= 4 else ("хромает" if data["fail_streak"] else "жива")
            lines.append(f"   {marketplace}: {state}, ошибок подряд {data['fail_streak']}, "
                         f"средняя проверка {round(data['avg_ms'] / 1000, 1)}с, наблюдений {data['samples']}")
    if scope == "длинный":
        rows = db.get_pending_alerts(20)
        lines.append(f"Очередь писем: {len(rows)}")
        for _, vk_id, product_code, reason, _, new_price, attempts, *_ in rows:
            lines.append(f"   {product_code} -> {vk_id} ({reason}, {format_value(new_price)} руб, "
                         f"попытка {attempts})")
    return "\n".join(lines)

# 5. Список того, за чем следит конкретный пользователь
def my_list_report(peer_id: int) -> str:
    rows = db.get_user_products(peer_id)
    if not rows:
        return "Пока за товарами не следишь. Пришли ссылку — начну."
    # Группируем по категории: список из двадцати товаров безразмерной простынёй не читается
    grouped = {}
    for row in rows:
        grouped.setdefault(row[8] or catalog.UNSET_CATEGORY, []).append(row)
    lines = [f"Следишь за {len(rows)} шт.:"]
    index = 0
    for category, items in grouped.items():
        lines.append(f"\n{category} ({len(items)})")
        for row in items:
            _, title, url, target, last_price, checked_at, _, active = row[:8]
            index += 1
            mark = "·" if active else "⏸"
            current = f"{format_value(last_price)} руб" if last_price else "цену ещё не видел"
            goal = f", цель {format_value(target)} руб" if target else ""
            when = f"смотрел {checked_at:%d.%m %H:%M}" if checked_at else "ещё не смотрел"
            lines.append(f"{index}) {mark} {title} — {current}{goal}, {when}\n    {url}")
    lines.append("")
    lines.append("Скажи «до N руб» вместе со ссылкой — напишу именно при этой цене.")
    return "\n".join(lines)

# 6. Функция поиска чисел(лимитов и дней) и текста для анализа запроса
def parse_text_and_numbers(raw_text: str, current_model: FilterMessage) -> FilterMessage:
    try:
        # Ссылки вырезаем, иначе цифры из адресов товара собьют лимиты и глубину
        text_without_urls = URL_PATTERN.sub(' ', raw_text)
        current_model.target_price = None
        current_model.clear_target = False

        if TARGET_CLEAR.search(text_without_urls):
            # «без цели» означает снять ограничение, а не поставить нулевую цель
            text_without_urls = TARGET_CLEAR.sub(' ', text_without_urls)
            current_model.clear_target = True
        else:
            # Цель вырезаем из текста до сбора чисел: «до 60» это цена, а не 60 дней.
            # Берём первое правдоподобное: «до 3 л 500 руб» — цель 500, а не три литра
            for match in TARGET_PATTERN.finditer(text_without_urls):
                digits = re.sub(r'\D', '', match.group(1) or match.group(2) or '')
                value = float(digits) if digits else None
                if value is None or value < MIN_TARGET_PRICE:
                    continue
                current_model.target_price = value
                text_without_urls = (text_without_urls[:match.start()] + ' ' +
                                     text_without_urls[match.end():])
                break

        # Собираем все числа из текста
        numbers = {int(num) for num in NUMBER_PATTERN.findall(text_without_urls)}

        # Ищем максимальный top_limit (от 1 до 5)
        valid_top_limits = [n for n in numbers if 1 <= n <= 5]
        if valid_top_limits:
            current_model.top_limit = max(valid_top_limits)

        # Ищем максимальный days_depth (от 6 до 99)
        valid_days_depth = [n for n in numbers if 6 <= n <= 99]
        if valid_days_depth:
            current_model.days_depth = max(valid_days_depth)

        # Сохраняем текст как есть для дальнейшего анализа
        current_model.clean_text = text_without_urls.strip()
    # Перехват неверных типов данных
    except (ValueError, TypeError) as data_error:
        logging.error(f"Ошибка обработки типов данных: {data_error}")
        current_model.clean_text = raw_text.strip()
    return current_model

# 7. Функция human-читаемой цены
def format_price(value: float) -> str:
    return format_value(value)

# 8. Функция сборки ответа по истории цен: (наблюдений, мин, макс, первая, последняя)
def format_price_report(title: str, url: str, stats: Optional[tuple], days_depth: int) -> str:
    if not stats:
        return f"Товар: {title}\nСсылка сохранена, но истории цен пока нет.\n{url}"
    observations, min_price, max_price, first_price, last_price = stats
    lines = [
        f"Товар: {title}",
        f"Цена сейчас: {format_price(last_price)} руб.",
        f"За {days_depth} дн.: минимум {format_price(min_price)} руб., "
        f"максимум {format_price(max_price)} руб., наблюдений: {observations}",
    ]
    # Пользователю важно понять тренд, а не только текущую цифру
    if float(first_price) != float(last_price):
        delta = float(last_price) - float(first_price)
        direction = "подорожал" if delta > 0 else "подешевел"
        lines.append(f"За период {direction} на {format_price(abs(delta))} руб.")
    if float(last_price) <= float(min_price):
        lines.append("Сейчас это минимум за период.")
    lines.append(url)
    return "\n".join(lines)

# 9. Функция записи товара и сборки ответа по истории цен
def save_and_report(peer_id: int, url: str, sku_id: int, price: float, title: str,
                    days_depth: int, target_price: Optional[float] = None,
                    clear_target: bool = False) -> str:
    try:
        db_history = db.insert_and_retail_data(
            vk_id=peer_id,
            url=url,
            sku_id=sku_id,
            price=price,
            title=title,
            target_price=target_price
        )
        if not db_history:
            return "Ошибка: База данных отклонила запись"
        product_code = build_product_code(url, sku_id)
        _learn_from_offer(peer_id, product_code)
        if clear_target:
            # Обычная ссылка цель не трогает, а явная просьба её снимает
            db.set_target_price(peer_id, product_code, None)
        report = format_price_report(title, url, db.get_price_analytics(product_code, days_depth), days_depth)
        return report + "\n\n" + _alert_promise(price, None if clear_target else target_price, clear_target)
    # Проблемы:
    # 1. Сервер перегружен
    except PoolTimeout as pool_error:
        logging.error(f"[БД Таймаут] Все соединения пула заняты: {pool_error}")
        return f"Товар: {title} получен, но сервер перегружен. Повторите запрос позже"
    # 2. Ошибка сети
    except OperationalError as net_db_error:
        logging.error(f"[БД Сеть] Нет связи с сервером PostgreSQL: {net_db_error}")
        return f"Товар: {title} получен, но база данных временно недоступна"
    # 3. Ошибка данных
    except (IntegrityError, DataError) as sql_error:
        logging.error(f"[БД SQL Ошибка] Нарушение типов или ключей при записи: {sql_error}")
        return f"Товар: {title} получен, но произошла внутренняя ошибка"

# 10. Что именно пообещать пользователю: цель уже достигнута или ещё нет
def _alert_promise(price: Optional[float], target_price: Optional[float],
                   clear_target: bool = False) -> str:
    if clear_target:
        return "Цель снял. Напишу при заметном снижении цены или на её историческом дне."
    if target_price and price is not None and float(price) <= float(target_price):
        return (f"Цель {format_value(target_price)} руб уже достигнута — цена и так ниже. "
                "Напишу при следующем снижении.")
    if target_price:
        return f"Напишу, когда цена опустится до {format_value(target_price)} руб."
    return "Напишу, когда цена заметно упадёт или встанет на свою историческую низкую."

# 11. Функция восстановления ссылки по снятому с картинки артикулу
def url_from_screenshot(sku_id: int, raw_text: str) -> Optional[str]:
    lowered = raw_text.lower()
    if "ozon" in lowered:
        return f"https://ozon.ru/product/{sku_id}/"
    if "магнит" in lowered or "magnit" in lowered:
        return f"https://magnit.ru/product/{sku_id}"
    return None

# 12. Функция обработки снимка с ценой: артикул и цену читает OCR
def analyze_photo(image_path: str, peer_id: int) -> str:
    # Импорт внутри функции: easyocr тянет за собой torch на несколько секунд, крону он не нужен
    from vision_core import recognize_price_tags
    data = recognize_price_tags(image_path)
    sku_id = data.get("sku_id") or 0
    price = data.get("detected_price") or 0
    if data.get("status") != "success" or not sku_id or not price:
        return ("Не удалось разглядеть на снимке артикул и цену. "
                "Пришли ссылку на товар — так точнее.")
    url = url_from_screenshot(sku_id, data.get("raw_text", ""))
    if not url:
        return (f"Артикул {sku_id} и цену {format_price(price)} руб. со снимка считал, "
                "но маркетплейс по тексту определить не удалось. Пришли ссылку на этот товар.")
    title = data.get("title") or f"Товар {sku_id}"
    return save_and_report(peer_id, url, sku_id, float(price), title, DEFAULT_DAYS)

# 13. Функция нечеткого поиска товаров по названию через ИИ
def search_products(query: str, top_limit: int, days_depth: int, peer_id: Optional[int] = None) -> str:
    try:
        all_products = db.get_all_products_for_ai()
        query_norm = normalize_query(query)
        demand = db.get_demand_weights(query_norm)
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[БД] ИИ-поиск не получил список товаров: {db_error}")
        return "База данных временно недоступна, повторите запрос позже"
    matches = ai.find_best_matches(query, all_products, limit=top_limit, demand=demand)
    if not matches:
        return (f"По запросу «{query}» ничего не найдено в твоей базе.\n"
                f"Пришли ссылку на товар, и я начну следить за его ценой.\n"
                f"Скажи «каталог» — покажу, что уже накоплено по категориям.")
    if peer_id is not None:
        _remember_offers(peer_id, query_norm, [str(m[0]) for m in matches])
    blocks = []
    for product_code, sku_id, title, url in matches:
        stats = db.get_price_analytics(product_code, days_depth)
        if not stats:
            blocks.append(f"{title}\n{url}")
            continue
        blocks.append(format_price_report(title, url, stats, days_depth))
    header = f"Нашёл {len(matches)} шт. по запросу «{query}» (период {days_depth} дн.):"
    return header + "\n\n" + "\n\n".join(blocks)

# 14. Каталог: индекс категорий или товары одной категории. None означает, что слово
#     категорией не оказалось, и запрос честнее отправить в обычный поиск
def catalog_report(argument: str, limit: int = CATALOG_LIMIT,
                   days_depth: int = DEFAULT_DAYS) -> Optional[str]:
    argument = "" if SIZE_ONLY.match(argument) else argument.strip()
    try:
        if argument:
            category = catalog.match_category(argument, db.known_categories())
            if not category:
                return None
            rows = db.get_category_items(category, days=days_depth, limit=limit)
            return catalog.render_catalog_items(rows, category, days_depth)
        return catalog.render_catalog_index(db.get_category_overview(days=days_depth))
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[Каталог] База недоступна: {db_error}")
        return "База данных сейчас недоступна"

# 15. Подборки: список рецептов без аргумента, готовая выборка с ним
def selection_report(argument: str, limit: int = CATALOG_LIMIT,
                     days_depth: int = DEFAULT_DAYS) -> Optional[str]:
    argument = "" if SIZE_ONLY.match(argument) else argument.strip()
    try:
        if not argument:
            counts = [(name, db.count_selection(kind, days_depth)) for name, kind, _ in catalog.SELECTIONS]
            return catalog.render_selection_index(counts, days_depth)
        matched = catalog.match_selection(argument)
        if not matched:
            return None
        name, kind = matched
        rows = db.get_selection(kind, days=days_depth, limit=limit)
        return catalog.render_selection(name, kind, rows, days_depth)
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[Подборка] База недоступна: {db_error}")
        return "База данных сейчас недоступна"

# 16. Диспетчер словесных команд: кнопка в VK и набранное руками слово идут одной дорогой.
#     Если слово команды узнали, а категорию или подборку — нет, служебное слово убираем
#     из запроса: искать надо «ножей», а не «каталог ножей»
def app_command(model: FilterMessage, peer_id: int, limit: int, days_depth: int) -> Optional[str]:
    body = (model.clean_text or "").strip()
    if not body:
        return None
    if HELP_TRIGGER.match(body):
        return catalog.help_text()
    if MY_SUBS_TRIGGER.match(body):
        return my_list_report(peer_id)
    for pattern, report in ((CATALOG_TRIGGER, catalog_report), (SELECTION_TRIGGER, selection_report)):
        found = pattern.match(body)
        if not found:
            continue
        argument = found.group(1).strip()
        reply = report(argument, limit, days_depth)
        if reply is None and argument:
            model.clean_text = argument
        return reply
    return None

# 17. Функция распределения принимаемых данных
def analyze_message(raw_text: str, peer_id: int) -> str:
    # 1. Проверка на спецкоманды (выполняется сразу, без модели)
    command_reply = filter_command(raw_text, peer_id)
    if command_reply:
        return command_reply

    # Создаем модель в самом начале
    model_data = FilterMessage()

    # Числа извлекаем в обеих ветках, чтобы «ссылка + 60» означало глубину 60 дней
    parse_text_and_numbers(raw_text, model_data)
    days_depth = model_data.days_depth or DEFAULT_DAYS
    top_limit = model_data.top_limit or DEFAULT_TOP

    # 2. Проверяем наличие ссылок, отправляем на анализ и получаем модель
    if URL_PATTERN.search(raw_text):
        filled_url_model = filter_url(raw_text, model_data)
        if not filled_url_model:
            return "Произошла ошибка при обработке ссылки"

        # Собираем одиночные значения из модели для записи в БД
        price = filled_url_model.price
        title = filled_url_model.title if filled_url_model.title is not None else "Товар без названия"
        url = filled_url_model.link[0] if filled_url_model.link else ""
        sku_id = filled_url_model.product_id[0] if filled_url_model.product_id else None

        # Если данные существуют, то записываем их в БД
        if price is not None and sku_id is not None:
            return save_and_report(peer_id, url, sku_id, price, title, days_depth,
                                   filled_url_model.target_price, filled_url_model.clear_target)
        if filled_url_model.clear_target and sku_id is not None:
            if db.set_target_price(peer_id, build_product_code(url, sku_id), None):
                return f"Цель для «{title}» снят. Напишу при заметном снижении цены."
        if filled_url_model.target_price and sku_id is not None:
            # Цену взять не удалось, но цель пользователь назвал — подписываемся на неё
            if db.set_target_price(peer_id, build_product_code(url, sku_id), filled_url_model.target_price):
                return (f"Цель {format_value(filled_url_model.target_price)} руб запомнил для «{title}». "
                        "Цену сейчас взять не удалось, напишу, когда увижу её при обходе.")
        return (f"Товар: {title} найден"
                f"{', цена: ' + format_price(price) + ' руб.' if price is not None else ', но цена не найдена'}.\n"
                f"Артикул определить не удалось, поэтому подписка не оформлена.")

    # 3. Команды приложения: витрина, подборки, свой список, помощь.
    #    Числа уже разобраны моделью, поэтому «каталог 3» даёт три карточки
    app_reply = app_command(model_data, peer_id,
                            model_data.top_limit or CATALOG_LIMIT, days_depth)
    if app_reply:
        return app_reply

    # 4. Проверка на текстовый запрос (если ссылки в сообщении не было)
    if not model_data.clean_text:
        return "Запрос пуст. Пожалуйста, напишите название товара."

    # 5. Нечеткий поиск по названиям товаров из базы
    return search_products(model_data.clean_text, top_limit, days_depth, peer_id)
