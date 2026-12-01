"""
Permissions API — RBAC config, audit logs, and direct Fabric data endpoints.
Multi-portal: admins can register any Fabric view as a download portal with
its own column config and per-user access control.
Runs on port 5001, proxied by Apache at /permissions-api/
"""
from flask import Flask, Response, g, jsonify, request
from flask_cors import CORS
import csv
import duckdb
import io
import pyodbc
import pandas as pd
import json
import os
import re
import tempfile
import time
import traceback
import zipfile
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

app  = Flask(__name__)
CORS(app)

# ── Permissions DB (DuckDB) ───────────────────────────────────────────────
DB_PATH = os.path.join(os.path.dirname(__file__), '..', 'data', 'permissions.duckdb')

# Single persistent connection + lock so only one thread touches DuckDB at a time.
# DuckDB files cannot be opened by two *processes* simultaneously; using a singleton
# inside this process avoids accidental double-opens from unclosed connections.
import threading as _threading
_db_lock = _threading.Lock()
_db_con: "duckdb.DuckDBPyConnection | None" = None
_export_progress_lock = _threading.Lock()
_export_progress = {}


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(int(os.environ.get(name, default)), minimum)
    except (TypeError, ValueError):
        return default


EXPORT_FETCH_BATCH_SIZE = _env_int('EXPORT_FETCH_BATCH_SIZE', 50_000, 1_000)
EXPORT_ROWS_PER_FILE = _env_int('EXPORT_ROWS_PER_FILE', 1_000_000, 10_000)
EXPORT_ZIP_COMPRESSION = os.environ.get('EXPORT_ZIP_COMPRESSION', 'deflated').strip().lower()
EXPORT_ZIP_COMPRESSLEVEL = _env_int('EXPORT_ZIP_COMPRESSLEVEL', 1, 0)


_export_slots = _threading.BoundedSemaphore(_env_int('EXPORT_MAX_CONCURRENT', 2, 1))

EXPORT_TMP_DIR = os.environ.get('EXPORT_TMP_DIR', '/mnt/exports')
os.makedirs(EXPORT_TMP_DIR, exist_ok=True)


def _cleanup_stale_export_zips():
    """Delete leftover *.zip export files from the export temp dir and /tmp on startup."""
    import glob
    for pattern in (os.path.join(EXPORT_TMP_DIR, '*.zip'), '/tmp/*.zip'):
        for f in glob.glob(pattern):
            try:
                os.remove(f)
            except Exception:
                pass

_cleanup_stale_export_zips()

_export_waiting = []  # export ids queued for a slot, in order
_export_cancelled = set()
# A browser that stops polling is only treated as gone after a long time: background or sleeping
# tabs are throttled/frozen, and people legitimately keep working while an export runs.
EXPORT_ABANDON_WAIT_SEC = _env_int('EXPORT_ABANDON_WAIT_SEC', 1800, 60)   # still queued
EXPORT_ABANDON_RUN_SEC = _env_int('EXPORT_ABANDON_RUN_SEC', 7200, 300)    # already running
_EXPORT_ACTIVE = ('queued', 'waiting', 'starting', 'querying', 'extracting')


class ExportCancelled(Exception):
    pass


def _export_check_alive(export_id, waiting=False):
    """Stop an export that the user cancelled or whose browser stopped polling."""
    with _export_progress_lock:
        if export_id in _export_cancelled:
            raise ExportCancelled('cancelled')
        last = _export_progress.get(export_id, {}).get('last_poll')
    limit = EXPORT_ABANDON_WAIT_SEC if waiting else EXPORT_ABANDON_RUN_SEC
    if last is not None and time.time() - last > limit:
        raise ExportCancelled('abandoned')
EXPORT_ZIP_MAX_AGE_SEC = _env_int('EXPORT_ZIP_MAX_AGE_MIN', 120, 10) * 60


def _export_zip_janitor():
    """Periodically delete export zips nobody downloaded (abandoned tabs, cancelled jobs)."""
    import glob
    import time
    while True:
        time.sleep(600)
        try:
            cutoff = time.time() - EXPORT_ZIP_MAX_AGE_SEC
            for f in glob.glob(os.path.join(EXPORT_TMP_DIR, '*.zip')):
                try:
                    if os.path.getmtime(f) < cutoff:
                        os.remove(f)
                except Exception:
                    pass
        except Exception:
            pass


_threading.Thread(target=_export_zip_janitor, daemon=True).start()


def _set_export_progress(export_id, **patch):
    if not export_id:
        return
    with _export_progress_lock:
        current = _export_progress.get(export_id, {})
        current.update(patch)
        current['updated_at'] = datetime.utcnow().isoformat()
        _export_progress[export_id] = current

def get_con() -> "duckdb.DuckDBPyConnection":
    """Return the shared DuckDB connection, opening it if necessary."""
    global _db_con
    if _db_con is None:
        _db_con = duckdb.connect(DB_PATH)
    return _db_con

# ── Fabric Warehouse (SQL Server / ODBC) ──────────────────────────────────
load_dotenv(Path(__file__).resolve().parent.parent / '.env')

_FAB_HOST = os.environ.get('CUBEJS_DB_HOST', '')
_FAB_PORT = int(os.environ.get('CUBEJS_DB_PORT', 1433))
_FAB_DB   = os.environ.get('CUBEJS_DB_NAME', '')
_FAB_USER = os.environ.get('CUBEJS_DB_USER', '')
_FAB_PASS = os.environ.get('CUBEJS_DB_PASS', '')


def _fab_conn():
    """Open a brand-new ODBC connection to Microsoft Fabric."""
    return pyodbc.connect(
        f"Driver={{ODBC Driver 18 for SQL Server}};"
        f"Server={_FAB_HOST},{_FAB_PORT};Database={_FAB_DB};"
        "Authentication=ActiveDirectoryPassword;"
        f"UID={_FAB_USER};PWD={_FAB_PASS};"
        "Encrypt=yes;TrustServerCertificate=no;",
        timeout=120,
        autocommit=True,
    )


# ── Thread-local connection pool ──────────────────────────────────────────
# Each Flask worker thread keeps its own persistent Fabric connection and
# reuses it across requests, avoiding the expensive Azure AD auth handshake
# (1-3 s) on every query.

import queue as _queue

_FAB_POOL_SIZE = _env_int('FAB_POOL_SIZE', 3, 1)
_fab_pool: "_queue.Queue | None" = None
_fab_pool_lock = _threading.Lock()


def _ensure_fab_pool():
    """Pool of N slots; a slot is a live connection or None (connect on demand)."""
    global _fab_pool
    if _fab_pool is not None:
        return _fab_pool
    with _fab_pool_lock:
        if _fab_pool is None:
            q = _queue.Queue(maxsize=_FAB_POOL_SIZE)
            for _ in range(_FAB_POOL_SIZE):
                q.put(None)
            _fab_pool = q
    return _fab_pool


class _FabConn:
    """Context manager — checks out a pooled Fabric connection.

    The slot is always returned, so the pool can never shrink: a healthy
    connection goes back as-is, a broken one is closed and its slot goes back
    empty and reconnects on the next checkout.
    """
    def __enter__(self):
        pool = _ensure_fab_pool()
        self._pool = pool
        try:
            conn = pool.get(timeout=60)
        except _queue.Empty:
            raise RuntimeError("All Fabric connections are busy — please retry in a moment")
        if conn is None:
            try:
                conn = _fab_conn()
            except Exception:
                pool.put(None)
                raise
        self._conn = conn
        return conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        conn = self._conn
        healthy = exc_type is None or not issubclass(exc_type, pyodbc.Error)
        if healthy:
            # Fabric reads a fixed snapshot while a transaction is open; end it so
            # the next checkout sees fresh data instead of the pooled snapshot.
            try:
                conn.rollback()
            except Exception:
                healthy = False
        if not healthy:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
        self._pool.put(conn)


class BadInput(ValueError):
    """Client sent an invalid parameter; endpoints answer HTTP 400."""


def _check_date(val, name):
    try:
        datetime.strptime(str(val), '%Y-%m-%d')
    except ValueError:
        raise BadInput(f'{name} must be a date in YYYY-MM-DD format')


def _parse_restrict_json(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise BadInput('Invalid restrict_values JSON')


def _safe(val: str) -> str:
    """Escape a value for SQL single-quoted string literals."""
    return str(val).replace("'", "''")


def _clean_kpi_text(val) -> str:
    """Uppercase text and remove special characters before Fabric insert."""
    text = '' if val is None else str(val).upper()
    text = text.replace('&', ' AND ')
    text = re.sub(r'[^A-Z0-9 ]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def _target_float(val):
    if val is None:
        return None
    text = str(val).strip()
    if not text:
        return None
    text = text.replace(',', '').replace('%', '')
    try:
        return float(text)
    except ValueError:
        return None


def _clean_kpi_month(val) -> str:
    text = '' if val is None else str(val).strip().upper()
    match = re.match(r'^(\d{4})[_ -]?(\d{2})$', text)
    if not match:
        return _clean_kpi_text(text)
    return f"{match.group(1)}_{match.group(2)}"


def _kpi_insert_sql() -> str:
    return """
        INSERT INTO prd.DIM_UI_KPI_TRACKER_THCK
            (KPT_CAT, KPI, [TARGET], ACTUAL, BRAND, [MONTH], LOAD_RUN_DATE)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """


def _kpi_verify_sql() -> str:
    return """
        SELECT COUNT(*)
        FROM prd.DIM_UI_KPI_TRACKER_THCK
        WHERE LOAD_RUN_DATE = ?
    """


def _kpi_existing_sql() -> str:
    return """
        SELECT KPT_CAT, KPI, [TARGET], ACTUAL, BRAND, LOAD_RUN_DATE
        FROM prd.DIM_UI_KPI_TRACKER_THCK
        WHERE [MONTH] = ?
        ORDER BY LOAD_RUN_DATE
    """


def _kpi_value_key(brand, category, kpi) -> str:
    return '|'.join([
        _clean_kpi_text(brand),
        _clean_kpi_text(category),
        _clean_kpi_text(kpi),
    ])


def _kpi_template_key_map() -> dict:
    mapping = {}
    for sheet in FY27_KPI_TRACKER_PVH_TEMPLATE:
        for idx, row in enumerate(sheet.get('rows') or []):
            mapping[_kpi_value_key(sheet.get('brand'), row.get('category'), row.get('kpi'))] = f"{sheet.get('id')}::{idx}"
    return mapping


def _format_kpi_number(val) -> str:
    if val is None:
        return ''
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _clean_csv_val(val):
    """Round floats to 2 decimal places to avoid floating-point noise in CSV exports."""
    if isinstance(val, float):
        rounded = round(val, 2)
        return int(rounded) if rounded == int(rounded) else rounded
    return val


def _clean_csv_row(row):
    return [_clean_csv_val(v) for v in row]


def _valid_view_name(view: str) -> bool:
    """Allow only schema.ViewName format to prevent SQL injection."""
    return bool(re.match(r'^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$', view.strip()))


# ── Portal config helpers ─────────────────────────────────────────────────

def _load_portal(portal_id: str) -> dict:
    """Load a portal row from DB. Raises ValueError if not found."""
    with _db_lock:
        row = get_con().execute(
            "SELECT id, name, description, view_name, config FROM portals WHERE id=? AND is_active=TRUE",
            [portal_id]
        ).fetchone()
    if not row:
        raise ValueError(f"Portal not found: {portal_id}")
    return {
        "id":          row[0],
        "name":        row[1],
        "description": row[2],
        "view_name":   row[3],
        "config":      json.loads(row[4]),
    }


class _ColSet(set):
    """Whitelist of upper-cased column names that also remembers each column's real
    spelling. Fabric treats identifiers case-sensitively, so SQL must use the real name
    (e.g. [Bill Date]), not the upper-cased lookup key."""
    names: dict = {}


def _portal_allowed_cols(config: dict) -> set:
    """Build the SQL-injection whitelist from portal column config."""
    names = {}
    raw = [c['key'] for c in config.get('columns', [])]
    raw += [f['key'] for f in config.get('filters', [])]
    raw += list(config.get('restrict_cols') or [])
    if config.get('restrict_col'):
        raw.append(config['restrict_col'])
    if config.get('date_col'):
        raw.append(config['date_col'])
    for k in raw:
        k = str(k).strip()
        if k:
            names.setdefault(k.upper(), k)
    cols = _ColSet(names)
    cols.names = names
    return cols


def _portal_visible_cols(config: dict) -> list:
    """Columns selected for the final portal output."""
    return [c for c in config.get('columns', []) if c.get('show')]


def _portal_restrict_cols(config: dict) -> list:
    """Return configured row-restriction columns, preserving legacy restrict_col."""
    cols = config.get('restrict_cols')
    if not cols and config.get('restrict_col'):
        cols = [config.get('restrict_col')]
    return [str(c).strip().upper() for c in (cols or []) if str(c).strip()]


def _normalize_restrictions(config: dict, restrict_values) -> dict:
    """Normalize legacy list restrictions and new {column: values[]} restrictions."""
    restrict_cols = _portal_restrict_cols(config)
    if isinstance(restrict_values, dict):
        return {
            str(k).strip().upper(): [v for v in (vals or []) if str(v).strip()]
            for k, vals in restrict_values.items()
            if str(k).strip().upper() in restrict_cols
        }
    if restrict_cols and isinstance(restrict_values, list):
        vals = [v for v in restrict_values if str(v).strip()]
        return {restrict_cols[0]: vals} if vals else {}
    return {}


def _is_measure_col(col: dict) -> bool:
    """Measures are summarized; dimensions are grouped."""
    agg = (col.get('aggregate') or '').lower()
    return bool(agg in ('sum', 'avg', 'median', 'mode') or col.get('currency') or col.get('is_numeric'))


def _aggregate_for_col(col: dict) -> str:
    agg = (col.get('aggregate') or '').lower()
    if agg in ('sum', 'avg', 'median', 'mode'):
        return agg
    return 'sum' if col.get('currency') or col.get('is_numeric') else 'group'


def _bracket(key: str) -> str:
    """Wrap a column key in square brackets for SQL Server safety."""
    return f'[{key}]'


def _col_expr(key: str, date_col: str) -> str:
    return f'CAST([{key}] AS DATE)' if date_col and key.upper() == date_col.upper() else f'[{key}]'


def _portal_query_parts(config: dict):
    """Build grouped SELECT metadata from the visible portal columns."""
    date_col = (config.get('date_col') or '')
    dimensions, dimension_keys, measures, select_parts, headers, output = [], [], [], [], [], []

    for c in _portal_visible_cols(config):
        key = c['key']  # preserve original case — DB may have case-sensitive collation
        label = c.get('label') or key
        headers.append(label)
        if _is_measure_col(c):
            agg = _aggregate_for_col(c)
            measures.append({"key": key, "aggregate": agg})
            output.append({"type": "measure", "key": key, "aggregate": agg})
            if agg == 'avg':
                select_parts.append(f'AVG(TRY_CAST([{key}] AS FLOAT)) AS [{key}]')
            elif agg in ('median', 'mode'):
                select_parts.append(f'[{key}]')
            else:
                select_parts.append(f'SUM(TRY_CAST([{key}] AS FLOAT)) AS [{key}]')
        else:
            expr = _col_expr(key, date_col)
            dimensions.append(expr)
            dimension_keys.append(key)
            output.append({"type": "dimension", "key": key})
            select_parts.append(f'{expr} AS [{key}]')

    return {
        "select": select_parts,
        "dimensions": dimensions,
        "dimension_keys": dimension_keys,
        "measures": measures,
        "output": output,
        "headers": headers,
    }


def _join_on_dims(left_alias: str, right_alias: str, dim_keys: list) -> str:
    if not dim_keys:
        return "1=1"
    return " AND ".join(f"{left_alias}.{k} = {right_alias}.{k}" for k in dim_keys)


def _portal_select_sql(config: dict, view_name: str, where: str, limit=None, order=True) -> str:
    """Build summarized SELECT SQL for preview/export."""
    parts = _portal_query_parts(config)
    dim_exprs = parts["dimensions"]
    dim_keys = parts["dimension_keys"]
    measures = parts["measures"]
    top = f"TOP {limit} " if limit else ""

    if not parts["select"]:
        raise ValueError("No visible columns configured")

    # Dimension-only portals return distinct dimension rows.
    if dim_exprs and not measures:
        cols_sql = ', '.join(parts["select"])
        order_sql = f" ORDER BY {dim_exprs[0]}" if order else ""
        return f"SELECT DISTINCT {top}{cols_sql} FROM {view_name} WHERE {where}{order_sql}"

    # Simple aggregate path for SUM/AVG only.
    simple_aggs = {'sum': 'SUM', 'avg': 'AVG'}
    if measures and all(m["aggregate"] in simple_aggs for m in measures):
        dim_iter = iter(zip(dim_exprs, dim_keys))
        meas_iter = iter(measures)
        ordered_select = []
        for col in _portal_visible_cols(config):
            if _is_measure_col(col):
                m = next(meas_iter)
                agg = simple_aggs[m['aggregate']]
                ordered_select.append(f"{agg}(TRY_CAST([{m['key']}] AS FLOAT)) AS [{m['key']}]")
            else:
                expr, k = next(dim_iter)
                ordered_select.append(f"{expr} AS [{k}]")
        cols_sql = ', '.join(ordered_select)
        group_by = f" GROUP BY {', '.join(dim_exprs)}" if dim_exprs else ""
        order_col = dim_exprs[0] if dim_exprs else "1"
        order_sql = f" ORDER BY {order_col}" if order else ""
        return f"SELECT {top}{cols_sql} FROM {view_name} WHERE {where}{group_by}{order_sql}"

    # Window/CTE path for MEDIAN and MODE.
    base_cols = [f"{expr} AS [{key}]" for expr, key in zip(dim_exprs, dim_keys)]
    base_cols += [f"TRY_CAST([{m['key']}] AS FLOAT) AS [{m['key']}]" for m in measures]
    bk = [f'[{k}]' for k in dim_keys]
    ctes = [f"base AS (SELECT {', '.join(base_cols)} FROM {view_name} WHERE {where})"]
    if dim_keys:
        ctes.append(f"groups AS (SELECT {', '.join(bk)} FROM base GROUP BY {', '.join(bk)})")
    else:
        ctes.append("groups AS (SELECT 1 AS __ONE)")

    joins = []
    grouped_aggs = [m for m in measures if m["aggregate"] in ('sum', 'avg')]
    if grouped_aggs:
        agg_select = [f"{m['aggregate'].upper()}([{m['key']}]) AS [{m['key']}]" for m in grouped_aggs]
        group_by = f" GROUP BY {', '.join(bk)}" if dim_keys else ""
        prefix = f"{', '.join(bk)}, " if dim_keys else ""
        ctes.append(f"agg AS (SELECT {prefix}{', '.join(agg_select)} FROM base{group_by})")
        joins.append(f"LEFT JOIN agg a ON {_join_on_dims('g', 'a', bk)}")
    final_select_by_key = {k: f"g.[{k}]" for k in dim_keys}
    final_select_by_key.update({m["key"]: f"a.[{m['key']}]" for m in grouped_aggs})

    for m in measures:
        key = m["key"]
        bkey = f"[{key}]"
        if m["aggregate"] == "median":
            partition = f"PARTITION BY {', '.join(bk)}" if dim_keys else ""
            prefix = f"{', '.join(bk)}, " if dim_keys else ""
            ctes.append(
                f"med_{key} AS (SELECT DISTINCT {prefix}"
                f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {bkey}) OVER ({partition}) AS {bkey} "
                f"FROM base WHERE {bkey} IS NOT NULL)"
            )
            joins.append(f"LEFT JOIN med_{key} med_{key} ON {_join_on_dims('g', f'med_{key}', bk)}")
            final_select_by_key[key] = f"med_{key}.{bkey}"
        elif m["aggregate"] == "mode":
            prefix = f"{', '.join(bk)}, " if dim_keys else ""
            group_by = f"{', '.join(bk)}, {bkey}" if dim_keys else bkey
            partition = f"PARTITION BY {', '.join(bk)} " if dim_keys else ""
            ctes.append(
                f"mode_count_{key} AS (SELECT {prefix}{bkey}, COUNT(*) AS cnt "
                f"FROM base WHERE {bkey} IS NOT NULL GROUP BY {group_by})"
            )
            ctes.append(
                f"mode_{key} AS (SELECT {prefix}{bkey} FROM (SELECT {prefix}{bkey}, "
                f"ROW_NUMBER() OVER ({partition}ORDER BY cnt DESC, {bkey}) AS rn "
                f"FROM mode_count_{key}) q WHERE rn=1)"
            )
            joins.append(f"LEFT JOIN mode_{key} mode_{key} ON {_join_on_dims('g', f'mode_{key}', bk)}")
            final_select_by_key[key] = f"mode_{key}.{bkey}"

    order_col = f"g.[{dim_keys[0]}]" if dim_keys else "1"
    order_sql = f" ORDER BY {order_col}" if order else ""
    final_select = [final_select_by_key[c["key"]] for c in parts["output"]]
    return f"WITH {', '.join(ctes)} SELECT {top}{', '.join(final_select)} FROM groups g {' '.join(joins)}{order_sql}"


def _portal_count_sql(config: dict, view_name: str, where: str) -> str:
    parts = _portal_query_parts(config)
    if parts["dimensions"]:
        group_by = ', '.join(parts["dimensions"])
        select_sql = ', '.join(
            f"{expr} AS [{key}]"
            for expr, key in zip(parts["dimensions"], parts["dimension_keys"])
        )
        return f"SELECT COUNT(*) FROM (SELECT {select_sql} FROM {view_name} WHERE {where} GROUP BY {group_by}) q"
    if parts["measures"]:
        return "SELECT 1"
    return f"SELECT COUNT(*) FROM {view_name} WHERE {where}"


def _portal_export_headers(config: dict) -> list:
    """Friendly CSV header names from portal column config."""
    return _portal_query_parts(config)["headers"]


def _build_where(from_date, to_date, filters, text_filters,
                 restrict_cols, restrict_values, date_col, allowed_cols):
    """Build SQL WHERE clause dynamically for any portal."""
    names = getattr(allowed_cols, 'names', {})

    def real(c):
        return names.get(str(c).upper(), c)

    date_col = real(date_col or '')
    conds = []
    if date_col and from_date and to_date:
        _check_date(from_date, 'from_date')
        _check_date(to_date, 'to_date')
        conds.extend([
            f"CAST([{date_col}] AS DATE) >= '{_safe(from_date)}'",
            f"CAST([{date_col}] AS DATE) <= '{_safe(to_date)}'",
        ])

    restrict_cols = [c.upper() for c in (restrict_cols or [])]
    restrict_map = restrict_values if isinstance(restrict_values, dict) else {}

    # Row-level restrictions (e.g. BRAND + REGION)
    for col, values in restrict_map.items():
        col = col.upper()
        if col not in restrict_cols or col not in allowed_cols or not values:
            continue
        q = ', '.join(f"N'{_safe(v)}'" for v in values)
        conds.append(f'[{real(col)}] IN ({q})')

    # Dropdown / multi-select filters (fd_ prefix from frontend)
    for col, values in (filters or {}).items():
        col = col.upper()
        if col not in allowed_cols:
            continue
        # A user's own filter on a restricted column narrows within their allowed values:
        # the restriction above is always applied too, so the result is the intersection.
        want_blank = '__blank__' in values
        non_blank  = [v for v in values if v != '__blank__']
        parts = []
        if non_blank:
            q = ', '.join(f"N'{_safe(v)}'" for v in non_blank)
            parts.append(f'[{real(col)}] IN ({q})')
        if want_blank:
            parts.append(f"([{real(col)}] IS NULL OR CAST([{real(col)}] AS NVARCHAR(MAX)) = N'')")
        if parts:
            conds.append('(' + ' OR '.join(parts) + ')')

    # Text / contains filters (ft_ prefix from frontend)
    for col, val in (text_filters or {}).items():
        col = col.upper()
        if col not in allowed_cols:
            continue
        # Exact match (case-insensitive) against any of the comma-separated values
        terms = list(dict.fromkeys(t.strip().lower() for t in str(val).split(',') if t.strip()))
        if not terms:
            continue
        if len(terms) > 5000:
            raise BadInput(f'Too many comma-separated values for {col} (max 5000)')
        in_list = ', '.join(f"N'{_safe(t)}'" for t in terms)
        conds.append(f"LOWER(LTRIM(RTRIM(CAST([{real(col)}] AS NVARCHAR(4000))))) IN ({in_list})")

    return ' AND '.join(conds) if conds else '1=1'


# ── POS Sales default portal config (migration seed) ─────────────────────
POS_SALES_DEFAULT_CONFIG = {
    "date_col": "INVOICE_DATE",
    "restrict_col": "BRAND",
    "groups": ["Store", "Invoice", "Product", "Scheme", "Tax", "Other"],
    "filters": [
        {"key": "COMPANY",             "label": "Company",             "type": "dropdown", "group": "Store"},
        {"key": "REGION",              "label": "Region",              "type": "dropdown", "group": "Store"},
        {"key": "STATE",               "label": "State",               "type": "dropdown", "group": "Store"},
        {"key": "AIL_ORDER_STATE",     "label": "AIL Order State",     "type": "dropdown", "group": "Store"},
        {"key": "CHANNEL",             "label": "Channel",             "type": "dropdown", "group": "Store"},
        {"key": "STORE_TYPE",          "label": "Store Type",          "type": "dropdown", "group": "Store"},
        {"key": "OWNERSHIP_TYPE",      "label": "Ownership Type",      "type": "dropdown", "group": "Store"},
        {"key": "SAP_STORECODE",       "label": "SAP Store Code",      "type": "text",     "group": "Store"},
        {"key": "XSTORE_STORECODE",    "label": "Xstore Code",         "type": "text",     "group": "Store"},
        {"key": "NAME",                "label": "Store Name",          "type": "text",     "group": "Store"},
        {"key": "INVOICENO",           "label": "Invoice No",          "type": "text",     "group": "Invoice"},
        {"key": "AIL_ORDER_ID",        "label": "AIL Order ID",        "type": "text",     "group": "Invoice"},
        {"key": "INVOICETYPE",         "label": "Invoice Type",        "type": "dropdown", "group": "Invoice"},
        {"key": "DAY",                 "label": "Day",                 "type": "dropdown", "group": "Invoice"},
        {"key": "EXTERNAL_SYSTEM",     "label": "External System",     "type": "dropdown", "group": "Invoice"},
        {"key": "ISSALESORDERCREATED", "label": "SO Created",          "type": "dropdown", "group": "Invoice"},
        {"key": "BRAND",               "label": "Brand",               "type": "dropdown", "group": "Product"},
        {"key": "SUBBRAND",            "label": "Sub-Brand",           "type": "dropdown", "group": "Product"},
        {"key": "DIVISION",            "label": "Division",            "type": "dropdown", "group": "Product"},
        {"key": "CATEGORY",            "label": "Category",            "type": "dropdown", "group": "Product"},
        {"key": "CLASS",               "label": "Class",               "type": "dropdown", "group": "Product"},
        {"key": "SUBCLASS",            "label": "Sub-Class",           "type": "dropdown", "group": "Product"},
        {"key": "SEASON",              "label": "Season",              "type": "dropdown", "group": "Product"},
        {"key": "COLOR",               "label": "Color",               "type": "dropdown", "group": "Product"},
        {"key": "GENDER",              "label": "Gender",              "type": "dropdown", "group": "Product"},
        {"key": "SLEEVE",              "label": "Sleeve",              "type": "dropdown", "group": "Product"},
        {"key": "MATERIAL_TYPE",       "label": "Material Type",       "type": "dropdown", "group": "Product"},
        {"key": "QUALITY",             "label": "Quality",             "type": "dropdown", "group": "Product"},
        {"key": "FIT_DESC",            "label": "Fit Desc",            "type": "dropdown", "group": "Product"},
        {"key": "BASICCORE",           "label": "Basic/Core",          "type": "dropdown", "group": "Product"},
        {"key": "SUPPLIERSTYLE",       "label": "Supplier Style",      "type": "text",     "group": "Product"},
        {"key": "STYLECODE",           "label": "Style Code",          "type": "text",     "group": "Product"},
        {"key": "ITEM_ID",             "label": "Item ID",             "type": "text",     "group": "Product"},
        {"key": "ITEM_DESCRIPTION",    "label": "Item Description",    "type": "text",     "group": "Product"},
        {"key": "BARCODE",             "label": "Barcode",             "type": "text",     "group": "Product"},
        {"key": "ITEMSIZE",            "label": "Size",                "type": "text",     "group": "Product"},
        {"key": "HSN_CODE",            "label": "HSN Code",            "type": "text",     "group": "Product"},
        {"key": "RPC",                 "label": "RPC",                 "type": "text",     "group": "Product"},
        {"key": "SCHEME_CODE",         "label": "Scheme Code",         "type": "text",     "group": "Scheme"},
        {"key": "SCHEME_DESCRIPTION",  "label": "Scheme Description",  "type": "text",     "group": "Scheme"},
        {"key": "MANUAL_DISC_REASON",  "label": "Manual Disc Reason",  "type": "dropdown", "group": "Scheme"},
        {"key": "GSTNO",               "label": "GST No",              "type": "text",     "group": "Tax"},
        {"key": "QC_PASSED",           "label": "QC Passed",           "type": "dropdown", "group": "Tax"},
        {"key": "ORDERS",              "label": "Orders",              "type": "text",     "group": "Other"},
        {"key": "OMUNIITEMID",         "label": "OmniChannel Item ID", "type": "text",     "group": "Other"},
    ],
    "columns": [
        {"key": "COMPANY",             "label": "Company",             "show": True,  "currency": False},
        {"key": "REGION",              "label": "Region",              "show": True,  "currency": False},
        {"key": "STATE",               "label": "State",               "show": True,  "currency": False},
        {"key": "AIL_ORDER_STATE",     "label": "AIL Order State",     "show": True,  "currency": False},
        {"key": "CHANNEL",             "label": "Channel",             "show": True,  "currency": False},
        {"key": "STORE_TYPE",          "label": "Store Type",          "show": True,  "currency": False},
        {"key": "OWNERSHIP_TYPE",      "label": "Ownership Type",      "show": True,  "currency": False},
        {"key": "SAP_STORECODE",       "label": "SAP Store Code",      "show": True,  "currency": False},
        {"key": "XSTORE_STORECODE",    "label": "Xstore Code",         "show": True,  "currency": False},
        {"key": "NAME",                "label": "Store Name",          "show": True,  "currency": False},
        {"key": "INVOICENO",           "label": "Invoice No",          "show": True,  "currency": False},
        {"key": "AIL_ORDER_ID",        "label": "AIL Order ID",        "show": True,  "currency": False},
        {"key": "INVOICE_DATE",        "label": "Invoice Date",        "show": True,  "currency": False},
        {"key": "DAY",                 "label": "Day",                 "show": True,  "currency": False},
        {"key": "BRAND",               "label": "Brand",               "show": True,  "currency": False},
        {"key": "SUBBRAND",            "label": "Sub-Brand",           "show": True,  "currency": False},
        {"key": "CLASS",               "label": "Class",               "show": True,  "currency": False},
        {"key": "SUBCLASS",            "label": "Sub-Class",           "show": True,  "currency": False},
        {"key": "SUPPLIERSTYLE",       "label": "Supplier Style",      "show": True,  "currency": False},
        {"key": "ITEMSIZE",            "label": "Size",                "show": True,  "currency": False},
        {"key": "QUALITY",             "label": "Quality",             "show": True,  "currency": False},
        {"key": "MATERIAL_TYPE",       "label": "Material Type",       "show": True,  "currency": False},
        {"key": "SEASON",              "label": "Season",              "show": True,  "currency": False},
        {"key": "COLOR",               "label": "Color",               "show": True,  "currency": False},
        {"key": "GENDER",              "label": "Gender",              "show": True,  "currency": False},
        {"key": "BARCODE",             "label": "Barcode",             "show": True,  "currency": False},
        {"key": "SLEEVE",              "label": "Sleeve",              "show": True,  "currency": False},
        {"key": "BASICCORE",           "label": "Basic/Core",          "show": True,  "currency": False},
        {"key": "INVOICETYPE",         "label": "Invoice Type",        "show": True,  "currency": False},
        {"key": "ITEM_ID",             "label": "Item ID",             "show": True,  "currency": False},
        {"key": "STYLECODE",           "label": "Style Code",          "show": True,  "currency": False},
        {"key": "MANUAL_DISC_REASON",  "label": "Manual Disc Reason",  "show": True,  "currency": False},
        {"key": "EXTERNAL_SYSTEM",     "label": "External System",     "show": True,  "currency": False},
        {"key": "ORDERS",              "label": "Orders",              "show": True,  "currency": False},
        {"key": "DIVISION",            "label": "Division",            "show": True,  "currency": False},
        {"key": "CATEGORY",            "label": "Category",            "show": True,  "currency": False},
        {"key": "FIT_DESC",            "label": "Fit Desc",            "show": True,  "currency": False},
        {"key": "ITEM_DESCRIPTION",    "label": "Item Description",    "show": True,  "currency": False},
        {"key": "HSN_CODE",            "label": "HSN Code",            "show": True,  "currency": False},
        {"key": "GSTNO",               "label": "GST No",              "show": True,  "currency": False},
        {"key": "RPC",                 "label": "RPC",                 "show": True,  "currency": False},
        {"key": "QC_PASSED",           "label": "QC Passed",           "show": True,  "currency": False},
        {"key": "SCHEME_CODE",         "label": "Scheme Code",         "show": True,  "currency": False},
        {"key": "SCHEME_DESCRIPTION",  "label": "Scheme Description",  "show": True,  "currency": False},
        {"key": "ISSALESORDERCREATED", "label": "SO Created",          "show": True,  "currency": False},
        {"key": "OMUNIITEMID",         "label": "OmniChannel Item ID", "show": True,  "currency": False},
        {"key": "UNITMRP",             "label": "Unit MRP",            "show": True,  "currency": True},
        {"key": "QUANTITY",            "label": "Quantity",            "show": True,  "currency": False},
        {"key": "TOTAL_MRP",           "label": "Total MRP",           "show": True,  "currency": True},
        {"key": "TOTAL_DISCOUNT",      "label": "Total Discount",      "show": True,  "currency": True},
        {"key": "DISCOUNT_EXCL",       "label": "Discount Excl.",      "show": True,  "currency": True},
        {"key": "GST_REBATE",          "label": "GST Rebate",          "show": True,  "currency": True},
        {"key": "GWP_DISC",            "label": "GWP Disc",            "show": True,  "currency": True},
        {"key": "TAXABLE_AMOUNT",      "label": "Taxable Amount",      "show": True,  "currency": True},
        {"key": "TAXRATE",             "label": "Tax Rate",            "show": True,  "currency": True},
        {"key": "SGST",                "label": "SGST",                "show": True,  "currency": True},
        {"key": "CGST",                "label": "CGST",                "show": True,  "currency": True},
        {"key": "IGST",                "label": "IGST",                "show": True,  "currency": True},
        {"key": "CESS",                "label": "CESS",                "show": True,  "currency": True},
        {"key": "TAXAMT",              "label": "Tax Amount",          "show": True,  "currency": True},
        {"key": "NETAMT",              "label": "Net Amount",          "show": True,  "currency": True},
    ],
}

# ── Permissions config default ────────────────────────────────────────────
DEFAULT_CONFIG = {
    "admins": ["automation.admin@arvindfashions.com"],
    "brands": {
        "US POLO ASS.":   ["saifali.khan@arvindfashions.com"],
        "ARROW":          [],
        "FLYING MACHINE": [],
        "ASPOL FOOTWEAR": [],
        "AD BY ARVIND":   [],
        "COMMON BRAND":   [],
        "TOMMY HILFIGER": [],
        "CALVIN KLEIN":   [],
    }
}

FY27_KPI_TRACKER_PVH_TEMPLATE = [
    {
        "id": "KPI - 1_TH",
        "brand": "TOMMY HILFIGER",
        "title": "KPI - 1 TH",
        "target_label": "Apr'26 KPI Target",
        "rows": [
            {"category": "Financial", "kpi": "NSV (In Rs. Crs.)", "target": "Linked from source workbook"},
            {"category": "Financial", "kpi": "EBIDTA %", "target": "Linked from source workbook"},
            {"category": "Financial", "kpi": "Gross Margin (GP %)", "target": "Linked from source workbook"},
            {"category": "Financial", "kpi": "Discount %", "target": "Linked from source workbook"},
            {"category": "Financial", "kpi": "CBA %", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "Retail NSV (In Rs. Crs.)", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "LFL Growth %", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "Store Count", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "Store (Sq ft) in Lacs", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "SSPD (Sales per sq ft)", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "CBA (Retail) %", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "Markdown %", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "Conversion Rate %", "target": "Linked from source workbook"},
            {"category": "Retail", "kpi": "UPT (Units per Transaction)", "target": "WIP"},
            {"category": "Retail", "kpi": "ATV (Average Transaction Value)", "target": "WIP"},
            {"category": "Retail", "kpi": "Average MRP", "target": "WIP"},
            {"category": "Retail", "kpi": "ASP (Average Selling Price)", "target": "WIP"},
            {"category": "Digital", "kpi": "Digital NSV (In Rs. Crs.)", "target": "Linked from source workbook"},
            {"category": "Digital", "kpi": "Share of Digital B2C on Total Digital NSV %", "target": "Linked from source workbook"},
            {"category": "Digital", "kpi": "Digital CBA %", "target": "Linked from source workbook"},
            {"category": "Digital", "kpi": "Discount %", "target": "Linked from source workbook"},
            {"category": "Digital", "kpi": "CODB % (Cost of Doing Business)", "target": "Linked from source workbook"},
            {"category": "DTC", "kpi": "Share of DTC(Online + Retail) on Overall NSV %", "target": "Linked from source workbook"},
            {"category": "Dept. Store", "kpi": "NSV (In Rs. Crs.)", "target": "Linked from source workbook"},
            {"category": "Dept. Store", "kpi": "No. of Doors", "target": "Linked from source workbook"},
            {"category": "Dept. Store", "kpi": "Returns %", "target": ""},
            {"category": "MBO", "kpi": "NSV (In Rs. Crs.)", "target": "Linked from source workbook"},
            {"category": "MBO", "kpi": "CN % on MRP", "target": "Linked from source workbook"},
            {"category": "MBO", "kpi": "Returns %", "target": ""},
        ],
    },
    {
        "id": "KPI - 2_TH",
        "brand": "TOMMY HILFIGER",
        "title": "KPI - 2 TH",
        "target_label": "Apr'26 KPI Target",
        "rows": [
            {"category": "Operational Efficiency", "kpi": "Inventory Turns", "target": "Linked from source workbook"},
            {"category": "Operational Efficiency", "kpi": "Stock Aging (MUDA buckets incl. >2 yrs) (In Crs.)", "target": "0"},
            {"category": "Brand / Marketing", "kpi": "Total Ad Spend (% of NSV)", "target": "Linked from source workbook"},
            {"category": "Brand / Marketing", "kpi": "Brand vs Performance Media Mix (Ratio)", "target": ""},
            {"category": "Brand / Marketing", "kpi": "Customer Acquisition (#)", "target": "WIP"},
            {"category": "Brand / Marketing", "kpi": "Repeat Rate %", "target": "WIP"},
            {"category": "Sourcing", "kpi": "Share of CTM %", "target": "NA"},
            {"category": "Sourcing", "kpi": "Share of NOOS %", "target": "NA"},
            {"category": "Sourcing", "kpi": "OTIF %", "target": "NA"},
            {"category": "Sourcing", "kpi": "CTM Lead Time (Days)", "target": "NA"},
            {"category": "Merchandising", "kpi": "SKU Width", "target": "NA"},
            {"category": "Merchandising", "kpi": "Full Price Sell Through (FPST) %", "target": "NA"},
            {"category": "Merchandising", "kpi": "Full Season Sell Through (FSST) %", "target": "NA"},
            {"category": "Key Category Growth", "kpi": "Formal Shirts", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "Trousers", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "Sports Shirts", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "TShirt", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "Blazers", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "Suits", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "WW", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "Others", "target": ""},
            {"category": "Key Category Growth (MRP Val)", "kpi": "Total", "target": ""},
        ],
    },
    {
        "id": "KPI - 1_CK",
        "brand": "CALVIN KLEIN",
        "title": "KPI - 1 CK",
        "target_label": "Apr'26 KPI Target",
        "rows": [],
    },
    {
        "id": "KPI - 2_CK",
        "brand": "CALVIN KLEIN",
        "title": "KPI - 2 CK",
        "target_label": "Apr'26 KPI Target",
        "rows": [],
    },
]

FY27_KPI_TRACKER_PVH_TEMPLATE[2]["rows"] = [dict(r) for r in FY27_KPI_TRACKER_PVH_TEMPLATE[0]["rows"]]
FY27_KPI_TRACKER_PVH_TEMPLATE[3]["rows"] = [dict(r) for r in FY27_KPI_TRACKER_PVH_TEMPLATE[1]["rows"]]


# get_con() defined above as a singleton


def _is_admin(email: str) -> bool:
    """Return True only if the email is in app_permissions.admins."""
    if not email:
        return False
    try:
        with _db_lock:
            row = get_con().execute("SELECT config FROM app_permissions WHERE id=1").fetchone()
        cfg = json.loads(row[0]) if row else DEFAULT_CONFIG
        return any(a.lower() == email.strip().lower() for a in cfg.get('admins', []))
    except Exception:
        return False


# ── Authentication (Microsoft Entra ID sign-in token) ─────────────────────
# The browser sends the user's MSAL ID token as "Authorization: Bearer <jwt>".
# AUTH_MODE: off = ignore tokens, warn = verify and use tokens but still accept
# unauthenticated requests (logged), enforce = reject requests without a valid token.
try:
    import jwt as _jwt
    from jwt import PyJWKClient as _PyJWKClient
except ImportError:
    _jwt = None

AUTH_MODE = os.environ.get('AUTH_MODE', 'warn').strip().lower()
_AZ_TENANT = os.environ.get('AZURE_TENANT_ID', '').strip()
_AZ_CLIENT = os.environ.get('AZURE_CLIENT_ID', '').strip()
_jwks_client = (
    _PyJWKClient(f"https://login.microsoftonline.com/{_AZ_TENANT}/discovery/v2.0/keys",
                 cache_keys=True, lifespan=3600)
    if _jwt and _AZ_TENANT and _AZ_CLIENT else None
)
if AUTH_MODE != 'off' and _jwks_client is None:
    print("[auth] WARNING: token verification unavailable (PyJWT or AZURE_TENANT_ID/"
          "AZURE_CLIENT_ID missing)", flush=True)
_auth_seen = set()


class AccessDenied(ValueError):
    """Verified user has no access to the requested portal; endpoints answer HTTP 403."""


def _verify_token(token: str):
    claims = _jwt.decode(
        token,
        _jwks_client.get_signing_key_from_jwt(token).key,
        algorithms=['RS256'],
        audience=_AZ_CLIENT,
        issuer=f"https://login.microsoftonline.com/{_AZ_TENANT}/v2.0",
        options={'require': ['exp', 'iss', 'aud']},
    )
    email = (claims.get('preferred_username') or claims.get('email')
             or claims.get('upn') or '').strip().lower()
    return email or None


@app.before_request
def _authenticate():
    g.user_email = None
    if request.method == 'OPTIONS' or AUTH_MODE == 'off':
        return None
    header = request.headers.get('Authorization', '')
    if header.startswith('Bearer ') and _jwks_client is not None:
        try:
            g.user_email = _verify_token(header[7:].strip())
            if g.user_email not in _auth_seen:
                _auth_seen.add(g.user_email)
                print(f"[auth] verified {g.user_email}", flush=True)
        except Exception as exc:
            print(f"[auth] token rejected: {type(exc).__name__}: {exc}", flush=True)
    if g.user_email is None:
        if AUTH_MODE == 'enforce':
            return jsonify({"error": "Authentication required"}), 401
        print(f"[auth] unauthenticated {request.method} {request.path}", flush=True)
    return None


@app.route('/auth/whoami', methods=['GET'])
def auth_whoami():
    return jsonify({"email": g.get('user_email'), "mode": AUTH_MODE,
                    "verification": _jwks_client is not None})


def _caller_email():
    """Verified email; outside enforce mode, the legacy self-asserted caller_email."""
    if g.get('user_email'):
        return g.user_email
    if AUTH_MODE == 'enforce':
        return None
    if request.method in ('POST', 'PUT', 'PATCH'):
        body = request.get_json(silent=True) or {}
        return body.get('caller_email', '') or request.args.get('caller_email', '')
    return request.args.get('caller_email', '')


def _require_admin(allow_unverified=False):
    """
    Returns a 403 response tuple unless the caller is an admin, otherwise None.
    allow_unverified: read-only admin screens still work for requests that carry no
    token while AUTH_MODE is not enforce (so the rollout cannot lock anyone out).
    """
    email = _caller_email()
    if not email and allow_unverified and AUTH_MODE != 'enforce':
        return None
    if not _is_admin(email):
        return jsonify({"error": "Admin access required"}), 403
    return None


def _authorize_portal(portal_id):
    """
    Row restrictions for the verified caller on this portal: [] for admins, the stored
    list/dict for granted users. Returns None when the caller is unverified (non-enforce
    rollout only). Raises AccessDenied if a verified user has no access to the portal.
    """
    email = g.get('user_email')
    if not email:
        return None
    if _is_admin(email):
        return []
    with _db_lock:
        row = get_con().execute("""
            SELECT pa.restrict_values FROM portal_access pa
            JOIN portals p ON p.id = pa.portal_id
            WHERE p.is_active=TRUE AND pa.portal_id=? AND LOWER(pa.email)=?
        """, [portal_id, email]).fetchone()
    if row is None:
        raise AccessDenied('You do not have access to this portal')
    return json.loads(row[0]) if row[0] else []


def _server_restrictions(portal_id, client_values):
    """Verified callers get their restrictions from the DB; the client value is ignored."""
    stored = _authorize_portal(portal_id)
    return client_values if stored is None else stored


def _portal_access_error(portal_id):
    try:
        _authorize_portal(portal_id)
    except AccessDenied as e:
        return jsonify({"error": str(e)}), 403
    return None


def init_db():
    con = get_con()

    # ── Permissions table ──────────────────────────────────────────────
    con.execute("""
        CREATE TABLE IF NOT EXISTS app_permissions (
            id      INTEGER PRIMARY KEY,
            config  VARCHAR
        )
    """)
    if con.execute("SELECT COUNT(*) FROM app_permissions").fetchone()[0] == 0:
        con.execute("INSERT INTO app_permissions VALUES (1, ?)", [json.dumps(DEFAULT_CONFIG)])

    # ── Audit logs table ───────────────────────────────────────────────
    con.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id      INTEGER,
            ts      TIMESTAMP,
            email   VARCHAR,
            name    VARCHAR,
            action  VARCHAR,
            details VARCHAR
        )
    """)

    # ── Portals table ──────────────────────────────────────────────────
    con.execute("""
        CREATE TABLE IF NOT EXISTS portals (
            id          VARCHAR PRIMARY KEY,
            name        VARCHAR,
            description VARCHAR,
            view_name   VARCHAR,
            config      VARCHAR,
            created_at  TIMESTAMP,
            is_active   BOOLEAN DEFAULT TRUE
        )
    """)

    # ── Portal access table ────────────────────────────────────────────
    con.execute("""
        CREATE TABLE IF NOT EXISTS portal_access (
            portal_id        VARCHAR,
            email            VARCHAR,
            restrict_values  VARCHAR,
            PRIMARY KEY (portal_id, email)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS kpi_inputs (
            id          INTEGER,
            ts          TIMESTAMP,
            portal_id   VARCHAR,
            period      VARCHAR,
            sheet_id    VARCHAR,
            brand       VARCHAR,
            category    VARCHAR,
            kpi         VARCHAR,
            target      VARCHAR,
            value       VARCHAR,
            remarks     VARCHAR,
            email       VARCHAR,
            name        VARCHAR
        )
    """)

    # ── Seed POS Sales portal if first boot ───────────────────────────
    if con.execute("SELECT COUNT(*) FROM portals").fetchone()[0] == 0:
        now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        con.execute(
            "INSERT INTO portals VALUES (?,?,?,?,?,?,?)",
            [
                'pos-sales',
                'POS Sales',
                'POS / AIL Sales Explorer — invoice line-item level data from Fabric',
                'ui.V_D365_SALES',
                json.dumps(POS_SALES_DEFAULT_CONFIG),
                now,
                True,
            ]
        )
        # Seed portal_access from existing brand permissions
        try:
            row = con.execute("SELECT config FROM app_permissions WHERE id=1").fetchone()
            if row:
                cfg = json.loads(row[0])
                for brand, users in cfg.get('brands', {}).items():
                    for email in users:
                        restrict = json.dumps([brand])
                        con.execute(
                            "INSERT OR IGNORE INTO portal_access VALUES (?,?,?)",
                            ['pos-sales', email.lower(), restrict]
                        )
        except Exception:
            pass

    if con.execute("SELECT COUNT(*) FROM portals WHERE id='fy27-kpi-tracker-pvh'").fetchone()[0] == 0:
        now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        con.execute(
            "INSERT INTO portals VALUES (?,?,?,?,?,?,?)",
            [
                'fy27-kpi-tracker-pvh',
                'FY27 KPI Tracker PVH',
                'Input portal for PVH FY27 KPI tracker values',
                'input.FY27_KPI_TRACKER_PVH',
                json.dumps({
                    "type": "kpi_input",
                    "template": "FY27_KPI_TRACKER_PVH",
                    "source_file": "FY27 KPI Tracker_PVH.xlsx",
                }),
                now,
                True,
            ]
        )

    # singleton — do not close


# ── Permissions endpoints ─────────────────────────────────────────────────

@app.route('/permissions', methods=['GET'])
def get_permissions():
    err = _require_admin(allow_unverified=True)
    if err: return err
    try:
        with _db_lock:
            con = get_con()
            row = con.execute("SELECT config FROM app_permissions WHERE id=1").fetchone()
        return jsonify(json.loads(row[0]) if row else DEFAULT_CONFIG)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/check-access', methods=['GET'])
def check_access():
    """
    Single endpoint the frontend calls at login to decide if a user is allowed in.
    Checks all three sources in order:
      1. app_permissions.admins  → allowed, is_admin=True
      2. app_permissions.brands  → allowed, brands=[...] (legacy)
      3. portal_access (any active portal) → allowed, is_admin=False
    Returns { allowed: bool, is_admin: bool, brands: [...] }
    """
    try:
        email = (g.get('user_email') or request.args.get('email', '')).strip().lower()
        if not email:
            return jsonify({"allowed": False}), 400

        with _db_lock:
            con = get_con()

            # Load legacy app_permissions config
            row = con.execute("SELECT config FROM app_permissions WHERE id=1").fetchone()
            cfg = json.loads(row[0]) if row else DEFAULT_CONFIG

            # 1. Admin check
            if any(a.lower() == email for a in cfg.get('admins', [])):
                return jsonify({"allowed": True, "is_admin": True, "brands": []})

            # 2. Legacy brand check
            brands = [b for b, users in cfg.get('brands', {}).items()
                      if any(u.lower() == email for u in users)]
            if brands:
                return jsonify({"allowed": True, "is_admin": False, "brands": brands})

            # 3. Portal access check
            hit = con.execute("""
                SELECT 1 FROM portal_access pa
                JOIN portals p ON p.id = pa.portal_id
                WHERE p.is_active=TRUE AND LOWER(pa.email)=?
                LIMIT 1
            """, [email]).fetchone()
            if hit:
                return jsonify({"allowed": True, "is_admin": False, "brands": []})

        return jsonify({"allowed": False})
    except Exception as e:
        return jsonify({"error": str(e), "allowed": False}), 500


@app.route('/permissions', methods=['POST'])
def save_permissions():
    err = _require_admin()
    if err: return err
    try:
        config = request.get_json()
        if not config:
            return jsonify({"error": "No data"}), 400
        config.pop('caller_email', None)  # strip control field before storing
        with _db_lock:
            con = get_con()
            con.execute("UPDATE app_permissions SET config=? WHERE id=1", [json.dumps(config)])
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Audit log endpoints ───────────────────────────────────────────────────

@app.route('/logs', methods=['POST'])
def insert_log():
    try:
        body = request.get_json()
        if not body:
            return jsonify({"error": "No data"}), 400
        log_email = g.get('user_email') or body.get('email', '')
        with _db_lock:
            con = get_con()
            next_id = con.execute("SELECT COALESCE(MAX(id),0)+1 FROM audit_logs").fetchone()[0]
            now     = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
            con.execute("INSERT INTO audit_logs VALUES (?,?,?,?,?,?)", [
                next_id, now,
                log_email, body.get('name', ''),
                body.get('action', ''), json.dumps(body.get('details', {})),
            ])
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/logs', methods=['GET'])
def get_logs():
    err = _require_admin(allow_unverified=True)
    if err: return err
    try:
        limit     = int(request.args.get('limit', 200))
        offset    = int(request.args.get('offset', 0))
        action    = request.args.get('action', '')
        email     = request.args.get('email', '')
        from_date = request.args.get('from_date', '')
        to_date   = request.args.get('to_date', '')

        conditions, params = [], []
        if action:
            conditions.append("action=?"); params.append(action)
        if email:
            conditions.append("LOWER(email) LIKE ?"); params.append(f'%{email.lower()}%')
        if from_date:
            conditions.append("ts>=?"); params.append(from_date + ' 00:00:00')
        if to_date:
            conditions.append("ts<=?"); params.append(to_date + ' 23:59:59')

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        with _db_lock:
            con   = get_con()
            total = con.execute(f"SELECT COUNT(*) FROM audit_logs {where}", params).fetchone()[0]
            rows  = con.execute(
                f"SELECT id,ts,email,name,action,details FROM audit_logs {where} "
                f"ORDER BY ts DESC LIMIT ? OFFSET ?",
                params + [limit, offset]
            ).fetchall()

        logs = [{
            "id": r[0], "ts": str(r[1]), "email": r[2], "name": r[3],
            "action": r[4], "details": json.loads(r[5]) if r[5] else {},
        } for r in rows]
        return jsonify({"logs": logs, "total": total})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/logs', methods=['DELETE'])
def clear_logs():
    err = _require_admin()
    if err: return err
    try:
        with _db_lock:
            get_con().execute("DELETE FROM audit_logs")
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Portal CRUD endpoints ─────────────────────────────────────────────────

@app.route('/kpi-template', methods=['GET'])
def get_kpi_template():
    """Return the FY27 KPI Tracker PVH input template."""
    try:
        portal_id = request.args.get('portal_id', 'fy27-kpi-tracker-pvh')
        err = _portal_access_error(portal_id)
        if err: return err
        portal = _load_portal(portal_id)
        if (portal.get('config') or {}).get('type') != 'kpi_input':
            return jsonify({"error": "Portal is not a KPI input portal"}), 400
        return jsonify({
            "portal_id": portal_id,
            "source_file": portal['config'].get('source_file'),
            "sheets": FY27_KPI_TRACKER_PVH_TEMPLATE,
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/kpi-inputs', methods=['GET'])
def get_kpi_inputs():
    """Return existing KPI targets for a month, keyed by template row."""
    try:
        portal_id = request.args.get('portal_id', 'fy27-kpi-tracker-pvh')
        err = _portal_access_error(portal_id)
        if err: return err
        period = _clean_kpi_month(request.args.get('period', ''))

        if not period:
            return jsonify({"error": "period is required"}), 400

        portal = _load_portal(portal_id)
        if (portal.get('config') or {}).get('type') != 'kpi_input':
            return jsonify({"error": "Portal is not a KPI input portal"}), 400

        key_map = _kpi_template_key_map()
        values = {}
        rows_loaded = 0

        with _FabConn() as conn:
            cursor = conn.cursor()
            cursor.execute(_kpi_existing_sql(), [period])
            for category, kpi, target, actual, brand, _load_run_date in cursor.fetchall():
                row_key = key_map.get(_kpi_value_key(brand, category, kpi))
                if row_key:
                    values[row_key] = {
                        "target": _format_kpi_number(target),
                        "actual": _format_kpi_number(actual),
                    }
                    rows_loaded += 1

        return jsonify({
            "status": "ok",
            "period": period,
            "values": values,
            "rows_loaded": rows_loaded,
            "table": "prd.DIM_UI_KPI_TRACKER_THCK",
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        print("KPI Fabric load failed:", traceback.format_exc(), flush=True)
        return jsonify({
            "error": str(e),
            "table": "prd.DIM_UI_KPI_TRACKER_THCK",
            "hint": "Could not read existing KPI targets from Fabric for the selected month.",
        }), 500


@app.route('/kpi-inputs', methods=['POST'])
def save_kpi_inputs():
    """Persist KPI input rows entered through an input portal."""
    try:
        body = request.get_json() or {}
        portal_id = body.get('portal_id', 'fy27-kpi-tracker-pvh')
        err = _portal_access_error(portal_id)
        if err: return err
        period = str(body.get('period', '')).strip()
        entries = body.get('entries') or []

        if not period:
            return jsonify({"error": "period is required"}), 400
        if not entries:
            return jsonify({"error": "entries are required"}), 400

        portal = _load_portal(portal_id)
        if (portal.get('config') or {}).get('type') != 'kpi_input':
            return jsonify({"error": "Portal is not a KPI input portal"}), 400

        load_run_date = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        rows = []
        null_targets = 0
        null_actuals = 0
        for entry in entries:
            target = _target_float(entry.get('target'))
            actual = _target_float(entry.get('actual'))
            if target is None:
                null_targets += 1
            if actual is None:
                null_actuals += 1
            rows.append([
                _clean_kpi_text(entry.get('category', '')),
                _clean_kpi_text(entry.get('kpi', '')),
                target,
                actual,
                _clean_kpi_text(entry.get('brand', '')),
                _clean_kpi_month(period),
                _clean_kpi_text(load_run_date),
            ])

        if not rows:
            return jsonify({"error": "No KPI rows to save"}), 400

        brands = sorted({row[4] for row in rows if row[4]})
        if not brands:
            return jsonify({"error": "No brands found in KPI rows"}), 400

        with _FabConn() as conn:
            conn.autocommit = True
            cursor = conn.cursor()
            brand_placeholders = ','.join(['?'] * len(brands))
            cursor.execute(
                f"""
                DELETE FROM prd.DIM_UI_KPI_TRACKER_THCK
                WHERE [MONTH] = ?
                  AND BRAND IN ({brand_placeholders})
                """,
                [_clean_kpi_month(period), *brands],
            )
            insert_sql = _kpi_insert_sql()
            try:
                cursor.fast_executemany = True
                cursor.executemany(insert_sql, rows)
            except Exception:
                cursor.fast_executemany = False
                for row in rows:
                    cursor.execute(insert_sql, row)
            cursor.execute(_kpi_verify_sql(), [load_run_date])
            verified = int(cursor.fetchone()[0])

        return jsonify({
            "status": "ok",
            "saved": len(rows),
            "skipped": 0,
            "null_targets": null_targets,
            "null_actuals": null_actuals,
            "verified": verified,
            "table": "prd.DIM_UI_KPI_TRACKER_THCK",
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        print("KPI Fabric insert failed:", traceback.format_exc(), flush=True)
        return jsonify({
            "error": str(e),
            "table": "prd.DIM_UI_KPI_TRACKER_THCK",
            "hint": "Check Fabric schema/table name, INSERT permission, ODBC credentials, and that CUBEJS_DB_NAME points to the warehouse containing the table.",
        }), 500


def _sync_portal_access(con, portal_id, access_list):
    """Replace all portal_access rows for portal_id with the given list."""
    con.execute("DELETE FROM portal_access WHERE portal_id=?", [portal_id])
    for entry in (access_list or []):
        email  = entry.get('email', '').strip().lower()
        values = entry.get('restrict_values', [])
        if email:
            con.execute(
                "INSERT INTO portal_access VALUES (?,?,?)",
                [portal_id, email, json.dumps(values)]
            )


@app.route('/portals/column-values', methods=['GET'])
def portal_column_values():
    """Get distinct values for any column in any Fabric view.
    Used by the portal wizard before a portal_id exists.
    Params: view (e.g. ui.V_MY_VIEW), column (e.g. BRAND)
    """
    err = _require_admin(allow_unverified=True)
    if err: return err
    try:
        view   = request.args.get('view',   '').strip()
        column = request.args.get('column', '').strip()
        if not view or not column:
            return jsonify({"values": []})
        if ']' in column:
            return jsonify({"error": "invalid column"}), 400
        if not _valid_view_name(view):
            return jsonify({"error": "view must be schema.ViewName format"}), 400
        with _FabConn() as conn:
            rows = conn.execute(f"""
                SELECT DISTINCT CAST([{column}] AS NVARCHAR(500)) AS val
                FROM {view}
                WHERE [{column}] IS NOT NULL
                  AND CAST([{column}] AS NVARCHAR(500)) != N''
                ORDER BY val
            """).fetchall()
        return jsonify({"values": [r[0] for r in rows]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals', methods=['GET'])
def list_portals():
    """List all portals (admin use)."""
    err = _require_admin(allow_unverified=True)
    if err: return err
    try:
        with _db_lock:
            con  = get_con()
            rows = con.execute("""
                SELECT p.id, p.name, p.description, p.view_name, p.config,
                       p.created_at, p.is_active, COUNT(pa.email) AS user_count
                FROM portals p
                LEFT JOIN portal_access pa ON pa.portal_id = p.id
                GROUP BY p.id, p.name, p.description, p.view_name, p.config, p.created_at, p.is_active
                ORDER BY p.created_at
            """).fetchall()
            portals = []
            for r in rows:
                cfg = json.loads(r[4])
                portals.append({
                    "id": r[0], "name": r[1], "description": r[2],
                    "view_name": r[3], "config": cfg,
                    "created_at": str(r[5]), "is_active": r[6],
                    "user_count": r[7],
                    "restrict_col": cfg.get("restrict_col") or "",
                    "restrict_cols": _portal_restrict_cols(cfg),
                })
        return jsonify({"portals": portals})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals', methods=['POST'])
def create_portal():
    """Create a new portal."""
    err = _require_admin()
    if err: return err
    try:
        body = request.get_json() or {}
        name = body.get('name', '').strip()
        if not name or not body.get('view_name'):
            return jsonify({"error": "name and view_name are required"}), 400
        if not _valid_view_name(body['view_name']):
            return jsonify({"error": "view_name must be schema.ViewName format"}), 400

        # Auto-generate slug from name if not provided
        pid = body.get('id', '').strip().lower().replace(' ', '-')
        if not pid:
            pid = re.sub(r'[^a-z0-9-]', '', name.lower().replace(' ', '-'))
        if not pid:
            pid = 'portal-' + datetime.utcnow().strftime('%Y%m%d%H%M%S')

        now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        with _db_lock:
            con = get_con()
            # Ensure unique id
            base, suffix = pid, 0
            while con.execute("SELECT 1 FROM portals WHERE id=?", [pid]).fetchone():
                suffix += 1
                pid = f"{base}-{suffix}"
            con.execute("INSERT INTO portals VALUES (?,?,?,?,?,?,?)", [
                pid, name, body.get('description', ''),
                body['view_name'], json.dumps(body.get('config', {})),
                now, True,
            ])
            _sync_portal_access(con, pid, body.get('access', []))
        return jsonify({"status": "ok", "id": pid})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals/<portal_id>', methods=['PUT', 'PATCH'])
def update_portal(portal_id):
    """Update portal fields.
    PUT  — full update (name, description, view_name, config).
    PATCH — partial update; currently supports toggling is_active.
    """
    err = _require_admin()
    if err: return err
    try:
        body = request.get_json() or {}
        with _db_lock:
            con = get_con()
            if request.method == 'PUT':
                con.execute(
                    "UPDATE portals SET name=?, description=?, view_name=?, config=? WHERE id=?",
                    [
                        body.get('name', ''), body.get('description', ''),
                        body.get('view_name', ''), json.dumps(body.get('config', {})),
                        portal_id,
                    ]
                )
                if 'access' in body:
                    _sync_portal_access(con, portal_id, body['access'])
            else:  # PATCH
                if 'is_active' in body:
                    con.execute(
                        "UPDATE portals SET is_active=? WHERE id=?",
                        [bool(body['is_active']), portal_id]
                    )
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals/<portal_id>', methods=['DELETE'])
def delete_portal(portal_id):
    """Delete a portal.
    ?permanent=true  — hard-delete the row + all portal_access rows.
    (default)        — soft-delete: sets is_active=FALSE.
    """
    err = _require_admin()
    if err: return err
    try:
        permanent = request.args.get('permanent', '').lower() in ('1', 'true', 'yes')
        with _db_lock:
            con = get_con()
            if permanent:
                con.execute("DELETE FROM portal_access WHERE portal_id=?", [portal_id])
                con.execute("DELETE FROM portals WHERE id=?", [portal_id])
            else:
                con.execute("UPDATE portals SET is_active=FALSE WHERE id=?", [portal_id])
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals/<portal_id>/restrict-values', methods=['GET'])
def portal_restrict_values(portal_id):
    """Return distinct values for configured restriction columns."""
    err = _require_admin(allow_unverified=True)
    if err: return err
    try:
        portal      = _load_portal(portal_id)
        config      = portal['config']
        restrict_cols = _portal_restrict_cols(config)
        requested_col = request.args.get('column', '').strip().upper()
        if requested_col:
            restrict_cols = [c for c in restrict_cols if c == requested_col]
        if not restrict_cols:
            return jsonify({"values": [], "values_by_column": {}, "columns": []})

        view_name = portal['view_name']
        real_names = _portal_allowed_cols(config).names
        values_by_column = {}
        with _FabConn() as conn:
            for restrict_col in restrict_cols:
                rc = real_names.get(restrict_col, restrict_col)
                rows = conn.execute(f"""
                    SELECT DISTINCT CAST([{rc}] AS NVARCHAR(500)) AS val
                    FROM {view_name}
                    WHERE [{rc}] IS NOT NULL
                      AND CAST([{rc}] AS NVARCHAR(500)) != N''
                    ORDER BY val
                """).fetchall()
                values_by_column[restrict_col] = [r[0] for r in rows]
        first_col = restrict_cols[0] if restrict_cols else ""
        return jsonify({
            "values": values_by_column.get(first_col, []),
            "values_by_column": values_by_column,
            "columns": restrict_cols,
            "column": first_col,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals/<portal_id>/discover', methods=['GET'])
def discover_columns(portal_id):
    """Auto-detect columns from a Fabric view."""
    err = _require_admin(allow_unverified=True)
    if err: return err
    try:
        view = request.args.get('view', '').strip()
        if not view or not _valid_view_name(view):
            return jsonify({"error": "view must be schema.ViewName format"}), 400

        NUMERIC_TYPES = {-7, -6, -5, 2, 3, 4, 5, 6, 7, 8}  # pyodbc SQL type codes for numeric
        with _FabConn() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT TOP 0 * FROM {view}")
            columns = [{
                "key":      d[0],
                "label":    d[0].replace("_", " ").title(),
                "show":     True,
                "currency": False,
                "is_numeric": d[1] in NUMERIC_TYPES,
                "aggregate": "sum" if d[1] in NUMERIC_TYPES else "group",
                "filter":   "dropdown" if d[1] not in NUMERIC_TYPES else "none",
                "type":     "dropdown" if d[1] not in NUMERIC_TYPES else "none",
                "group":    "Other",
            } for d in cursor.description]
        return jsonify({"columns": columns})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/my-portals', methods=['GET'])
def my_portals():
    """Return portals accessible to a user (admins get all)."""
    try:
        email = (g.get('user_email') or request.args.get('email', '')).strip().lower()
        if not email:
            return jsonify({"error": "email required"}), 400

        with _db_lock:
            con = get_con()

            # Check if admin
            row = con.execute("SELECT config FROM app_permissions WHERE id=1").fetchone()
            cfg = json.loads(row[0]) if row else DEFAULT_CONFIG
            is_admin = any(a.lower() == email for a in cfg.get('admins', []))

            if is_admin:
                rows = con.execute(
                    "SELECT id, name, description, view_name, config FROM portals WHERE is_active=TRUE ORDER BY created_at"
                ).fetchall()
                portals = [{
                    "id": r[0], "name": r[1], "description": r[2],
                    "view_name": r[3], "config": json.loads(r[4]),
                    "restrict_values": [],
                    "is_admin": True,
                } for r in rows]
            else:
                rows = con.execute("""
                    SELECT p.id, p.name, p.description, p.view_name, p.config, pa.restrict_values
                    FROM portals p
                    JOIN portal_access pa ON pa.portal_id = p.id
                    WHERE p.is_active=TRUE AND LOWER(pa.email)=?
                    ORDER BY p.created_at
                """, [email]).fetchall()
                portals = [{
                    "id": r[0], "name": r[1], "description": r[2],
                    "view_name": r[3], "config": json.loads(r[4]),
                    "restrict_values": json.loads(r[5]) if r[5] else [],
                    "is_admin": False,
                } for r in rows]

        return jsonify({"portals": portals})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals/<portal_id>/access', methods=['GET'])
def get_portal_access(portal_id):
    """List all users with access to a portal."""
    err = _require_admin(allow_unverified=True)
    if err: return err
    try:
        with _db_lock:
            rows = get_con().execute(
                "SELECT email, restrict_values FROM portal_access WHERE portal_id=? ORDER BY email",
                [portal_id]
            ).fetchall()
        return jsonify({"access": [
            {"email": r[0], "restrict_values": json.loads(r[1]) if r[1] else []}
            for r in rows
        ]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals/<portal_id>/access', methods=['POST'])
def set_portal_access(portal_id):
    """Add or update a user's access to a portal."""
    err = _require_admin()
    if err: return err
    try:
        body   = request.get_json() or {}
        email  = body.get('email', '').strip().lower()
        values = body.get('restrict_values', [])
        if not email:
            return jsonify({"error": "email required"}), 400

        with _db_lock:
            con = get_con()
            existing = con.execute(
                "SELECT email FROM portal_access WHERE portal_id=? AND LOWER(email)=?",
                [portal_id, email]
            ).fetchone()
            if existing:
                con.execute(
                    "UPDATE portal_access SET restrict_values=? WHERE portal_id=? AND LOWER(email)=?",
                    [json.dumps(values), portal_id, email]
                )
            else:
                con.execute(
                    "INSERT INTO portal_access VALUES (?,?,?)",
                    [portal_id, email, json.dumps(values)]
                )
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/portals/<portal_id>/access/<path:email>', methods=['DELETE'])
def remove_portal_access(portal_id, email):
    """Remove a user from a portal."""
    err = _require_admin()
    if err: return err
    try:
        with _db_lock:
            get_con().execute(
                "DELETE FROM portal_access WHERE portal_id=? AND LOWER(email)=?",
                [portal_id, email.lower()]
            )
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Fabric data endpoints (portal-aware) ──────────────────────────────────

@app.route('/data/load', methods=['POST'])
def data_load():
    """
    Preview — returns up to 50 000 rows from a portal's Fabric view.
    Body: { portal_id, from_date, to_date, filters, text_filters,
            restrict_values, limit, count_only }
    """
    try:
        body            = request.get_json() or {}
        portal_id       = body.get('portal_id', 'pos-sales')
        from_date       = body.get('from_date', '')
        to_date         = body.get('to_date', '')
        filters         = body.get('filters', {})
        text_filters    = body.get('text_filters', {})
        restrict_values = _server_restrictions(portal_id, body.get('restrict_values', []))
        limit           = min(int(body.get('limit', 50_000)), 100_000)
        count_only      = body.get('count_only', False)
        include_count   = body.get('include_count', False)

        portal      = _load_portal(portal_id)
        config      = portal['config']
        view_name   = portal['view_name']
        date_col    = config.get('date_col')
        if date_col and (not from_date or not to_date):
            return jsonify({'error': 'from_date and to_date required'}), 400
        restrict_cols = _portal_restrict_cols(config)
        restrict_map = _normalize_restrictions(config, restrict_values)
        allowed_cols = _portal_allowed_cols(config)

        where = _build_where(
            from_date, to_date, filters, text_filters,
            restrict_cols, restrict_map, date_col, allowed_cols
        )
        with _FabConn() as conn:
            if count_only:
                row = conn.execute(_portal_count_sql(config, view_name, where)).fetchone()
                return jsonify({'count': row[0]})

            sql = _portal_select_sql(config, view_name, where, limit=limit)
            df = pd.read_sql(sql, conn)

            total_count = None
            if include_count:
                row = conn.execute(_portal_count_sql(config, view_name, where)).fetchone()
                total_count = row[0]

        real_date = allowed_cols.names.get((date_col or '').upper(), date_col or '')
        if real_date and real_date in df.columns:
            df[real_date] = df[real_date].astype(str)
        df = df.fillna('')

        resp = {'data': df.to_dict('records')}
        if total_count is not None:
            resp['count'] = total_count
        return jsonify(resp)

    except AccessDenied as e:
        return jsonify({'error': str(e)}), 403
    except BadInput as e:
        return jsonify({'error': str(e)}), 400
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        print("Data load failed:", traceback.format_exc(), flush=True)
        return jsonify({'error': str(e)}), 500


@app.route('/data/values', methods=['GET'])
def data_values():
    """
    Distinct values for one column — powers dropdown filters.
    Params: portal_id, column, from_date, to_date, restrict_values (repeatable)
    """
    try:
        portal_id       = request.args.get('portal_id', 'pos-sales')
        column          = request.args.get('column', '').strip().upper()
        from_date       = request.args.get('from_date', '')
        to_date         = request.args.get('to_date', '')
        restrict_values = request.args.getlist('restrict_value')
        restrict_values_json = request.args.get('restrict_values', '')
        if restrict_values_json:
            restrict_values = _parse_restrict_json(restrict_values_json)
        restrict_values = _server_restrictions(portal_id, restrict_values)

        portal      = _load_portal(portal_id)
        config      = portal['config']
        view_name   = portal['view_name']
        date_col    = config.get('date_col')
        restrict_cols = _portal_restrict_cols(config)
        restrict_map = _normalize_restrictions(config, restrict_values)
        allowed_cols = _portal_allowed_cols(config)

        if column not in allowed_cols:
            return jsonify({'error': f'Column not allowed: {column}'}), 400
        column = allowed_cols.names.get(column, column)

        where = _build_where(
            from_date, to_date, {}, {},
            restrict_cols, restrict_map, date_col, allowed_cols
        )
        with _FabConn() as conn:
            rows = conn.execute(f"""
                SELECT DISTINCT CAST([{column}] AS NVARCHAR(500)) AS val
                FROM {view_name}
                WHERE {where}
                  AND [{column}] IS NOT NULL
                  AND CAST([{column}] AS NVARCHAR(500)) != N''
                ORDER BY val
            """).fetchall()

            blank_cnt = conn.execute(f"""
                SELECT COUNT(*) FROM {view_name}
                WHERE {where}
                  AND ([{column}] IS NULL OR CAST([{column}] AS NVARCHAR(500)) = N'')
            """).fetchone()[0]

        return jsonify({'values': [r[0] for r in rows], 'has_blank': blank_cnt > 0})

    except AccessDenied as e:
        return jsonify({'error': str(e)}), 403
    except BadInput as e:
        return jsonify({'error': str(e)}), 400
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        print("Data values failed:", traceback.format_exc(), flush=True)
        return jsonify({'error': str(e)}), 500


def _export_context(args):
    portal_id = args.get('portal_id', 'pos-sales')
    from_date = args.get('from_date', '').strip()
    to_date = args.get('to_date', '').strip()
    restrict_values = args.getlist('restrict_value')
    restrict_values_json = args.get('restrict_values', '')
    if restrict_values_json:
        try:
            restrict_values = json.loads(restrict_values_json)
        except json.JSONDecodeError:
            raise ValueError('Invalid restrict_values JSON')
    restrict_values = _server_restrictions(portal_id, restrict_values)

    portal = _load_portal(portal_id)
    config = portal['config']
    view_name = portal['view_name']
    date_col = config.get('date_col')
    if date_col and (not from_date or not to_date):
        raise ValueError('from_date and to_date required')

    restrict_cols = _portal_restrict_cols(config)
    restrict_map = _normalize_restrictions(config, restrict_values)
    allowed_cols = _portal_allowed_cols(config)

    filters, text_filters = {}, {}
    for col, orig in allowed_cols.names.items():
        values = args.getlist(f'fd_{orig}') or args.getlist(f'fd_{col}')
        if values:
            filters[col] = values
        val = (args.get(f'ft_{orig}') or args.get(f'ft_{col}') or '').strip()
        if val:
            text_filters[col] = val

    where = _build_where(
        from_date, to_date, filters, text_filters,
        restrict_cols, restrict_map, date_col, allowed_cols
    )
    file_stem = f'{portal_id}_{from_date}_to_{to_date}'
    return {
        'portal_id': portal_id,
        'file_stem': file_stem,
        'headers': _portal_export_headers(config),
        'sql': _portal_select_sql(config, view_name, where),
    }


def _zip_settings():
    if EXPORT_ZIP_COMPRESSION in ('stored', 'none', 'off', 'false', '0'):
        return {'compression': zipfile.ZIP_STORED}
    return {
        'compression': zipfile.ZIP_DEFLATED,
        'compresslevel': min(EXPORT_ZIP_COMPRESSLEVEL, 9),
    }


def _open_csv_part(zf, ctx, part):
    raw = zf.open(f"{ctx['file_stem']}_part{part}.csv", 'w', force_zip64=True)
    text = io.TextIOWrapper(raw, encoding='utf-8', newline='', write_through=False)
    writer = csv.writer(text, quoting=csv.QUOTE_ALL, lineterminator='\n')
    writer.writerow(ctx['headers'])
    return text, writer


def _write_cursor_to_zip(cursor, export_id, ctx, tmp_path):
    total_rows = 0
    part = 1
    row_count = 0
    csv_out = None

    with zipfile.ZipFile(tmp_path, 'w', allowZip64=True, **_zip_settings()) as zf:
        try:
            csv_out, writer = _open_csv_part(zf, ctx, part)
            while True:
                _export_check_alive(export_id)
                batch = cursor.fetchmany(EXPORT_FETCH_BATCH_SIZE)
                if not batch:
                    break

                writer.writerows(_clean_csv_row(row) for row in batch)
                row_count += len(batch)
                total_rows += len(batch)
                _set_export_progress(export_id, status='extracting', rows=total_rows, files=part)

                if row_count >= EXPORT_ROWS_PER_FILE:
                    csv_out.close()
                    csv_out = None
                    part += 1
                    row_count = 0
                    _set_export_progress(export_id, status='extracting', rows=total_rows, files=part)
                    csv_out, writer = _open_csv_part(zf, ctx, part)
        finally:
            if csv_out is not None and not csv_out.closed:
                csv_out.close()

    return total_rows, part


def _write_export_zip(export_id, ctx):
    tmp_path = None
    # Exports can run for minutes, so they use their own connection instead of a
    # pooled one, and are capped so they cannot starve interactive requests.
    with _export_progress_lock:
        _export_waiting.append(export_id)
    _set_export_progress(export_id, status='waiting', rows=0, files=0)
    try:
        while not _export_slots.acquire(timeout=2):
            _export_check_alive(export_id, waiting=True)
    except ExportCancelled:
        with _export_progress_lock:
            if export_id in _export_waiting:
                _export_waiting.remove(export_id)
        raise
    with _export_progress_lock:
        if export_id in _export_waiting:
            _export_waiting.remove(export_id)
    try:
        _export_check_alive(export_id)
        conn = _fab_conn()
        try:
            cursor = conn.cursor()
            cursor.arraysize = EXPORT_FETCH_BATCH_SIZE
            _set_export_progress(export_id, status='querying', rows=0, files=0)
            cursor.execute(ctx['sql'])
            _set_export_progress(export_id, status='extracting', rows=0, files=1)

            with tempfile.NamedTemporaryFile(prefix=f"{ctx['portal_id']}_", suffix='.zip',
                                             dir=EXPORT_TMP_DIR, delete=False) as tmp:
                tmp_path = tmp.name

            try:
                total_rows, part = _write_cursor_to_zip(cursor, export_id, ctx, tmp_path)
            except Exception:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
                raise
        finally:
            try:
                conn.close()
            except Exception:
                pass
    finally:
        _export_slots.release()

    return tmp_path, total_rows, part


def _run_export_job(export_id, ctx):
    try:
        _set_export_progress(export_id, status='starting', rows=0, files=0, portal_id=ctx['portal_id'])
        tmp_path, rows, files = _write_export_zip(export_id, ctx)
        _set_export_progress(
            export_id,
            status='ready',
            rows=rows,
            files=files,
            path=tmp_path,
            filename=f"{ctx['file_stem']}.zip",
        )
    except ExportCancelled as e:
        _set_export_progress(export_id, status='cancelled', error=f'Export {e}')
    except Exception as e:
        _set_export_progress(export_id, status='failed', error=str(e))
        print("Export job failed:", traceback.format_exc(), flush=True)
    finally:
        with _export_progress_lock:
            _export_cancelled.discard(export_id)


@app.route('/export/start', methods=['GET'])
def export_start():
    try:
        export_id = request.args.get('export_id', '').strip()
        if not export_id:
            return jsonify({'error': 'export_id is required'}), 400
        ctx = _export_context(request.args)
        owner = g.get('user_email')
        with _export_progress_lock:
            # A repeat click on the same portal replaces this user's earlier export that is still
            # waiting in the queue. Running exports, and exports for other portals, are left alone.
            if owner:
                for eid, st in _export_progress.items():
                    if (eid != export_id and st.get('owner') == owner
                            and st.get('portal_id') == ctx['portal_id']
                            and st.get('status') in ('queued', 'waiting')):
                        _export_cancelled.add(eid)
            if len(_export_waiting) >= 25:
                return jsonify({'error': 'The export queue is full right now. Please try again in a few minutes.'}), 429
        _set_export_progress(export_id, status='queued', rows=0, files=0, portal_id=ctx['portal_id'],
                             owner=owner, last_poll=time.time())
        worker = _threading.Thread(target=_run_export_job, args=(export_id, ctx), daemon=True)
        worker.start()
        return jsonify({'status': 'queued', 'export_id': export_id})
    except AccessDenied as e:
        return jsonify({'error': str(e)}), 403
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        _set_export_progress(request.args.get('export_id', '').strip(), status='failed', error=str(e))
        print("Export start failed:", traceback.format_exc(), flush=True)
        return jsonify({'error': str(e)}), 500


@app.route('/export/cancel', methods=['POST', 'GET'])
def export_cancel():
    export_id = request.args.get('export_id', '').strip()
    if not export_id:
        return jsonify({'error': 'export_id is required'}), 400
    with _export_progress_lock:
        status = _export_progress.get(export_id)
        if not status:
            return jsonify({'status': 'unknown'})
        if status.get('owner') and g.get('user_email') != status['owner']:
            return jsonify({'error': 'This export belongs to another user'}), 403
        st = status.get('status')
        if st in _EXPORT_ACTIVE:
            _export_cancelled.add(export_id)
        path = status.get('path') if st == 'ready' else None
        if st == 'ready':
            _export_progress.pop(export_id, None)
    if path:
        try:
            os.remove(path)
        except Exception:
            pass
    return jsonify({'status': 'cancelled'})


@app.route('/export/file', methods=['GET'])
def export_file():
    export_id = request.args.get('export_id', '').strip()
    if not export_id:
        return jsonify({'error': 'export_id is required'}), 400
    with _export_progress_lock:
        status = dict(_export_progress.get(export_id, {}))
    if status.get('owner') and g.get('user_email') != status['owner']:
        return jsonify({'error': 'This export belongs to another user'}), 403
    if status.get('status') != 'ready':
        return jsonify({'error': 'export is not ready', 'status': status.get('status', 'unknown')}), 409
    path = status.get('path')
    if not path or not os.path.exists(path):
        return jsonify({'error': 'export file is missing'}), 404

    return _zip_response(path, status.get('filename', f'{export_id}.zip'), export_id)


def _zip_response(path, filename, export_id):
    """Stream a finished export zip, then delete it and its progress entry.

    send_file + call_on_close never fires under gunicorn (direct passthrough),
    which leaked every zip until the next restart.
    """
    size = os.path.getsize(path)
    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', filename)

    def stream():
        try:
            with open(path, 'rb') as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception:
                pass
            with _export_progress_lock:
                _export_progress.pop(export_id, None)

    return Response(stream(), mimetype='application/zip', headers={
        'Content-Disposition': f'attachment; filename="{safe_name}"',
        'Content-Length': str(size),
        'Cache-Control': 'no-store',
    })


@app.route('/export/status', methods=['GET'])
def export_status():
    export_id = request.args.get('export_id', '').strip()
    if not export_id:
        return jsonify({'error': 'export_id is required'}), 400
    with _export_progress_lock:
        status = dict(_export_progress.get(export_id, {}))
    if not status:
        return jsonify({'status': 'unknown', 'rows': 0, 'files': 0})
    if status.get('owner') and g.get('user_email') != status['owner']:
        return jsonify({'error': 'This export belongs to another user'}), 403
    with _export_progress_lock:
        if export_id in _export_progress:
            _export_progress[export_id]['last_poll'] = time.time()
    status.pop('path', None)
    status.pop('owner', None)
    status.pop('last_poll', None)
    if status.get('status') == 'waiting':
        with _export_progress_lock:
            try:
                status['queue_pos'] = _export_waiting.index(export_id) + 1
            except ValueError:
                status['queue_pos'] = 0
    return jsonify(status)


init_db()


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5001)
