-- Схема PostgreSQL проекта RetailVisionOCR.
-- Снята с живой базы (information_schema + pg_constraint), порядок колонок сохранён.

CREATE TABLE products (
    product_code VARCHAR NOT NULL PRIMARY KEY,
    marketplace  VARCHAR NOT NULL,
    sku_id       BIGINT  NOT NULL,
    url          TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    create_at    TIMESTAMP DEFAULT now()
);

CREATE TABLE user_subscriptions (
    subscriptions_id SERIAL PRIMARY KEY,
    vk_id            BIGINT NOT NULL,
    product_code     VARCHAR REFERENCES products (product_code) ON DELETE CASCADE,
    subscribed_at    TIMESTAMP DEFAULT now(),
    CONSTRAINT unique_vk_product UNIQUE (vk_id, product_code)
);

CREATE TABLE price_history (
    history_id   SERIAL PRIMARY KEY,
    product_code VARCHAR REFERENCES products (product_code) ON DELETE CASCADE,
    price        NUMERIC NOT NULL,
    check_date   TIMESTAMP DEFAULT now()
);

-- Выборка последней цены и аналитики за период идёт по этому индексу
CREATE INDEX IF NOT EXISTS idx_price_history_product_date
    ON price_history (product_code, check_date DESC);
