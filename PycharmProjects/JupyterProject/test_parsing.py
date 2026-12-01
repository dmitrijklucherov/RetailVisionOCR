# Проверка чистой логики парсеров, фильтра, правил и метрик обучения:
# без сети, браузера и базы данных.
# Запуск: python test_parsing.py (или pytest -q, если установлен)
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

from data_base import build_product_code
from magnit_parser import MAGNIT_SKU_PATTERN, extract_price_by_html, extract_price_by_json, extract_sku
from ozon_parser import SKU_EXTRACTOR, parse_ozon_page_data
from filter_message import (NUMBER_PATTERN, URL_PATTERN, format_price, format_price_report,
                            parse_text_and_numbers, url_from_screenshot, FilterMessage)
from alert_rules import (build_message, decide, is_sane_price,
                         REASON_DROP, REASON_LOW, REASON_TARGET)
from learning import (adaptive_timeout, alias_confidence, is_low_price, is_parser_breakage,
                      is_transient_network, low_price_threshold, next_check_delay_minutes,
                      normalize_query, update_volatility)
from vision_core import extract_title, normalize_text
from ai_search import AISearch
from catalog import (CATEGORY_NAMES, UNSET_CATEGORY, classify_title, help_text, match_category,
                     match_selection, plural, render_card, render_catalog_index,
                     render_catalog_items, render_selection, render_selection_index)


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


def test_target_price_reading():
    # Цель по слову
    model = parse_text_and_numbers("ножницы по металлу до 600", FilterMessage())
    assert model.target_price == 600
    assert model.clean_text == "ножницы по металлу"
    # Цель по валюте, в том числе с разрядом через пробел
    assert parse_text_and_numbers("шампунь не дороже 90 руб", FilterMessage()).target_price == 90
    assert parse_text_and_numbers("молоко 999₽", FilterMessage()).target_price == 999
    assert parse_text_and_numbers("холодильник 12 500 рублей", FilterMessage()).target_price == 12500
    # Число вырезается из текста, иначе «до 60» превратилось бы в 60 дней истории
    model = parse_text_and_numbers("гречка до 60", FilterMessage())
    assert model.target_price == 60 and model.days_depth is None
    # Цена с копейками — не цель: возьмём из неё только дробную часть было бы ошибкой
    assert parse_text_and_numbers("сыр 399,99 руб", FilterMessage()).target_price is None
    # «до 3» — это литры или штуки, а не цена: остаётся лимитом выдачи
    model = parse_text_and_numbers("покажи до 3", FilterMessage())
    assert model.target_price is None and model.top_limit == 3
    # Среди нескольких чисел берём правдоподобную цену, а не первое попавшееся
    assert parse_text_and_numbers("молоко до 3 л 500 руб", FilterMessage()).target_price == 500
    # Просьба снять цель не подписывает на нулевую цену
    model = parse_text_and_numbers("молоко без цели за 60 дней", FilterMessage())
    assert model.target_price is None and model.days_depth == 60
    # Число из адреса ссылки целью не становится
    assert parse_text_and_numbers("https://ozon.ru/product/1-900/?at=2", FilterMessage()).target_price is None


def test_query_normalization():
    assert normalize_query("  Ножницы ПО металлу! ") == "ножницы по металлу"
    assert normalize_query("«Молоко, 3 л»") == "молоко 3 л"
    assert normalize_query("") == ""
    # Один и тот же запрос разными людьми должен копиться в одном ключе
    assert normalize_query("Кефир 0.5%") == normalize_query("кефир 0.5%")


def test_volatility_and_schedule_learning():
    # Цена ходит на 30%: волатильность высокая, товар смотрим чаще
    assert update_volatility(0.0, [1000, 700, 1000]) > 0.05
    # Стабильная цена остаётся стабильной, пока не появилось реальное движение
    assert update_volatility(0.001, [1000, 1000, 1001]) < 0.01
    assert next_check_delay_minutes(0.2) == 240
    assert next_check_delay_minutes(0.0) == 1440
    # Между границами интервал сокращается плавно, а не скачком
    assert 240 < next_check_delay_minutes(0.03) < 1440
    assert next_check_delay_minutes(0.04) < next_check_delay_minutes(0.02)


def test_low_price_is_judged_by_own_history():
    # Короткая история не даёт вывода о низкой цене: иначе письмо слалось бы
    # на каждом новом минимуме, пока наблюдений накопилось мало
    assert low_price_threshold([500, 400, 450]) is None
    assert not is_low_price(400, [500, 400, 450])
    assert is_low_price(10, []) is False
    # На накопленной истории берём перцентиль: минимум не обязан повторяться
    history = [1000, 900, 950, 980, 920, 990, 910, 940]
    threshold = low_price_threshold(history)
    assert 900 <= threshold <= 920, threshold
    assert is_low_price(900, history) and not is_low_price(960, history)


def test_timeout_and_failure_classification():
    # Быстрые страницы получают короткий таймаут, медленные — длинный, но в границах
    assert adaptive_timeout([1.5, 2.0, 1.8]) == 6.0
    assert adaptive_timeout([8.0, 9.0]) == 13.5
    assert adaptive_timeout([40.0, 50.0]) == 30.0
    assert adaptive_timeout([]) == 30.0
    # Сеть лечится повтором, сломанный разбор — только правкой кода
    assert is_transient_network(["Connection reset by peer", "DNS failure"])
    assert not is_transient_network(["цена не найдена", "нет селектора"])
    assert is_parser_breakage(["нет селектора", "изменилась структур страницы"])
    assert not is_parser_breakage(["таймаут", "503"])
    assert alias_confidence(3, 3) == 1.0 and alias_confidence(0, 5) == 0.0


def test_alert_reasons_and_cooldown():
    now = datetime(2026, 12, 1, 12, 0)
    # Цена пересекла запрошенный уровень сверху вниз: цель и заметное снижение вместе
    assert decide(840, 900, 850, [], now=now) == [REASON_TARGET, REASON_DROP]
    # Пока цена лежит ниже цели, письмо по цели не повторяется при каждом обходе
    assert decide(840, 830, 850, [830, 840], now=now) == []
    # Заметное снижение — отдельная причина, даже без цели
    assert REASON_DROP in decide(900, 1000, None, [1000, 950, 900], now=now)
    # Цена стоит на собственном историческом дне: пишем, даже если вчера была такой же
    assert decide(900, 900, None, [1000, 950, 920, 900, 910, 905], now=now) == [REASON_LOW]
    # Снижение в один рубль пользователя не тревожит
    assert decide(999, 1000, None, [1000, 999], now=now) == []
    # Свежее письмо по тому же товару глушит снижение, но не глушит цель
    recent = now - timedelta(hours=1)
    assert decide(800, 1000, None, [1000, 800], last_alert_at=recent, now=now) == []
    assert decide(800, 1000, 850, [1000], last_alert_at=recent, now=now) == [REASON_TARGET]
    # Мусор по цене вообще не порождает писем
    assert decide(0, 1000, 500, [1000], now=now) == []
    assert decide(None, 1000, 500, [1000], now=now) == []
    assert decide(9_999_999, 1000, 500, [1000], now=now) == []
    assert is_sane_price(399.99) and not is_sane_price(-5)

    text = build_message("Ножницы", "https://ozon.ru/product/1/", [REASON_TARGET, REASON_DROP],
                         1000, 840, 850)
    assert "дошла до запрошенной 850 руб" in text
    assert "1000 → 840 руб" in text
    assert text.endswith("https://ozon.ru/product/1/")


def test_demand_reorders_without_breaking_threshold():
    products = [
        ("M_1", 1, "Кефир классический 0.5л", "https://magnit.ru/product/1"),
        ("M_2", 2, "Кефир отборный питьевой", "https://magnit.ru/product/2"),
        ("M_3", 3, "Молоко топлёное 1л", "https://magnit.ru/product/3"),
    ]
    search = AISearch()
    base = search.find_best_matches("кефир", products, limit=3)
    base_codes = [row[0] for row in base]
    assert "M_3" not in base_codes, "молоко не должно попадать в выдачу по кефиру"
    last = base_codes[-1]
    learned_codes = [row[0] for row in search.find_best_matches("кефир", products, limit=3,
                                                                demand={last: 1.0})]
    # Спрос поднимает выбранный товар, но не меняет состав выдачи
    assert sorted(learned_codes) == sorted(base_codes)
    assert learned_codes.index(last) <= base_codes.index(last)
    # Порог сходства спрос не перебивает: товар не о запросе в выдачу не попадёт
    assert search.find_best_matches("qqxxzz чужое", products, demand={"M_1": 1.0}) == []


def test_catalog_classifies_titles_from_the_real_database():
    # Названия взяты из рабочей базы: именно по ним и писались правила
    cases = {
        "Манка Шебекинская из твердой пшеницы 500г": "бакалея",
        "Шампунь для волос Pantene Pro-V Aqua Light 400мл": "уход и косметика",
        "Туалетная бумага белая Deluxe Zemma 8 рулонов 3 слоя": "товары для дома",
        "Аккумуляторные батарейки ААА КОСМОС 1100 mAh, мизинчиковые 12 шт.":
            "элементы питания и электрика",
        "Жидкий акрил для ванны Finnacryl 1,2-1,9 м. 4 кг": "ремонт и отделка",
        "Топор кованый Тундра, фиберглассовое 3К топорище 70 см, 1400 г": "инструменты",
        "Ножницы по металлу": "инструменты",
        "Душ походный аккумуляторный портативный, туристический душ": "туризм и отдых",
        "Набор кухонных ножей": "посуда и кухня",
    }
    for title, expected in cases.items():
        assert classify_title(title) == expected, f"{title} -> {classify_title(title)}"
    assert classify_title("Авоська на колёсах, 40 л") is None
    assert classify_title("") is None and classify_title(None) is None


def test_catalog_rule_order_resolves_word_conflicts():
    # Порядок правил решает спор слов: без него одна основа уводит товар не туда
    assert classify_title("Печень трески, 180 г") == "мясо и рыба"
    assert classify_title("Печенье овсяное, 250 г") == "сладости и снеки"
    assert classify_title("Электрочайник Redmond 1.8 л") == "техника"
    assert classify_title("Шампунь для животных") == "животные"
    assert classify_title("Шампунь для волос") == "уход и косметика"
    assert classify_title("Набор для рисования 36 цветов") == "детское"
    assert classify_title("Горшочек для цветов керамика") == "сад и огород"
    assert classify_title("Раскраска машинки") == "детское"
    assert classify_title("Кроссовки детские") == "одежда и обувь"
    assert classify_title("Соль морская пищевая 1кг") == "бакалея"


def test_catalog_matches_users_own_words():
    assert match_category("молочка", CATEGORY_NAMES) == "молочное"
    assert match_category("инструмент", CATEGORY_NAMES) == "инструменты"
    assert match_category("элементы питания и электрика", CATEGORY_NAMES) == "элементы питания и электрика"
    assert match_category("совершенно несусветное", CATEGORY_NAMES) is None
    assert match_category("", CATEGORY_NAMES) is None
    assert match_selection("минимумку") == ("минимумка", "low")
    assert match_selection("упало") == ("упало", "drop")
    assert match_selection("популярное") == ("популярное", "demand")
    assert match_selection("абракадабра") is None


def test_russian_plural_forms_in_catalog():
    forms = ("категория", "категории", "категорий")
    assert [plural(n, forms) for n in (1, 2, 5, 11, 14, 21, 24, 111)] == [
        "категория", "категории", "категорий", "категорий", "категорий",
        "категория", "категории", "категорий",
    ]


def test_catalog_rendering_shows_price_and_own_low():
    index = render_catalog_index([("молочное", 3, 2, 1), (UNSET_CATEGORY, 1, 1, 0)])
    assert index.startswith("Каталог: 1 категория, 4 товара")
    assert "у минимумки 1" in index and "цену знаю для 2" in index
    assert "пока без категории" in index
    assert "Каталог пуст" in render_catalog_index([])

    card = render_card(1, ("O_1", "Ножницы", "https://ozon.ru/product/1/", 1172, 820, 1200, 4))
    assert "минимум за 30 дн. 820" in card and card.endswith("https://ozon.ru/product/1/")
    assert "цену ещё не видел" in render_card(1, ("O_1", "Нет цены", "", None, None, None, 0))
    assert "В категории «TOOLS» пока пусто" in render_catalog_items([], "TOOLS")

    low = render_selection("минимумка", "low", [("M_2", "Манка", "https://m/2", 90, 90, 90, 2, 0)])
    assert "сейчас на своей минимумке" in low and "за период ниже" not in low
    drop = render_selection("упало", "drop", [("O_1", "Топор", "https://o/1", 1900, 1793, 2290, 4, 25)])
    assert "за период ниже на 25%" in drop and "недавнего максимума" not in drop
    demand = render_selection("популярное", "demand", [("O_1", "Топор", "https://o/1", 1900, 1793, 2290, 4, 2)])
    assert "выбирали 2 раза" in demand and "недавнего максимума" in demand
    assert "пока пуста" in render_selection("упало", "drop", [])

    menu = render_selection_index([("минимумка", 0), ("упало", 2)])
    assert "упало — сильнее всего снизилось за период (2 шт.)" in menu
    assert "минимумка — цена встала на свою историческую минимумку (пока пусто)" in menu
    assert "Каталог" in help_text() and "Подборки" in help_text()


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
