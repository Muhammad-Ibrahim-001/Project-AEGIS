# Bronze Layer v3 Changelog: Balanced Live Federal Ingestion & Sliding Time Window

This document records all changes made to transition the **Project AEGIS** Bronze layer (`dwbi_catalog.bronze_staging`) from fixture/single-day prototyping to **live, cloud-only, Balanced-scale federal ingestion** with a persistent **Default Sliding Time Window & High-Watermark engine** executing exclusively on **Databricks Serverless Compute**.

> **Cloud-Only Execution Policy:** All live HTTP fetching, archive parsing, and Delta table persistence run strictly on **Databricks Serverless** (`dwbi_catalog`). Local workspaces execute only isolated offline unit tests using synthetic fixtures and HTTP mocks (`unittest.mock`).

---

## 1. Files Modified & Added

| File | Summary of Changes |
| :--- | :--- |
| `03_ETL/config.py` | Added `INGESTION_WINDOW_CONFIG` defining Balanced initial backfill years (`[2023, 2024]`), initial window bounds (`2023-01-01`..`2023-01-31` for EPA CAMPD; `2023-01-01`..`2023-12-31` for NOAA Weather), `WINDOW_STEP_DAYS = 30`, `12` target EPA states, `12` matching NOAA ICAO airports, and `EIA_930_HALVES = ["Jan_Jun", "Jul_Dec"]`. Added Delta DDL for `dwbi_catalog.bronze_staging.ingestion_watermarks` inside `init_databricks_environment()`. |
| `03_ETL/01_bronze_ingestion.py` | Rewrote the Bronze ingestion engine to fetch directly from live federal endpoints on every run, added persistent Delta watermark tracking (`get_watermark`, `update_watermark`), sliding-window resolution (`resolve_ingestion_window`, `resolve_target_years`, `iter_date_chunks`), dynamic `isd-history.csv` station resolution (`_resolve_noaa_stations_from_history`), HTML soft-404 / ZIP magic-byte validation (`_fetch_first_available_url(..., require_zip=True)`), `Operable` + `Retired and Canceled` EIA-860 sheets, `Jan_Jun` + `Jul_Dec` EIA-930 halves, 7-day EPA CAMPD API chunking across 12 states, clean static snapshot overwrite for reference catalogs, and `reset_bronze` backfill control. |
| `03_ETL/master_pipeline_runner.py` | Set `use_synthetic: bool = False` as the default mode for `run_full_lakehouse_pipeline()`, exposed `years`, `window_start`, `window_end`, `step_days`, and `reset_bronze` parameters + CLI flags (`--window-start`, `--window-end`, `--step-days`, `--reset-bronze`), and forwarded them into `bronze.run_bronze_ingestion_suite(...)`. |
| `03_ETL/00_download_sources.py` | Updated the stale `EIA-930` template URL from `knownissues/xls/...` (which returned HTML) to the live CSV endpoint `https://www.eia.gov/electricity/gridmonitor/sixMonthFiles/EIA930_BALANCE_{year}_Jan_Jun.csv`. |
| `.gitignore` | Added `02_Data/raw_data/live_landing/` so no temporary raw downloads are tracked locally. |
| `tests/unit/test_bronze_ingestion.py` | Expanded isolated offline unit test suite (`33` tests total across `test_bronze_ingestion.py` + `test_config_and_parsers.py`) covering sliding-window advancement, caught-up `UP_TO_DATE` skips, explicit date overrides, 7-day chunk splitting, incremental annual resolution, NOAA station history resolution, and HTML soft-404 ZIP fallback rejection. |

---

## 2. How the Default Sliding Time Window Works

All watermark state is persisted in Unity Catalog at **`dwbi_catalog.bronze_staging.ingestion_watermarks`**:

```text
source_key            STRING   -- e.g., EPA_CAMPD, NOAA_WEATHER, EIA_930_GRID, EIA_860_GENERATOR
last_window_start     STRING   -- Inclusive ISO start date of the most recent ingested window
last_window_end       STRING   -- Inclusive ISO end date (high-watermark)
last_year_ingested    INT      -- Highest annual archive year already loaded
records_ingested      BIGINT   -- Row count ingested in that batch
batch_id              STRING   -- Master batch identifier
updated_at            TIMESTAMP
```

### Window Resolution Mechanics by Source Archetype

1. **Hourly Date-Range APIs (`EPA_CAMPD`, `NOAA_WEATHER`):**
   - **First run (or `reset_bronze=True`):** Clears `ingestion_watermarks` and loads the **Balanced initial window**:
     - `EPA_CAMPD`: `2023-01-01` .. `2023-01-31` across 12 states (`TX`, `PA`, `FL`, `OH`, `IL`, `CA`, `IN`, `AL`, `NC`, `LA`, `GA`, `NY`), split internally by `iter_date_chunks(..., chunk_days=7)` into 7-day API requests so large queries never time out.
     - `NOAA_WEATHER`: `2023-01-01` .. `2023-12-31` across 12 major US airport ISD stations matched dynamically from live `isd-history.csv` (`KIAH`, `KPHL`, `KMIA`, `KCMH`, `KORD`, `KLAX`, `KIND`, `KMOB`, `KCLT`, `KMSY`, `KATL`, `KJFK`).
   - **Subsequent incremental runs (`reset_bronze=False`, default):** `resolve_ingestion_window()` reads `last_window_end` from `ingestion_watermarks` and advances cleanly with **zero overlap**:
     $$\text{next\_start} = \text{last\_window\_end} + 1\text{ day}$$
     $$\text{next\_end} = \min(\text{next\_start} + \text{step\_days} - 1,\ \text{today\_utc})$$
     - Default `step_days` is `30` days for EPA CAMPD (overridable via `step_days`) and `90` days for NOAA Weather.
     - If `next_start > today_utc`, the source is already caught up and skips (`UP_TO_DATE`) without duplicating rows.
   - **Manual backfill / override:** Passing `window_start="YYYY-MM-DD"` and `window_end="YYYY-MM-DD"` bypasses the stored watermark for targeted replay.

2. **Six-Month Telemetry Archives (`EIA_930_GRID`):**
   - Fetches official `Jan_Jun` and `Jul_Dec` CSVs from `eia.gov/electricity/gridmonitor/sixMonthFiles/`.
   - **First run:** Loads `2023` and `2024` (`Jan_Jun` + `Jul_Dec`) and records the highest `timestamp_utc` date as `last_window_end`.
   - **Incremental runs:** Resolves `eff_start = last_window_end + 1 day`, fetches only files from `eff_start`'s year through the current UTC year, and filters rows with `timestamp_utc[:10] >= eff_start` so prior grid telemetry is never duplicated.

3. **Annual Registry & Generation Workbooks (`EIA_860_GENERATOR`, `EIA_860_PLANT`, `EIA_860_ASSOC`, `EIA_923_GEN`):**
   - **First run:** Ingests `DEFAULT_YEARS = [2023, 2024]`, extracting both **`Operable`** and **`Retired and Canceled`** generator sheets in EIA-860 so SCD Type 2 lifecycle tracking captures unit retirements.
   - **Incremental runs:** `resolve_target_years()` checks only `year > last_year_ingested` up to current UTC year (`2025+`).
   - **Soft-404 Guard:** `_fetch_first_available_url(..., require_zip=True)` inspects response headers/bytes, rejects HTML error pages (`<!doctype html`, `<html`) returned with HTTP 200 on unreleased `archive/xls/` paths, falls back to active `xls/` URLs (which automatically discovered live **2025** EIA-860 & EIA-923 files), or returns `None` cleanly if a year is not yet published.

4. **Static Federal Reference Crosswalks (`EPA_EIA_CROSSWALK`, `NOAA_STATION_HISTORY`):**
   - Always fetched live from federal endpoints and written with `overwrite_table=True` when running live ingestion so reference lookups stay current without duplicating static rows across runs.

---

## 3. Data Volume Breakdown & Scaling Rationale ("Balanced" Profile)

Instead of loading unmanageably huge multi-year nationwide hourly API dumps on every initial run (full US 2-year EPA CAMPD alone exceeds ~35–40M rows and would exceed serverless notebook API timeouts) or tiny 3-day toy samples, the **Balanced** profile covers real multi-year structural/grid context plus high-density regional hourly emissions & weather:

| Federal Source | Unity Catalog Table (`dwbi_catalog.bronze_staging.*`) | Balanced Initial Scope | Verified Databricks Incremental Growth & Rationale |
| :--- | :--- | :--- | :--- |
| **EIA-860 Generators** | `raw_eia860_generator` | Full US (`2023–2024`, Operable + Retired) | Small annual ZIP (~63.7k rows for 2023–2024; +33.7k rows when advancing into 2025). Captures fleet additions & retirements for SCD2. |
| **EIA-860 Plants** | `raw_eia860_plant` | Full US (`2023–2024`) | Complete national plant registry with lat/lon & BA codes (31.2k rows + 17.3k in 2025). |
| **EIA-860 EnviroAssoc** | `raw_eia860_enviro_assoc` | Full US (`2023–2024`) | Complete boiler-to-generator crosswalk across all US facilities (14.2k rows + 6.9k in 2025). |
| **EIA-923 Monthly Gen** | `raw_eia923_monthly_generation` | Full US (`2023–2024`) | Complete monthly net generation & fuel consumption baseline (35.0k rows + 26.7k in 2025). Supports negative net generation & heat-rate validation. |
| **EPA CAMPD Hourly** | `raw_epa_hourly_emissions` | **12 states × 1 month** (`2023-01-01..31`), then **+30 days/run** | Largest API volume (~1.61M rows per 30-day window across 12 top generation states). Capping per-run steps at 30 days keeps each serverless run ~8 min and avoids EPA API throttling, while letting us accumulate more months safely across runs. |
| **EPA-EIA Crosswalk** | `raw_epa_eia_crosswalk` | Full US active crosswalk | Complete plant/unit ID bridge (6,935 rows; latest snapshot). |
| **NOAA Station History** | `raw_noaa_isd_station_history` | All US stations (`US`) | Active US weather station directory (7,178 rows; latest snapshot). |
| **NOAA ISD Hourly Weather** | `raw_noaa_isd_weather` | **12 US ICAO stations × full 2023**, then **+90 days/run** | One representative weather hub per target EPA state (158.1k rows in 2023 + 41.4k in Q1 2024). Fast gzip downloads (~13–22s) with full hourly temp/wind/pressure telemetry. |
| **EIA-930 Hourly Grid** | `raw_eia930_hourly_grid` | Full US Balancing Authorities (`2023–2024`, Jan–Jun & Jul–Dec) | Complete hourly regional demand, interchange & fuel-mix telemetry (1.07M rows in 2023–2024 + 1.01M incremental rows for 2025–2026). |

### Can We Take More Data?
Yes — intentionally by design via the Sliding Window:
* **No code edits needed to grow history:** Re-running `run_live_bronze_job` (or `master_pipeline_runner`) with `reset_bronze=false` automatically fetches the next `30`-day EPA CAMPD window (`2023-03-03..2023-04-01`, etc.) and next `90`-day NOAA window (`2024-03-31..2024-06-28`, etc.).
* **Larger step or explicit date backfill:** Override `step_days=60` or supply `window_start` / `window_end` to pull additional months on demand.
* **More states or weather stations:** Extend `TARGET_EPA_STATES` and `TARGET_NOAA_ICAOS` in `03_ETL/config.py` (within Serverless job timeout limits — 12 states currently take ~7–8 min per 30-day step).

---

## 4. Databricks Serverless Execution Proof (2 End-to-End Runs)

Both runs executed strictly on **Databricks Serverless** (`dwbi_catalog`, workspace `https://dbc-4a52ea97-5404.cloud.databricks.com`, notebook `/Users/l242602@lhr.nu.edu.pk/Project-AEGIS/03_ETL/run_live_bronze_job`).

### Run 1: Balanced Initial Backfill (`reset_bronze=true`)
* **Databricks Run ID:** `652350742568224` (`TERMINATED / SUCCESS`)
* **Master Batch ID:** `BRONZE_MASTER_20261202_034613_9dee42`
* **Execution Duration:** `976,000 ms` (~16.3 min) | **Total Ingested:** **`3,004,675` rows** across **`9 / 9` sources**

| Source Step | Window / Scope | Run 1 Rows (`SUCCESS`) |
| :--- | :--- | ---: |
| `INGEST_EIA860_GEN` | `2023–2024` (Operable + Retired) | 63,710 |
| `INGEST_EIA860_PLANT` | `2023–2024` | 31,200 |
| `INGEST_EIA860_ASSOC` | `2023–2024` | 14,201 |
| `INGEST_EIA923_GEN` | `2023–2024` | 35,051 |
| `INGEST_EPA_CEMS` | `2023-01-01..2023-01-31` (12 states) | 1,610,760 |
| `INGEST_EPA_XWALK` | Latest snapshot | 6,935 |
| `INGEST_NOAA_STATION` | Latest US stations | 7,178 |
| `INGEST_NOAA_WEATHER` | `2023-01-01..2023-12-31` (12 stations) | 158,160 |
| `INGEST_EIA930_GRID` | `2023-01-01..2025-01-01` | 1,077,480 |

### Run 2: Automatic Incremental Sliding-Window Advance (`reset_bronze=false`)
* **Databricks Run ID:** `1036235757932726` (`TERMINATED / SUCCESS`)
* **Master Batch ID:** `BRONZE_MASTER_20261202_040701_15c4ab`
* **Execution Duration:** `874,000 ms` (~14.6 min) | **New Incremental Rows:** **`2,712,521` rows** across **`9 / 9` sources**

| Source Key / Step | Advanced Window | New Incremental Rows (`SUCCESS`) | Cumulative Table Total (`bronze_staging`) |
| :--- | :--- | ---: | ---: |
| `EIA_860_GENERATOR` | `2025-01-01..2025-12-31` (auto-discovered 2025) | 33,725 | **97,435** |
| `EIA_860_PLANT` | `2025-01-01..2025-12-31` | 17,349 | **48,549** |
| `EIA_860_ASSOC` | `2025-01-01..2025-12-31` | 6,955 | **21,156** |
| `EIA_923_GEN` | `2025-01-01..2026-12-31` | 26,770 | **61,821** |
| `EPA_CAMPD` | `2023-02-01..2023-03-02` (slid +30 days) | 1,558,800 | **3,169,560** |
| `EPA_EIA_CROSSWALK` | Latest snapshot refresh (no duplicates) | 6,935 | **6,935** |
| `NOAA_STATION_HISTORY` | Latest snapshot refresh (no duplicates) | 7,178 | **7,178** |
| `NOAA_WEATHER` | `2024-01-01..2024-03-30` (slid +90 days) | 41,428 | **199,588** |
| `EIA_930_GRID` | Post-`2025-01-01` .. `2026-12-02` | 1,013,381 | **2,090,861** |
| **Total Bronze Warehouse** | **9 Delta Tables (`dwbi_catalog.bronze_staging`)** | — | **5,703,083 rows** |

---

## 5. Offline Verification Summary

* **Command Run:** `uv run python -m unittest tests/unit/test_bronze_ingestion.py tests/unit/test_config_and_parsers.py`
* **Result:** **`Ran 33 tests in 0.056s — OK`** (0 failures, 0 skipped, strictly offline with mocked HTTP calls; zero local raw downloads).
