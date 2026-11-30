import logging
import os
import re
from datetime import datetime
from typing import List

import easyocr
import numpy as np
from PIL import Image
from pydantic import BaseModel, Field

from paths import DATA_DIR

# 1.Вызов функции realtime
def get_time():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

# Reader грузит модели несколько секунд, поэтому держим один экземпляр на процесс
_reader = None

def get_reader():
    global _reader
    if _reader is None:
        _reader = easyocr.Reader(['ru', 'en'], gpu=False)
    return _reader

# 2. Модуль проверки качества считанного текста
class OCRResult(BaseModel):
    status: str
    sku_id: int = Field(0, description="Артикул товара")
    detected_price: int = Field(0, ge=0, description="Найденная цена в руб.")
    title: str = Field("", description="Название товара")
    raw_text: str = Field(..., description="Весь остальной текст")
    check_time: str = Field(default_factory=get_time, description="Время записи в базу")

# 3. Нормализация пробелов: OCR отделяет разряды цены обычными и неразрывными пробелами
def normalize_text(lines: List[str]) -> str:
    text = " ".join(lines)
    for exotic in ("\xa0", "\u2009", "\u202f"):
        text = text.replace(exotic, " ")
    # Склеиваем "1 172" в "1172", иначе цена считается по последним трем цифрам
    return re.sub(r'(?<=\d)\s+(?=\d)', '', text)

# 4. Название ищем среди идущих подряд строк: OCR отдает их в порядке чтения,
# а заголовок карточки обычно разбит на две-три строки
def extract_title(lines: List[str]) -> str:
    noise = re.compile(r'артикул|₽|руб|коп|ozon|магнит|%|день|купит|корзин|достав', re.IGNORECASE)
    best, current = "", ""
    for line in lines:
        text = line.strip()
        if len(text) > 5 and not noise.search(text) and not re.fullmatch(r'[\d\s.,%]+', text):
            current = f"{current} {text}".strip()
        else:
            if len(current) > len(best):
                best = current
            current = ""
    if len(current) > len(best):
        best = current
    return best[:120]

# 5. Чтение снимка: cv2.imread на Windows не видит пути с кириллицей, поэтому декодируем через PIL
def load_image(image_path: str):
    with Image.open(image_path) as image:
        return np.array(image.convert("RGB"))

# 6. Функция компьютерного зрения
def recognize_price_tags(image_name: str) -> dict:
    # Имя файла или готовый путь к снимку
    image_path = image_name if os.path.isabs(image_name) else os.path.join(DATA_DIR, image_name)
    if not os.path.exists(image_path):
        logging.error(f"[OCR] Файл не найден: {image_path}")
        return OCRResult(status="error", raw_text=f"Файл {image_name} не найден").model_dump()
    try:
        # Задаём языки чтения и место - процессор ПК
        reader = get_reader()
        # Считываем текст с картинки: только чистый текст без координат рамок
        bounds = reader.readtext(load_image(image_path), decoder='greedy', beamWidth=8,
                                 adjust_contrast=True, detail=0)
        full_raw_text = normalize_text(bounds)
        # Ищем артикул и цену
        id_match = re.search(r'Артикул\b\D*(\d+)', full_raw_text, re.IGNORECASE)
        price_match = re.search(r'(\d+)\s*(?:руб\.?|₽|\bкоп\b)', full_raw_text, re.IGNORECASE)
        product_id = int(id_match.group(1)) if id_match else 0
        detected_price = int(price_match.group(1)) if price_match else 0
        title = extract_title(bounds)
        # Цифры без знака валюты надежнее не считать ценой: это может быть часть названия
        if not detected_price:
            numbers = re.findall(r'\d{3,7}', full_raw_text)
            detected_price = int(numbers[0]) if numbers else 0
        status = "success" if product_id and detected_price else "error"
    except Exception as ocr_error:
        logging.error(f"[OCR] Сбой распознавания {image_name}: {ocr_error}")
        return OCRResult(status="error", raw_text=str(ocr_error)).model_dump()

    validated_data = OCRResult(
        status=status,
        sku_id=product_id,
        detected_price=detected_price,
        title=title,
        raw_text=full_raw_text
    )
    # Возвращаем данные в виде словаря
    return validated_data.model_dump()
