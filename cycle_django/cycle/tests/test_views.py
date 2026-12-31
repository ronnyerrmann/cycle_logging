from django.test import SimpleTestCase

from cycle.views import shown_area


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
