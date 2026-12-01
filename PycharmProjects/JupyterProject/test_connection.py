import asyncio
import atexit
import logging
import os
import threading
from typing import Tuple, Optional

import requests

from dotenv import load_dotenv
from playwright.async_api import async_playwright, Error as PlaywrightError
from paths import ENV_FILE, PROFILE_DIR
from magnit_parser import process_magnit
from ozon_parser import process_ozon

load_dotenv(ENV_FILE)

# Управляем режимом браузера через .env (для теста на ПК показываем, для сервера нет)
HEADLESS_MODE = os.getenv("HEADLESS", "True").lower() == "true"

# 1. Асинхронная функция приема и распределения ссылки по другим файлам для получения названия и цены
async def try_connect(page, url: str) -> Tuple[Optional[float], str, Optional[int]]:
    try:
        if "magnit" in url.lower():
            price, title, sku_id = await process_magnit(page, url)
            if price:
                logging.info(f"[Парсер] Товар: {title}. Цена: {price}")
                return price, title, sku_id
            else:
                logging.warning(f"[Парсер] Цена не найдена: {title}")
                return None, title, sku_id
        elif "ozon" in url.lower():
            price, title, sku_id = await process_ozon(page, url)
            if price:
                logging.info(f"[Парсер] Товар: {title}. Цена: {price}")
                return price, title, sku_id
            else:
                logging.warning(f"[Парсер] Цена не найдена: {title}")
                return None, title, sku_id
        elif "wildberries" in url.lower() or "/wb/" in url.lower():
            return None, "ВБ пока в разработке", None
        else:
            return None, "Не удалось распознать ссылку маркетплейса", None
    except requests.exceptions.RequestException as net_error:
        logging.error(f"Ошибка сети при запросе к маркетплейсу: {net_error}")
        return None, "Не удалось соединится. Проверьте соединение", None
    except (ValueError, KeyError, TypeError) as parse_error:
        logging.error(f"Изменилась структура сайта: {parse_error}")
        return None, "Не удалось распознать данные на странице товара.", None

# 2. Один общий Chromium на весь процесс: браузер поднимается лениво и переживает несколько ссылок
_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_lock = threading.Lock()
_lock = asyncio.Lock()
_context = None
_playwright = None

def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="browser-loop", daemon=True).start()
    return _loop

async def _ensure_context():
    global _context, _playwright
    async with _lock:
        if _context is None:
            _playwright = await async_playwright().start()
            _context = await _playwright.chromium.launch_persistent_context(
                user_data_dir=PROFILE_DIR,
                headless=HEADLESS_MODE,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=[
                    "--disable-blink-features=AutomationControlled", # Маскировка под человека
                    "--start-maximized", # Открыть во весь экран
                    "--disable-dev-shm-usage", # Запрет использования памяти
                    "--no-sandbox", # Безотказный запуск браузера, что бы виндовс не блокировал
                    "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36",
                    "--lang=ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7" # Прикидываемся браузером с языковыми моделями
                ]
            )
        return _context

# Сбрасываем профиль после сбоя браузера, иначе все последующие запросы падали бы намертво
async def _drop_context() -> None:
    global _context, _playwright
    async with _lock:
        try:
            if _context is not None:
                await _context.close()
            if _playwright is not None:
                await _playwright.stop()
        except Exception as close_error:
            logging.warning(f"[Браузер] Не удалось корректно закрыть контекст: {close_error}")
        _context = None
        _playwright = None

async def _parse(url: str) -> Tuple[Optional[float], str, Optional[int]]:
    try:
        context = await _ensure_context()
    except PlaywrightError as start_error:
        logging.error(f"[Браузер] Не удалось запустить Chromium: {start_error}")
        await _drop_context()
        return None, "Внутренняя ошибка подсистемы браузера", None
    page = await context.new_page()
    try:
        return await try_connect(page, url)
    except PlaywrightError as page_error:
        logging.error(f"[Браузер] Сбой вкладки: {page_error}")
        await _drop_context()
        return None, "Внутренняя ошибка подсистемы браузера", None
    finally:
        try:
            await page.close()
        except PlaywrightError:
            pass

# 3. Точка входа для синхронного кода бота и крона: вызов из любого потока
def run_parser(url: str, timeout: int = 180) -> Tuple[Optional[float], str, Optional[int]]:
    if not url:
        return None, "Ошибка! Ссылка пуста", None
    future = asyncio.run_coroutine_threadsafe(_parse(url), _get_loop())
    return future.result(timeout)

# 4. Перезапуск браузера из синхронного кода: без этого вторая попытка крона
#    упала бы на уже мёртвом контексте
def reset_browser(timeout: int = 20) -> None:
    if _loop is None or (_context is None and _playwright is None):
        return
    try:
        asyncio.run_coroutine_threadsafe(_drop_context(), _get_loop()).result(timeout)
    except Exception as reset_error:
        logging.error(f"[Браузер] Перезапуск не состоялся: {reset_error}")


# При остановке процесса закрываем Chromium, иначе он остается висеть сиротой
def _shutdown() -> None:
    if _loop is None or _context is None:
        return
    try:
        asyncio.run_coroutine_threadsafe(_drop_context(), _loop).result(timeout=5)
    except Exception as shutdown_error:
        logging.warning(f"[Браузер] Контекст не закрыт: {shutdown_error}")

atexit.register(_shutdown)

# Тест
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - [%(levelname)s] - %(message)s")
    test_url = input("Введите ссылку для теста: ")
    if test_url:
        print(run_parser(test_url))
