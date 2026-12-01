# Правила уведомлений: чистая логика без базы и без VK. Решает, считать ли цену
# низкой и стоит ли по этому поводу писать пользователю.
from datetime import datetime, timedelta
from typing import List, Optional, Sequence

from learning import is_low_price, low_price_threshold

# Падение дешевле этой доли считается шумом и не тревожит пользователя
MIN_DROP_SHARE = 0.03
# Сколько часов молчать после письма по тому же товару, чтобы не заспамить при качелях
ALERT_COOLDOWN_HOURS = 72
# Цель задана самим пользователем, поэтому cooldown её не касается:
# пересечение уровня — событие редкое и важное
REASON_TARGET = "target"
REASON_DROP = "drop"
REASON_LOW = "low"


# Цена в тексте письма: 399.99 читаем, 400.00 — нет
def format_value(value) -> str:
    rounded = round(float(value), 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def _drop_share(old_price: Optional[float], new_price: float) -> Optional[float]:
    if not old_price or float(old_price) <= 0:
        return None
    return (float(old_price) - float(new_price)) / float(old_price)


def _in_cooldown(last_alert_at: Optional[datetime], now: datetime) -> bool:
    if not last_alert_at:
        return False
    return now - last_alert_at < timedelta(hours=ALERT_COOLDOWN_HOURS)


# Цена должна быть осмысленной: OCR и кривой HTML дают нули и миллионы
def is_sane_price(price: Optional[float]) -> bool:
    if price is None:
        return False
    try:
        value = float(price)
    except (TypeError, ValueError):
        return False
    return 1.0 <= value <= 1_000_000.0


def decide(new_price: Optional[float],
           old_price: Optional[float],
           target_price: Optional[float],
           history_prices: Sequence,
           last_alert_at: Optional[datetime] = None,
           now: Optional[datetime] = None) -> List[str]:
    now = now or datetime.now()
    if not is_sane_price(new_price):
        return []

    reasons: List[str] = []
    silenced = _in_cooldown(last_alert_at, now)

    # 1. Цена пересекла уровень, который запросил сам пользователь.
    #    Именно пересечение: иначе почасовой обход слал бы письмо каждый раз,
    #    пока цена лежит ниже цели
    if target_price and float(new_price) <= float(target_price):
        if old_price is None or float(old_price) > float(target_price):
            reasons.append(REASON_TARGET)

    # 2. Цена упала заметно относительно последнего наблюдения
    drop = _drop_share(old_price, float(new_price))
    if drop is not None and drop >= MIN_DROP_SHARE and not silenced:
        reasons.append(REASON_DROP)

    # 3. Цена низкая относительно собственной истории товара, даже если вчера
    #    была такой же: пользователь мог подписаться уже на дне
    if not silenced and is_low_price(float(new_price), history_prices):
        reasons.append(REASON_LOW)

    return reasons


def build_message(title: str, url: str, reasons: List[str],
                  old_price: Optional[float], new_price: float,
                  target_price: Optional[float] = None) -> str:
    lines = [f"Товар: {title}"]
    if REASON_TARGET in reasons and target_price:
        lines.append(f"Цена дошла до запрошенной {format_value(target_price)} руб.")
    if REASON_DROP in reasons and old_price:
        share = _drop_share(old_price, float(new_price)) or 0.0
        lines.append(f"Цена снизилась: {format_value(old_price)} → {format_value(new_price)} руб. "
                     f"(-{round(share * 100, 1)}%)")
    if REASON_LOW in reasons:
        lines.append(f"Сейчас {format_value(new_price)} руб. — это низкая цена по истории товара.")
    lines.append(url)
    return "\n".join(lines)
