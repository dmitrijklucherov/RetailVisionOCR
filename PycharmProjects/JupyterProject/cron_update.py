import logging
import os
import random
import time

import requests

from dotenv import load_dotenv
from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from vk_api import vk_api
from vk_api.exceptions import ApiError, VkApiError

from paths import ENV_FILE, LOG_DIR
from data_base import Database
from test_connection import run_parser

os.makedirs(LOG_DIR, exist_ok=True)
# Настройка записи лога только для этого файла
logging.basicConfig(
    level=logging.INFO,
    filename=os.path.join(LOG_DIR, "cron_update.log"),
    filemode="a",
    encoding="utf-8",
    format="%(asctime)s - [%(levelname)s] - %(message)s"
)

load_dotenv(ENV_FILE)
db = Database()
TOKEN = os.getenv("VK_TOKEN")
vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

# 1. Функция рассылки уведомлений об изменении цены
def send_price_alert(product_code: str, title: str, url: str, old_price: float,  new_price: float) -> None:
    # Если цена выросла или осталась прежней, пропускаем
    if new_price >= old_price:
        return None
    subscribers = db.get_subscribers_for_product(product_code)
    if not subscribers:
        return None
    # Считаем размер скидки
    discount = round(old_price-new_price, 2)
    message_text = (
        f"📉 Цена снизилась на {discount} руб.!\n\n"
        f"Товар: {title}\n"
        f"Было: {old_price} руб. ➡️ Стало: {new_price} руб.\n"
        f"Ссылка: {url}"
    )
    for vk_id in subscribers:
        try:
            vk.messages.send(
                peer_id=vk_id,
                message=message_text,
                random_id=int(time.time() * 1000) % 100000
            )
            logging.info(f"[Уведомление] Отправлено пользователю: {vk_id} для товара: {product_code}")
        # Проблемы
        # 1. Ошибка со стороны сервера VK
        except ApiError as api_err:
            error_code = api_err.error.get('error_code')
            error_msg = api_err.error.get('error_msg')
            if error_code == 901:
                logging.warning(f"[VK Запрет] Пользователь {vk_id} заблокировал сообщения от сообщества")
            else:
                logging.error(f"[VK API Ошибка] Код: {error_code} для {vk_id}: {error_msg}")
        # 2. Сбой сети или таймаут при запросе к VK
        except requests.exceptions.RequestException as net_err:
            logging.error(f"[VK Сеть] Сбой соединения при отправке уведомления пользователю: {net_err}")
        # 3. Внутренняя ошибка библиотеки vk_api
        except VkApiError as lib_err:
            logging.error(f"[VK Библиотека] Внутренняя ошибка сессии для {vk_id}: {lib_err}")
    return None

# 2. Функция ежедневного обхода ссылок и обновления цен
def run_daily_update() -> None:
    logging.info("---Запуск автоматического обновления цены---")
    # Делаем SQL-запрос и забираем список кортежей(всех уникальных товаров)
    try:
        products = db.get_unique_urls_for_update()
    except (PoolTimeout, OperationalError) as db_error:
        logging.error(f"[БД] Крон не получил список товаров: {db_error}")
        return None
    if not products:
        logging.info("База данных товаров пуста.")
        return None
    # Перемешиваем товары, что бы они не повторялись ежедневно
    random.shuffle(products)
    # Браузер один на весь прогон: Chromium поднимается на первом товаре и переиспользуется
    for product_code, url in products:
        title = product_code
        try:
            price, title, _ = run_parser(url)
            # Если получили цену и название, то записываем новую строку в таблицу и логируем результат
            if price is not None:
                price_change = db.insert_cron_price(product_code, price)
                logging.info(f"[Успех] Товар: {product_code} ({title}) обновлен")
                if price_change:
                    old_price, new_price = price_change
                    send_price_alert(product_code, title, url, old_price, new_price)
            else:
                logging.warning(f"[Пропуск, cron] Не удалось взять цену для продукта: {product_code}")
        except (ValueError, TypeError) as type_error:
            logging.error(f"[Ошибка типов] некорректный формат данных для продукта: {title}, ошибка: {type_error}")
        except Exception as unexpected_error:
            logging.error(f"[Критический сбой, cron] Непредвиденная ошибка: {unexpected_error}", exc_info=True)
        # Генератор случайной задержки выполнения кода
        time.sleep(random.randint(15, 30))
    logging.info("---Ежедневное обновление цен успешно завершено!---")
    return None

# Тест
if __name__ == "__main__":
    run_daily_update()
