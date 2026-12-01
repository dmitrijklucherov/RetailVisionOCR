# Витрина: категории и текстовые блоки каталога. Модуль не знает ни про базу, ни про VK:
# получает строки и возвращает готовый ответ, поэтому проверяется офлайн-тестами
# на реальных названиях товаров без сети и без PostgreSQL.
import re
from typing import Optional, Sequence, Tuple

from alert_rules import format_value

# Категория, под которой товар показывается, пока классификатор его не распознал
UNSET_CATEGORY = "без категории"
# Сколько последних дней считается «своей историей» товара в карточках витрины
DEFAULT_WINDOW_DAYS = 30
# Пока наблюдений меньше двух, сравнивать цену с её же минимумом рано:
# первое же наблюдение и есть минимум, и каждая карточка кричала бы «минимумка»
MIN_SAMPLES_FOR_CARD = 2

# Ё приводим к Е и в названиях, и в правилах, поэтому правила пишутся только через Е
NORM_REPLACES = (("ё", "е"), ("“", '"'), ("”", '"'))

# Порядок правил важен: первое совпадение побеждает. Ножницы уходят в инструменты раньше,
# чем «нож» забирает посуду; походный душ — в туризм раньше, чем «аккумуляторный»
# забирает электрика; «печень трески» — в мясо раньше, чем «печенье» в сладости.
# Короткие и двусмысленные основы берутся в границы слова (\bрис\b, \bсоль\b, \bкофе\b),
# иначе «рисование» стало бы крупой. «Чайник» в посуде сознательно нет: туда же
# просится электрочайник, который относится к технике.
CATEGORY_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("инструменты", (
        r"ножниц", r"топор", r"молотк", r"отвертк", r"шуруповерт", r"дрель", r"перфоратор",
        r"плоскогубц", r"кусачк", r"напильник", r"ножовк", r"рубанок", r"стамеск", r"клещи",
        r"набор ключей", r"разводной ключ", r"уровень строительн", r"точильн", r"лезви",
    )),
    ("туризм и отдых", (
        r"походн", r"туристич", r"палатк", r"спальник", r"термос", r"рюкзак", r"мангал",
        r"розжиг", r"каремат", r"коврик для йоги", r"налобн", r"гермомешок", r"охотнич",
    )),
    ("посуда и кухня", (
        r"нож", r"сковород", r"кастрюл", r"сотейник", r"казан", r"тарелк", r"кружк", r"стакан",
        r"бокал", r"разделочн", r"контейнер для пищ", r"форма для выпечк", r"половник",
        r"венчик", r"шумовк", r"столовые приборы", r"вилк", r"масленка", r"заварник",
        r"салатник", r"хлебница", r"крынка",
    )),
    ("бакалея", (
        r"манк", r"крупа", r"гречк", r"\bрис\b", r"\bмука\b", r"\bмуки\b", r"макарон",
        r"спагетт", r"\bсахар", r"\bсоль\b", r"крахмал", r"\bгорох", r"фасол", r"чечевиц",
        r"масло подсолнеч", r"масло олив", r"растительное масло", r"консерв", r"сухофрукт",
        r"изюм", r"\bлапш",
    )),
    ("молочное", (
        r"молоко", r"молочн", r"кефир", r"творог", r"йогурт", r"сметан", r"\bсыр", r"ряженк",
        r"простокваш", r"сливк", r"масло сливочн", r"снежок",
    )),
    ("мясо и рыба", (
        r"колбас", r"сосиск", r"сардельк", r"ветчин", r"куриц", r"индейк", r"фарш", r"пельмен",
        r"вареник", r"рыба", r"сельд", r"тунец", r"шпрот", r"горбуш", r"треск", r"минтай",
        r"филе", r"печень\b", r"говяж", r"свинин", r"кролик", r"наггетс", r"котлет",
    )),
    ("фрукты и овощи", (
        r"банан", r"яблок", r"груш", r"апельсин", r"мандарин", r"помидор", r"огурц",
        r"картофел", r"морков", r"свекл", r"\bлук\b", r"чеснок", r"капуст", r"перец болгар",
        r"винегрет", r"замороженн", r"овощн",
    )),
    ("напитки", (
        r"\bвода\b", r"\bсок\b", r"\bсока\b", r"\bсоком\b", r"лимонад", r"\bчай\b",
        r"\bкофе\b", r"кофейн", r"\bморс\b", r"газирован", r"энергетич", r"\bквас\b",
        r"безалкогольн", r"морсов",
    )),
    ("сладости и снеки", (
        r"шоколад", r"конфет", r"печенье", r"вафл", r"чипс", r"сухарик", r"баранк", r"зефир",
        r"пастил", r"халва", r"пряник", r"мармелад", r"ирис", r"орех", r"козинак", r"батончик",
    )),
    ("уход и косметика", (
        # «Шампунь для животных» остаётся зоотоварам: Уход идёт раньше и забрал бы его
        r"шампунь(?!\D*животн)", r"бальзам для волос", r"гель для душа", r"\bмыло\b", r"мыльн",
        r"\bкрем\b", r"зубн\w* паст", r"зубн\w* щетк", r"дезодорант", r"лосьон",
        r"тональн", r"тушь", r"скраб", r"мицелляр", r"бритв", r"станок для брить",
    )),
    ("бытовая химия", (
        r"стирк", r"стиральн", r"пятновыводит", r"отбеливател", r"кондиционер для белья",
        r"посудомо", r"средство для уборк", r"мусорн пакет", r"туалетн\w* гель",
        r"освежитель", r"антисептик", r"перчатки хозяйств", r"средство от ", r"\bмоющ",
    )),
    ("товары для дома", (
        r"туалетн\w* бумаг", r"бумага туалетн", r"салфетк", r"полотенц", r"скотч", r"лампочк",
        r"мусорное ведро", r"прихватк", r"губк", r"вешалк", r"органайзер", r"шторн",
        r"\bподставка", r"коврик для ванны", r"\bерш", r"игольн", r"нитк", r"\bсвеч\b",
    )),
    ("элементы питания и электрика", (
        r"батарейк", r"аккумулятор", r"зарядн", r"повербанк", r"power bank", r"кабель",
        r"удлинитель", r"розетк", r"стабилизатор", r"фонар", r"мультиметр", r"паяльник",
        r"элемент\w* питания",
    )),
    ("ремонт и отделка", (
        r"акрил", r"герметик", r"\bкраск", r"эмаль", r"\bлак\b", r"лаки", r"грунтовк",
        r"шпаклевк", r"\bклей\b", r"монтажная пена", r"обои", r"плитк", r"ламинат", r"плинтус",
        r"малярн", r"валик", r"кисть", r"штукатурк", r"гипсокартон", r"саморез", r"дюбел",
        r"растворител", r"лак для",
    )),
    ("сад и огород", (
        r"\bсемен", r"удобрен", r"грунт для", r"горш", r"лопат", r"тяпк", r"шланг", r"теплиц",
        r"растени", r"цветок", r"цветочн", r"секатор", r"газон", r"парник",
    )),
    ("животные", (
        r"корм для", r"кошачь", r"собачь", r"\bлоток\b", r"поилка", r"аквариум", r"ветеринар",
        r"для животн",
    )),
    ("одежда и обувь", (
        r"носк", r"кроссовк", r"футболк", r"кофт", r"куртк", r"обув", r"тапочк",
        r"колготк", r"шапк", r"шарф", r"\bбелье\b", r"джинс", r"пижам", r"халат",
    )),
    ("детское", (
        r"подгузник", r"детск", r"игрушк", r"конструктор", r"кукл", r"пазл", r"сортер",
        r"пустышк", r"творчеств", r"рисун", r"рисован", r"раскраск",
    )),
    ("техника", (
        r"наушник", r"телевизор", r"пылесос", r"микроволн", r"мультиварка", r"ноутбук",
        r"смартфон", r"телефон", r"часы", r"монитор", r"клавиатур", r"электрочайник",
        r"кофемашина", r"весы кухонн", r"роутер", r"wi-fi", r"пароочистит", r"мясорубк",
    )),
)

CATEGORY_NAMES: Tuple[str, ...] = tuple(name for name, _ in CATEGORY_RULES)

# Правила компилируются один раз при импорте: названия перебираются на каждом прогоне
COMPILED_RULES: Tuple[Tuple[str, Tuple[re.Pattern, ...]], ...] = tuple(
    (name, tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns))
    for name, patterns in CATEGORY_RULES
)

# Подборки считаются из накопленных данных, поэтому наполняются сами по мере обхода
SELECTIONS: Tuple[Tuple[str, str, str], ...] = (
    ("минимумка", "low", "цена встала на свою историческую минимумку"),
    ("упало", "drop", "сильнее всего снизилось за период"),
    ("популярное", "demand", "что чаще всего выбирали по запросу"),
)
SELECTION_KINDS = {name: kind for name, kind, _ in SELECTIONS}
SELECTION_HINTS = {name: hint for name, _, hint in SELECTIONS}
DEFAULT_SELECTION = "минимумка"


# 1. Нормализация: ё->е, кавычки и пробелы. Одинаково для названия товара и слова пользователя
def normalize(text: str) -> str:
    result = str(text or "").lower()
    for src, dst in NORM_REPLACES:
        result = result.replace(src, dst)
    return re.sub(r"\s+", " ", result).strip()


# 2. Категория по названию товара: первое совпадение, иначе None
def classify_title(title: str) -> Optional[str]:
    text = normalize(title)
    if not text:
        return None
    for name, patterns in COMPILED_RULES:
        for pattern in patterns:
            if pattern.search(text):
                return name
    return None


# 3. Пользователь называет категорию по-своему: «молочка», «инструмент», «электрика».
#    Сначала точное совпадение, затем классификатор по этому же слову, затем подстрока
def match_category(word: str, known: Sequence[str]) -> Optional[str]:
    wanted = normalize(word)
    if not wanted:
        return None
    for name in known:
        if normalize(name) == wanted:
            return name
    guessed = classify_title(wanted)
    if guessed and guessed in known:
        return guessed
    for name in known:
        norm = normalize(name)
        if wanted in norm or norm in wanted:
            return name
    # Окончания у категорий разные («молочка» и «молочное»), поэтому сравниваем начало слова.
    # Общее совпадение внутри строки тут недопустимо: «елда» находила бы «товары для дома»
    if len(wanted) >= 5:
        for name in known:
            if normalize(name).startswith(wanted[:5]) or wanted.startswith(normalize(name)[:5]):
                return name
    return None


# 4. Подборка по тому же принципу: «минимумку», «упало», «популярное» понимают друг друга
def match_selection(word: str) -> Optional[Tuple[str, str]]:
    wanted = normalize(word)
    if not wanted:
        return None
    for name, kind, _ in SELECTIONS:
        norm = normalize(name)
        if wanted == norm or wanted in norm or norm in wanted:
            return name, kind
    if len(wanted) >= 4:
        for name, kind, _ in SELECTIONS:
            if wanted[:4] == normalize(name)[:4]:
                return name, kind
    return None


# 5. Русское склонение числительного: «1 категория», «2 категории», «5 категорий»
def plural(value: int, forms: Tuple[str, str, str]) -> str:
    number = abs(int(value)) % 100
    tail = number % 10
    if 11 <= number <= 14:
        return forms[2]
    if tail == 1:
        return forms[0]
    if 2 <= tail <= 4:
        return forms[1]
    return forms[2]


# 6. Карточка одной строки витрины: цена, своя планка и ссылка.
#    Ожидается (код, название, ссылка, цена, минимум, максимум, наблюдений).
#    delta=False — для подборки, где причину показа пишет сама подборка
def render_card(index: int, row: Sequence, days: int = DEFAULT_WINDOW_DAYS,
                delta: bool = True) -> str:
    product_code, title, url = row[0], row[1], row[2]
    price, min_price, max_price = row[3], row[4], row[5]
    samples = int(row[6] or 0)
    lines = [f"{index}. {title or product_code}"]
    if price is None:
        lines.append("   цену ещё не видел")
    else:
        note = f"   {format_value(price)} руб"
        enough = samples >= MIN_SAMPLES_FOR_CARD and min_price is not None
        if enough:
            note += f", минимум за {days} дн. {format_value(min_price)}"
            if max_price is not None and float(max_price) > float(min_price):
                note += f", максимум {format_value(max_price)}"
        lines.append(note)
        if enough and float(price) <= float(min_price):
            lines.append("   сейчас на своей минимумке")
        elif delta and max_price is not None and float(max_price) > float(price):
            below = float(max_price) - float(price)
            share = round(below / float(max_price) * 100)
            lines.append(f"   на {format_value(below)} руб ниже недавнего максимума ({share}%)")
    if url:
        lines.append(f"   {url}")
    return "\n".join(lines)


# 7. Индекс категорий: отвечает на «что у тебя вообще есть».
#    Ожидается (категория, товаров, с известной ценой, у своей минимумки)
def render_catalog_index(rows: Sequence[Sequence]) -> str:
    if not rows:
        return ("Каталог пуст. Пришли ссылку на товар Озона или Магнита — начну следить за ценой, "
                "категория определится сама.")
    total_items = sum(int(row[1]) for row in rows)
    real = [row for row in rows if row[0] != UNSET_CATEGORY]
    lines = [f"Каталог: {len(real)} "
             f"{plural(len(real), ('категория', 'категории', 'категорий'))}, {total_items} "
             f"{plural(total_items, ('товар', 'товара', 'товаров'))}"]
    for index, row in enumerate(rows, start=1):
        category, items, priced, at_min = str(row[0]), int(row[1]), int(row[2]), int(row[3])
        tail = f"{items} шт."
        if at_min:
            tail += f", у минимумки {at_min}"
        if priced < items:
            tail += f", цену знаю для {priced}"
        lines.append(f"{index}. {category} — {tail}")
    lines.append("")
    lines.append("Скажи «каталог <категория>» — покажу товары и ссылки.")
    if len(real) < len(rows):
        lines.append("Часть товаров пока без категории: распознаю её по названию в следующем прогоне.")
    return "\n".join(lines)


# 8. Товары одной категории
def render_catalog_items(rows: Sequence[Sequence], category: str,
                         days: int = DEFAULT_WINDOW_DAYS) -> str:
    if not rows:
        return (f"В категории «{category}» пока пусто. Пришли ссылку на товар из неё — "
                "категория подставится сама.")
    cards = [render_card(index, row, days) for index, row in enumerate(rows, start=1)]
    return f"{category}: {len(rows)} шт. за {days} дн.\n\n" + "\n\n".join(cards)


# 9. Подборка: база уже отсортировала строки, последняя колонка — метрика подборки
def render_selection(name: str, kind: str, rows: Sequence[Sequence],
                     days: int = DEFAULT_WINDOW_DAYS) -> str:
    if not rows:
        return (f"Подборка «{name}» пока пуста: коплю цены при обходе, и как только истории "
                "хватит — она наполнится сама.")
    blocks = []
    for index, row in enumerate(rows, start=1):
        metric = float(row[7] or 0)
        # «упало» metric считает от первой цены периода, поэтому его дельту в карточке
        # показывать не нужно — иначе одна и та же скидка идёт двумя строками
        hide_delta = kind == "drop"
        card = render_card(index, row[:7], days, delta=not hide_delta)
        hits = round(metric)
        if hide_delta:
            card += f"\n   за период ниже на {hits}%"
        elif kind == "demand":
            card += f"\n   выбирали {hits} {plural(hits, ('раз', 'раза', 'раз'))}"
        blocks.append(card)
    return f"Подборка «{name}»: {SELECTION_HINTS.get(name, '')}\n\n" + "\n\n".join(blocks)


# 10. Список доступных подборок, когда пользователь не выбрал конкретную
def render_selection_index(counts: Sequence[Sequence], days: int = DEFAULT_WINDOW_DAYS) -> str:
    lines = [f"Подборки считаю из накопленных цен (окно {days} дн.), они наполняются сами:"]
    sizes = {str(row[0]): int(row[1]) for row in counts} if counts else {}
    for index, (name, _, hint) in enumerate(SELECTIONS, start=1):
        count = sizes.get(name, 0)
        state = f"{count} шт." if count else "пока пусто"
        lines.append(f"{index}. {name} — {hint} ({state})")
    lines.append("")
    lines.append("Скажи «подборка минимумка» или нажми кнопку.")
    return "\n".join(lines)


# 11. Меню: что бот делает сам, без описания внутреннего устройства
def help_text() -> str:
    return "\n".join([
        "Я слежу за ценами и пишу, когда становится дешевле.",
        "",
        "· Ссылка на товар Озона или Магнита — начинаю следить",
        "· «до 850 руб» вместе со ссылкой — напишу именно при этой цене",
        "· «без цели» — цель снять",
        "· Снимок ценника — прочитаю артикул и цену",
        "· Каталог — что уже накоплено, разложено по категориям",
        "· Подборки — где сейчас дешевле обычного",
        "· Мои подписки — за чем следишь и что с ценой",
        "",
        "Настраивать ничего не нужно: товар проверяется сам, и чем чаще ходит цена, тем чаще смотрю.",
    ])
