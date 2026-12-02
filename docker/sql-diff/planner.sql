-- Planner / index usage: does pgrust pick indexes where postgres does, and how fast.
-- 200k rows so index vs. seq scan matters; ANALYZE runs at each snapshot point.

CREATE TABLE orders (id bigint PRIMARY KEY, customer_id int NOT NULL, status text NOT NULL,
                     amount numeric(12,2) NOT NULL, created timestamptz NOT NULL, note text);
INSERT INTO orders
SELECT g, g % 5000, (ARRAY['new','paid','shipped','cancelled'])[1 + g % 4],
       (g % 1000) * 1.5, timestamptz '2025-01-01' + (g || ' minutes')::interval,
       CASE WHEN g % 100 = 0 THEN 'gift' END
FROM generate_series(1, 200000) g;
CREATE INDEX orders_customer_idx ON orders (customer_id);
CREATE INDEX orders_created_idx ON orders (created);
CREATE INDEX orders_note_partial ON orders (id) WHERE note IS NOT NULL;
CREATE TABLE customers (id int PRIMARY KEY, name text NOT NULL, country text NOT NULL);
INSERT INTO customers SELECT g, 'c' || g, (ARRAY['IT','DE','US','JP'])[1 + g % 4] FROM generate_series(0, 4999) g;

BEGIN;
ANALYZE orders;
ANALYZE customers;
COMMIT;

-- point lookups (expect Index Scan on both)
SELECT * FROM orders WHERE id = 123456;
SELECT count(*), sum(amount) FROM orders WHERE customer_id = 42;
-- range on an indexed column
SELECT count(*) FROM orders WHERE created >= '2025-02-01' AND created < '2025-02-02';
-- partial index
SELECT count(*) FROM orders WHERE note IS NOT NULL AND id < 5000;
-- full scan + aggregate (no useful index)
SELECT status, count(*), avg(amount)::numeric(12,2) FROM orders GROUP BY status ORDER BY status;
-- join + filter + sort + limit
SELECT c.country, count(*), sum(o.amount) FROM orders o JOIN customers c ON c.id = o.customer_id
WHERE o.created < '2025-01-10' GROUP BY c.country ORDER BY c.country;
SELECT o.id, o.amount FROM orders o WHERE o.customer_id IN (1, 2, 3) ORDER BY o.amount DESC, o.id LIMIT 10;
-- top-N via index order
SELECT id, created FROM orders ORDER BY created DESC LIMIT 5;

-- writes inside a transaction, then state check after COMMIT
BEGIN;
UPDATE orders SET status = 'paid' WHERE customer_id = 7 AND status = 'new';
DELETE FROM orders WHERE id % 1000 = 0;
INSERT INTO orders SELECT g, 1, 'new', 1, timestamptz '2026-01-01', NULL FROM generate_series(300001, 300100) g;
COMMIT;
SELECT count(*) FROM orders;
