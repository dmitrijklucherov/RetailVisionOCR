import logging
import os
import re
import time
from logging.handlers import RotatingFileHandler

import requests

from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv
from vk_api import vk_api
from vk_api.bot_longpoll import VkBotEventType, VkBotLongPoll
from vk_api.exceptions import ApiError
from vk_api.keyboard import VkKeyboard

from paths import ENV_FILE, LOG_DIR, DATA_DIR
from filter_message import analyze_message, analyze_photo

load_dotenv(ENV_FILE)
TOKEN = os.getenv("VK_TOKEN")
GROUP_ID = os.getenv("GROUP_ID")

# Пока один запрос парсится, остальные пользователи не должны ждать в очереди
executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vk-handler")

# Меню приложения: надписи кнопок — те же слова, что обрабатывает filter_message,
# поэтому нажатие и набранное вручную идут одной дорогой
MENU_LINES = (("Каталог", "Подборки"), ("Мои подписки", "Помощь"))
_menu_cache = {}


def menu_keyboard():
    # Собираем один раз и помним и неудачу: клавиатура от сообщения не зависит
    if "value" in _menu_cache:
        return _menu_cache["value"]
    built = None
    try:
        keyboard = VkKeyboard(one_time=False, inline=False)
        for line_index, line in enumerate(MENU_LINES):
            if line_index:
                keyboard.add_line()
            for label in line:
                keyboard.add_button(label, color="secondary")
        built = keyboard.get_keyboard()
    except Exception as build_error:
        # Отказ собрать меню не имеет права ронять ответ: кнопки — украшение
        logging.error(f"[VK] Меню не собрано: {build_error}")
    _menu_cache["value"] = built
    return built


# Отправка ответа с точечной обработкой отказов со стороны VK
def send_reply(vk, peer_id: int, text: str) -> None:
    payload = {"peer_id": peer_id, "message": text, "random_id": int(time.time() * 1000) % 100000}
    keyboard = menu_keyboard()
    if keyboard:
        payload["keyboard"] = keyboard
    try:
        vk.messages.send(**payload)
    except ApiError as vk_error:
        error_code = vk_error.error.get('error_code')
        # 121 — VK не принял формат клавиатуры. Отвечаем без неё, а не молчим
        if error_code == 121 and "keyboard" in payload:
            logging.warning(f"[VK] Клавиатура отклонена, отвечаем без неё: {vk_error.error.get('error_msg')}")
            payload.pop("keyboard")
            try:
                vk.messages.send(**payload)
                return
            except ApiError as retry_error:
                error_code = retry_error.error.get('error_code')
                vk_error = retry_error
        logging.error(f"Ошибка VK API! Код:{error_code} для {peer_id}: {vk_error.error.get('error_msg')}")
        if error_code == 901:
            logging.warning(f"Пользователь {peer_id} заблокировал сообщения от сообщества")
    except requests.exceptions.RequestException as net_error:
        logging.warning(f"Сбой сети при отправке ответа для {peer_id}: {net_error}")

# 1. Собираем идентификаторы фотографий из вложений сообщения
def collect_photos(message: dict) -> list:
    photo_ids = []
    for attachment in message.get('attachments') or []:
        if attachment.get('type') != 'photo':
            continue
        photo = attachment.get('photo') or {}
        owner_id, photo_id = photo.get('owner_id'), photo.get('id')
        if owner_id and photo_id:
            photo_ids.append(f"{owner_id}_{photo_id}")
    return photo_ids

# 2. Скачиваем самый большой размер снимка в папку data
def download_photo(vk, photo_id: str) -> str | None:
    safe_id = re.sub(r'[^0-9_-]', '', photo_id)
    if not safe_id:
        return None
    try:
        items = vk.photos.get_by_id(photos=safe_id).get('items') or []
        if not items:
            logging.warning(f"[VK] Фото {safe_id} недоступно (удалено или приватное)")
            return None
        sizes = items[0].get('sizes') or []
        best = max(sizes, key=lambda size: size.get('width', 0) * size.get('height', 0), default=None)
        src = (best or {}).get('url') or items[0].get('src')
        if not src:
            logging.warning(f"[VK] У фото {safe_id} нет ссылки на файл")
            return None
        response = requests.get(src, timeout=30)
        response.raise_for_status()
        os.makedirs(DATA_DIR, exist_ok=True)
        local_path = os.path.join(DATA_DIR, f"vk_{safe_id}.jpg")
        with open(local_path, "wb") as f:
            f.write(response.content)
        return local_path
    except ApiError as api_error:
        logging.error(f"[VK]photos.get_by_id отказ для {safe_id}: {api_error}")
    except requests.exceptions.RequestException as net_error:
        logging.error(f"[VK] Не удалось скачать фото {safe_id}: {net_error}")
    return None

# 3. Обработка одного сообщения в рабочем потоке
def process_message(vk, peer_id: int, from_id: int, text: str, photo_ids: list) -> None:
    try:
        if photo_ids:
            image_path = download_photo(vk, photo_ids[0])
            if not image_path:
                send_reply(vk, peer_id, "Не удалось получить снимок. Пришли его еще раз или отправь ссылку на товар.")
                return
            reply = analyze_photo(image_path, peer_id)
            logging.info(f"Пользователь:{from_id} прислал фото {os.path.basename(image_path)}")
            # Удалили дубликаты вложений, чтобы папка data не росла бесконечно
            try:
                os.remove(image_path)
            except OSError:
                pass
        elif text.strip():
            reply = analyze_message(text, peer_id)
            logging.info(f"Пользователь:{from_id}, сделал запрос {text[:80]}")
        else:
            return
        if reply:
            send_reply(vk, peer_id, reply)
    # Проблемы: Ошибка №1. Внутри логики бота
    except (ValueError, KeyError, TypeError) as code_error:
        logging.error(f"Проблемы с ботом! Ошибка: {code_error}", exc_info=True)
        send_reply(vk, peer_id, "Извините, произошла внутренняя ошибка")
    # Ошибка №2. Любой неучтённый сбой рабочего потока
    except Exception as fatal_error:
        logging.error(f"Критический сбой обработки сообщения от {peer_id}: {fatal_error}", exc_info=True)
        send_reply(vk, peer_id, "Извините, произошла внутренняя ошибка")

# Функция принимает сообщение, отправляет в другой файл и отвечает пользователю
def handle_event(event, vk) -> None:
    if event.type != VkBotEventType.MESSAGE_NEW:
        return
    message = event.obj.message
    text = message.get('text') or ''
    peer_id = message['peer_id']
    from_id = message.get('from_id', peer_id)
    photo_ids = collect_photos(message)
    if not text.strip() and not photo_ids:
        return
    executor.submit(process_message, vk, peer_id, from_id, text, photo_ids)

# Функция бесконечного ожидания сообщения
def start_bot():
    vk_session = vk_api.VkApi(token=TOKEN)
    vk = vk_session.get_api()
    # Бесконечное прослушивание сообщений ВК
    while True:
        try:
            longpoll = VkBotLongPoll(vk_session, group_id=GROUP_ID)
            for event in longpoll.listen():
                handle_event(event, vk)
        # Ошибка №1: Проблемы с соеденением
        except requests.exceptions.RequestException as net_error:
            logging.error(f"Ошибка сети: {net_error}")
            logging.info("Попытка переподключения через 5 сек...\n")
            time.sleep(5)
        # Ошибка №2: Сброс сессии
        except ApiError as vk_error:
            error_code = vk_error.error.get('error_code')
            error_msg = vk_error.error.get('error_msg')
            logging.error(f"\nОшибка! Код {error_code}: {error_msg}")
            logging.info("Перезагрузка через 5 сек")
            time.sleep(5)


# Настройка запуска с логированием в файл
if __name__ == "__main__":
    # Создаем папку для логов
    os.makedirs(LOG_DIR, exist_ok=True)
    # Настройка логирования: бесконечный лог на сервере кончается местом на диске,
    # поэтому 5 МБ на файл и три архивных хвоста
    logging.basicConfig(
        level=logging.INFO, # Обычные рабочие события бота
        handlers=[RotatingFileHandler(
            os.path.join(LOG_DIR, "VKbot.log"), # Файл, куда сохранять лог
            maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8" # Кириллица в логе читается без кракозябр
        )],
        format="%(asctime)s - [%(levelname)s] - %(message)s", # Формат даты и сообщения
        datefmt="%Y-%m-%d %H:%M:%S" # Формат времени
    )
    # Первая запись и запуск
    logging.info("---Скрипт бота запущен пользователем---")
    start_bot()
