# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Reference game seam: terrain display on the seeded map (evennia_maps)."""

import re
import struct
import zlib
from importlib import import_module
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory
from evennia.utils.test_resources import EvenniaTest
from rest_framework.test import APIClient
from typeclasses.characters import Character
from typeclasses.rooms import Room

from world.sandbox.seeding import SeededSandboxMixin


def _first_pixel(path):
    """The RGB of an 8-bit RGB PNG's first pixel."""
    data = path.read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n"), path
    at, image = 8, b""
    while at < len(data):
        length, kind = struct.unpack(">I4s", data[at : at + 8])
        body = data[at + 8 : at + 8 + length]
        if kind == b"IHDR":
            assert body[8:10] == b"\x08\x02", f"{path} is not 8-bit RGB"
        elif kind == b"IDAT":
            image += body
        at += length + 12
    # Byte 0 is the row's filter; every filter leaves the first pixel as it is.
    return tuple(zlib.decompress(image)[1:4])


class TestSeededTerrainDisplay(SeededSandboxMixin, EvenniaTest):
    room_typeclass = Room
    character_typeclass = Character

    def _plane(self):
        from evennia_maps.models import MapPlane
        from world.sandbox import content

        return MapPlane.objects.get(name=content.PLANE_NAME)

    def test_static_map_tints_the_unsprited_terrain_and_shows_the_key(self):
        from evennia_maps.views import PlaneMapView

        plane = self._plane()
        request = RequestFactory().get(f"/map/{plane.pk}/")
        request.user = AnonymousUser()
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        response = PlaneMapView.as_view()(request, pk=plane.pk)
        response.render()
        html = response.content.decode()
        self.assertIn('aria-label="Terrain key"', html)
        self.assertIn("Dry scrub", html)
        # The Causeway's scrub has a colour and no sprite. Look at the terrain
        # layers: the key below the map repeats the colour.
        scrub = settings.MAPS_TERRAINS["scrub"]["color"]
        fills = re.findall(r'<path class="evennia-maps-art-fill" d="[^"]+" fill="([^"]+)"', html)
        self.assertIn(scrub, fills)
        self.assertIn("/static/sandbox/terrain/", html)

    def _feed(self):
        """Room name -> tile, as staff see the plane."""
        client = APIClient()
        client.force_authenticate(self.account)
        response = client.get(
            f"/api/v1/planes/{self._plane().pk}/tiles/?page_size=100", format="json"
        )
        self.assertEqual(response.status_code, 200)
        return {tile["room_name"]: tile for tile in response.data["results"]}

    def test_tile_feed_carries_labels_colours_and_region_names(self):
        tiles = self._feed()
        causeway = tiles["The Causeway"]
        self.assertEqual(causeway["terrain_label"], "Dry scrub")
        self.assertEqual(causeway["terrain_color"], settings.MAPS_TERRAINS["scrub"]["color"])
        self.assertEqual(causeway["sprite_url"], "")
        self.assertEqual(tiles["The Warren"]["terrain_label"], "")
        self.assertTrue(any(tile["primary_region_name"] for tile in tiles.values()))

    def test_seeded_map_shows_a_blended_edge_and_a_crisp_one(self):
        tiles = self._feed()
        harbor, causeway = tiles["Harbor Steps"]["blend"], tiles["The Causeway"]["blend"]
        water, scrub = harbor["rank"], causeway["rank"]
        self.assertLess(water, scrub)
        # Harbor's eastern corners are the Causeway's western ones.
        for shared, same in ((1, 0), (2, 3)):
            self.assertEqual(harbor["corners"][shared], causeway["corners"][same])
            self.assertEqual({rank for rank, _ in harbor["corners"][shared]}, {water, scrub})
        crisp = {"rank": None, "corners": []}
        self.assertEqual(tiles["Sandbox Plaza"]["blend"], crisp)
        self.assertEqual(tiles["The Causeway"]["sprite_url"], "")
        self.assertEqual(tiles["The Warren"]["terrain"], "")
        self.assertEqual(tiles["The Warren"]["blend"], crisp)

    def test_fallback_colour_is_apart_from_every_sprite(self):
        # #227: the Causeway's colour and the hills sprite once differed by 4.
        digits = settings.MAPS_TERRAINS["scrub"]["color"].lstrip("#")
        scrub = tuple(int(digits[at : at + 2], 16) for at in (0, 2, 4))
        self.assertTrue(settings.MAPS_TERRAIN_TILESET)
        for terrain, url in settings.MAPS_TERRAIN_TILESET.items():
            sprite = _first_pixel(Path(settings.GAME_DIR, "web", *url.strip("/").split("/")))
            distance = sum((a - b) ** 2 for a, b in zip(scrub, sprite, strict=True)) ** 0.5
            with self.subTest(terrain=terrain):
                self.assertGreaterEqual(distance, 48)
