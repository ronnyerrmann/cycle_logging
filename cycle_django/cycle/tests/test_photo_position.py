import datetime
from unittest.mock import patch, MagicMock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from cycle.models import GPSTrack, GPSPoint, PhotoData


_backup_patcher = None


def setUpModule():
    # Saving tracks/points writes backups to the backup folder: don't touch the real backups in tests
    global _backup_patcher
    _backup_patcher = patch('cycle.models.backup_instance.backup_table', MagicMock())
    _backup_patcher.start()


def tearDownModule():
    _backup_patcher.stop()


class TestFindPositionAt(TestCase):
    """ PhotoData.find_position_at: the GPS point closest in time, within position_max_gps_seconds """

    @classmethod
    def setUpTestData(cls):
        cls.track = GPSTrack.objects.create(
            filename='test.gpx',
            start_time=datetime.datetime(2026, 1, 1, 10, 0, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 1, 1, 10, 30, tzinfo=datetime.timezone.utc),
            number_entries=4, total_distance_m=1000,
        )
        # Timestamps in Unix seconds: 10:00:00, 10:05:00, 10:10:00, 10:30:00 UTC -> with gaps
        cls.t0 = 1767261600
        cls.points = []
        for i, offset in enumerate((0, 300, 600, 1800)):
            cls.points.append(GPSPoint.objects.create(
                track=cls.track, timestamp=cls.t0 + offset, latitude=10 + i * 0.1, longitude=20 + i * 0.1,
            ))

    def test_exact_timestamp(self):
        self.assertEqual(PhotoData.find_position_at(self.t0), (10.0, 20.0, 0))

    def test_closest_before_and_after(self):
        # 10:01:00 is 60 s after the first point and 240 s before the second
        self.assertEqual(PhotoData.find_position_at(self.t0 + 60), (10.0, 20.0, 60))
        # 10:04:00 is 240 s after the first point and 60 s before the second
        self.assertEqual(PhotoData.find_position_at(self.t0 + 240), (10.1, 20.1, 60))
        # 10:05:00 is exactly the second point
        self.assertEqual(PhotoData.find_position_at(self.t0 + 300), (10.1, 20.1, 0))

    def test_within_10_minutes_limit(self):
        # 10:15:00: 300 s from 10:10, 900 s from 10:30
        self.assertEqual(PhotoData.find_position_at(self.t0 + 900), (10.2, 20.2, 300))
        # 10:09:00: 240 s after the 10:05 point, 60 s before the 10:10 point -> the later one
        self.assertEqual(PhotoData.find_position_at(self.t0 + 540), (10.2, 20.2, 60))

    def test_nothing_within_10_minutes(self):
        # 10:15:00 + 31 min is more than 10 min after the last point
        self.assertIsNone(PhotoData.find_position_at(self.t0 + 1800 + 601))
        # 10:00 - 10 min - 1 s is before the first point
        self.assertIsNone(PhotoData.find_position_at(self.t0 - 601))

    def test_exactly_at_limit(self):
        self.assertEqual(PhotoData.find_position_at(self.t0 - 600), (10.0, 20.0, 600))
        self.assertIsNone(PhotoData.find_position_at(self.t0 + 1800 + 600 + 1))


class TestPhotoPositionView(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser('admin', 'admin@example.com', 'pw')
        cls.user = User.objects.create_user('user', 'user@example.com', 'pw')
        cls.track = GPSTrack.objects.create(
            filename='test.gpx',
            start_time=datetime.datetime(2026, 1, 1, 10, 0, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 1, 1, 10, 30, tzinfo=datetime.timezone.utc),
            number_entries=1, total_distance_m=0,
        )
        cls.t0 = 1767261600     # 2026-01-01 10:00:00 UTC
        GPSPoint.objects.create(track=cls.track, timestamp=cls.t0 + 120, latitude=51.5, longitude=-0.1)
        cls.url = reverse('photo_position')

    def test_requires_superuser(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url, {'filename': 'IMG_0001.jpg'})
        self.assertEqual(response.status_code, 403)

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/photos/IMG_0001.jpg')
    @patch('cycle.models.PhotoData.exif_taken_at', return_value=1767261700)     # 100 s after the GPS point
    def test_found(self, _exif, _full):
        self.client.force_login(self.admin)
        response = self.client.get(self.url, {'filename': 'IMG_0001.jpg'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['found'])
        self.assertEqual((data['lat'], data['lon'], data['seconds']), (51.5, -0.1, 20))
        self.assertIn('from photo time', data['message'])

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/photos/IMG_0001.jpg')
    @patch('cycle.models.PhotoData.exif_taken_at', return_value=1767261600 + 3600)   # 1 hour later
    def test_no_gps_within_10_minutes(self, _exif, _full):
        self.client.force_login(self.admin)
        data = self.client.get(self.url, {'filename': 'IMG_0001.jpg'}).json()
        self.assertFalse(data['found'])
        self.assertIn('10 minutes', data['message'])

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/photos/IMG_0001.jpg')
    @patch('cycle.models.PhotoData.exif_taken_at', return_value=None)
    def test_no_exif_time(self, _exif, _full):
        self.client.force_login(self.admin)
        data = self.client.get(self.url, {'filename': 'IMG_0001.jpg'}).json()
        self.assertFalse(data['found'])
        self.assertIn('EXIF', data['message'])

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/photos/IMG_0001.jpg')
    @patch('cycle.models.PhotoData.exif_taken_at', return_value=1767261600)   # exactly the GPS point
    def test_hours_shift_whole_hour(self, _exif, _full):
        # 1 hour later there is no GPS point within 10 minutes
        self.client.force_login(self.admin)
        data = self.client.get(self.url, {'filename': 'IMG_0001.jpg', 'hours': '1'}).json()
        self.assertFalse(data['found'])
        self.assertEqual(data['taken_at'], 1767261600 + 3600)

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/photos/IMG_0001.jpg')
    @patch('cycle.models.PhotoData.exif_taken_at', return_value=1767261600 + 150)   # 30 s after the GPS point
    def test_hours_shift_fraction_moves_position(self, _exif, _full):
        # 0.01 h = 36 s: t0 + 150 s shifted by -0.01 h is t0 + 114 s, 6 s before the GPS point
        self.client.force_login(self.admin)
        data = self.client.get(self.url, {'filename': 'IMG_0001.jpg', 'hours': '-0.01'}).json()
        self.assertTrue(data['found'])
        self.assertEqual((data['lat'], data['lon'], data['seconds']), (51.5, -0.1, 6))
        self.assertEqual(data['taken_at'], self.t0 + 114)

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/photos/IMG_0001.jpg')
    @patch('cycle.models.PhotoData.exif_taken_at', return_value=1767261600)
    def test_invalid_hours_ignored(self, _exif, _full):
        self.client.force_login(self.admin)
        for value in ('abc', 'nan', 'inf'):
            data = self.client.get(self.url, {'filename': 'IMG_0001.jpg', 'hours': value}).json()
            self.assertTrue(data['found'], value)
            self.assertEqual(data['taken_at'], 1767261600)

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value=False)
    def test_file_not_found(self, _full):
        self.client.force_login(self.admin)
        data = self.client.get(self.url, {'filename': 'IMG_1234.jpg'}).json()
        self.assertFalse(data['found'])
        self.assertIn('not found', data['message'])

    def test_short_filename(self):
        self.client.force_login(self.admin)
        data = self.client.get(self.url, {'filename': 'abc'}).json()
        self.assertFalse(data['found'])
        self.assertEqual(data['message'], '')
