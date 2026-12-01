# Самокалибровка: модуль извлекает метрики из того, что бот уже наблюдал,
# и возвращает параметры для следующего шага. Функции чистые и детерминированные,
# поэтому покрываются офлайн-тестами без сети и без базы.
from typing import List, Optional, Sequence

# Ограничитель сверху: волатильный товар проверяем не чаще, чем раз в 4 часа
MIN_CHECK_INTERVAL_MIN = 240
# Спокойный товар не имеет смысла смотреть чаще раза в сутки
MAX_CHECK_INTERVAL_MIN = 1440
# Волатильность выше этой доли означает «цена ходит», и товар идёт в приоритет
ACTIVE_VOLATILITY = 0.05
# Ниже этой доли цены считаем стабильной: сигнал о снижении по ней не шлём
STABLE_VOLATILITY = 0.01
# Сколько наблюдений нужно, чтобы доверять перцентилю вместо минимума
MIN_SAMPLES_FOR_PERCENTILE = 6
# Границы самокалибровки таймаута страницы, сек
MIN_PAGE_TIMEOUT_SEC = 6
MAX_PAGE_TIMEOUT_SEC = 30
# Худшее наблюдение из этого окна считается выбросом и не дёргает таймаут
PAGE_SAMPLES_WINDOW = 20

MARKETPLACE_CODES = ("O", "M", "MK")


PUNCT_STRIP = ".,;:!?\"'()[]{}«»"

# 1. Нормализация запроса пользователя: приводим «Ножницы ПО металлу!» и
#    «ножницы по металлу » к одному ключу, иначе спрос копится в разных строках
def normalize_query(text: str) -> str:
    if not text:
        return ""
    words = [w.strip(PUNCT_STRIP).lower() for w in str(text).split()]
    return " ".join(w for w in words if w)


# 2. Экспоненциальное сглаживание: свежее наблюдение важнее старого,
#    но единичный скачок не должен переписывать всю историю
def ewma(previous: Optional[float], sample: float, alpha: float = 0.3) -> float:
    if previous is None:
        return float(sample)
    return alpha * float(sample) + (1 - alpha) * float(previous)


# 3. Относительные изменения цен подряд: |новая-старая|/старая
def relative_changes(prices: Sequence[float]) -> List[float]:
    changes = []
    ordered = [float(p) for p in prices if p and float(p) > 0]
    for older, newer in zip(ordered, ordered[1:]):
        if older > 0:
            changes.append(abs(newer - older) / older)
    return changes


# 4. Волатильность товара — сглаженная величина хода цены в долях.
#    prices передаются от старых к новым, как их отдаёт price_history
def update_volatility(current: Optional[float], prices: Sequence[float]) -> float:
    changes = relative_changes(prices)
    if not changes:
        return float(current or 0.0)
    return round(ewma(current, max(changes)), 4)


# 5. Как скоро снова смотреть товар. Волатильный опрашиваем чаще, потому что
#    снижение можно пропустить между ежедневными прогонами; стабильный — раз в сутки
def next_check_delay_minutes(volatility: float) -> int:
    vol = max(0.0, float(volatility or 0.0))
    if vol >= ACTIVE_VOLATILITY:
        return MIN_CHECK_INTERVAL_MIN
    if vol <= STABLE_VOLATILITY:
        return MAX_CHECK_INTERVAL_MIN
    # Между границами интервал плавно сокращается от суток к четырём часам
    span = ACTIVE_VOLATILITY - STABLE_VOLATILITY
    share = (vol - STABLE_VOLATILITY) / span
    return int(MAX_CHECK_INTERVAL_MIN - share * (MAX_CHECK_INTERVAL_MIN - MIN_CHECK_INTERVAL_MIN))


# 6. Порог «цена статистически низкая»: перцентиль собственной истории товара.
#    Фиксированный минимум по всем товарам не работает — цена ножниц и холодильника разные
def percentile(values: Sequence[float], share: float) -> Optional[float]:
    numbers = sorted(float(v) for v in values if v and float(v) > 0)
    if not numbers:
        return None
    index = min(len(numbers) - 1, max(0, int(round(share * (len(numbers) - 1)))))
    return numbers[index]


def low_price_threshold(prices: Sequence[float], share: float = 0.20) -> Optional[float]:
    numbers = [float(p) for p in prices if p and float(p) > 0]
    if len(numbers) < MIN_SAMPLES_FOR_PERCENTILE:
        # Наблюдений мало: любое новое минимум-значение считалось бы «низкой ценой»,
        # и письмо уходило бы на каждом шаге. Ждём, пока история накопится
        return None
    return percentile(numbers, share)


def is_low_price(price: float, history_prices: Sequence[float], share: float = 0.20) -> bool:
    threshold = low_price_threshold(history_prices, share)
    if threshold is None or price is None:
        return False
    return float(price) <= threshold


# 7. Таймаут ожидания страницы из фактических времён отдачи. Жёсткая константа
#    либо режет медленные страницы, либо тормозит крон на быстрых
def adaptive_timeout(sample_seconds: Sequence[float]) -> float:
    clean = sorted(float(s) for s in sample_seconds if s and float(s) > 0)
    if not clean:
        return float(MAX_PAGE_TIMEOUT_SEC)
    window = clean[-PAGE_SAMPLES_WINDOW:]
    # Худшее из окна с запасом, но в разумных границах
    estimate = max(window) * 1.5
    return round(min(MAX_PAGE_TIMEOUT_SEC, max(MIN_PAGE_TIMEOUT_SEC, estimate)), 1)


# 8. Разделение сбоев: временная недоступность сайта и поломка парсера требуют
#    разного лечения. Мусор по цене — признак того, что разбор страницы сломался
def is_parser_breakage(errors: Sequence[str]) -> bool:
    broken_markers = ("не найден", "ошибка разбора", "структур", "нет селектора", "timeout")
    lowered = [str(err).lower() for err in errors]
    return sum(1 for err in lowered if any(marker in err for marker in broken_markers)) >= max(2, len(lowered) // 2)


def is_transient_network(errors: Sequence[str]) -> bool:
    net_markers = ("таймаут", "connection", "timed out", "dns", "нет ответа", "unavailable", "503")
    lowered = [str(err).lower() for err in errors]
    return all(any(marker in err for marker in net_markers) for err in lowered) if lowered else False


# 9. Уверенность по товару из накопленных ответов пользователей: запрос, который
#    привёл к подписке, закрепляется за товаром и в следующий раз поднимается выше
def alias_confidence(hits: int, attempts: int) -> float:
    if attempts <= 0:
        return 0.0
    return round(min(1.0, hits / attempts), 3)
