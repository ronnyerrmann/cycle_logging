import os
import tempfile
import threading
from unittest.mock import MagicMock, patch

from django.db.utils import OperationalError
from django.test import SimpleTestCase

import cycle.background as background
from cycle.background import BackgroundThread


def setUpModule():
    # Saving models in tests writes (real) backups: don't touch the backup folder
    global _mod_backup
    _mod_backup = patch('cycle.models.backup_instance.backup_table', MagicMock())
    _mod_backup.start()


def tearDownModule():
    _mod_backup.stop()


class TestLoadDataIfNew(SimpleTestCase):

    ALL_MODELS = ('Bicycles', 'CycleRides', 'NoGoAreas', 'GPSFilesToIgnore', 'GPSTrack', 'GeoLocateData', 'PhotoData')
    SUMMARY_MODELS = ('CycleWeeklySummary', 'CycleMonthlySummary', 'CycleYearlySummary')

    def _patch_models(self, overrides=None):
        """ Patch all models imported by load_data_if_new, optionally with side effects """
        overrides = overrides or {}
        mocks = {}
        stack = []
        for name in self.ALL_MODELS + self.SUMMARY_MODELS:
            mock = MagicMock()
            if name in overrides:
                mock.load_data.side_effect = overrides[name]
            patch_cm = patch(f'cycle.models.{name}', mock)
            patch_cm.start()
            stack.append(patch_cm)
            mocks[name] = mock
        def stop():
            for cm in reversed(stack):
                cm.stop()
        self.addCleanup(stop)
        return mocks

    def test_calls_load_data_and_updates_summaries(self):
        mocks = self._patch_models()
        # The models return whether they loaded data (MagicMock.load_data() returns a truthy mock)
        with patch.object(background, "logger") as _logger:
            loaded = BackgroundThread.load_data_if_new()
        for name in self.ALL_MODELS:
            mocks[name].load_data.assert_called_once_with()
        for name in self.SUMMARY_MODELS:
            mocks[name].update_fields.assert_called_once_with()
        self.assertTrue(loaded)
        _logger.info.assert_any_call("Finished loading data")
        # The "finished" line is logged last, so deploy.py can wait for it
        self.assertEqual("Finished loading data", _logger.info.call_args_list[-1].args[0])

    def test_nothing_loaded_is_not_logged(self):
        mocks = self._patch_models({name: lambda: False for name in self.ALL_MODELS})
        with patch.object(background, "logger") as _logger:
            loaded = BackgroundThread.load_data_if_new()
        self.assertFalse(loaded)
        _logger.info.assert_not_called()

    def test_nothing_loaded_is_logged_when_forced(self):
        # The first run after startup always logs the line (deploy.py waits for it to know the import is done)
        self._patch_models({name: lambda: False for name in self.ALL_MODELS})
        with patch.object(background, "logger") as _logger:
            loaded = BackgroundThread.load_data_if_new(force_log=True)
        self.assertFalse(loaded)
        _logger.info.assert_called_once_with("Finished loading data")

    def test_eof_error_is_ignored_and_continues(self):
        mocks = self._patch_models({'CycleRides': EOFError("incomplete transfer"),
                                    **{name: (lambda: False) for name in self.ALL_MODELS if name != 'CycleRides'}})
        BackgroundThread.load_data_if_new()
        mocks['CycleRides'].load_data.assert_called_once_with()
        mocks['NoGoAreas'].load_data.assert_called_once_with()     # still called after the error
        mocks['CycleWeeklySummary'].update_fields.assert_called_once_with()

    def test_operational_error_no_such_table_is_ignored(self):
        mocks = self._patch_models({'Bicycles': OperationalError("no such table: cycle_bicycles"),
                                    **{name: (lambda: False) for name in self.ALL_MODELS if name != 'Bicycles'}})
        BackgroundThread.load_data_if_new()
        mocks['CycleRides'].load_data.assert_called_once_with()
        mocks['CycleWeeklySummary'].update_fields.assert_called_once_with()

    def test_operational_error_locked_is_ignored(self):
        mocks = self._patch_models({'GPSTrack': OperationalError("database is locked"),
                                    **{name: (lambda: False) for name in self.ALL_MODELS if name != 'GPSTrack'}})
        BackgroundThread.load_data_if_new()
        mocks['CycleWeeklySummary'].update_fields.assert_called_once_with()

    def test_other_operational_error_is_raised(self):
        self._patch_models({'CycleRides': OperationalError("disk full"),
                            **{name: (lambda: False) for name in self.ALL_MODELS if name != 'CycleRides'}})
        with self.assertRaises(OperationalError):
            BackgroundThread.load_data_if_new()


class TestLinkTilesFolder(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.static_dir = os.path.join(self.tmp.name, 'static')
        os.makedirs(self.static_dir)
        self.tiles = os.path.join(self.tmp.name, 'tiles_source')
        os.makedirs(self.tiles)

    def test_links_when_debug_and_missing(self):
        with patch.object(background.settings, 'DEBUG', True), \
                patch.object(background.settings, 'STATICFILES_DIRS', [self.static_dir]), \
                patch.object(background, 'TILES_FOLDERS', [self.tiles]):
            BackgroundThread.link_tiles_folder()
        linked = os.path.join(self.static_dir, 'tiles')
        self.assertTrue(os.path.islink(linked))
        self.assertEqual(os.path.realpath(self.tiles), os.path.realpath(linked))

    def test_no_link_when_not_debug(self):
        with patch.object(background.settings, 'DEBUG', False), \
                patch.object(background.settings, 'STATICFILES_DIRS', [self.static_dir]), \
                patch.object(background, 'TILES_FOLDERS', [self.tiles]):
            BackgroundThread.link_tiles_folder()
        self.assertFalse(os.path.exists(os.path.join(self.static_dir, 'tiles')))

    def test_no_link_when_already_exists(self):
        existing = os.path.join(self.static_dir, 'tiles')
        os.makedirs(existing)
        with patch.object(background.settings, 'DEBUG', True), \
                patch.object(background.settings, 'STATICFILES_DIRS', [self.static_dir]), \
                patch.object(background, 'TILES_FOLDERS', [self.tiles]):
            BackgroundThread.link_tiles_folder()
        self.assertFalse(os.path.islink(existing))

    def test_first_existing_tiles_folder_is_used(self):
        other = os.path.join(self.tmp.name, 'not_there')
        with patch.object(background.settings, 'DEBUG', True), \
                patch.object(background.settings, 'STATICFILES_DIRS', [self.static_dir]), \
                patch.object(background, 'TILES_FOLDERS', [other, self.tiles]):
            BackgroundThread.link_tiles_folder()
        linked = os.path.join(self.static_dir, 'tiles')
        self.assertEqual(os.path.realpath(self.tiles), os.path.realpath(linked))


class TestStart(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pid_file = os.path.join(self.tmp.name, 'cycle_background_task')
        # Redirect the hardcoded /tmp/cycle_background_task to the temp folder
        real_open = open

        def fake_open(path, *args, **kwargs):
            if path == '/tmp/cycle_background_task':
                return real_open(self.pid_file, *args, **kwargs)
            return real_open(path, *args, **kwargs)

        self._open_patch = patch('builtins.open', side_effect=fake_open)
        self._open_patch.start()
        self.addCleanup(self._open_patch.stop)
        self._getpid = patch.object(background.os, 'getpid', return_value=12345)
        self._getpid.start()
        self.addCleanup(self._getpid.stop)
        self._psutil = patch.object(background, 'psutil')
        self.psutil_mock = self._psutil.start()
        self.addCleanup(self._psutil.stop)
        # Don't really start a thread
        self._thread_start = patch.object(threading.Thread, 'start')
        self.thread_start = self._thread_start.start()
        self.addCleanup(self._thread_start.stop)

    def _make_thread(self):
        thread = object.__new__(BackgroundThread)
        threading.Thread.__init__(thread, daemon=True)
        thread.interval = 60
        thread.first_interval = None
        thread.stopped = threading.Event()
        thread.startup_tasks_done = True
        return thread

    def test_starts_and_writes_pid(self):
        with patch.object(BackgroundThread, '__new__', return_value=self._make_thread()):
            thread = BackgroundThread()
        self.psutil_mock.pid_exists.return_value = False
        BackgroundThread.start(thread, first_interval=1)
        with open(self.pid_file) as f:
            self.assertEqual('12345', f.read())
        self.assertEqual(1, thread.first_interval)
        self.assertEqual(1, self.thread_start.call_count)

    def test_existing_process_prevents_start(self):
        thread = self._make_thread()
        with open(self.pid_file, 'w') as f:
            f.write('99999\n')
        self.psutil_mock.pid_exists.return_value = True
        BackgroundThread.start(thread, first_interval=1)
        self.thread_start.assert_not_called()
        self.psutil_mock.pid_exists.assert_called_once_with(99999)

    def test_stale_pid_starts_and_overwrites(self):
        thread = self._make_thread()
        with open(self.pid_file, 'w') as f:
            f.write('99999\n')
        self.psutil_mock.pid_exists.return_value = False
        BackgroundThread.start(thread)
        with open(self.pid_file) as f:
            self.assertEqual('12345', f.read())
        self.assertEqual(1, self.thread_start.call_count)

    def test_invalid_pid_file_content_starts(self):
        thread = self._make_thread()
        with open(self.pid_file, 'w') as f:
            f.write('not a number\n')
        self.psutil_mock.pid_exists.return_value = False
        BackgroundThread.start(thread)
        self.assertEqual(1, self.thread_start.call_count)


class TestStop(SimpleTestCase):

    def test_stop_sets_event(self):
        thread = object.__new__(BackgroundThread)
        thread.stopped = threading.Event()
        self.assertFalse(thread.stopped.is_set())
        thread.stop()
        self.assertTrue(thread.stopped.is_set())


class TestSingleton(SimpleTestCase):

    def test_same_instance(self):
        original = BackgroundThread._instance
        BackgroundThread._instance = None
        try:
            a = BackgroundThread()
            b = BackgroundThread()
            self.assertIs(a, b)
        finally:
            BackgroundThread._instance = original


class TestRun(SimpleTestCase):

    def test_run_calls_load_data_and_resets_first_interval(self):
        thread = object.__new__(BackgroundThread)
        thread.interval = 60
        thread.first_interval = 5
        waits = iter([1])

        def fake_wait(_timeout):
            try:
                next(waits)
                return False  # keep looping
            except StopIteration:
                return True   # stop

        thread.stopped = MagicMock()
        thread.stopped.wait.side_effect = fake_wait
        thread.load_data_if_new = MagicMock()
        thread.startup_tasks_done = False
        thread.do_first_startup_tasks = MagicMock()

        old_first_done = BackgroundThread.first_load_done
        BackgroundThread.first_load_done = False
        try:
            thread.run()
        finally:
            BackgroundThread.first_load_done = old_first_done

        self.assertEqual(60, thread.interval)
        self.assertIsNone(thread.first_interval)
        # the database tasks only run in the first pass, not in ready() (app registry not ready yet)
        thread.do_first_startup_tasks.assert_called_once_with()
        # first run: force_log so deploy.py sees the "finished loading" line even without loaded data
        thread.load_data_if_new.assert_called_once_with(force_log=True)
        self.assertEqual([5, 60], [c.args[0] for c in thread.stopped.wait.call_args_list])

    def test_startup_tasks_run_before_loading_data(self):
        thread = object.__new__(BackgroundThread)
        thread.interval = 60
        thread.first_interval = 1
        waits = iter([0])

        def fake_wait(_timeout):
            try:
                next(waits)
                return False
            except StopIteration:
                return True

        thread.stopped = MagicMock()
        thread.stopped.wait.side_effect = fake_wait
        calls = []
        thread.do_first_startup_tasks = MagicMock(side_effect=lambda: calls.append('startup'))
        thread.load_data_if_new = MagicMock(side_effect=lambda **kwargs: calls.append('load'))
        thread.startup_tasks_done = False
        thread.run()
        self.assertEqual(['startup', 'load'], calls)
        self.assertTrue(thread.startup_tasks_done)
