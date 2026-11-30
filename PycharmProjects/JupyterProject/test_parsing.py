# Проверка чистой логики парсеров и фильтра: без сети, браузера и базы данных.
# Запуск: python test_parsing.py (или pytest -q, если установлен)
from bs4 import BeautifulSoup

from data_base import build_product_code
from magnit_parser import MAGNIT_SKU_PATTERN, extract_price_by_html, extract_price_by_json, extract_sku
from ozon_parser import SKU_EXTRACTOR, parse_ozon_page_data
from filter_message import (NUMBER_PATTERN, URL_PATTERN, format_price, format_price_report,
                            parse_text_and_numbers, url_from_screenshot, FilterMessage)
from vision_core import extract_title, normalize_text
from ai_search import AISearch


def test_product_code_prefixes():
    assert build_product_code("https://magnit.ru/product/1106090196", 1106090196) == "M_1106090196"
    assert build_product_code("https://cosmetic.magnit.ru/product/12", 12) == "MK_12"
    assert build_product_code("https://www.ozon.ru/product/moloko-123456789/", 123456789) == "O_123456789"
    assert build_product_code("https://www.wildberries.ru/catalog/3.aspx", 3) == "W_3"
    assert build_product_code("https://lenta.com/item/7", 7) == "U_7"


def test_ozon_sku_extractor():
    resolved = [
        "https://www.ozon.ru/product/moloko-temnoe-3-2-1-l-123456789/?at=xyz",
        "https://ozon.ru/product/123456789/",
        "https://m.ozon.ru/product/shampanskoe-9876543210/",
        "https://www.ozon.ru/context/detail/id/123456789/",
    ]
    expected = ["123456789", "123456789", "9876543210", "123456789"]
    for url, want in zip(resolved, expected):
        match = SKU_EXTRACTOR.search(url)
        assert match, url
        assert next(group for group in match.groups() if group) == want, url
    # Короткая ссылка артикула не содержит: его даёт только адрес после редиректа
    assert SKU_EXTRACTOR.search("https://ozon.ru/t/3QPGaIP") is None
    assert SKU_EXTRACTOR.search("https://www.ozon.ru/search/?text=moloko") is None


def test_magnit_sku_extractor():
    assert extract_sku("https://magnit.ru/product/1106090196?shopCode=570061", "") == 1106090196
    assert extract_sku("https://magnit.ru/product/1000279280-manka_500g?shopType=1", "") == 1000279280
    # Если в адресе артикула нет, ищем его в теле страницы
    assert extract_sku("https://magnit.ru/catalog", '{"productId":5011199938}') == 5011199938
    assert extract_sku("https://magnit.ru/catalog", "нет идентификатора") is None


def test_magnit_price_sources():
    soup = BeautifulSoup("<span data-test-id='v-product-detail-price-current'>399,99&#8201;₽</span>", "html.parser")
    # Цена в разметке приходит в копейках
    assert extract_price_by_html(soup) / 100 == 399.99
    assert extract_price_by_json('"actualPrice": 399.99') == 399.99
    assert extract_price_by_json('"price": 399') == 399.0
    assert extract_price_by_json("пустой ответ") is None


def test_ozon_page_parsing_fallback_to_html():
    html = ("<html><body><h1 class='tsHeadline600Large x04'>Ножницы по металлу</h1>"
            "<span class='tsHeadline600Large'>1 172&#160;₽</span></body></html>")
    price, title, sku = parse_ozon_page_data(html, "https://ozon.ru/product/nozhnicy-2969633047/")
    assert price == 1172.0
    assert title == "Ножницы по металлу"
    assert sku == 2969633047


def test_numbers_ignore_urls():
    model = parse_text_and_numbers("покажи 3 товара за 60 дней https://magnit.ru/product/1106090196?shopType=1",
                                   FilterMessage())
    assert model.top_limit == 3
    assert model.days_depth == 60
    assert "magnit.ru" not in model.clean_text
    # Цифры из адреса не должны превращаться в лимиты
    only_link = parse_text_and_numbers("https://ozon.ru/product/x-123456789/?at=1", FilterMessage())
    assert only_link.top_limit is None
    assert only_link.days_depth is None
    # Ноль и значения вне диапазона отбрасываются
    assert parse_text_and_numbers("0 и 5 дней", FilterMessage()).days_depth is None


def test_price_formatting_and_report():
    assert format_price(1172.0) == "1172"
    assert format_price(399.99) == "399.99"
    assert format_price(399.9) == "399.9"
    report = format_price_report("Ножницы", "https://ozon.ru/product/1/", (3, 820, 1200, 1200, 820), 30)
    assert "Ножницы" in report
    assert "минимум 820" in report
    assert "подешевел на 380 руб." in report
    assert "Сейчас это минимум за период." in report
    assert format_price_report("Товар", "url", None, 30).startswith("Товар: Товар")


def test_marketplace_from_screenshot_text():
    assert url_from_screenshot(123, "SKU 123 ozon В корзину") == "https://ozon.ru/product/123/"
    assert url_from_screenshot(456, "МАГНИТ акция") == "https://magnit.ru/product/456"
    assert url_from_screenshot(789, "просто цена 100 ₽") is None


def test_ocr_text_helpers():
    assert normalize_text(["Цена 1\xa0172", "₽"]) == "Цена 1172 ₽"
    title = extract_title(["СКОВОРОДА ГЛУБОКАЯ ЛИТАЯ", "СУСИЛЕННЫМ АНТИПРИГАРНЫМ ПОКРЫТИЕМ",
                           "1728 ₽", "В корзину", "7"])
    assert title == "СКОВОРОДА ГЛУБОКАЯ ЛИТАЯ СУСИЛЕННЫМ АНТИПРИГАРНЫМ ПОКРЫТИЕМ"


def test_ai_search_ranks_similar_titles():
    products = [
        ("M_1", 1, "Картофель фасованный 2кг", "https://magnit.ru/product/1"),
        ("M_2", 2, "Лук репчатый желтый", "https://magnit.ru/product/2"),
        ("O_3", 3, "Картошка молодая отборная", "https://ozon.ru/product/3/"),
    ]
    ai = AISearch()
    matches = ai.find_best_matches("картоха", products, limit=2)
    assert matches, "поиск должен что-то найти"
    found_titles = [row[2] for row in matches]
    assert "Лук репчатый желтый" not in found_titles
    assert any("Картоф" in title or "Картош" in title for title in found_titles)
    assert ai.find_best_matches("   ", products) == []
    assert ai.find_best_matches("молоко", []) == []


if __name__ == "__main__":
    failed = 0
    for name, function in sorted(globals().items()):
        if name.startswith("test_") and callable(function):
            try:
                function()
                print(f"OK   {name}")
            except AssertionError as assertion_error:
                failed += 1
                print(f"FAIL {name}: {assertion_error}")
            except Exception as error:
                failed += 1
                print(f"ERROR {name}: {type(error).__name__}: {error}")
    print("-" * 40)
    print("ПАДЕНИЙ:", failed)
    raise SystemExit(1 if failed else 0)
