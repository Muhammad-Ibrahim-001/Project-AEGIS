"""
==============================================================================
DL3004 DWBI Final Project: Silver Conformance, Data Quality & SCD-2 Pipeline
Work Package: WP2 (Data Quality & Silver Conformance Lead)
Platform:     Databricks Serverless Compute / Apache Spark / Delta Lake
Catalog:      Unity Catalog (`dwbi_catalog.silver_conformed`, `dwbi_catalog.quarantine`)
==============================================================================

This module is responsible for:
  1. Sentinel value coercion (coercing '.', 'NM', '*', '', and -9999 to SQL NULL / None).
  2. Strict ANSI-compliant numeric & timestamp casting (`try_cast` / `try_to_timestamp`).
  3. Thermodynamic heat rate physical validation using EIA-923 electricity MMBtu
     across all 12 unpivoted months (CCGT: 5k-14k, Coal: 8.5k-18k, Peakers: 9k-22k Btu/kWh),
     while tolerating negative NetGen (maintenance draw) & non-thermal renewables (HY/WT/PV/NU).
  4. Routing data quality violations to `dwbi_catalog.quarantine.rejected_records`.
  5. Chronological SCD Type 2 dimension tracking for generators across report years
     (2023 -> 2024 -> 2025, Operable + Retired sheets) with atomic validity horizons.
  6. Distributed PySpark conformance on Databricks Serverless (zero driver .collect() on 5.7M+ rows)
     plus pure-Python fallback mode for isolated local offline unit tests.
"""

import csv
import importlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
    bronze = importlib.import_module("01_bronze_ingestion")
except ImportError:
    from . import config
    from . import bronze_ingestion as bronze


QUARANTINE_HISTORY: List[Dict[str, Any]] = []
CLEANING_STEP_LOG: List[Dict[str, Any]] = []

SENTINEL_SET = {
    ".", "NM", "*", "--", "NA", "N/A", "null", "NULL", "None", "", "   ",
    "-9999", "-9999.0", -9999, -9999.0
}
SENTINEL_STRINGS = [".", "NM", "*", "--", "NA", "N/A", "null", "NULL", "NONE", "", "-9999", "-9999.0"]

MONTH_NAMES = [
    ("1", "january"), ("2", "february"), ("3", "march"), ("4", "april"),
    ("5", "may"), ("6", "june"), ("7", "july"), ("8", "august"),
    ("9", "september"), ("10", "october"), ("11", "november"), ("12", "december"),
]
NON_THERMAL_PRIME_MOVERS = {
    "HY", "WT", "PV", "PS", "BA", "CE", "FC", "BT", "CP", "HA", "HB", "HK", "HW", "WS"
}
NON_THERMAL_FUEL_CODES = {"WAT", "WND", "SUN", "MWH", "GEO", "NUC"}


# ==============================================================================
# 1. DATA QUALITY & SENTINEL COERCION PRIMITIVES (PYTHON + SPARK)
# ==============================================================================

def is_sentinel(value: Any) -> bool:
    """Checks whether a value is a documented federal missing-data sentinel."""
    if value is None:
        return True
    if isinstance(value, str):
        v_stripped = value.strip()
        if v_stripped in SENTINEL_SET:
            return True
        try:
            return float(v_stripped) == -9999.0
        except ValueError:
            return False
    if isinstance(value, (int, float)):
        return value == -9999 or value == -9999.0
    return False


def coerce_sentinel(value: Any) -> Optional[Any]:
    """Coerces sentinel values to None (SQL NULL). Returns original value if clean."""
    return None if is_sentinel(value) else value


def try_cast_float(value: Any) -> Optional[float]:
    """Simulates ANSI SQL TRY_CAST(value AS DOUBLE), coercing sentinels to None."""
    if is_sentinel(value):
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def try_cast_int(value: Any) -> Optional[int]:
    """Simulates ANSI SQL TRY_CAST(value AS INT), coercing sentinels to None."""
    f_val = try_cast_float(value)
    return int(round(f_val)) if f_val is not None else None


def standardize_text(value: Any, mode: str = "title") -> Optional[str]:
    """Trims whitespace, collapses internal spaces, coerces sentinels to None, and applies casing."""
    if is_sentinel(value):
        return None
    collapsed = re.sub(r"\s+", " ", str(value).strip())
    if not collapsed:
        return None
    if mode == "title":
        return collapsed.title()
    if mode == "upper":
        return collapsed.upper()
    if mode == "lower":
        return collapsed.lower()
    return collapsed


def record_cleaning_step(
    batch_id: str,
    step_name: str,
    target_table: str,
    rows_in: int,
    rows_changed: int,
    rows_removed: int,
    rows_quarantined: int,
    rows_out: Optional[int] = None,
    spark_session=None
) -> Dict[str, Any]:
    """Logs cleansing metrics to `silver_conformed.cleaning_step_log` and local CSV."""
    if rows_out is None:
        rows_out = rows_in - rows_removed - rows_quarantined

    entry = {
        "batch_id": batch_id,
        "step_name": step_name,
        "target_table": target_table,
        "rows_in": int(rows_in),
        "rows_changed": int(rows_changed),
        "rows_removed": int(rows_removed),
        "rows_quarantined": int(rows_quarantined),
        "rows_out": int(rows_out),
        "logged_at": datetime.now(timezone.utc).isoformat()
    }
    CLEANING_STEP_LOG.append(entry)

    if spark_session is None:
        try:
            out_dir = MODULE_DIR.parent / "02_Data" / "cleaned_data"
            out_dir.mkdir(parents=True, exist_ok=True)
            csv_file = out_dir / "cleaning_step_log.csv"
            file_exists = csv_file.exists()
            with open(csv_file, "a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=[
                    "batch_id", "step_name", "target_table", "rows_in",
                    "rows_changed", "rows_removed", "rows_quarantined", "rows_out", "logged_at"
                ])
                if not file_exists:
                    writer.writeheader()
                writer.writerow(entry)
        except Exception as e:
            print(f"[WARN] Failed to write cleaning step log to CSV: {e}")
    else:
        try:
            from pyspark.sql import Row
            log_table = config.get_table_fqn("SILVER", "cleaning_step_log")
            dbx_row = {
                "step_name": str(step_name),
                "table_name": str(target_table),
                "rows_in": int(rows_in),
                "rows_changed": int(rows_changed),
                "rows_removed": int(rows_removed),
                "rows_quarantined": int(rows_quarantined),
                "logged_at": datetime.now(timezone.utc)
            }
            spark_session.createDataFrame([Row(**dbx_row)]).write.format("delta").mode("append").saveAsTable(log_table)
        except Exception as e:
            print(f"[WARN] Failed to write cleaning step log to Spark Delta table: {e}")

    return entry


# ==============================================================================
# 2. THERMODYNAMIC HEAT RATE BOUNDARY VALIDATION
# ==============================================================================

def calculate_and_validate_heat_rate(
    fuel_mmbtu_val: Any,
    netgen_mwh_val: Any,
    prime_mover_code: Optional[str] = None,
    energy_source_code: Optional[str] = None,
) -> Tuple[Optional[float], bool, Optional[str]]:
    """
    Calculates Heat Rate (Btu/kWh) = (Fuel MMBtu * 1,000) / NetGen MWh.
    Validates combustion prime movers against technology thermodynamic boundaries while
    allowing negative NetGen maintenance draws and non-thermal renewables (3,412 Btu/kWh).
    """
    fuel_mmbtu = try_cast_float(fuel_mmbtu_val)
    netgen_mwh = try_cast_float(netgen_mwh_val)

    if fuel_mmbtu is None or netgen_mwh is None:
        return None, True, "MISSING_THERMAL_INPUTS"
    if netgen_mwh < 0:
        return None, True, "STATION_SERVICE_EXCEEDS_OUTPUT"
    if netgen_mwh == 0:
        return None, True, "ZERO_GENERATION_STANDBY"

    pm = (prime_mover_code or "").upper().strip()
    fuel = (energy_source_code or "").upper().strip()
    heat_rate = (fuel_mmbtu * 1000.0) / netgen_mwh

    if pm in NON_THERMAL_PRIME_MOVERS or fuel in NON_THERMAL_FUEL_CODES or fuel_mmbtu == 0.0:
        return round(heat_rate, 2), True, "NON_THERMAL_GENERATION"

    bounds_cfg = config.DATA_QUALITY_RULES.get("HEAT_RATE_BOUNDS", {})
    if pm in ["CA", "CT", "CS", "CC"]:
        bounds = bounds_cfg.get("CCGT", {"min": 5000, "max": 14000})
        category = "CCGT"
    elif pm in ["ST"]:
        bounds = bounds_cfg.get("COAL_ST", {"min": 8500, "max": 18000})
        category = "COAL_ST"
    elif pm in ["GT"]:
        bounds = bounds_cfg.get("PEAKER_GT", {"min": 9000, "max": 22000})
        category = "PEAKER_GT"
    else:
        bounds = bounds_cfg.get("GENERAL_THERMAL", {"min": 4500, "max": 30000})
        category = "GENERAL_THERMAL"

    if heat_rate < bounds["min"] or heat_rate > bounds["max"]:
        reason = f"HEAT_RATE_OUT_OF_BOUNDS_{category}_{round(heat_rate, 1)}_LIMITS_{bounds['min']}_{bounds['max']}"
        return round(heat_rate, 2), False, reason

    return round(heat_rate, 2), True, "PHYSICALLY_VALID"


# ==============================================================================
# 3. DEAD-LETTER QUARANTINE ROUTER (`dwbi_catalog.quarantine.rejected_records`)
# ==============================================================================

def quarantine_record(
    batch_id: str,
    source_system: str,
    source_table: str,
    source_row_identifier: str,
    rejection_reason: str,
    raw_payload: Dict[str, Any],
    spark_session=None
) -> Dict[str, Any]:
    """Routes an anomalous or sentinel-corrupted record to QUARANTINE_HISTORY."""
    record = {
        "batch_id": batch_id,
        "source_system": source_system,
        "source_table": source_table,
        "source_row_identifier": str(source_row_identifier),
        "rejection_reason": rejection_reason,
        "raw_payload_json": json.dumps(raw_payload, default=str),
        "rejected_at": datetime.now(timezone.utc).isoformat()
    }
    QUARANTINE_HISTORY.append(record)
    return record


# ==============================================================================
# 4. PURE-PYTHON CONFORMANCE TRANSFORMERS (OFFLINE / SYNTHETIC TESTS)
# ==============================================================================

def conform_plants(
    raw_plants: List[Dict[str, Any]],
    batch_id: str,
    spark_session=None
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Conforms and deduplicates EIA-860 plant master records, preferring latest _report_year."""
    conformed: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []
    rows_in = len(raw_plants)
    rows_changed = 0
    rows_removed = 0
    seen_plants: Dict[int, int] = {}

    ordered_rows = sorted(
        enumerate(raw_plants),
        key=lambda item: (try_cast_int(item[1].get("_report_year")) or 0, item[0]),
    )

    for _, row in ordered_rows:
        raw_code = row.get("plant_code") or row.get("plant_id")
        orispl = try_cast_int(raw_code)

        if orispl is None or orispl <= 0:
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="EIA-860",
                source_table="bronze_staging.raw_eia860_plant",
                source_row_identifier=str(raw_code),
                rejection_reason="INVALID_ORISPL_CODE",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        raw_name = row.get("plant_name", "UNKNOWN")
        std_name = standardize_text(raw_name, mode="title") or "Unknown Plant"
        raw_county = row.get("county", row.get("county_name"))
        std_county = standardize_text(raw_county, mode="title")
        raw_util = row.get("utility_name")
        std_util = standardize_text(raw_util, mode="title")
        raw_state = str(row.get("state", row.get("state_code", "")))
        std_state = (standardize_text(raw_state, mode="upper") or "")[:2]
        raw_ba = row.get("balancing_authority_code") or row.get("balancing_auth_code") or row.get("ba_code")
        std_ba = standardize_text(raw_ba, mode="upper")

        if (std_name != raw_name or std_county != raw_county or
                std_util != raw_util or std_state != raw_state or std_ba != raw_ba):
            rows_changed += 1

        chp_flag = str(row.get("is_combined_heat_power", row.get("combined_heat_and_power_plant", ""))).strip().upper()
        plant_rec = {
            "orispl_code": orispl,
            "plant_name": std_name,
            "utility_id": try_cast_int(row.get("utility_id")),
            "utility_name": std_util,
            "state_code": std_state,
            "county_name": std_county,
            "latitude": try_cast_float(row.get("latitude")),
            "longitude": try_cast_float(row.get("longitude")),
            "ba_code": std_ba,
            "is_combined_heat_power": chp_flag in ["Y", "YES", "TRUE", "1"],
            "_batch_id": batch_id,
            "_conformed_at": datetime.now(timezone.utc).isoformat()
        }

        if orispl in seen_plants:
            rows_removed += 1
            conformed[seen_plants[orispl]] = plant_rec
        else:
            seen_plants[orispl] = len(conformed)
            conformed.append(plant_rec)

    record_cleaning_step(
        batch_id=batch_id,
        step_name="CONFORM_PLANTS",
        target_table="silver_plants",
        rows_in=rows_in,
        rows_changed=rows_changed,
        rows_removed=rows_removed,
        rows_quarantined=len(quarantined),
        rows_out=len(conformed),
        spark_session=spark_session,
    )
    return conformed, quarantined


def conform_generators_scd2(
    raw_generators: List[Dict[str, Any]],
    batch_id: str,
    existing_dim_records: Optional[List[Dict[str, Any]]] = None,
    effective_timestamp: Optional[str] = None,
    spark_session=None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Applies SCD Type 2 tracking to generators on (orispl_code, generator_id).
    Supports multi-year `_report_year` progression as well as intra-batch dedup when no years vary.
    """
    default_ts = effective_timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    open_infinity = "9999-12-31 23:59:59"
    rows_in = len(raw_generators)
    rows_changed = 0
    rows_removed = 0
    quarantined: List[Dict[str, Any]] = []

    existing_map: Dict[Tuple[int, str], Dict[str, Any]] = {}
    historical_records: List[Dict[str, Any]] = []
    if existing_dim_records:
        for rec in existing_dim_records:
            if rec.get("is_current", True):
                k = (rec.get("orispl_code"), str(rec.get("generator_id")).strip().upper())
                existing_map[k] = dict(rec)
            else:
                historical_records.append(dict(rec))

    has_multi_year = len({
        try_cast_int(r.get("_report_year"))
        for r in raw_generators
        if try_cast_int(r.get("_report_year")) is not None
    }) > 1

    if not existing_dim_records and not has_multi_year:
        deduped_raw: Dict[Tuple[int, str], Dict[str, Any]] = {}
        for row in raw_generators:
            raw_code = row.get("plant_code") or row.get("plant_id")
            orispl = try_cast_int(raw_code)
            gen_id = standardize_text(row.get("generator_id", ""), mode="upper")
            if orispl is None or not gen_id:
                quarantined.append(quarantine_record(
                    batch_id=batch_id,
                    source_system="EIA-860",
                    source_table="bronze_staging.raw_eia860_generator",
                    source_row_identifier=f"{raw_code}_{gen_id}",
                    rejection_reason="MISSING_GENERATOR_NATURAL_KEY",
                    raw_payload=row,
                    spark_session=spark_session,
                ))
                continue
            nat_key = (orispl, gen_id)
            if nat_key in deduped_raw:
                rows_removed += 1
            deduped_raw[nat_key] = row
        update_rows = list(deduped_raw.values())
    else:
        valid_rows: List[Tuple[int, Dict[str, Any]]] = []
        for idx, row in enumerate(raw_generators):
            raw_code = row.get("plant_code") or row.get("plant_id")
            orispl = try_cast_int(raw_code)
            gen_id = standardize_text(row.get("generator_id", ""), mode="upper")
            if orispl is None or not gen_id:
                quarantined.append(quarantine_record(
                    batch_id=batch_id,
                    source_system="EIA-860",
                    source_table="bronze_staging.raw_eia860_generator",
                    source_row_identifier=f"{raw_code}_{gen_id}",
                    rejection_reason="MISSING_GENERATOR_NATURAL_KEY",
                    raw_payload=row,
                    spark_session=spark_session,
                ))
                continue
            valid_rows.append((idx, row))
        if has_multi_year:
            valid_rows.sort(key=lambda pair: (try_cast_int(pair[1].get("_report_year")) or 0, pair[0]))
        update_rows = [r for _, r in valid_rows]

    conformed_updates = list(historical_records)

    for row in update_rows:
        raw_code = row.get("plant_code") or row.get("plant_id")
        orispl = try_cast_int(raw_code)
        gen_id = standardize_text(row.get("generator_id", ""), mode="upper")
        nat_key = (orispl, gen_id)

        raw_status = row.get("status", row.get("operating_status", "OP"))
        std_status = standardize_text(raw_status, mode="upper") or "OP"
        capacity_mw = try_cast_float(row.get("nameplate_capacity_mw"))
        pm = standardize_text(row.get("prime_mover", row.get("prime_mover_code", "")), mode="upper") or ""
        energy = standardize_text(row.get("energy_source_1", row.get("primary_energy_source", "")), mode="upper") or ""

        rep_yr = try_cast_int(row.get("_report_year"))
        row_effective_time = row.get("valid_from") or (f"{rep_yr}-01-01 00:00:00" if rep_yr else default_ts)

        if nat_key in existing_map:
            prior = existing_map[nat_key]
            prior_status = str(prior.get("operating_status", "")).strip().upper()
            prior_cap = try_cast_float(prior.get("nameplate_capacity_mw"))

            if prior_status != std_status or (capacity_mw is not None and prior_cap != capacity_mw):
                rows_changed += 1
                prior["valid_to"] = row_effective_time
                prior["is_current"] = False
                conformed_updates.append(dict(prior))

                new_version = dict(prior)
                new_version["operating_status"] = std_status
                if capacity_mw is not None:
                    new_version["nameplate_capacity_mw"] = capacity_mw
                new_version["valid_from"] = row_effective_time
                new_version["valid_to"] = open_infinity
                new_version["is_current"] = True
                new_version["_batch_id"] = batch_id
                existing_map[nat_key] = new_version
            elif has_multi_year:
                rows_removed += 1
        else:
            if std_status != raw_status or pm != row.get("prime_mover") or energy != row.get("energy_source_1"):
                rows_changed += 1
            existing_map[nat_key] = {
                "orispl_code": orispl,
                "generator_id": gen_id,
                "prime_mover_code": pm,
                "primary_energy_source": energy,
                "nameplate_capacity_mw": capacity_mw,
                "operating_status": std_status,
                "operating_year": try_cast_int(row.get("operating_year")),
                "planned_retirement_year": try_cast_int(row.get("retirement_year", row.get("planned_retirement_year"))),
                "valid_from": row_effective_time,
                "valid_to": open_infinity,
                "is_current": True,
                "_batch_id": batch_id
            }

    conformed_inserts = list(existing_map.values())
    all_conformed = conformed_updates + conformed_inserts
    rows_out_step = (rows_in - rows_removed - len(quarantined)) if (existing_dim_records or has_multi_year) else len(all_conformed)
    record_cleaning_step(
        batch_id=batch_id,
        step_name="CONFORM_GENERATORS_SCD2_UPDATES" if existing_dim_records else "CONFORM_GENERATORS_SCD2",
        target_table="silver_generators",
        rows_in=rows_in,
        rows_changed=rows_changed,
        rows_removed=rows_removed,
        rows_quarantined=len(quarantined),
        rows_out=rows_out_step,
        spark_session=spark_session,
    )
    return all_conformed, quarantined


def conform_monthly_generation(
    raw_gen_records: List[Dict[str, Any]],
    batch_id: str,
    spark_session=None
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Conforms EIA-923 Monthly Generation & Fuel data:
    - If row has `month` (synthetic/test row), processes that month directly.
    - If wide real EIA-923 row lacks `month`, unpivots all 12 months (`january..december`)
      and uses `elec_mmbtu_*` / `tot_mmbtu_*` (never confusing physical units with MMBtu).
    - Validates thermal heat rates and tolerates negative maintenance net generation.
    """
    conformed: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []
    rows_in = 0
    rows_changed = 0
    rows_removed = 0

    for row in raw_gen_records:
        raw_code = row.get("plant_id") or row.get("plant_code")
        orispl = try_cast_int(raw_code)
        raw_name = row.get("plant_name")
        std_name = standardize_text(raw_name, mode="title")
        raw_pm = row.get("reported_prime_mover") or row.get("prime_mover_code") or ""
        pm = standardize_text(raw_pm, mode="upper") or ""
        raw_fuel = row.get("reported_fuel_type_code") or row.get("reported_fuel_type") or row.get("energy_source_code") or ""
        fuel_code = standardize_text(raw_fuel, mode="upper") or ""
        year_val = try_cast_int(row.get("YEAR") or row.get("year")) or 2023

        explicit_month = row.get("MONTH") if row.get("MONTH") is not None else row.get("month")
        if explicit_month is not None:
            month_slices = [(
                try_cast_int(explicit_month) or 1,
                row.get("quantity_january") if row.get("quantity_january") is not None else (row.get("elec_mmbtu_january") or row.get("tot_mmbtu_january") or row.get("total_fuel_consumption_mmbtu")),
                row.get("quantity_january") if row.get("quantity_january") is not None else (row.get("tot_mmbtu_january") or row.get("total_fuel_consumption_mmbtu")),
                row.get("netgen_january") if row.get("netgen_january") is not None else row.get("net_generation_megawatthours"),
            )]
        else:
            month_slices = []
            for m_num_str, m_name in MONTH_NAMES:
                ng_raw = row.get(f"netgen_{m_name}")
                elec_raw = row.get(f"elec_mmbtu_{m_name}")
                tot_raw = row.get(f"tot_mmbtu_{m_name}")
                qty_raw = row.get(f"quantity_{m_name}")
                if ng_raw is None and elec_raw is None and tot_raw is None and qty_raw is None:
                    continue
                if is_sentinel(ng_raw) and is_sentinel(elec_raw) and is_sentinel(tot_raw):
                    continue
                month_slices.append((
                    int(m_num_str),
                    elec_raw if elec_raw is not None else (tot_raw if tot_raw is not None else qty_raw),
                    tot_raw if tot_raw is not None else (elec_raw if elec_raw is not None else qty_raw),
                    ng_raw,
                ))

        if not month_slices:
            month_slices = [(1, row.get("quantity_january"), row.get("quantity_january"), row.get("netgen_january"))]

        for month_val, elec_fuel_raw, tot_fuel_raw, netgen_raw in month_slices:
            rows_in += 1
            if orispl is None:
                quarantined.append(quarantine_record(
                    batch_id=batch_id,
                    source_system="EIA-923",
                    source_table="bronze_staging.raw_eia923_monthly_generation",
                    source_row_identifier=str(raw_code),
                    rejection_reason="INVALID_PLANT_ID",
                    raw_payload=row,
                    spark_session=spark_session,
                ))
                continue

            elec_mmbtu_clean = try_cast_float(elec_fuel_raw)
            tot_mmbtu_clean = try_cast_float(tot_fuel_raw)
            netgen_clean = try_cast_float(netgen_raw)
            sentinel_coerced = is_sentinel(elec_fuel_raw) or is_sentinel(tot_fuel_raw) or is_sentinel(netgen_raw)

            if (std_name != raw_name or pm != str(raw_pm).strip() or
                    fuel_code != str(raw_fuel).strip() or sentinel_coerced):
                rows_changed += 1

            month_start_date_key = year_val * 10000 + (month_val * 100) + 1
            fuel_for_hr = elec_mmbtu_clean if elec_mmbtu_clean is not None else 0.0
            fuel_total = tot_mmbtu_clean if tot_mmbtu_clean is not None else fuel_for_hr

            heat_rate, is_valid, hr_status = calculate_and_validate_heat_rate(
                fuel_mmbtu_val=fuel_for_hr,
                netgen_mwh_val=netgen_clean,
                prime_mover_code=pm,
                energy_source_code=fuel_code,
            )

            if not is_valid:
                quarantined.append(quarantine_record(
                    batch_id=batch_id,
                    source_system="EIA-923",
                    source_table="bronze_staging.raw_eia923_monthly_generation",
                    source_row_identifier=f"{orispl}_{pm}_{fuel_code}_{month_start_date_key}",
                    rejection_reason=hr_status or "HEAT_RATE_OUT_OF_BOUNDS",
                    raw_payload=row,
                    spark_session=spark_session,
                ))
                continue

            conformed.append({
                "orispl_code": orispl,
                "plant_name": std_name,
                "prime_mover_code": pm,
                "energy_source_code": fuel_code,
                "year": year_val,
                "month_start_date_key": month_start_date_key,
                "net_generation_mwh": netgen_clean if netgen_clean is not None else 0.0,
                "fuel_consumed_mmbtu": fuel_total,
                "avg_heat_rate_btu_kwh": heat_rate,
                "heat_rate_validation_code": hr_status,
                "_batch_id": batch_id,
                "_conformed_at": datetime.now(timezone.utc).isoformat()
            })

    record_cleaning_step(
        batch_id=batch_id,
        step_name="CONFORM_MONTHLY_GENERATION",
        target_table="silver_monthly_generation",
        rows_in=rows_in,
        rows_changed=rows_changed,
        rows_removed=rows_removed,
        rows_quarantined=len(quarantined),
        rows_out=len(conformed),
        spark_session=spark_session,
    )
    return conformed, quarantined


def conform_weather_hourly(
    raw_weather_records: List[Dict[str, Any]],
    batch_id: str,
    spark_session=None
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Conforms NOAA ISD Weather observations and coerces -9999 sensor dropouts to NULL."""
    conformed: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []
    rows_in = len(raw_weather_records)
    rows_changed = 0

    for row in raw_weather_records:
        raw_station = row.get("station_id", row.get("station", ""))
        station_id = standardize_text(raw_station, mode="upper") or "UNKNOWN"
        ts = row.get("timestamp_utc", row.get("timestamp", ""))

        if not ts or "BAD" in str(ts) or "CORRUPT" in str(ts) or station_id == "UNKNOWN":
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="NOAA-ISD",
                source_table="bronze_staging.raw_noaa_isd_weather",
                source_row_identifier=f"{station_id}_{ts}",
                rejection_reason="INVALID_OR_CORRUPT_TIMESTAMP",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        temp_raw = row.get("air_temperature_c", row.get("temperature", {}).get("value") if isinstance(row.get("temperature"), dict) else row.get("temperature"))
        wind_raw = row.get("wind_speed_mps", row.get("windSpeed", {}).get("value") if isinstance(row.get("windSpeed"), dict) else row.get("windSpeed"))

        temp_c = try_cast_float(temp_raw)
        wind_mps = try_cast_float(wind_raw)
        is_temp_sentinel = str(temp_raw).strip() in ["-9999", "-9999.0"] or is_sentinel(temp_raw)
        is_wind_sentinel = str(wind_raw).strip() in ["-9999", "-9999.0"] or is_sentinel(wind_raw)

        if station_id != str(raw_station).strip() or is_temp_sentinel or is_wind_sentinel:
            rows_changed += 1

        conformed.append({
            "station_id": station_id,
            "timestamp_utc": str(ts),
            "air_temperature_c": None if is_temp_sentinel else temp_c,
            "wind_speed_mps": None if is_wind_sentinel else wind_mps,
            "_batch_id": batch_id,
            "_conformed_at": datetime.now(timezone.utc).isoformat()
        })

    record_cleaning_step(
        batch_id=batch_id,
        step_name="CONFORM_WEATHER_HOURLY",
        target_table="silver_weather_hourly",
        rows_in=rows_in,
        rows_changed=rows_changed,
        rows_removed=0,
        rows_quarantined=len(quarantined),
        rows_out=len(conformed),
        spark_session=spark_session,
    )
    return conformed, quarantined


def conform_emissions_hourly(
    raw_emissions: List[Dict[str, Any]],
    batch_id: str,
    spark_session=None
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Conforms EPA CAMPD Hourly Smokestack Emissions and deduplicates on (orispl, unit, date_key, hour)."""
    conformed: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []
    rows_in = len(raw_emissions)
    rows_changed = 0
    rows_removed = 0
    seen_keys: Dict[Tuple[int, str, int, int], int] = {}

    for row in raw_emissions:
        raw_code = (row.get("oris_code") or row.get("facilityid") or row.get("facilityId") or
                    row.get("plant_code") or row.get("facility_id"))
        orispl = try_cast_int(raw_code)
        if orispl is None or orispl <= 0:
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="EPA-CAMPD",
                source_table="bronze_staging.raw_epa_hourly_emissions",
                source_row_identifier=str(raw_code),
                rejection_reason="INVALID_PLANT_ID",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        raw_unit = row.get("unit_id") or row.get("unitid") or row.get("unitId")
        unit_id = standardize_text(raw_unit, mode="upper")
        if not unit_id:
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="EPA-CAMPD",
                source_table="bronze_staging.raw_epa_hourly_emissions",
                source_row_identifier=f"{orispl}_UNKNOWN_UNIT",
                rejection_reason="MISSING_UNIT_ID",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        raw_date = row.get("date_observed") or row.get("date")
        date_key = None
        if raw_date is not None:
            clean_date_str = str(raw_date).strip().replace("-", "")
            if len(clean_date_str) == 8 and clean_date_str.isdigit():
                date_key = try_cast_int(clean_date_str)

        if date_key is None or date_key < 19000101 or date_key > 21000101:
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="EPA-CAMPD",
                source_table="bronze_staging.raw_epa_hourly_emissions",
                source_row_identifier=f"{orispl}_{unit_id}_{raw_date}",
                rejection_reason="INVALID_DATE_FORMAT",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        raw_hour = row.get("hour_observed") if row.get("hour_observed") is not None else row.get("hour")
        hour_of_day = try_cast_int(raw_hour)
        if hour_of_day is None or hour_of_day < 0 or hour_of_day > 23:
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="EPA-CAMPD",
                source_table="bronze_staging.raw_epa_hourly_emissions",
                source_row_identifier=f"{orispl}_{unit_id}_{date_key}_{raw_hour}",
                rejection_reason="INVALID_HOUR_RANGE",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        gross_raw = row.get("gross_load_mw") if row.get("gross_load_mw") is not None else (row.get("grossload") if row.get("grossload") is not None else row.get("grossLoad"))
        heat_raw = row.get("heat_input_mmbtu") if row.get("heat_input_mmbtu") is not None else (row.get("heatinput") if row.get("heatinput") is not None else row.get("heatInput"))
        so2_raw = row.get("so2_mass_lbs") if row.get("so2_mass_lbs") is not None else (row.get("so2mass") if row.get("so2mass") is not None else row.get("so2Mass"))
        nox_raw = row.get("nox_mass_lbs") if row.get("nox_mass_lbs") is not None else (row.get("noxmass") if row.get("noxmass") is not None else row.get("noxMass"))
        co2_raw = row.get("co2_mass_tons") if row.get("co2_mass_tons") is not None else (row.get("co2mass") if row.get("co2mass") is not None else row.get("co2Mass"))

        if is_sentinel(gross_raw) or is_sentinel(heat_raw) or is_sentinel(so2_raw) or is_sentinel(nox_raw) or is_sentinel(co2_raw):
            rows_changed += 1

        rec = {
            "orispl_code": orispl,
            "unit_id": unit_id,
            "date_key": date_key,
            "hour_of_day": hour_of_day,
            "gross_load_mw": try_cast_float(gross_raw),
            "heat_input_mmbtu": try_cast_float(heat_raw),
            "so2_mass_lbs": try_cast_float(so2_raw),
            "nox_mass_lbs": try_cast_float(nox_raw),
            "co2_mass_tons": try_cast_float(co2_raw),
            "_batch_id": batch_id,
            "_conformed_at": datetime.now(timezone.utc).isoformat()
        }

        dedup_key = (orispl, unit_id, date_key, hour_of_day)
        if dedup_key in seen_keys:
            rows_removed += 1
            conformed[seen_keys[dedup_key]] = rec
        else:
            seen_keys[dedup_key] = len(conformed)
            conformed.append(rec)

    record_cleaning_step(
        batch_id=batch_id,
        step_name="CONFORM_EMISSIONS_HOURLY",
        target_table="silver_emissions_hourly",
        rows_in=rows_in,
        rows_changed=rows_changed,
        rows_removed=rows_removed,
        rows_quarantined=len(quarantined),
        rows_out=len(conformed),
        spark_session=spark_session,
    )
    return conformed, quarantined


def conform_grid_hourly(
    raw_grid: List[Dict[str, Any]],
    batch_id: str,
    spark_session=None
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Conforms EIA-930 Hourly Grid Telemetry and deduplicates on (ba_code, date_key, hour)."""
    conformed: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []
    rows_in = len(raw_grid)
    rows_changed = 0
    rows_removed = 0
    seen_keys: Dict[Tuple[str, int, int], int] = {}

    for row in raw_grid:
        raw_ba = row.get("ba_code", row.get("balancing_auth_code"))
        ba_code = standardize_text(raw_ba, mode="upper")
        if not ba_code:
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="EIA-930",
                source_table="bronze_staging.raw_eia930_hourly_grid",
                source_row_identifier=f"UNKNOWN_BA_{row.get('timestamp_utc')}",
                rejection_reason="MISSING_BA_CODE",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        raw_ba_name = row.get("ba_name")
        ba_name = standardize_text(raw_ba_name, mode="title") or ba_code
        raw_ts = row.get("timestamp_utc", row.get("timestamp"))
        date_key = None
        hour_of_day = None
        if raw_ts is not None:
            try:
                dt = datetime.fromisoformat(str(raw_ts).strip().replace("Z", "+00:00"))
                date_key = int(dt.strftime("%Y%m%d"))
                hour_of_day = dt.hour
            except Exception:
                pass

        if date_key is None or hour_of_day is None:
            quarantined.append(quarantine_record(
                batch_id=batch_id,
                source_system="EIA-930",
                source_table="bronze_staging.raw_eia930_hourly_grid",
                source_row_identifier=f"{ba_code}_{raw_ts}",
                rejection_reason="INVALID_GRID_TIMESTAMP",
                raw_payload=row,
                spark_session=spark_session,
            ))
            continue

        if (ba_name != raw_ba_name or ba_code != raw_ba or
                is_sentinel(row.get("demand_mw")) or is_sentinel(row.get("demand_forecast_mw"))):
            rows_changed += 1

        rec = {
            "ba_code": ba_code,
            "ba_name": ba_name,
            "interconnect": str(row.get("interconnect", "Unknown")).strip(),
            "timestamp_utc": str(raw_ts),
            "date_key": date_key,
            "hour_of_day": hour_of_day,
            "demand_mw": try_cast_float(row.get("demand_mw")),
            "demand_forecast_mw": try_cast_float(row.get("demand_forecast_mw")),
            "gen_coal_mw": try_cast_float(row.get("gen_coal_mw")),
            "gen_natgas_mw": try_cast_float(row.get("gen_natgas_mw", row.get("gen_gas_mw"))),
            "gen_nuclear_mw": try_cast_float(row.get("gen_nuclear_mw")),
            "gen_hydro_mw": try_cast_float(row.get("gen_hydro_mw")),
            "gen_wind_mw": try_cast_float(row.get("gen_wind_mw")),
            "gen_solar_mw": try_cast_float(row.get("gen_solar_mw")),
            "net_interchange_mw": try_cast_float(row.get("net_interchange_mw")),
            "_batch_id": batch_id,
            "_conformed_at": datetime.now(timezone.utc).isoformat()
        }

        dedup_key = (ba_code, date_key, hour_of_day)
        if dedup_key in seen_keys:
            rows_removed += 1
            conformed[seen_keys[dedup_key]] = rec
        else:
            seen_keys[dedup_key] = len(conformed)
            conformed.append(rec)

    record_cleaning_step(
        batch_id=batch_id,
        step_name="CONFORM_GRID_HOURLY",
        target_table="silver_grid_hourly",
        rows_in=rows_in,
        rows_changed=rows_changed,
        rows_removed=rows_removed,
        rows_quarantined=len(quarantined),
        rows_out=len(conformed),
        spark_session=spark_session,
    )
    return conformed, quarantined


# ==============================================================================
# 5. DISTRIBUTED PYSPARK SILVER CONFORMANCE (DATABRICKS SERVERLESS / 5.7M+ ROWS)
# ==============================================================================

def _spark_clean_str(col_expr):
    """Coerces documented federal sentinels and collapses internal whitespace."""
    from pyspark.sql import functions as F
    trimmed = F.regexp_replace(F.trim(col_expr.cast("string")), r"\s+", " ")
    return F.when(
        col_expr.isNull() | F.upper(trimmed).isin(SENTINEL_STRINGS),
        F.lit(None).cast("string"),
    ).otherwise(trimmed)


def _col_or_null(df, *names: str):
    """Returns first matching column in DataFrame or literal NULL string."""
    from pyspark.sql import functions as F
    for n in names:
        if n in df.columns:
            return F.col(n)
    return F.lit(None).cast("string")


def _spark_try_double_sql(sql_col_name: str):
    """ANSI-safe Spark SQL string expression for TRY_CAST DOUBLE + sentinel coercion."""
    from pyspark.sql import functions as F
    sentinels_sql = ", ".join(f"'{s}'" for s in SENTINEL_STRINGS)
    return F.expr(f"""
        CASE
            WHEN `{sql_col_name}` IS NULL THEN CAST(NULL AS DOUBLE)
            WHEN UPPER(TRIM(CAST(`{sql_col_name}` AS STRING))) IN ({sentinels_sql}) THEN CAST(NULL AS DOUBLE)
            WHEN try_cast(regexp_replace(trim(CAST(`{sql_col_name}` AS STRING)), ',', '') AS DOUBLE) = -9999.0 THEN CAST(NULL AS DOUBLE)
            ELSE try_cast(regexp_replace(trim(CAST(`{sql_col_name}` AS STRING)), ',', '') AS DOUBLE)
        END
    """)


def _spark_try_int_sql(sql_col_name: str):
    """ANSI-safe Spark SQL expression casting numeric strings via DOUBLE -> ROUND -> INT."""
    from pyspark.sql import functions as F
    sentinels_sql = ", ".join(f"'{s}'" for s in SENTINEL_STRINGS)
    return F.expr(f"""
        CASE
            WHEN `{sql_col_name}` IS NULL THEN CAST(NULL AS INT)
            WHEN UPPER(TRIM(CAST(`{sql_col_name}` AS STRING))) IN ({sentinels_sql}) THEN CAST(NULL AS INT)
            WHEN try_cast(regexp_replace(trim(CAST(`{sql_col_name}` AS STRING)), ',', '') AS DOUBLE) = -9999.0 THEN CAST(NULL AS INT)
            ELSE CAST(ROUND(try_cast(regexp_replace(trim(CAST(`{sql_col_name}` AS STRING)), ',', '') AS DOUBLE)) AS INT)
        END
    """)


def _spark_write_quarantine(spark_session, bad_df, batch_id: str, source_system: str, source_table: str, id_col, reason_col) -> int:
    """Writes quarantined Spark rows into `dwbi_catalog.quarantine.rejected_records` and returns count."""
    from pyspark.sql import functions as F
    q_count = bad_df.count()
    if q_count == 0:
        return 0
    q_table = config.get_table_fqn("QUARANTINE", "rejected_records")
    payload_cols = [c for c in bad_df.columns if c not in {"_q_id", "_q_reason"}]
    q_out = bad_df.select(
        F.lit(batch_id).alias("batch_id"),
        F.lit(source_system).alias("source_system"),
        F.lit(source_table).alias("source_table"),
        id_col.cast("string").alias("source_row_identifier"),
        reason_col.cast("string").alias("rejection_reason"),
        F.to_json(F.struct(*[F.col(c) for c in payload_cols])).alias("raw_payload_json"),
        F.current_timestamp().alias("rejected_at"),
    )
    q_out.write.format("delta").mode("append").saveAsTable(q_table)
    return q_count


def _spark_conform_plants(spark_session, batch_id: str) -> Tuple[int, int]:
    from pyspark.sql import functions as F, Window

    src_fqn = config.get_table_fqn("BRONZE", "raw_eia860_plant")
    tgt_fqn = config.get_table_fqn("SILVER", "silver_plants_master")
    df = spark_session.read.table(src_fqn)
    rows_in = df.count()

    df_prep = (
        df.withColumn("_raw_plant_code", _col_or_null(df, "plant_code", "plant_id"))
        .withColumn("_raw_state", _col_or_null(df, "state", "state_code"))
        .withColumn("_raw_county", _col_or_null(df, "county", "county_name"))
        .withColumn("_raw_ba", _col_or_null(df, "balancing_authority_code", "balancing_auth_code", "ba_code"))
        .withColumn("_raw_chp", _col_or_null(df, "is_combined_heat_power", "combined_heat_and_power_plant"))
        .withColumn("_rep_year", _spark_try_int_sql("_report_year") if "_report_year" in df.columns else F.lit(0))
        .withColumn("orispl_code", _spark_try_int_sql("_raw_plant_code"))
        .withColumn("utility_id", _spark_try_int_sql("utility_id") if "utility_id" in df.columns else F.lit(None).cast("int"))
        .withColumn("latitude", _spark_try_double_sql("latitude") if "latitude" in df.columns else F.lit(None).cast("double"))
        .withColumn("longitude", _spark_try_double_sql("longitude") if "longitude" in df.columns else F.lit(None).cast("double"))
    )

    bad = df_prep.filter(F.col("orispl_code").isNull() | (F.col("orispl_code") <= 0))
    q_cnt = _spark_write_quarantine(
        spark_session, bad, batch_id, "EIA-860", "bronze_staging.raw_eia860_plant",
        F.coalesce(F.col("_raw_plant_code"), F.lit("NULL")), F.lit("INVALID_ORISPL_CODE"),
    )

    valid = (
        df_prep.filter(F.col("orispl_code").isNotNull() & (F.col("orispl_code") > 0))
        .withColumn("_orig_plant_name", F.coalesce(_col_or_null(df_prep, "plant_name"), F.lit("")))
        .withColumn("plant_name", F.coalesce(F.initcap(_spark_clean_str(F.col("_orig_plant_name"))), F.lit("Unknown Plant")))
        .withColumn("utility_name", F.initcap(_spark_clean_str(_col_or_null(df_prep, "utility_name"))))
        .withColumn("county_name", F.initcap(_spark_clean_str(F.col("_raw_county"))))
        .withColumn("state_code", F.substring(F.coalesce(F.upper(_spark_clean_str(F.col("_raw_state"))), F.lit("")), 1, 2))
        .withColumn("ba_code", F.upper(_spark_clean_str(F.col("_raw_ba"))))
        .withColumn("is_combined_heat_power", F.upper(F.trim(F.coalesce(F.col("_raw_chp"), F.lit("")))).isin(["Y", "YES", "TRUE", "1"]))
    )

    rows_changed_cnt = valid.filter(
        (F.col("plant_name") != F.col("_orig_plant_name")) |
        (F.col("state_code") != F.coalesce(F.col("_raw_state"), F.lit(""))) |
        (F.coalesce(F.col("ba_code"), F.lit("")) != F.coalesce(F.col("_raw_ba"), F.lit("")))
    ).count()

    w = Window.partitionBy("orispl_code").orderBy(
        F.col("_rep_year").desc_nulls_last(),
        _col_or_null(df_prep, "_ingested_at").desc_nulls_last(),
    )
    out = (
        valid.withColumn("_rn", F.row_number().over(w))
        .filter(F.col("_rn") == 1)
        .select(
            "orispl_code", "plant_name", "utility_id", "utility_name",
            "state_code", "county_name", "latitude", "longitude", "ba_code",
            "is_combined_heat_power",
            F.lit(batch_id).alias("_batch_id"),
            F.lit(datetime.now(timezone.utc).isoformat()).alias("_conformed_at"),
        )
    )
    out.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(tgt_fqn)
    rows_out = spark_session.table(tgt_fqn).count()
    rows_removed = max(0, (rows_in - q_cnt) - rows_out)
    record_cleaning_step(batch_id, "CONFORM_PLANTS", "silver_plants", rows_in, rows_changed_cnt, rows_removed, q_cnt, rows_out, spark_session)
    print(f"   ✓ Delta Table Saved: {tgt_fqn} ({rows_out:,} plants, {q_cnt:,} quarantined)")
    return rows_out, q_cnt


def _spark_conform_generators_scd2(spark_session, batch_id: str) -> Tuple[int, int]:
    from pyspark.sql import functions as F, Window

    src_fqn = config.get_table_fqn("BRONZE", "raw_eia860_generator")
    tgt_fqn = config.get_table_fqn("SILVER", "silver_generators_scd2")
    df = spark_session.read.table(src_fqn)
    rows_in = df.count()

    df_prep = (
        df.withColumn("_raw_plant_code", _col_or_null(df, "plant_code", "plant_id"))
        .withColumn("_raw_status", _col_or_null(df, "status", "operating_status"))
        .withColumn("_raw_pm", _col_or_null(df, "prime_mover", "prime_mover_code"))
        .withColumn("_raw_energy", _col_or_null(df, "energy_source_1", "primary_energy_source"))
        .withColumn("_raw_ret_yr", _col_or_null(df, "retirement_year", "planned_retirement_year"))
        .withColumn("_sheet", _col_or_null(df, "_source_sheet"))
        .withColumn("orispl_code", _spark_try_int_sql("_raw_plant_code"))
        .withColumn("generator_id", F.upper(_spark_clean_str(F.col("generator_id"))))
        .withColumn("operating_status", F.coalesce(F.upper(_spark_clean_str(F.col("_raw_status"))), F.lit("OP")))
        .withColumn("prime_mover_code", F.coalesce(F.upper(_spark_clean_str(F.col("_raw_pm"))), F.lit("")))
        .withColumn("primary_energy_source", F.coalesce(F.upper(_spark_clean_str(F.col("_raw_energy"))), F.lit("")))
        .withColumn("nameplate_capacity_mw", _spark_try_double_sql("nameplate_capacity_mw"))
        .withColumn("operating_year", _spark_try_int_sql("operating_year") if "operating_year" in df.columns else F.lit(None).cast("int"))
        .withColumn("planned_retirement_year", _spark_try_int_sql("_raw_ret_yr"))
        .withColumn("report_year", F.coalesce(_spark_try_int_sql("_report_year") if "_report_year" in df.columns else F.lit(2023), F.lit(2023)))
    )

    bad = df_prep.filter(F.col("orispl_code").isNull() | (F.col("orispl_code") <= 0) | F.col("generator_id").isNull() | (F.col("generator_id") == ""))
    q_cnt = _spark_write_quarantine(
        spark_session, bad, batch_id, "EIA-860", "bronze_staging.raw_eia860_generator",
        F.concat_ws("_", F.coalesce(F.col("_raw_plant_code"), F.lit("NULL")), F.coalesce(F.col("generator_id"), F.lit("NULL"))),
        F.lit("MISSING_GENERATOR_NATURAL_KEY"),
    )

    valid = df_prep.filter(F.col("orispl_code").isNotNull() & (F.col("orispl_code") > 0) & F.col("generator_id").isNotNull() & (F.col("generator_id") != ""))
    valid_cnt = valid.count()

    # Deduplicate within the same (orispl_code, generator_id, report_year), prioritizing Retired sheet if duplicated
    w_yr = Window.partitionBy("orispl_code", "generator_id", "report_year").orderBy(
        F.when(F.col("operating_status").isin(["RE", "CN", "IP"]), F.lit(1)).otherwise(F.lit(0)).desc(),
        _col_or_null(df_prep, "_ingested_at").desc_nulls_last(),
    )
    yearly = valid.withColumn("_rn", F.row_number().over(w_yr)).filter(F.col("_rn") == 1).drop("_rn")

    # Emit SCD2 versions across report_year whenever status or nameplate capacity changes
    w_scd = Window.partitionBy("orispl_code", "generator_id").orderBy(F.col("report_year").asc())
    transitions = (
        yearly.withColumn("_prev_status", F.lag("operating_status").over(w_scd))
        .withColumn("_prev_cap", F.lag("nameplate_capacity_mw").over(w_scd))
        .filter(
            F.col("_prev_status").isNull() |
            (F.col("operating_status") != F.col("_prev_status")) |
            (
                F.col("nameplate_capacity_mw").isNotNull() &
                (F.col("_prev_cap").isNull() | (F.col("nameplate_capacity_mw") != F.col("_prev_cap")))
            )
        )
    )

    w_ver = Window.partitionBy("orispl_code", "generator_id").orderBy(F.col("report_year").asc())
    out = (
        transitions.withColumn("valid_from", F.concat(F.col("report_year").cast("string"), F.lit("-01-01 00:00:00")))
        .withColumn("_next_valid_from", F.lead("valid_from").over(w_ver))
        .withColumn("valid_to", F.coalesce(F.col("_next_valid_from"), F.lit("9999-12-31 23:59:59")))
        .withColumn("is_current", F.col("_next_valid_from").isNull())
        .select(
            "orispl_code", "generator_id", "prime_mover_code", "primary_energy_source",
            "nameplate_capacity_mw", "operating_status", "operating_year", "planned_retirement_year",
            "valid_from", "valid_to", "is_current",
            F.lit(batch_id).alias("_batch_id"),
        )
    )
    out.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(tgt_fqn)
    rows_out = spark_session.table(tgt_fqn).count()
    rows_changed = max(0, transitions.filter(F.col("_prev_status").isNotNull()).count())
    rows_removed = max(0, valid_cnt - rows_out)
    record_cleaning_step(batch_id, "CONFORM_GENERATORS_SCD2", "silver_generators", rows_in, rows_changed, rows_removed, q_cnt, rows_out, spark_session)
    print(f"   ✓ Delta Table Saved: {tgt_fqn} ({rows_out:,} SCD2 rows, {rows_changed:,} historical transitions, {q_cnt:,} quarantined)")
    return rows_out, q_cnt


def _spark_conform_monthly_generation(spark_session, batch_id: str) -> Tuple[int, int]:
    from pyspark.sql import functions as F, Window

    src_fqn = config.get_table_fqn("BRONZE", "raw_eia923_monthly_generation")
    tgt_fqn = config.get_table_fqn("SILVER", "silver_monthly_generation")
    df = spark_session.read.table(src_fqn)

    # Unpivot all 12 months (`january..december`) cleanly using native Spark SQL stack(12, ...)
    stack_args = []
    for m_num_str, m_name in MONTH_NAMES:
        ng_col = f"`netgen_{m_name}`" if f"netgen_{m_name}" in df.columns else "CAST(NULL AS STRING)"
        em_col = f"`elec_mmbtu_{m_name}`" if f"elec_mmbtu_{m_name}" in df.columns else "CAST(NULL AS STRING)"
        tm_col = f"`tot_mmbtu_{m_name}`" if f"tot_mmbtu_{m_name}" in df.columns else "CAST(NULL AS STRING)"
        qt_col = f"`quantity_{m_name}`" if f"quantity_{m_name}" in df.columns else "CAST(NULL AS STRING)"
        stack_args.append(f"{m_num_str}, {ng_col}, {em_col}, {tm_col}, {qt_col}")
    stack_sql = f"stack(12, {', '.join(stack_args)}) AS (_month_num, _raw_netgen, _raw_elec_mmbtu, _raw_tot_mmbtu, _raw_qty)"

    unpivoted = df.select(
        _col_or_null(df, "plant_id", "plant_code").alias("_raw_plant_id"),
        _col_or_null(df, "plant_name").alias("_raw_plant_name"),
        _col_or_null(df, "reported_prime_mover", "prime_mover_code").alias("_raw_pm"),
        _col_or_null(df, "reported_fuel_type_code", "reported_fuel_type", "energy_source_code").alias("_raw_fuel"),
        _col_or_null(df, "year", "YEAR").alias("_raw_year"),
        _col_or_null(df, "_ingested_at").alias("_ingested_at"),
        F.expr(stack_sql),
    ).filter(
        ~(
            (F.col("_raw_netgen").isNull() | F.upper(F.trim(F.col("_raw_netgen"))).isin(SENTINEL_STRINGS)) &
            (F.col("_raw_elec_mmbtu").isNull() | F.upper(F.trim(F.col("_raw_elec_mmbtu"))).isin(SENTINEL_STRINGS)) &
            (F.col("_raw_tot_mmbtu").isNull() | F.upper(F.trim(F.col("_raw_tot_mmbtu"))).isin(SENTINEL_STRINGS))
        )
    )

    df_typed = (
        unpivoted.withColumn("orispl_code", _spark_try_int_sql("_raw_plant_id"))
        .withColumn("plant_name", F.initcap(_spark_clean_str(F.col("_raw_plant_name"))))
        .withColumn("prime_mover_code", F.coalesce(F.upper(_spark_clean_str(F.col("_raw_pm"))), F.lit("")))
        .withColumn("energy_source_code", F.coalesce(F.upper(_spark_clean_str(F.col("_raw_fuel"))), F.lit("")))
        .withColumn("year", F.coalesce(_spark_try_int_sql("_raw_year"), F.lit(2023)))
        .withColumn("month_start_date_key", F.col("year") * 10000 + F.col("_month_num") * 100 + 1)
        .withColumn("_netgen_clean", _spark_try_double_sql("_raw_netgen"))
        .withColumn("_elec_mmbtu_clean", _spark_try_double_sql("_raw_elec_mmbtu"))
        .withColumn("_tot_mmbtu_clean", _spark_try_double_sql("_raw_tot_mmbtu"))
        .withColumn("_qty_clean", _spark_try_double_sql("_raw_qty"))
        .withColumn("net_generation_mwh", F.coalesce(F.col("_netgen_clean"), F.lit(0.0)))
        .withColumn("_fuel_hr_mmbtu", F.coalesce(F.col("_elec_mmbtu_clean"), F.col("_tot_mmbtu_clean"), F.col("_qty_clean"), F.lit(0.0)))
        .withColumn("fuel_consumed_mmbtu", F.coalesce(F.col("_tot_mmbtu_clean"), F.col("_elec_mmbtu_clean"), F.col("_qty_clean"), F.lit(0.0)))
    )
    rows_in = df_typed.count()

    # Deduplicate overlapping year snapshots
    w_dedup = Window.partitionBy("orispl_code", "prime_mover_code", "energy_source_code", "month_start_date_key").orderBy(
        F.col("_ingested_at").desc_nulls_last()
    )
    deduped = df_typed.withColumn("_rn", F.row_number().over(w_dedup)).filter(F.col("_rn") == 1).drop("_rn")
    rows_removed = max(0, rows_in - deduped.count())

    # Vectorized thermodynamic heat rate calculation & validation
    bounds = config.DATA_QUALITY_RULES.get("HEAT_RATE_BOUNDS", {})
    ccgt_b = bounds.get("CCGT", {"min": 5000, "max": 14000})
    coal_b = bounds.get("COAL_ST", {"min": 8500, "max": 18000})
    gt_b = bounds.get("PEAKER_GT", {"min": 9000, "max": 22000})
    gen_b = bounds.get("GENERAL_THERMAL", {"min": 4500, "max": 30000})

    non_thermal_cond = (
        F.col("prime_mover_code").isin(list(NON_THERMAL_PRIME_MOVERS)) |
        F.col("energy_source_code").isin(list(NON_THERMAL_FUEL_CODES)) |
        (F.col("_fuel_hr_mmbtu") == 0.0)
    )

    evaluated = (
        deduped.withColumn(
            "_raw_hr",
            F.when((F.col("_netgen_clean").isNotNull()) & (F.col("_netgen_clean") > 0), F.round((F.col("_fuel_hr_mmbtu") * 1000.0) / F.col("_netgen_clean"), 2)),
        )
        .withColumn(
            "_hr_min",
            F.when(F.col("prime_mover_code").isin(["CA", "CT", "CS", "CC"]), F.lit(float(ccgt_b["min"])))
            .when(F.col("prime_mover_code") == "ST", F.lit(float(coal_b["min"])))
            .when(F.col("prime_mover_code") == "GT", F.lit(float(gt_b["min"])))
            .otherwise(F.lit(float(gen_b["min"]))),
        )
        .withColumn(
            "_hr_max",
            F.when(F.col("prime_mover_code").isin(["CA", "CT", "CS", "CC"]), F.lit(float(ccgt_b["max"])))
            .when(F.col("prime_mover_code") == "ST", F.lit(float(coal_b["max"])))
            .when(F.col("prime_mover_code") == "GT", F.lit(float(gt_b["max"])))
            .otherwise(F.lit(float(gen_b["max"]))),
        )
        .withColumn(
            "_hr_cat",
            F.when(F.col("prime_mover_code").isin(["CA", "CT", "CS", "CC"]), F.lit("CCGT"))
            .when(F.col("prime_mover_code") == "ST", F.lit("COAL_ST"))
            .when(F.col("prime_mover_code") == "GT", F.lit("PEAKER_GT"))
            .otherwise(F.lit("GENERAL_THERMAL")),
        )
        .withColumn(
            "heat_rate_validation_code",
            F.when(F.col("orispl_code").isNull(), F.lit("INVALID_PLANT_ID"))
            .when(F.col("_netgen_clean").isNull(), F.lit("MISSING_THERMAL_INPUTS"))
            .when(F.col("_netgen_clean") < 0, F.lit("STATION_SERVICE_EXCEEDS_OUTPUT"))
            .when(F.col("_netgen_clean") == 0, F.lit("ZERO_GENERATION_STANDBY"))
            .when(non_thermal_cond, F.lit("NON_THERMAL_GENERATION"))
            .when((F.col("_raw_hr") < F.col("_hr_min")) | (F.col("_raw_hr") > F.col("_hr_max")),
                  F.concat(F.lit("HEAT_RATE_OUT_OF_BOUNDS_"), F.col("_hr_cat"), F.lit("_"), F.col("_raw_hr").cast("string")))
            .otherwise(F.lit("PHYSICALLY_VALID")),
        )
        .withColumn(
            "avg_heat_rate_btu_kwh",
            F.when(F.col("heat_rate_validation_code").isin(["PHYSICALLY_VALID", "NON_THERMAL_GENERATION"]), F.col("_raw_hr")).otherwise(F.lit(None).cast("double")),
        )
    )

    is_invalid = (F.col("orispl_code").isNull()) | F.col("heat_rate_validation_code").startswith("HEAT_RATE_OUT_OF_BOUNDS")
    bad = evaluated.filter(is_invalid)
    q_cnt = _spark_write_quarantine(
        spark_session, bad, batch_id, "EIA-923", "bronze_staging.raw_eia923_monthly_generation",
        F.concat_ws("_", F.coalesce(F.col("orispl_code").cast("string"), F.col("_raw_plant_id")), F.col("prime_mover_code"), F.col("energy_source_code"), F.col("month_start_date_key").cast("string")),
        F.col("heat_rate_validation_code"),
    )

    valid = evaluated.filter(~is_invalid)
    rows_changed_cnt = valid.filter(
        F.upper(F.trim(F.coalesce(F.col("_raw_netgen"), F.lit("")))).isin(SENTINEL_STRINGS) |
        F.upper(F.trim(F.coalesce(F.col("_raw_elec_mmbtu"), F.lit("")))).isin(SENTINEL_STRINGS)
    ).count()

    out = valid.select(
        "orispl_code", "plant_name", "prime_mover_code", "energy_source_code",
        "year", "month_start_date_key", "net_generation_mwh", "fuel_consumed_mmbtu",
        "avg_heat_rate_btu_kwh", "heat_rate_validation_code",
        F.lit(batch_id).alias("_batch_id"),
        F.lit(datetime.now(timezone.utc).isoformat()).alias("_conformed_at"),
    )
    out.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(tgt_fqn)
    rows_out = spark_session.table(tgt_fqn).count()
    record_cleaning_step(batch_id, "CONFORM_MONTHLY_GENERATION", "silver_monthly_generation", rows_in, rows_changed_cnt, rows_removed, q_cnt, rows_out, spark_session)
    print(f"   ✓ Delta Table Saved: {tgt_fqn} ({rows_out:,} monthly rows across 12 months, {q_cnt:,} quarantined)")
    return rows_out, q_cnt


def _spark_conform_weather_hourly(spark_session, batch_id: str) -> Tuple[int, int]:
    from pyspark.sql import functions as F, Window

    src_fqn = config.get_table_fqn("BRONZE", "raw_noaa_isd_weather")
    tgt_fqn = config.get_table_fqn("SILVER", "silver_weather_hourly")
    df = spark_session.read.table(src_fqn)
    rows_in = df.count()

    df_prep = (
        df.withColumn("_raw_station", _col_or_null(df, "station_id", "station"))
        .withColumn("_raw_ts", _col_or_null(df, "timestamp_utc", "timestamp"))
        .withColumn("station_id", F.coalesce(F.upper(_spark_clean_str(F.col("_raw_station"))), F.lit("UNKNOWN")))
        .withColumn("_parsed_ts", F.expr("try_to_timestamp(trim(CAST(_raw_ts AS STRING)))"))
        .withColumn("air_temperature_c", _spark_try_double_sql("air_temperature_c"))
        .withColumn("wind_speed_mps", _spark_try_double_sql("wind_speed_mps"))
    )

    is_bad = (F.col("station_id") == "UNKNOWN") | F.col("_parsed_ts").isNull()
    bad = df_prep.filter(is_bad)
    q_cnt = _spark_write_quarantine(
        spark_session, bad, batch_id, "NOAA-ISD", "bronze_staging.raw_noaa_isd_weather",
        F.concat_ws("_", F.col("station_id"), F.coalesce(F.col("_raw_ts"), F.lit("NULL"))),
        F.lit("INVALID_OR_CORRUPT_TIMESTAMP"),
    )

    valid = df_prep.filter(~is_bad)
    rows_changed_cnt = valid.filter(
        F.col("air_temperature_c").isNull() | F.col("wind_speed_mps").isNull() |
        (F.col("station_id") != F.trim(F.coalesce(F.col("_raw_station"), F.lit(""))))
    ).count()

    w = Window.partitionBy("station_id", "_raw_ts").orderBy(_col_or_null(df_prep, "_ingested_at").desc_nulls_last())
    out = (
        valid.withColumn("_rn", F.row_number().over(w))
        .filter(F.col("_rn") == 1)
        .select(
            "station_id",
            F.col("_raw_ts").alias("timestamp_utc"),
            "air_temperature_c",
            "wind_speed_mps",
            F.lit(batch_id).alias("_batch_id"),
            F.lit(datetime.now(timezone.utc).isoformat()).alias("_conformed_at"),
        )
    )
    out.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(tgt_fqn)
    rows_out = spark_session.table(tgt_fqn).count()
    rows_removed = max(0, (rows_in - q_cnt) - rows_out)
    record_cleaning_step(batch_id, "CONFORM_WEATHER_HOURLY", "silver_weather_hourly", rows_in, rows_changed_cnt, rows_removed, q_cnt, rows_out, spark_session)
    print(f"   ✓ Delta Table Saved: {tgt_fqn} ({rows_out:,} rows, {rows_removed:,} deduped, {q_cnt:,} quarantined)")
    return rows_out, q_cnt


def _spark_conform_emissions_hourly(spark_session, batch_id: str) -> Tuple[int, int]:
    from pyspark.sql import functions as F, Window

    src_fqn = config.get_table_fqn("BRONZE", "raw_epa_hourly_emissions")
    tgt_fqn = config.get_table_fqn("SILVER", "silver_emissions_cems")
    df = spark_session.read.table(src_fqn)
    rows_in = df.count()

    df_prep = (
        df.withColumn("_raw_oris", _col_or_null(df, "oris_code", "facilityid", "plant_code"))
        .withColumn("_raw_unit", _col_or_null(df, "unit_id", "unitid"))
        .withColumn("_raw_date", _col_or_null(df, "date_observed", "date"))
        .withColumn("_raw_hour", _col_or_null(df, "hour_observed", "hour"))
        .withColumn("_raw_gross", _col_or_null(df, "gross_load_mw", "grossload", "grossLoad"))
        .withColumn("_raw_heat", _col_or_null(df, "heat_input_mmbtu", "heatinput", "heatInput"))
        .withColumn("_raw_so2", _col_or_null(df, "so2_mass_lbs", "so2mass", "so2Mass"))
        .withColumn("_raw_nox", _col_or_null(df, "nox_mass_lbs", "noxmass", "noxMass"))
        .withColumn("_raw_co2", _col_or_null(df, "co2_mass_tons", "co2mass", "co2Mass"))
        .withColumn("orispl_code", _spark_try_int_sql("_raw_oris"))
        .withColumn("unit_id", F.upper(_spark_clean_str(F.col("_raw_unit"))))
        .withColumn("_date_digits", F.regexp_replace(F.trim(F.coalesce(F.col("_raw_date"), F.lit(""))), "-", ""))
        .withColumn("date_key", F.when(F.col("_date_digits").rlike("^[0-9]{8}$"), F.expr("try_cast(_date_digits AS INT)")).otherwise(F.lit(None).cast("int")))
        .withColumn("hour_of_day", _spark_try_int_sql("_raw_hour"))
        .withColumn("gross_load_mw", _spark_try_double_sql("_raw_gross"))
        .withColumn("heat_input_mmbtu", _spark_try_double_sql("_raw_heat"))
        .withColumn("so2_mass_lbs", _spark_try_double_sql("_raw_so2"))
        .withColumn("nox_mass_lbs", _spark_try_double_sql("_raw_nox"))
        .withColumn("co2_mass_tons", _spark_try_double_sql("_raw_co2"))
        .withColumn(
            "_rej_reason",
            F.when(F.col("orispl_code").isNull() | (F.col("orispl_code") <= 0), F.lit("INVALID_PLANT_ID"))
            .when(F.col("unit_id").isNull() | (F.col("unit_id") == ""), F.lit("MISSING_UNIT_ID"))
            .when(F.col("date_key").isNull() | (F.col("date_key") < 19000101) | (F.col("date_key") > 21000101), F.lit("INVALID_DATE_FORMAT"))
            .when(F.col("hour_of_day").isNull() | (F.col("hour_of_day") < 0) | (F.col("hour_of_day") > 23), F.lit("INVALID_HOUR_RANGE"))
            .otherwise(F.lit(None).cast("string")),
        )
    )

    bad = df_prep.filter(F.col("_rej_reason").isNotNull())
    q_cnt = _spark_write_quarantine(
        spark_session, bad, batch_id, "EPA-CAMPD", "bronze_staging.raw_epa_hourly_emissions",
        F.concat_ws("_", F.coalesce(F.col("_raw_oris"), F.lit("NULL")), F.coalesce(F.col("unit_id"), F.lit("NULL")), F.coalesce(F.col("_raw_date"), F.lit("NULL")), F.coalesce(F.col("_raw_hour"), F.lit("NULL"))),
        F.col("_rej_reason"),
    )

    valid = df_prep.filter(F.col("_rej_reason").isNull())
    rows_changed_cnt = valid.filter(
        F.col("gross_load_mw").isNull() | F.col("heat_input_mmbtu").isNull() |
        F.col("so2_mass_lbs").isNull() | F.col("nox_mass_lbs").isNull() | F.col("co2_mass_tons").isNull()
    ).count()

    w = Window.partitionBy("orispl_code", "unit_id", "date_key", "hour_of_day").orderBy(_col_or_null(df_prep, "_ingested_at").desc_nulls_last())
    out = (
        valid.withColumn("_rn", F.row_number().over(w))
        .filter(F.col("_rn") == 1)
        .select(
            "orispl_code", "unit_id", "date_key", "hour_of_day",
            "gross_load_mw", "heat_input_mmbtu", "so2_mass_lbs", "nox_mass_lbs", "co2_mass_tons",
            F.lit(batch_id).alias("_batch_id"),
            F.lit(datetime.now(timezone.utc).isoformat()).alias("_conformed_at"),
        )
    )
    out.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(tgt_fqn)
    rows_out = spark_session.table(tgt_fqn).count()
    rows_removed = max(0, (rows_in - q_cnt) - rows_out)
    record_cleaning_step(batch_id, "CONFORM_EMISSIONS_HOURLY", "silver_emissions_hourly", rows_in, rows_changed_cnt, rows_removed, q_cnt, rows_out, spark_session)
    print(f"   ✓ Delta Table Saved: {tgt_fqn} ({rows_out:,} rows, {rows_removed:,} deduped, {q_cnt:,} quarantined)")
    return rows_out, q_cnt


def _spark_conform_grid_hourly(spark_session, batch_id: str) -> Tuple[int, int]:
    from pyspark.sql import functions as F, Window

    src_fqn = config.get_table_fqn("BRONZE", "raw_eia930_hourly_grid")
    tgt_fqn = config.get_table_fqn("SILVER", "silver_grid_hourly")
    df = spark_session.read.table(src_fqn)
    rows_in = df.count()

    df_prep = (
        df.withColumn("_raw_ba", _col_or_null(df, "ba_code", "balancing_authority", "balancing_auth_code"))
        .withColumn("_raw_ba_name", _col_or_null(df, "ba_name", "balancing_authority"))
        .withColumn("_raw_ts", _col_or_null(df, "timestamp_utc", "timestamp"))
        .withColumn("_raw_demand", _col_or_null(df, "demand_mw"))
        .withColumn("_raw_forecast", _col_or_null(df, "demand_forecast_mw"))
        .withColumn("_raw_coal", _col_or_null(df, "gen_coal_mw", "net_generation_mw_from_coal"))
        .withColumn("_raw_gas", _col_or_null(df, "gen_natgas_mw", "gen_gas_mw", "net_generation_mw_from_natural_gas"))
        .withColumn("_raw_nuc", _col_or_null(df, "gen_nuclear_mw", "net_generation_mw_from_nuclear"))
        .withColumn("_raw_hydro", _col_or_null(df, "gen_hydro_mw", "net_generation_mw_from_hydropower_and_pumped_storage"))
        .withColumn("_raw_wind", _col_or_null(df, "gen_wind_mw", "net_generation_mw_from_wind"))
        .withColumn("_raw_solar", _col_or_null(df, "gen_solar_mw", "net_generation_mw_from_solar"))
        .withColumn("_raw_inter", _col_or_null(df, "net_interchange_mw", "total_interchange_mw"))
        .withColumn("ba_code", F.upper(_spark_clean_str(F.col("_raw_ba"))))
        .withColumn("ba_name", F.coalesce(F.initcap(_spark_clean_str(F.col("_raw_ba_name"))), F.col("ba_code")))
        .withColumn("interconnect", F.coalesce(_spark_clean_str(_col_or_null(df, "interconnect", "region")), F.lit("Unknown")))
        .withColumn("_parsed_ts", F.expr("try_to_timestamp(regexp_replace(trim(CAST(_raw_ts AS STRING)), 'Z$', '+00:00'))"))
        .withColumn("date_key", F.when(F.col("_parsed_ts").isNotNull(), F.date_format(F.col("_parsed_ts"), "yyyyMMdd").cast("int")).otherwise(F.lit(None).cast("int")))
        .withColumn("hour_of_day", F.when(F.col("_parsed_ts").isNotNull(), F.hour(F.col("_parsed_ts"))).otherwise(F.lit(None).cast("int")))
        .withColumn("demand_mw", _spark_try_double_sql("_raw_demand"))
        .withColumn("demand_forecast_mw", _spark_try_double_sql("_raw_forecast"))
        .withColumn("gen_coal_mw", _spark_try_double_sql("_raw_coal"))
        .withColumn("gen_natgas_mw", _spark_try_double_sql("_raw_gas"))
        .withColumn("gen_nuclear_mw", _spark_try_double_sql("_raw_nuc"))
        .withColumn("gen_hydro_mw", _spark_try_double_sql("_raw_hydro"))
        .withColumn("gen_wind_mw", _spark_try_double_sql("_raw_wind"))
        .withColumn("gen_solar_mw", _spark_try_double_sql("_raw_solar"))
        .withColumn("net_interchange_mw", _spark_try_double_sql("_raw_inter"))
        .withColumn(
            "_rej_reason",
            F.when(F.col("ba_code").isNull() | (F.col("ba_code") == ""), F.lit("MISSING_BA_CODE"))
            .when(F.col("date_key").isNull() | F.col("hour_of_day").isNull(), F.lit("INVALID_GRID_TIMESTAMP"))
            .otherwise(F.lit(None).cast("string")),
        )
    )

    bad = df_prep.filter(F.col("_rej_reason").isNotNull())
    q_cnt = _spark_write_quarantine(
        spark_session, bad, batch_id, "EIA-930", "bronze_staging.raw_eia930_hourly_grid",
        F.concat_ws("_", F.coalesce(F.col("ba_code"), F.lit("UNKNOWN_BA")), F.coalesce(F.col("_raw_ts"), F.lit("NULL"))),
        F.col("_rej_reason"),
    )

    valid = df_prep.filter(F.col("_rej_reason").isNull())
    rows_changed_cnt = valid.filter(
        (F.col("ba_code") != F.coalesce(F.col("_raw_ba"), F.lit(""))) |
        F.col("demand_mw").isNull() | F.col("demand_forecast_mw").isNull()
    ).count()

    w = Window.partitionBy("ba_code", "date_key", "hour_of_day").orderBy(_col_or_null(df_prep, "_ingested_at").desc_nulls_last())
    out = (
        valid.withColumn("_rn", F.row_number().over(w))
        .filter(F.col("_rn") == 1)
        .select(
            "ba_code", "ba_name", "interconnect",
            F.col("_raw_ts").alias("timestamp_utc"),
            "date_key", "hour_of_day",
            "demand_mw", "demand_forecast_mw", "gen_coal_mw", "gen_natgas_mw",
            "gen_nuclear_mw", "gen_hydro_mw", "gen_wind_mw", "gen_solar_mw",
            "net_interchange_mw",
            F.lit(batch_id).alias("_batch_id"),
            F.lit(datetime.now(timezone.utc).isoformat()).alias("_conformed_at"),
        )
    )
    out.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(tgt_fqn)
    rows_out = spark_session.table(tgt_fqn).count()
    rows_removed = max(0, (rows_in - q_cnt) - rows_out)
    record_cleaning_step(batch_id, "CONFORM_GRID_HOURLY", "silver_grid_hourly", rows_in, rows_changed_cnt, rows_removed, q_cnt, rows_out, spark_session)
    print(f"   ✓ Delta Table Saved: {tgt_fqn} ({rows_out:,} rows, {rows_removed:,} deduped, {q_cnt:,} quarantined)")
    return rows_out, q_cnt


def _spark_conform_crosswalks(spark_session, batch_id: str) -> None:
    """Conforms EPA-EIA Unit Crosswalk and EIA-860 Boiler-Generator Associations into Silver."""
    from pyspark.sql import functions as F, Window

    try:
        x_src = config.get_table_fqn("BRONZE", "raw_epa_eia_crosswalk")
        x_tgt = config.get_table_fqn("SILVER", "silver_epa_eia_crosswalk")
        x_df = spark_session.read.table(x_src)
        x_clean = (
            x_df.withColumn("camd_plant_id", _spark_try_int_sql("camd_plant_id"))
            .withColumn("eia_plant_id", _spark_try_int_sql("eia_plant_id"))
            .withColumn("camd_unit_id", F.upper(_spark_clean_str(F.col("camd_unit_id"))))
            .withColumn("eia_generator_id", F.upper(_spark_clean_str(F.col("eia_generator_id"))))
            .withColumn("eia_boiler_id", F.upper(_spark_clean_str(F.col("eia_boiler_id"))))
            .filter(F.col("camd_plant_id").isNotNull() & F.col("eia_plant_id").isNotNull())
            .dropDuplicates(["camd_plant_id", "camd_unit_id", "eia_plant_id", "eia_generator_id", "eia_boiler_id"])
            .withColumn("_batch_id", F.lit(batch_id))
        )
        x_clean.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(x_tgt)
        print(f"   ✓ Delta Table Saved: {x_tgt} ({spark_session.table(x_tgt).count():,} crosswalk rows)")
    except Exception as exc:
        print(f"   [WARN] Crosswalk conformance skipped: {exc}")

    try:
        a_src = config.get_table_fqn("BRONZE", "raw_eia860_enviro_assoc")
        a_tgt = config.get_table_fqn("SILVER", "silver_boiler_generator_assoc")
        a_df = spark_session.read.table(a_src)
        a_clean = (
            a_df.withColumn("orispl_code", _spark_try_int_sql("plant_code"))
            .withColumn("boiler_id", F.upper(_spark_clean_str(F.col("boiler_id"))))
            .withColumn("generator_id", F.upper(_spark_clean_str(F.col("generator_id"))))
            .withColumn("_rep_year", _spark_try_int_sql("_report_year") if "_report_year" in a_df.columns else F.lit(0))
            .filter(F.col("orispl_code").isNotNull() & F.col("boiler_id").isNotNull() & F.col("generator_id").isNotNull())
        )
        w_a = Window.partitionBy("orispl_code", "boiler_id", "generator_id").orderBy(F.col("_rep_year").desc_nulls_last())
        a_out = a_clean.withColumn("_rn", F.row_number().over(w_a)).filter(F.col("_rn") == 1).drop("_rn").withColumn("_batch_id", F.lit(batch_id))
        a_out.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(a_tgt)
        print(f"   ✓ Delta Table Saved: {a_tgt} ({spark_session.table(a_tgt).count():,} boiler-gen rows)")
    except Exception as exc:
        print(f"   [WARN] Boiler-generator conformance skipped: {exc}")


def _run_silver_spark_conformance(spark_session, master_batch_id: str, start_time: datetime) -> Dict[str, Any]:
    """Executes all Silver conformance pipelines directly on Spark DataFrames without driver .collect()."""
    print("-> Executing Distributed PySpark Silver Conformance (Photon Native)...")
    c_plants, q_plants = _spark_conform_plants(spark_session, master_batch_id)
    c_gens, q_gens = _spark_conform_generators_scd2(spark_session, master_batch_id)
    c_923, q_923 = _spark_conform_monthly_generation(spark_session, master_batch_id)
    c_weather, q_weather = _spark_conform_weather_hourly(spark_session, master_batch_id)
    c_cems, q_cems = _spark_conform_emissions_hourly(spark_session, master_batch_id)
    c_grid, q_grid = _spark_conform_grid_hourly(spark_session, master_batch_id)
    _spark_conform_crosswalks(spark_session, master_batch_id)

    total_conformed = c_plants + c_gens + c_923 + c_weather + c_cems + c_grid
    total_quarantined = q_plants + q_gens + q_923 + q_weather + q_cems + q_grid

    bronze.log_etl_run(
        spark_session=spark_session,
        batch_id=master_batch_id,
        pipeline_step="SILVER_CONFORMANCE",
        source_system="MEDALLION_SILVER_SPARK",
        records_read=total_conformed + total_quarantined,
        records_inserted=total_conformed,
        records_updated=0,
        records_rejected=total_quarantined,
        execution_status="SUCCESS",
        start_time=start_time,
        end_time=datetime.now(timezone.utc),
    )

    summary = {
        "master_batch_id": master_batch_id,
        "execution_mode": "DISTRIBUTED_PYSPARK",
        "conformed_plants_count": c_plants,
        "conformed_generators_count": c_gens,
        "conformed_monthly_gen_count": c_923,
        "conformed_weather_count": c_weather,
        "conformed_emissions_count": c_cems,
        "conformed_grid_count": c_grid,
        "total_conformed_records": total_conformed,
        "total_quarantined_records": total_quarantined,
        "execution_status": "SUCCESS",
        "silver_data": None,
    }
    print("====================================================================")
    print(f"MASTER SILVER CONFORMANCE COMPLETE (SPARK): {total_conformed:,} conformed, {total_quarantined:,} quarantined.")
    print("====================================================================")
    return summary


# ==============================================================================
# 6. MASTER SILVER CONFORMANCE ORCHESTRATION
# ==============================================================================

def run_silver_conformance_suite(
    spark_session=None,
    master_batch_id: Optional[str] = None,
    raw_inputs: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Runs the complete Silver Conformance, Data Quality Filtering, and SCD-2 Pipeline.
    - When `spark_session` is active and `raw_inputs` is None: executes 100% distributed PySpark
      directly against `dwbi_catalog.bronze_staging.*` (handles 5.7M+ rows without driver OOM).
    - When `raw_inputs` is supplied or `spark_session` is None: runs pure-Python conformance for offline tests.
    """
    master_batch_id = master_batch_id or bronze.generate_batch_id("SILVER_MASTER")
    start_time = datetime.now(timezone.utc)

    print("====================================================================")
    print(f"STARTING MASTER SILVER CONFORMANCE PIPELINE [Batch: {master_batch_id}]")
    print("====================================================================")

    if spark_session is not None and raw_inputs is None:
        return _run_silver_spark_conformance(spark_session, master_batch_id, start_time)

    # Pure-Python path for explicit raw_inputs (synthetic suite) or offline sample fixtures
    raw_weather_stations = None
    if raw_inputs:
        raw_gen = raw_inputs.get("raw_generators", [])
        raw_plants = raw_inputs.get("raw_plants", [])
        raw_gen923 = raw_inputs.get("raw_gen923_monthly", [])
        raw_weather = raw_inputs.get("raw_weather_hourly", [])
        raw_cems = raw_inputs.get("raw_cems_hourly", [])
        raw_grid = raw_inputs.get("raw_grid_hourly", [])
        raw_weather_stations = raw_inputs.get("raw_weather_stations")
    else:
        _, raw_gen = bronze.extract_csv_records(
            "archived/scratch_api_tests/sample_data/sample_eia860_generator.csv",
            scan_keys=["Plant Code"], batch_id=master_batch_id,
        )
        _, raw_plants = bronze.extract_csv_records(
            "archived/scratch_api_tests/sample_data/sample_eia860_plant.csv",
            scan_keys=["Plant Code"], batch_id=master_batch_id,
        )
        _, raw_gen923 = bronze.extract_csv_records(
            "archived/scratch_api_tests/sample_data/sample_eia923_monthly_generation.csv",
            scan_keys=["Plant Id"], batch_id=master_batch_id,
        )
        _, raw_weather = bronze.extract_json_records(
            "archived/scratch_api_tests/sample_data/sample_noaa_isd_weather.json",
            batch_id=master_batch_id,
        )
        _, raw_cems = bronze.extract_json_records(
            "archived/scratch_api_tests/sample_data/sample_epa_hourly_emissions.json",
            batch_id=master_batch_id,
        )
        _, raw_grid = bronze.extract_json_records(
            "archived/scratch_api_tests/sample_data/sample_eia930_hourly_grid.json",
            batch_id=master_batch_id,
        )

    silver_plants, q_plants = conform_plants(raw_plants, batch_id=master_batch_id, spark_session=spark_session)
    silver_generators, q_gen = conform_generators_scd2(
        raw_gen, batch_id=master_batch_id, effective_timestamp="2021-01-01 00:00:00", spark_session=spark_session,
    )
    raw_gen_updates = raw_inputs.get("raw_generator_updates", []) if raw_inputs else []
    if raw_gen_updates:
        silver_generators, q_gen_up = conform_generators_scd2(
            raw_gen_updates, batch_id=master_batch_id, existing_dim_records=silver_generators, spark_session=spark_session,
        )
        q_gen.extend(q_gen_up)

    silver_923, q_923 = conform_monthly_generation(raw_gen923, batch_id=master_batch_id, spark_session=spark_session)
    silver_weather, q_weather = conform_weather_hourly(raw_weather, batch_id=master_batch_id, spark_session=spark_session)
    silver_emissions, q_emissions = conform_emissions_hourly(raw_cems, batch_id=master_batch_id, spark_session=spark_session)
    silver_grid, q_grid = conform_grid_hourly(raw_grid, batch_id=master_batch_id, spark_session=spark_session)

    total_conformed = len(silver_plants) + len(silver_generators) + len(silver_923) + len(silver_weather) + len(silver_emissions) + len(silver_grid)
    total_quarantined = len(q_plants) + len(q_gen) + len(q_923) + len(q_weather) + len(q_emissions) + len(q_grid)
    total_raw_read = len(raw_plants) + len(raw_gen) + len(raw_gen923) + len(raw_weather) + len(raw_cems) + len(raw_grid)

    bronze.log_etl_run(
        spark_session=spark_session,
        batch_id=master_batch_id,
        pipeline_step="SILVER_CONFORMANCE",
        source_system="MEDALLION_SILVER",
        records_read=total_raw_read,
        records_inserted=total_conformed,
        records_updated=0,
        records_rejected=total_quarantined,
        execution_status="SUCCESS",
        start_time=start_time,
        end_time=datetime.now(timezone.utc),
    )

    summary = {
        "master_batch_id": master_batch_id,
        "execution_mode": "PYTHON_FALLBACK",
        "conformed_plants_count": len(silver_plants),
        "conformed_generators_count": len(silver_generators),
        "conformed_monthly_gen_count": len(silver_923),
        "conformed_weather_count": len(silver_weather),
        "conformed_emissions_count": len(silver_emissions),
        "conformed_grid_count": len(silver_grid),
        "total_conformed_records": total_conformed,
        "total_quarantined_records": total_quarantined,
        "execution_status": "SUCCESS",
        "silver_data": {
            "silver_plants": silver_plants,
            "silver_generators": silver_generators,
            "silver_monthly_generation": silver_923,
            "silver_weather_hourly": silver_weather,
            "silver_emissions_hourly": silver_emissions,
            "silver_grid_hourly": silver_grid,
            "raw_weather_stations": raw_weather_stations,
        },
    }
    print(f"MASTER SILVER CONFORMANCE COMPLETE: {total_conformed} conformed, {total_quarantined} quarantined.")
    return summary


# Databricks notebook auto-execution guard (only runs when executed directly as a notebook)
try:
    if __name__ == "__main__" and ("spark" in locals() or "spark" in globals()):
        run_silver_conformance_suite(spark)
except NameError:
    pass
