-- Схема PostgreSQL проекта RetailVisionOCR.
-- Файл идемпотентен: migrate.py выполняет его целиком, повторный запуск безопасен.
-- Порядок важен: сначала таблицы, затем ALTER для старых баз, и только потом индексы,
-- иначе индекс по новой колонке падает на базе, развернутой до появления этой колонки.

CREATE TABLE IF NOT EXISTS products (
    product_code    VARCHAR NOT NULL PRIMARY KEY,
    marketplace     VARCHAR NOT NULL,
    sku_id          BIGINT  NOT NULL,
    url             TEXT    NOT NULL,
    title           TEXT    NOT NULL,
    create_at       TIMESTAMP DEFAULT now(),
    last_checked_at TIMESTAMP,
    next_check_at   TIMESTAMP,
    volatility      NUMERIC NOT NULL DEFAULT 0,
    fail_count      INTEGER NOT NULL DEFAULT 0,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    category        VARCHAR
);

CREATE TABLE IF NOT EXISTS user_subscriptions (
    subscriptions_id SERIAL PRIMARY KEY,
    vk_id            BIGINT NOT NULL,
    product_code     VARCHAR REFERENCES products (product_code) ON DELETE CASCADE,
    subscribed_at    TIMESTAMP DEFAULT now(),
    target_price     NUMERIC,
    last_alert_at    TIMESTAMP,
    CONSTRAINT unique_vk_product UNIQUE (vk_id, product_code)
);

CREATE TABLE IF NOT EXISTS price_history (
    history_id   SERIAL PRIMARY KEY,
    product_code VARCHAR REFERENCES products (product_code) ON DELETE CASCADE,
    price        NUMERIC NOT NULL,
    check_date   TIMESTAMP DEFAULT now()
);

-- Очередь уведомлений: событие рождается в момент, когда цена увиден, а уходит,
-- когда VK доступен. Сбой сети не должен означать потерю уведомления.
CREATE TABLE IF NOT EXISTS alert_queue (
    alert_id     SERIAL PRIMARY KEY,
    vk_id        BIGINT NOT NULL,
    product_code VARCHAR NOT NULL REFERENCES products (product_code) ON DELETE CASCADE,
    reason       VARCHAR NOT NULL,
    old_price    NUMERIC,
    new_price    NUMERIC NOT NULL,
    status       VARCHAR NOT NULL DEFAULT 'pending',
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT,
    created_at   TIMESTAMP DEFAULT now(),
    sent_at      TIMESTAMP
);

-- Состояние последнего прогона, чтобы по команде ### видеть, жива ли автоматика
CREATE TABLE IF NOT EXISTS bot_heartbeat (
    runner      VARCHAR PRIMARY KEY,
    last_run_at TIMESTAMP NOT NULL DEFAULT now(),
    note        TEXT
);

-- Накопленный спрос: какой товар пользователь выбрал после какого запроса.
-- По этим счётчикам поиск поднимает нужные товары без переобучения модели.
CREATE TABLE IF NOT EXISTS query_alias (
    query_norm   VARCHAR NOT NULL,
    product_code VARCHAR NOT NULL REFERENCES products (product_code) ON DELETE CASCADE,
    hits         INTEGER NOT NULL DEFAULT 1,
    updated_at   TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (query_norm, product_code)
);

-- Агрегат по маркетплейсу: фактические времена отдачи страницы и полоса ошибок.
-- Из него берётся таймаут ожидания и аварийное отключение ветки парсера.
CREATE TABLE IF NOT EXISTS parser_stats (
    marketplace  VARCHAR PRIMARY KEY,
    samples      INTEGER NOT NULL DEFAULT 0,
    avg_ms       INTEGER NOT NULL DEFAULT 0,
    slow_ms      INTEGER NOT NULL DEFAULT 0,
    fail_streak  INTEGER NOT NULL DEFAULT 0,
    updated_at   TIMESTAMP NOT NULL DEFAULT now()
);

-- Доводим базу, развернутую до введения автоматики: колонки добавляются, если их нет
ALTER TABLE products ADD COLUMN IF NOT EXISTS last_checked_at TIMESTAMP;
ALTER TABLE products ADD COLUMN IF NOT EXISTS next_check_at TIMESTAMP;
ALTER TABLE products ADD COLUMN IF NOT EXISTS volatility NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE products ADD COLUMN IF NOT EXISTS fail_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE products ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE user_subscriptions ADD COLUMN IF NOT EXISTS target_price NUMERIC;
ALTER TABLE user_subscriptions ADD COLUMN IF NOT EXISTS last_alert_at TIMESTAMP;
-- Категория витрины: проставляется ботом по названию (catalog.py), пустая — значит
-- классификатор ещё не распознал товар, и он показывается в «без категории»
ALTER TABLE products ADD COLUMN IF NOT EXISTS category VARCHAR;

-- Выборка последней цены и аналитики за период идёт по этому индексу
CREATE INDEX IF NOT EXISTS idx_price_history_product_date
    ON price_history (product_code, check_date DESC);

-- Очередь выбирается по статусу; дубль одного и того же уведомления не копим
CREATE INDEX IF NOT EXISTS idx_alert_queue_pending
    ON alert_queue (created_at) WHERE status = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_queue_open
    ON alert_queue (vk_id, product_code, reason) WHERE status = 'pending';

-- Крон обходит товары по давности проверки, а не в случайном порядке
CREATE INDEX IF NOT EXISTS idx_products_due
    ON products (is_active, last_checked_at NULLS FIRST);

-- Витрина отдаёт товары категории одним срезом
CREATE INDEX IF NOT EXISTS idx_products_category
    ON products (category, is_active);
