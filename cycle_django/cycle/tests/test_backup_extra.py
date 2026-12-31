import datetime
import glob
import gzip
import json
import os
import tempfile
import types
import unittest.mock
from unittest.mock import call, MagicMock, patch

from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.core.serializers.base import DeserializationError
from django.db.utils import IntegrityError, OperationalError
from django.test import TestCase

import cycle.backup
from cycle.backup import Backup
from cycle.models import Bicycles, CycleRides, GeoLocateData, GPSPoint, GPSTrack

MODULE_PATH = "cycle.backup."


_backup_patcher = None


def setUpModule():
    # Saving models in tests writes (real) backups (also the json dumps) into the backup folder:
    # don't touch the real backup files
    global _backup_patcher
    _backup_patcher = patch('cycle.models.backup_instance.backup_table', MagicMock())
    _backup_patcher.start()


def tearDownModule():
    _backup_patcher.stop()


class BackupFolderTestCase(TestCase):

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = os.path.join(self.tmp.name, "backup_database")
        os.makedirs(self.folder)
        patcher = patch(MODULE_PATH + "BACKUP_FOLDER", self.folder)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.backup = Backup()


class TestRemoveOldFilesReal(BackupFolderTestCase):
    """ remove_old_files against real files in a temp folder """

    def _make(self, name):
        path = os.path.join(self.folder, name)
        with open(path, "w") as f:
            f.write("x")
        return path

    def test_nothing_to_remove_when_few_files(self):
        files = [self._make(f"CycleRides_2020010{i}_120000.csv.gz") for i in range(1, 6)]
        Backup.remove_old_files("CycleRides")
        for f in files:
            self.assertTrue(os.path.exists(f))

    def test_other_data_name_not_touched(self):
        other = self._make("Bicycles_20200101_120000.csv.gz")
        Backup.remove_old_files("CycleRides")
        self.assertTrue(os.path.exists(other))

    def test_keeps_last_10_and_first_per_day_week_and_month(self):
        # Use a fixed "now" of 2023-06-20 12:00:00
        names = [
            "CycleRides_20230305_100000.csv.gz",  # older than a month: first of March kept
            "CycleRides_20230305_110000.csv.gz",  # same month: removed
            "CycleRides_20230320_100000.csv.gz",  # same month: removed
            "CycleRides_20230401_100000.csv.gz",  # older than a month: first of April kept
            "CycleRides_20230402_100000.csv.gz",  # first file of day April 2 (> 1 week old): kept as day first
            "CycleRides_20230610_080000.csv.gz",  # older than a week, first of June 10: kept
        ] + [f"CycleRides_2023061{i}_100000.csv.gz" for i in range(2, 10)]  # last 10: kept
        for name in names:
            self._make(name)

        fixed_now = datetime.datetime(2023, 6, 20, 12, 0, 0)

        class FakeDateTime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

            @classmethod
            def strptime(cls, *args, **kwargs):
                return datetime.datetime.strptime(*args, **kwargs)

        fake_datetime_module = types.ModuleType("fake_datetime")
        fake_datetime_module.datetime = FakeDateTime
        fake_datetime_module.timedelta = datetime.timedelta
        with patch(MODULE_PATH + "datetime", fake_datetime_module):
            Backup.remove_old_files("CycleRides")

        remaining = sorted(os.path.basename(f) for f in glob.glob(os.path.join(self.folder, "*.csv.gz")))
        # The last 10 files are always kept
        for i in range(2, 10):
            self.assertIn(f"CycleRides_2023061{i}_100000.csv.gz", remaining)
        # First file of a month older than a month is kept, others of that month removed
        self.assertIn("CycleRides_20230305_100000.csv.gz", remaining)
        self.assertNotIn("CycleRides_20230305_110000.csv.gz", remaining)
        self.assertNotIn("CycleRides_20230320_100000.csv.gz", remaining)
        self.assertIn("CycleRides_20230401_100000.csv.gz", remaining)
        self.assertIn("CycleRides_20230402_100000.csv.gz", remaining)
        # Older than a week: first file of the day (in the sorted file list) is kept
        self.assertIn("CycleRides_20230610_080000.csv.gz", remaining)


class TestBackupTableReal(BackupFolderTestCase):

    def test_backup_table_writes_csv_and_calls_dump(self):
        with patch.object(Backup, "dump_database_table") as _dump:
            self.backup.backup_table("CycleRides", b"some,csv\ndata")
        files = glob.glob(os.path.join(self.folder, "CycleRides_*_*.csv.gz"))
        self.assertEqual(1, len(files))
        with gzip.open(files[0], "rb") as f:
            self.assertEqual(b"some,csv\ndata", f.read())
        _dump.assert_called_once_with("CycleRides")

    def test_backup_table_no_csv_dump(self):
        with patch.object(Backup, "dump_database_table") as _dump:
            self.backup.backup_table("CycleRides", b"", csv_dump=False)
        self.assertEqual([], glob.glob(os.path.join(self.folder, "*.csv.gz")))
        _dump.assert_called_once_with("CycleRides")


class TestDumpDatabaseTable(BackupFolderTestCase):

    def test_dumpdata_is_written_to_tmp_and_renamed(self):
        def fake_dumpdata(*args, **kwargs):
            self.assertEqual("dumpdata", args[0])
            self.assertEqual("cycle.Bicycles", args[1])
            output = kwargs["output"]
            self.assertTrue(output.endswith(".tmp.json.gz"))
            with gzip.open(output, "wt") as f:
                f.write('[{"model": "cycle.bicycles", "fields": {}}]')

        with patch(MODULE_PATH + "call_command", side_effect=fake_dumpdata) as _call:
            self.backup.dump_database_table("Bicycles")
        _call.assert_called_once()
        kwargs = _call.call_args.kwargs
        self.assertTrue(kwargs["use_natural_foreign_keys"])
        self.assertTrue(kwargs["use_natural_primary_keys"])
        final = os.path.join(self.folder, "Bicycles_dump.json.gz")
        self.assertTrue(os.path.exists(final))
        # No temporary files left behind
        self.assertEqual([], glob.glob(os.path.join(self.folder, "*.tmp.json.gz")))
        with gzip.open(final, "rt") as f:
            self.assertIn("cycle.bicycles", f.read())

    def test_tmp_file_removed_on_error(self):
        def failing_dumpdata(*args, **kwargs):
            open(kwargs["output"], "w").write("partial")
            raise CommandError("boom")

        with patch(MODULE_PATH + "call_command", side_effect=failing_dumpdata):
            with self.assertRaises(CommandError):
                self.backup.dump_database_table("CycleRides")
        self.assertEqual([], glob.glob(os.path.join(self.folder, "*.tmp.json.gz")))
        self.assertFalse(os.path.exists(os.path.join(self.folder, "CycleRides_dump.json.gz")))

    def test_fast_dump_used_for_gpspoint(self):
        def fake_fast(model, filename):
            with gzip.open(filename, "wt") as f:
                f.write("[]")
            return 42

        with patch.object(Backup, "can_fast_dump", return_value=True), \
                patch.object(Backup, "fast_dump_json", side_effect=fake_fast) as _fast, \
                patch(MODULE_PATH + "call_command") as _call:
            self.backup.dump_database_table("GPSPoint")
        _fast.assert_called_once()
        self.assertEqual(GPSPoint, _fast.call_args.args[0])
        _call.assert_not_called()
        self.assertTrue(os.path.exists(os.path.join(self.folder, "GPSPoint_dump.json.gz")))


class TestCanFastDump(TestCase):

    def test_gpspoint_can_fast_dump(self):
        self.assertTrue(Backup.can_fast_dump(GPSPoint))

    def test_models_with_natural_key_cannot_fast_dump(self):
        self.assertFalse(Backup.can_fast_dump(GPSTrack))
        self.assertTrue(Backup.can_fast_dump(GeoLocateData))


class TestFastDumpJson(BackupFolderTestCase):

    def test_writes_valid_json_with_natural_foreign_keys(self):
        filename = os.path.join(self.folder, "GPSPoint_dump.json.gz")
        track_a = GPSTrack.objects.create(filename="a.gpx",
                                          start_time=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
                                          end_time=datetime.datetime(2026, 1, 1, 1, tzinfo=datetime.timezone.utc),
                                          number_entries=2, total_distance_m=10)
        track_b = GPSTrack.objects.create(filename="b.gpx",
                                          start_time=datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc),
                                          end_time=datetime.datetime(2026, 1, 2, 1, tzinfo=datetime.timezone.utc),
                                          number_entries=2, total_distance_m=10)
        GPSPoint.objects.create(track=track_a, timestamp=100, latitude=1.0, longitude=2.0)
        GPSPoint.objects.create(track=track_b, timestamp=200, latitude=3.0, longitude=4.0, elevation=5)

        count = Backup.fast_dump_json(GPSPoint, filename, chunk_size=1)
        self.assertEqual(2, count)
        with gzip.open(filename, "rt", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(2, len(data))
        self.assertEqual("cycle.gpspoint", data[0]["model"])
        # Ordered by pk and natural keys of the related GPSTrack
        self.assertEqual([["a.gpx"], ["b.gpx"]], [d["fields"]["track"] for d in data])
        self.assertEqual(1.0, data[0]["fields"]["latitude"])
        self.assertEqual(5, data[1]["fields"]["elevation"])

    def test_empty_table(self):
        filename = os.path.join(self.folder, "GPSPoint_dump.json.gz")
        self.assertEqual(0, Backup.fast_dump_json(GPSPoint, filename))
        with gzip.open(filename, "rt", encoding="utf-8") as f:
            self.assertEqual([], json.load(f))


class TestBulkLoadExtra(TestCase):
    """ More edge cases for bulk_load_json_dump """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.filename = os.path.join(self.tmp.name, "dump.json.gz")
        self.track = GPSTrack.objects.create(
            filename="track.gpx",
            start_time=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 1, 1, 1, tzinfo=datetime.timezone.utc),
            number_entries=1, total_distance_m=1,
        )

    def _write(self, objects):
        with gzip.open(self.filename, "wt") as f:
            json.dump(objects, f)

    def test_empty_dump(self):
        self._write([])
        self.assertEqual(0, Backup().bulk_load_json_dump(self.filename, GPSPoint))

    def test_batch_size_one(self):
        self._write([
            {"model": "cycle.gpspoint", "pk": i, "fields": {
                "track": ["track.gpx"], "timestamp": 1000 + i, "latitude": 1.0, "longitude": 2.0}}
            for i in range(1, 5)
        ])
        self.assertEqual(4, Backup().bulk_load_json_dump(self.filename, GPSPoint, batch_size=1))
        self.assertEqual(4, GPSPoint.objects.count())

    def test_track_as_primary_key_integer(self):
        # "track" given as plain integer primary key of the GPSTrack (not a natural key)
        self._write([{"model": "cycle.gpspoint", "pk": 1, "fields": {
            "track": self.track.pk, "timestamp": 1000, "latitude": 1.0, "longitude": 2.0}}])
        self.assertEqual(1, Backup().bulk_load_json_dump(self.filename, GPSPoint))
        self.assertEqual(self.track.pk, GPSPoint.objects.get(pk=1).track_id)

    def test_missing_natural_key_without_pk_raises(self):
        self._write([{"model": "cycle.gpstrack", "fields": {
            "start_time": "2026-01-01T00:00:00Z", "end_time": "2026-01-01T01:00:00Z",
            "number_entries": 1, "total_distance_m": 0}}])
        with self.assertRaises(ValidationError):
            Backup().bulk_load_json_dump(self.filename, GPSTrack)

    def test_missing_optional_fields_use_defaults(self):
        # A GPSPoint without elevation/speed/ele_srtm fields at all
        self._write([{"model": "cycle.gpspoint", "pk": 7, "fields": {
            "track": ["track.gpx"], "timestamp": 1000, "latitude": 1.0, "longitude": 2.0}}])
        self.assertEqual(1, Backup().bulk_load_json_dump(self.filename, GPSPoint))
        point = GPSPoint.objects.get(pk=7)
        self.assertIsNone(point.elevation)

    def test_corrupt_json_raises(self):
        with gzip.open(self.filename, "wt") as f:
            f.write("{not json")
        with self.assertRaises(json.JSONDecodeError):
            Backup().bulk_load_json_dump(self.filename, GPSPoint)


class TestLoadDatabaseDump(TestCase):

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_cwd = os.getcwd()
        self.addCleanup(os.chdir, self.old_cwd)
        os.chdir(self.tmp.name)
        self.load_dir = os.path.join(self.tmp.name, "load_db_dump_at_startup")
        os.makedirs(self.load_dir)
        self.dump_name = "CycleRides_dump.json.gz"
        self.dump_file = os.path.join(self.load_dir, self.dump_name)
        with open(self.dump_file, "w") as f:
            f.write("[]")
        # Fresh state for the class-level cache
        self._orig_cache = dict(Backup.file_changed_last_loaded)
        Backup.file_changed_last_loaded.clear()
        self.addCleanup(self._restore_cache)
        self.backup = Backup()
        self.dump_file = os.path.join("load_db_dump_at_startup", self.dump_name)
        self.dump_file_abs = os.path.join(self.load_dir, self.dump_name)
        with open(os.path.join(self.load_dir, "GPSPoint_dump.json.gz"), "w") as f:
            f.write("[]")

    def _restore_cache(self):
        Backup.file_changed_last_loaded.clear()
        Backup.file_changed_last_loaded.update(self._orig_cache)

    def test_missing_dump_returns_false_and_warns_once(self):
        os.remove(self.dump_file_abs)
        self.backup.warn_db_dump_not_found = ["No database dump found"]
        with patch(MODULE_PATH + "logger") as _logger:
            self.assertFalse(self.backup.load_database_dump("CycleRides"))
            self.assertFalse(self.backup.load_database_dump("CycleRides"))
        _logger.warning.assert_called_once_with("No database dump found")

    def test_loads_with_loaddata_when_no_bulk_model(self):
        with patch(MODULE_PATH + "call_command") as _call:
            self.assertTrue(self.backup.load_database_dump("CycleRides"))
        _call.assert_called_once_with("loaddata", self.dump_file)
        # Second call without change: not loaded again (cache hit)
        with patch(MODULE_PATH + "call_command") as _call:
            self.assertFalse(self.backup.load_database_dump("CycleRides"))
        _call.assert_not_called()

    def test_older_mtime_not_reloaded(self):
        with patch(MODULE_PATH + "call_command") as _call:
            self.assertTrue(self.backup.load_database_dump("CycleRides"))
            os.utime(self.dump_file_abs, (1, 1))
            self.assertFalse(self.backup.load_database_dump("CycleRides"))
        _call.assert_called_once()

    def test_newer_mtime_is_reloaded(self):
        with patch(MODULE_PATH + "call_command") as _call:
            self.assertTrue(self.backup.load_database_dump("CycleRides"))
            Backup.file_changed_last_loaded[self.dump_name] = 1
            self.assertTrue(self.backup.load_database_dump("CycleRides"))
        self.assertEqual(2, _call.call_count)

    def test_loads_with_bulk_model(self):
        with patch.object(Backup, "bulk_load_json_dump", return_value=3) as _bulk:
            self.assertTrue(self.backup.load_database_dump("GPSPoint", bulk_model=GPSPoint))
        _bulk.assert_called_once_with(os.path.join("load_db_dump_at_startup", "GPSPoint_dump.json.gz"), GPSPoint)

    def test_invalid_model_identifier_returns_false(self):
        with patch(MODULE_PATH + "call_command", side_effect=DeserializationError("Invalid model identifier: x")):
            self.assertFalse(self.backup.load_database_dump("CycleRides"))
        self.assertNotIn(self.dump_name, Backup.file_changed_last_loaded)

    def test_other_deserialization_error_is_raised(self):
        with patch(MODULE_PATH + "call_command", side_effect=DeserializationError("something else")):
            with self.assertRaises(DeserializationError):
                self.backup.load_database_dump("CycleRides")

    def test_recoverable_errors_return_false(self):
        for error in (CommandError("x"), OperationalError("y"), IntegrityError("z"),
                      ValidationError("v"), json.JSONDecodeError("m", "doc", 0)):
            with self.subTest(error=type(error).__name__):
                Backup.file_changed_last_loaded.clear()
                with patch(MODULE_PATH + "call_command", side_effect=error):
                    self.assertFalse(self.backup.load_database_dump("CycleRides"))
                self.assertNotIn(self.dump_name, Backup.file_changed_last_loaded)


class TestLoadCsvData(TestCase):

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.filename = os.path.join(self.tmp.name, "rides.csv.gz")
        self.backup = Backup()
        # Avoid the real backup folder writes
        patcher = patch.object(Backup, "backup_table")
        self._backup_table = patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, text):
        with gzip.open(self.filename, "wt") as f:
            f.write(text)

    def test_missing_file_returns_false(self):
        self.assertFalse(self.backup.load_csv_data(os.path.join(self.tmp.name, "missing.gz")))

    def test_imports_entries(self):
        bicycle = Bicycles.objects.create(description="bike")
        self._write(
            "2008-06-12;14.94;00:38:40;247.0;11:21:00;" + str(bicycle.pk) + "\n"
            "\n"
            "2008-06-13;20.5;01:00:00;267.5;12:21:00;" + str(bicycle.pk) + "\n"
            "no date\n"
        )
        self.assertTrue(self.backup.load_csv_data(self.filename))
        rides = CycleRides.objects.all().order_by("date")
        self.assertEqual(2, rides.count())
        first, second = rides
        self.assertEqual(datetime.date(2008, 6, 12), first.date)
        self.assertAlmostEqual(14.94, first.distance)
        self.assertEqual(datetime.timedelta(hours=0, minutes=38, seconds=40), first.duration)
        self.assertAlmostEqual(247.0, first.totaldistance)
        self.assertEqual(datetime.timedelta(hours=11, minutes=21), first.totalduration)
        self.assertEqual(bicycle.pk, first.bicycle_id)
        self.assertEqual(bicycle.pk, second.bicycle_id)
        self._backup_table.assert_any_call("Bicycles", unittest.mock.ANY)
        self.assertEqual("Bicycles", self._backup_table.call_args_list[-1].args[0])

    def test_second_import_does_not_duplicate(self):
        bicycle = Bicycles.objects.create(description="bike")
        self._write("2008-06-12;14.94;00:38:40;247.0;11:21:00;" + str(bicycle.pk) + "\n")
        self.assertTrue(self.backup.load_csv_data(self.filename))
        self._backup_table.reset_mock()
        self.assertFalse(self.backup.load_csv_data(self.filename))
        self.assertEqual(1, CycleRides.objects.count())
        self._backup_table.assert_not_called()

    def test_only_invalid_lines_returns_false(self):
        self._write("\n\nfoo\n2008-06-12\n")
        self.assertFalse(self.backup.load_csv_data(self.filename))
        self.assertEqual(0, CycleRides.objects.count())
