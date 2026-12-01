# Интеграционная проверка автоматики: очередь уведомлений, автономный прогон крона,
# пользовательский слой (цель по цене, команды ### и @@@, обучение спросу)
# и витрина (категории, подборки, команды приложения).
# Нужна отдельная база vkbot_test, рабочие данные не трогаются:
#   createdb -U postgres vkbot_test
#   python test_autonomy.py
import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ["DB_HOST"] = "127.0.0.1"
os.environ["DB_NAME"] = "vkbot_test"
os.environ["ADMIN_IDS"] = "777"
os.environ["SPECIAL_COMMANDS"] = "###,@@@"
# Прогон без пауз и с короткой полосой ошибок: иначе проверка идёт минутами
os.environ["CRON_MIN_DELAY"] = "0"
os.environ["CRON_MAX_DELAY"] = "0"
os.environ["CRON_RETRIES"] = "1"
os.environ["CRON_DEGRADED_STREAK"] = "2"

import psycopg

from dotenv import load_dotenv
from paths import ENV_FILE
from vk_api.exceptions import ApiError

import cron_update as cron
import filter_message as fm
import migrate
from alert_rules import decide, build_message, REASON_TARGET, REASON_DROP, REASON_LOW
from data_base import Database, MAX_FAILED_CHECKS

load_dotenv(ENV_FILE)
db = Database()

TABLES = ("alert_queue", "query_alias", "price_history", "user_subscriptions",
          "products", "parser_stats", "bot_heartbeat")
ok = fail = 0
# Крон подменяет time.sleep на пустышку: для истории цен нужны настоящие паузы,
# иначе снимки попадают в один момент now() и порядок первой/последней цены не определён
real_sleep = time.sleep


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  OK  {name} {extra}")
    else:
        fail += 1
        print(f" !!  {name} {extra}")


def reset_tables() -> None:
    # Сброс обязателен: иначе счётчики полос и очереди переходят из фазы в фазу
    with db._conn() as conn:
        for table in TABLES:
            conn.execute(f"truncate table {table} restart identity cascade;")
        conn.commit()


def query(sql, params=()):
    with db._conn() as conn:
        return conn.execute(sql, params).fetchall()


def execute(sql, params=()):
    with db._conn() as conn:
        conn.execute(sql, params)


# ---------------------------------------------------------------------------
def phase_queue():
    print("=== Фаза 1. Подписка, очередь уведомлений и метрики ===")
    vk_id = 100001
    url = "https://www.ozon.ru/product/nozhnicy-2969633047/"
    code = "O_2969633047"

    history = db.insert_and_retail_data(vk_id, url, 2969633047, 1172.0, "Ножницы", target_price=900)
    check("запись истории", history is not None)
    rows = db.get_user_products(vk_id)
    check("целевая цена сохранена", rows and float(rows[0][3]) == 900.0,
          f"target={rows[0][3] if rows else None}")

    last = None
    for price in [1172, 1150, 1160, 1120, 1100, 850]:
        last = db.record_price(code, float(price))
        # now() — это время транзакции: без шага наблюдения могут встать в один момент
        time.sleep(0.01)
    check("снимок возвращается", last is not None)
    check("волатильность растёт", last and float(last["volatility"]) > 0.01,
          f"vol={last['volatility']:.4f}")
    check("интервал проверки сокращён", last and last["next_delay_min"] < 1440,
          f"delay={last['next_delay_min']} мин")
    sched = query("select next_check_at, last_checked_at from products where product_code = %s", (code,))
    check("следующая проверка назначена в пределах суток",
          sched and sched[0][0] and (sched[0][0] - sched[0][1]).total_seconds() < 6 * 3600)
    check("спокойный товар не проверяется сейчас", all(r[0] != code for r in db.get_due_products()))

    targets = db.get_alert_targets(code)
    _, target, last_alert = targets[0]
    reasons = decide(last["new_price"], last["old_price"], target, last["history"], last_alert)
    check("мишень достигнута", REASON_TARGET in reasons, f"reasons={reasons}")
    check("низкая цена замечена", REASON_LOW in reasons or REASON_DROP in reasons)
    db.queue_alert(vk_id, code, reasons[0], last["new_price"], last["old_price"])
    pending = db.get_pending_alerts()
    check("уведомление в очереди", len(pending) == 1, f"pending={len(pending)}")
    check("в очереди есть название товара", pending and pending[0][7] == "Ножницы")

    for _ in range(4):
        db.queue_alert(vk_id, code, reasons[0], last["new_price"], last["old_price"])
    check("дублей нет", len(db.get_pending_alerts()) == 1, f"pending={len(db.get_pending_alerts())}")

    status = db.finish_alert(pending[0][0], False, "VK API код 6: слишком много запросов")
    check("после отказа осталось в очереди", status == "pending", status)
    check("попытка засчитана", db.get_pending_alerts()[0][6] == 1)
    for _ in range(4):
        db.finish_alert(pending[0][0], False, "таймаут сети")
    check("исчерпанные попытки помечены провалом", db.get_pending_alerts() == [])
    check("провал учтён в метриках", db.get_health_snapshot()["alerts_failed"] >= 1)

    db.queue_alert(vk_id, code, REASON_DROP, 800.0, 900.0)
    blocked = db.get_pending_alerts()[0]
    check("запрет сообщений не зацикливает очередь",
          db.finish_alert(blocked[0], False, "код 901: запрет") == "blocked")

    for _ in range(MAX_FAILED_CHECKS):
        db.register_check_failure(code, "страница недоступна: 404")
    check("товар убран из обхода", db.get_health_snapshot()["products_silent"] == 1)
    check("в списке на проверку его нет", all(r[0] != code for r in db.get_due_products()))
    db.record_price(code, 780.0)
    check("после успешной проверки вернулся", db.get_health_snapshot()["products_active"] == 1)

    db.heartbeat("cron", "прогон: 6 товаров, 1 ошибка")
    hearts = db.get_heartbeats()
    check("пульс прогона записан", hearts and hearts[0][0] == "cron")
    db.record_parse_sample("O", 1.7, True)
    db.record_parse_sample("O", 3.2, True)
    db.record_parse_sample("M", 25.0, False)
    health = db.marketplace_health()
    check("среднее время Озона считается", health["O"]["avg_ms"] == 2450, f"avg={health['O']['avg_ms']}")
    check("полоса ошибок Магнита копится", health["M"]["fail_streak"] == 1)

    db.register_demand("ножницы по металлу", code)
    db.register_demand("ножницы по металлу", code)
    weights = db.get_demand_weights("ножницы по металлу")
    check("спрос закрепился за товаром", weights.get(code) == 1.0, f"weights={weights}")


# ---------------------------------------------------------------------------
class FakeMessages:
    def __init__(self):
        self.sent = []
        self.refuse = set()
        self.net_fail = set()

    def send(self, peer_id=None, message=None, random_id=None):
        if peer_id in self.net_fail:
            self.net_fail.discard(peer_id)
            raise OSError("соединение сброшено")
        if peer_id in self.refuse:
            raise ApiError({"error_code": 901, "error_msg": "запрет"}, method="messages.send")
        self.sent.append((peer_id, message))


class FakeVk:
    def __init__(self):
        self.messages = FakeMessages()


# ---------------------------------------------------------------------------
def phase_cron():
    print("=== Фаза 2. Автономный прогон крона ===")
    owner = 777
    user_a, user_b, user_c = 1001, 1002, 1003
    # O_111 читается и бьёт в целевую цену, O_999 изначально битый,
    # M_222 читается со сильным снижением, M_888 битый — на нём проверяем глушение ветки
    seed = [
        ("O_111", "https://ozon.ru/product/nozhnicy-111/", "O", "Ножницы", 1200.0, user_a, 850.0),
        ("O_999", "https://ozon.ru/product/dead-999/", "O", "Призрак Озон", 500.0, user_c, None),
        ("M_222", "https://magnit.ru/product/222", "M", "Шампунь", 400.0, user_b, None),
        ("M_888", "https://magnit.ru/product/dead-888", "M", "Призрак Магнит", 100.0, user_b, None),
    ]
    for code, url, _, title, first, user, target in seed:
        db.insert_and_retail_data(user, url, int(code.split("_")[1]), first, title, target_price=target)

    vk = FakeVk()
    cron.get_vk = lambda: vk
    prices = {}
    calls = []

    def fake_parser(url):
        for code, seed_url, _, title, _, _, _ in seed:
            if url == seed_url:
                calls.append(code)
                price = prices.get(code)
                return (price, title, int(code.split("_")[1])) if price else (None, "Страница недоступна: 404", None)
        calls.append("?")
        return None, "не распознана", None

    cron.run_parser = fake_parser
    cron.time.sleep = lambda seconds: None

    def alert_rows(status=None):
        where = "where status = %s" if status else ""
        params = (status,) if status else ()
        return query(f"select vk_id, product_code, reason, status, attempts from alert_queue {where} "
                     f"order by alert_id", params)

    prices.update({"O_111": 840.0, "M_222": 300.0})
    vk.messages.net_fail = {user_b}
    stats = cron.run_cycle()
    check("осмотрено 4 товара", stats["total"] == 4, str(stats["total"]))
    check("прочитано 2", stats["ok"] == 2)
    check("сбой 2", stats["failed"] == 2, f"failed={stats['failed']}")
    check("уведомлений поставлено 2", stats["queued"] == 2, f"queued={stats['queued']}")
    check("отправлено 1 (второе не влезло из-за обрыва)", stats.get("alerts_sent") == 1,
          f"sent={stats.get('alerts_sent')}")
    pending = alert_rows("pending")
    check("оборванное письмо осталось в очереди", len(pending) == 1, f"pending={pending}")
    check("попытка засчитана", pending and pending[0][4] == 1)
    sent = alert_rows("sent")
    check("долетевшее помечено", len(sent) == 1 and sent[0][2] == "target", f"sent={sent}")
    check("цель пользователя сработала первой", any(r[2] == "target" for r in sent + pending))
    check("пульс прогона записан", db.get_heartbeats()[0][0] == "cron")
    sched = query("select product_code, next_check_at is not null, fail_count from products "
                  "order by product_code")
    check("каждому товару назначен срок", all(r[1] for r in sched),
          str([(r[0], r[2]) for r in sched]))
    check("полоса неудач копится только у битых",
          sorted((r[0], r[2]) for r in sched) == [("M_222", 0), ("M_888", 1), ("O_111", 0), ("O_999", 1)])

    vk.messages.sent.clear()
    stats2 = cron.run_cycle()
    check("отложенные товары не дёргаются", stats2["total"] == 0, f"total={stats2['total']}")
    check("письмо из очереди ушло само", any(p == user_b for p, _ in vk.messages.sent),
          str([p for p, _ in vk.messages.sent]))
    check("текст письма про снижение", any("сни" in m.lower() for _, m in vk.messages.sent))

    execute("update products set next_check_at = now()")
    vk.messages.sent.clear()
    prices.update({"M_222": None, "M_888": None})
    calls.clear()
    cron.run_cycle()
    health = db.marketplace_health()
    check("Магнит ещё проверяется в третий раз", any(c.startswith("M") for c in calls), f"вызовы: {calls}")
    check("Магнит накопил полосу ошибок", health.get("M", {}).get("fail_streak", 0) >= 2, str(health.get("M")))
    check("владелец получил тревогу о сбоях", any(p == owner for p, _ in vk.messages.sent))

    execute("update products set next_check_at = now()")
    calls.clear()
    prices.update({"O_111": 835.0})
    stats4 = cron.run_cycle()
    check("сбитая ветка не дёргается вовсе", all(not c.startswith("M") for c in calls), f"вызовы: {calls}")
    check("Озон жив и проверен", "O_111" in calls)
    check("заглушённые отложены, а не сломаны", stats4["total"] >= 2, f"total={stats4['total']}")
    target_rows = [r for r in alert_rows() if r[2] == "target"]
    check("цель не дублируется, пока цена ниже уровня", len(target_rows) == 1,
          f"писем по цели: {len(target_rows)}")


# ---------------------------------------------------------------------------
def phase_user():
    print("=== Фаза 3. Пользовательский слой ===")
    owner = 777
    user_a, user_b = 1001, 1002
    url = "https://ozon.ru/product/nozhnicy-111/"
    state = {"price": 1200.0}
    fm.run_parser = lambda link: (state["price"], "Ножницы по металлу", 111) if link == url else (None, "404", None)

    def target_of(vk_id):
        rows = query("select target_price from user_subscriptions where vk_id = %s", (vk_id,))
        return float(rows[0][0]) if rows and rows[0][0] is not None else None

    reply = fm.analyze_message(f"ножницы до 850 {url}", user_a)
    check("цель сохранена в подписку", target_of(user_a) == 850.0, str(target_of(user_a)))
    check("обещание по цели в ответе", "опустится до 850" in reply, reply.splitlines()[-1])
    check("отчёт отдан за 30 дней по умолчанию", "За 30 дн." in reply)

    fm.analyze_message("https://magnit.ru/product/222 не дороже 300 руб за 60 дней", user_b)
    check("число 60 осталось глубиной истории", target_of(user_b) is None, str(target_of(user_b)))

    state["price"] = 840.0
    execute("delete from user_subscriptions where vk_id = %s", (user_a,))
    reply = fm.analyze_message(f"{url} до 900", user_a)
    check("бот говорит, что цена уже ниже цели", "уже достигнута" in reply, reply.splitlines()[-1])
    check("подписка с целью записана", target_of(user_a) == 900.0)

    reply = fm.analyze_message(f"{url} без цели", user_a)
    check("цель снята", target_of(user_a) is None, str(target_of(user_a)))
    check("снятие цели подтверждено", "Цель снял" in reply, reply.splitlines()[-1])

    state["price"] = 1200.0
    execute("delete from user_subscriptions where vk_id = %s", (user_a,))
    search_reply = fm.analyze_message("ножницы", user_a)
    check("поиск вернул товар из базы", "Ножницы" in search_reply, search_reply.splitlines()[0])
    fm.analyze_message(url, user_a)
    alias = query("select query_norm, product_code, hits from query_alias")
    check("спрос закрепил запрос за товаром", len(alias) == 1 and alias[0][0] == "ножницы", str(alias))

    db.heartbeat("cron", "проверено 3, читается 3")
    db.record_parse_sample("O", 2.5, True)
    db.queue_alert(user_a, "O_111", "drop", 1100.0, 1200.0)
    answer = fm.filter_command("###", user_a)
    check("чужая попытка отклонена", "владельцу" in answer, answer)
    answer = fm.filter_command("###", owner)
    check("владелец видит состояние", answer.startswith("Состояние бота") and "Товаров:" in answer)
    check("в отчёте есть пульс прогона", "cron: последний запуск" in answer)
    check("в отчёте есть состояние ветки", "O: жива" in answer and "2.5с" in answer)
    check("краткий отчёт не расписывает очередь", "Очередь писем" not in answer)
    answer = fm.filter_command("### длинный", owner)
    check("длинный отчёт расписывает очередь", "1001 (drop, 1100 \u0440\u0443\u0431, попытка 0)" in answer)

    answer = fm.filter_command("@@@", user_a)
    check("список подписок отдан", "Следишь за 1 шт." in answer, answer.splitlines()[0])
    check("в списке есть подсказка про цель", "до N руб" in answer)
    check("пустой список объяснён", "не следишь" in fm.filter_command("@@@", user_b))


# ---------------------------------------------------------------------------
def phase_catalog():
    print("=== Фаза 4. Витрина: категории, подборки, команды приложения ===")
    user_a, user_b = 2001, 2002
    # Пока база пустая, витрина обязана объяснять, а не показывать пустой список
    check("пустой каталог объяснён", "Каталог пуст" in fm.analyze_message("Каталог", user_a))
    check("пустая подборка объяснена", "пока пуста" in fm.analyze_message("подборка упало", user_a))

    # Названия настоящие: по ним и проверяем, что классификатор раскладывает товар сам
    seed = [
        (user_a, "https://ozon.ru/product/5/", 5, "Ножницы по металлу", [1200, 1150, 820, 1172], 900.0),
        (user_a, "https://magnit.ru/product/6", 6, "Манка Шебекинская из твердой пшеницы 500г",
         [99.99, 89.99, 89.99], None),
        (user_b, "https://ozon.ru/product/7/", 7, "Топор кованый Тундра 70 см", [2290, 1793, 1900], None),
        (user_b, "https://magnit.ru/product/8", 8, "Йогурт классический 300г", [79.99, 65.0], None),
        (user_a, "https://ozon.ru/product/9/", 9, "Авоська на колёсах, 40 л", [500, 480], None),
        (user_a, "https://ozon.ru/product/10/", 10, "Соль морская пищевая 1кг", [120, 99], None),
    ]
    codes = {}
    for vk_id, url, sku, title, prices, target in seed:
        db.insert_and_retail_data(vk_id, url, sku, prices[0], title, target_price=target)
        code = f"{'O' if 'ozon' in url else 'M'}_{sku}"
        codes[sku] = code
        for price in prices[1:]:
            db.record_price(code, float(price))
            real_sleep(0.02)

    check("до крана категорий нет", db.category_coverage()[1] == 0, str(db.category_coverage()))
    placed = cron.backfill_categories()
    # «Авоська» намеренно нераспознаваемая: покрытие не обязано быть стопроцентным
    check("кран проставил категории", placed == 5, f"проставлено {placed}")
    check("повтор ничего не перезаписывает", cron.backfill_categories() == 0)
    check("покрытие считает активные", db.category_coverage() == (6, 5), str(db.category_coverage()))
    written = query("select category from products where product_code = %s", (codes[5],))
    check("ножницы ушли в инструменты", written[0][0] == "инструменты", str(written[0][0]))
    check("категории известны", set(db.known_categories()) >= {"инструменты", "бакалея", "молочное"},
          str(db.known_categories()))

    overview = db.get_category_overview()
    named = {row[0]: row for row in overview}
    # Топор и ножницы — одна категория, авоська осталась нераспознанной
    check("индекс считает товары", named["инструменты"][1] == 2, str(named.get("инструменты")))
    check("нераспознанное идёт отдельной строкой", named[fm.catalog.UNSET_CATEGORY][1] == 1,
          str(named.get(fm.catalog.UNSET_CATEGORY)))
    check("минимумка видна в индексе", named["бакалея"][3] >= 1, str(named.get("бакалея")))
    check("индекс сортируется минимумками", overview[0][3] >= overview[-1][3],
          str([(r[0], r[3]) for r in overview]))

    items = db.get_category_items("инструменты")
    check("товары категории отдаются", [r[0] for r in items] == [codes[5], codes[7]],
          str([r[0] for r in items]))
    check("в карточке есть цена и планка", items and float(items[0][3]) == 1172.0
          and float(items[0][4]) == 820.0, str(items[0][3:6] if items else None))
    check("чужой категории нет", db.get_category_items("верблюды") == [])

    # Деактивированный товар витрине не показываем, даже если категория у него есть
    execute("update products set is_active = false where product_code = %s", (codes[7],))
    check("снятый из обхода вне витрины",
          [r[0] for r in db.get_category_items("инструменты")] == [codes[5]]
          and all(codes[7] != r[0] for r in db.get_selection("drop", limit=20)))
    execute("update products set is_active = true where product_code = %s", (codes[7],))

    low = db.get_selection("low", limit=20)
    drop = db.get_selection("drop", limit=20)
    check("подборка минимумка наполнена", codes[6] in [r[0] for r in low], str([r[0] for r in low]))
    check("минимумка сортируется по скидке",
          [float(r[7]) for r in low] == sorted((float(r[7]) for r in low), reverse=True),
          str([(r[0], round(float(r[7]))) for r in low]))
    check("подборка упало наполнена", codes[5] in [r[0] for r in drop] and codes[10] in [r[0] for r in drop],
          str([r[0] for r in drop]))
    check("метрика падения в процентах",
          0 < float(drop[0][7]) <= 100, f"metric={drop[0][7] if drop else None}")
    check("неизвестная подборка пуста", db.get_selection("туфта") == [])
    check("счётчик подборок совпадает с выборкой", db.count_selection("drop") == len(drop))

    db.register_demand("топор", codes[7])
    db.register_demand("топор", codes[7])
    db.register_demand("ножницы", codes[5])
    demand = db.get_selection("demand", limit=20)
    check("подборка популярного по спросу", [r[0] for r in demand] == [codes[7], codes[5]],
          str([r[0] for r in demand]))
    check("метрика спроса — число выборов", float(demand[0][7]) == 2, str(demand[0][7]))

    # Команды приложения: кнопка VK присылает тот же текст, что человек набирает руками
    answer = fm.analyze_message("Каталог", user_a)
    check("каталог открывается индексом", answer.startswith("Каталог: 3 категории") and "инструменты" in answer,
          answer.splitlines()[0])
    answer = fm.analyze_message("каталог инструменты", user_a)
    check("категория по своему слову", "инструменты: 2 шт." in answer and "Ножницы" in answer
          and "Топор" in answer, answer.splitlines()[0])
    answer = fm.analyze_message("каталог молочка", user_a)
    check("категория узнаётся по разговорному слову", "молочное: 1 шт." in answer and "Йогурт" in answer,
          answer.splitlines()[0])
    answer = fm.analyze_message("каталог ножей", user_a)
    check("нераспознанное слово уходит в поиск", "по запросу «ножей»" in answer or "Нашёл" in answer,
          answer.splitlines()[0])
    check("служебное слово не мешает поиску", "каталог ножей" not in answer, answer.splitlines()[0])
    # Та же судьба у неизвестного рецепта подборки: ищем по остатку фразы
    check("неизвестная подборка ищется по своему слову",
          "«туфта»" in fm.analyze_message("подборка туфта", user_a))
    answer = fm.analyze_message("Подборки", user_a)
    check("список подборок показан", "минимумка" in answer and "упало" in answer and "популярное" in answer,
          answer.splitlines()[0])
    answer = fm.analyze_message("подборка упало", user_a)
    check("подборка по имени отдаёт карточки", "Подборка «упало»" in answer and "https://" in answer,
          answer.splitlines()[0])
    check("в подборке есть метрика падения", "за период ниже на" in answer,
          [l for l in answer.splitlines() if "ниже на" in l][:1])
    answer = fm.analyze_message("подборка минимумка", user_a)
    check("минимумка помечена в карточке", "сейчас на своей минимумке" in answer,
          [l for l in answer.splitlines() if "минимумке" in l][:1])
    check("число после команды — лимит, а не категория",
          fm.analyze_message("каталог 2", user_a).startswith("Каталог:"))
    answer = fm.analyze_message("Мои подписки", user_a)
    check("свой список сгруппирован по категориям", "инструменты (1)" in answer, answer.splitlines()[0])
    check("подписка другого пользователя не видна",
          "Топор" not in fm.analyze_message("Мои подписки", user_a)
          and "Топор" in fm.analyze_message("Мои подписки", user_b))
    answer = fm.analyze_message("Помощь", user_a)
    check("помощь описывает приложение", "Каталог" in answer and "Подборки" in answer)
    check("обычный запрос не перехватывается витриной",
          "ничего не найдено" in fm.analyze_message("шерстеед", user_a).lower())

    db.heartbeat("cron", "проверено 6, категорий 5")
    report = fm.filter_command("###", 777)
    check("в отчёте владельца есть строка каталога",
          "Каталог: категорий" in report, [l for l in report.splitlines() if "Каталог" in l])


if __name__ == "__main__":
    try:
        with psycopg.connect(migrate.conninfo(), connect_timeout=5) as probe:
            probe.execute("select 1")
    except psycopg.Error as db_error:
        print(f"База {os.environ['DB_NAME']} недоступна: {db_error}")
        print("Создай её и повтори: createdb -U postgres vkbot_test")
        raise SystemExit(0)

    migrate.apply_schema()
    gaps = migrate.verify_schema()
    if gaps:
        print("Схема неполная:", ", ".join(gaps))
        raise SystemExit(1)

    reset_tables()
    phase_queue()
    reset_tables()
    phase_cron()
    reset_tables()
    phase_user()
    reset_tables()
    phase_catalog()

    print(f"\nИТОГО: OK={ok} ПРОВАЛОВ={fail}")
    raise SystemExit(1 if fail else 0)
