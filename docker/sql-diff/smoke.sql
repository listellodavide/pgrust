-- Smoke test for docker/sql-diff.sh: a broad, deterministic sample of SQL.
-- Every query that returns rows has an ORDER BY, so row order is defined.

CREATE TABLE emp (id int PRIMARY KEY, name text NOT NULL, dept text, salary numeric(10,2), hired date, tags text[], meta jsonb);
INSERT INTO emp VALUES
  (1, 'Ada',    'eng',   120000.50, '2020-01-15', '{rust,db}',  '{"level": 3, "remote": true}'),
  (2, 'Grace',  'eng',   135000.00, '2019-06-01', '{cobol}',    '{"level": 4}'),
  (3, 'Linus',  'ops',    99000.00, '2021-03-30', NULL,         '{"level": 2, "remote": false}'),
  (4, 'Barbara','eng',   NULL,      '2022-11-11', '{}',         NULL),
  (5, 'Ken',    NULL,     87000.25, '2023-02-28', '{c,unix}',   '{"level": 1}');

-- types and casts
SELECT 1::int2, 2::int8, 3.14::float8, 1e-10::float4, 10/3, 10.0/3, -7 % 3, 2^10, round(2.5), round(-2.5), trunc(-2.7);
SELECT 'abc'::bytea, '\x414243'::bytea::text, 'true'::bool, '  x '::char(5) || '|', length('héllo'), octet_length('héllo');
SELECT '2024-02-29'::date + 1, '2024-01-31'::date + interval '1 month', timestamptz '2024-03-10 02:30 America/New_York', interval '1 day 25 hours';
SELECT '{"a":[1,2,{"b":null}]}'::jsonb -> 'a' -> 2, '{"a":1}'::jsonb || '{"b":2}', jsonb_pretty('{"x":[1,2]}');
SELECT gen_random_uuid() IS NOT NULL, md5('pgrust'), sha256('pgrust'::bytea);

-- aggregates, grouping, windows
SELECT dept, count(*), sum(salary), avg(salary)::numeric(12,2), max(hired) FROM emp GROUP BY dept ORDER BY dept NULLS FIRST;
SELECT dept, count(*) FROM emp GROUP BY ROLLUP (dept) ORDER BY dept NULLS LAST;
SELECT name, salary, rank() OVER (ORDER BY salary DESC NULLS LAST), sum(salary) OVER (PARTITION BY dept ORDER BY id) FROM emp ORDER BY id;
SELECT string_agg(name, ',' ORDER BY name), array_agg(id ORDER BY id DESC), jsonb_agg(meta ORDER BY id) FILTER (WHERE meta IS NOT NULL) FROM emp;

-- joins, subqueries, CTEs
WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t WHERE n < 5) SELECT sum(n), array_agg(n) FROM t;
SELECT e.name, d.cnt FROM emp e LEFT JOIN LATERAL (SELECT count(*) cnt FROM emp x WHERE x.dept = e.dept) d ON true ORDER BY e.id;
SELECT name FROM emp WHERE salary > (SELECT avg(salary) FROM emp) ORDER BY name;
SELECT name FROM emp WHERE tags && '{rust,unix}' OR meta @> '{"remote": false}' ORDER BY name;

-- text and collation (DB is LOCALE 'C')
SELECT name FROM emp ORDER BY lower(name);
SELECT upper('straße'), initcap('hello wORLD'), regexp_replace('a1b22c333', '\d+', '#', 'g'), split_part('a,b,c', ',', 2), format('%s=%L', 'k', 'v''s');
SELECT 'Abc' < 'abc', 'a' < 'B';

-- DML, constraints, errors
UPDATE emp SET salary = salary * 1.1 WHERE dept = 'eng' RETURNING id, salary;
INSERT INTO emp (id, name) VALUES (1, 'dup');
INSERT INTO emp (id, name) VALUES (6, NULL);
SELECT 1/0;
SELECT 'x'::int;
SELECT * FROM no_such_table;
INSERT INTO emp (id, name) VALUES (6, 'Edsger') ON CONFLICT (id) DO UPDATE SET name = excluded.name RETURNING *;

-- transactions
BEGIN;
DELETE FROM emp WHERE id = 6;
SAVEPOINT s1;
DELETE FROM emp;
ROLLBACK TO s1;
SELECT count(*) FROM emp;
COMMIT;

-- views, functions, plpgsql
CREATE VIEW eng AS SELECT id, name FROM emp WHERE dept = 'eng';
SELECT * FROM eng ORDER BY id;
CREATE FUNCTION fib(n int) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE a bigint := 0; b bigint := 1; i int;
BEGIN FOR i IN 1..n LOOP SELECT b, a + b INTO a, b; END LOOP; RETURN a; END $$;
SELECT fib(10), fib(50);
SELECT * FROM generate_series(1, 3) g, LATERAL (SELECT fib(g)) f ORDER BY g;

-- catalog
SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_name = 'emp' ORDER BY ordinal_position;
\d emp
