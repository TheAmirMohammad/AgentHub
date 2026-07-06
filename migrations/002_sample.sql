-- Synthetic sample database for the read-only SQL tool. Role agenthub_ro can read only this schema.
CREATE SCHEMA sample;
CREATE TABLE sample.customers (id int PRIMARY KEY, name text NOT NULL, country text NOT NULL);
CREATE TABLE sample.orders (
    id int PRIMARY KEY, customer_id int NOT NULL REFERENCES sample.customers(id),
    amount_cents int NOT NULL, status text NOT NULL, created_at date NOT NULL
);
INSERT INTO sample.customers
SELECT i, 'customer-' || i, (ARRAY['DE','FR','NL','ES','PL'])[1 + i % 5] FROM generate_series(1, 50) i;
INSERT INTO sample.orders
SELECT i, 1 + i % 50, 500 + (i * 37) % 9500, (ARRAY['paid','paid','paid','refunded','pending'])[1 + i % 5],
       DATE '2026-01-01' + (i % 300)
FROM generate_series(1, 1000) i;
GRANT USAGE ON SCHEMA sample TO agenthub_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA sample TO agenthub_ro;
