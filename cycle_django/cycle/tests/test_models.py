import datetime
from django.db import connection, transaction
from django.test import TestCase
from unittest.mock import MagicMock, patch

from cycle.models import convert_to_str_hours, CycleRides, LAT_LON_DECIMALS, GPSPoint, NoGoAreas, GeoLocateData, PhotoData, GPSTrack


class TestConvertToStrHours(TestCase):

    def test_int_to_str(self):
        value = convert_to_str_hours(912345)

        self.assertEqual("253:25:45", value)

    def test_datetime_to_str(self):
        value = convert_to_str_hours(datetime.timedelta(days=7, seconds=3642))

        self.assertEqual("169:00:42", value)

    def test_float_to_str(self):
        value = convert_to_str_hours(912345.12)

        self.assertEqual("253:25:45", value)

    def test_None_to_str(self):
        value = convert_to_str_hours(None)

        self.assertIsNone(value)

    def test_fail(self):
        with self.assertRaises(ValueError) as test:
            convert_to_str_hours(MagicMock())

        self.assertEqual("Got MagicMock instead of int or timedelta", str(test.exception))


"""class TestCycleRides(TestCase):

    def setUp(self) -> None:
        super().setUp()

        #CycleRides.objects.create(date="2023-06-17", daykm=12.34, dayseconds=2345, totalkm=34.5, totalseconds=4567)

    @patch("cycle.backup.backup_db")
    def test_save(self, _backup_db):
        obj = CycleRides.objects[0]
        obj.save()

        _backup_db.assert_called_once_with()"""

class TestLatLonPrecision(TestCase):
    """ Latitude and longitude of GPSPoint, PhotoData, GeoLocateData and NoGoAreas are saved rounded to the same
    global precision LAT_LON_DECIMALS (also via objects.create and bulk_create) """

    def test_global_precision(self):
        self.assertEqual(LAT_LON_DECIMALS, 6)

    def test_nogo_areas_rounded(self):
        obj = NoGoAreas.objects.create(name="Area", latitude=50.123456789, longitude=8.987654321, radius=1.0)
        self.assertEqual(50.123457, obj.latitude)
        self.assertEqual(8.987654, obj.longitude)
        obj.refresh_from_db()
        self.assertEqual((50.123457, 8.987654), (obj.latitude, obj.longitude))
        obj.latitude = 51.11111111111
        obj.save()
        obj.refresh_from_db()
        self.assertEqual(51.111111, obj.latitude)

    def test_geolocate_data_rounded(self):
        obj = GeoLocateData.objects.create(name="Place", latitude=50.123456789, longitude=8.987654321, radius=1.0)
        self.assertEqual(50.123457, obj.latitude)
        self.assertEqual(8.987654, obj.longitude)
        obj.refresh_from_db()
        self.assertEqual((50.123457, 8.987654), (obj.latitude, obj.longitude))
        obj.latitude = -51.1111111111
        obj.save()
        obj.refresh_from_db()
        self.assertEqual(-51.111111, obj.latitude)

    @patch('cycle.models.backup_instance.backup_table', MagicMock())
    def test_photo_data_rounded(self):
        obj = PhotoData.objects.create(
            filename="photo.jpg", description="", latitude=50.123456789, longitude=8.987654321, thumbnail=b''
        )
        obj.refresh_from_db()
        self.assertEqual((50.123457, 8.987654), (obj.latitude, obj.longitude))

    @patch('cycle.models.GPSTrack.backup', MagicMock())
    def test_gps_point_rounded(self):
        import datetime
        track = GPSTrack.objects.create(
            filename="t.gpx",
            start_time=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 1, 1, 1, 0, tzinfo=datetime.timezone.utc),
            number_entries=2, total_distance_m=0,
        )
        GPSPoint.objects.create(track=track, timestamp=1, latitude=50.123456789, longitude=8.987654321)
        p = GPSPoint.objects.get(track=track, timestamp=1)
        self.assertEqual((50.123457, 8.987654), (p.latitude, p.longitude))
        GPSPoint.objects.bulk_create([
            GPSPoint(track=track, timestamp=2, latitude=50.123456789, longitude=8.987654321)
        ])
        p = GPSPoint.objects.get(track=track, timestamp=2)
        self.assertEqual((50.123457, 8.987654), (p.latitude, p.longitude))
