"""
Tier 1 Local Unit Tests: Bronze Ingestion Logic & Shifting Header Discovery
Strict Isolation Guard: Does NOT instantiate SparkSession or require cloud credentials.
"""

import gzip
import io
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import importlib
import openpyxl

# Add project root and 03_ETL to sys.path for local discovery
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "03_ETL"))

bronze = importlib.import_module("01_bronze_ingestion")


class TestBatchIdGeneration(unittest.TestCase):
    """Verifies batch ID generation formatting, timestamping, and uniqueness."""

    def test_batch_id_format(self):
        batch_id = bronze.generate_batch_id("TEST_BATCH")
        self.assertTrue(batch_id.startswith("TEST_BATCH_"))
        parts = batch_id.split("_")
        # Structure: TEST, BATCH, YYYYMMDD, HHMMSS, rand_hex
        self.assertGreaterEqual(len(parts), 4)

    def test_batch_id_uniqueness(self):
        id_1 = bronze.generate_batch_id()
        id_2 = bronze.generate_batch_id()
        self.assertNotEqual(id_1, id_2)


class TestColumnNameSanitization(unittest.TestCase):
    """Verifies that raw column names are converted to safe, clean Delta Lake identifiers."""

    def test_basic_spaces_and_case(self):
        self.assertEqual(bronze.clean_column_name("Plant Code"), "plant_code")
        self.assertEqual(bronze.clean_column_name("Utility ID"), "utility_id")

    def test_newlines_and_special_characters(self):
        # Simulates EIA-923 raw newline column
        self.assertEqual(
            bronze.clean_column_name("Combined Heat And\nPower Plant"),
            "combined_heat_and_power_plant"
        )
        self.assertEqual(
            bronze.clean_column_name("Netgen\r\nJanuary"),
            "netgen_january"
        )
        self.assertEqual(
            bronze.clean_column_name("SO2 Mass (lbs)"),
            "so2_mass_lbs"
        )

    def test_empty_and_null_names(self):
        self.assertEqual(bronze.clean_column_name(""), "unnamed_column")
        self.assertEqual(bronze.clean_column_name(None), "unnamed_column")


class TestDynamicHeaderDiscovery(unittest.TestCase):
    """Verifies dynamic scanning for shifting header rows."""

    def test_header_at_row_zero(self):
        csv_data = [
            ["Plant Code", "Plant Name", "State"],
            ["3", "Barry", "AL"],
            ["10", "Gorgas", "AL"]
        ]
        row_idx, headers = bronze.find_header_row_csv(csv_data, scan_keys=["Plant Code"])
        self.assertEqual(row_idx, 0)
        self.assertEqual(headers, ["plant_code", "plant_name", "state"])

    def test_header_at_row_two_eia860_pattern(self):
        # Simulates EIA-860 with title on Row 1 (index 0), headers on Row 2 (index 1)
        csv_data = [
            ["Form EIA-860 2023 Annual Generator Report", "", ""],
            ["Utility ID", "Plant Code", "Generator ID"],
            ["195", "3", "1"]
        ]
        row_idx, headers = bronze.find_header_row_csv(csv_data, scan_keys=["Plant Code"])
        self.assertEqual(row_idx, 1)
        self.assertIn("plant_code", headers)
        self.assertIn("utility_id", headers)

    def test_header_at_row_six_eia923_pattern(self):
        # Simulates EIA-923 with metadata rows 1-5 (indices 0-4), header on row 6 (index 5)
        csv_data = [
            ["EIA-923 Monthly Generation and Fuel Report", "", "", ""],
            ["Year: 2023", "", "", ""],
            ["Confidentiality: Public", "", "", ""],
            ["", "", "", ""],
            ["Categorical Group Header", "", "", ""],
            ["Plant Id", "Combined Heat And Power Plant", "Nuclear Unit Id", "Netgen January"],
            ["3", "N", ".", "125430.2"]
        ]
        row_idx, headers = bronze.find_header_row_csv(csv_data, scan_keys=["Plant Id"])
        self.assertEqual(row_idx, 5)
        self.assertEqual(headers[0], "plant_id")
        self.assertIn("netgen_january", headers)


class TestExtractionWithLineageMetadata(unittest.TestCase):
    """Verifies file record extraction and metadata tagging."""

    def test_extract_csv_sample(self):
        sample_path = PROJECT_ROOT / "archived" / "scratch_api_tests" / "sample_data" / "sample_eia860_generator.csv"
        headers, records = bronze.extract_csv_records(str(sample_path), scan_keys=["Plant Code"])
        self.assertGreater(len(records), 0)
        self.assertIn("_batch_id", headers)
        self.assertIn("_source_file", headers)
        self.assertIn("_ingested_at", headers)

        # Inspect first record
        first_row = records[0]
        self.assertIn("_batch_id", first_row)
        self.assertEqual(first_row["_source_file"], "sample_eia860_generator.csv")
        self.assertIn("plant_code", first_row)

    def test_extract_json_sample(self):
        sample_path = PROJECT_ROOT / "archived" / "scratch_api_tests" / "sample_data" / "sample_eia930_hourly_grid.json"
        headers, records = bronze.extract_json_records(str(sample_path))
        self.assertGreater(len(records), 0)
        self.assertIn("_batch_id", headers)
        self.assertIn("_source_file", headers)
        self.assertIn("_ingested_at", headers)
        self.assertIn("ba_code", headers)
        self.assertEqual(records[0]["ba_code"], "SOCO")


class TestMasterIngestionSuiteOffline(unittest.TestCase):
    """Verifies that the 9-source suite runs with explicit offline fixtures and records audit logs."""

    def test_run_all_extractors_offline(self):
        bronze.RUN_LOG_HISTORY.clear()
        sample_dir = PROJECT_ROOT / "archived" / "scratch_api_tests" / "sample_data"
        custom_sources = {
            "eia860_gen": str(sample_dir / "sample_eia860_generator.csv"),
            "eia860_plant": str(sample_dir / "sample_eia860_plant.csv"),
            "eia860_assoc": str(sample_dir / "sample_eia860_enviro_assoc.csv"),
            "eia923_gen": str(sample_dir / "sample_eia923_monthly_generation.csv"),
            "epa_cems": str(sample_dir / "sample_epa_hourly_emissions.json"),
            "epa_xwalk": str(sample_dir / "sample_epa_eia_crosswalk.csv"),
            "noaa_weather": str(sample_dir / "sample_noaa_isd_weather.json"),
            "noaa_station": str(sample_dir / "sample_noaa_isd_station_history.csv"),
            "eia930_grid": str(sample_dir / "sample_eia930_hourly_grid.json"),
        }
        summary = bronze.run_bronze_ingestion_suite(spark_session=None, custom_sources=custom_sources)

        self.assertEqual(summary["total_sources_attempted"], 9)
        self.assertEqual(summary["total_sources_successful"], 9)
        self.assertGreater(summary["total_records_ingested"], 0)
        self.assertIn("raw_data", summary)

        # Verify audit history
        self.assertEqual(len(bronze.RUN_LOG_HISTORY), 9)
        for log in bronze.RUN_LOG_HISTORY:
            self.assertEqual(log["execution_status"], "SUCCESS")
            self.assertGreater(log["records_inserted"], 0)


class TestLiveSourceParsersAndFetching(unittest.TestCase):
    """Verifies Excel shifting-header parsing, NOAA ISD fixed-width parsing, EIA-930 aliases, and live fetch routing."""

    def setUp(self):
        bronze.WATERMARK_STORE.clear()
        bronze.RUN_LOG_HISTORY.clear()

    def tearDown(self):
        bronze.WATERMARK_STORE.clear()
        bronze.RUN_LOG_HISTORY.clear()

    def test_extract_excel_shifting_header_row_six(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Page 1 Generation and Fuel Data"
        for _ in range(5):
            ws.append(["Metadata", "", ""])
        ws.append(["Plant Id", "Plant Name", "Netgen\nJanuary"])
        ws.append([3, "Barry", "125430.2"])
        buf = io.BytesIO()
        wb.save(buf)

        headers, records = bronze.extract_excel_records(
            buf.getvalue(),
            sheet_name="Page 1 Generation and Fuel Data",
            scan_keys=["Plant Id"],
            source_file_name="f923_test.xlsx",
        )
        self.assertIn("plant_id", headers)
        self.assertIn("netgen_january", headers)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["plant_id"], "3")
        self.assertEqual(records[0]["_source_file"], "f923_test.xlsx")

    def test_extract_noaa_isd_gz_fixed_width_and_sentinels(self):
        # Construct 2 minimal 95-char NOAA ISD lines: one valid, one missing (+9999 / 9999)
        line_valid = (" " * 15) + "20230101" + "1200" + (" " * 38) + "0035" + (" " * 18) + "+0185" + "1"
        line_miss = (" " * 15) + "20230101" + "1300" + (" " * 38) + "9999" + (" " * 18) + "+9999" + "1"
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            gz.write((line_valid + "\n" + line_miss + "\n").encode("ascii"))

        _, recs = bronze.extract_noaa_isd_gz_records(buf.getvalue(), station_id="KMOB")
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["timestamp_utc"], "2023-01-01T12:00:00+00:00")
        self.assertEqual(recs[0]["wind_speed_mps"], "3.5")
        self.assertEqual(recs[0]["air_temperature_c"], "18.5")
        self.assertEqual(recs[1]["wind_speed_mps"], "-9999")
        self.assertEqual(recs[1]["air_temperature_c"], "-9999")

    def test_eia930_live_csv_aliases(self):
        csv_bytes = (
            b'"Balancing Authority","UTC Time at End of Hour","Demand (MW)","Demand Forecast (MW)","Total Interchange (MW)","Net Generation (MW) from Coal","Region"\n'
            b'AECI,01/01/2023 7:00:00 AM,2495,2467,203,1654,MIDW\n'
        )
        with patch.object(bronze, "fetch_url_bytes", return_value=csv_bytes) as mock_fetch:
            res = bronze.ingest_eia930_hourly_grid(
                spark_session=None,
                source_path=None,
                years=[2023],
                return_records=True,
            )
            self.assertEqual(mock_fetch.call_count, 2)
        self.assertEqual(res["execution_status"], "SUCCESS")
        row = res["records"][0]
        self.assertEqual(row["ba_code"], "AECI")
        self.assertEqual(row["timestamp_utc"], "2023-01-01T07:00:00Z")
        self.assertEqual(row["gen_coal_mw"], "1654")
        self.assertEqual(row["interconnect"], "MIDW")
        wm = bronze.get_watermark("EIA_930_GRID")
        self.assertIsNotNone(wm)
        self.assertEqual(wm["last_year_ingested"], 2023)
        self.assertEqual(wm["last_window_end"], "2023-01-01")

    def test_resolve_ingestion_window_initial_incremental_override_and_skip(self):
        # 1. Initial backfill when no watermark exists
        start, end, skip = bronze.resolve_ingestion_window(
            "epa_campd_emissions",
            step_days=30,
            initial_start="2023-01-01",
            initial_end="2023-01-31",
            today_date=date(2024, 6, 1),
        )
        self.assertEqual((start, end, skip), ("2023-01-01", "2023-01-31", False))

        # 2. Persist watermark -> next window advances to last_window_end + 1 day for 30 days inclusive
        bronze.update_watermark("epa_campd_emissions", start, end, None, 1000, "B1")
        start2, end2, skip2 = bronze.resolve_ingestion_window(
            "epa_campd_emissions",
            step_days=30,
            today_date=date(2024, 6, 1),
        )
        self.assertEqual((start2, end2, skip2), ("2023-02-01", "2023-03-02", False))

        # 3. Caught up to today -> skips cleanly without duplicating
        bronze.update_watermark("epa_campd_emissions", "2024-05-15", "2024-06-01", None, 500, "B2")
        _, _, skip3 = bronze.resolve_ingestion_window(
            "epa_campd_emissions",
            step_days=30,
            today_date=date(2024, 6, 1),
        )
        self.assertTrue(skip3)

        # 4. Explicit override bypasses watermark
        start4, end4, skip4 = bronze.resolve_ingestion_window(
            "epa_campd_emissions",
            window_start="2023-07-01",
            window_end="2023-07-10",
            today_date=date(2024, 6, 1),
        )
        self.assertEqual((start4, end4, skip4), ("2023-07-01", "2023-07-10", False))

    def test_iter_date_chunks_7day_splits(self):
        chunks = list(bronze.iter_date_chunks("2023-01-01", "2023-01-16", chunk_days=7))
        self.assertEqual(
            chunks,
            [
                ("2023-01-01", "2023-01-07"),
                ("2023-01-08", "2023-01-14"),
                ("2023-01-15", "2023-01-16"),
            ],
        )

    def test_resolve_target_years_initial_and_incremental(self):
        self.assertEqual(bronze.resolve_target_years("eia860_plants", max_year=2025), [2023, 2024])
        bronze.update_watermark("eia860_plants", None, None, 2024, 20000, "B1")
        self.assertEqual(bronze.resolve_target_years("eia860_plants", max_year=2025), [2025])
        self.assertEqual(bronze.resolve_target_years("eia860_plants", max_year=2024), [])
        self.assertEqual(bronze.resolve_target_years("eia860_plants", years=[2022, 2023]), [2022, 2023])

    def test_resolve_noaa_stations_from_history(self):
        mock_rows = [
            {"usaf": "722190", "wban": "13874", "icao": "KATL", "state": "GA", "end": "20241231"},
            {"usaf": "999999", "wban": "99999", "icao": "KATL", "state": "GA", "end": "20250101"},
            {"usaf": "725300", "wban": "94846", "icao": "KORD", "state": "IL", "end": "20241231"},
        ]
        resolved = bronze._resolve_noaa_stations_from_history(["KATL", "KORD"], mock_rows)
        self.assertEqual(
            resolved,
            [
                ("722190", "13874", "KATL", "GA"),
                ("725300", "94846", "KORD", "IL"),
            ],
        )

    def test_fetch_first_available_url_skips_html_soft_404(self):
        with patch.object(bronze, "fetch_url_bytes", side_effect=[b"<!DOCTYPE html><html>404</html>", b"PK\x03\x04validzip"]):
            data = bronze._fetch_first_available_url(
                ["https://example.com/old.zip", "https://example.com/new.zip"],
                save_filename="test.zip",
                year=2025,
                require_zip=True,
            )
        self.assertEqual(data, b"PK\x03\x04validzip")

        with patch.object(bronze, "fetch_url_bytes", return_value=b"<html>Not Found</html>"):
            none_data = bronze._fetch_first_available_url(
                ["https://example.com/missing.zip"],
                save_filename="missing.zip",
                year=2026,
                require_zip=True,
            )
        self.assertIsNone(none_data)


if __name__ == "__main__":
    unittest.main()
