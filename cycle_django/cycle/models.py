import datetime
import gpxpy
import io
import json
import os
import pandas
import zoneinfo
from PIL import Image
import numpy as np
from typing import Union, Tuple

from django.conf import settings
from django.db import models, transaction
from django.db.models import Q, Sum, Count, Min
from django.urls import reverse
import django.utils.duration
# using: python manage.py inspectdb > models.py

from my_base import Logging, create_timezone_object, photoStorage, GPX_FOLDERS, EARTH_RADIUS
from .backup import Backup

logger = Logging.setup_logger(__name__)
backup_instance = Backup()

# Make SRTM available
hasSrtm = False
if os.environ.get('SRTM1_DIR'):
    try:
        import srtm
        elevation_data_30m = srtm.Srtm1HeightMapCollection()
        elevation_data_90m = srtm.Srtm3HeightMapCollection()
        hasSrtm = True
    except OSError as e:
        logger.warning(f'Failed loading the SRTM data: {e}')
else:
    logger.warning('Not using SRTM!')

def convert_to_str_hours(value: Union[int, datetime.timedelta, None]) -> Union[str, None]:
    if isinstance(value, datetime.timedelta):
        value = value.total_seconds()
    if isinstance(value, float):
        value = int(value)
    if isinstance(value, int):
        return "{:02d}:{:02d}:{:02d}".format(int(value / 3600), int(value / 60) % 60, value % 60)
    if value is None:
        return value
    # logger.error(f"seconds should be int, but are {type(value)}: {value} - {isinstance(value, float)}")
    raise ValueError(f"Got {value.__class__.__name__} instead of int or timedelta")


def _get_duration_components_no_days(duration) -> Tuple[int, int, int, int, int]:
    """ Monkey Patch: Instead of 'd hh:mm:ss' use 'hhh:mm:ss'"""
    days = duration.days
    seconds = duration.seconds
    microseconds = duration.microseconds

    minutes = seconds // 60
    seconds = seconds % 60

    hours = minutes // 60 + days * 24
    minutes = minutes % 60

    return 0, hours, minutes, seconds, microseconds


# Patch the django function
django.utils.duration._get_duration_components = _get_duration_components_no_days

# Number of decimal places lat/lon are stored with in the database
# (5 decimals are ~1 m and reduce the size of the tables and backups a lot)
LAT_LON_DECIMALS = 6
LAT_LON_FIELDS = ('latitude', 'longitude')


def round_lat_lon(value) -> Union[float, None]:
    """ Round a latitude or longitude to LAT_LON_DECIMALS decimal places (None stays None) """
    if value is None:
        return None
    return round(float(value), LAT_LON_DECIMALS)


class LatLonManager(models.Manager):
    """ Rounds latitude and longitude to LAT_LON_DECIMALS decimal places before saving, also for bulk_create and
    update_or_create, so all coordinates are stored with the same precision """
    lat_lon_fields = LAT_LON_FIELDS

    @classmethod
    def _round_instance(cls, obj):
        for field in cls.lat_lon_fields:
            if obj is not None and getattr(obj, field, None) is not None:
                setattr(obj, field, round_lat_lon(getattr(obj, field)))

    def create(self, **kwargs):
        for field in self.lat_lon_fields:
            if field in kwargs:
                kwargs[field] = round_lat_lon(kwargs[field])
        return super().create(**kwargs)

    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        for obj in objs:
            self._round_instance(obj)
        return super().bulk_create(objs, *args, **kwargs)

    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        defaults = dict(defaults or {})
        for field in self.lat_lon_fields:
            if field in defaults:
                defaults[field] = round_lat_lon(defaults[field])
        kwargs = {k: round_lat_lon(v) if k in self.lat_lon_fields else v for k, v in kwargs.items()}
        return super().update_or_create(defaults=defaults, create_defaults=create_defaults, **kwargs)


class Bicycles(models.Model):
    id = models.AutoField(primary_key=True, help_text='Will be filled automatically')
    description = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    is_default = models.BooleanField(default=False)

    table_name = 'Bicycles'

    @staticmethod
    def add_bicycle_if_none():
        if Bicycles.objects.all().count() == 0:
            Bicycles(description='standard').save()

    def __str__(self):
        return self.description

    def backup(self):
        data_string = ""
        for obj in Bicycles.objects.all():
            data_string += f"{obj.description};{obj.notes}\n"

        backup_instance.backup_table(self.table_name, data_string.encode())

    def save(self, *args, no_check=False, **kwargs):
        if self.is_default:
            for obj in Bicycles.objects.filter(is_default=True):
                obj.is_default = False
                obj.save(no_check=True)
        super().save(*args, **kwargs)
        self.backup()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self.backup()

    @classmethod
    def load_data(cls):
        return backup_instance.load_database_dump(cls.table_name)


class CycleRides(models.Model):
    # most of the fieldnames are lower case of the db fieldnames
    entryid = models.AutoField(primary_key=True, help_text='Will be filled automatically')
    date = models.DateField(help_text='Give the Date')
    distance = models.FloatField(help_text='Give the Distance in KM')
    duration = models.DurationField(verbose_name="Duration", help_text='Give in [HH:]MM:SS')
    speed = models.FloatField(blank=True, null=True, help_text='Will be filled automatically')
    totaldistance = models.FloatField(unique=False, help_text='Give the Distance in KM')
    totalduration = models.DurationField(verbose_name="Total Duration", help_text='Give in [H]HH:MM:SS')
    totalspeed = models.FloatField(blank=True, null=True, help_text='Will be filled automatically')
    cumbicycledistance = models.FloatField(
        verbose_name="Cumulated Distance for this bicycle", blank=True, null=True,
        help_text='Will be filled automatically'
    )
    cumbicycleduration = models.DurationField(
        verbose_name="Cumulated Duration for this bicycle", blank=True, null=True,
        help_text='Will be filled automatically'
    )
    cumdistance = models.FloatField(
        verbose_name="Cumulated Distance over all bicycles", blank=True, null=True, help_text='Will be filled automatically'
    )
    cumduration = models.DurationField(
        verbose_name="Cumulated Duration over all bicycles", blank=True, null=True, help_text='Will be filled automatically'
    )
    cumspeed = models.FloatField(
        verbose_name="Cumulated Speed", blank=True, null=True, help_text='Will be filled automatically'
    )
    bicycle = models.ForeignKey(Bicycles, on_delete=models.PROTECT)

    table_name = 'CycleRides'

    class Meta:
        unique_together = (('date', 'distance', 'duration'),)
        ordering = ['date']

    def get_absolute_url(self):
        """Returns the url to access a detail record for this day."""
        return reverse('cycle-detail', args=[str(self.entryid)])

    def get_gps_objs(self):
        """Returns the url to access a gps plot"""
        date = create_timezone_object(self.date)
        objs = GPSTrack.objects.filter(
            start_time__lt=date+datetime.timedelta(days=1)-datetime.timedelta(seconds=1), end_time__gt=date
        ).order_by('start_time')
        return objs

    def get_gps_url(self):
        """Returns the url to access a gps plot"""
        data = []
        for obj in self.get_gps_objs():
            data.append([reverse('gps_detail', args=[obj.filename]), obj.filename.rsplit('.', 1)[0]])
        return data

    def backup(self, csv_update: bool = True):
        data_string = ""
        if csv_update:
            for obj in CycleRides.objects.all():
                data_string += (f"{obj.date.strftime('%Y-%m-%d')};{obj.distance};{convert_to_str_hours(obj.duration)};"
                                f"{obj.totaldistance};{convert_to_str_hours(obj.totalduration)};{obj.bicycle.id}\n")

        backup_instance.backup_table(self.table_name, data_string.encode(), csv_dump=csv_update)

    def save(self, *args, no_more_modifications=False, run_backup=True, run_summary=True, run_cumulative=True, **kwargs):

        if no_more_modifications:
            # Just run parent save for entries that don't need more modification
            super().save(*args, **kwargs)
            return

        # Add speeds before saving
        self.speed = round(self.distance / self.duration.total_seconds() * 3600, 4)
        self.totalspeed = round(self.totaldistance / self.totalduration.total_seconds() * 3600, 4)

        super().save(*args, **kwargs)

        if run_backup:
            self.backup()

        if run_summary:
            self.mark_summary_tables(self)

        if run_cumulative:
            self.update_cumulative_values()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self.mark_summary_tables(self)
        self.update_cumulative_values()
        self.backup()

    @classmethod
    def update_cumulative_values_from_date(cls, date_for_cum: datetime.date, bicycle: Union["Bicycles", None]):
        """ Recalculate the cumulative values from date_for_cum onwards.
        If bicycle is given, only the values for that bicycle are updated and the cumulative values over all bicycles
        are updated from the (possibly earlier) date where the all-bicycles values need to be recalculated.
        Returns whether anything was changed """
        change = False
        date_for_cum_all = date_for_cum

        if bicycle is not None:
            # Last object with a cumulative distance (for the current bicycle)
            date_for_bicycle = date_for_cum
            for obj in CycleRides.objects.filter(date__lt=date_for_bicycle, bicycle=bicycle).order_by('-date'):
                if obj.cumbicycledistance and obj.cumbicycleduration:
                    prev_cumdistance = obj.cumbicycledistance
                    prev_cumduration = obj.cumbicycleduration
                    break
                else:
                    date_for_bicycle = obj.date
            else:
                prev_cumdistance = 0.0
                prev_cumduration = datetime.timedelta(0)

            for obj in CycleRides.objects.filter(date__gte=date_for_bicycle, bicycle=bicycle).order_by('date'):
                prev_cumdistance += obj.distance
                prev_cumduration += obj.duration
                obj.cumbicycledistance = round(prev_cumdistance, 4)
                obj.cumbicycleduration = prev_cumduration
                obj.save(no_more_modifications=True)
                change = True
                logger.info(f"Updated cumulative values for entry {obj.pk}: {obj.date} for bycle: {bicycle}")

        # Last object with a cumulative distance (for all)
        for obj in CycleRides.objects.filter(date__lt=date_for_cum_all).order_by('-date'):
            if obj.cumdistance and obj.cumduration:
                prev_cumdistance = obj.cumdistance
                prev_cumduration = obj.cumduration
                break
            else:
                date_for_cum_all = obj.date
        else:
            prev_cumdistance = 0
            prev_cumduration = datetime.timedelta(0)

        for obj in CycleRides.objects.filter(date__gte=date_for_cum_all).order_by('date'):
            prev_cumdistance += obj.distance
            prev_cumduration += obj.duration
            obj.cumdistance = round(prev_cumdistance, 4)
            obj.cumduration = prev_cumduration
            obj.cumspeed = round(obj.cumdistance / obj.cumduration.total_seconds() * 3600, 4)
            obj.save(no_more_modifications=True)
            change = True
            logger.info(f"Updated cumulative values for entry {obj.pk}: {obj.date} for all bicycles")

        return change

    def update_cumulative_values(self):
        # Calculate cumulative values
        date_for_cum = self.date
        if self.pk:
            # Object already exists in the database, check for field changes
            original_obj = CycleRides.objects.get(pk=self.pk)
            date_for_cum = min(date_for_cum, original_obj.date)

        if self.update_cumulative_values_from_date(date_for_cum, self.bicycle):
            self.backup(csv_update=False)

    @staticmethod
    def mark_summary_tables(obj: Union["CycleRides", None], update_all: bool = False):
        # Mark in the summary tables that dates were updated
        if update_all:
            dates_to_mark = CycleRides.objects.values_list("date", flat=True)
            logger.info("Mark all summary tables to be updated")
        else:
            dates_to_mark = [obj.date]
            if obj.pk:
                # Object already exists in the database, check for field changes
                original_obj = CycleRides.objects.get(pk=obj.pk)
                dates_to_mark.append(original_obj.date)

        begin_of_week = set([date - datetime.timedelta(days=date.weekday()) for date in dates_to_mark])
        begin_of_month = set([datetime.date(date.year, date.month, 1) for date in dates_to_mark])
        begin_of_year = set([datetime.date(date.year, 1, 1) for date in begin_of_month])
        for date in begin_of_week:
            try:
                obj = CycleWeeklySummary.objects.get(date=date)
            except CycleWeeklySummary.DoesNotExist:
                obj = CycleWeeklySummary(date=date)
            obj.updated = True
            obj.save()
        for date in begin_of_month:
            try:
                obj = CycleMonthlySummary.objects.get(date=date)
            except CycleMonthlySummary.DoesNotExist:
                obj = CycleMonthlySummary(date=date)
            obj.updated = True
            obj.save()
        for date in begin_of_year:
            try:
                obj = CycleYearlySummary.objects.get(date=date)
            except CycleYearlySummary.DoesNotExist:
                obj = CycleYearlySummary(date=date)
            obj.updated = True
            obj.save()

    @classmethod
    def load_data(cls):
        loaded_backup = backup_instance.load_database_dump(cls.table_name)
        if CycleRides.objects.all().count() == 0:
            loaded_backup |= backup_instance.load_backup_mysql_based()
        filename_csv_import = 'insert_data.csv.gz' # load a file with manual entries, needs to be zipped
        if os.path.isfile(filename_csv_import):
            logger.info(f'Loading data from {filename_csv_import}')
            loaded_backup |= backup_instance.load_csv_data(filename_csv_import)
            os.rename(filename_csv_import, filename_csv_import.replace('.csv.gz', '_done.csv.gz'))
            logger.info(f'Loaded data from {filename_csv_import} and renamed file')
        if loaded_backup:
            # Calculate the cumulative values for all entries
            if cls.objects.exists():
                cls.update_cumulative_values_from_date(
                    cls.objects.aggregate(first=Min("date"))["first"], None
                )
            # Update the summary tables if database dump or backup was loaded successfully
            cls.mark_summary_tables(None, update_all=True)
        return loaded_backup


def update_fields_common(my_filter, obj):
    summary = CycleRides.objects.filter(my_filter).aggregate(
        distance=Sum("distance"),
        duration=Sum("duration"),
        numberofdays=Count("entryid")
    )
    obj.distance = round(summary["distance"], 4)
    obj.duration = summary["duration"]
    obj.speed = round(summary["distance"] / summary["duration"].total_seconds() * 3600, 4)
    obj.numberofdays = summary["numberofdays"]
    obj.updated = False
    obj.save()


class CycleWeeklySummary(models.Model):
    date = models.DateField(primary_key=True)
    distance = models.FloatField(null=True)
    duration = models.DurationField(verbose_name="Duration in week", null=True)
    speed = models.FloatField(blank=True, null=True)
    numberofdays = models.IntegerField(blank=True, null=True)
    updated = models.BooleanField(null=True)

    class Meta:
        ordering = ['date']

    def get_absolute_url(self):
        return reverse('cycle-detail', args=["w"+str(self.date)])

    @staticmethod
    def update_fields():
        for obj in CycleWeeklySummary.objects.filter(updated=True):
            my_filter = Q(date__gte=obj.date) & Q(date__lt=obj.date + datetime.timedelta(days=7))
            update_fields_common(my_filter, obj)

    def get_gps_objs(self):
        """Returns the url to access a gps plot"""
        date = create_timezone_object(self.date)
        objs = GPSTrack.objects.filter(
            start_time__lt=date+datetime.timedelta(days=7)-datetime.timedelta(seconds=1), end_time__gt=date
        ).order_by('start_time')
        return objs


class CycleMonthlySummary(models.Model):
    date = models.DateField(primary_key=True)
    distance = models.FloatField(null=True)
    duration = models.DurationField(verbose_name="Duration in month", null=True)
    speed = models.FloatField(blank=True, null=True)
    numberofdays = models.IntegerField(blank=True, null=True)
    updated = models.BooleanField(null=True)

    class Meta:
        ordering = ['date']

    def get_absolute_url(self):
        return reverse('cycle-detail', args=["m"+str(self.date)])

    @staticmethod
    def update_fields():
        for obj in CycleMonthlySummary.objects.filter(updated=True):
            end_date = obj.date + datetime.timedelta(days=31)
            end_date -= datetime.timedelta(days=end_date.day - 1)
            my_filter = Q(date__gte=obj.date) & Q(date__lt=end_date)
            update_fields_common(my_filter, obj)

    def get_gps_objs(self):
        """Returns the url to access a gps plot"""
        date = create_timezone_object(self.date)
        end_date = date + datetime.timedelta(days=31)
        end_date -= datetime.timedelta(days=end_date.day - 1)
        objs = GPSTrack.objects.filter(
            start_time__lt=end_date-datetime.timedelta(seconds=1), end_time__gt=date
        ).order_by('start_time')
        return objs

class CycleYearlySummary(models.Model):
    date = models.DateField(primary_key=True, help_text='First date of the year')
    distance = models.FloatField(null=True)
    duration = models.DurationField(verbose_name="Duration in year", null=True)
    speed = models.FloatField(blank=True, null=True)
    numberofdays = models.IntegerField(help_text='Give the number of days with exercise in that year', null=True)
    updated = models.BooleanField(null=True)

    class Meta:
        ordering = ['date']

    def get_absolute_url(self):
        return reverse('cycle-detail', args=["y"+str(self.date)])

    @staticmethod
    def update_fields():
        for obj in CycleYearlySummary.objects.filter(updated=True):
            end_date = datetime.date(obj.date.year+1, 1, 1)
            my_filter = Q(date__gte=obj.date) & Q(date__lt=end_date)
            update_fields_common(my_filter, obj)

    def get_gps_objs(self):
        """Returns the url to access a gps plot"""
        date = create_timezone_object(self.date)
        end_date = datetime.date(date.year + 1, 1, 1)
        objs = GPSTrack.objects.filter(
            start_time__lt=end_date-datetime.timedelta(seconds=1), end_time__gt=date
        ).order_by('start_time')
        return objs


class GPSFilesToIgnore(models.Model):
    filename = models.CharField(primary_key=True, max_length=100)
    notes = models.TextField(blank=True)

    table_name = 'GPSFilesToIgnore'

    def backup(self):
        data_string = ""
        for obj in GPSFilesToIgnore.objects.all():
            data_string += f"{obj.filename};{obj.notes}\n"

        backup_instance.backup_table(self.table_name, data_string.encode())

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.backup()
        for track in GPSTrack.objects.filter(filename=self.filename):
            track.delete()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self.backup()

    @classmethod
    def load_data(cls):
        return backup_instance.load_database_dump(cls.table_name)


class GPSTrackManager(models.Manager):
    def get_by_natural_key(self, filename):
        return self.get(filename=filename)


class GPSTrack(models.Model):
    # An integer primary key instead of the filename: the key is repeated in every GPSPoint (millions of rows) and in
    # its index. The dumps use the filename as natural key, so they don't depend on the ids of the database
    filename = models.CharField(max_length=100, unique=True)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    number_entries = models.IntegerField()
    total_distance_m = models.IntegerField(help_text="Total distance in metres")

    table_name = 'GPSTrack'

    already_tried_files = []

    objects = GPSTrackManager()
    natural_key_field = 'filename'      # used by Backup.bulk_load_json_dump

    class Meta:
        ordering = ['start_time', 'end_time']

    def __str__(self):
        return f"{self.filename} - {self.number_entries}"

    def natural_key(self):
        return (self.filename,)

    def get_absolute_url(self):
        """Returns the url to access a detail record for this GPS file."""
        return reverse('gps_detail', args=[self.filename])

    @property
    def total_distance_km(self) -> float:
        return self.total_distance_m / 1000

    def backup(self):
        """ Dumps the tracks and their points. Dumping the points is slow, so only call this after an import
        (or deletion) has finished and not for every single track """
        backup_instance.backup_table(self.table_name, ''.encode(), csv_dump=False)
        backup_instance.backup_table(GPSPoint.table_name, ''.encode(), csv_dump=False)

    def save(self, *args, run_backup=True, **kwargs):
        super().save(*args, **kwargs)
        if run_backup:
            self.backup()

    def delete(self, *args, run_backup=True, **kwargs):
        super().delete(*args, **kwargs)   # deletes the points via on_delete=CASCADE
        if run_backup:
            self.backup()

    @classmethod
    def load_data(cls):
        # Tracks first, as the points reference them
        loaded = backup_instance.load_database_dump(cls.table_name, bulk_model=cls)
        loaded |= GPSPoint.load_data()
        loaded |= cls.import_gpx_file_to_database()
        return loaded

    @staticmethod
    def get_srtm_elevation(latitude: float, longitude: float) -> Union[float, None]:
        """ Returns the SRTM elevation (np.nan if unknown) or None if the SRTM data can't be read """
        elevation_srtm = None
        for i, elevation_data_source in enumerate((elevation_data_30m, elevation_data_90m)):
            try:
                elevation_srtm = elevation_data_source.get_altitude(latitude=latitude, longitude=longitude)
            except srtm.exceptions.NoHeightMapDataException:
                if i == 1:
                    logger.warning('Cannot read srtm data')
                    return None
            except AssertionError as e:
                if str(e).startswith('Unexpected number of bytes found in'):
                    logger.warning(f'Problem with (zipped) htg file: {e}')
                    return None
                raise
            else:  # no exceptions, don't try second elevation_data_source
                break
        # SRTM data below 0 m has an underflow of the uint to values above 65000
        # SRTM data that could not be determined because of too steep landscape is set to 32768
        if elevation_srtm > 65000:
            return -1
        return elevation_srtm if elevation_srtm < 30000 else np.nan

    @classmethod
    def read_gpx_file(cls, path: str) -> Union[pandas.DataFrame, None]:
        """ Reads the points of a gpx file, returns None if the file can't be used """
        times, latitudes, longitudes, elevations, ele_srtm = [], [], [], [], []
        with open(path, 'r') as gpx_file:
            gpx = gpxpy.parse(gpx_file)
        for track in gpx.tracks:
            for segment in track.segments:
                for point in segment.points:
                    if not point.time:
                        logger.warning(f"Point without timestamp in {path}: {point} - will ignore file")
                        return None
                    if abs(point.latitude) == 90:  # ignore dummy values
                        continue
                    elevation_srtm = np.nan
                    if hasSrtm:
                        elevation_srtm = cls.get_srtm_elevation(point.latitude, point.longitude)
                        if elevation_srtm is None:
                            logger.warning(f'Will not read the file {path}')
                            return None
                    timestamp = point.time
                    if timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
                    times.append(timestamp)
                    latitudes.append(point.latitude)
                    longitudes.append(point.longitude)
                    elevations.append(np.nan if point.elevation is None else point.elevation)
                    ele_srtm.append(elevation_srtm)

        return pandas.DataFrame({
            'Timestamp': times,
            'Times': np.array([tt.timestamp() for tt in times], dtype=np.int64),  # e.g. 1269530756
            'Latitude_deg': np.array(latitudes, dtype=np.float64),
            'Longitude_deg': np.array(longitudes, dtype=np.float64),
            'Elevation': np.array(elevations, dtype=np.float64),
            'Elevation_srtm': np.array(ele_srtm, dtype=np.float64),
        })

    @staticmethod
    def adjust_elevation(df: pandas.DataFrame) -> str:
        """ Some devices don't record the correct gps elevation: move the elevations to match SRTM """
        alt_diff = (df['Elevation_srtm'] - df['Elevation']).dropna()
        alt_diff = alt_diff[np.abs(alt_diff) < 200]
        if alt_diff.shape[0] > 50:
            alt_adjust = np.median(alt_diff)
            if abs(alt_adjust) >= 10:
                df['Elevation'] += alt_adjust
                return f', moved altitudes by {alt_adjust:.1f}m to match SRTM'
        return ''

    @staticmethod
    def calculate_track_values(df: pandas.DataFrame):
        """ Adds Duration (s), Distance (km) and Speed_5/Speed_50 (km/h) to the DataFrame.
        Duration/Distance of point i are relative to point i-1 and NaN during/after a pause.
        Be careful to apply sin/cos only on radians!
        """
        window_med_duration = 50
        paused_after = 30  # assume a pause if the next data point took 30s to appear
        min_consecutive_points = 10  # exclude sections with breaks within min_consecutive_points points
        min_periods = 3  # to calculate rolling median/sum at least these number of datapoints should not be nans

        latitude_rad = np.radians(df['Latitude_deg'])
        longitude_rad = np.radians(df['Longitude_deg'])
        sin_lat = np.sin(latitude_rad)
        cos_lat = np.cos(latitude_rad)

        # Duration
        duration = df['Times'].diff().to_numpy(dtype=np.float64)  # in seconds
        duration[0] = 0
        # Exclude datapoints after/during a stop
        duration[duration > paused_after] = np.nan
        duration_rolling_median = pandas.Series(duration).rolling(
            window=window_med_duration, min_periods=int(0.1 * window_med_duration)
        ).median().to_numpy()
        duration[duration > 3 * duration_rolling_median] = np.nan
        duration_is_nan = np.where(np.isnan(duration))[0]
        if duration_is_nan.shape[0] >= 1:
            if duration_is_nan[0] <= min_consecutive_points:
                duration[0:duration_is_nan[0]] = np.nan
            if duration_is_nan[-1] >= duration.shape[0] - min_consecutive_points:
                duration[duration_is_nan[-1]:] = np.nan
            # Indexes, where gap between spaces <= min_consecutive_points:
            space_nan = np.where(duration_is_nan[1:] - duration_is_nan[:-1] <= min_consecutive_points)[0]
            for index in space_nan:
                duration[duration_is_nan[index]:duration_is_nan[index + 1]] = np.nan
        df['Duration'] = duration

        # Distance
        cos_angle = (
            sin_lat * sin_lat.shift(1) + cos_lat * cos_lat.shift(1) * np.cos(longitude_rad - longitude_rad.shift(1))
        ).clip(-1, 1)   # rounding errors can create values slightly above 1
        distance = (np.arccos(cos_angle) * EARTH_RADIUS).to_numpy()
        distance[0] = 0
        distance[np.isnan(duration)] = np.nan
        df['Distance'] = distance

        # Speed
        for window in (5, 50):
            duration_rolling_sum = df['Duration'].rolling(window=window, min_periods=min_periods).sum()
            distance_rolling_sum = df['Distance'].rolling(window=window, min_periods=min_periods).sum()
            df[f'Speed_{window}'] = (distance_rolling_sum / duration_rolling_sum * 3600).replace(
                [np.inf, -np.inf], np.nan
            )

    @classmethod
    def import_gpx_file_to_database(cls):
        gpx_ignore_files = set(GPSFilesToIgnore.objects.values_list('filename', flat=True))
        known_files = set(cls.objects.values_list('filename', flat=True))
        # Get all gpxfiles that are not in the database
        gpx_files = []
        seen_files = set()  # the same filename can exist in several folders, but filename is unique in the database
        for folder in GPX_FOLDERS:
            for foldername, subfolders, filenames in os.walk(folder):
                for filename in filenames:
                    if (
                        filename.endswith(".gpx") and
                        filename not in seen_files and
                        filename not in gpx_ignore_files and
                        filename not in known_files and
                        filename not in cls.already_tried_files and  # don't try to read files again and again
                        not filename.startswith("tour_wrong_date")  # date in BT747 gpx files needs to be offset by 1C00
                    ):
                        seen_files.add(filename)
                        gpx_files.append((foldername, filename))

        def to_int_or_none(value):
            return None if np.isnan(value) else int(round(value))

        imported = 0
        for foldername, filename in gpx_files:
            df = cls.read_gpx_file(os.path.join(foldername, filename))
            if df is None or df.shape[0] < 20:
                logger.warning(f"Ignored {0 if df is None else df.shape[0]} points from {filename}")
                cls.already_tried_files.append(filename)
                continue

            alt_adjust_text = cls.adjust_elevation(df)
            cls.calculate_track_values(df)

            # Store the data
            with transaction.atomic():
                track = cls(
                    filename=filename,
                    start_time=df['Timestamp'].iloc[0],
                    end_time=df['Timestamp'].iloc[-1],
                    number_entries=df.shape[0],
                    total_distance_m=int(round(np.nansum(df['Distance']) * 1000)),
                )
                track.save(run_backup=False)
                GPSPoint.objects.bulk_create([
                    GPSPoint(
                        track=track,
                        timestamp=int(row.Times),
                        latitude=round_lat_lon(row.Latitude_deg),
                        longitude=round_lat_lon(row.Longitude_deg),
                        elevation=to_int_or_none(row.Elevation),
                        ele_srtm=to_int_or_none(row.Elevation_srtm),
                        speed=None if np.isnan(row.Speed_5) else float(row.Speed_5),
                    )
                    for row in df.itertuples(index=False)
                ], batch_size=1000)
            imported += 1
            logger.info(f"Loaded {df.shape[0]} points from {filename}{alt_adjust_text}")

        if imported:
            # Only dump the tables once all files are imported
            cls.backup(GPSTrack())
        return bool(imported)


class GPSPoint(models.Model):
    # No separate index for the foreign key: the (track, timestamp) index below covers lookups by track
    track = models.ForeignKey(GPSTrack, on_delete=models.CASCADE, related_name='points', db_index=False)
    # Unix time in seconds (UTC) instead of a DateTimeField: 4 instead of 19 bytes in the table and in the index,
    # and no conversion needed when millions of points are loaded for the plots
    timestamp = models.IntegerField(help_text="Unix time in seconds (UTC), e.g. 1269530756")
    latitude = models.FloatField()
    longitude = models.FloatField()
    elevation = models.IntegerField(null=True, blank=True)
    ele_srtm = models.IntegerField(null=True, blank=True)
    speed = models.FloatField(null=True, blank=True, help_text="Speed in km/h averaged over 5 points")

    table_name = 'GPSPoint'
    fast_dump = True    # used by Backup.dump_database_table, dumpdata takes very long for millions of points

    objects = LatLonManager()
    lat_lon_fields = LAT_LON_FIELDS

    class Meta:
        ordering = ['timestamp', 'track']
        indexes = [
            models.Index(fields=['track', 'timestamp']),
        ]

    def __str__(self):
        return f"Point of {self.track} at {self.datetime} ({self.latitude}, {self.longitude})"

    @property
    def datetime(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self.timestamp, datetime.timezone.utc)

    @staticmethod
    def timestamp_from_dump(value) -> int:
        """ Dumps from before the timestamp was stored as number contain e.g. "2026-08-30T12:10:05Z" """
        if isinstance(value, str):
            value = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
            if value.tzinfo is None:
                value = value.replace(tzinfo=datetime.timezone.utc)
            return int(value.timestamp())
        return value

    # used by Backup.bulk_load_json_dump
    dump_value_converters = {'timestamp': timestamp_from_dump}

    @classmethod
    def load_data(cls):
        # The table has millions of points, loaddata takes very long and locks the database the whole time
        return backup_instance.load_database_dump(cls.table_name, bulk_model=cls)


class NoGoAreas(models.Model):
    name = models.TextField(primary_key=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    radius = models.FloatField()
    auto_whole_world = "Auto whole world"

    table_name = 'NoGoAreas'
    objects = LatLonManager()
    lat_lon_fields = LAT_LON_FIELDS

    def backup(self):
        data_string = ""
        for obj in NoGoAreas.objects.all():
            data_string += f"{obj.name};{obj.latitude};{obj.longitude};{obj.radius};\n"

        backup_instance.backup_table(self.table_name, data_string.encode())

    def save(self, *args, **kwargs):
        self.latitude = round_lat_lon(self.latitude)
        self.longitude = round_lat_lon(self.longitude)
        super().save(*args, **kwargs)
        self.backup()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self.backup()

    @classmethod
    def load_data(cls):
        try:
            NoGoAreas.objects.filter(pk=cls.auto_whole_world).delete()
        except NoGoAreas.DoesNotExist:
            pass
        loaded = backup_instance.load_database_dump(cls.table_name)
        if NoGoAreas.objects.all().count() == 0:
            logger.warning(f"No no-go-area defined, hence will create one for the whole world")
            obj = NoGoAreas(name=cls.auto_whole_world, latitude=0., longitude=0, radius=40000.)
            obj.save()
            loaded = True
        return loaded


class GeoLocateData(models.Model):
    name = models.TextField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    radius = models.FloatField()

    table_name = 'GeoLocateData'
    objects = LatLonManager()
    lat_lon_fields = LAT_LON_FIELDS

    class Meta:
        unique_together = (('name', 'latitude', 'longitude'),)

    @property
    def identifier(self):
        return f"{self.name}_{self.latitude}_{self.longitude}".replace('.', '_').replace(' ', '')

    def backup(self):
        data_string = ""
        for obj in GeoLocateData.objects.all():
            data_string += f"{obj.name};{obj.latitude};{obj.longitude};{obj.radius};\n"

        backup_instance.backup_table(self.table_name, data_string.encode())

    def save(self, *args, run_backup=True, **kwargs):
        self.latitude = round_lat_lon(self.latitude)
        self.longitude = round_lat_lon(self.longitude)
        super().save(*args, **kwargs)
        if run_backup:
            self.backup()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self.backup()

    @classmethod
    def load_data(cls):
        loaded_backup = backup_instance.load_database_dump(cls.table_name)
        if GeoLocateData.objects.all().count() == 0:
            loaded_backup |= backup_instance.load_backup_GeoLocateData_file_based()
        return loaded_backup


class PhotoData(models.Model):
    filename = models.TextField(primary_key=True)
    description = models.TextField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    thumbnail = models.BinaryField()
    # Unix time in seconds (UTC) when the photo was taken, same format as GPSPoint.timestamp
    taken_at = models.IntegerField(null=True, blank=True, help_text="Unix time in seconds (UTC) the photo was taken")

    table_name = 'PhotoData'
    objects = LatLonManager()
    lat_lon_fields = LAT_LON_FIELDS
    # Photos for which no time could be found: don't search again every time the background task runs
    taken_at_not_found = set()
    # Maximum distance in km between the photo and a GPS point to use the time of the GPS point
    taken_at_max_gps_distance = 0.2
    # Maximum time in seconds between the photo time and a GPS point to use the position of the GPS point
    position_max_gps_seconds = 10 * 60

    def __str__(self):
        return self.filename

    @property
    def identifier(self):
        # A unique identifier
        return f"{self.filename}_{self.latitude}_{self.longitude}".replace('.', '_').replace(' ', '')

    @property
    def full_filename(self):
        return photoStorage.full_fillname_or_false(self.filename)

    @property
    def dimensions(self):
        # get the Thumbnail dimensions
        image = Image.open(io.BytesIO(self.thumbnail))
        return {'width': image.width, 'height': image.height}

    def backup(self):
        data_string = ""
        for obj in PhotoData.objects.all():
            data_string += f"{obj.filename};{obj.description};{obj.latitude};{obj.longitude};{obj.taken_at or ''};\n"

        backup_instance.backup_table(self.table_name, data_string.encode())

    def save(self, *args, run_backup=True, **kwargs):
        self.latitude = round_lat_lon(self.latitude)
        self.longitude = round_lat_lon(self.longitude)
        if self.taken_at is None:
            self.taken_at = self.find_taken_at()
        super().save(*args, **kwargs)
        if run_backup:
            self.backup()

    @staticmethod
    def shift_taken_at(taken_at: Union[None, int], shift_hours: float) -> Union[None, int]:
        """ Unix time (UTC) shifted by shift_hours: for cameras whose clock was set to another time zone than the
        one assumed for an EXIF time without zone (settings.TIME_ZONE or the offset in the EXIF) """
        if taken_at is None:
            return None
        return taken_at + round(shift_hours * 3600)

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self.backup()

    @staticmethod
    def exif_taken_at(full_filename: str) -> Union[None, int]:
        """ Returns the time the photo was taken from the EXIF data as unix time.
        If the EXIF data doesn't contain the time zone, the time zone of the settings is assumed """
        try:
            with Image.open(full_filename) as img:
                exif = img.getexif()
                exif_ifd = exif.get_ifd(0x8769)
        except (OSError, ValueError) as e:
            logger.warning(f"Couldn't read EXIF data of {full_filename}: {e}")
            return None
        # DateTimeOriginal, DateTimeDigitized, DateTime
        for time_tag, offset_tag in ((36867, 36881), (36868, 36882), (306, 36880)):
            value = exif_ifd.get(time_tag) or exif.get(time_tag)
            if not value:
                continue
            try:
                taken = datetime.datetime.strptime(str(value).strip('\x00 ')[:19], "%Y:%m:%d %H:%M:%S")
            except ValueError:
                continue
            offset = exif_ifd.get(offset_tag)   # e.g. "+02:00"
            return PhotoData.exif_taken_to_unix(taken, offset)
        return None

    @staticmethod
    def exif_taken_to_unix(taken: datetime.datetime, offset: Union[None, str]) -> int:
        """ Unix time of the EXIF time: if the EXIF data contains the time zone offset (e.g. "+02:00"),
        that is used, otherwise the time zone of the settings is assumed """
        tz = None
        if offset:
            try:
                tz = datetime.datetime.strptime(str(offset).strip('\x00 '), "%z").tzinfo
            except ValueError:
                pass
        if tz is None:
            tz = zoneinfo.ZoneInfo(settings.TIME_ZONE)
        return int(taken.replace(tzinfo=tz).timestamp())

    def gps_taken_at(self) -> Union[None, int]:
        """ Returns the time of the GPS point closest to the photo, if it's closer than taken_at_max_gps_distance.
        If the route passed the place several times, the closest point wins """
        # 1 degree latitude is 111 km
        delta_lat = self.taken_at_max_gps_distance / 111.
        delta_lon = delta_lat / max(0.01, np.cos(np.radians(self.latitude)))
        points = GPSPoint.objects.filter(
            latitude__gte=self.latitude - delta_lat, latitude__lte=self.latitude + delta_lat,
            longitude__gte=self.longitude - delta_lon, longitude__lte=self.longitude + delta_lon,
        ).values_list('latitude', 'longitude', 'timestamp')
        best = None
        for lat, lon, timestamp in points:
            # equirectangular approximation is good enough for 200m
            dist = EARTH_RADIUS * np.hypot(
                np.radians(lat - self.latitude), np.radians(lon - self.longitude) * np.cos(np.radians(self.latitude))
            )
            if dist <= self.taken_at_max_gps_distance and (best is None or dist < best[0]):
                best = (dist, timestamp)
        return None if best is None else int(best[1])

    @classmethod
    def find_position_at(cls, taken_at: int) -> Union[None, Tuple[float, float, int]]:
        """ Position (latitude, longitude) of the GPS point closest in time to taken_at, if it's within
        position_max_gps_seconds. Returns (latitude, longitude, seconds difference) or None.
        The closest point in time is the last point before or the first point after taken_at """
        max_diff = cls.position_max_gps_seconds
        # There is no index on timestamp (the table is huge, only (track, timestamp) is indexed): the points in the
        # time range around taken_at are read directly
        before = GPSPoint.objects.filter(
            timestamp__gte=taken_at - max_diff, timestamp__lte=taken_at).order_by('-timestamp').values_list(
            'latitude', 'longitude', 'timestamp').first()
        after = GPSPoint.objects.filter(
            timestamp__gt=taken_at, timestamp__lte=taken_at + max_diff).order_by('timestamp').values_list(
            'latitude', 'longitude', 'timestamp').first()
        best = None
        for point in (before, after):
            if point is not None:
                diff = abs(point[2] - taken_at)
                if best is None or diff < best[0]:
                    best = (diff, point[0], point[1])
        if best is None:
            return None
        return float(best[1]), float(best[2]), int(best[0])

    def find_taken_at(self) -> Union[None, int]:
        """ Time the photo was taken: from the EXIF data, or if not available, from the closest GPS point """
        if self.filename in self.taken_at_not_found:
            return None
        taken_at = None
        full_filename = self.full_filename
        if full_filename:
            taken_at = self.exif_taken_at(full_filename)
        if taken_at is None:
            taken_at = self.gps_taken_at()
        if taken_at is None:
            self.taken_at_not_found.add(self.filename)
            logger.info(f"No time found for photo {self.filename}")
        return taken_at

    @classmethod
    def fill_taken_at(cls):
        """ Sets taken_at for all photos that don't have it yet, e.g. after the field was added or after an old
        dump was loaded """
        updated = False
        for obj in cls.objects.filter(taken_at__isnull=True).exclude(filename__in=cls.taken_at_not_found):
            taken_at = obj.find_taken_at()
            if taken_at is not None:
                # update instead of save: don't create a backup for each photo
                cls.objects.filter(pk=obj.pk).update(taken_at=taken_at)
                updated = True
        if updated:
            cls().backup()

    @classmethod
    def load_data(cls):
        loaded = backup_instance.load_database_dump(cls.table_name)
        cls.store_files_in_static_folder()
        cls.fill_taken_at()
        return loaded

    @classmethod
    def store_files_in_static_folder(cls):
        # Link all the used photos into the static folder
        if settings.DEBUG:
            image_folder = os.path.join(settings.STATICFILES_DIRS[0], 'images')
        else:
            image_folder = os.path.join(settings.STATIC_ROOT, 'images')
        if not settings.DEBUG and not os.path.isdir(image_folder):
            # Create folder, if necessary
            os.mkdir(image_folder)
        for obj in PhotoData.objects.all():
            static_link = os.path.join(image_folder, obj.filename)
            if not os.path.isfile(static_link) and obj.full_filename:
                # a broken link will also enter here, but will raise a FileExistsError
                try:
                    os.symlink(obj.full_filename, static_link)
                except FileExistsError:
                    os.unlink(static_link)
                    os.symlink(obj.full_filename, static_link)
