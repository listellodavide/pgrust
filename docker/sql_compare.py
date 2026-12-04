#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["psycopg[binary]>=3.2"]
# ///
"""Differential SQL comparison: official PostgreSQL 18 vs pgrust.

Runs .sql files statement by statement, in lockstep, against both servers
(docker/compose.yaml: postgres18 and pgrust), and reports per statement:

  result    status, command tag, columns, rows (hashed; order-aware when the
            statement has ORDER BY), SQLSTATE + message on errors, notices
  state     after every transaction end (COMMIT/ROLLBACK/END) and at end of file:
            every user table's row count + content fingerprint, plus the schema
            (columns, types, NOT NULL, indexes, constraints). Fingerprints are
            computed server-side (md5 per row folded into bit_xor + sum), so no
            table data crosses the wire. Only when a fingerprint differs does it
            drill down: 256 md5 buckets per table, then fetches rows of the
            differing buckets only, and prints the rows each side has extra.
  plan      EXPLAIN (FORMAT JSON), and with --explain analyze (default)
            EXPLAIN (ANALYZE, BUFFERS) repeated --repeat times inside a
            savepoint/transaction that is rolled back, so writes are not applied
            twice. Compares plan shape, indexes used, costs, rows, buffers and
            median execution time. Plans may differ; pgrust should be same or
            better: "index-lost" (postgres uses an index pgrust does not) and
            "slower" are flagged.

On any divergence it prints both sides, the table state, and both containers'
server log lines for that time window (docker logs).

Output: a table on the terminal, and in --out (default docker/sql-diff/results):
  NAME.compare.json   everything, per statement and per snapshot
  NAME.compare.csv    one row per statement
  summary.json        totals for the run

Usage:
  docker compose -f docker/compose.yaml up -d --wait
  docker/sql_compare.py                       # docker/sql-diff/*.sql
  docker/sql_compare.py tests/ q.sql --explain plan --snapshot write

Connection defaults (override with --pg / --pgrust libpq conninfo strings):
  postgres  host=127.0.0.1 port=$POSTGRES18_PORT|5434 user=postgres password=postgres
  pgrust    host=127.0.0.1 port=$PGRUST_PORT|5433     user=postgres password=postgres

Exit status: 0 no divergence, 1 divergence (or, with --fail-on-worse, a slower
or index-lost statement), 2 usage or connection error.

Limits: psql meta-commands (\\d, \\set, ...) and COPY FROM STDIN / TO STDOUT are
skipped (listed as "skip"); psql :variables are not interpolated. A result set
is held in memory to hash it, so keep test queries to sane result sizes.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from psycopg import pq

HERE = Path(__file__).resolve().parent
TX_END_OK = {pq.TransactionStatus.IDLE}
TX_OPEN = {pq.TransactionStatus.INTRANS, pq.TransactionStatus.INERROR}
EXPLAINABLE = {"SELECT", "WITH", "VALUES", "TABLE", "INSERT", "UPDATE", "DELETE", "MERGE"}
READ_ONLY = {"SELECT", "WITH", "VALUES", "TABLE", "SHOW", "EXPLAIN"}
SESSION_OPTS = "-c lc_messages=C -c intervalstyle=postgres_verbose -c TimeZone=America/Los_Angeles -c DateStyle=Postgres,MDY"


# ----------------------------------------------------------------------------- SQL splitting

@dataclass
class Stmt:
    idx: int
    line: int
    sql: str
    kind: str          # first keyword, upper case; "META" for psql meta-commands
    skip: str | None = None


_DOLLAR = re.compile(r"\$([A-Za-z_\x80-￿][A-Za-z0-9_\x80-￿]*)?\$")
_IDENT = re.compile(r"[A-Za-z0-9_$\x80-￿]")


def strip_comments(sql: str) -> str:
    out, i, n = [], 0, len(sql)
    while i < n:
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif sql.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            out.append(sql[i])
            i += 1
    return "".join(out)


def split_sql(text: str) -> list[Stmt]:
    """Split a SQL script on top-level semicolons, honouring quotes, E'' strings,
    quoted identifiers, dollar quoting, nested block comments and psql meta lines."""
    stmts: list[Stmt] = []
    i, n, start = 0, len(text), 0

    def lineno(pos: int) -> int:
        return text.count("\n", 0, pos) + 1

    def emit(end: int) -> None:
        raw = text[start:end]
        body = strip_comments(raw).strip()
        if not body:
            return
        off = start + (len(raw) - len(raw.lstrip()))
        m = re.match(r"\s*\(*\s*([A-Za-z]+)", body)
        kind = m.group(1).upper() if m else "?"
        st = Stmt(len(stmts) + 1, lineno(off), raw.strip(), kind)
        if kind == "COPY" and re.search(r"\b(from\s+stdin|to\s+stdout)\b", body, re.I):
            st.skip = "COPY STDIN/STDOUT not supported"
        stmts.append(st)

    while i < n:
        c = text[i]
        if c == "\\" and not strip_comments(text[start:i]).strip():
            j = text.find("\n", i)
            j = n if j < 0 else j
            stmts.append(Stmt(len(stmts) + 1, lineno(i), text[i:j].strip(), "META", "psql meta-command"))
            i = start = j
            continue
        if text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            continue
        if c == "'":
            escapes = i > 0 and text[i - 1] in "eE" and (i < 2 or not _IDENT.match(text[i - 2]))
            i += 1
            while i < n:
                if escapes and text[i] == "\\":
                    i += 2
                    continue
                if text[i] == "'":
                    if text.startswith("''", i):
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if c == '"':
            i += 1
            while i < n:
                if text[i] == '"':
                    if text.startswith('""', i):
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if c == "$" and (i == 0 or not _IDENT.match(text[i - 1])):
            m = _DOLLAR.match(text, i)
            if m:
                close = text.find(m.group(0), m.end())
                i = n if close < 0 else close + len(m.group(0))
                continue
        if c == ";":
            emit(i)
            start = i + 1
        i += 1
    emit(n)
    for k, s in enumerate(stmts, 1):
        s.idx = k
    return stmts


# ----------------------------------------------------------------------------- server side

@dataclass
class Result:
    status: str
    tag: str | None = None
    sqlstate: str | None = None
    error: str | None = None
    detail: str | None = None
    columns: list[list[Any]] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    ms: float = 0.0
    tx_before: str = ""
    tx_after: str = ""


class Server:
    def __init__(self, name: str, conninfo: str, container: str | None):
        self.name, self.conninfo, self.container = name, conninfo, container
        self.conn: pq.PGconn | None = None
        self._notices: list[str] = []

    def _connect(self, dbname: str) -> pq.PGconn:
        ci = f"{self.conninfo} dbname={dbname} options='{SESSION_OPTS} -c client_min_messages=warning' application_name=sql_compare" \
            if dbname == "postgres" else f"{self.conninfo} dbname={dbname} options='{SESSION_OPTS}' application_name=sql_compare"
        c = pq.PGconn.connect(ci.encode())
        if c.status != pq.ConnStatus.OK:
            raise SystemExit(f"sql_compare: cannot connect to {self.name}: {c.error_message.decode(errors='replace').strip()}")
        return c

    def admin(self, sql: str) -> None:
        c = self._connect("postgres")
        try:
            r = c.exec_(sql.encode())
            if pq.ExecStatus(r.status) not in (pq.ExecStatus.COMMAND_OK, pq.ExecStatus.TUPLES_OK):
                raise SystemExit(f"sql_compare: {self.name}: {r.error_message.decode(errors='replace').strip()}")
        finally:
            c.finish()

    def open(self, dbname: str) -> None:
        self.conn = self._connect(dbname)
        self.conn.notice_handler = self._on_notice

    def close(self) -> None:
        if self.conn:
            self.conn.finish()
            self.conn = None

    def _on_notice(self, res: pq.PGresult) -> None:
        sev = (res.error_field(pq.DiagnosticField.SEVERITY_NONLOCALIZED) or b"").decode()
        msg = (res.error_field(pq.DiagnosticField.MESSAGE_PRIMARY) or b"").decode(errors="replace")
        self._notices.append(f"{sev}: {msg}")

    @property
    def alive(self) -> bool:
        return self.conn is not None and self.conn.status == pq.ConnStatus.OK

    @property
    def tx(self) -> pq.TransactionStatus:
        return pq.TransactionStatus(self.conn.transaction_status) if self.conn else pq.TransactionStatus.UNKNOWN

    def run(self, sql: str) -> Result:
        self._notices = []
        before = self.tx.name
        t0 = time.perf_counter()
        res = self.conn.exec_(sql.encode())
        ms = (time.perf_counter() - t0) * 1000
        status = pq.ExecStatus(res.status)
        out = Result(status=status.name, ms=round(ms, 3), tx_before=before)
        if status in (pq.ExecStatus.COPY_IN, pq.ExecStatus.COPY_OUT, pq.ExecStatus.COPY_BOTH):
            # Never reached for splitter-filtered COPY; drain defensively.
            if status == pq.ExecStatus.COPY_IN:
                self.conn.put_copy_end(b"sql_compare does not feed COPY FROM STDIN")
            while self.conn.get_result() is not None:
                pass
        if status in (pq.ExecStatus.FATAL_ERROR, pq.ExecStatus.NONFATAL_ERROR, pq.ExecStatus.BAD_RESPONSE):
            f = res.error_field
            out.sqlstate = (f(pq.DiagnosticField.SQLSTATE) or b"").decode() or None
            out.error = (f(pq.DiagnosticField.MESSAGE_PRIMARY) or res.error_message or self.conn.error_message).decode(errors="replace").strip()
            d = f(pq.DiagnosticField.MESSAGE_DETAIL)
            out.detail = d.decode(errors="replace") if d else None
        else:
            out.tag = res.command_status.decode() if res.command_status else None
            out.columns = [[res.fname(j).decode(), res.ftype(j)] for j in range(res.nfields)]
            nf = res.nfields
            out.rows = [
                tuple(None if (v := res.get_value(i, j)) is None else v.decode(errors="replace") for j in range(nf))
                for i in range(res.ntuples)
            ]
        out.notices = list(self._notices)
        out.tx_after = self.tx.name
        return out

    def query(self, sql: str) -> list[tuple]:
        r = self.run(sql)
        if r.error:
            raise RuntimeError(f"{self.name}: {r.error}")
        return r.rows

    def logs(self, since: dt.datetime, until: dt.datetime, tail: int) -> list[str]:
        if not self.container or not shutil.which("docker"):
            return []
        fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
        cmd = ["docker", "logs", "--timestamps", "--since", (since - dt.timedelta(seconds=2)).strftime(fmt),
               "--until", (until + dt.timedelta(seconds=2)).strftime(fmt), self.container]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            return [f"(docker logs failed: {e})"]
        lines = (p.stdout + p.stderr).splitlines()
        return lines[-tail:]


# ----------------------------------------------------------------------------- comparing results

def row_digest(row: tuple) -> str:
    h = hashlib.sha256()
    for v in row:
        h.update(b"\x00N" if v is None else b"\x01" + v.encode())
        h.update(b"\x1f")
    return h.hexdigest()


def has_top_order_by(sql: str) -> bool:
    return re.search(r"\border\s+by\b", strip_comments(sql), re.I) is not None


def compare_results(stmt: Stmt, a: Result, b: Result, max_rows: int) -> tuple[list[str], dict]:
    """Return (mismatch kinds, details)."""
    kinds: list[str] = []
    info: dict[str, Any] = {}
    if a.status != b.status:
        kinds.append("status")
    if (a.sqlstate, a.error) != (b.sqlstate, b.error):
        kinds.append("error" if a.sqlstate != b.sqlstate else "error-message")
    if a.detail != b.detail and (a.error or b.error):
        kinds.append("error-detail")
    if a.tag != b.tag:
        kinds.append("tag")
    cols_a = [[n, t if t < 16384 else "user"] for n, t in a.columns]
    cols_b = [[n, t if t < 16384 else "user"] for n, t in b.columns]
    if cols_a != cols_b:
        kinds.append("columns")
    if a.notices != b.notices:
        kinds.append("notices")
    da, db = [row_digest(r) for r in a.rows], [row_digest(r) for r in b.rows]
    info["rows_hash_postgres"] = hashlib.sha256("".join(sorted(da)).encode()).hexdigest()[:16]
    info["rows_hash_pgrust"] = hashlib.sha256("".join(sorted(db)).encode()).hexdigest()[:16]
    if da != db:
        if Counter(da) == Counter(db):
            if has_top_order_by(stmt.sql):
                kinds.append("row-order")
            else:
                info["note"] = "same rows, different order (no ORDER BY: allowed)"
        else:
            kinds.append("rows")
            ca, cb = Counter(da), Counter(db)
            by_digest = {d: r for d, r in zip(da, a.rows)} | {d: r for d, r in zip(db, b.rows)}
            only_a = list((ca - cb).elements())[:max_rows]
            only_b = list((cb - ca).elements())[:max_rows]
            info["rows_only_in_postgres"] = [list(by_digest[d]) for d in only_a]
            info["rows_only_in_pgrust"] = [list(by_digest[d]) for d in only_b]
    return kinds, info


def result_json(r: Result, sample: int) -> dict:
    d = {"status": r.status, "tag": r.tag, "ms": r.ms, "rows": len(r.rows), "tx": f"{r.tx_before}->{r.tx_after}"}
    if r.error:
        d |= {"sqlstate": r.sqlstate, "error": r.error, "detail": r.detail}
    if r.columns:
        d["columns"] = r.columns
        d["sample"] = [list(x) for x in r.rows[:sample]]
    if r.notices:
        d["notices"] = r.notices
    return d


# ----------------------------------------------------------------------------- EXPLAIN

def walk(node: dict, depth: int = 0):
    yield depth, node
    for ch in node.get("Plans", []):
        yield from walk(ch, depth + 1)


def plan_summary(plan_json: list) -> dict:
    top = plan_json[0]
    root = top["Plan"]
    shape, indexes, seqscans, nodes = [], set(), set(), Counter()
    for depth, nd in walk(root):
        nt = nd.get("Node Type", "?")
        nodes[nt] += 1
        label = nt
        if nd.get("Index Name"):
            indexes.add(nd["Index Name"])
            label += f"[{nd['Index Name']}]"
        elif nd.get("Relation Name"):
            label += f"[{nd['Relation Name']}]"
        if nt == "Seq Scan" and nd.get("Relation Name"):
            seqscans.add(nd["Relation Name"])
        shape.append("  " * depth + label)
    s = {
        "shape": shape,
        "indexes": sorted(indexes),
        "seq_scans": sorted(seqscans),
        "nodes": dict(nodes),
        "total_cost": root.get("Total Cost"),
        "plan_rows": root.get("Plan Rows"),
    }
    for k_out, k_in in (("actual_rows", "Actual Rows"), ("shared_hit", "Shared Hit Blocks"), ("shared_read", "Shared Read Blocks")):
        if k_in in root:
            s[k_out] = root[k_in]
    for k_out, k_in in (("planning_ms", "Planning Time"), ("execution_ms", "Execution Time")):
        if k_in in top:
            s[k_out] = top[k_in]
    return s


def explain(srv: Server, sql: str, analyze: bool, repeat: int) -> dict:
    """EXPLAIN without side effects: inside a savepoint (open transaction) or a
    throw-away transaction, rolled back after each run."""
    in_tx = srv.tx == pq.TransactionStatus.INTRANS
    pre, post = ("SAVEPOINT sql_compare_explain", "ROLLBACK TO SAVEPOINT sql_compare_explain; RELEASE SAVEPOINT sql_compare_explain") \
        if in_tx else ("BEGIN", "ROLLBACK")
    opts = "ANALYZE, BUFFERS, FORMAT JSON" if analyze else "FORMAT JSON"
    runs: list[dict] = []
    raw = None
    for _ in range(repeat if analyze else 1):
        srv.run(pre)
        r = srv.run(f"EXPLAIN ({opts})\n{sql}")
        for part in post.split("; "):
            srv.run(part)
        if r.error:
            return {"error": f"{r.sqlstate}: {r.error}"}
        raw = json.loads(r.rows[0][0])
        runs.append(plan_summary(raw))
    s = runs[-1]
    if analyze:
        s["execution_ms"] = round(statistics.median(x.get("execution_ms", 0.0) for x in runs), 3)
        s["planning_ms"] = round(statistics.median(x.get("planning_ms", 0.0) for x in runs), 3)
        s["execution_ms_runs"] = [x.get("execution_ms") for x in runs]
    s["raw"] = raw
    return s


def compare_plans(a: dict, b: dict, args) -> dict:
    if "error" in a and a.get("error") == b.get("error"):
        return {"plan": "n/a", "verdict": "n/a", "error": a["error"]}  # statement fails on both
    if "error" in a or "error" in b:
        return {"plan": "explain-error", "verdict": "explain-error", "postgres": a.get("error"), "pgrust": b.get("error")}
    out: dict[str, Any] = {"same_shape": a["shape"] == b["shape"]}
    lost = sorted(set(a["indexes"]) - set(b["indexes"]))
    gained = sorted(set(b["indexes"]) - set(a["indexes"]))
    if lost:
        out["index_lost"] = lost
    if gained:
        out["index_gained"] = gained
    plan = "same" if out["same_shape"] else ("index-lost" if lost else ("index-gained" if gained else "differs"))
    out["plan"] = plan
    ta, tb = a.get("execution_ms"), b.get("execution_ms")
    perf = None
    if ta is not None and tb is not None:
        if abs(tb - ta) < args.noise_ms:
            perf = "same"
        elif ta > 0 and tb / ta <= 1 - args.tolerance:
            perf = "faster"
        elif ta == 0 or tb / ta >= 1 + args.tolerance:
            perf = "slower"
        else:
            perf = "same"
        out["ratio"] = round(tb / ta, 2) if ta else None
    out["perf"] = perf
    out["verdict"] = "worse" if plan == "index-lost" or perf == "slower" else ("better" if perf == "faster" or plan == "index-gained" else "ok")
    return out


# ----------------------------------------------------------------------------- table state

TABLES_SQL = """
SELECT c.oid::regclass::text
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'm')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp%' AND n.nspname NOT LIKE 'pg_toast_temp%'
ORDER BY 1
"""

SCHEMA_SQL = """
SELECT 'column' AS what, a.attrelid::regclass::text AS rel,
       a.attnum::text || ' ' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
       || CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END
       || coalesce(' DEFAULT ' || pg_get_expr(d.adbin, d.adrelid), '') AS def
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'm', 'p', 'v')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') AND n.nspname NOT LIKE 'pg_temp%'
UNION ALL
SELECT 'index', schemaname || '.' || tablename, indexdef FROM pg_indexes
WHERE schemaname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
UNION ALL
SELECT 'constraint', conrelid::regclass::text, conname || ' ' || pg_get_constraintdef(oid) FROM pg_constraint
WHERE conrelid <> 0 AND connamespace NOT IN (SELECT oid FROM pg_namespace WHERE nspname IN ('pg_catalog', 'information_schema'))
ORDER BY 1, 2, 3
"""


def fingerprint_sql(rel: str) -> str:
    # md5 of each row's text form, folded order-independently: count, xor of the
    # first 64 bits and a numeric sum of the next 60. Constant memory, scan only.
    return f"""
SELECT count(*)::text,
       coalesce(bit_xor(('x' || substr(m, 1, 16))::bit(64)::bigint), 0)::text,
       coalesce(sum(('x' || substr(m, 17, 15))::bit(60)::bigint::numeric), 0)::text
FROM (SELECT md5(t::text) AS m FROM ONLY {rel} t) s"""


def bucket_sql(rel: str) -> str:
    return f"""
SELECT substr(m, 1, 2), count(*)::text, md5(string_agg(m, '' ORDER BY m))
FROM (SELECT md5(t::text) AS m FROM ONLY {rel} t) s GROUP BY 1 ORDER BY 1"""


def rows_in_buckets_sql(rel: str, buckets: list[str]) -> str:
    arr = ",".join(f"'{b}'" for b in buckets if re.fullmatch(r"[0-9a-f]{2}", b))
    return f"SELECT r FROM (SELECT md5(t::text) AS m, t::text AS r FROM ONLY {rel} t) s WHERE substr(m, 1, 2) = ANY (ARRAY[{arr}]::text[]) ORDER BY r"


def snapshot(pg: Server, pr: Server, max_rows: int) -> dict:
    out: dict[str, Any] = {"tables": {}, "identical": True}
    try:
        ta = [r[0] for r in pg.query(TABLES_SQL)]
        tb = [r[0] for r in pr.query(TABLES_SQL)]
        sa, sb = pg.query(SCHEMA_SQL), pr.query(SCHEMA_SQL)
    except RuntimeError as e:
        return {"identical": False, "error": str(e)}
    if sa != sb:
        out["identical"] = False
        ca, cb = Counter(sa), Counter(sb)
        out["schema_only_in_postgres"] = [list(x) for x in (ca - cb).elements()]
        out["schema_only_in_pgrust"] = [list(x) for x in (cb - ca).elements()]
    if ta != tb:
        out["identical"] = False
        out["tables_only_in_postgres"] = sorted(set(ta) - set(tb))
        out["tables_only_in_pgrust"] = sorted(set(tb) - set(ta))
    for rel in sorted(set(ta) & set(tb)):
        try:
            fa, fb = pg.query(fingerprint_sql(rel))[0], pr.query(fingerprint_sql(rel))[0]
        except RuntimeError as e:
            out["tables"][rel] = {"error": str(e)}
            out["identical"] = False
            continue
        t = {"rows_postgres": int(fa[0]), "rows_pgrust": int(fb[0]), "identical": fa == fb,
             "fingerprint": f"{int(fa[1]) & (2**64 - 1):016x}"}
        if fa != fb:
            out["identical"] = False
            t["fingerprint_pgrust"] = f"{int(fb[1]) & (2**64 - 1):016x}"
            ba = {r[0]: r for r in pg.query(bucket_sql(rel))}
            bb = {r[0]: r for r in pr.query(bucket_sql(rel))}
            bad = sorted(k for k in set(ba) | set(bb) if ba.get(k) != bb.get(k))
            t["differing_buckets"] = len(bad)
            ra = Counter(r[0] for r in pg.query(rows_in_buckets_sql(rel, bad[:16])))
            rb = Counter(r[0] for r in pr.query(rows_in_buckets_sql(rel, bad[:16])))
            t["rows_only_in_postgres"] = list((ra - rb).elements())[:max_rows]
            t["rows_only_in_pgrust"] = list((rb - ra).elements())[:max_rows]
        out["tables"][rel] = t
    return out


# ----------------------------------------------------------------------------- reporting

class Out:
    def __init__(self, color: bool):
        self.c = color

    def col(self, s: str, code: str) -> str:
        return f"\x1b[{code}m{s}\x1b[0m" if self.c else s

    def red(self, s): return self.col(s, "31")
    def green(self, s): return self.col(s, "32")
    def yellow(self, s): return self.col(s, "33")
    def dim(self, s): return self.col(s, "2")


HEADER = f"{'#':>4} {'line':>5}  {'statement':<46} {'result':<14} {'rows pg/pr':>11} {'exec ms pg/pr':>17}  {'plan':<12} {'perf':<8}"


def one_line(sql: str, width: int) -> str:
    s = re.sub(r"\s+", " ", strip_comments(sql)).strip()
    return s if len(s) <= width else s[: width - 1] + "…"


def fmt_ms(a, b) -> str:
    if a is None or b is None:
        return ""
    return f"{a:.2f}/{b:.2f}"


def print_divergence(o: Out, title: str, payload: dict, logs: dict[str, list[str]]) -> None:
    print(o.red(f"     ┌─ {title}"))
    for line in json.dumps(payload, indent=2, ensure_ascii=False, default=str).splitlines():
        print(o.red("     │ ") + line)
    for name, lines in logs.items():
        print(o.red(f"     │ --- {name} server log (this window) ---"))
        for ln in lines or ["(no log lines)"]:
            print(o.red("     │ ") + o.dim(ln))
    print(o.red("     └─"))


def print_snapshot(o: Out, where: str, snap: dict) -> None:
    if snap.get("identical"):
        n = len(snap["tables"])
        rows = sum(t["rows_postgres"] for t in snap["tables"].values())
        print(o.dim(f"{'':>11}  state after {where}: {n} tables, {rows} rows, schema + data identical"))
    else:
        print(o.red(f"{'':>11}  state after {where}: DIVERGED"))
        for rel, t in snap.get("tables", {}).items():
            if not t.get("identical", False):
                print(o.red(f"{'':>13}{rel}: rows postgres={t.get('rows_postgres')} pgrust={t.get('rows_pgrust')}"))


# ----------------------------------------------------------------------------- main loop

def run_file(path: Path, pg: Server, pr: Server, args, o: Out) -> dict:
    name = path.stem
    db = "sqlcmp_" + re.sub(r"[^a-z0-9_]", "_", name.lower())
    for s in (pg, pr):
        s.admin(f"DROP DATABASE IF EXISTS {db}")
        s.admin(f"CREATE DATABASE {db} TEMPLATE template0 ENCODING 'UTF8' LOCALE 'C'")
        s.open(db)

    stmts = split_sql(path.read_text())
    report: dict[str, Any] = {"file": str(path), "database": db, "statements": [], "snapshots": []}
    print(o.col(f"\n== {path}  ({len(stmts)} statements)", "1"))
    print(HEADER)
    print("-" * len(HEADER))

    def take_snapshot(after: Stmt | None, where: str) -> None:
        if args.analyze and pg.tx == pq.TransactionStatus.IDLE and pr.tx == pq.TransactionStatus.IDLE:
            pg.run("ANALYZE")
            pr.run("ANALYZE")
        t0 = dt.datetime.now(dt.timezone.utc)
        snap = snapshot(pg, pr, args.max_diff_rows)
        snap["after"] = where
        snap["after_statement"] = after.idx if after else None
        report["snapshots"].append(snap)
        print_snapshot(o, where, snap)
        if not snap["identical"]:
            logs = {s.name: s.logs(t0 - dt.timedelta(seconds=args.log_window), dt.datetime.now(dt.timezone.utc), args.log_lines) for s in (pg, pr)}
            snap["logs"] = logs
            print_divergence(o, f"table state diverged after {where}", {k: v for k, v in snap.items() if k != "logs"}, logs)

    for st in stmts:
        rec: dict[str, Any] = {"n": st.idx, "line": st.line, "kind": st.kind, "sql": st.sql}
        if st.skip:
            rec["result"] = "skip"
            rec["reason"] = st.skip
            report["statements"].append(rec)
            print(o.dim(f"{st.idx:>4} {st.line:>5}  {one_line(st.sql, 46):<46} {'skip':<14} {st.skip}"))
            continue
        if not (pg.alive and pr.alive):
            rec["result"] = "not-run"
            report["statements"].append(rec)
            continue

        plan_cmp = None
        if args.explain != "off" and st.kind in EXPLAINABLE \
                and pg.tx != pq.TransactionStatus.INERROR and pr.tx != pq.TransactionStatus.INERROR:
            analyze = args.explain == "analyze"
            ea, eb = explain(pg, st.sql, analyze, args.repeat), explain(pr, st.sql, analyze, args.repeat)
            plan_cmp = compare_plans(ea, eb, args)
            rec["plan"] = {"postgres": {k: v for k, v in ea.items() if k != "raw"},
                           "pgrust": {k: v for k, v in eb.items() if k != "raw"}, "compare": plan_cmp}
            if args.full_plans or plan_cmp.get("plan") not in ("same", None):
                rec["plan"]["postgres_raw"], rec["plan"]["pgrust_raw"] = ea.get("raw"), eb.get("raw")

        t0 = dt.datetime.now(dt.timezone.utc)
        was_open = pg.tx in TX_OPEN or pr.tx in TX_OPEN
        ra = pg.run(st.sql)
        rb = pr.run(st.sql) if pr.alive else Result(status="CONNECTION_LOST")
        if not pr.alive:
            rb.status, rb.error = "CONNECTION_LOST", pr.conn.error_message.decode(errors="replace").strip() if pr.conn else "lost"
        kinds, info = compare_results(st, ra, rb, args.max_diff_rows)
        if ra.error and not kinds:
            label = "same-error"
        elif not kinds:
            label = "same"
        else:
            label = "DIFF:" + ",".join(kinds)
        rec |= {"result": label, "mismatch": kinds, "postgres": result_json(ra, args.sample),
                "pgrust": result_json(rb, args.sample), **info}

        rows = f"{len(ra.rows)}/{len(rb.rows)}" if ra.columns or rb.columns else ""
        if plan_cmp and "execution_ms" in rec["plan"]["postgres"]:
            ms = fmt_ms(rec["plan"]["postgres"].get("execution_ms"), rec["plan"]["pgrust"].get("execution_ms"))
        else:
            ms = fmt_ms(ra.ms, rb.ms)
        plan_s = (plan_cmp or {}).get("plan") or (plan_cmp or {}).get("verdict") or ""
        perf_s = (plan_cmp or {}).get("perf") or ""
        res_s = o.green(f"{label:<14}") if label.startswith("same") else o.red(f"{label:<14}")
        plan_c = o.yellow(f"{plan_s:<12}") if plan_s in ("index-lost", "differs", "explain-error") else f"{plan_s:<12}"
        perf_c = o.yellow(f"{perf_s:<8}") if perf_s == "slower" else (o.green(f"{perf_s:<8}") if perf_s == "faster" else f"{perf_s:<8}")
        print(f"{st.idx:>4} {st.line:>5}  {one_line(st.sql, 46):<46} {res_s} {rows:>11} {ms:>17}  {plan_c} {perf_c}")

        if kinds:
            logs = {s.name: s.logs(t0, dt.datetime.now(dt.timezone.utc), args.log_lines) for s in (pg, pr)}
            rec["logs"] = logs
            payload = {"sql": st.sql, "postgres": rec["postgres"], "pgrust": rec["pgrust"]}
            payload |= {k: v for k, v in info.items() if k.startswith("rows_only")}
            print_divergence(o, f"statement {st.idx} (line {st.line}) diverged: {', '.join(kinds)}", payload, logs)
        if plan_cmp and plan_cmp.get("plan") in ("index-lost", "differs") and args.verbose_plans:
            print(o.yellow("     plan postgres:"))
            for ln in rec["plan"]["postgres"].get("shape", []):
                print(o.yellow("       " + ln))
            print(o.yellow("     plan pgrust:"))
            for ln in rec["plan"]["pgrust"].get("shape", []):
                print(o.yellow("       " + ln))
        report["statements"].append(rec)

        if not pr.alive or not pg.alive:
            print(o.red(f"     connection lost ({'pgrust' if not pr.alive else 'postgres'}); stopping this file"))
            report["aborted"] = "connection lost"
            break

        now_idle = pg.tx == pq.TransactionStatus.IDLE and pr.tx == pq.TransactionStatus.IDLE
        tx_ended = was_open and now_idle
        is_write = st.kind not in READ_ONLY
        if args.snapshot == "each" or tx_ended or (args.snapshot == "write" and now_idle and is_write and not was_open):
            take_snapshot(st, f"#{st.idx} {st.kind} (line {st.line})")

    if pg.alive and pr.alive:
        if pg.tx != pq.TransactionStatus.IDLE or pr.tx != pq.TransactionStatus.IDLE:
            pg.run("ROLLBACK")
            pr.run("ROLLBACK")
        take_snapshot(None, "end of file")

    for s in (pg, pr):
        s.close()
        if not args.keep_db:
            try:
                s.admin(f"DROP DATABASE IF EXISTS {db}")
            except SystemExit:
                pass

    st_recs = [r for r in report["statements"] if r.get("result") not in ("skip", "not-run")]
    plans = [r["plan"]["compare"] for r in st_recs if "plan" in r]
    report["summary"] = {
        "statements": len(report["statements"]),
        "run": len(st_recs),
        "same": sum(1 for r in st_recs if r["result"] == "same"),
        "same_error": sum(1 for r in st_recs if r["result"] == "same-error"),
        "diverged": sum(1 for r in st_recs if r["result"].startswith("DIFF")),
        "skipped": sum(1 for r in report["statements"] if r.get("result") == "skip"),
        "snapshots": len(report["snapshots"]),
        "snapshots_diverged": sum(1 for s in report["snapshots"] if not s.get("identical")),
        "plans_compared": len(plans),
        "plans_same_shape": sum(1 for p in plans if p.get("plan") == "same"),
        "index_lost": sum(1 for p in plans if p.get("plan") == "index-lost"),
        "faster": sum(1 for p in plans if p.get("perf") == "faster"),
        "slower": sum(1 for p in plans if p.get("perf") == "slower"),
        "aborted": report.get("aborted"),
    }
    return report


def write_outputs(report: dict, out_dir: Path) -> None:
    name = Path(report["file"]).stem
    (out_dir / f"{name}.compare.json").write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    with open(out_dir / f"{name}.compare.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["n", "line", "kind", "result", "rows_postgres", "rows_pgrust", "ms_postgres", "ms_pgrust",
                    "exec_ms_postgres", "exec_ms_pgrust", "plan", "perf", "ratio", "index_lost", "sql"])
        for r in report["statements"]:
            p = r.get("plan", {})
            c = p.get("compare", {})
            w.writerow([r["n"], r["line"], r["kind"], r.get("result"),
                        r.get("postgres", {}).get("rows"), r.get("pgrust", {}).get("rows"),
                        r.get("postgres", {}).get("ms"), r.get("pgrust", {}).get("ms"),
                        p.get("postgres", {}).get("execution_ms"), p.get("pgrust", {}).get("execution_ms"),
                        c.get("plan"), c.get("perf"), c.get("ratio"), " ".join(c.get("index_lost", [])),
                        one_line(r["sql"], 200)])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 1)[1])
    ap.add_argument("inputs", nargs="*", type=Path, help=".sql files or directories (default docker/sql-diff/)")
    ap.add_argument("--pg", default=f"host=127.0.0.1 port={os.environ.get('POSTGRES18_PORT', '5434')} user=postgres password=postgres")
    ap.add_argument("--pgrust", default=f"host=127.0.0.1 port={os.environ.get('PGRUST_PORT', '5433')} user=postgres password=postgres")
    ap.add_argument("--pg-container", default="postgres18", help="for server logs on divergence; '' disables")
    ap.add_argument("--pgrust-container", default="pgrust")
    ap.add_argument("-o", "--out", type=Path, default=HERE / "sql-diff" / "results")
    ap.add_argument("--explain", choices=("off", "plan", "analyze"), default="analyze")
    ap.add_argument("--repeat", type=int, default=3, help="EXPLAIN ANALYZE runs per statement (median)")
    ap.add_argument("--snapshot", choices=("tx", "write", "each"), default="tx",
                    help="when to compare table state: tx = after COMMIT/ROLLBACK + end of file; "
                         "write = also after each autocommit write; each = after every statement")
    ap.add_argument("--no-analyze", dest="analyze", action="store_false",
                    help="do not ANALYZE at snapshot points (planner stats then depend on autovacuum timing)")
    ap.add_argument("--tolerance", type=float, default=0.25, help="relative time difference counted as faster/slower")
    ap.add_argument("--noise-ms", type=float, default=0.5, help="absolute time difference always counted as same")
    ap.add_argument("--max-diff-rows", type=int, default=20)
    ap.add_argument("--sample", type=int, default=5, help="rows kept per result in the JSON")
    ap.add_argument("--log-lines", type=int, default=40)
    ap.add_argument("--log-window", type=float, default=5.0, help="seconds of server log before a diverged snapshot")
    ap.add_argument("--full-plans", action="store_true", help="keep raw EXPLAIN JSON for every statement")
    ap.add_argument("--verbose-plans", action="store_true", help="print both plan trees when they differ")
    ap.add_argument("--keep-db", action="store_true")
    ap.add_argument("--fail-on-worse", action="store_true", help="exit 1 also on index-lost or slower statements")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()

    inputs = args.inputs or [HERE / "sql-diff"]
    files: list[Path] = []
    for p in inputs:
        if p.is_dir():
            files += sorted(p.glob("*.sql"))
        elif p.is_file():
            files.append(p)
        else:
            print(f"sql_compare: no such file or directory: {p}", file=sys.stderr)
            return 2
    if not files:
        print("sql_compare: no .sql files", file=sys.stderr)
        return 2

    o = Out(sys.stdout.isatty() and not args.no_color and "NO_COLOR" not in os.environ)
    pg = Server("postgres", args.pg, args.pg_container or None)
    pr = Server("pgrust", args.pgrust, args.pgrust_container or None)
    args.out.mkdir(parents=True, exist_ok=True)

    reports = []
    for f in files:
        rep = run_file(f, pg, pr, args, o)
        write_outputs(rep, args.out)
        reports.append(rep)
        s = rep["summary"]
        line = (f"   {s['run']} run: {s['same']} same, {s['same_error']} same-error, {s['diverged']} diverged, "
                f"{s['skipped']} skipped | snapshots {s['snapshots'] - s['snapshots_diverged']}/{s['snapshots']} identical | "
                f"plans {s['plans_same_shape']}/{s['plans_compared']} same shape, {s['index_lost']} index-lost, "
                f"{s['faster']} faster, {s['slower']} slower")
        print(o.red(line) if s["diverged"] or s["snapshots_diverged"] else o.green(line))
        print(o.dim(f"   {args.out / (f.stem + '.compare.json')}"))

    totals = Counter()
    for r in reports:
        totals.update({k: v for k, v in r["summary"].items() if isinstance(v, int)})
    summary = {"files": [r["file"] for r in reports], "totals": dict(totals),
               "postgres": args.pg.split("password=")[0].strip(), "pgrust": args.pgrust.split("password=")[0].strip(),
               "explain": args.explain, "snapshot": args.snapshot}
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2))

    failed = totals["diverged"] or totals["snapshots_diverged"] or any(r["summary"]["aborted"] for r in reports)
    if args.fail_on_worse and (totals["index_lost"] or totals["slower"]):
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
