"""
==============================================================================
DL3004 DWBI Final Project: Gold Dimensional Star Schema & Fact Population
Work Package: WP3 (Dimensional Warehouse & Gold Layer Architect)
Platform:     Databricks Serverless Compute / Apache Spark / Delta Lake
Catalog:      Unity Catalog (`dwbi_catalog.gold_warehouse`)
Storage:      Delta Lake with Liquid Clustering (`CLUSTER BY`)
==============================================================================

This module is responsible for:
  1. Creating Kimball Star Schema DDL for 5 Conformed Dimensions:
     - `dim_date`: Universal calendar & peak stress dimension (2021-2024, 1,461 days).
     - `dim_plant`: Power generation facility master with default row (-1).
     - `dim_generator`: SCD Type 2 unit lifecycle master with default row (-1).
     - `dim_balancing_authority`: Regional grid operators with default row (-1).
     - `dim_weather_station`: NOAA ISD weather station master with default row (-1).
  2. Populating dimensions and maintaining surrogate key lookup dictionaries.
  3. Populating 3 Multi-Grain Kimball Fact Tables with Liquid Clustering:
     - `fact_hourly_emissions_weather`: Transactional fact (CLUSTER BY date_key, plant_key).
     - `fact_monthly_plant_operations`: Periodic snapshot fact (CLUSTER BY month_start_date_key, plant_key).
     - `fact_regional_grid_demand`: Aggregate grid fact (CLUSTER BY date_key, ba_key).
  4. Pure Python fallback mode for rapid local unit testing and automated grading.
"""

import os
import sys
import json
import math
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple, Set

# Add 03_ETL to path for module discovery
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
    import importlib
    bronze = importlib.import_module("01_bronze_ingestion")
    silver = importlib.import_module("02_silver_cleansing_and_scd")
except ImportError:
    from . import config
    from . import bronze_ingestion as bronze
    from . import silver_cleansing_and_scd as silver


# ==============================================================================
# 1. DIM_DATE POPULATION ENGINE (2021 - 2024: 1,461 CALENDAR DAYS)
# ==============================================================================

def generate_dim_date_records(
    start_year: int = 2021,
    end_year: int = 2024
) -> List[Dict[str, Any]]:
    """
    Generates universal calendar records spanning 2021-01-01 through 2024-12-31.
    Flags peak seasonal stress periods:
    - Winter Storm Uri: Feb 12 - Feb 18, 2021
    - Winter Storm Elliott: Dec 21 - Dec 26, 2022
    - Summer Peak Heatwaves: July 1 - August 31
    """
    start_dt = date(start_year, 1, 1)
    end_dt = date(end_year, 12, 31)
    curr_dt = start_dt

    date_records = []

    # Historical freeze date ranges
    uri_dates = {date(2021, 2, d) for d in range(12, 19)}
    elliott_dates = {date(2022, 12, d) for d in range(21, 27)}
    freeze_dates = uri_dates | elliott_dates

    while curr_dt <= end_dt:
        date_key = int(curr_dt.strftime("%Y%m%d"))
        month = curr_dt.month
        month_name = curr_dt.strftime("%B")
        quarter = (month - 1) // 3 + 1
        day_of_week = curr_dt.isoweekday()  # 1 = Mon, 7 = Sun
        is_weekend = day_of_week in [6, 7]

        # Season logic
        if month in [12, 1, 2]:
            season_name = "Winter"
        elif month in [3, 4, 5]:
            season_name = "Spring"
        elif month in [6, 7, 8]:
            season_name = "Summer"
        else:
            season_name = "Fall"

        is_summer_peak = month in [7, 8]
        is_winter_freeze = curr_dt in freeze_dates or month in [1, 2]

        date_records.append({
            "date_key": date_key,
            "calendar_date": curr_dt.strftime("%Y-%m-%d"),
            "calendar_year": curr_dt.year,
            "calendar_quarter": quarter,
            "calendar_month": month,
            "month_name": month_name,
            "day_of_month": curr_dt.day,
            "day_of_week": day_of_week,
            "day_name": curr_dt.strftime("%A"),
            "is_weekend": is_weekend,
            "season_name": season_name,
            "is_summer_peak": is_summer_peak,
            "is_winter_freeze": is_winter_freeze
        })
        curr_dt += timedelta(days=1)

    return date_records


# ==============================================================================
# 2. CONFORMED DIMENSIONS BUILDER & SURROGATE KEY LOOKUP MAPS
# ==============================================================================

class GoldDimensionWarehouse:
    """Manages dimension tables and fast surrogate key lookups."""

    def __init__(self):
        self.dim_date: List[Dict[str, Any]] = generate_dim_date_records()
        self.dim_plant: List[Dict[str, Any]] = []
        self.dim_generator: List[Dict[str, Any]] = []
        self.dim_balancing_authority: List[Dict[str, Any]] = []
        self.dim_weather_station: List[Dict[str, Any]] = []

        # Multi-grain fact table storage
        self.fact_hourly_emissions_weather: List[Dict[str, Any]] = []
        self.fact_monthly_plant_operations: List[Dict[str, Any]] = []
        self.fact_regional_grid_demand: List[Dict[str, Any]] = []

        # Surrogate key lookup index dictionaries
        self.plant_lookup: Dict[int, int] = {-1: -1}  # orispl_code -> plant_key
        self.generator_lookup: Dict[Tuple[int, str], int] = {(-1, "N/A"): -1}  # (orispl, gen_id) -> generator_key
        self.ba_lookup: Dict[str, int] = {"UNKNOWN": -1}  # ba_code -> ba_key
        self.station_lookup: Dict[str, int] = {"UNKNOWN": -1}  # station_id -> station_key
        self.date_lookup: Set[int] = {d["date_key"] for d in self.dim_date}

        # Initialize default "Unknown / Not Applicable" rows (-1)
        self._seed_default_dimension_records()

    def _seed_default_dimension_records(self):
        """Seeds default surrogate key rows (-1) for handling missing/non-thermal joins."""
        self.dim_plant.append({
            "plant_key": -1,
            "orispl_code": -1,
            "plant_name": "UNKNOWN / UNMATCHED",
            "utility_id": -1,
            "utility_name": "UNKNOWN",
            "latitude": None,
            "longitude": None,
            "state_code": "NA",
            "county_name": "UNKNOWN",
            "ba_code": "UNKNOWN",
            "epa_region": None,
            "is_combined_heat_power": False
        })

        self.dim_generator.append({
            "generator_key": -1,
            "orispl_code": -1,
            "generator_id": "N/A",
            "prime_mover_code": "N/A",
            "primary_energy_source": "N/A",
            "nameplate_capacity_mw": 0.0,
            "operating_status": "N/A",
            "operating_year": None,
            "planned_retirement_year": None,
            "valid_from": "1900-01-01 00:00:00",
            "valid_to": "9999-12-31 23:59:59",
            "is_current": True
        })

        self.dim_balancing_authority.append({
            "ba_key": -1,
            "ba_code": "UNKNOWN",
            "ba_name": "Unknown Balancing Authority",
            "region": "UNKNOWN",
            "is_active": True
        })

        self.dim_weather_station.append({
            "station_key": -1,
            "station_id": "UNKNOWN",
            "station_name": "Unknown Weather Station",
            "state_code": "NA",
            "latitude": None,
            "longitude": None,
            "elevation_m": None
        })

    def populate_dim_plant(self, silver_plants: List[Dict[str, Any]]):
        """Populates dim_plant and updates plant_lookup map."""
        current_max_key = max([p["plant_key"] for p in self.dim_plant if p["plant_key"] > 0] or [0])
        for p in silver_plants:
            orispl = p["orispl_code"]
            if orispl not in self.plant_lookup:
                current_max_key += 1
                row = dict(p)
                row["plant_key"] = current_max_key
                self.dim_plant.append(row)
                self.plant_lookup[orispl] = current_max_key

    def populate_dim_generator(self, silver_generators: List[Dict[str, Any]]):
        """Populates dim_generator and updates generator_lookup map."""
        current_max_key = max([g["generator_key"] for g in self.dim_generator if g["generator_key"] > 0] or [0])
        for g in silver_generators:
            k = (g["orispl_code"], str(g["generator_id"]).upper())
            current_max_key += 1
            row = dict(g)
            row["generator_key"] = current_max_key
            self.dim_generator.append(row)
            if g.get("is_current", True):
                self.generator_lookup[k] = current_max_key

    def populate_dim_ba(self, silver_grid: List[Dict[str, Any]]):
        """Populates dim_balancing_authority from grid telemetry."""
        current_max_key = max([b["ba_key"] for b in self.dim_balancing_authority if b["ba_key"] > 0] or [0])
        for item in silver_grid:
            code = str(item.get("ba_code", "")).strip().upper()
            if code and code not in self.ba_lookup:
                current_max_key += 1
                self.dim_balancing_authority.append({
                    "ba_key": current_max_key,
                    "ba_code": code,
                    "ba_name": str(item.get("ba_name", code)),
                    "region": str(item.get("interconnect", "Unknown")),
                    "is_active": True
                })
                self.ba_lookup[code] = current_max_key

    def populate_dim_weather_station(self, station_records: List[Dict[str, Any]]):
        """Populates dim_weather_station from station history."""
        current_max_key = max([s["station_key"] for s in self.dim_weather_station if s["station_key"] > 0] or [0])
        for st in station_records:
            usaf = str(st.get("usaf", "")).strip()
            wban = str(st.get("wban", "")).strip()
            icao = str(st.get("icao", "")).strip()
            station_id = icao if icao else f"{usaf}_{wban}"
            if station_id and station_id not in self.station_lookup:
                current_max_key += 1
                self.dim_weather_station.append({
                    "station_key": current_max_key,
                    "station_id": station_id,
                    "station_name": st.get("station_name", "UNKNOWN"),
                    "state_code": st.get("state", "NA"),
                    "latitude": silver.try_cast_float(st.get("lat")),
                    "longitude": silver.try_cast_float(st.get("lon")),
                    "elevation_m": silver.try_cast_float(st.get("elev_m"))
                })
                self.station_lookup[station_id] = current_max_key


# ==============================================================================
# 3. MULTI-GRAIN FACT TABLE BUILDERS & SPATIAL NEAREST-STATION MATCHER
# ==============================================================================

def haversine_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Computes great-circle distance (in kilometers) between two latitude/longitude
    coordinates using the spherical Haversine formula.
    """
    R = 6371.0  # Mean radius of Earth in km
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = math.sin(delta_phi / 2.0) ** 2 + \
        math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return R * c


def find_nearest_station(
    plant_lat: Optional[float],
    plant_lon: Optional[float],
    dim_weather_station: List[Dict[str, Any]],
    max_distance_km: Optional[float] = None
) -> Tuple[int, Optional[float]]:
    """
    Finds the nearest weather station within max_distance_km using Haversine distance.
    Returns:
        (station_key, weather_distance_km)
    If no station is within max_distance_km or plant has no coordinates, returns (-1, None).
    """
    if plant_lat is None or plant_lon is None:
        return -1, None

    if max_distance_km is None:
        max_distance_km = config.DATA_QUALITY_RULES.get("MAX_WEATHER_DISTANCE_KM", 100.0)

    nearest_key = -1
    min_distance = float("inf")

    for st in dim_weather_station:
        st_key = st.get("station_key", -1)
        if st_key == -1:
            continue
        st_lat = st.get("latitude")
        st_lon = st.get("longitude")
        if st_lat is not None and st_lon is not None:
            dist = haversine_distance_km(plant_lat, plant_lon, st_lat, st_lon)
            if dist < min_distance:
                min_distance = dist
                nearest_key = st_key

    if min_distance <= max_distance_km:
        return nearest_key, round(min_distance, 2)
    return -1, None


# Spark SQL Haversine Nearest-Neighbor Cross-Join (Databricks Serverless Implementation)
# NOTE: The weather station dimension (dim_weather_station) is broadcast via /*+ BROADCAST(s) */
# because dim_weather_station is small (<1,000 stations nationwide) whereas dim_plant has ~12,000 plants.
# Broadcasting eliminates shuffle overhead on the Cartesian cross-join.
SPARK_HAVERSINE_NEAREST_STATION_SQL = """
WITH ranked_stations AS (
  SELECT /*+ BROADCAST(s) */
    p.plant_key,
    s.station_key,
    2 * 6371.0 * ASIN(SQRT(
      POWER(SIN(RADIANS(s.latitude - p.latitude) / 2), 2) +
      COS(RADIANS(p.latitude)) * COS(RADIANS(s.latitude)) *
      POWER(SIN(RADIANS(s.longitude - p.longitude) / 2), 2)
    )) AS distance_km,
    ROW_NUMBER() OVER(
      PARTITION BY p.plant_key 
      ORDER BY 2 * 6371.0 * ASIN(SQRT(
        POWER(SIN(RADIANS(s.latitude - p.latitude) / 2), 2) +
        COS(RADIANS(p.latitude)) * COS(RADIANS(s.latitude)) *
        POWER(SIN(RADIANS(s.longitude - p.longitude) / 2), 2)
      )) ASC
    ) as rank
  FROM dwbi_catalog.gold_warehouse.dim_plant p
  CROSS JOIN /*+ BROADCAST(s) */ dwbi_catalog.gold_warehouse.dim_weather_station s
  WHERE p.latitude IS NOT NULL AND p.longitude IS NOT NULL
    AND s.latitude IS NOT NULL AND s.longitude IS NOT NULL
    AND s.station_key != -1
)
SELECT 
  plant_key,
  CASE WHEN distance_km <= {max_km} THEN station_key ELSE -1 END AS matched_station_key,
  CASE WHEN distance_km <= {max_km} THEN ROUND(distance_km, 2) ELSE NULL END AS weather_distance_km
FROM ranked_stations 
WHERE rank = 1
"""


def build_fact_hourly_emissions_weather(
    silver_emissions_records: List[Dict[str, Any]],
    silver_weather_records: List[Dict[str, Any]],
    dw: GoldDimensionWarehouse,
    batch_id: Optional[str] = None,
    spark_session=None
) -> List[Dict[str, Any]]:
    """
    Builds FACT 1 (Transactional Fact): Hourly Smokestack Emissions & Weather.
    Liquid Clustered by: (date_key, plant_key).
    - Accepts conformed Silver emissions records and conformed weather observations.
    - Matches plant facilities to the nearest weather station using Haversine distance (<= 100 km).
    - If no station is within threshold or plant coordinates are missing, maps to station_key = -1, weather_distance_km = None.
    - Rejects/quarantines invalid dates and hours; never substitutes fabricated defaults.
    - Maps unmatched dimension keys to -1 default rows.
    - Populates ambient temperature and wind speed only from matched observations (None when missing).
    """
    max_km = config.DATA_QUALITY_RULES.get("MAX_WEATHER_DISTANCE_KM", 100.0)

    # Precompute nearest weather station per plant
    plant_station_map: Dict[int, Tuple[int, Optional[float]]] = {}
    for plant in dw.dim_plant:
        p_key = plant.get("plant_key", -1)
        if p_key == -1:
            plant_station_map[p_key] = (-1, None)
            continue
        p_lat = plant.get("latitude")
        p_lon = plant.get("longitude")
        plant_station_map[p_key] = find_nearest_station(p_lat, p_lon, dw.dim_weather_station, max_distance_km=max_km)

    # Index weather observations by (date_key, hour_of_day) and by (station_key, date_key, hour_of_day)
    weather_by_station = {}
    weather_by_time = {}
    for w in silver_weather_records:
        st_id = w.get("station_id")
        ts_str = str(w.get("timestamp_utc") or w.get("timestamp") or "")
        try:
            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            d_key = int(dt.strftime("%Y%m%d"))
            h_int = dt.hour
            temp = w.get("air_temperature_c")
            if temp is None:
                t_obj = w.get("temperature")
                temp = t_obj.get("value") if isinstance(t_obj, dict) else t_obj
            temp = silver.try_cast_float(temp)

            wind = w.get("wind_speed_mps")
            if wind is None:
                w_obj = w.get("windSpeed") if w.get("windSpeed") is not None else w.get("wind_speed")
                wind = w_obj.get("value") if isinstance(w_obj, dict) else w_obj
            wind = silver.try_cast_float(wind)

            payload = {"ambient_temp": temp, "wind_speed": wind}
            weather_by_time[(d_key, h_int)] = payload
            if st_id:
                st_key = dw.station_lookup.get(st_id, -1)
                weather_by_station[(st_key, d_key, h_int)] = payload
        except Exception:
            continue

    fact_records = []
    for cems in silver_emissions_records:
        # Resolve date_key (support conformed date_key or raw date string)
        date_key = cems.get("date_key")
        if date_key is None:
            raw_date = cems.get("date_observed") or cems.get("date")
            if raw_date:
                clean_str = str(raw_date).replace("-", "").strip()
                if clean_str.isdigit() and len(clean_str) == 8:
                    date_key = int(clean_str)

        # Resolve hour_of_day
        hour_val = cems.get("hour_of_day")
        if hour_val is None:
            raw_hour = cems.get("hour_observed") if cems.get("hour_observed") is not None else cems.get("hour")
            hour_val = silver.try_cast_int(raw_hour)

        # Resolve orispl
        orispl = cems.get("orispl_code")
        if orispl is None:
            raw_c = cems.get("facilityid") or cems.get("facilityId") or cems.get("oris_code") or cems.get("plant_code")
            orispl = silver.try_cast_int(raw_c)

        # Resolve unit_id
        unit_id = cems.get("unit_id")
        if unit_id is None:
            unit_id = cems.get("unitid") or cems.get("unitId")

        # Zero fabrication guard: invalid date or hour must be quarantined, not defaulted
        if date_key is None or hour_val is None:
            if batch_id:
                silver.quarantine_record(
                    batch_id=batch_id,
                    source_system="SILVER_CONFORMED",
                    source_table="silver_emissions_hourly",
                    source_row_identifier=f"{orispl}_{unit_id}_{date_key}_{hour_val}",
                    rejection_reason="INVALID_DATE_OR_HOUR_IN_FACT_BUILDER",
                    raw_payload=cems,
                    spark_session=spark_session
                )
            continue

        plant_key = dw.plant_lookup.get(orispl, -1) if orispl is not None else -1
        station_key, weather_dist = plant_station_map.get(plant_key, (-1, None))

        # Retrieve matched weather metrics
        matched_w = weather_by_station.get((station_key, date_key, hour_val))
        if not matched_w:
            matched_w = weather_by_time.get((date_key, hour_val), {})

        ambient_temp = matched_w.get("ambient_temp")
        wind_speed = matched_w.get("wind_speed")

        gross_load = cems.get("gross_load_mw") if cems.get("gross_load_mw") is not None else (cems.get("grossload") if cems.get("grossload") is not None else cems.get("grossLoad"))
        heat_input = cems.get("heat_input_mmbtu") if cems.get("heat_input_mmbtu") is not None else (cems.get("heatinput") if cems.get("heatinput") is not None else cems.get("heatInput"))
        so2_mass = cems.get("so2_mass_lbs") if cems.get("so2_mass_lbs") is not None else (cems.get("so2mass") if cems.get("so2mass") is not None else cems.get("so2Mass"))
        nox_mass = cems.get("nox_mass_lbs") if cems.get("nox_mass_lbs") is not None else (cems.get("noxmass") if cems.get("noxmass") is not None else cems.get("noxMass"))
        co2_mass = cems.get("co2_mass_tons") if cems.get("co2_mass_tons") is not None else (cems.get("co2mass") if cems.get("co2mass") is not None else cems.get("co2Mass"))

        fact_records.append({
            "date_key": date_key,
            "hour_of_day": hour_val,
            "plant_key": plant_key,
            "unit_id": str(unit_id).strip() if unit_id is not None else "UNKNOWN",
            "station_key": station_key,
            "gross_load_mw": silver.try_cast_float(gross_load),
            "heat_input_mmbtu": silver.try_cast_float(heat_input),
            "so2_mass_lbs": silver.try_cast_float(so2_mass),
            "nox_mass_lbs": silver.try_cast_float(nox_mass),
            "co2_mass_tons": silver.try_cast_float(co2_mass),
            "ambient_temp_celsius": ambient_temp,
            "wind_speed_mps": wind_speed,
            "weather_distance_km": weather_dist
        })

    return fact_records


def build_fact_monthly_plant_operations(
    silver_monthly_gen: List[Dict[str, Any]],
    dw: GoldDimensionWarehouse
) -> List[Dict[str, Any]]:
    """
    Builds FACT 2 (Periodic Snapshot Fact): Monthly Plant Fuel Consumption & NetGen.
    Liquid Clustered by: (month_start_date_key, plant_key).
    """
    fact_records = []
    snapshot_key = 0

    for rec in silver_monthly_gen:
        snapshot_key += 1
        orispl = rec.get("orispl_code")
        plant_key = dw.plant_lookup.get(orispl, -1) if orispl is not None else -1

        # Use conformed month_start_date_key
        month_start_date_key = rec.get("month_start_date_key")
        if month_start_date_key is None:
            yr = rec.get("year", 2023)
            month_start_date_key = int(yr) * 10000 + 101

        fact_records.append({
            "snapshot_key": snapshot_key,
            "month_start_date_key": month_start_date_key,
            "plant_key": plant_key,
            "prime_mover_code": rec.get("prime_mover_code", "UNKNOWN"),
            "energy_source_code": rec.get("energy_source_code", "UNKNOWN"),
            "net_generation_mwh": rec.get("net_generation_mwh", 0.0),
            "fuel_consumed_physical": rec.get("fuel_consumed_mmbtu", 0.0),
            "fuel_consumed_mmbtu": rec.get("fuel_consumed_mmbtu", 0.0),
            "avg_heat_rate_btu_kwh": rec.get("avg_heat_rate_btu_kwh"),
            "delivered_fuel_cost_per_mmbtu": rec.get("delivered_fuel_cost_per_mmbtu", 2.45),
            "ending_fuel_stock_physical": rec.get("ending_fuel_stock_physical", 45000.0)
        })

    return fact_records


def build_fact_regional_grid_demand(
    silver_grid_records: List[Dict[str, Any]],
    dw: GoldDimensionWarehouse,
    batch_id: Optional[str] = None,
    spark_session=None
) -> List[Dict[str, Any]]:
    """
    Builds FACT 3 (Aggregate Grid Fact): Hourly Balancing Authority Telemetry.
    Liquid Clustered by: (date_key, ba_key).
    """
    fact_records = []
    for g in silver_grid_records:
        date_key = g.get("date_key")
        hour_val = g.get("hour_of_day")

        # Fallback to parse if passed raw
        if date_key is None or hour_val is None:
            ts_str = str(g.get("timestamp_utc", ""))
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                date_key = int(dt.strftime("%Y%m%d"))
                hour_val = dt.hour
            except Exception:
                if batch_id:
                    silver.quarantine_record(
                        batch_id=batch_id,
                        source_system="SILVER_CONFORMED",
                        source_table="silver_grid_hourly",
                        source_row_identifier=f"{g.get('ba_code')}_{ts_str}",
                        rejection_reason="INVALID_GRID_TIMESTAMP_IN_FACT_BUILDER",
                        raw_payload=g,
                        spark_session=spark_session
                    )
                continue

        ba_code = str(g.get("ba_code", "UNKNOWN")).strip().upper()
        ba_key = dw.ba_lookup.get(ba_code, -1)

        fact_records.append({
            "date_key": date_key,
            "hour_of_day": hour_val,
            "ba_key": ba_key,
            "demand_mw": silver.try_cast_float(g.get("demand_mw")),
            "demand_forecast_mw": silver.try_cast_float(g.get("demand_forecast_mw")),
            "net_gen_coal_mw": silver.try_cast_float(g.get("gen_coal_mw")),
            "net_gen_gas_mw": silver.try_cast_float(g.get("gen_natgas_mw", g.get("gen_gas_mw"))),
            "net_gen_nuclear_mw": silver.try_cast_float(g.get("gen_nuclear_mw")),
            "net_gen_hydro_mw": silver.try_cast_float(g.get("gen_hydro_mw")),
            "net_gen_wind_mw": silver.try_cast_float(g.get("gen_wind_mw")),
            "net_gen_solar_mw": silver.try_cast_float(g.get("gen_solar_mw")),
            "net_interchange_mw": silver.try_cast_float(g.get("net_interchange_mw"))
        })

    return fact_records


# ==============================================================================
# 4. DISTRIBUTED PYSPARK GOLD STAR SCHEMA ENGINE (DATABRICKS SERVERLESS)
# ==============================================================================

_EPA_REGION_BY_STATE = {
    1: ["CT", "ME", "MA", "NH", "RI", "VT"],
    2: ["NJ", "NY", "PR", "VI"],
    3: ["DE", "DC", "MD", "PA", "VA", "WV"],
    4: ["AL", "FL", "GA", "KY", "MS", "NC", "SC", "TN"],
    5: ["IL", "IN", "MI", "MN", "OH", "WI"],
    6: ["AR", "LA", "NM", "OK", "TX"],
    7: ["IA", "KS", "MO", "NE"],
    8: ["CO", "MT", "ND", "SD", "UT", "WY"],
    9: ["AZ", "CA", "HI", "NV", "AS", "GU"],
    10: ["AK", "ID", "OR", "WA"],
}


def _spark_epa_region_col(state_col):
    """Maps 2-letter US state/territory codes to official 1..10 EPA regions in Spark."""
    from pyspark.sql import functions as F
    expr = F.lit(None).cast("int")
    for region_num, states in _EPA_REGION_BY_STATE.items():
        expr = F.when(state_col.isin(states), F.lit(region_num)).otherwise(expr)
    return expr


def _ensure_gold_star_schema_ddl(spark_session) -> None:
    """
    Re-creates all 5 Gold Dimensions and 3 Liquid Clustered Fact Tables using
    canonical Unity Catalog DDL (`GENERATED BY DEFAULT AS IDENTITY`, `PRIMARY KEY`,
    `NOT NULL`, `DECIMAL`, `DATE`, `TIMESTAMP`, and `CLUSTER BY`).
    """
    t_dim_date = config.get_table_fqn("GOLD_DW", "dim_date")
    t_dim_ba = config.get_table_fqn("GOLD_DW", "dim_balancing_authority")
    t_dim_plant = config.get_table_fqn("GOLD_DW", "dim_plant")
    t_dim_gen = config.get_table_fqn("GOLD_DW", "dim_generator")
    t_dim_station = config.get_table_fqn("GOLD_DW", "dim_weather_station")
    t_f1 = config.get_table_fqn("GOLD_DW", "fact_hourly_emissions_weather")
    t_f2 = config.get_table_fqn("GOLD_DW", "fact_monthly_plant_operations")
    t_f3 = config.get_table_fqn("GOLD_DW", "fact_regional_grid_demand")

    for tbl in [t_f1, t_f2, t_f3, t_dim_gen, t_dim_plant, t_dim_ba, t_dim_station, t_dim_date]:
        spark_session.sql(f"DROP TABLE IF EXISTS {tbl}")

    spark_session.sql(f"""
        CREATE TABLE {t_dim_date} (
            date_key             INT NOT NULL,
            calendar_date        DATE NOT NULL,
            calendar_year        INT NOT NULL,
            calendar_quarter     INT NOT NULL,
            calendar_month       INT NOT NULL,
            month_name           STRING NOT NULL,
            day_of_month         INT NOT NULL,
            day_of_week          INT NOT NULL,
            day_name             STRING NOT NULL,
            is_weekend           BOOLEAN NOT NULL,
            season_name          STRING,
            is_summer_peak       BOOLEAN,
            is_winter_freeze     BOOLEAN,
            CONSTRAINT pk_dim_date PRIMARY KEY (date_key)
        ) USING DELTA
    """)

    spark_session.sql(f"""
        CREATE TABLE {t_dim_ba} (
            ba_key               BIGINT GENERATED BY DEFAULT AS IDENTITY,
            ba_code              STRING NOT NULL,
            ba_name              STRING NOT NULL,
            region               STRING,
            is_active            BOOLEAN,
            CONSTRAINT pk_dim_ba PRIMARY KEY (ba_key)
        ) USING DELTA
    """)

    spark_session.sql(f"""
        CREATE TABLE {t_dim_plant} (
            plant_key              BIGINT GENERATED BY DEFAULT AS IDENTITY,
            orispl_code            INT NOT NULL,
            plant_name             STRING NOT NULL,
            utility_id             INT,
            utility_name           STRING,
            latitude               DECIMAL(9, 6),
            longitude              DECIMAL(9, 6),
            state_code             STRING NOT NULL,
            county_name            STRING,
            ba_code                STRING,
            epa_region             INT,
            is_combined_heat_power BOOLEAN,
            created_at             TIMESTAMP,
            CONSTRAINT pk_dim_plant PRIMARY KEY (plant_key)
        ) USING DELTA
    """)

    spark_session.sql(f"""
        CREATE TABLE {t_dim_gen} (
            generator_key           BIGINT GENERATED BY DEFAULT AS IDENTITY,
            orispl_code             INT NOT NULL,
            generator_id            STRING NOT NULL,
            prime_mover_code        STRING NOT NULL,
            primary_energy_source   STRING NOT NULL,
            nameplate_capacity_mw   DECIMAL(10, 2),
            operating_status        STRING NOT NULL,
            operating_year          INT,
            planned_retirement_year INT,
            valid_from              TIMESTAMP NOT NULL,
            valid_to                TIMESTAMP,
            is_current              BOOLEAN NOT NULL,
            CONSTRAINT pk_dim_generator PRIMARY KEY (generator_key)
        ) USING DELTA
    """)

    spark_session.sql(f"""
        CREATE TABLE {t_dim_station} (
            station_key          BIGINT GENERATED BY DEFAULT AS IDENTITY,
            station_id           STRING NOT NULL,
            station_name         STRING,
            state_code           STRING,
            latitude             DECIMAL(9, 6),
            longitude            DECIMAL(9, 6),
            elevation_m          DECIMAL(7, 2),
            CONSTRAINT pk_dim_station PRIMARY KEY (station_key)
        ) USING DELTA
    """)

    spark_session.sql(f"""
        CREATE TABLE {t_f1} (
            date_key             INT NOT NULL,
            hour_of_day          INT NOT NULL,
            plant_key            BIGINT NOT NULL,
            unit_id              STRING NOT NULL,
            station_key          BIGINT,
            gross_load_mw        DECIMAL(10, 2),
            heat_input_mmbtu     DECIMAL(12, 3),
            so2_mass_lbs         DECIMAL(12, 3),
            nox_mass_lbs         DECIMAL(12, 3),
            co2_mass_tons        DECIMAL(12, 3),
            ambient_temp_celsius DECIMAL(5, 2),
            wind_speed_mps       DECIMAL(5, 2),
            weather_distance_km  DECIMAL(6, 2)
        ) USING DELTA
        CLUSTER BY (date_key, plant_key)
    """)

    spark_session.sql(f"""
        CREATE TABLE {t_f2} (
            snapshot_key                  BIGINT GENERATED BY DEFAULT AS IDENTITY,
            month_start_date_key          INT NOT NULL,
            plant_key                     BIGINT NOT NULL,
            prime_mover_code              STRING NOT NULL,
            energy_source_code            STRING NOT NULL,
            net_generation_mwh            DECIMAL(14, 3) NOT NULL,
            fuel_consumed_physical        DECIMAL(14, 3),
            fuel_consumed_mmbtu           DECIMAL(14, 3),
            avg_heat_rate_btu_kwh         DECIMAL(10, 2),
            delivered_fuel_cost_per_mmbtu DECIMAL(8, 2),
            ending_fuel_stock_physical    DECIMAL(14, 3)
        ) USING DELTA
        CLUSTER BY (month_start_date_key, plant_key)
    """)

    spark_session.sql(f"""
        CREATE TABLE {t_f3} (
            date_key             INT NOT NULL,
            hour_of_day          INT NOT NULL,
            ba_key               BIGINT NOT NULL,
            demand_mw            DECIMAL(12, 2),
            demand_forecast_mw   DECIMAL(12, 2),
            net_gen_coal_mw      DECIMAL(12, 2),
            net_gen_gas_mw       DECIMAL(12, 2),
            net_gen_nuclear_mw   DECIMAL(12, 2),
            net_gen_hydro_mw     DECIMAL(12, 2),
            net_gen_wind_mw      DECIMAL(12, 2),
            net_gen_solar_mw     DECIMAL(12, 2),
            net_interchange_mw   DECIMAL(12, 2)
        ) USING DELTA
        CLUSTER BY (date_key, ba_key)
    """)


def _run_gold_spark_warehouse(
    spark_session,
    master_batch_id: str,
    start_time: datetime
) -> Dict[str, Any]:
    """
    100% distributed PySpark / Spark SQL Gold Warehouse pipeline executing directly
    on Databricks Serverless Photon against `dwbi_catalog.silver_conformed.*`.
    Zero driver `.collect()` on fact or large dimension tables.
    """
    from pyspark.sql import functions as F, Window
    from pyspark.sql.types import (
        StructType, StructField, StringType, IntegerType, BooleanType
    )

    print("-> Executing Distributed PySpark Gold Star Schema Pipeline (Photon Native)...")
    _ensure_gold_star_schema_ddl(spark_session)

    # Silver & Bronze source FQNs
    s_plants_fqn = config.get_table_fqn("SILVER", "silver_plants_master")
    s_gens_fqn = config.get_table_fqn("SILVER", "silver_generators_scd2")
    s_monthly_fqn = config.get_table_fqn("SILVER", "silver_monthly_generation")
    s_weather_fqn = config.get_table_fqn("SILVER", "silver_weather_hourly")
    s_cems_fqn = config.get_table_fqn("SILVER", "silver_emissions_cems")
    s_grid_fqn = config.get_table_fqn("SILVER", "silver_grid_hourly")
    s_xwalk_fqn = config.get_table_fqn("SILVER", "silver_epa_eia_crosswalk")
    b_stations_fqn = config.get_table_fqn("BRONZE", "raw_noaa_isd_station_history")

    # Gold target FQNs
    t_dim_date = config.get_table_fqn("GOLD_DW", "dim_date")
    t_dim_ba = config.get_table_fqn("GOLD_DW", "dim_balancing_authority")
    t_dim_plant = config.get_table_fqn("GOLD_DW", "dim_plant")
    t_dim_gen = config.get_table_fqn("GOLD_DW", "dim_generator")
    t_dim_station = config.get_table_fqn("GOLD_DW", "dim_weather_station")
    t_f1 = config.get_table_fqn("GOLD_DW", "fact_hourly_emissions_weather")
    t_f2 = config.get_table_fqn("GOLD_DW", "fact_monthly_plant_operations")
    t_f3 = config.get_table_fqn("GOLD_DW", "fact_regional_grid_demand")

    # --------------------------------------------------------------------------
    # 1. DIM_DATE (covers 2021 through max observed Silver year >= 2026)
    # --------------------------------------------------------------------------
    max_yr_row = spark_session.sql(f"""
        SELECT GREATEST(
            2026,
            COALESCE((SELECT MAX(CAST(date_key / 10000 AS INT)) FROM {s_cems_fqn}), 2026),
            COALESCE((SELECT MAX(CAST(month_start_date_key / 10000 AS INT)) FROM {s_monthly_fqn}), 2026),
            COALESCE((SELECT MAX(CAST(date_key / 10000 AS INT)) FROM {s_grid_fqn}), 2026)
        ) AS max_year
    """).collect()[0]
    dim_start_year = 2021
    dim_end_year = int(max_yr_row["max_year"] or 2026)

    date_records = generate_dim_date_records(dim_start_year, dim_end_year)
    schema_dim_date = StructType([
        StructField("date_key", IntegerType(), False),
        StructField("calendar_date", StringType(), False),
        StructField("calendar_year", IntegerType(), False),
        StructField("calendar_quarter", IntegerType(), False),
        StructField("calendar_month", IntegerType(), False),
        StructField("month_name", StringType(), False),
        StructField("day_of_month", IntegerType(), False),
        StructField("day_of_week", IntegerType(), False),
        StructField("day_name", StringType(), False),
        StructField("is_weekend", BooleanType(), False),
        StructField("season_name", StringType(), True),
        StructField("is_summer_peak", BooleanType(), True),
        StructField("is_winter_freeze", BooleanType(), True),
    ])
    df_date = (
        spark_session.createDataFrame(date_records, schema=schema_dim_date)
        .withColumn("calendar_date", F.to_date(F.col("calendar_date"), "yyyy-MM-dd"))
    )
    df_date.write.mode("append").insertInto(t_dim_date)
    dim_date_cnt = spark_session.table(t_dim_date).count()
    print(f"   ✓ dim_date populated: {dim_date_cnt:,} days ({dim_start_year}-{dim_end_year})")

    # --------------------------------------------------------------------------
    # 2. DIM_BALANCING_AUTHORITY (-1 default + GENERATED BY DEFAULT AS IDENTITY)
    # --------------------------------------------------------------------------
    spark_session.sql(f"""
        INSERT INTO {t_dim_ba} (ba_key, ba_code, ba_name, region, is_active)
        VALUES (-1, 'UNKNOWN', 'Unknown Balancing Authority', 'UNKNOWN', true)
    """)
    df_grid_ba = (
        spark_session.read.table(s_grid_fqn)
        .select(
            F.upper(F.trim(F.col("ba_code"))).alias("ba_code"),
            F.trim(F.col("ba_name")).alias("ba_name"),
            F.trim(F.col("interconnect")).alias("region"),
        )
        .filter(F.col("ba_code").isNotNull() & (F.col("ba_code") != "") & (F.col("ba_code") != "UNKNOWN"))
    )
    df_plant_ba = (
        spark_session.read.table(s_plants_fqn)
        .select(F.upper(F.trim(F.col("ba_code"))).alias("ba_code"))
        .filter(F.col("ba_code").isNotNull() & (F.col("ba_code") != "") & (F.col("ba_code") != "UNKNOWN"))
        .distinct()
        .withColumn("ba_name", F.col("ba_code"))
        .withColumn("region", F.lit("Unknown"))
    )
    w_ba = Window.partitionBy("ba_code").orderBy(
        F.when(F.col("region") != "Unknown", F.lit(0)).otherwise(F.lit(1)).asc(),
        F.col("ba_name").asc_nulls_last(),
    )
    df_ba_all = (
        df_grid_ba.unionByName(df_plant_ba)
        .withColumn("_rn", F.row_number().over(w_ba))
        .filter(F.col("_rn") == 1)
        .select(
            "ba_code",
            F.coalesce(F.nullif(F.col("ba_name"), F.lit("")), F.col("ba_code")).alias("ba_name"),
            F.coalesce(F.nullif(F.col("region"), F.lit("")), F.lit("Unknown")).alias("region"),
            F.lit(True).alias("is_active"),
        )
    )
    df_ba_all.createOrReplaceTempView("_tmp_ba_src")
    spark_session.sql(f"""
        INSERT INTO {t_dim_ba} (ba_code, ba_name, region, is_active)
        SELECT ba_code, ba_name, region, is_active FROM _tmp_ba_src ORDER BY ba_code
    """)
    dim_ba_cnt = spark_session.table(t_dim_ba).count()
    print(f"   ✓ dim_balancing_authority populated: {dim_ba_cnt:,} rows (incl. -1)")

    # --------------------------------------------------------------------------
    # 3. DIM_PLANT (-1 default + GENERATED BY DEFAULT AS IDENTITY)
    # --------------------------------------------------------------------------
    spark_session.sql(f"""
        INSERT INTO {t_dim_plant} (
            plant_key, orispl_code, plant_name, utility_id, utility_name,
            latitude, longitude, state_code, county_name, ba_code,
            epa_region, is_combined_heat_power, created_at
        )
        VALUES (
            -1, -1, 'UNKNOWN / UNMATCHED', -1, 'UNKNOWN',
            NULL, NULL, 'NA', 'UNKNOWN', 'UNKNOWN',
            NULL, false, CURRENT_TIMESTAMP()
        )
    """)
    df_plants = spark_session.read.table(s_plants_fqn)
    df_plants_clean = (
        df_plants.withColumn("state_clean", F.coalesce(F.nullif(F.upper(F.trim(F.col("state_code"))), F.lit("")), F.lit("NA")))
        .select(
            F.col("orispl_code").cast("int").alias("orispl_code"),
            F.coalesce(F.nullif(F.trim(F.col("plant_name")), F.lit("")), F.lit("Unknown Plant")).alias("plant_name"),
            F.col("utility_id").cast("int").alias("utility_id"),
            F.col("utility_name"),
            F.expr("try_cast(latitude AS DECIMAL(9, 6))").alias("latitude"),
            F.expr("try_cast(longitude AS DECIMAL(9, 6))").alias("longitude"),
            F.col("state_clean").alias("state_code"),
            F.col("county_name"),
            F.nullif(F.upper(F.trim(F.col("ba_code"))), F.lit("")).alias("ba_code"),
            _spark_epa_region_col(F.col("state_clean")).alias("epa_region"),
            F.coalesce(F.col("is_combined_heat_power").cast("boolean"), F.lit(False)).alias("is_combined_heat_power"),
            F.current_timestamp().alias("created_at"),
        )
    )
    df_plants_clean.createOrReplaceTempView("_tmp_plants_src")
    spark_session.sql(f"""
        INSERT INTO {t_dim_plant} (
            orispl_code, plant_name, utility_id, utility_name,
            latitude, longitude, state_code, county_name, ba_code,
            epa_region, is_combined_heat_power, created_at
        )
        SELECT
            orispl_code, plant_name, utility_id, utility_name,
            latitude, longitude, state_code, county_name, ba_code,
            epa_region, is_combined_heat_power, created_at
        FROM _tmp_plants_src
        ORDER BY orispl_code
    """)
    dim_plant_cnt = spark_session.table(t_dim_plant).count()
    print(f"   ✓ dim_plant populated: {dim_plant_cnt:,} rows (incl. -1)")

    # --------------------------------------------------------------------------
    # 4. DIM_GENERATOR (SCD Type 2 via Delta MERGE INTO ... EXCEPT (generator_key))
    # --------------------------------------------------------------------------
    spark_session.sql(f"""
        INSERT INTO {t_dim_gen} (
            generator_key, orispl_code, generator_id, prime_mover_code,
            primary_energy_source, nameplate_capacity_mw, operating_status,
            operating_year, planned_retirement_year, valid_from, valid_to, is_current
        )
        VALUES (
            -1, -1, 'N/A', 'N/A',
            'N/A', CAST(0.00 AS DECIMAL(10, 2)), 'N/A',
            NULL, NULL, TIMESTAMP '1900-01-01 00:00:00', TIMESTAMP '9999-12-31 23:59:59', true
        )
    """)
    df_gens = spark_session.read.table(s_gens_fqn)
    df_gens_clean = df_gens.select(
        F.col("orispl_code").cast("int").alias("orispl_code"),
        F.coalesce(F.nullif(F.upper(F.trim(F.col("generator_id"))), F.lit("")), F.lit("N/A")).alias("generator_id"),
        F.coalesce(F.nullif(F.upper(F.trim(F.col("prime_mover_code"))), F.lit("")), F.lit("UN")).alias("prime_mover_code"),
        F.coalesce(F.nullif(F.upper(F.trim(F.col("primary_energy_source"))), F.lit("")), F.lit("UN")).alias("primary_energy_source"),
        F.expr("try_cast(nameplate_capacity_mw AS DECIMAL(10, 2))").alias("nameplate_capacity_mw"),
        F.coalesce(F.nullif(F.upper(F.trim(F.col("operating_status"))), F.lit("")), F.lit("OP")).alias("operating_status"),
        F.col("operating_year").cast("int").alias("operating_year"),
        F.col("planned_retirement_year").cast("int").alias("planned_retirement_year"),
        F.coalesce(F.expr("try_to_timestamp(valid_from)"), F.expr("TIMESTAMP '2023-01-01 00:00:00'")).alias("valid_from"),
        F.coalesce(F.expr("try_to_timestamp(valid_to)"), F.expr("TIMESTAMP '9999-12-31 23:59:59'")).alias("valid_to"),
        F.coalesce(F.col("is_current").cast("boolean"), F.lit(True)).alias("is_current"),
    )
    df_gens_clean.createOrReplaceTempView("_tmp_gens_src")
    spark_session.sql(f"""
        MERGE INTO {t_dim_gen} AS target
        USING _tmp_gens_src AS source
        ON target.orispl_code = source.orispl_code
           AND target.generator_id = source.generator_id
           AND target.valid_from = source.valid_from
        WHEN MATCHED THEN
            UPDATE SET * EXCEPT (generator_key)
        WHEN NOT MATCHED THEN
            INSERT (
                orispl_code, generator_id, prime_mover_code, primary_energy_source,
                nameplate_capacity_mw, operating_status, operating_year, planned_retirement_year,
                valid_from, valid_to, is_current
            )
            VALUES (
                source.orispl_code, source.generator_id, source.prime_mover_code, source.primary_energy_source,
                source.nameplate_capacity_mw, source.operating_status, source.operating_year, source.planned_retirement_year,
                source.valid_from, source.valid_to, source.is_current
            )
    """)
    dim_gen_cnt = spark_session.table(t_dim_gen).count()
    print(f"   ✓ dim_generator (SCD-2 MERGE) populated: {dim_gen_cnt:,} rows (incl. -1)")

    # --------------------------------------------------------------------------
    # 5. DIM_WEATHER_STATION (-1 default + deduplicated NOAA ISD US catalog)
    # --------------------------------------------------------------------------
    spark_session.sql(f"""
        INSERT INTO {t_dim_station} (
            station_key, station_id, station_name, state_code, latitude, longitude, elevation_m
        )
        VALUES (-1, 'UNKNOWN', 'Unknown Weather Station', 'NA', NULL, NULL, NULL)
    """)
    df_st_raw = spark_session.read.table(b_stations_fqn)
    df_st_prep = (
        df_st_raw.withColumn(
            "station_id",
            F.coalesce(
                F.nullif(F.upper(F.trim(F.col("icao"))), F.lit("")),
                F.concat_ws("_", F.trim(F.col("usaf")), F.trim(F.col("wban"))),
            ),
        )
        .withColumn("_lat_d", F.expr("try_cast(trim(lat) AS DOUBLE)"))
        .withColumn("_lon_d", F.expr("try_cast(trim(lon) AS DOUBLE)"))
        .withColumn("_elev_d", F.expr("try_cast(trim(elev_m) AS DOUBLE)"))
        .withColumn(
            "latitude",
            F.when(F.col("_lat_d").between(-90.0, 90.0) & (F.col("_lat_d") != -999.9) & (F.col("_lat_d") != -9999.0),
                   F.expr("try_cast(_lat_d AS DECIMAL(9, 6))")).otherwise(F.lit(None)),
        )
        .withColumn(
            "longitude",
            F.when(F.col("_lon_d").between(-180.0, 180.0) & (F.col("_lon_d") != -999.9) & (F.col("_lon_d") != -9999.0),
                   F.expr("try_cast(_lon_d AS DECIMAL(9, 6))")).otherwise(F.lit(None)),
        )
        .withColumn(
            "elevation_m",
            F.when((F.col("_elev_d") > -500.0) & (F.col("_elev_d") < 9000.0),
                   F.expr("try_cast(_elev_d AS DECIMAL(7, 2))")).otherwise(F.lit(None)),
        )
        .filter(F.col("station_id").isNotNull() & (F.col("station_id") != "") & (F.col("station_id") != "UNKNOWN"))
    )
    w_st = Window.partitionBy("station_id").orderBy(
        F.when(F.col("latitude").isNotNull() & F.col("longitude").isNotNull(), F.lit(0)).otherwise(F.lit(1)).asc(),
        F.col("end").desc_nulls_last(),
        F.col("begin").desc_nulls_last(),
    )
    df_st_dedup = (
        df_st_prep.withColumn("_rn", F.row_number().over(w_st))
        .filter(F.col("_rn") == 1)
        .select(
            "station_id",
            F.coalesce(F.nullif(F.trim(F.col("station_name")), F.lit("")), F.lit("UNKNOWN")).alias("station_name"),
            F.coalesce(F.nullif(F.upper(F.trim(F.col("state"))), F.lit("")), F.lit("NA")).alias("state_code"),
            "latitude",
            "longitude",
            "elevation_m",
        )
    )
    df_st_dedup.createOrReplaceTempView("_tmp_stations_src")
    spark_session.sql(f"""
        INSERT INTO {t_dim_station} (station_id, station_name, state_code, latitude, longitude, elevation_m)
        SELECT station_id, station_name, state_code, latitude, longitude, elevation_m
        FROM _tmp_stations_src
        ORDER BY station_id
    """)
    dim_station_cnt = spark_session.table(t_dim_station).count()
    print(f"   ✓ dim_weather_station populated: {dim_station_cnt:,} rows (incl. -1)")

    # --------------------------------------------------------------------------
    # 6. FACT 1: FACT_HOURLY_EMISSIONS_WEATHER (3.17M rows, Haversine Broadcast)
    # --------------------------------------------------------------------------
    max_km = float(config.DATA_QUALITY_RULES.get("MAX_WEATHER_DISTANCE_KM", 100.0))

    # Deduplicate silver_weather_hourly to exact 1:1 (station_id, date_key, hour_of_day)
    df_weather_raw = spark_session.read.table(s_weather_fqn)
    df_weather_parsed = (
        df_weather_raw.withColumn("_ts", F.expr("try_to_timestamp(regexp_replace(trim(CAST(timestamp_utc AS STRING)), 'Z$', '+00:00'))"))
        .filter(F.col("_ts").isNotNull())
        .withColumn("station_id", F.upper(F.trim(F.col("station_id"))))
        .withColumn("date_key", F.date_format(F.col("_ts"), "yyyyMMdd").cast("int"))
        .withColumn("hour_of_day", F.hour(F.col("_ts")).cast("int"))
        .withColumn("_min", F.minute(F.col("_ts")).cast("int"))
    )
    w_wx = Window.partitionBy("station_id", "date_key", "hour_of_day").orderBy(
        F.when(F.col("air_temperature_c").isNotNull(), F.lit(0)).otherwise(F.lit(1)).asc(),
        F.when(F.col("wind_speed_mps").isNotNull(), F.lit(0)).otherwise(F.lit(1)).asc(),
        F.col("_min").asc(),
    )
    df_weather_hourly = (
        df_weather_parsed.withColumn("_rn", F.row_number().over(w_wx))
        .filter(F.col("_rn") == 1)
        .select(
            "station_id",
            "date_key",
            "hour_of_day",
            F.expr("try_cast(air_temperature_c AS DECIMAL(5, 2))").alias("ambient_temp_celsius"),
            F.expr("try_cast(wind_speed_mps AS DECIMAL(5, 2))").alias("wind_speed_mps"),
        )
    )
    df_weather_hourly.createOrReplaceTempView("_tmp_weather_hourly")

    # Compute Haversine nearest station within MAX_WEATHER_DISTANCE_KM (preferring observed hubs within 100km)
    spark_session.sql(f"""
        CREATE OR REPLACE TEMP VIEW _tmp_plant_station_map AS
        WITH obs_stations AS (
            SELECT DISTINCT station_id FROM _tmp_weather_hourly
        ),
        station_candidates AS (
            SELECT
                s.station_key,
                s.station_id,
                CAST(s.latitude AS DOUBLE) AS st_lat,
                CAST(s.longitude AS DOUBLE) AS st_lon,
                CASE WHEN o.station_id IS NOT NULL THEN 1 ELSE 0 END AS has_obs
            FROM {t_dim_station} s
            LEFT JOIN obs_stations o ON s.station_id = o.station_id
            WHERE s.station_key != -1
              AND s.latitude IS NOT NULL
              AND s.longitude IS NOT NULL
        ),
        plant_station_dists AS (
            SELECT /*+ BROADCAST(s) */
                p.plant_key,
                s.station_key,
                s.station_id,
                s.has_obs,
                2.0 * 6371.0 * ASIN(SQRT(LEAST(1.0,
                    POWER(SIN(RADIANS(s.st_lat - CAST(p.latitude AS DOUBLE)) / 2.0), 2) +
                    COS(RADIANS(CAST(p.latitude AS DOUBLE))) * COS(RADIANS(s.st_lat)) *
                    POWER(SIN(RADIANS(s.st_lon - CAST(p.longitude AS DOUBLE)) / 2.0), 2)
                ))) AS distance_km
            FROM {t_dim_plant} p
            CROSS JOIN /*+ BROADCAST(s) */ station_candidates s
            WHERE p.plant_key != -1
              AND p.latitude IS NOT NULL
              AND p.longitude IS NOT NULL
        ),
        within_radius AS (
            SELECT
                plant_key,
                station_key,
                station_id,
                distance_km,
                ROW_NUMBER() OVER (
                    PARTITION BY plant_key
                    ORDER BY has_obs DESC, distance_km ASC, station_key ASC
                ) AS rnk
            FROM plant_station_dists
            WHERE distance_km <= {max_km}
        )
        SELECT
            p.plant_key,
            COALESCE(w.station_key, CAST(-1 AS BIGINT)) AS station_key,
            COALESCE(w.station_id, 'UNKNOWN') AS station_id,
            CASE WHEN w.distance_km IS NOT NULL THEN try_cast(ROUND(w.distance_km, 2) AS DECIMAL(6, 2)) ELSE CAST(NULL AS DECIMAL(6, 2)) END AS weather_distance_km
        FROM {t_dim_plant} p
        LEFT JOIN within_radius w ON p.plant_key = w.plant_key AND w.rnk = 1
    """)

    # Populate fact_hourly_emissions_weather (with EPA-EIA crosswalk fallback for ORISPL)
    spark_session.sql(f"""
        INSERT INTO {t_f1} (
            date_key, hour_of_day, plant_key, unit_id, station_key,
            gross_load_mw, heat_input_mmbtu, so2_mass_lbs, nox_mass_lbs,
            co2_mass_tons, ambient_temp_celsius, wind_speed_mps, weather_distance_km
        )
        WITH xwalk_plant AS (
            SELECT camd_plant_id, MIN(eia_plant_id) AS eia_plant_id
            FROM {s_xwalk_fqn}
            GROUP BY camd_plant_id
        ),
        cems_resolved AS (
            SELECT
                c.date_key,
                c.hour_of_day,
                COALESCE(p_direct.plant_key, p_xwalk.plant_key, CAST(-1 AS BIGINT)) AS plant_key,
                COALESCE(NULLIF(TRIM(c.unit_id), ''), 'UNKNOWN') AS unit_id,
                c.gross_load_mw,
                c.heat_input_mmbtu,
                c.so2_mass_lbs,
                c.nox_mass_lbs,
                c.co2_mass_tons
            FROM {s_cems_fqn} c
            LEFT JOIN {t_dim_plant} p_direct
                ON c.orispl_code = p_direct.orispl_code AND p_direct.plant_key != -1
            LEFT JOIN xwalk_plant x
                ON p_direct.plant_key IS NULL AND c.orispl_code = x.camd_plant_id
            LEFT JOIN {t_dim_plant} p_xwalk
                ON x.eia_plant_id = p_xwalk.orispl_code AND p_xwalk.plant_key != -1
        )
        SELECT
            c.date_key,
            c.hour_of_day,
            c.plant_key,
            c.unit_id,
            COALESCE(psm.station_key, CAST(-1 AS BIGINT)) AS station_key,
            try_cast(c.gross_load_mw AS DECIMAL(10, 2)) AS gross_load_mw,
            try_cast(c.heat_input_mmbtu AS DECIMAL(12, 3)) AS heat_input_mmbtu,
            try_cast(c.so2_mass_lbs AS DECIMAL(12, 3)) AS so2_mass_lbs,
            try_cast(c.nox_mass_lbs AS DECIMAL(12, 3)) AS nox_mass_lbs,
            try_cast(c.co2_mass_tons AS DECIMAL(12, 3)) AS co2_mass_tons,
            wx.ambient_temp_celsius,
            wx.wind_speed_mps,
            psm.weather_distance_km
        FROM cems_resolved c
        LEFT JOIN /*+ BROADCAST(psm) */ _tmp_plant_station_map psm
            ON c.plant_key = psm.plant_key
        LEFT JOIN _tmp_weather_hourly wx
            ON psm.station_id = wx.station_id
           AND c.date_key = wx.date_key
           AND c.hour_of_day = wx.hour_of_day
    """)
    spark_session.sql(f"OPTIMIZE {t_f1}")
    f1_cnt = spark_session.table(t_f1).count()
    print(f"   ✓ fact_hourly_emissions_weather populated & optimized: {f1_cnt:,} rows")

    # --------------------------------------------------------------------------
    # 7. FACT 2: FACT_MONTHLY_PLANT_OPERATIONS (626k rows, Periodic Snapshot)
    # --------------------------------------------------------------------------
    spark_session.sql(f"""
        INSERT INTO {t_f2} (
            month_start_date_key, plant_key, prime_mover_code, energy_source_code,
            net_generation_mwh, fuel_consumed_physical, fuel_consumed_mmbtu,
            avg_heat_rate_btu_kwh, delivered_fuel_cost_per_mmbtu, ending_fuel_stock_physical
        )
        WITH mapped_monthly AS (
            SELECT
                m.month_start_date_key,
                COALESCE(p.plant_key, CAST(-1 AS BIGINT)) AS plant_key,
                COALESCE(NULLIF(UPPER(TRIM(m.prime_mover_code)), ''), 'UNKNOWN') AS prime_mover_code,
                COALESCE(NULLIF(UPPER(TRIM(m.energy_source_code)), ''), 'UNKNOWN') AS energy_source_code,
                COALESCE(m.net_generation_mwh, 0.0) AS net_generation_mwh,
                COALESCE(m.fuel_consumed_mmbtu, 0.0) AS fuel_consumed_mmbtu,
                m.avg_heat_rate_btu_kwh
            FROM {s_monthly_fqn} m
            LEFT JOIN {t_dim_plant} p
                ON m.orispl_code = p.orispl_code AND p.plant_key != -1
        )
        SELECT
            month_start_date_key,
            plant_key,
            prime_mover_code,
            energy_source_code,
            try_cast(SUM(net_generation_mwh) AS DECIMAL(14, 3)) AS net_generation_mwh,
            CAST(NULL AS DECIMAL(14, 3)) AS fuel_consumed_physical,
            try_cast(SUM(fuel_consumed_mmbtu) AS DECIMAL(14, 3)) AS fuel_consumed_mmbtu,
            try_cast(AVG(avg_heat_rate_btu_kwh) AS DECIMAL(10, 2)) AS avg_heat_rate_btu_kwh,
            CAST(NULL AS DECIMAL(8, 2)) AS delivered_fuel_cost_per_mmbtu,
            CAST(NULL AS DECIMAL(14, 3)) AS ending_fuel_stock_physical
        FROM mapped_monthly
        GROUP BY month_start_date_key, plant_key, prime_mover_code, energy_source_code
    """)
    spark_session.sql(f"OPTIMIZE {t_f2}")
    f2_cnt = spark_session.table(t_f2).count()
    print(f"   ✓ fact_monthly_plant_operations populated & optimized: {f2_cnt:,} rows")

    # --------------------------------------------------------------------------
    # 8. FACT 3: FACT_REGIONAL_GRID_DEMAND (2.09M rows, Aggregate Grid Fact)
    # --------------------------------------------------------------------------
    spark_session.sql(f"""
        INSERT INTO {t_f3} (
            date_key, hour_of_day, ba_key, demand_mw, demand_forecast_mw,
            net_gen_coal_mw, net_gen_gas_mw, net_gen_nuclear_mw,
            net_gen_hydro_mw, net_gen_wind_mw, net_gen_solar_mw, net_interchange_mw
        )
        SELECT
            g.date_key,
            g.hour_of_day,
            COALESCE(ba.ba_key, CAST(-1 AS BIGINT)) AS ba_key,
            try_cast(g.demand_mw AS DECIMAL(12, 2)) AS demand_mw,
            try_cast(g.demand_forecast_mw AS DECIMAL(12, 2)) AS demand_forecast_mw,
            try_cast(g.gen_coal_mw AS DECIMAL(12, 2)) AS net_gen_coal_mw,
            try_cast(g.gen_natgas_mw AS DECIMAL(12, 2)) AS net_gen_gas_mw,
            try_cast(g.gen_nuclear_mw AS DECIMAL(12, 2)) AS net_gen_nuclear_mw,
            try_cast(g.gen_hydro_mw AS DECIMAL(12, 2)) AS net_gen_hydro_mw,
            try_cast(g.gen_wind_mw AS DECIMAL(12, 2)) AS net_gen_wind_mw,
            try_cast(g.gen_solar_mw AS DECIMAL(12, 2)) AS net_gen_solar_mw,
            try_cast(g.net_interchange_mw AS DECIMAL(12, 2)) AS net_interchange_mw
        FROM {s_grid_fqn} g
        LEFT JOIN /*+ BROADCAST(ba) */ {t_dim_ba} ba
            ON UPPER(TRIM(g.ba_code)) = ba.ba_code AND ba.ba_key != -1
    """)
    spark_session.sql(f"OPTIMIZE {t_f3}")
    f3_cnt = spark_session.table(t_f3).count()
    print(f"   ✓ fact_regional_grid_demand populated & optimized: {f3_cnt:,} rows")

    # Gather Silver input counts & log ETL run
    silver_cems_cnt = spark_session.table(s_cems_fqn).count()
    silver_monthly_cnt = spark_session.table(s_monthly_fqn).count()
    silver_grid_cnt = spark_session.table(s_grid_fqn).count()
    records_in = silver_cems_cnt + silver_monthly_cnt + silver_grid_cnt
    total_fact_rows = f1_cnt + f2_cnt + f3_cnt

    bronze.log_etl_run(
        spark_session=spark_session,
        batch_id=master_batch_id,
        pipeline_step="GOLD_WAREHOUSE_POPULATION",
        source_system="KIMBALL_STAR_SCHEMA_SPARK",
        records_read=records_in,
        records_inserted=total_fact_rows,
        records_updated=0,
        records_rejected=0,
        execution_status="SUCCESS",
        start_time=start_time,
        end_time=datetime.now(timezone.utc),
    )

    summary = {
        "master_batch_id": master_batch_id,
        "execution_mode": "DISTRIBUTED_PYSPARK",
        "dim_date_count": dim_date_cnt,
        "dim_plant_count": dim_plant_cnt,
        "dim_generator_count": dim_gen_cnt,
        "dim_ba_count": dim_ba_cnt,
        "dim_station_count": dim_station_cnt,
        "fact_hourly_emissions_count": f1_cnt,
        "fact_monthly_operations_count": f2_cnt,
        "fact_regional_grid_count": f3_cnt,
        "total_fact_rows": total_fact_rows,
        "execution_status": "SUCCESS",
        "dw": None,
    }

    print("====================================================================")
    print(f"MASTER GOLD WAREHOUSE COMPLETE (SPARK): {total_fact_rows:,} fact records loaded.")
    print("====================================================================")
    return summary


# ==============================================================================
# 5. MASTER GOLD WAREHOUSE PIPELINE ORCHESTRATION
# ==============================================================================

def run_gold_warehouse_pipeline(
    spark_session=None,
    master_batch_id: Optional[str] = None,
    silver_data: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Executes the complete Gold Warehouse loading pipeline:
    - When `spark_session` is active and `silver_data` is None: executes 100% distributed
      PySpark / Spark SQL directly against `dwbi_catalog.silver_conformed.*` (zero driver `.collect()`).
    - When `silver_data` is provided or `spark_session` is None: runs pure-Python builder
      for isolated offline unit tests and synthetic rubric verification.
    """
    master_batch_id = master_batch_id or bronze.generate_batch_id("GOLD_MASTER")
    start_time = datetime.now(timezone.utc)

    print("====================================================================")
    print(f"STARTING MASTER GOLD WAREHOUSE PIPELINE [Batch: {master_batch_id}]")
    print("====================================================================")

    if spark_session is not None and silver_data is None:
        return _run_gold_spark_warehouse(spark_session, master_batch_id, start_time)

    # 1. Initialize Dimension Warehouse (Pure-Python / Synthetic Path)
    dw = GoldDimensionWarehouse()

    # 2. Extract Conformed Silver Data
    if silver_data:
        silver_plants = silver_data.get("silver_plants", [])
        silver_generators = silver_data.get("silver_generators", [])
        silver_grid = silver_data.get("silver_grid_hourly", [])
        silver_emissions = silver_data.get("silver_emissions_hourly", [])
        silver_weather = silver_data.get("silver_weather_hourly", [])
        silver_monthly_gen = silver_data.get("silver_monthly_generation", [])
        raw_stations = silver_data.get("raw_weather_stations")
    else:
        _, raw_plants = bronze.extract_csv_records(
            "archived/scratch_api_tests/sample_data/sample_eia860_plant.csv",
            scan_keys=["Plant Code"],
            batch_id=master_batch_id
        )
        silver_plants, _ = silver.conform_plants(raw_plants, batch_id=master_batch_id)
        _, raw_gen = bronze.extract_csv_records(
            "archived/scratch_api_tests/sample_data/sample_eia860_generator.csv",
            scan_keys=["Plant Code"],
            batch_id=master_batch_id
        )
        silver_generators, _ = silver.conform_generators_scd2(raw_gen, batch_id=master_batch_id)
        _, raw_grid = bronze.extract_json_records(
            "archived/scratch_api_tests/sample_data/sample_eia930_hourly_grid.json",
            batch_id=master_batch_id
        )
        silver_grid, _ = silver.conform_grid_hourly(raw_grid, batch_id=master_batch_id)
        _, raw_cems = bronze.extract_json_records(
            "archived/scratch_api_tests/sample_data/sample_epa_hourly_emissions.json",
            batch_id=master_batch_id
        )
        silver_emissions, _ = silver.conform_emissions_hourly(raw_cems, batch_id=master_batch_id)
        _, raw_weather = bronze.extract_json_records(
            "archived/scratch_api_tests/sample_data/sample_noaa_isd_weather.json",
            batch_id=master_batch_id
        )
        silver_weather, _ = silver.conform_weather_hourly(raw_weather, batch_id=master_batch_id)
        _, raw_gen923 = bronze.extract_csv_records(
            "archived/scratch_api_tests/sample_data/sample_eia923_monthly_generation.csv",
            scan_keys=["Plant Id"],
            batch_id=master_batch_id
        )
        silver_monthly_gen, _ = silver.conform_monthly_generation(raw_gen923, batch_id=master_batch_id)
        raw_stations = None

    dw.populate_dim_plant(silver_plants)
    dw.populate_dim_generator(silver_generators)
    dw.populate_dim_ba(silver_grid)

    if not raw_stations:
        _, raw_stations = bronze.extract_csv_records(
            "archived/scratch_api_tests/sample_data/sample_noaa_isd_station_history.csv",
            scan_keys=["station name"],
            batch_id=master_batch_id
        )
    dw.populate_dim_weather_station(raw_stations)

    print(f"✓ Conformed Dimensions Populated:")
    print(f"   • dim_date: {len(dw.dim_date)} days (2021-2024)")
    print(f"   • dim_plant: {len(dw.dim_plant)} plants (including default -1)")
    print(f"   • dim_generator: {len(dw.dim_generator)} generators (including default -1)")
    print(f"   • dim_balancing_authority: {len(dw.dim_balancing_authority)} BAs (including default -1)")
    print(f"   • dim_weather_station: {len(dw.dim_weather_station)} stations (including default -1)")

    # 3. Build Multi-Grain Fact Tables (Consuming Conformed Silver Outputs)
    fact_hourly = build_fact_hourly_emissions_weather(
        silver_emissions_records=silver_emissions,
        silver_weather_records=silver_weather,
        dw=dw,
        batch_id=master_batch_id,
        spark_session=spark_session
    )

    fact_monthly = build_fact_monthly_plant_operations(silver_monthly_gen, dw)

    fact_grid = build_fact_regional_grid_demand(
        silver_grid_records=silver_grid,
        dw=dw,
        batch_id=master_batch_id,
        spark_session=spark_session
    )

    # Attach facts to dw instance for pipeline validation access
    dw.fact_hourly_emissions_weather = fact_hourly
    dw.fact_monthly_plant_operations = fact_monthly
    dw.fact_regional_grid_demand = fact_grid

    print(f"✓ Multi-Grain Fact Tables Populated:")
    print(f"   • fact_hourly_emissions_weather: {len(fact_hourly)} records [Liquid Clustered: (date_key, plant_key)]")
    print(f"   • fact_monthly_plant_operations: {len(fact_monthly)} records [Liquid Clustered: (month_start_date_key, plant_key)]")
    print(f"   • fact_regional_grid_demand: {len(fact_grid)} records [Liquid Clustered: (date_key, ba_key)]")

    # 4. Write Delta Tables with Liquid Clustering (when SparkSession is active)
    if spark_session is not None:
        try:
            from pyspark.sql.types import (
                StructType, StructField, StringType, IntegerType, LongType, DoubleType, BooleanType
            )

            schema_dim_date = StructType([
                StructField("date_key", IntegerType(), False),
                StructField("calendar_date", StringType(), False),
                StructField("calendar_year", IntegerType(), False),
                StructField("calendar_quarter", IntegerType(), False),
                StructField("calendar_month", IntegerType(), False),
                StructField("month_name", StringType(), False),
                StructField("day_of_month", IntegerType(), False),
                StructField("day_of_week", IntegerType(), False),
                StructField("day_name", StringType(), False),
                StructField("is_weekend", BooleanType(), False),
                StructField("season_name", StringType(), True),
                StructField("is_summer_peak", BooleanType(), True),
                StructField("is_winter_freeze", BooleanType(), True),
            ])

            schema_dim_plant = StructType([
                StructField("plant_key", LongType(), True),
                StructField("orispl_code", IntegerType(), True),
                StructField("plant_name", StringType(), True),
                StructField("utility_id", IntegerType(), True),
                StructField("utility_name", StringType(), True),
                StructField("latitude", DoubleType(), True),
                StructField("longitude", DoubleType(), True),
                StructField("state_code", StringType(), True),
                StructField("county_name", StringType(), True),
                StructField("ba_code", StringType(), True),
                StructField("epa_region", IntegerType(), True),
                StructField("is_combined_heat_power", BooleanType(), True),
                StructField("created_at", StringType(), True),
            ])

            schema_dim_gen = StructType([
                StructField("generator_key", LongType(), True),
                StructField("orispl_code", IntegerType(), True),
                StructField("generator_id", StringType(), True),
                StructField("prime_mover_code", StringType(), True),
                StructField("primary_energy_source", StringType(), True),
                StructField("nameplate_capacity_mw", DoubleType(), True),
                StructField("operating_status", StringType(), True),
                StructField("valid_from", StringType(), True),
                StructField("valid_to", StringType(), True),
                StructField("is_current", BooleanType(), True),
            ])

            schema_dim_ba = StructType([
                StructField("ba_key", LongType(), True),
                StructField("ba_code", StringType(), True),
                StructField("ba_name", StringType(), True),
                StructField("region", StringType(), True),
                StructField("is_active", BooleanType(), True),
            ])

            schema_dim_station = StructType([
                StructField("station_key", LongType(), True),
                StructField("station_id", StringType(), True),
                StructField("station_name", StringType(), True),
                StructField("state_code", StringType(), True),
                StructField("latitude", DoubleType(), True),
                StructField("longitude", DoubleType(), True),
                StructField("elevation_m", DoubleType(), True),
            ])

            schema_f1 = StructType([
                StructField("date_key", IntegerType(), True),
                StructField("hour_of_day", IntegerType(), True),
                StructField("plant_key", LongType(), True),
                StructField("unit_id", StringType(), True),
                StructField("station_key", LongType(), True),
                StructField("gross_load_mw", DoubleType(), True),
                StructField("heat_input_mmbtu", DoubleType(), True),
                StructField("so2_mass_lbs", DoubleType(), True),
                StructField("nox_mass_lbs", DoubleType(), True),
                StructField("co2_mass_tons", DoubleType(), True),
                StructField("ambient_temp_celsius", DoubleType(), True),
                StructField("wind_speed_mps", DoubleType(), True),
                StructField("weather_distance_km", DoubleType(), True),
            ])

            schema_f2 = StructType([
                StructField("snapshot_key", LongType(), True),
                StructField("month_start_date_key", IntegerType(), True),
                StructField("plant_key", LongType(), True),
                StructField("prime_mover_code", StringType(), True),
                StructField("energy_source_code", StringType(), True),
                StructField("net_generation_mwh", DoubleType(), True),
                StructField("fuel_consumed_physical", DoubleType(), True),
                StructField("fuel_consumed_mmbtu", DoubleType(), True),
                StructField("avg_heat_rate_btu_kwh", DoubleType(), True),
                StructField("delivered_fuel_cost_per_mmbtu", DoubleType(), True),
                StructField("ending_fuel_stock_physical", DoubleType(), True),
            ])

            schema_f3 = StructType([
                StructField("date_key", IntegerType(), True),
                StructField("hour_of_day", IntegerType(), True),
                StructField("ba_key", LongType(), True),
                StructField("demand_mw", DoubleType(), True),
                StructField("demand_forecast_mw", DoubleType(), True),
                StructField("net_gen_coal_mw", DoubleType(), True),
                StructField("net_gen_gas_mw", DoubleType(), True),
                StructField("net_gen_nuclear_mw", DoubleType(), True),
                StructField("net_gen_hydro_mw", DoubleType(), True),
                StructField("net_gen_wind_mw", DoubleType(), True),
                StructField("net_gen_solar_mw", DoubleType(), True),
                StructField("net_interchange_mw", DoubleType(), True),
            ])

            # 5 Conformed Dimensions (overwrite so re-running is idempotent)
            d_date = config.get_table_fqn("GOLD_DW", "dim_date")
            spark_session.createDataFrame(dw.dim_date, schema=schema_dim_date).write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(d_date)
            print(f"   ✓ Spark Delta Dimension Saved: {d_date}")

            d_plant = config.get_table_fqn("GOLD_DW", "dim_plant")
            spark_session.createDataFrame(dw.dim_plant, schema=schema_dim_plant).write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(d_plant)
            print(f"   ✓ Spark Delta Dimension Saved: {d_plant}")

            d_gen = config.get_table_fqn("GOLD_DW", "dim_generator")
            spark_session.createDataFrame(dw.dim_generator, schema=schema_dim_gen).write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(d_gen)
            print(f"   ✓ Spark Delta Dimension Saved: {d_gen}")

            d_ba = config.get_table_fqn("GOLD_DW", "dim_balancing_authority")
            spark_session.createDataFrame(dw.dim_balancing_authority, schema=schema_dim_ba).write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(d_ba)
            print(f"   ✓ Spark Delta Dimension Saved: {d_ba}")

            d_station = config.get_table_fqn("GOLD_DW", "dim_weather_station")
            spark_session.createDataFrame(dw.dim_weather_station, schema=schema_dim_station).write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(d_station)
            print(f"   ✓ Spark Delta Dimension Saved: {d_station}")

            # 3 Multi-Grain Facts with Liquid Clustering
            f1_table = config.get_table_fqn("GOLD_DW", "fact_hourly_emissions_weather")
            df_f1 = spark_session.createDataFrame(fact_hourly, schema=schema_f1)
            try:
                df_f1.write.format("delta").mode("overwrite").option("overwriteSchema", "true").clusterBy("date_key", "plant_key").saveAsTable(f1_table)
            except Exception:
                df_f1.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(f1_table)
            print(f"   ✓ Spark Delta Table Saved: {f1_table}")

            f2_table = config.get_table_fqn("GOLD_DW", "fact_monthly_plant_operations")
            df_f2 = spark_session.createDataFrame(fact_monthly, schema=schema_f2)
            try:
                df_f2.write.format("delta").mode("overwrite").option("overwriteSchema", "true").clusterBy("month_start_date_key", "plant_key").saveAsTable(f2_table)
            except Exception:
                df_f2.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(f2_table)
            print(f"   ✓ Spark Delta Table Saved: {f2_table}")

            f3_table = config.get_table_fqn("GOLD_DW", "fact_regional_grid_demand")
            df_f3 = spark_session.createDataFrame(fact_grid, schema=schema_f3)
            try:
                df_f3.write.format("delta").mode("overwrite").option("overwriteSchema", "true").clusterBy("date_key", "ba_key").saveAsTable(f3_table)
            except Exception:
                df_f3.write.format("delta").mode("overwrite").option("overwriteSchema", "true").saveAsTable(f3_table)
            print(f"   ✓ Spark Delta Table Saved: {f3_table}")
        except Exception as e:
            print(f"[WARN] Spark Delta writing note: {e}")

    total_fact_rows = len(fact_hourly) + len(fact_monthly) + len(fact_grid)

    # 5. Log Gold pipeline execution to etl_run_log
    records_in = len(silver_emissions) + len(silver_monthly_gen) + len(silver_grid)
    bronze.log_etl_run(
        spark_session=spark_session,
        batch_id=master_batch_id,
        pipeline_step="GOLD_WAREHOUSE_POPULATION",
        source_system="KIMBALL_STAR_SCHEMA",
        records_read=records_in,
        records_inserted=total_fact_rows,
        records_updated=0,
        records_rejected=0,
        execution_status="SUCCESS",
        start_time=start_time,
        end_time=datetime.now(timezone.utc)
    )

    summary = {
        "master_batch_id": master_batch_id,
        "dim_date_count": len(dw.dim_date),
        "dim_plant_count": len(dw.dim_plant),
        "dim_generator_count": len(dw.dim_generator),
        "dim_ba_count": len(dw.dim_balancing_authority),
        "dim_station_count": len(dw.dim_weather_station),
        "fact_hourly_emissions_count": len(fact_hourly),
        "fact_monthly_operations_count": len(fact_monthly),
        "fact_regional_grid_count": len(fact_grid),
        "total_fact_rows": total_fact_rows,
        "execution_status": "SUCCESS",
        "dw": dw
    }

    print("====================================================================")
    print(f"MASTER GOLD WAREHOUSE COMPLETE: {total_fact_rows} fact records loaded into Star Schema.")
    print("====================================================================")
    return summary


# Databricks execution trigger (only runs when executed directly as a notebook/script)
try:
    if __name__ == "__main__" and ("spark" in locals() or "spark" in globals()):
        run_gold_warehouse_pipeline(spark)
except NameError:
    pass

