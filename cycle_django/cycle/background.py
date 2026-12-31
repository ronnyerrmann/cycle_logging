import os
import psutil
import threading
from django.db.utils import OperationalError
from django.conf import settings

from my_base import Logging, TILES_FOLDERS


logger = Logging.setup_logger(__name__)


class BackgroundThread(threading.Thread):
    _instance = None
    # The first run after startup logs "Finished loading data" even if nothing was loaded: deploy.py waits for
    # this line to know that the container finished its startup data import
    first_load_done = False

    def __init__(self, interval=60):
        super().__init__(daemon=True)
        self.interval = interval
        self.first_interval = None
        self.stopped = threading.Event()
        # Database tasks run in the background thread (run() on the first pass), not here: __init__ is called
        # from AppConfig.ready() while the app registry is not ready yet; Django warns about database access
        # during app initialization
        self.startup_tasks_done = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(BackgroundThread, cls).__new__(cls)
        return cls._instance

    def run(self):
        while not self.stopped.wait(self.first_interval or self.interval):
            if not self.startup_tasks_done:
                self.do_first_startup_tasks()
                self.startup_tasks_done = True
            self.load_data_if_new(force_log=not self.first_load_done)
            self.first_load_done = True
            self.first_interval = None

    def stop(self):
        logger.info("Background task stopped")
        self.stopped.set()

    def start(self, first_interval=None):
        pid = None
        try:
            with open('/tmp/cycle_background_task', 'r') as f:
                pid = int(f.readline().strip())
        except (OSError, ValueError) as e:
            pass
        if pid and psutil.pid_exists(pid):
            # A background process is already running
            logger.info(f"Process has already a background process: {pid}")
            return
        with open('/tmp/cycle_background_task', 'w') as f:
            f.write(str(os.getpid()))
        self.first_interval = first_interval
        super().start()

    @staticmethod
    def load_data_if_new(force_log: bool = False):
        from .models import (
            Bicycles, CycleRides, CycleWeeklySummary, CycleMonthlySummary, CycleYearlySummary, NoGoAreas,
            GPSFilesToIgnore, GPSTrack, GeoLocateData, PhotoData
        )
        loaded_any = False
        for model in Bicycles, CycleRides, NoGoAreas, GPSFilesToIgnore, GPSTrack, GeoLocateData, PhotoData:
            try:
                # Returns whether data was loaded (a new/changed dump, imported files or created entries)
                loaded_any |= bool(model.load_data())
            except EOFError as e:
                logger.warning(f"File was not fully transferred?: {e}")
            except OperationalError as e:
                if str(e).startswith("no such table: "):
                    logger.warning(f"Missing Table for {model}")
                elif str(e).startswith("database is locked"):
                    logger.warning(f"Database was locked when trying to load data for {model}")
                else:
                    raise
        for summary in [CycleWeeklySummary, CycleMonthlySummary, CycleYearlySummary]:
            summary.update_fields()
        if loaded_any or force_log:
            logger.info("Finished loading data")
        return loaded_any

    def do_first_startup_tasks(self):
        from .import apps
        from django.db.utils import OperationalError
        # Same as before, but now in the background thread, after the app registry is ready
        for add in (apps.CycleConfig.add_superuser, apps.CycleConfig.add_bicycle_if_none):
            try:
                add()
            except OperationalError as e:
                if str(e).startswith("no such table: "):
                    logger.warning(f"Couldn't check for {add.__name__}: {e}")
                else:
                    raise
        from .models import PhotoData
        PhotoData.store_files_in_static_folder()
        self.link_tiles_folder()
        logger.info("Finished first startup tasks")

    @staticmethod
    def link_tiles_folder():
        # If we are in debug mode, the tiles need to be linked to the static folder to be served by django
        tiles_folder_in_static = os.path.join(settings.STATICFILES_DIRS[0], 'tiles')
        if settings.DEBUG and not os.path.exists(tiles_folder_in_static):
            for TILES_FOLDER in TILES_FOLDERS:
                if os.path.exists(TILES_FOLDER):
                    os.symlink(TILES_FOLDER, tiles_folder_in_static)
                    logger.info(f"Linked {tiles_folder_in_static} to {TILES_FOLDER}")
                    break
