import logging
import os
import re

from pydantic import BaseModel, Field, field_validator
from typing import List, Optional

from dotenv import load_dotenv
from paths import ENV_FILE
from psycopg import OperationalError, IntegrityError, DataError
from psycopg_pool import PoolTimeout
from test_connection import run_parser
from data_base import Database, build_product_code
from ai_search import AISearch

load_dotenv(ENV_FILE)

db = Database()
ai = AISearch()

# Значения по умолчанию, если пользователь не указал глубину или лимит
DEFAULT_DAYS = 30
DEFAULT_TOP = 3

# 1. Формируем модель данных
class FilterMessage(BaseModel):
    product_id: List[int] = Field(default=[], description="Полученный ID товара")
    link: List[str] = Field(default=[], description="Все найденные ссылки")
    top_limit: Optional[int] = Field(default=None, ge=1, le=5, description="Лимит вывода товаров(от 1 до 5)")
    days_depth: Optional[int] = Field(default=None, ge=6, le=99, description="Глубина истории(от 6 до 99)")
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
def filter_command(raw_text: str) -> Optional[str]:
    try:
        cleaned_text = raw_text.strip()
        raw_commands = os.getenv("SPECIAL_COMMANDS", "")
        special_commands = [cmd.strip() for cmd in raw_commands.split(",") if cmd.strip()]
        # Сгенерированные в список команды перебираем и сравниваем с данными из .env
        for cmd in special_commands:
            if cleaned_text.startswith(cmd):
                logging.info(f"Сработал секретный ключ: {cmd}")
                if cmd == "###": # Потом изменить
                    logging.warning("Вызван удаленный перезапуск системы")
                    return "Перезагружаю систему"
                elif cmd == "@@@":
                    logging.info("Запрошен список пользователей бота")
                    return "Список пользователей"
    # Перехватываем системные ошибки, такие как сбой доступа к окружению
    except OSError as sys_error:
        logging.error(f"Критическая ошибка операционной системы: {sys_error}")
        return "Внутренняя системная ошибка при обработке команды"
    # Перехватываем ошибки неверных типов данных, если .env поврежден
    except (ValueError, KeyError, TypeError) as config_error:
        logging.error(f"Ошибка конфигурации ли типов данных: {config_error}")
        return "Ошибка конфигурации"
    return None

# 4. Функция поиска чисел(лимитов и дней) и текста для анализа запроса
def parse_text_and_numbers(raw_text: str, current_model: FilterMessage) -> FilterMessage:
    try:
        # Ссылки вырезаем, иначе цифры из адресов товара собьют лимиты и глубину
        text_without_urls = URL_PATTERN.sub(' ', raw_text)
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

# 5. Функция human-читаемой цены
def format_price(value: float) -> str:
    rounded = round(float(value), 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip('0').rstrip(',')

# 6. Функция сборки ответа по истории цен: (наблюдений, мин, макс, первая, последняя)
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

# 7. Функция записи товара и сборки ответа по истории цен
def save_and_report(peer_id: int, url: str, sku_id: int, price: float, title: str, days_depth: int) -> str:
    try:
        db_history = db.insert_and_retail_data(
            vk_id=peer_id,
            url=url,
            sku_id=sku_id,
            price=price,
            title=title
        )
        if not db_history:
            return "Ошибка: База данных отклонила запись"
        product_code = build_product_code(url, sku_id)
        stats = db.get_price_analytics(product_code, days_depth)
        return format_price_report(title, url, stats, days_depth)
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

# 8. Функция восстановления ссылки по снятому с картинки артикулу
def url_from_screenshot(sku_id: int, raw_text: str) -> Optional[str]:
    lowered = raw_text.lower()
    if "ozon" in lowered:
        return f"https://ozon.ru/product/{sku_id}/"
    if "магнит" in lowered or "magnit" in lowered:
        return f"https://magnit.ru/product/{sku_id}"
    return None

# 9. Функция обработки снимка с ценой: артикул и цену читает OCR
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

# 10. Функция нечеткого поиска товаров по названию через ИИ
def search_products(query: str, top_limit: int, days_depth: int) -> str:
    try:
        all_products = db.get_all_products_for_ai()
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[БД] ИИ-поиск не получил список товаров: {db_error}")
        return "База данных временно недоступна, повторите запрос позже"
    matches = ai.find_best_matches(query, all_products, limit=top_limit)
    if not matches:
        return (f"По запросу «{query}» ничего не найдено в твоей базе.\n"
                f"Пришли ссылку на товар, и я начну следить за его ценой.")
    blocks = []
    for product_code, sku_id, title, url in matches:
        stats = db.get_price_analytics(product_code, days_depth)
        if not stats:
            blocks.append(f"{title}\n{url}")
            continue
        blocks.append(format_price_report(title, url, stats, days_depth))
    header = f"Нашёл {len(matches)} шт. по запросу «{query}» (период {days_depth} дн.):"
    return header + "\n\n" + "\n\n".join(blocks)

# 8. Функция распределения принимаемых данных
def analyze_message(raw_text: str, peer_id: int) -> str:
    # 1. Проверка на спецкоманды (выполняется сразу, без модели)
    command_reply = filter_command(raw_text)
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
            return save_and_report(peer_id, url, sku_id, price, title, days_depth)
        return (f"Товар: {title} найден"
                f"{', цена: ' + format_price(price) + ' руб.' if price is not None else ', но цена не найдена'}.\n"
                f"Артикул определить не удалось, поэтому подписка не оформлена.")

    # 3. Проверка на текстовый запрос (если ссылки в сообщении не было)
    if not model_data.clean_text:
        return "Запрос пуст. Пожалуйста, напишите название товара."

    # 4. Нечеткий поиск по названиям товаров из базы
    return search_products(model_data.clean_text, top_limit, days_depth)
