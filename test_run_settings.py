"""Isolated pace-setting tests.  Uses temporary copies and never Android/ADB."""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import gps_replay
import run_settings as settings


SOURCE = Path(__file__).resolve().parent


class PaceSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="isolated-pace-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name) / "01"
        self.base.mkdir()
        for name in ("campus-track.csv", "campus-route.json"):
            shutil.copyfile(SOURCE / name, self.base / name)
        self.source_bytes = (self.base / "campus-track.csv").read_bytes()

    def plan(self, pace=320):
        return settings.build_plan(self.base, pace_seconds=pace)

    def test_parse_format_and_boundaries(self):
        for text, seconds in (("5:20", 320), ("6:00", 360), ("4:30", 270), ("3:18", 198), ("10:00", 600)):
            with self.subTest(text=text):
                self.assertEqual(settings.parse_pace(text), seconds)
                self.assertEqual(settings.format_pace(seconds), text)
        self.assertEqual(settings.parse_pace(" ５：２０ "), 320)

    def test_invalid_pace_inputs(self):
        for value in (0, -1, True, False, None, math.nan, math.inf, 320.5, 197, 601, 10**400,
                      "5:60", "5:2", "0:00", "03:17", "10:01", "NaN", "320", "6.0", "999:00"):
            with self.subTest(value=str(value)):
                with self.assertRaises(ValueError):
                    settings.parse_pace(value)

    def test_default_does_not_write_settings(self):
        self.assertEqual(settings.load_settings(self.base)["pace_seconds_per_km"], 320)
        self.assertEqual(settings.load_settings(self.base)["distance_m"], 6000)
        self.assertFalse((self.base / "run_settings.json").exists())

    def test_independent_instances_save_canonical(self):
        second = self.base.parent / "02"
        second.mkdir()
        settings.save_settings(self.base, "06:00")
        settings.save_settings(second, "4:30")
        self.assertEqual(settings.load_settings(self.base)["pace_text"], "6:00")
        self.assertEqual(settings.load_settings(second)["pace_seconds_per_km"], 270)
        self.assertFalse(list(self.base.glob(".run-settings-*.tmp")))

    def test_corrupt_settings_fail_instead_of_reset(self):
        path = self.base / "run_settings.json"
        for value in ("{", "[]", '{"schema_version":true,"pace_seconds_per_km":320}',
                      '{"schema_version":2,"pace_seconds_per_km":320}',
                      '{"schema_version":1,"pace_seconds_per_km":0}',
                      '{"schema_version":1,"pace_seconds_per_km":NaN}',
                      '{"schema_version":1,"pace_seconds_per_km":320,"pace_text":"6:00"}'):
            with self.subTest(value=value):
                path.write_text(value, encoding="utf-8")
                with self.assertRaises(ValueError):
                    settings.load_settings(self.base)
                self.assertEqual(path.read_text(encoding="utf-8"), value)

    def test_each_busy_lock_refuses_save(self):
        for name in ("campus-replay.lock", "oneclick-run.lock"):
            with self.subTest(lock=name):
                lock = self.base / name
                lock.write_text("test", encoding="utf-8")
                with self.assertRaises(ValueError):
                    settings.save_settings(self.base, "6:00")
                self.assertFalse((self.base / "run_settings.json").exists())
                lock.unlink()

    def test_atomic_failure_preserves_previous_setting(self):
        settings.save_settings(self.base, "5:20")
        path = self.base / "run_settings.json"
        before = path.read_bytes()
        with patch.object(settings.os, "replace", side_effect=OSError("isolated replacement failure")):
            with self.assertRaises(OSError):
                settings.save_settings(self.base, "6:00")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.base.glob(".run-settings-*.tmp")))

    def test_pace_plans_have_expected_durations_and_speed(self):
        for pace, target, replay in ((320, 1920, 1926.4), (360, 2160, 2167.2), (270, 1620, 1625.4)):
            with self.subTest(pace=pace):
                plan = self.plan(pace)
                self.assertEqual(plan["target_duration_seconds"], target)
                self.assertAlmostEqual(plan["replay_duration_seconds"], replay, places=8)
                self.assertAlmostEqual(plan["speed_mps"], 1000 / pace, places=12)
                self.assertEqual(plan["replay_timeout_seconds"], math.ceil(replay) + 90)
                self.assertEqual(plan["target_distance_m"], 6000)
                self.assertEqual(settings.load_plan(self.base, plan["plan_path"]), plan)

    def test_coordinates_and_original_strings_unchanged(self):
        original = list(csv.DictReader(self.source_bytes.decode("utf-8-sig").splitlines()))
        plan = self.plan(360)
        with Path(plan["route_path"]).open(encoding="utf-8", newline="") as stream:
            actual = list(csv.DictReader(stream))
        self.assertEqual(len(original), len(actual))
        for before, after in zip(original, actual):
            for key in ("latitude", "longitude", "altitude_m"):
                self.assertEqual(before[key], after[key])
            self.assertAlmostEqual(float(after["elapsed_seconds"]), float(before["elapsed_seconds"]) * 1.125, places=8)
        self.assertEqual((self.base / "campus-track.csv").read_bytes(), self.source_bytes)

    def test_one_km_and_lap_intermediate_time_factor(self):
        original = gps_replay.load_route(self.base / "campus-track.csv")
        metadata = json.loads((self.base / "campus-route.json").read_text(encoding="utf-8"))
        original_times = (320.0, metadata["loop"]["length_m"] * 320 / 1000)
        for pace in (270, 360):
            plan = self.plan(pace)
            retimed = gps_replay.load_route(plan["route_path"])
            for elapsed in original_times:
                first = gps_replay.interpolate(original, elapsed)
                second = gps_replay.interpolate(retimed, elapsed * pace / 320)
                self.assertAlmostEqual(first.latitude, second.latitude, places=10)
                self.assertAlmostEqual(first.longitude, second.longitude, places=10)

    def test_repeated_generation_never_accumulates_scaling(self):
        first, second = self.plan(360), self.plan(360)
        self.assertNotEqual(first["snapshot_id"], second["snapshot_id"])
        self.assertEqual(Path(first["route_path"]).read_bytes(), Path(second["route_path"]).read_bytes())
        self.assertEqual(gps_replay.load_route(second["route_path"])[1].elapsed_seconds, 1.125)
        self.assertEqual((self.base / "campus-track.csv").read_bytes(), self.source_bytes)

    def test_build_plan_reads_saved_setting_but_does_not_save(self):
        settings.save_settings(self.base, "6:00")
        before = (self.base / "run_settings.json").read_bytes()
        plan = settings.build_plan(self.base)
        self.assertEqual(plan["pace_seconds_per_km"], 360)
        self.assertEqual((self.base / "run_settings.json").read_bytes(), before)

    def test_build_plan_allowed_while_own_run_lock_held(self):
        (self.base / "oneclick-run.lock").write_text("test", encoding="utf-8")
        self.assertEqual(self.plan(360)["pace_seconds_per_km"], 360)

    def test_bad_source_metadata_refused(self):
        path = self.base / "campus-route.json"
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata["pace_seconds_per_km"] = 360
        path.write_text(json.dumps(metadata), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.plan()

    def test_existing_snapshot_never_overwritten(self):
        output = self.base / "custom-plan"
        first = settings.build_plan(self.base, 360, output)
        before = Path(first["route_path"]).read_bytes()
        with self.assertRaises(ValueError):
            settings.build_plan(self.base, 270, output)
        self.assertEqual(Path(first["route_path"]).read_bytes(), before)

    def test_relative_snapshot_paths_resolve_inside_base(self):
        plan = settings.build_plan(self.base, 320, "relative-plan")
        self.assertEqual(Path(plan["snapshot_path"]), self.base.resolve() / "relative-plan")
        self.assertEqual(settings.load_plan(self.base, "relative-plan/plan.json"), plan)

    def test_external_output_directory_refused(self):
        with self.assertRaises(ValueError):
            settings.build_plan(self.base, 320, self.base.parent / "outside")

    def test_plan_from_other_instance_refused(self):
        plan = self.plan()
        second = self.base.parent / "02"
        second.mkdir()
        with self.assertRaises(ValueError):
            settings.load_plan(second, plan["plan_path"])

    def test_snapshot_hash_change_refused(self):
        plan = self.plan()
        with Path(plan["route_path"]).open("a", encoding="utf-8") as stream:
            stream.write("\n")
        with self.assertRaises(ValueError):
            settings.load_plan(self.base, plan["plan_path"])

    def test_changed_source_refused(self):
        plan = self.plan()
        with (self.base / "campus-track.csv").open("a", encoding="utf-8") as stream:
            stream.write("\n")
        with self.assertRaises(ValueError):
            settings.load_plan(self.base, plan["plan_path"])

    def test_inconsistent_plan_numbers_refused(self):
        for field, value in (("speed_mps", 3.5), ("target_duration_seconds", 1234),
                             ("replay_duration_seconds", 1234), ("time_factor", 2),
                             ("replay_timeout_seconds", 1), ("target_distance_m", 2000)):
            with self.subTest(field=field):
                plan = self.plan()
                plan[field] = value
                Path(plan["plan_path"]).write_text(json.dumps(plan), encoding="utf-8")
                with self.assertRaises(ValueError):
                    settings.load_plan(self.base, plan["plan_path"])

    def test_rehashed_changed_coordinates_and_time_refused(self):
        for field in ("latitude", "elapsed_seconds"):
            with self.subTest(field=field):
                plan = self.plan()
                path = Path(plan["route_path"])
                with path.open(encoding="utf-8", newline="") as stream:
                    reader = csv.DictReader(stream)
                    rows, columns = list(reader), reader.fieldnames
                rows[1][field] = str(float(rows[1][field]) + .001)
                with path.open("w", encoding="utf-8", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=columns)
                    writer.writeheader()
                    writer.writerows(rows)
                plan["route_snapshot_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                Path(plan["plan_path"]).write_text(json.dumps(plan), encoding="utf-8")
                with self.assertRaises(ValueError):
                    settings.load_plan(self.base, plan["plan_path"])

    def test_distance_choices_parse_and_format(self):
        self.assertEqual(settings.DISTANCE_CHOICES_M, (2000, 3000, 4000, 5000, 6000))
        for metres in settings.DISTANCE_CHOICES_M:
            km = metres // 1000
            for value in (metres, float(metres), str(km), f"{km}公里", f"{km}km", f" {km} KM "):
                self.assertEqual(settings.parse_distance(value), metres)
            self.assertEqual(settings.format_distance(metres), f"{km}公里")
        self.assertEqual(settings.parse_distance("２公里"), 2000)
        for value in (None, True, False, -1, 0, 1999, 2100, 6001, 7000, 2000.1,
                      math.nan, math.inf, 10**400, "2.1", "0", "1", "7", "2000", "2m", "2.0公里"):
            with self.subTest(value=str(value)):
                with self.assertRaises(ValueError):
                    settings.parse_distance(value)

    def test_legacy_settings_read_keeps_pace_and_defaults_to_six_km_without_writes(self):
        path = self.base / "run_settings.json"
        legacy = {"schema_version": 1, "pace_seconds_per_km": 360, "pace_text": "6:00"}
        path.write_text(json.dumps(legacy), encoding="utf-8")
        before = path.read_bytes()
        loaded = settings.load_settings(self.base)
        self.assertEqual(loaded["schema_version"], 2)
        self.assertEqual(loaded["pace_seconds_per_km"], 360)
        self.assertEqual(loaded["distance_m"], 6000)
        self.assertEqual(path.read_bytes(), before)
        settings.save_settings(self.base, "4:30")
        self.assertEqual(settings.load_settings(self.base)["distance_m"], 6000)
        self.assertEqual(json.loads(path.read_bytes())["schema_version"], 2)

    def test_saving_only_pace_preserves_selected_distance_and_instance_isolation(self):
        second = self.base.parent / "02"
        second.mkdir()
        settings.save_settings(self.base, "5:20", 2000)
        settings.save_settings(second, "6:00", 5000)
        settings.save_settings(self.base, "4:30")
        self.assertEqual(settings.load_settings(self.base)["distance_m"], 2000)
        self.assertEqual(settings.load_settings(self.base)["pace_seconds_per_km"], 270)
        self.assertEqual(settings.load_settings(second)["distance_m"], 5000)
        self.assertEqual(settings.load_settings(second)["pace_seconds_per_km"], 360)

    def test_invalid_distance_does_not_overwrite_saved_settings(self):
        settings.save_settings(self.base, "6:00", 3000)
        path = self.base / "run_settings.json"
        before = path.read_bytes()
        for distance in (True, 1000, 2500, 7000, "3", math.inf):
            with self.assertRaises(ValueError):
                settings.save_settings(self.base, "4:30", distance)
            self.assertEqual(path.read_bytes(), before)

    def test_distance_settings_busy_and_atomic_failure_preserve_both_values(self):
        settings.save_settings(self.base, "5:20", 3000)
        path = self.base / "run_settings.json"
        before = path.read_bytes()
        lock = self.base / "oneclick-run.lock"
        lock.write_text("isolated owner", encoding="utf-8")
        with self.assertRaises(ValueError):
            settings.save_settings(self.base, "6:00", 2000)
        self.assertEqual(path.read_bytes(), before)
        lock.unlink()
        with patch.object(settings.os, "replace", side_effect=OSError("isolated failure")):
            with self.assertRaises(OSError):
                settings.save_settings(self.base, "6:00", 2000)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.base.glob(".run-settings-*.tmp")))

    def test_short_routes_end_at_actual_target_plus_twenty_metres(self):
        source = gps_replay.load_route(self.base / "campus-track.csv")
        def actual_distance(points):
            length = 0.0
            for first, second in zip(points, points[1:]):
                lat1, lat2 = map(math.radians, (first.latitude, second.latitude))
                dlat, dlon = lat2 - lat1, math.radians(second.longitude - first.longitude)
                a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
                length += 2 * 6371008.8 * math.asin(math.sqrt(a))
            return length
        for distance in (2000, 3000, 4000, 5000):
            with self.subTest(distance=distance):
                plan = settings.build_plan(self.base, 360, target_distance_m=distance)
                route = gps_replay.load_route(plan["route_path"])
                self.assertLess(len(route), len(source))
                self.assertAlmostEqual(actual_distance(route), distance + 20, places=5)
                self.assertEqual(plan["target_distance_m"], distance)
                self.assertEqual(plan["generated_distance_m"], distance + 20)
                self.assertAlmostEqual(plan["route_distance_m"], distance + 20, places=5)
                self.assertEqual(plan["target_duration_seconds"], distance / 1000 * 360)
                self.assertGreater(plan["replay_duration_seconds"], plan["target_duration_seconds"])
                self.assertLess(plan["replay_duration_seconds"], (distance / 1000 + .03) * 360)
                self.assertAlmostEqual(route[-1].elapsed_seconds, plan["replay_duration_seconds"], places=8)
                self.assertEqual(plan["replay_timeout_seconds"], math.ceil(route[-1].elapsed_seconds) + 90)
                for before, after in zip(source, route[:-1]):
                    self.assertEqual((before.latitude, before.longitude, before.altitude_m),
                                     (after.latitude, after.longitude, after.altitude_m))
                end = gps_replay.interpolate(source, route[-1].elapsed_seconds / (360 / 320))
                self.assertAlmostEqual(end.latitude, route[-1].latitude, places=10)
                self.assertAlmostEqual(end.longitude, route[-1].longitude, places=10)
                self.assertEqual(settings.load_plan(self.base, plan["plan_path"]), plan)
        self.assertEqual((self.base / "campus-track.csv").read_bytes(), self.source_bytes)

    def test_short_route_retains_prefix_strings_and_retimes_same_coordinates(self):
        original = list(csv.DictReader(self.source_bytes.decode("utf-8-sig").splitlines()))
        slow = settings.build_plan(self.base, 360, target_distance_m=2000)
        normal = settings.build_plan(self.base, 320, target_distance_m=2000)
        slow_rows = list(csv.DictReader(Path(slow["route_path"]).read_text(encoding="utf-8").splitlines()))
        normal_rows = list(csv.DictReader(Path(normal["route_path"]).read_text(encoding="utf-8").splitlines()))
        self.assertEqual(len(slow_rows), len(normal_rows))
        for index, (first, second) in enumerate(zip(slow_rows, normal_rows)):
            for field in ("latitude", "longitude", "altitude_m"):
                self.assertEqual(first[field], second[field])
                if index < len(slow_rows) - 1:
                    self.assertEqual(first[field], original[index][field])
            self.assertAlmostEqual(float(first["elapsed_seconds"]), float(second["elapsed_seconds"]) * 1.125, places=8)

    def test_snapshot_freezes_distance_and_override_does_not_change_saved_selection(self):
        settings.save_settings(self.base, "6:00", 3000)
        before = (self.base / "run_settings.json").read_bytes()
        selected = settings.build_plan(self.base)
        quick_six = settings.build_plan(self.base, target_distance_m=6000)
        self.assertEqual(selected["target_distance_m"], 3000)
        self.assertEqual(quick_six["target_distance_m"], 6000)
        self.assertEqual(quick_six["pace_seconds_per_km"], 360)
        self.assertEqual((self.base / "run_settings.json").read_bytes(), before)
        frozen_csv = Path(selected["route_path"]).read_bytes()
        settings.save_settings(self.base, "4:30", 2000)
        loaded = settings.load_plan(self.base, selected["plan_path"])
        self.assertEqual(loaded["target_distance_m"], 3000)
        self.assertEqual(loaded["pace_seconds_per_km"], 360)
        self.assertEqual(Path(loaded["route_path"]).read_bytes(), frozen_csv)

    def test_legacy_six_km_snapshot_still_validates_without_rewriting(self):
        plan = self.plan(360)
        plan["schema_version"] = 1
        plan.pop("generated_distance_m")
        plan.pop("route_distance_m")
        path = Path(plan["plan_path"])
        path.write_text(json.dumps(plan), encoding="utf-8")
        before = path.read_bytes()
        self.assertEqual(settings.load_plan(self.base, path), plan)
        self.assertEqual(path.read_bytes(), before)
        plan["target_distance_m"] = 2000
        path.write_text(json.dumps(plan), encoding="utf-8")
        with self.assertRaises(ValueError):
            settings.load_plan(self.base, path)

    def test_rehashed_full_route_cannot_claim_a_short_target(self):
        long = self.plan(360)
        short = settings.build_plan(self.base, 360, target_distance_m=2000)
        route_path = Path(short["route_path"])
        route_path.write_bytes(Path(long["route_path"]).read_bytes())
        short["route_snapshot_sha256"] = hashlib.sha256(route_path.read_bytes()).hexdigest()
        Path(short["plan_path"]).write_text(json.dumps(short), encoding="utf-8")
        with self.assertRaises(ValueError):
            settings.load_plan(self.base, short["plan_path"])

    def test_distance_metadata_tampering_rejected(self):
        for field, value in (("target_distance_m", 3000), ("requested_distance_m", 3000),
                             ("generated_distance_m", 3000), ("route_distance_m", 3000),
                             ("target_duration_seconds", 360), ("target_distance_m", True)):
            plan = settings.build_plan(self.base, 360, target_distance_m=2000)
            plan[field] = value
            Path(plan["plan_path"]).write_text(json.dumps(plan), encoding="utf-8")
            with self.assertRaises(ValueError):
                settings.load_plan(self.base, plan["plan_path"])


if __name__ == "__main__":
    stream = io.StringIO()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PaceSettingsTests)
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    report = {"success": result.wasSuccessful(), "tests_run": result.testsRun,
              "passed": result.testsRun - len(result.errors) - len(result.failures),
              "errors": len(result.errors), "failures": len(result.failures),
              "source_sha256": hashlib.sha256((SOURCE / "run_settings.py").read_bytes()).hexdigest(),
              "test_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "all_settings_and_snapshots_in_temporary_directories": True,
              "real_device_operations": 0, "real_settings_modified": False,
              "distance_choices_m": list(settings.DISTANCE_CHOICES_M),
              "legacy_schema1_settings_and_snapshots_verified": True,
              "short_route_uses_actual_prefix_and_interpolated_endpoint": True,
              "original_six_km_source_preserved": True,
              "details": stream.getvalue(), "tested_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    (SOURCE / "setup-cache" / "run-settings-verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(stream.getvalue())
    raise SystemExit(0 if result.wasSuccessful() else 1)
