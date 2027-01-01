import datetime
import io
import json
import os
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from PIL import Image

import cycle.views as views
from cycle.models import (
    Bicycles, CycleRides, CycleWeeklySummary, CycleMonthlySummary, CycleYearlySummary, GeoLocateData, GPSPoint, GPSTrack,
    NoGoAreas, PhotoData,
)
from cycle.views import shown_area


_backup_patcher = None


def setUpModule():
    # Saving models in tests writes (real) backups: don't touch the backup folder
    global _backup_patcher
    _backup_patcher = patch('cycle.models.backup_instance.backup_table', MagicMock())
    _backup_patcher.start()


def tearDownModule():
    _backup_patcher.stop()


# ---------------------------------------------------------------------------------------------------------------------
# shown_area
# ---------------------------------------------------------------------------------------------------------------------

class TestShownArea(SimpleTestCase):
    def test_equator(self):
        south, north, west, east = shown_area({'zoom': 10, 'cenLat': 0, 'cenLng': 20})
        self.assertLess(west, 20)
        self.assertGreater(east, 20)
        self.assertAlmostEqual(east - west, north - south)

    def test_same_longitude_bounds_in_both_hemispheres(self):
        for latitude in (-60, 60):
            with self.subTest(latitude=latitude):
                south, north, west, east = shown_area({'zoom': 10, 'cenLat': latitude, 'cenLng': 20})
                self.assertLess(west, 20)
                self.assertGreater(east, 20)
                self.assertAlmostEqual(east - west, 2 * (north - south))

    def test_centred_on_coordinates(self):
        south, north, west, east = shown_area({'zoom': 12, 'cenLat': 50.5, 'cenLng': 8.5})
        self.assertAlmostEqual(50.5, 0.5 * (south + north))
        self.assertAlmostEqual(8.5, 0.5 * (west + east))
        # Order is [south, north, west, east]
        self.assertLess(south, north)
        self.assertLess(west, east)

    def test_higher_zoom_smaller_area(self):
        results = []
        for zoom in (0, 5, 10, 15):
            south, north, west, east = shown_area({'zoom': zoom, 'cenLat': 0, 'cenLng': 0})
            results.append(north - south)
        self.assertEqual(results, sorted(results, reverse=True))
        self.assertGreater(results[-1], 0)

    def test_degrees_conversion(self):
        # At zoom 9.5 delta_lat = 0.5 degrees
        south, north, west, east = shown_area({'zoom': 9.5, 'cenLat': 0, 'cenLng': 0})
        self.assertAlmostEqual(-0.5, south)
        self.assertAlmostEqual(0.5, north)
        self.assertAlmostEqual(-0.5, west)
        self.assertAlmostEqual(0.5, east)

    def test_longitude_delta_grows_with_latitude(self):
        def lon(delta_lat):
            south, north, west, east = shown_area({'zoom': 10, 'cenLat': 0, 'cenLng': 0})
            return east - west
        south_60, north_60, west_60, east_60 = shown_area({'zoom': 10, 'cenLat': 60, 'cenLng': 0})
        south_0, north_0, west_0, east_0 = shown_area({'zoom': 10, 'cenLat': 0, 'cenLng': 0})
        self.assertAlmostEqual(2 * (east_0 - west_0), east_60 - west_60)


# ---------------------------------------------------------------------------------------------------------------------
# plot_div
# ---------------------------------------------------------------------------------------------------------------------

class TestPlotDiv(SimpleTestCase):

    def test_html_contains_figure_and_config(self):
        import plotly.graph_objects as go
        fig = go.Figure(go.Scatter(x=[1, 2], y=[3, 4]))
        html = views.plot_div(fig)
        self.assertIn("plotly", html.lower())
        self.assertIn("450px", html)
        self.assertIn("responsive", html)

    def test_colorbar_title_wrapped_at_spaces(self):
        import plotly.graph_objects as go
        fig = go.Figure(go.Scatter(x=[1, 2], y=[3, 4], marker=dict(color=[1, 2], coloraxis="coloraxis")))
        fig.update_layout(coloraxis_colorbar_title_text="Speed in km per hour")
        html = views.plot_div(fig)
        self.assertIn("Speed\\u003cbr\\u003ein\\u003cbr\\u003ekm\\u003cbr\\u003eper\\u003cbr\\u003ehour", html)
        self.assertNotIn("Speed in km per hour", html)

    def test_left_margin_defaulted(self):
        import plotly.graph_objects as go
        fig = go.Figure(go.Scatter(x=[1], y=[2]))
        views.plot_div(fig)
        self.assertEqual(0, fig.layout.margin.l)


# ---------------------------------------------------------------------------------------------------------------------
# get_tile_dynamic_ranges
# ---------------------------------------------------------------------------------------------------------------------

class TestGetTileDynamicRanges(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tiles_root = os.path.join(self.tmp.name, "tiles")

    def _make_range(self, name, zooms):
        for zoom in zooms:
            os.makedirs(os.path.join(self.tiles_root, name, str(zoom)), exist_ok=True)

    def test_no_tiles_folder(self):
        with patch.object(views, "TILES_FOLDERS", [os.path.join(self.tmp.name, "missing")]):
            self.assertEqual([], views.get_tile_dynamic_ranges())

    def test_finds_ranges_and_zooms(self):
        self._make_range("srtm_-10_5", [10, 12, 11])
        self._make_range("srtm_0_100", [5, 15])
        # ignored: non-dir, folder without two min/max parts, non numeric zoom dirs
        with open(os.path.join(self.tiles_root, "afile.txt"), "w") as f:
            f.write("x")
        os.makedirs(os.path.join(self.tiles_root, "no_bounds"))
        os.makedirs(os.path.join(self.tiles_root, "bounds_1_2", "notazoom"))
        with patch.object(views, "TILES_FOLDERS", [self.tiles_root]):
            with patch.object(views.settings, "DEBUG", False):
                ranges = views.get_tile_dynamic_ranges()
        self.assertEqual(2, len(ranges))
        first, second = ranges
        self.assertEqual((-10, 5), (first["elevation_min"], first["elevation_max"]))
        self.assertEqual((10, 12), (first["zoom_min"], first["zoom_max"]))
        self.assertEqual((0, 100), (second["elevation_min"], second["elevation_max"]))
        self.assertEqual((5, 15), (second["zoom_min"], second["zoom_max"]))
        self.assertEqual(os.path.join(self.tiles_root, "srtm_-10_5"), first["folder_name"])

    def test_sorted_by_elevation(self):
        self._make_range("srtm_100_200", [5])
        self._make_range("srtm_0_50", [5])
        self._make_range("srtm_50_100", [5])
        with patch.object(views, "TILES_FOLDERS", [self.tiles_root]), \
                patch.object(views.settings, "DEBUG", False):
            ranges = views.get_tile_dynamic_ranges()
        self.assertEqual([0, 50, 100], [r["elevation_min"] for r in ranges])

    def test_debug_uses_static_folder_name(self):
        self._make_range("srtm_0_100", [5])
        with patch.object(views, "TILES_FOLDERS", [self.tiles_root]), \
                patch.object(views.settings, "DEBUG", True), \
                patch.object(views.settings, "STATICFILES_DIRS", ["/some/path/static_dir"]):
            ranges = views.get_tile_dynamic_ranges()
        self.assertEqual(1, len(ranges))
        self.assertEqual("/static_dir/tiles/srtm_0_100", ranges[0]["folder_name"])

    def test_range_without_zoom_folders_ignored(self):
        os.makedirs(os.path.join(self.tiles_root, "srtm_0_100"))
        with patch.object(views, "TILES_FOLDERS", [self.tiles_root]), \
                patch.object(views.settings, "DEBUG", False):
            self.assertEqual([], views.get_tile_dynamic_ranges())


# ---------------------------------------------------------------------------------------------------------------------
# read_GpsDateRangeForm
# ---------------------------------------------------------------------------------------------------------------------

class TestReadGpsDateRangeForm(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.factory = RequestFactory()
        cls.track = GPSTrack.objects.create(
            filename="t.gpx",
            start_time=datetime.datetime(2026, 3, 10, 10, 0, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 3, 10, 12, 0, tzinfo=datetime.timezone.utc),
            number_entries=1, total_distance_m=100,
        )

    def _request(self, params):
        return self.factory.get("/", params)

    def test_empty_get(self):
        form, gps, coords, initial = views.read_GpsDateRangeForm(self._request({}))
        self.assertTrue(form.is_valid())
        self.assertIsNone(gps)
        self.assertIsNone(coords)
        self.assertEqual({'use_date': True}, initial)

    def test_date_range_selects_overlapping_tracks(self):
        form, gps, coords, initial = views.read_GpsDateRangeForm(self._request({
            'begin_date': '2026-03-10', 'end_date': '2026-03-10', 'use_date': 'on',
        }))
        self.assertTrue(form.is_valid())
        self.assertEqual([self.track], list(gps))
        self.assertIsNone(coords)
        self.assertEqual(datetime.date(2026, 3, 10), initial['begin_date'])
        self.assertEqual(datetime.date(2026, 3, 10), initial['end_date'])

    def test_date_range_excludes_other_day(self):
        form, gps, coords, initial = views.read_GpsDateRangeForm(self._request({
            'begin_date': '2026-03-11', 'end_date': '2026-03-12', 'use_date': 'on',
        }))
        self.assertEqual(0, gps.count())

    def test_date_range_ignored_without_use_date(self):
        form, gps, coords, initial = views.read_GpsDateRangeForm(self._request({
            'begin_date': '2026-03-10', 'end_date': '2026-03-10',
        }))
        self.assertIsNone(gps)
        self.assertNotIn('begin_date', initial)

    def test_coordinates_parsed(self):
        form, gps, coords, initial = views.read_GpsDateRangeForm(self._request({
            'zoom': '11', 'cenLat': '50.5', 'cenLng': '-1.2',
        }))
        self.assertTrue(form.is_valid())
        self.assertEqual({'zoom': 11, 'cenLat': 50.5, 'cenLng': -1.2}, coords)
        self.assertIsNone(gps)

    def test_invalid_form(self):
        form, gps, coords, initial = views.read_GpsDateRangeForm(self._request({'begin_date': 'not-a-date'}))
        self.assertFalse(form.is_valid())
        self.assertIsNone(gps)
        self.assertIsNone(coords)


# ---------------------------------------------------------------------------------------------------------------------
# analyse_gps_data_sets
# ---------------------------------------------------------------------------------------------------------------------

def make_track(filename, start, points, end=None):
    """ points: list of (offset_seconds, lat, lon) """
    start = start.replace(tzinfo=datetime.timezone.utc)
    end = (end or start + datetime.timedelta(seconds=max(p[0] for p in points) + 1)).replace(tzinfo=datetime.timezone.utc)
    track = GPSTrack.objects.create(
        filename=filename, start_time=start, end_time=end, number_entries=len(points), total_distance_m=100,
    )
    base = int(start.timestamp())
    for offset, lat, lon in points:
        GPSPoint.objects.create(track=track, timestamp=base + offset, latitude=lat, longitude=lon, elevation=10)
    return track


class TestAnalyseGpsDataSets(TestCase):

    @classmethod
    def setUpTestData(cls):
        base_time = datetime.datetime(2026, 4, 1, 8, 0)
        # A track of 40 points heading east every 10 s; starts at 8:00
        cls.track = make_track(
            "a.gpx", base_time,
            [(i * 10, 50.0 + i * 0.0001, 8.0 + i * 0.0001) for i in range(40)]
        )
        cls.track2 = make_track(
            "b.gpx", base_time + datetime.timedelta(days=1),
            [(i * 10, 60.0 + i * 0.0001, 10.0 + i * 0.0001) for i in range(15)]
        )

    def test_empty_input(self):
        self.assertEqual({}, views.analyse_gps_data_sets([]))
        self.assertEqual({}, views.analyse_gps_data_sets(GPSTrack.objects.none()))

    def test_basic_track_analysis(self):
        context = views.analyse_gps_data_sets([self.track], plot_graphs=False)
        self.assertIsNone(context['gps'])
        self.assertEqual(1, len(context['individual_gps_list']))
        entry = context['individual_gps_list'][0]
        self.assertEqual('a.gpx', entry['filename'])
        self.assertGreater(entry['Distance'], 0)
        self.assertGreater(entry['Duration'], 0)
        self.assertGreater(entry['Speed'], 0)
        # Positions for each point (rounded to 6 decimals)
        positions = json.loads(context['gps_positions'])
        self.assertEqual(1, len(positions))
        self.assertGreater(len(positions[0]), 10)
        self.assertEqual(1, context['settings']['slice'])
        self.assertIn('center', context)
        self.assertIn('zoom', context)
        self.assertEqual(4, len(context['min_max_coords']))
        self.assertNotIn('plot_div', context)

    def test_plot_graphs_creates_plot(self):
        context = views.analyse_gps_data_sets([self.track])
        self.assertIn('plot_div', context)
        self.assertIn('plotly', context['plot_div'].lower())

    def test_queryset_input(self):
        context = views.analyse_gps_data_sets(GPSTrack.objects.filter(pk=self.track.pk), plot_graphs=False)
        self.assertEqual(1, len(context['individual_gps_list']))

    def test_tracks_with_less_than_10_points_skipped(self):
        short = make_track("short.gpx", datetime.datetime(2026, 4, 3, 8, 0),
                           [(i * 10, 50.0, 8.0) for i in range(5)])
        self.assertEqual({'gps': None}, views.analyse_gps_data_sets([short], plot_graphs=False))

    def test_coords_filter_tracks_in_area(self):
        coords = {'zoom': 12, 'cenLat': 50.0, 'cenLng': 8.0}
        context = views.analyse_gps_data_sets([self.track, self.track2], coords=coords, plot_graphs=False)
        self.assertEqual(['a.gpx'], [e['filename'] for e in context['individual_gps_list']])

    def test_coords_with_no_tracks_in_area(self):
        coords = {'zoom': 5, 'cenLat': -30.0, 'cenLng': -100.0}
        self.assertEqual({'gps': None}, views.analyse_gps_data_sets([self.track], coords=coords, plot_graphs=False))

    def test_admin_ignores_no_go_areas(self):
        # A NoGoArea covering the whole track
        NoGoAreas.objects.create(name="nogo", latitude=50.0, longitude=8.0, radius=1000)
        self.assertEqual({'gps': None}, views.analyse_gps_data_sets([self.track], plot_graphs=False))
        context = views.analyse_gps_data_sets([self.track], plot_graphs=False, admin=True)
        self.assertEqual(1, len(context['individual_gps_list']))

    def test_geolocate_place_is_annotated(self):
        GeoLocateData.objects.create(name="Town", latitude=50.002, longitude=8.002, radius=1)
        GeoLocateData.objects.create(name="Far away", latitude=10, longitude=10, radius=1)
        context = views.analyse_gps_data_sets([self.track])
        self.assertIn("Town", context['plot_div'])
        self.assertNotIn("Far away", context['plot_div'])

    def test_slice_for_many_tracks(self):
        tracks = [self.track]
        for i in range(25):
            tracks.append(make_track(f"m{i}.gpx", datetime.datetime(2026, 4, 5, 8, 0),
                                     [(j * 10, 50.0 + j * 0.0001, 8.0) for j in range(12)]))
        context = views.analyse_gps_data_sets(tracks, plot_graphs=False)
        self.assertGreater(context['settings']['slice'], 1)

    def test_altitude_srtm_nan_replaced(self):
        track = make_track("s.gpx", datetime.datetime(2026, 4, 6, 8, 0),
                           [(i * 10, 50.0 + i * 0.0001, 8.0) for i in range(12)])
        GPSPoint.objects.filter(track=track).update(ele_srtm=None)
        context = views.analyse_gps_data_sets([track], plot_graphs=False)
        self.assertEqual(1, len(context['individual_gps_list']))

    def test_pause_shortens_duration(self):
        # 20 points with a 10 minute gap in the middle -> the paused part is excluded
        points = [(i * 10, 50.0 + i * 0.0001, 8.0) for i in range(20)] + \
                 [(600 + i * 10, 50.01 + i * 0.0001, 8.0) for i in range(20)]
        track = make_track("pause.gpx", datetime.datetime(2026, 4, 7, 8, 0), points)
        context = views.analyse_gps_data_sets([track], plot_graphs=False)
        self.assertIn('individual_gps_list', context)
        entry = context['individual_gps_list'][0]
        self.assertLess(entry['Duration'], 590)     # would be ~690 s including the pause
        self.assertGreater(entry['Duration'], 0)


# ---------------------------------------------------------------------------------------------------------------------
# photo_context
# ---------------------------------------------------------------------------------------------------------------------

_thumb_cache = {}


def jpeg_bytes(width=1, height=1):
    key = (width, height)
    if key not in _thumb_cache:
        buf = io.BytesIO()
        Image.new("RGB", (width, height)).save(buf, format="JPEG")
        _thumb_cache[key] = buf.getvalue()
    return _thumb_cache[key]


def make_photo(filename, lat, lon, taken_at=None, description="", thumbnail=None):
    return PhotoData.objects.create(
        filename=filename, description=description, latitude=lat, longitude=lon,
        thumbnail=thumbnail if thumbnail is not None else jpeg_bytes(), taken_at=taken_at,
    )


class TestPhotoContext(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.t1 = 1767261600    # 2026-01-01 10:00:00 UTC
        cls.p1 = make_photo("p1.jpg", 50.1, 8.1, taken_at=cls.t1)
        cls.p2 = make_photo("p2.jpg", 50.2, 8.2, taken_at=cls.t1 + 100)
        cls.p3 = make_photo("p3.jpg", 50.3, 8.3, taken_at=None)
        PhotoData.objects.filter(pk='p3.jpg').update(taken_at=None)  # save() tries to fill it from GPS
        cls.away = make_photo("away.jpg", 10.0, 10.0, taken_at=cls.t1)

    def test_no_coords_and_no_bounds(self):
        self.assertEqual({}, views.photo_context({}, None, {}))

    def test_uses_min_max_coords(self):
        context = {'min_max_coords': [50.05, 50.15, 8.05, 8.15]}
        result = views.photo_context(context, None, {})
        names = [p.filename for p in result['photo_data']]
        # p1 is in the box, p2/p3 are outside (lat 50.2/50.3)
        self.assertEqual(['p1.jpg'], names)
        viewer = result['photo_viewer_data']
        self.assertEqual(1, len(viewer))
        self.assertEqual({'f': 'p1.jpg', 'd': '', 'lat': 50.1, 'lon': 8.1, 't': self.t1, 'w': 1, 'h': 1}, viewer[0])

    def test_photos_without_time_sorted_last(self):
        context = {'min_max_coords': [50.0, 50.4, 8.0, 8.4]}
        names = [p.filename for p in views.photo_context(context, None, {})['photo_data']]
        self.assertEqual(['p1.jpg', 'p2.jpg', 'p3.jpg'], names)
        # p3 has taken_at None -> last
        self.assertIsNone(views.photo_context(context, None, {})['photo_data'][-1].taken_at)

    def test_coords_shown_area(self):
        # A small area around p1 only
        coords = {'zoom': 17, 'cenLat': 50.1, 'cenLng': 8.1}
        result = views.photo_context({}, coords, {})
        self.assertEqual(['p1.jpg'], [p.filename for p in result['photo_data']])

    def test_date_range_filters_photos(self):
        context = {'min_max_coords': [50.0, 50.4, 8.0, 8.4]}
        initial = {'begin_date': datetime.date(2026, 1, 1), 'end_date': datetime.date(2026, 1, 1)}
        names = [p.filename for p in views.photo_context(context, None, initial)['photo_data']]
        # All on that day; p3 without time is excluded (taken_at cannot match a date filter)
        self.assertEqual(['p1.jpg', 'p2.jpg', 'p3.jpg'], names)
        # A different day: only the photo without time is still selected (only selected by position)
        initial = {'begin_date': datetime.date(2026, 1, 2), 'end_date': datetime.date(2026, 1, 2)}
        self.assertEqual(['p3.jpg'], [p.filename for p in views.photo_context(context, None, initial)['photo_data']])

    def test_datetime_range_and_day_boundaries(self):
        context = {'min_max_coords': [50.0, 50.4, 8.0, 8.4]}
        initial = {
            'begin_date': datetime.datetime(2026, 1, 1, 9),
            'end_date': datetime.datetime(2026, 1, 1, 11),
        }
        # End date is inclusive of the whole day
        names = [p.filename for p in views.photo_context(context, None, initial)['photo_data']]
        self.assertEqual(['p1.jpg', 'p2.jpg', 'p3.jpg'], names)

    def test_no_photos_found(self):
        context = {'min_max_coords': [-10, -5, -10, -5]}
        self.assertEqual({}, views.photo_context(context, None, {}))

    def test_thumb_dimensions_read_once(self):
        PhotoData.objects.filter(pk='p1.jpg').update(thumbnail=jpeg_bytes(20, 10))
        context = {'min_max_coords': [50.05, 50.15, 8.05, 8.15]}
        result = views.photo_context(context, None, {})
        self.assertEqual(1, len(result['photo_data']))
        self.assertEqual({'width': 20, 'height': 10}, result['photo_data'][0].thumb_dimensions)
        self.assertEqual(20, result['photo_viewer_data'][0]['w'])
        self.assertEqual(10, result['photo_viewer_data'][0]['h'])


# ---------------------------------------------------------------------------------------------------------------------
# Simple views
# ---------------------------------------------------------------------------------------------------------------------

class TestIndexView(TestCase):

    def test_empty_database(self):
        response = self.client.get(reverse('index'))
        self.assertEqual(200, response.status_code)
        self.assertIsNone(response.context['start_date'])
        self.assertIsNone(response.context['end_date'])
        self.assertEqual(0, response.context['number_of_days'])
        self.assertEqual(0, response.context['number_of_gps_files'])

    def test_with_data(self):
        CycleWeeklySummary.objects.all().delete()
        CycleMonthlySummary.objects.all().delete()
        CycleYearlySummary.objects.all().delete()
        bicycle = Bicycles.objects.create(description="bike")
        for day in (1, 2):
            CycleRides.objects.create(
                date=datetime.date(2026, 5, day), distance=10.0, duration=datetime.timedelta(hours=1),
                totaldistance=100.0, totalduration=datetime.timedelta(hours=10), bicycle=bicycle,
            )
        # CycleRides.save() marks and updates the summary rows, so create them after the rides
        n_rides = CycleRides.objects.count()
        CycleWeeklySummary.objects.update_or_create(date=datetime.date(2026, 5, 4), defaults={'distance': 10})
        CycleMonthlySummary.objects.update_or_create(date=datetime.date(2026, 5, 1), defaults={'distance': 10})
        CycleYearlySummary.objects.update_or_create(date=datetime.date(2026, 1, 1), defaults={'distance': 10})
        GPSTrack.objects.create(filename="x.gpx",
                                start_time=datetime.datetime(2026, 5, 1, tzinfo=datetime.timezone.utc),
                                end_time=datetime.datetime(2026, 5, 1, 1, tzinfo=datetime.timezone.utc),
                                number_entries=1, total_distance_m=1)
        response = self.client.get(reverse('index'))
        self.assertEqual(200, response.status_code)
        ctx = response.context
        self.assertEqual('2026-05-01', ctx['start_date'])
        self.assertEqual('2026-05-02', ctx['end_date'])
        self.assertEqual(n_rides, ctx['number_of_days'])
        self.assertEqual(2, n_rides)
        self.assertEqual(CycleWeeklySummary.objects.count(), ctx['number_of_weeks'])
        self.assertEqual(CycleMonthlySummary.objects.count(), ctx['number_of_months'])
        self.assertEqual(CycleYearlySummary.objects.count(), ctx['number_of_years'])
        self.assertEqual(1, ctx['number_of_gps_files'])


class TestThumbnailView(TestCase):

    @classmethod
    def setUpTestData(cls):
        make_photo("thumb.jpg", 50.0, 8.0, thumbnail=b"\xff\xd8thumbdata")

    def test_returns_thumbnail_with_cache_header(self):
        response = self.client.get(reverse('thumbnail', args=['thumb.jpg']))
        self.assertEqual(200, response.status_code)
        self.assertEqual('image/jpeg', response['Content-Type'])
        self.assertEqual(b"\xff\xd8thumbdata", response.content)
        self.assertIn('max-age=86400', response['Cache-Control'])
        self.assertIn('public', response['Cache-Control'])

    def test_unknown_photo_404(self):
        response = self.client.get(reverse('thumbnail', args=['missing.jpg']))
        self.assertEqual(404, response.status_code)


class TestGPSDataListView(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.track = GPSTrack.objects.create(
            filename="list.gpx",
            start_time=datetime.datetime(2026, 5, 1, 10, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 5, 1, 11, tzinfo=datetime.timezone.utc),
            number_entries=5, total_distance_m=5000,
        )

    def test_lists_tracks(self):
        response = self.client.get(reverse('gps_data'))
        self.assertEqual(200, response.status_code)
        self.assertEqual([self.track], list(response.context['gps_data_list']))
        self.assertContains(response, "list.gpx")

    def test_empty(self):
        self.track.delete()
        response = self.client.get(reverse('gps_data'))
        self.assertEqual(200, response.status_code)


class TestDataListView(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.bicycle = Bicycles.objects.create(description="bike")
        cls.ride = CycleRides.objects.create(
            date=datetime.date(2026, 5, 1), distance=20.0, duration=datetime.timedelta(hours=1),
            totaldistance=100.0, totalduration=datetime.timedelta(hours=10), bicycle=cls.bicycle,
        )

    def test_default_plot_and_form(self):
        response = self.client.get(reverse('cycle_data'))
        self.assertEqual(200, response.status_code)
        self.assertIn('plot_div', response.context)
        self.assertIn('plotly', response.context['plot_div'].lower())
        self.assertEqual('date', response.context['sort_by'])
        self.assertEqual('day', response.context['dataset'])
        self.assertContains(response, "Replot")

    def test_custom_axes(self):
        response = self.client.get(reverse('cycle_data'), {'x_data': 'distance', 'y_data': 'duration', 'z_data': 'none'})
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.context['plotdataform'].is_valid())
        self.assertEqual('distance', response.context['plotdataform'].cleaned_data['x_data'])
        self.assertEqual('duration', response.context['plotdataform'].cleaned_data['y_data'])
        self.assertEqual('none', response.context['plotdataform'].cleaned_data['z_data'])
        self.assertIn('plot_div', response.context)

    def test_sort_by_missing_column_raises(self):
        from django.core.exceptions import FieldError
        with self.assertRaises(FieldError):
            self.client.get(reverse('cycle_data'), {'sort': 'not_a_column'})

    def test_extra_plots_page_without_data(self):
        CycleRides.objects.all().delete()
        response = self.client.get(reverse('cycle_extra_plots'))
        self.assertEqual(200, response.status_code)
        self.assertFalse(response.context.get('dist_per_days'))
        self.assertContains(response, "problem with the database")


class TestDataSummaryViews(TestCase):

    def setUp(self):
        super().setUp()
        CycleWeeklySummary.objects.all().delete()
        CycleMonthlySummary.objects.all().delete()
        CycleYearlySummary.objects.all().delete()

    def test_weekly(self):
        CycleWeeklySummary.objects.create(date=datetime.date(2026, 4, 27), distance=20.0,
                                          duration=datetime.timedelta(hours=1), numberofdays=1, speed=20.0)
        response = self.client.get(reverse('cycle_data_w'))
        self.assertEqual(200, response.status_code)
        self.assertEqual('week', response.context['dataset'])
        self.assertEqual(1, len(response.context['cycle_data_list']))

    def test_monthly(self):
        CycleMonthlySummary.objects.create(date=datetime.date(2026, 5, 1), distance=20.0,
                                           duration=datetime.timedelta(hours=1), numberofdays=1, speed=20.0)
        response = self.client.get(reverse('cycle_data_m'))
        self.assertEqual(200, response.status_code)
        self.assertEqual('month', response.context['dataset'])
        self.assertEqual(1, len(response.context['cycle_data_list']))

    def test_yearly(self):
        CycleYearlySummary.objects.create(date=datetime.date(2026, 1, 1), distance=20.0,
                                          duration=datetime.timedelta(hours=1), numberofdays=1, speed=20.0)
        response = self.client.get(reverse('cycle_data_y'))
        self.assertEqual(200, response.status_code)
        self.assertEqual('year', response.context['dataset'])
        self.assertEqual(1, len(response.context['cycle_data_list']))


class TestDataDetailView(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.bicycle = Bicycles.objects.create(description="bike")
        cls.ride = CycleRides.objects.create(
            date=datetime.date(2026, 5, 1), distance=20.0, duration=datetime.timedelta(hours=1),
            totaldistance=100.0, totalduration=datetime.timedelta(hours=10), bicycle=cls.bicycle,
        )
        cls.track = GPSTrack.objects.create(
            filename="day.gpx",
            start_time=datetime.datetime(2026, 5, 1, 10, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 5, 1, 11, tzinfo=datetime.timezone.utc),
            number_entries=2, total_distance_m=5000,
        )
        base = int(cls.track.start_time.timestamp())
        for i in range(12):
            GPSPoint.objects.create(track=cls.track, timestamp=base + i * 10, latitude=50.0 + i * 0.0001, longitude=8.0)
        make_photo("day.jpg", 50.0005, 8.0)

    def test_day_detail(self):
        response = self.client.get(reverse('cycle-detail', args=[self.ride.entryid]))
        self.assertEqual(200, response.status_code)
        self.assertEqual('d', response.context['dataType'])
        self.assertEqual(self.ride, response.context['cycle'])
        self.assertIn('plot_div', response.context)
        self.assertEqual(1, len(response.context['photo_data']))
        self.assertContains(response, 'day.jpg')

    def test_unknown_day_404(self):
        response = self.client.get(reverse('cycle-detail', args=[99999]))
        self.assertEqual(404, response.status_code)

    def test_weekly_detail(self):
        CycleWeeklySummary.objects.all().delete()
        CycleWeeklySummary.objects.create(date=datetime.date(2026, 4, 27), distance=20.0,
                                          duration=datetime.timedelta(hours=1), numberofdays=1, speed=20.0)
        response = self.client.get("/cycle/cycle_data/w2026-04-27/")
        self.assertEqual(200, response.status_code)
        self.assertEqual('wmy', response.context['dataType'])

    def test_monthly_detail(self):
        CycleMonthlySummary.objects.all().delete()
        CycleMonthlySummary.objects.create(date=datetime.date(2026, 5, 1), distance=20.0,
                                           duration=datetime.timedelta(hours=1), numberofdays=1, speed=20.0)
        response = self.client.get("/cycle/cycle_data/m2026-05-01/")
        self.assertEqual(200, response.status_code)
        self.assertEqual('wmy', response.context['dataType'])

    def test_yearly_detail(self):
        CycleYearlySummary.objects.all().delete()
        CycleYearlySummary.objects.create(date=datetime.date(2026, 1, 1), distance=20.0,
                                          duration=datetime.timedelta(hours=1), numberofdays=1, speed=20.0)
        response = self.client.get("/cycle/cycle_data/y2026-01-01/")
        self.assertEqual(200, response.status_code)
        self.assertEqual('wmy', response.context['dataType'])

    def test_unknown_summary_404(self):
        response = self.client.get("/cycle/cycle_data/w2020-01-01/")
        self.assertEqual(404, response.status_code)

    def test_date_range_form_filters(self):
        response = self.client.get(reverse('cycle-detail', args=[self.ride.entryid]), {
            'begin_date': '2026-05-01', 'end_date': '2026-05-01', 'use_date': 'on',
        })
        self.assertEqual(200, response.status_code)
        self.assertIn('gpsdatarangeform', response.context)

    def test_coords_filter(self):
        response = self.client.get(reverse('cycle-detail', args=[self.ride.entryid]), {
            'zoom': '12', 'cenLat': '50.0005', 'cenLng': '8.0',
        })
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.context['gps_positions'])
        self.assertEqual(1, len(response.context['photo_data']))

    def test_admin_sees_no_go_areas_ignored_photos(self):
        NoGoAreas.objects.create(name="nogo", latitude=50.0, longitude=8.0, radius=1000)
        # Non-admin: NoGoArea hides the track
        response = self.client.get(reverse('cycle-detail', args=[self.ride.entryid]))
        self.assertEqual(200, response.status_code)
        self.assertNotIn('gps_positions', response.context)


class TestGpsDetailView(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.track = GPSTrack.objects.create(
            filename="gps.gpx",
            start_time=datetime.datetime(2026, 5, 1, 10, tzinfo=datetime.timezone.utc),
            end_time=datetime.datetime(2026, 5, 1, 11, tzinfo=datetime.timezone.utc),
            number_entries=12, total_distance_m=5000,
        )
        base = int(cls.track.start_time.timestamp())
        for i in range(12):
            GPSPoint.objects.create(track=cls.track, timestamp=base + i * 10, latitude=50.0 + i * 0.0001, longitude=8.0)
        make_photo("gps.jpg", 50.0005, 8.0)

    def test_single_track(self):
        response = self.client.get(reverse('gps_detail', args=['gps.gpx']))
        self.assertEqual(200, response.status_code)
        self.assertIn('gps_positions', response.context)
        self.assertEqual(1, len(response.context['photo_data']))

    def test_unknown_track_404(self):
        response = self.client.get(reverse('gps_detail', args=['missing.gpx']))
        self.assertEqual(404, response.status_code)

    def test_all_tracks(self):
        response = self.client.get(reverse('gps_detail_all'))
        self.assertEqual(200, response.status_code)
        self.assertIn('gps_positions', response.context)
        self.assertIn('begin_date', response.context['gpsdatarangeform'].initial)

    def test_date_filter(self):
        response = self.client.get(reverse('gps_detail_all'), {
            'begin_date': '2026-05-01', 'end_date': '2026-05-01', 'use_date': 'on',
        })
        self.assertEqual(200, response.status_code)
        self.assertIn('gps_positions', response.context)


class TestAddPlacesAdminView(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser('admin', 'admin@example.com', 'pw')
        cls.user = User.objects.create_user('user', 'user@example.com', 'pw')
        cls.place = GeoLocateData.objects.create(name="Old", latitude=1.0, longitude=2.0, radius=0.5)
        cls.photo = make_photo("existing.jpg", 1.0, 2.0, description="old desc")

    def test_non_admin_redirected(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('add_places_admin'))
        self.assertEqual(302, response.status_code)
        self.assertEqual(reverse('index'), response['Location'])

    def test_anonymous_redirected(self):
        response = self.client.get(reverse('add_places_admin'))
        self.assertEqual(302, response.status_code)

    def test_admin_gets_page(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('add_places_admin'))
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.context['adminView'])
        self.assertEqual([self.place], list(response.context['markers']))
        self.assertEqual([self.photo], list(response.context['photos']))

    def test_add_new_place(self):
        self.client.force_login(self.admin)
        self.client.get(reverse('add_places_admin'), {'geolocateNew': "NewPlace@50.1@8.1@0.7"})
        place = GeoLocateData.objects.get(name="NewPlace")
        self.assertEqual((50.1, 8.1, 0.7), (place.latitude, place.longitude, place.radius))

    def test_update_existing_place(self):
        self.client.force_login(self.admin)
        key = 'geolocate' + self.place.identifier
        self.client.get(reverse('add_places_admin'), {key: "Renamed@10.0@20.0@1.5"})
        self.place.refresh_from_db()
        self.assertEqual("Renamed", self.place.name)
        self.assertEqual((10.0, 20.0, 1.5), (self.place.latitude, self.place.longitude, self.place.radius))

    def test_update_existing_photo(self):
        self.client.force_login(self.admin)
        key = 'photo' + self.photo.identifier
        self.client.get(reverse('add_places_admin'), {key: "existing.jpg@new desc@5.0@6.0"})
        self.photo.refresh_from_db()
        self.assertEqual("new desc", self.photo.description)
        self.assertEqual((5.0, 6.0), (self.photo.latitude, self.photo.longitude))

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/pics/new.jpg')
    @patch('cycle.views.photoStorage.create_thumbnail', return_value=b'THUMB')
    def test_add_new_photo(self, _thumb, _full):
        self.client.force_login(self.admin)
        with patch.object(PhotoData, 'exif_taken_at', return_value=1790000000):
            self.client.get(reverse('add_places_admin'), {'photoNew': "new.jpg@A new photo@7.0@8.0"})
        photo = PhotoData.objects.get(filename="new.jpg")
        self.assertEqual(("A new photo", 7.0, 8.0), (photo.description, photo.latitude, photo.longitude))
        self.assertEqual(b'THUMB', bytes(photo.thumbnail))
        _thumb.assert_called_once_with("new.jpg")

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value=False)
    def test_new_photo_file_not_found_is_skipped(self, _full):
        self.client.force_login(self.admin)
        with patch.object(PhotoData, 'exif_taken_at', return_value=1790000000):
            self.client.get(reverse('add_places_admin'), {'photoNew': "missing.jpg@desc@7.0@8.0"})
        self.assertFalse(PhotoData.objects.filter(filename="missing.jpg").exists())

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/pics/new.jpg')
    @patch('cycle.views.photoStorage.create_thumbnail', return_value=b'THUMB')
    def test_add_new_photo_with_time_shift(self, _thumb, _full):
        """ The time shift is applied to the EXIF time and stored as taken_at (Unix time, UTC) """
        self.client.force_login(self.admin)
        exif_time = 1526644809    # 2018-05-18 12:00:09 UTC, EXIF without time zone taken as Europe/London time
        with patch.object(PhotoData, 'exif_taken_at', return_value=exif_time):
            self.client.get(reverse('add_places_admin'), {'photoNew': "new.jpg@desc@7.0@8.0@-1"})
        photo = PhotoData.objects.get(filename="new.jpg")
        self.assertEqual(exif_time - 3600, photo.taken_at)

    def test_update_existing_photo_time_shift(self):
        self.client.force_login(self.admin)
        key = 'photo' + self.photo.identifier
        exif_time = 1790000000
        with patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/pics/existing.jpg'), \
                patch.object(PhotoData, 'exif_taken_at', return_value=exif_time):
            self.client.get(reverse('add_places_admin'), {key: "existing.jpg@new desc@5.0@6.0@-1.5"})
        self.photo.refresh_from_db()
        self.assertEqual(exif_time - 5400, self.photo.taken_at)


class TestPhotoPositionViewExtra(TestCase):
    """ Additional cases besides the ones in test_photo_position.py """

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser('admin', 'admin@example.com', 'pw')
        cls.url = reverse('photo_position')

    def test_anonymous_not_allowed(self):
        response = self.client.get(self.url, {'filename': 'IMG_0001.jpg'})
        self.assertEqual(403, response.status_code)
        self.assertEqual({'found': False, 'message': 'Not allowed'}, response.json())

    def test_missing_filename_parameter(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertEqual(200, response.status_code)
        self.assertEqual('', response.json()['message'])
        self.assertEqual('no-store', response['Cache-Control'])

    def test_filename_with_only_spaces_is_too_short(self):
        self.client.force_login(self.admin)
        with patch('cycle.views.photoStorage.full_fillname_or_false') as _full:
            data = self.client.get(self.url, {'filename': '   abc   '}).json()
        _full.assert_not_called()
        self.assertFalse(data['found'])

    @patch('cycle.views.photoStorage.full_fillname_or_false', return_value='/photos/IMG_0001.jpg')
    @patch('cycle.models.PhotoData.exif_taken_at', return_value=1767261600)
    def test_filename_is_stripped(self, _exif, full):
        self.client.force_login(self.admin)
        self.client.get(self.url, {'filename': '  IMG_0001.jpg  '})
        full.assert_called_once_with('IMG_0001.jpg')
