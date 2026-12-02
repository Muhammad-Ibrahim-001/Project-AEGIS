"""
==============================================================================
DL3004 DWBI Final Project: Bronze Staging Lakehouse Ingestion Engine
Work Package: WP1 (Ingestion & Bronze Lakehouse Lead)
Platform:     Databricks Serverless Compute / Apache Spark / Delta Lake
Catalog:      Unity Catalog (`dwbi_catalog.bronze_staging`)
==============================================================================

This module ALWAYS fetches raw data directly from the original federal sources
unless explicit local file paths are supplied via `source_path` / `custom_sources`,
and supports incremental sliding-window ingestion backed by Unity Catalog
watermarks (`dwbi_catalog.bronze_staging.ingestion_watermarks`):

  1. EIA-860 (.zip -> Excel): Plant Master, Generator Inventory (Operable + Retired),
     and EnviroAssoc (dynamic Row 2 headers) across 2023-2024+
  2. EIA-923 (.zip -> Excel): Monthly Generation & Fuel Data (dynamic Row 6 headers)
  3. EIA-930 (.csv): Hourly Grid Telemetry (`Jan_Jun` & `Jul_Dec`) across 2023-2024+
  4. EPA CAMPD (REST JSON API): Chunked multi-state hourly CEMS over [window_start, window_end]
  5. EPA-EIA Crosswalk (.csv): Official Boiler-to-Generator Crosswalk
  6. NOAA ISD (.csv & .gz / NWS API): US Station History + 12-station hourly observations

Every ingested record receives immutable Bronze lineage columns:
  - `_batch_id`
  - `_source_file`
  - `_ingested_at`
"""

import csv
import gzip
import io
import json
import os
import re
import sys
import time
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

import requests

# Add 03_ETL to path for config module discovery
try:
    MODULE_DIR = Path(__file__).resolve().parent
    PROJECT_ROOT = MODULE_DIR.parent if MODULE_DIR.name == "03_ETL" else MODULE_DIR
except NameError:
    MODULE_DIR = Path.cwd() if Path.cwd().name == "03_ETL" else Path.cwd() / "03_ETL"
    PROJECT_ROOT = MODULE_DIR.parent if MODULE_DIR.name == "03_ETL" else MODULE_DIR

if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    import config
except ImportError:
    from . import config  # Fallback for relative package imports


# In-memory execution audit and watermark trackers (for unit tests / offline parity)
RUN_LOG_HISTORY: List[Dict[str, Any]] = []
WATERMARK_STORE: Dict[str, Dict[str, Any]] = {}

DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Project-AEGIS-Bronze/3.0"
# Public web-client API key used by campd.epa.gov when CAMPD_API_KEY/EPA_API_KEY env is unset
_DEFAULT_CAMPD_CLIENT_KEY = "KzaPdgeUgdnuuqCcanmoXKnVuiyYAHKFcmqNrd3u"

WINDOW_CFG = getattr(config, "INGESTION_WINDOW_CONFIG", {})
DEFAULT_YEARS: List[int] = list(WINDOW_CFG.get("INITIAL_BACKFILL_YEARS", [2023, 2024]))
DEFAULT_TARGET_YEAR: int = DEFAULT_YEARS[0]
DEFAULT_WINDOW_START: str = WINDOW_CFG.get("INITIAL_WINDOW_START", "2023-01-01")
DEFAULT_WINDOW_END: str = WINDOW_CFG.get("INITIAL_WINDOW_END", "2023-01-31")
DEFAULT_NOAA_WINDOW_END: str = WINDOW_CFG.get("NOAA_INITIAL_WINDOW_END", "2023-12-31")
DEFAULT_WINDOW_STEP_DAYS: int = int(WINDOW_CFG.get("WINDOW_STEP_DAYS", 30))

DEFAULT_EPA_STATES: List[str] = [
    s.strip().upper()
    for s in os.environ.get(
        "EPA_STATES",
        ",".join(WINDOW_CFG.get("TARGET_EPA_STATES", ["AL", "TX", "PA", "OH"])),
    ).split(",")
    if s.strip()
]
DEFAULT_NOAA_ICAOS: List[str] = list(
    WINDOW_CFG.get(
        "TARGET_NOAA_ICAOS",
        ["KMOB", "KDFW", "KIAH", "KPIT", "KCMH", "KLAX", "KMIA", "KORD", "KIND", "KJFK", "KCLT", "KATL"],
    )
)
# Fallback USAF/WBAN/ICAO/State list if station history is not yet loaded
FALLBACK_NOAA_STATIONS: List[Tuple[str, str, str, str]] = [
    ("722230", "13894", "KMOB", "AL"),
    ("722590", "03927", "KDFW", "TX"),
    ("722430", "12960", "KIAH", "TX"),
    ("725200", "94823", "KPIT", "PA"),
    ("724280", "14821", "KCMH", "OH"),
    ("722950", "23174", "KLAX", "CA"),
    ("722020", "12839", "KMIA", "FL"),
    ("725300", "94846", "KORD", "IL"),
    ("724380", "93819", "KIND", "IN"),
    ("744860", "94789", "KJFK", "NY"),
    ("723140", "13881", "KCLT", "NC"),
    ("722190", "13874", "KATL", "GA"),
]


def resolve_repo_path(file_path: Union[str, Path]) -> str:
    """Resolves relative repository paths across local and Databricks runs."""
    if not file_path:
        return ""
    p = Path(file_path)
    if p.is_absolute() and p.exists():
        return str(p)
    if p.exists():
        return str(p)
    for base in (PROJECT_ROOT, MODULE_DIR, Path.cwd().parent):
        try:
            cand = (base / p).resolve()
            if cand.exists():
                return str(cand)
        except Exception:
            continue
    return str(file_path)


# ==============================================================================
# 1. HELPER FUNCTIONS: HEADER DISCOVERY, COLUMN CLEANING & LINEAGE METADATA
# ==============================================================================

def generate_batch_id(prefix: str = "BATCH_BRONZE") -> str:
    """Generates a unique, timestamped batch ID for pipeline traceability."""
    now_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    rand_suffix = uuid.uuid4().hex[:6]
    return f"{prefix}_{now_str}_{rand_suffix}"


def clean_column_name(name: Any) -> str:
    """
    Sanitizes raw column names into Delta Lake / Parquet-compliant identifiers:
    - Replaces non-alphanumeric characters (whitespace, newlines, punctuation) with underscores.
    - Strips leading/trailing underscores, collapses repeats, and converts to lowercase.
    """
    if name is None or str(name).strip() == "":
        return "unnamed_column"
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(name).strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        return "unnamed_column"
    if cleaned[0].isdigit():
        cleaned = f"col_{cleaned}"
    return cleaned.lower()


def _find_header_row_in_rows(
    rows: Sequence[Sequence[Any]],
    scan_keys: Optional[List[str]] = None,
    max_scan_rows: int = 25,
) -> Tuple[int, List[str]]:
    """
    Shared dynamic header discovery across CSV and Excel row sequences.
    Scans the first `max_scan_rows` rows for identifier tokens such as 'Plant Code' or 'Plant Id'.
    """
    if not rows:
        return 0, []
    keys = [k.strip().lower() for k in (scan_keys or ["plant code", "plant id", "utility_id", "orispl"])]
    for idx, row in enumerate(rows[:max_scan_rows]):
        row_str = " ".join(str(cell).strip().lower() for cell in row if cell is not None)
        if any(key in row_str for key in keys):
            return idx, [clean_column_name(c) for c in row]
    return 0, [clean_column_name(c) for c in rows[0]]


def find_header_row_csv(
    lines_or_path: Any,
    scan_keys: Optional[List[str]] = None,
    max_scan_rows: int = 25,
) -> Tuple[int, List[str]]:
    """Dynamically discovers the header row in CSV content or file path."""
    resolved_path = resolve_repo_path(lines_or_path) if isinstance(lines_or_path, (str, Path)) else None
    if resolved_path and os.path.exists(resolved_path):
        with open(resolved_path, "r", encoding="utf-8-sig", errors="ignore") as f:
            reader = list(csv.reader(f))
    elif isinstance(lines_or_path, list):
        if lines_or_path and isinstance(lines_or_path[0], list):
            reader = lines_or_path
        else:
            reader = list(csv.reader(lines_or_path))
    else:
        reader = []

    return _find_header_row_in_rows(reader, scan_keys=scan_keys, max_scan_rows=max_scan_rows)


def _build_bronze_records(
    headers: List[str],
    data_rows: Sequence[Sequence[Any]],
    source_filename: str,
    batch_id: str,
    extra_aliases_fn=None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Converts aligned data rows into Bronze dictionaries with lineage metadata."""
    now_iso = datetime.now(timezone.utc).isoformat()
    unique_headers: List[str] = []
    seen_cols: Dict[str, int] = {}
    for col in headers:
        count = seen_cols.get(col, 0)
        seen_cols[col] = count + 1
        unique_headers.append(col if count == 0 else f"{col}_{count}")

    records: List[Dict[str, Any]] = []
    alias_keys: List[str] = []

    for row in data_rows:
        if not any(cell is not None and str(cell).strip() != "" for cell in row):
            continue
        record: Dict[str, Any] = {}
        for idx, col_name in enumerate(unique_headers):
            val = row[idx] if idx < len(row) else ""
            record[col_name] = "" if val is None else str(val).strip()
        if extra_aliases_fn is not None:
            aliases = extra_aliases_fn(record)
            for k, v in aliases.items():
                if k not in record or record[k] == "":
                    record[k] = v
                if k not in alias_keys:
                    alias_keys.append(k)
        record["_batch_id"] = batch_id
        record["_source_file"] = source_filename
        record["_ingested_at"] = now_iso
        records.append(record)

    all_headers = unique_headers + [k for k in alias_keys if k not in unique_headers] + [
        "_batch_id",
        "_source_file",
        "_ingested_at",
    ]
    return all_headers, records


# ==============================================================================
# 2. INCREMENTAL SLIDING-WINDOW & WATERMARK MANAGEMENT
# ==============================================================================

def get_watermark(source_key: str, spark_session=None) -> Optional[Dict[str, Any]]:
    """Retrieves the stored high-watermark for `source_key` from Delta or in-memory store."""
    if spark_session is not None:
        try:
            wm_table = config.get_table_fqn("BRONZE", "ingestion_watermarks")
            rows = (
                spark_session.read.table(wm_table)
                .filter(f"source_key = '{source_key}'")
                .collect()
            )
            if rows:
                r = rows[0].asDict()
                WATERMARK_STORE[source_key] = r
                return r
        except Exception:
            pass
    return WATERMARK_STORE.get(source_key)


def update_watermark(
    source_key: str,
    window_start: Optional[str],
    window_end: Optional[str],
    last_year_ingested: Optional[int],
    records_ingested: int,
    batch_id: str,
    spark_session=None,
) -> Dict[str, Any]:
    """Atomically upserts the high-watermark for `source_key` into Delta and memory."""
    now_dt = datetime.now(timezone.utc)
    entry = {
        "source_key": source_key,
        "last_window_start": window_start,
        "last_window_end": window_end,
        "last_year_ingested": last_year_ingested,
        "records_ingested": int(records_ingested),
        "batch_id": batch_id,
        "updated_at": now_dt.isoformat(),
    }
    WATERMARK_STORE[source_key] = entry

    if spark_session is not None:
        try:
            from pyspark.sql.types import IntegerType, LongType, StringType, StructField, StructType, TimestampType

            wm_table = config.get_table_fqn("BRONZE", "ingestion_watermarks")
            wm_schema = StructType([
                StructField("source_key", StringType(), False),
                StructField("last_window_start", StringType(), True),
                StructField("last_window_end", StringType(), True),
                StructField("last_year_ingested", IntegerType(), True),
                StructField("records_ingested", LongType(), True),
                StructField("batch_id", StringType(), False),
                StructField("updated_at", TimestampType(), True),
            ])
            row = {
                "source_key": source_key,
                "last_window_start": window_start,
                "last_window_end": window_end,
                "last_year_ingested": int(last_year_ingested) if last_year_ingested is not None else None,
                "records_ingested": int(records_ingested),
                "batch_id": batch_id,
                "updated_at": now_dt,
            }
            df_wm = spark_session.createDataFrame([row], schema=wm_schema)
            view_name = f"_tmp_wm_{re.sub(r'[^a-zA-Z0-9_]', '_', source_key)}"
            df_wm.createOrReplaceTempView(view_name)
            spark_session.sql(f"""
                MERGE INTO {wm_table} AS target
                USING {view_name} AS src
                ON target.source_key = src.source_key
                WHEN MATCHED THEN UPDATE SET *
                WHEN NOT MATCHED THEN INSERT *
            """)
        except Exception as exc:
            print(f"[WARN] Watermark Delta upsert notice for {source_key}: {exc}")
    return entry


def resolve_ingestion_window(
    source_key: str,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
    step_days: int = DEFAULT_WINDOW_STEP_DAYS,
    initial_start: str = DEFAULT_WINDOW_START,
    initial_end: str = DEFAULT_WINDOW_END,
    spark_session=None,
    today_date: Optional[date] = None,
) -> Tuple[str, str, bool]:
    """
    Resolves `[start_date, end_date]` for incremental sliding-window ingestion:
      - If explicit `window_start`/`window_end` are supplied, uses them directly (`skip=False`).
      - If no watermark exists yet, returns `(initial_start, initial_end, False)`.
      - If watermark exists (`last_window_end`), advances `next_start = last_window_end + 1 day`
        up to `min(next_start + step_days - 1, today)`. If already caught up (`next_start > today`),
        returns `(today, today, True)` so duplicate data is not re-ingested.
    """
    if window_start and window_end:
        return window_start, window_end, False

    today = today_date or datetime.now(timezone.utc).date()
    wm = get_watermark(source_key, spark_session=spark_session)
    if not wm or not wm.get("last_window_end"):
        return window_start or initial_start, window_end or initial_end, False

    last_end_dt = date.fromisoformat(str(wm["last_window_end"])[:10])
    next_start_dt = last_end_dt + timedelta(days=1)
    if next_start_dt > today:
        return today.isoformat(), today.isoformat(), True

    next_end_dt = min(next_start_dt + timedelta(days=max(step_days - 1, 0)), today)
    return (window_start or next_start_dt.isoformat()), (window_end or next_end_dt.isoformat()), False


def iter_date_chunks(start_str: str, end_str: str, chunk_days: int = 7) -> Iterator[Tuple[str, str]]:
    """Splits an inclusive ISO date range into smaller chunks for reliable API streaming."""
    cur = date.fromisoformat(start_str)
    end_dt = date.fromisoformat(end_str)
    while cur <= end_dt:
        chunk_end = min(cur + timedelta(days=max(chunk_days - 1, 0)), end_dt)
        yield cur.isoformat(), chunk_end.isoformat()
        cur = chunk_end + timedelta(days=1)


def resolve_target_years(
    source_key: str,
    years: Optional[List[int]] = None,
    spark_session=None,
    max_year: Optional[int] = None,
) -> List[int]:
    """
    Resolves annual dataset years:
      - Uses explicit `years` if given.
      - Otherwise on first run uses `DEFAULT_YEARS` ([2023, 2024]).
      - On incremental runs only fetches years strictly greater than `last_year_ingested` up to `max_year`.
    """
    if years is not None:
        return sorted(set(int(y) for y in years))
    wm = get_watermark(source_key, spark_session=spark_session)
    if not wm or wm.get("last_year_ingested") is None:
        return list(DEFAULT_YEARS)
    last_y = int(wm["last_year_ingested"])
    cap_y = max_year if max_year is not None else datetime.now(timezone.utc).year
    return [y for y in range(last_y + 1, cap_y + 1)]


# ==============================================================================
# 3. HTTP FETCHING & LANDING ZONE STORAGE HELPERS
# ==============================================================================

def _get_landing_dir(year: int) -> Path:
    """Returns Databricks Volume landing path if available, otherwise local raw_data/live_landing."""
    uc_volume = Path(config.get_volume_path(str(year)))
    try:
        if uc_volume.parent.exists():
            uc_volume.mkdir(parents=True, exist_ok=True)
            return uc_volume
    except Exception:
        pass
    local_dir = PROJECT_ROOT / "02_Data" / "raw_data" / "live_landing" / str(year)
    local_dir.mkdir(parents=True, exist_ok=True)
    return local_dir


def fetch_url_bytes(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: Tuple[int, int] = (10, 90),
    max_retries: int = 3,
    save_filename: Optional[str] = None,
    year: int = DEFAULT_TARGET_YEAR,
) -> bytes:
    """Fetches bytes directly from a live HTTP/HTTPS source with exponential backoff."""
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)

    backoff = 1.5
    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            resp = requests.get(url, headers=req_headers, timeout=timeout)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(backoff)
                backoff *= 2.0
                continue
            resp.raise_for_status()
            content = resp.content
            if save_filename:
                try:
                    dest = _get_landing_dir(year) / save_filename
                    dest.write_bytes(content)
                except Exception:
                    pass
            return content
        except Exception as exc:
            last_err = exc
            if attempt < max_retries - 1:
                time.sleep(backoff)
                backoff *= 2.0
            else:
                raise RuntimeError(f"Live fetch failed for {url}: {exc}") from last_err

    raise RuntimeError(f"Live fetch failed for {url}: {last_err}")


def _fetch_first_available_url(
    urls: List[str],
    save_filename: str,
    year: int,
    timeout: Tuple[int, int] = (10, 120),
    require_zip: bool = False,
) -> Optional[bytes]:
    """Tries candidate federal URLs in order (e.g., archive/xls vs xls) and returns None on 404 or HTML soft-404."""
    for u in urls:
        try:
            content = fetch_url_bytes(u, timeout=timeout, max_retries=2, save_filename=save_filename, year=year)
            head = content.lstrip()[:64].lower()
            if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
                continue
            if require_zip and not content.startswith(b"PK"):
                continue
            return content
        except Exception as exc:
            msg = str(exc)
            if "404" in msg or "403" in msg:
                continue
            raise
    return None


# ==============================================================================
# 4. AUDIT LOGGING & SPARK DELTA PERSISTENCE HELPERS
# ==============================================================================

def log_etl_run(
    spark_session=None,
    batch_id: str = "",
    pipeline_step: str = "BRONZE_INGESTION",
    source_system: str = "",
    records_read: int = 0,
    records_inserted: int = 0,
    records_updated: int = 0,
    records_rejected: int = 0,
    execution_status: str = "SUCCESS",
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    error_message: Optional[str] = None,
) -> Dict[str, Any]:
    """Logs pipeline execution details into `bronze_staging.etl_run_log` and RUN_LOG_HISTORY."""
    start_time = start_time or datetime.now(timezone.utc)
    end_time = end_time or datetime.now(timezone.utc)

    log_record = {
        "batch_id": batch_id,
        "pipeline_step": pipeline_step,
        "source_system": source_system,
        "records_read": records_read,
        "records_inserted": records_inserted,
        "records_updated": records_updated,
        "records_rejected": records_rejected,
        "execution_status": execution_status,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "error_message": error_message or "",
    }
    RUN_LOG_HISTORY.append(log_record)

    if spark_session is not None:
        try:
            from pyspark.sql.types import LongType, StringType, StructField, StructType, TimestampType

            log_table = config.get_table_fqn("BRONZE", "etl_run_log")
            log_schema = StructType([
                StructField("batch_id", StringType(), False),
                StructField("pipeline_step", StringType(), False),
                StructField("source_system", StringType(), False),
                StructField("records_read", LongType(), True),
                StructField("records_inserted", LongType(), True),
                StructField("records_updated", LongType(), True),
                StructField("records_rejected", LongType(), True),
                StructField("execution_status", StringType(), False),
                StructField("start_time", TimestampType(), True),
                StructField("end_time", TimestampType(), True),
                StructField("error_message", StringType(), True),
            ])
            spark_row = {
                "batch_id": str(batch_id),
                "pipeline_step": str(pipeline_step),
                "source_system": str(source_system),
                "records_read": int(records_read),
                "records_inserted": int(records_inserted),
                "records_updated": int(records_updated),
                "records_rejected": int(records_rejected),
                "execution_status": str(execution_status),
                "start_time": start_time,
                "end_time": end_time,
                "error_message": str(error_message or ""),
            }
            df_log = spark_session.createDataFrame([spark_row], schema=log_schema)
            df_log.write.format("delta").mode("append").saveAsTable(log_table)
        except Exception as e:
            print(f"[WARN] Failed to write audit log to Spark Delta table: {e}")

    return log_record


def _write_bronze_delta_and_log(
    spark_session,
    records: List[Dict[str, Any]],
    table_name: str,
    batch_id: str,
    pipeline_step: str,
    source_system: str,
    start_time: datetime,
    overwrite_table: bool = False,
    status_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Writes Bronze records to Delta in 25k-row chunks and records the ETL audit log."""
    count = len(records)
    table_fqn = config.get_table_fqn("BRONZE", table_name)

    if spark_session is not None and count > 0:
        try:
            from pyspark.sql.types import StringType, StructField, StructType

            seen_k: Dict[str, None] = {}
            for r in records:
                for k in r.keys():
                    seen_k.setdefault(k, None)
            all_keys = list(seen_k.keys())
            schema = StructType([StructField(k, StringType(), True) for k in all_keys])

            chunk_size = 25000
            for idx, start_idx in enumerate(range(0, count, chunk_size)):
                batch_rows = records[start_idx : start_idx + chunk_size]
                normalized_rows = [{k: str(r.get(k, "")) for k in all_keys} for r in batch_rows]
                df = spark_session.createDataFrame(normalized_rows, schema=schema)
                if overwrite_table and idx == 0:
                    df.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(table_fqn)
                else:
                    df.write.format("delta").mode("append").option("mergeSchema", "true").saveAsTable(table_fqn)
        except Exception as e:
            log_etl_run(
                spark_session,
                batch_id,
                pipeline_step,
                source_system,
                count,
                0,
                0,
                count,
                "FAILED",
                start_time,
                datetime.now(timezone.utc),
                str(e),
            )
            raise

    return log_etl_run(
        spark_session,
        batch_id,
        pipeline_step,
        source_system,
        count,
        count,
        0,
        0,
        status_override or "SUCCESS",
        start_time,
        datetime.now(timezone.utc),
    )


# ==============================================================================
# 5. FORMAT EXTRACTORS: CSV, JSON, EXCEL (.xlsx), ZIP-EXCEL & NOAA ISD (.gz)
# ==============================================================================

def extract_csv_records(
    file_path: Union[str, Path, bytes, str],
    scan_keys: Optional[List[str]] = None,
    batch_id: Optional[str] = None,
    source_file_name: Optional[str] = None,
    extra_aliases_fn=None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Extracts records from a CSV file path or raw CSV bytes/text with dynamic header discovery."""
    batch_id = batch_id or generate_batch_id()

    if isinstance(file_path, bytes):
        text = file_path.decode("utf-8-sig", errors="ignore")
        raw_rows = list(csv.reader(io.StringIO(text)))
        src_name = source_file_name or "stream.csv"
    else:
        resolved_path = resolve_repo_path(file_path)
        src_name = source_file_name or os.path.basename(resolved_path)
        with open(resolved_path, "r", encoding="utf-8-sig", errors="ignore") as f:
            raw_rows = list(csv.reader(f))

    if not raw_rows:
        return [], []

    header_idx, headers = _find_header_row_in_rows(raw_rows, scan_keys=scan_keys)
    return _build_bronze_records(
        headers=headers,
        data_rows=raw_rows[header_idx + 1 :],
        source_filename=src_name,
        batch_id=batch_id,
        extra_aliases_fn=extra_aliases_fn,
    )


def extract_json_records(
    file_path: Union[str, Path, bytes, List[Dict[str, Any]]],
    batch_id: Optional[str] = None,
    source_file_name: Optional[str] = None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Extracts records from a JSON file path, raw JSON bytes, or in-memory record list."""
    batch_id = batch_id or generate_batch_id()
    now_iso = datetime.now(timezone.utc).isoformat()

    if isinstance(file_path, list):
        data = file_path
        src_name = source_file_name or "api_stream.json"
    elif isinstance(file_path, bytes):
        data = json.loads(file_path.decode("utf-8", errors="ignore"))
        src_name = source_file_name or "api_stream.json"
    else:
        resolved_path = resolve_repo_path(file_path)
        src_name = source_file_name or os.path.basename(resolved_path)
        with open(resolved_path, "r", encoding="utf-8", errors="ignore") as f:
            data = json.load(f)

    if not isinstance(data, list):
        data = [data] if isinstance(data, dict) else []

    if not data:
        return [], []

    discovered_keys: Dict[str, str] = {}
    for item in data:
        if isinstance(item, dict):
            for k in item.keys():
                cleaned = clean_column_name(k)
                if cleaned not in discovered_keys:
                    discovered_keys[cleaned] = k

    records: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        row_dict: Dict[str, Any] = {}
        for clean_k, orig_k in discovered_keys.items():
            val = item.get(orig_k, "")
            row_dict[clean_k] = str(val) if val is not None else ""
        row_dict["_batch_id"] = batch_id
        row_dict["_source_file"] = src_name
        row_dict["_ingested_at"] = now_iso
        records.append(row_dict)

    all_headers = list(discovered_keys.keys()) + ["_batch_id", "_source_file", "_ingested_at"]
    return all_headers, records


def extract_excel_records(
    excel_source: Union[str, Path, bytes, io.BytesIO],
    sheet_name: Optional[str] = None,
    scan_keys: Optional[List[str]] = None,
    batch_id: Optional[str] = None,
    source_file_name: Optional[str] = None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Extracts records from an Excel (.xlsx) workbook using openpyxl with dynamic header discovery."""
    import openpyxl

    batch_id = batch_id or generate_batch_id()
    if isinstance(excel_source, bytes):
        src_name = source_file_name or "workbook.xlsx"
        wb = openpyxl.load_workbook(io.BytesIO(excel_source), read_only=True, data_only=True)
    elif isinstance(excel_source, io.BytesIO):
        src_name = source_file_name or "workbook.xlsx"
        wb = openpyxl.load_workbook(excel_source, read_only=True, data_only=True)
    else:
        resolved = resolve_repo_path(excel_source)
        src_name = source_file_name or os.path.basename(resolved)
        wb = openpyxl.load_workbook(resolved, read_only=True, data_only=True)

    try:
        if sheet_name and sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
        elif sheet_name:
            matched = [s for s in wb.sheetnames if sheet_name.lower() in s.lower()]
            ws = wb[matched[0]] if matched else wb.active
        else:
            ws = wb.active

        row_iter = ws.iter_rows(values_only=True)
        head_buffer = []
        for _ in range(25):
            try:
                head_buffer.append(list(next(row_iter)))
            except StopIteration:
                break

        if not head_buffer:
            return [], []

        header_idx, headers = _find_header_row_in_rows(head_buffer, scan_keys=scan_keys)
        remaining_rows = head_buffer[header_idx + 1 :]
        for r in row_iter:
            remaining_rows.append(list(r))

        return _build_bronze_records(
            headers=headers,
            data_rows=remaining_rows,
            source_filename=src_name,
            batch_id=batch_id,
        )
    finally:
        wb.close()


def extract_zip_excel_records(
    zip_bytes_or_path: Union[bytes, str, Path],
    filename_substr: str,
    sheet_name: Optional[str] = None,
    scan_keys: Optional[List[str]] = None,
    batch_id: Optional[str] = None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Opens a federal ZIP archive and extracts the matching Excel workbook."""
    zf_arg = io.BytesIO(zip_bytes_or_path) if isinstance(zip_bytes_or_path, bytes) else resolve_repo_path(zip_bytes_or_path)
    with zipfile.ZipFile(zf_arg) as zf:
        candidates = [
            name for name in zf.namelist()
            if filename_substr.lower() in name.lower() and name.lower().endswith(".xlsx")
        ]
        if not candidates:
            raise FileNotFoundError(f"No .xlsx entry matching '{filename_substr}' in archive: {zf.namelist()}")
        target_member = sorted(candidates)[0]
        with zf.open(target_member) as member_fp:
            xlsx_bytes = member_fp.read()
    return extract_excel_records(
        xlsx_bytes,
        sheet_name=sheet_name,
        scan_keys=scan_keys,
        batch_id=batch_id,
        source_file_name=os.path.basename(target_member),
    )


def extract_noaa_isd_gz_records(
    gz_bytes: bytes,
    station_id: str,
    batch_id: Optional[str] = None,
    source_file_name: Optional[str] = None,
    max_rows: Optional[int] = None,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """
    Parses official NOAA ISD fixed-width ASCII `.gz` hourly observations:
      - POS 16-23 (0-idx 15:23): YYYYMMDD
      - POS 24-27 (0-idx 23:27): HHMM (UTC)
      - POS 66-69 (0-idx 65:69): Wind speed m/s * 10 ('9999' -> '-9999')
      - POS 88-92 (0-idx 87:92): Air temp deg C * 10 ('+9999'/'-9999' -> '-9999')
    Optionally filters records to `[window_start, window_end]` inclusive.
    """
    batch_id = batch_id or generate_batch_id()
    now_iso = datetime.now(timezone.utc).isoformat()
    src_name = source_file_name or f"{station_id}.gz"
    records: List[Dict[str, Any]] = []

    with gzip.GzipFile(fileobj=io.BytesIO(gz_bytes)) as gz:
        for raw_line in gz:
            line = raw_line.decode("ascii", errors="ignore")
            if len(line) < 92:
                continue
            ymd = line[15:23]
            hm = line[23:27]
            if not (ymd.isdigit() and hm.isdigit()):
                continue
            iso_day = f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]}"
            if window_start and iso_day < window_start:
                continue
            if window_end and iso_day > window_end:
                continue
            ts_utc = f"{iso_day}T{hm[0:2]}:{hm[2:4]}:00+00:00"

            raw_wind = line[65:69].strip()
            wind_mps = "-9999" if (raw_wind == "9999" or not raw_wind.isdigit()) else str(round(int(raw_wind) / 10.0, 2))

            raw_temp = line[87:92].strip()
            if raw_temp in ("+9999", "-9999", "9999"):
                temp_c = "-9999"
            else:
                try:
                    temp_c = str(round(int(raw_temp) / 10.0, 2))
                except ValueError:
                    temp_c = "-9999"

            records.append({
                "station_id": station_id,
                "timestamp_utc": ts_utc,
                "air_temperature_c": temp_c,
                "wind_speed_mps": wind_mps,
                "_batch_id": batch_id,
                "_source_file": src_name,
                "_ingested_at": now_iso,
            })
            if max_rows and len(records) >= max_rows:
                break

    headers = [
        "station_id",
        "timestamp_utc",
        "air_temperature_c",
        "wind_speed_mps",
        "_batch_id",
        "_source_file",
        "_ingested_at",
    ]
    return headers, records


def _parse_eia930_utc_to_iso(raw_ts: str) -> str:
    """Converts EIA-930 'MM/DD/YYYY H:MM:SS AM/PM' UTC strings into ISO-8601 UTC strings."""
    s = (raw_ts or "").strip()
    if not s:
        return ""
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return s


def _eia930_silver_aliases(record: Dict[str, Any]) -> Dict[str, Any]:
    """Maps real EIA-930 six-month CSV column names to canonical Silver keys."""
    return {
        "ba_code": record.get("balancing_authority", ""),
        "ba_name": record.get("balancing_authority", ""),
        "interconnect": record.get("region", "Unknown") or "Unknown",
        "timestamp_utc": _parse_eia930_utc_to_iso(record.get("utc_time_at_end_of_hour", "")),
        "net_interchange_mw": record.get("total_interchange_mw", ""),
        "gen_coal_mw": record.get("net_generation_mw_from_coal", ""),
        "gen_natgas_mw": record.get("net_generation_mw_from_natural_gas", ""),
        "gen_nuclear_mw": record.get("net_generation_mw_from_nuclear", ""),
        "gen_hydro_mw": record.get("net_generation_mw_from_hydropower_and_pumped_storage", ""),
        "gen_solar_mw": record.get("net_generation_mw_from_solar", ""),
        "gen_wind_mw": record.get("net_generation_mw_from_wind", ""),
    }


# ==============================================================================
# 6. BRONZE SOURCE EXTRACTORS (LIVE WINDOWED FETCHING & WATERMARKS)
# ==============================================================================

def _get_eia860_zip(year: int, archive_cache: Optional[Dict[str, Optional[bytes]]] = None) -> Optional[bytes]:
    cache_key = f"eia860_{year}"
    if archive_cache is not None and cache_key in archive_cache:
        return archive_cache[cache_key]
    urls = [
        f"https://www.eia.gov/electricity/data/eia860/archive/xls/eia860{year}.zip",
        f"https://www.eia.gov/electricity/data/eia860/xls/eia860{year}.zip",
    ]
    data = _fetch_first_available_url(urls, save_filename=f"eia860_{year}.zip", year=year, require_zip=True)
    if archive_cache is not None:
        archive_cache[cache_key] = data
    return data


def _get_eia923_zip(year: int) -> Optional[bytes]:
    urls = [
        f"https://www.eia.gov/electricity/data/eia923/archive/xls/f923_{year}.zip",
        f"https://www.eia.gov/electricity/data/eia923/xls/f923_{year}.zip",
    ]
    return _fetch_first_available_url(urls, save_filename=f"f923_{year}.zip", year=year, require_zip=True)


def ingest_eia860_generator(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    years: Optional[List[int]] = None,
    archive_cache: Optional[Dict[str, Optional[bytes]]] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """Fetches EIA-860 Generator Inventory (Operable + Retired and Canceled) incrementally by year."""
    batch_id = batch_id or generate_batch_id("EIA860_GEN")
    start_time = datetime.now(timezone.utc)
    scan_keys = config.SOURCES_CONFIG["EIA_860"]["HEADER_SCAN_KEYS"]
    records: List[Dict[str, Any]] = []
    ingested_years: List[int] = []

    try:
        if source_path is not None:
            _, records = extract_csv_records(source_path, scan_keys=scan_keys, batch_id=batch_id)
        else:
            target_years = resolve_target_years("EIA_860_GENERATOR", years=years, spark_session=spark_session)
            for yr in target_years:
                zip_bytes = _get_eia860_zip(yr, archive_cache=archive_cache)
                if not zip_bytes:
                    continue
                yr_loaded = False
                for sheet, default_status in (("Operable", "OP"), ("Retired and Canceled", "RE")):
                    try:
                        _, sheet_recs = extract_zip_excel_records(
                            zip_bytes, filename_substr="3_1_Generator", sheet_name=sheet, scan_keys=scan_keys, batch_id=batch_id
                        )
                        for r in sheet_recs:
                            r["_source_sheet"] = sheet
                            r["_report_year"] = str(yr)
                            if not r.get("status"):
                                r["status"] = default_status
                        records.extend(sheet_recs)
                        yr_loaded = True
                    except Exception:
                        continue
                if yr_loaded:
                    ingested_years.append(yr)
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_EIA860_GEN", "EIA-860", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session, records, "raw_eia860_generator", batch_id, "INGEST_EIA860_GEN", "EIA-860", start_time, overwrite_table=overwrite_table
    )
    if source_path is None and ingested_years:
        max_yr = max(ingested_years)
        update_watermark("EIA_860_GENERATOR", f"{min(ingested_years)}-01-01", f"{max_yr}-12-31", max_yr, len(records), batch_id, spark_session)
    if return_records:
        summary["records"] = records
    return summary


def ingest_eia860_plant(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    years: Optional[List[int]] = None,
    archive_cache: Optional[Dict[str, Optional[bytes]]] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """Fetches EIA-860 Plant Master incrementally by year."""
    batch_id = batch_id or generate_batch_id("EIA860_PLANT")
    start_time = datetime.now(timezone.utc)
    scan_keys = config.SOURCES_CONFIG["EIA_860"]["HEADER_SCAN_KEYS"]
    records: List[Dict[str, Any]] = []
    ingested_years: List[int] = []

    try:
        if source_path is not None:
            _, records = extract_csv_records(source_path, scan_keys=scan_keys, batch_id=batch_id)
        else:
            target_years = resolve_target_years("EIA_860_PLANT", years=years, spark_session=spark_session)
            for yr in target_years:
                zip_bytes = _get_eia860_zip(yr, archive_cache=archive_cache)
                if not zip_bytes:
                    continue
                _, yr_recs = extract_zip_excel_records(
                    zip_bytes, filename_substr="2___Plant", scan_keys=scan_keys, batch_id=batch_id
                )
                for r in yr_recs:
                    r["_report_year"] = str(yr)
                records.extend(yr_recs)
                ingested_years.append(yr)
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_EIA860_PLANT", "EIA-860", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session, records, "raw_eia860_plant", batch_id, "INGEST_EIA860_PLANT", "EIA-860", start_time, overwrite_table=overwrite_table
    )
    if source_path is None and ingested_years:
        max_yr = max(ingested_years)
        update_watermark("EIA_860_PLANT", f"{min(ingested_years)}-01-01", f"{max_yr}-12-31", max_yr, len(records), batch_id, spark_session)
    if return_records:
        summary["records"] = records
    return summary


def ingest_eia860_enviro_assoc(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    years: Optional[List[int]] = None,
    archive_cache: Optional[Dict[str, Optional[bytes]]] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """Fetches EIA-860 Schedule 6_1 Boiler-Generator Associations incrementally by year."""
    batch_id = batch_id or generate_batch_id("EIA860_ASSOC")
    start_time = datetime.now(timezone.utc)
    scan_keys = config.SOURCES_CONFIG["EIA_860"]["HEADER_SCAN_KEYS"]
    records: List[Dict[str, Any]] = []
    ingested_years: List[int] = []

    try:
        if source_path is not None:
            _, records = extract_csv_records(source_path, scan_keys=scan_keys, batch_id=batch_id)
        else:
            target_years = resolve_target_years("EIA_860_ASSOC", years=years, spark_session=spark_session)
            for yr in target_years:
                zip_bytes = _get_eia860_zip(yr, archive_cache=archive_cache)
                if not zip_bytes:
                    continue
                _, yr_recs = extract_zip_excel_records(
                    zip_bytes, filename_substr="6_1_EnviroAssoc", scan_keys=scan_keys, batch_id=batch_id
                )
                for r in yr_recs:
                    r["_report_year"] = str(yr)
                records.extend(yr_recs)
                ingested_years.append(yr)
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_EIA860_ASSOC", "EIA-860", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session, records, "raw_eia860_enviro_assoc", batch_id, "INGEST_EIA860_ASSOC", "EIA-860", start_time, overwrite_table=overwrite_table
    )
    if source_path is None and ingested_years:
        max_yr = max(ingested_years)
        update_watermark("EIA_860_ASSOC", f"{min(ingested_years)}-01-01", f"{max_yr}-12-31", max_yr, len(records), batch_id, spark_session)
    if return_records:
        summary["records"] = records
    return summary


def ingest_eia923_monthly_generation(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    years: Optional[List[int]] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """Fetches EIA-923 Monthly Generation & Fuel incrementally by year."""
    batch_id = batch_id or generate_batch_id("EIA923_GEN")
    start_time = datetime.now(timezone.utc)
    scan_keys = config.SOURCES_CONFIG["EIA_923"]["HEADER_SCAN_KEYS"]
    sheet = config.SOURCES_CONFIG["EIA_923"].get("PRIMARY_SHEET", "Page 1 Generation and Fuel Data")
    records: List[Dict[str, Any]] = []
    ingested_years: List[int] = []

    try:
        if source_path is not None:
            _, records = extract_csv_records(source_path, scan_keys=scan_keys, batch_id=batch_id)
        else:
            target_years = resolve_target_years("EIA_923_GEN", years=years, spark_session=spark_session)
            for yr in target_years:
                zip_bytes = _get_eia923_zip(yr)
                if not zip_bytes:
                    continue
                _, yr_recs = extract_zip_excel_records(
                    zip_bytes, filename_substr="EIA923_Schedules_2_3_4_5", sheet_name=sheet, scan_keys=scan_keys, batch_id=batch_id
                )
                records.extend(yr_recs)
                ingested_years.append(yr)
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_EIA923_GEN", "EIA-923", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session, records, "raw_eia923_monthly_generation", batch_id, "INGEST_EIA923_GEN", "EIA-923", start_time, overwrite_table=overwrite_table
    )
    if source_path is None and ingested_years:
        max_yr = max(ingested_years)
        update_watermark("EIA_923_GEN", f"{min(ingested_years)}-01-01", f"{max_yr}-12-31", max_yr, len(records), batch_id, spark_session)
    if return_records:
        summary["records"] = records
    return summary


def ingest_epa_hourly_emissions(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
    step_days: int = DEFAULT_WINDOW_STEP_DAYS,
    states: Optional[List[str]] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """
    Fetches live EPA CAMPD Hourly CEMS Emissions across `states` in 7-day API chunks
    for the resolved incremental `[window_start, window_end]` window.
    """
    batch_id = batch_id or generate_batch_id("EPA_CEMS")
    start_time = datetime.now(timezone.utc)
    target_states = states or DEFAULT_EPA_STATES
    records: List[Dict[str, Any]] = []
    eff_start: Optional[str] = None
    eff_end: Optional[str] = None

    try:
        if source_path is not None:
            _, records = extract_json_records(source_path, batch_id=batch_id)
        else:
            eff_start, eff_end, skip = resolve_ingestion_window(
                "EPA_CAMPD", window_start=window_start, window_end=window_end,
                step_days=step_days, initial_start=DEFAULT_WINDOW_START, initial_end=DEFAULT_WINDOW_END,
                spark_session=spark_session,
            )
            if skip:
                return log_etl_run(
                    spark_session, batch_id, "INGEST_EPA_CEMS", "EPA-CAMPD",
                    0, 0, 0, 0, "SUCCESS", start_time, datetime.now(timezone.utc), "UP_TO_DATE"
                )

            api_key = os.environ.get("CAMPD_API_KEY") or os.environ.get("EPA_API_KEY") or _DEFAULT_CAMPD_CLIENT_KEY
            base_url = config.SOURCES_CONFIG["EPA_CAMPD"]["API_STREAM_URL"]
            api_headers = {
                "x-api-key": api_key,
                "Origin": "https://campd.epa.gov",
                "Referer": "https://campd.epa.gov/",
            }
            combined: List[Dict[str, Any]] = []
            for chunk_start, chunk_end in iter_date_chunks(eff_start, eff_end, chunk_days=7):
                for st in target_states:
                    query_url = f"{base_url}?beginDate={chunk_start}&endDate={chunk_end}&stateCode={st}"
                    raw_bytes = fetch_url_bytes(
                        query_url,
                        headers=api_headers,
                        timeout=(10, 90),
                        save_filename=f"campd_{st}_{chunk_start}_{chunk_end}.json",
                        year=int(chunk_start[:4]),
                    )
                    payload = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
                    if isinstance(payload, list):
                        combined.extend(payload)
            _, records = extract_json_records(
                combined,
                batch_id=batch_id,
                source_file_name=f"api.epa.gov/easey/hourly_{eff_start}_{eff_end}.json",
            )
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_EPA_CEMS", "EPA-CAMPD", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session, records, "raw_epa_hourly_emissions", batch_id, "INGEST_EPA_CEMS", "EPA-CAMPD", start_time, overwrite_table=overwrite_table
    )
    if source_path is None and eff_start and eff_end:
        update_watermark("EPA_CAMPD", eff_start, eff_end, int(eff_end[:4]), len(records), batch_id, spark_session)
        summary["window"] = f"{eff_start}..{eff_end}"
    if return_records:
        summary["records"] = records
    return summary


def ingest_epa_eia_crosswalk(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """Fetches and ingests the official EPA-EIA Power Sector Crosswalk CSV."""
    batch_id = batch_id or generate_batch_id("EPA_XWALK")
    start_time = datetime.now(timezone.utc)
    scan_keys = ["camd_plant_id", "eia_plant_id"]

    try:
        if source_path is not None:
            _, records = extract_csv_records(source_path, scan_keys=scan_keys, batch_id=batch_id)
        else:
            url = config.SOURCES_CONFIG["EPA_EIA_CROSSWALK"]["GITHUB_RAW_URL"]
            csv_bytes = fetch_url_bytes(url, save_filename="epa_eia_crosswalk.csv")
            _, records = extract_csv_records(
                csv_bytes, scan_keys=scan_keys, batch_id=batch_id, source_file_name="epa_eia_crosswalk.csv"
            )
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_EPA_XWALK", "EPA-EIA", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session,
        records,
        "raw_epa_eia_crosswalk",
        batch_id,
        "INGEST_EPA_XWALK",
        "EPA-EIA",
        start_time,
        overwrite_table=(overwrite_table or source_path is None),
    )
    if source_path is None:
        today_str = datetime.now(timezone.utc).date().isoformat()
        update_watermark("EPA_EIA_CROSSWALK", today_str, today_str, int(today_str[:4]), len(records), batch_id, spark_session)
    if return_records:
        summary["records"] = records
    return summary


def ingest_noaa_isd_station_history(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    country_filter: Optional[str] = "US",
    archive_cache: Optional[Dict[str, Any]] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """Fetches NOAA ISD Station History CSV and caches US stations for weather station lookup."""
    batch_id = batch_id or generate_batch_id("NOAA_STATION")
    start_time = datetime.now(timezone.utc)
    scan_keys = ["usaf", "station name", "icao"]

    try:
        if source_path is not None:
            _, records = extract_csv_records(source_path, scan_keys=scan_keys, batch_id=batch_id)
        else:
            url = config.SOURCES_CONFIG["NOAA_ISD"]["STATION_HISTORY_URL"]
            csv_bytes = fetch_url_bytes(url, save_filename="isd-history.csv")
            _, records = extract_csv_records(
                csv_bytes, scan_keys=scan_keys, batch_id=batch_id, source_file_name="isd-history.csv"
            )
            if country_filter:
                records = [r for r in records if r.get("ctry", "").upper() == country_filter.upper()]
            if archive_cache is not None:
                archive_cache["us_stations"] = records
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_NOAA_STATION", "NOAA-ISD", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session,
        records,
        "raw_noaa_isd_station_history",
        batch_id,
        "INGEST_NOAA_STATION",
        "NOAA-ISD",
        start_time,
        overwrite_table=(overwrite_table or source_path is None),
    )
    if source_path is None:
        today_str = datetime.now(timezone.utc).date().isoformat()
        update_watermark("NOAA_STATION_HISTORY", today_str, today_str, int(today_str[:4]), len(records), batch_id, spark_session)
    if return_records:
        summary["records"] = records
    return summary


def _resolve_noaa_stations_from_history(
    target_icaos: List[str],
    station_records: Optional[List[Dict[str, Any]]],
) -> List[Tuple[str, str, str, str]]:
    """Resolves exact `(usaf, wban, icao, state)` tuples from live NOAA `isd-history.csv`."""
    if not station_records:
        return list(FALLBACK_NOAA_STATIONS)
    by_icao: Dict[str, Dict[str, Any]] = {}
    for row in station_records:
        icao = str(row.get("icao", "")).strip().upper()
        usaf = str(row.get("usaf", "")).strip()
        wban = str(row.get("wban", "")).strip()
        end_dt = str(row.get("end", "")).strip()
        if icao in target_icaos and usaf and wban and usaf != "999999":
            if icao not in by_icao or end_dt > str(by_icao[icao].get("end", "")):
                by_icao[icao] = row

    resolved: List[Tuple[str, str, str, str]] = []
    for icao in target_icaos:
        row = by_icao.get(icao)
        if row:
            resolved.append((str(row["usaf"]).zfill(6), str(row["wban"]).zfill(5), icao, str(row.get("state", "NA"))))
    return resolved or list(FALLBACK_NOAA_STATIONS)


def ingest_noaa_isd_weather(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
    step_days: int = 90,
    stations: Optional[List[Tuple[str, str, str, str]]] = None,
    archive_cache: Optional[Dict[str, Any]] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """
    Fetches live NOAA hourly weather observations across 12 representative US stations
    filtered to the resolved incremental `[window_start, window_end]` window.
    """
    batch_id = batch_id or generate_batch_id("NOAA_WEATHER")
    start_time = datetime.now(timezone.utc)
    records: List[Dict[str, Any]] = []
    eff_start: Optional[str] = None
    eff_end: Optional[str] = None

    try:
        if source_path is not None:
            _, records = extract_json_records(source_path, batch_id=batch_id)
        else:
            eff_start, eff_end, skip = resolve_ingestion_window(
                "NOAA_WEATHER", window_start=window_start, window_end=window_end,
                step_days=step_days, initial_start=DEFAULT_WINDOW_START, initial_end=DEFAULT_NOAA_WINDOW_END,
                spark_session=spark_session,
            )
            if skip:
                return log_etl_run(
                    spark_session, batch_id, "INGEST_NOAA_WEATHER", "NOAA-ISD",
                    0, 0, 0, 0, "SUCCESS", start_time, datetime.now(timezone.utc), "UP_TO_DATE"
                )

            cached_stations = archive_cache.get("us_stations") if archive_cache else None
            target_stations = stations or _resolve_noaa_stations_from_history(DEFAULT_NOAA_ICAOS, cached_stations)
            span_years = list(range(int(eff_start[:4]), int(eff_end[:4]) + 1))

            for yr in span_years:
                for usaf, wban, icao, _ in target_stations:
                    gz_url = config.SOURCES_CONFIG["NOAA_ISD"]["GLOBAL_HOURLY_URL_TEMPLATE"].format(
                        year=yr, usaf=usaf, wban=wban
                    )
                    try:
                        gz_bytes = fetch_url_bytes(
                            gz_url, timeout=(8, 45), max_retries=2,
                            save_filename=f"{usaf}-{wban}-{yr}.gz", year=yr,
                        )
                        _, st_records = extract_noaa_isd_gz_records(
                            gz_bytes,
                            station_id=icao or f"{usaf}_{wban}",
                            batch_id=batch_id,
                            source_file_name=f"{usaf}-{wban}-{yr}.gz",
                            window_start=eff_start,
                            window_end=eff_end,
                        )
                        records.extend(st_records)
                    except Exception:
                        api_url = config.SOURCES_CONFIG["NOAA_ISD"]["OBSERVATIONS_API_TEMPLATE"].format(icao=icao)
                        try:
                            raw_bytes = fetch_url_bytes(
                                api_url,
                                headers={"User-Agent": "DWBI-Project-AEGIS/3.0 (student@nu.edu.pk)"},
                                timeout=(8, 25),
                                save_filename=f"nws_{icao}_observations.json",
                                year=yr,
                            )
                            features = json.loads(raw_bytes.decode("utf-8", errors="ignore")).get("features", [])
                            props_list = []
                            for feat in features:
                                props = dict(feat.get("properties", {}))
                                props["station_id"] = icao
                                props_list.append(props)
                            _, api_records = extract_json_records(
                                props_list, batch_id=batch_id, source_file_name=f"api.weather.gov/stations/{icao}"
                            )
                            records.extend(api_records)
                        except Exception:
                            continue
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_NOAA_WEATHER", "NOAA-ISD", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session, records, "raw_noaa_isd_weather", batch_id, "INGEST_NOAA_WEATHER", "NOAA-ISD", start_time, overwrite_table=overwrite_table
    )
    if source_path is None and eff_start and eff_end:
        update_watermark("NOAA_WEATHER", eff_start, eff_end, int(eff_end[:4]), len(records), batch_id, spark_session)
        summary["window"] = f"{eff_start}..{eff_end}"
    if return_records:
        summary["records"] = records
    return summary


def ingest_eia930_hourly_grid(
    spark_session=None,
    source_path: Optional[str] = None,
    batch_id: Optional[str] = None,
    years: Optional[List[int]] = None,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
    overwrite_table: bool = False,
    return_records: bool = False,
) -> Dict[str, Any]:
    """
    Fetches live EIA-930 Hourly Grid Balancing Authority Telemetry (`Jan_Jun` & `Jul_Dec`)
    across target years, filtering incrementally past any saved high-watermark.
    """
    batch_id = batch_id or generate_batch_id("EIA930_GRID")
    start_time = datetime.now(timezone.utc)
    records: List[Dict[str, Any]] = []
    max_ts_seen = ""

    try:
        if source_path is not None:
            _, records = extract_json_records(source_path, batch_id=batch_id)
        else:
            wm = get_watermark("EIA_930_GRID", spark_session=spark_session)
            eff_start = window_start
            if not eff_start and wm and wm.get("last_window_end"):
                eff_start = (date.fromisoformat(str(wm["last_window_end"])[:10]) + timedelta(days=1)).isoformat()

            if years is not None:
                target_years = sorted(set(int(y) for y in years))
            elif eff_start:
                cur_yr = datetime.now(timezone.utc).year
                target_years = list(range(int(eff_start[:4]), cur_yr + 1))
            else:
                target_years = list(DEFAULT_YEARS)

            halves = WINDOW_CFG.get("EIA_930_HALVES", ["Jan_Jun", "Jul_Dec"])
            for yr in target_years:
                for half in halves:
                    fname = f"EIA930_BALANCE_{yr}_{half}.csv"
                    url = f"https://www.eia.gov/electricity/gridmonitor/sixMonthFiles/{fname}"
                    csv_bytes = _fetch_first_available_url([url], save_filename=fname, year=yr, timeout=(10, 120))
                    if not csv_bytes or csv_bytes.lstrip().startswith(b"<"):
                        continue
                    _, half_recs = extract_csv_records(
                        csv_bytes,
                        scan_keys=["Balancing Authority"],
                        batch_id=batch_id,
                        source_file_name=fname,
                        extra_aliases_fn=_eia930_silver_aliases,
                    )
                    for r in half_recs:
                        day_str = str(r.get("timestamp_utc", ""))[:10]
                        if eff_start and day_str and day_str < eff_start:
                            continue
                        if window_end and day_str and day_str > window_end:
                            continue
                        if day_str > max_ts_seen:
                            max_ts_seen = day_str
                        records.append(r)
    except Exception as exc:
        log_etl_run(spark_session, batch_id, "INGEST_EIA930_GRID", "EIA-930", 0, 0, 0, 0, "FAILED", start_time, datetime.now(timezone.utc), str(exc))
        raise

    summary = _write_bronze_delta_and_log(
        spark_session, records, "raw_eia930_hourly_grid", batch_id, "INGEST_EIA930_GRID", "EIA-930", start_time, overwrite_table=overwrite_table
    )
    if source_path is None and max_ts_seen:
        win_s = window_start or f"{min(DEFAULT_YEARS)}-01-01"
        update_watermark("EIA_930_GRID", win_s, max_ts_seen, int(max_ts_seen[:4]), len(records), batch_id, spark_session)
        summary["window"] = f"{win_s}..{max_ts_seen}"
    if return_records:
        summary["records"] = records
    return summary


# ==============================================================================
# 7. MASTER BRONZE ORCHESTRATION SUITE
# ==============================================================================

def run_bronze_ingestion_suite(
    spark_session=None,
    master_batch_id: Optional[str] = None,
    custom_sources: Optional[Dict[str, str]] = None,
    years: Optional[List[int]] = None,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
    step_days: int = DEFAULT_WINDOW_STEP_DAYS,
    reset_bronze: bool = False,
    return_records: bool = True,
) -> Dict[str, Any]:
    """
    Executes end-to-end Bronze ingestion across all 9 federal sources using
    live HTTP fetching + incremental sliding-window watermarks.
    If `reset_bronze=True`, clears watermarks and replaces Bronze tables for a fresh backfill.
    """
    master_batch_id = master_batch_id or generate_batch_id("BRONZE_MASTER")
    custom_sources = custom_sources or {}
    archive_cache: Dict[str, Any] = {}

    if reset_bronze:
        WATERMARK_STORE.clear()
        if spark_session is not None:
            try:
                wm_table = config.get_table_fqn("BRONZE", "ingestion_watermarks")
                spark_session.sql(f"DELETE FROM {wm_table}")
            except Exception:
                pass

    print("====================================================================")
    print(f"STARTING WINDOWED BRONZE INGESTION SUITE [Batch: {master_batch_id} | Reset: {reset_bronze}]")
    print("====================================================================")

    # Notice NOAA Station History runs BEFORE NOAA Weather so live USAF/WBAN codes are cached
    extractors = [
        ("EIA-860 Generators", "raw_generators", lambda: ingest_eia860_generator(
            spark_session=spark_session, source_path=custom_sources.get("eia860_gen"),
            batch_id=master_batch_id, years=years, archive_cache=archive_cache,
            overwrite_table=reset_bronze, return_records=return_records)),
        ("EIA-860 Plants", "raw_plants", lambda: ingest_eia860_plant(
            spark_session=spark_session, source_path=custom_sources.get("eia860_plant"),
            batch_id=master_batch_id, years=years, archive_cache=archive_cache,
            overwrite_table=reset_bronze, return_records=return_records)),
        ("EIA-860 EnviroAssoc", "raw_enviro_assoc", lambda: ingest_eia860_enviro_assoc(
            spark_session=spark_session, source_path=custom_sources.get("eia860_assoc"),
            batch_id=master_batch_id, years=years, archive_cache=archive_cache,
            overwrite_table=reset_bronze, return_records=return_records)),
        ("EIA-923 Monthly Gen", "raw_gen923_monthly", lambda: ingest_eia923_monthly_generation(
            spark_session=spark_session, source_path=custom_sources.get("eia923_gen"),
            batch_id=master_batch_id, years=years,
            overwrite_table=reset_bronze, return_records=return_records)),
        ("EPA CAMPD Emissions", "raw_cems_hourly", lambda: ingest_epa_hourly_emissions(
            spark_session=spark_session, source_path=custom_sources.get("epa_cems"),
            batch_id=master_batch_id, window_start=window_start, window_end=window_end, step_days=step_days,
            overwrite_table=reset_bronze, return_records=return_records)),
        ("EPA-EIA Crosswalk", "raw_crosswalk", lambda: ingest_epa_eia_crosswalk(
            spark_session=spark_session, source_path=custom_sources.get("epa_xwalk"),
            batch_id=master_batch_id, overwrite_table=reset_bronze, return_records=return_records)),
        ("NOAA Station History", "raw_weather_stations", lambda: ingest_noaa_isd_station_history(
            spark_session=spark_session, source_path=custom_sources.get("noaa_station"),
            batch_id=master_batch_id, archive_cache=archive_cache,
            overwrite_table=reset_bronze, return_records=return_records)),
        ("NOAA ISD Weather", "raw_weather_hourly", lambda: ingest_noaa_isd_weather(
            spark_session=spark_session, source_path=custom_sources.get("noaa_weather"),
            batch_id=master_batch_id, window_start=window_start, window_end=window_end,
            archive_cache=archive_cache, overwrite_table=reset_bronze, return_records=return_records)),
        ("EIA-930 Grid Telemetry", "raw_grid_hourly", lambda: ingest_eia930_hourly_grid(
            spark_session=spark_session, source_path=custom_sources.get("eia930_grid"),
            batch_id=master_batch_id, years=years, window_start=window_start, window_end=window_end,
            overwrite_table=reset_bronze, return_records=return_records)),
    ]

    results: List[Dict[str, Any]] = []
    raw_data: Dict[str, List[Dict[str, Any]]] = {}
    total_records = 0

    for name, data_key, run_fn in extractors:
        try:
            print(f"-> Fetching & Ingesting {name}...")
            res = run_fn()
            recs = res.pop("records", [])
            if return_records:
                raw_data[data_key] = recs
            results.append(res)
            total_records += res.get("records_inserted", 0)
            win_info = f" | Window: {res['window']}" if res.get("window") else ""
            print(f"   ✓ {name}: {res.get('records_inserted', 0):,} records ingested{win_info}.")
        except Exception as e:
            print(f"   ✗ {name} FAILED: {e}")
            results.append({
                "source_system": name,
                "execution_status": "FAILED",
                "error_message": str(e),
                "records_inserted": 0,
            })

    summary: Dict[str, Any] = {
        "master_batch_id": master_batch_id,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "total_sources_attempted": len(extractors),
        "total_sources_successful": sum(1 for r in results if r.get("execution_status") == "SUCCESS"),
        "total_records_ingested": total_records,
        "results": results,
    }
    if return_records:
        summary["raw_data"] = raw_data

    print("====================================================================")
    print(
        f"MASTER BRONZE INGESTION COMPLETE: {summary['total_sources_successful']}/"
        f"{summary['total_sources_attempted']} successful ({total_records:,} records)"
    )
    print("====================================================================")
    return summary


# Databricks execution trigger
try:
    if "spark" in locals() or "spark" in globals():
        run_bronze_ingestion_suite(spark)
except NameError:
    pass


if __name__ == "__main__":
    run_bronze_ingestion_suite()
