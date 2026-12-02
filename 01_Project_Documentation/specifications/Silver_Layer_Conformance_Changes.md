# Silver Layer Upgrade Changelog: Distributed PySpark Conformance & Real-Data Domain Fixes

This document records all improvements made to **[`03_ETL/02_silver_cleansing_and_scd.py`](../../03_ETL/02_silver_cleansing_and_scd.py)** (and **[`03_ETL/master_pipeline_runner.py`](../../03_ETL/master_pipeline_runner.py)**) so the Silver conformance layer scales cleanly on **Databricks Serverless Photon** over the **5.70M+ real Bronze rows** while keeping all pure-Python unit tests 100% compatible.

---

## 1. Problems Found & Fixed

| Problem Identified | Fix Implemented |
| :--- | :--- |
| **Driver `.collect()` OOM Bottleneck on 5.7M Rows** | Added native distributed PySpark pipeline `_run_silver_spark_conformance()` triggered automatically when `spark_session` is active and `raw_inputs is None`. Eliminates `.collect()` and Python dict loops on 3.17M CEMS rows and 2.09M EIA-930 rows; uses Photon C++/JVM Spark SQL expressions (`try_cast`, `try_to_timestamp`, Window functions, `stack(12, ...)`). Fixed `master_pipeline_runner.py` to pass `return_records=(use_synthetic or spark_session is None)`. |
| **EIA-923 Dropped Feb–Dec & Used Physical Units Instead of MMBtu** | Updated both Spark (`_spark_conform_monthly_generation`) and pure-Python (`conform_monthly_generation`) transformers to unpivot all **12 months** (`january..december`) on wide real EIA-923 records and use **`elec_mmbtu_*` / `tot_mmbtu_*`** for electricity heat-rate calculation instead of treating physical fuel `quantity_*` (short tons / barrels / Mcf) as 1.0 MMBtu. Preserved `explicit_month` pairing for synthetic/test rows. |
| **Non-Thermal Renewables Falsely Quarantined (`3,412 Btu/kWh`)** | Updated `calculate_and_validate_heat_rate()` and Spark SQL validation so non-thermal/renewable/nuclear prime movers (`HY`, `WT`, `PV`, `PS`, `BA`, `CE`, `FC`, `BT`, `WS`, `HA`, `HB`, `HK`, `HW`) and fuels (`WAT`, `WND`, `SUN`, `MWH`, `GEO`, `NUC`) receive `NON_THERMAL_GENERATION` (`is_valid = True`) rather than failing `GENERAL_THERMAL` (`4,500–30,000 Btu/kWh`). Negative `NetGen` remains tolerated (`STATION_SERVICE_EXCEEDS_OUTPUT`). |
| **SCD Type 2 Collapsed 2023–2025 Generator History into `"2021-01-01"`** | Updated `_spark_conform_generators_scd2()` and `conform_generators_scd2()` to process `2023 -> 2024 -> 2025` chronologically using `_report_year`, prioritize `Operable` + `Retired and Canceled` lifecycle snapshots, emit true SCD2 transition chains (`valid_from = '{report_year}-01-01 00:00:00'`, `valid_to`, `is_current`), and fixed the missing `spark_session` parameter in `conform_generators_scd2()`. |
| **Plant Dedup Order & Missing Crosswalk Conformance** | `_spark_conform_plants()` and `conform_plants()` now sort deterministically by `_report_year DESC` so `2025` wins over earlier years. Added `_spark_conform_crosswalks()` to conform `silver_epa_eia_crosswalk` and `silver_boiler_generator_assoc` into `dwbi_catalog.silver_conformed`. |

---

## 2. Offline Verification

* **Command:** `uv run python -m unittest tests/unit/test_bronze_ingestion.py tests/unit/test_config_and_parsers.py tests/unit/test_silver_cleansing.py tests/unit/test_stage2_correctness.py tests/unit/test_stage4_volume_and_synthetic.py tests/unit/test_dq_validation.py`
* **New Unit Tests Added in `tests/unit/test_silver_cleansing.py`:**
  * `test_monthly_generation_unpivots_12_months_and_uses_elec_mmbtu`
  * `test_non_thermal_renewable_heat_rate_not_quarantined`
  * `test_multi_year_generator_scd2_progression`
* **Result:** **`Ran 72 tests in 7.296s — OK`** (0 failures, 0 errors, 0 skips).

---

## 3. Verified Databricks Serverless Execution (`run_id: 245996905553530`)

* **Job:** `aegis-distributed-silver-conformance` (`/Users/l242602@lhr.nu.edu.pk/Project-AEGIS/03_ETL/run_silver_job`)
* **Master Batch ID:** `SILVER_MASTER_20261202_050343_6ec23c`
* **Status:** **`TERMINATED / SUCCESS`** | **Execution Duration:** **`167,000 ms` (2 min 47 sec)** on Photon (`DISTRIBUTED_PYSPARK`)

### Conformed Silver Table Counts (`dwbi_catalog.silver_conformed.*`)

| Silver Delta Table | Verified Rows | Highlights |
| :--- | ---: | :--- |
| `silver_plants_master` | **17,576** | Deduplicated from 48,549 multi-year Bronze rows (`2025` wins); `19,875` text fields standardized; `0` quarantined |
| `silver_generators_scd2` | **35,947** | **`34,183`** current (`is_current=true`) + **`1,764`** historical closed versions (`is_current=false`) across `2023 -> 2025`; `12` quarantined |
| `silver_monthly_generation` | **626,461** | Unpivoted across all 12 months (`701,680` input month-slices -> `20,253` year-overlap deduped -> `54,966` out-of-bounds thermal rows quarantined) |
| `silver_weather_hourly` | **199,292** | `5,833` `-9999`/sentinel sensor dropouts coerced to `NULL`; `296` dupes removed; `0` quarantined |
| `silver_emissions_cems` | **3,169,560** | Validated `orispl_code`, `unit_id`, `date_key`, `hour_of_day (0..23)` across 3.17M rows; `0` quarantined |
| `silver_grid_hourly` | **2,090,861** | Parsed UTC timestamps & coerced power metrics across 2.09M rows; `0` quarantined |
| `silver_epa_eia_crosswalk` | **6,430** | Deduplicated CAMPD-to-EIA bridge table |
| `silver_boiler_generator_assoc` | **7,223** | Deduplicated latest boiler-to-generator associations |
| **Total Conformed Rows** | **6,153,350** | (`6,139,697` core + `13,653` bridge/association tables) |

### EIA-923 Monthly Heat-Rate Validation Breakdown (`silver_monthly_generation`)

| Validation Code | Rows | Meaning |
| :--- | ---: | :--- |
| `NON_THERMAL_GENERATION` | **339,895** | Hydro, wind, solar, nuclear, storage (`~3,412 Btu/kWh` equivalent) cleanly retained |
| `PHYSICALLY_VALID` | **128,108** | Thermal plants passing technology-specific heat-rate bounds |
| `ZERO_GENERATION_STANDBY` | **127,321** | Zero-MWh standby months cleanly handled without division-by-zero |
| `STATION_SERVICE_EXCEEDS_OUTPUT` | **31,137** | Valid negative `NetGen` maintenance auxiliary power draw preserved |

* **Dead-Letter Quarantine (`dwbi_catalog.quarantine.rejected_records` for this batch):** **`54,978`** total (`54,966` genuine thermodynamic heat-rate outliers + `12` missing generator natural keys).
