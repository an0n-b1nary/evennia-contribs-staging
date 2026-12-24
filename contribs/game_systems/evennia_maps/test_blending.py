# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_maps.blending: the shared edge shapes and the calculation
that picks them. No database rows are needed; the maps that use them are
covered in tests.py.

Run:
    evennia test evennia_maps.test_blending --settings settings.py
"""

import itertools
import re
from collections import namedtuple

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from evennia_maps.blending import blend_order, blend_tiles, edge_shapes

Tile = namedtuple("Tile", "plane_id x y terrain")

SIZE = 32
SAMPLES = 64
"""Sample points along each side of a block, for the tests that look at the drawing."""

HALF = SAMPLES // 2
RANKS = {"low": 0, "mid": 1, "high": 2}

# Sample rows and columns of each corner's quarter, clockwise from the north-west.
QUARTERS = (
    (range(HALF), range(HALF)),
    (range(HALF), range(HALF, SAMPLES)),
    (range(HALF, SAMPLES), range(HALF, SAMPLES)),
    (range(HALF, SAMPLES), range(HALF)),
)


def _blend(cells):
    """{(x, y): blend} for {(x, y): terrain} on one plane."""
    tiles = [Tile(1, x, y, terrain) for (x, y), terrain in cells.items()]
    return dict(zip(cells, blend_tiles(tiles), strict=True))


def _block(around):
    """The pieces where four cells meet, for ranks (or None) clockwise from the north-west."""
    names = {rank: name for name, rank in RANKS.items()}
    cells = {
        cell: names[rank]
        for cell, rank in zip(((0, 1), (1, 1), (1, 0), (0, 0)), around, strict=True)
        if rank is not None
    }
    # The shared point is the south-east corner of the north-west cell, and so on round.
    shared = {(0, 1): 2, (1, 1): 3, (1, 0): 0, (0, 0): 1}
    found = [blend["corners"][shared[cell]] for cell, blend in _blend(cells).items()]
    assert all(pieces == found[0] for pieces in found), "cells disagree about a shared corner"
    return found[0] if found else []


def _polygons(fragment, steps=16):
    """A relative path fragment as closed lists of points, in pixels."""
    polygons = []
    x = y = 0.0
    for command, arguments in re.findall(r"([a-z])([^a-z]*)", fragment):
        numbers = [float(number) for number in re.findall(r"-?[\d.]+", arguments)]
        if command == "z":
            x, y = polygons[-1][0]
            continue
        pairs = list(zip(numbers[::2], numbers[1::2], strict=True))
        if command == "c":
            (ax, ay), (bx, by), (cx, cy) = pairs
            for step in range(1, steps + 1):
                t = step / steps
                a, b, c = 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t**3
                polygons[-1].append((x + a * ax + b * bx + c * cx, y + a * ay + b * by + c * cy))
            x, y = x + cx, y + cy
            continue
        assert command in "ml", f"unexpected path command {command!r}"
        x, y = x + pairs[0][0], y + pairs[0][1]
        if command == "m":
            polygons.append([])
        polygons[-1].append((x, y))
    return polygons


def _covered(fragment):
    """Which sample points of a block a fragment covers, as rows of booleans."""
    step = SIZE / SAMPLES
    rows = []
    polygons = _polygons(fragment)
    for row in range(SAMPLES):
        y = (row + 0.5) * step
        covered = [False] * SAMPLES
        for points in polygons:
            crossings = sorted(
                x1 + (y - y1) * (x2 - x1) / (y2 - y1)
                for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True)
                if (y1 > y) != (y2 > y)
            )
            for start, end in zip(crossings[::2], crossings[1::2], strict=True):
                for column in range(SAMPLES):
                    if start < (column + 0.5) * step <= end:
                        covered[column] = True
        rows.append(covered)
    return rows


def _painted(around, covers):
    """The rank on top at each sample point of a block; None where nothing is drawn."""
    top = [[None] * SAMPLES for _ in range(SAMPLES)]
    for rank, index in _block(around):
        for row, column in itertools.product(range(SAMPLES), repeat=2):
            if covers[index][row][column]:
                top[row][column] = rank
    return top


def _ranks_on(pieces, corner):
    """The ranks painted on one corner of a block."""
    return {
        rank
        for rank, index in pieces
        if (index < 16 and index >> corner & 1) or (index >= 16 and (index - 16) // 4 == corner)
    }


@override_settings(MAPS_TERRAIN_BLEND=["low", "mid", "high"])
class TestEdgeShapes(SimpleTestCase):
    def test_shapes_cross_edges_only_at_midpoints(self):
        shapes = edge_shapes(SIZE)
        self.assertEqual(len(shapes), 32)
        self.assertEqual(shapes[0], "")
        self.assertEqual(_polygons(shapes[15]), [[(0, 0), (SIZE, 0), (SIZE, SIZE), (0, SIZE)]])
        for index, shape in enumerate(shapes):
            covered = _covered(shape)
            corners = (
                [index >> corner & 1 for corner in range(4)]
                if index < 16
                else [corner == (index - 16) // 4 for corner in range(4)]
            )
            north, east, south, west = (
                covered[0],
                [row[-1] for row in covered],
                covered[-1],
                [row[0] for row in covered],
            )
            for side, first, second in ((north, 0, 1), (east, 1, 2), (south, 3, 2), (west, 0, 3)):
                with self.subTest(index=index, first=first, second=second):
                    expected = [bool(corners[first])] * HALF + [bool(corners[second])] * HALF
                    self.assertEqual(side, expected)

    def test_shapes_scale_with_the_cell(self):
        doubled = [
            [(x * 2, y * 2) for x, y in polygon] for polygon in _polygons(edge_shapes(32)[1])
        ]
        for polygon, expected in zip(_polygons(edge_shapes(64)[1]), doubled, strict=True):
            for point, wanted in zip(polygon, expected, strict=True):
                self.assertAlmostEqual(point[0], wanted[0], delta=0.05)
                self.assertAlmostEqual(point[1], wanted[1], delta=0.05)

    def test_every_arrangement_paints_only_its_visible_cells(self):
        covers = [_covered(shape) for shape in edge_shapes(SIZE)]
        arrangements = list(itertools.product((None, 0, 1, 2), repeat=4))
        self.assertEqual(len(arrangements), 256)
        for around in arrangements:
            top = _painted(around, covers)
            for corner, (rows, columns) in enumerate(QUARTERS):
                own = around[corner]
                quarter = {top[row][column] for row in rows for column in columns}
                if own is None:
                    self.assertEqual(quarter, {None}, f"{around} paints an unseen cell")
                    continue
                self.assertNotIn(None, quarter, f"{around} leaves bare canvas in a cell")
                centre = top[0 if corner < 2 else -1][0 if corner in (0, 3) else -1]
                self.assertEqual(centre, own, f"{around} changes a room centre")
                for other in ((corner + 1) % 4, (corner + 3) % 4):
                    if around[other] is not None:
                        continue
                    if {corner, other} in ({0, 1}, {2, 3}):
                        column = HALF - 1 if corner in (0, 3) else HALF
                        border = {top[row][column] for row in rows}
                    else:
                        row = HALF - 1 if corner < 2 else HALF
                        border = {top[row][column] for column in columns}
                    self.assertEqual(border, {own}, f"{around} leaks along an unseen border")

    def test_edges_beside_a_gap_are_drawn(self):
        # Within 1 px of the border, each cell shows some of the other terrain.
        covers = [_covered(shape) for shape in edge_shapes(SIZE)]
        near = SAMPLES // SIZE
        for turns in range(4):
            for pair in ((0, 1), (1, 0)):
                around = [None] * 4
                around[turns], around[(turns + 1) % 4] = pair
                top = _painted(tuple(around), covers)
                # Turn the picture back until the two cells are the northern ones.
                for _ in range(turns):
                    top = [list(row) for row in zip(*top, strict=True)][::-1]
                west = {
                    top[row][column] for row in range(HALF) for column in range(HALF - near, HALF)
                }
                east = {
                    top[row][column] for row in range(HALF) for column in range(HALF, HALF + near)
                }
                with self.subTest(around=around):
                    self.assertEqual(west, {0, 1})
                    self.assertEqual(east, {0, 1})


@override_settings(MAPS_TERRAIN_BLEND=["low", "mid", "high"])
class TestBlendTiles(SimpleTestCase):
    def test_lone_cell_is_four_straight_quarters(self):
        for terrain, rank in RANKS.items():
            blend = _blend({(4, -7): terrain})[(4, -7)]
            self.assertEqual(
                blend,
                {"rank": rank, "corners": [[[rank, 24]], [[rank, 28]], [[rank, 16]], [[rank, 20]]]},
            )

    def test_side_neighbours_blend(self):
        # West low, east high: both cells carry the same two corners.
        blends = _blend({(0, 0): "low", (1, 0): "high"})
        north = [[0, 24], [0, 28], [2, 26]]
        south = [[0, 16], [0, 20], [2, 21]]
        self.assertEqual(blends[(0, 0)]["corners"][1:3], [north, south])
        self.assertEqual(blends[(1, 0)]["corners"][0], north)
        self.assertEqual(blends[(1, 0)]["corners"][3], south)

    def test_diagonal_neighbour_changes_the_shared_corner_only(self):
        cells = {(0, 0): "low", (1, 0): "low", (0, 1): "low", (1, 1): "low"}
        before = _blend(cells)[(0, 0)]["corners"]
        after = _blend({**cells, (1, 1): "high"})[(0, 0)]["corners"]
        self.assertEqual(before[1], [[0, 15]])
        self.assertEqual(after[1], [[0, 15], [2, 2]])
        self.assertEqual([after[i] for i in (0, 2, 3)], [before[i] for i in (0, 2, 3)])

    def test_lowest_rank_is_not_treated_as_empty(self):
        # All four low: one whole block, not quarters around a gap.
        cells = {(x, y): "low" for x in range(2) for y in range(2)}
        self.assertEqual(_blend(cells)[(0, 0)]["corners"][1], [[0, 15]])

    def test_planes_never_blend(self):
        floors = [Tile(1, 0, 0, "low"), Tile(2, 1, 0, "high"), Tile(2, 0, 0, "mid")]
        alone = [blend_tiles([floors[0]])[0], *blend_tiles(floors[1:])]
        self.assertEqual(blend_tiles(floors), alone)

    def test_no_border_with_an_unseen_corner_is_ever_wavy(self):
        arrangements = list(itertools.product((None, 0, 1, 2), repeat=4))
        self.assertEqual(len(arrangements), 256)
        for around in arrangements:
            pieces = _block(around)
            present = {rank for rank in around if rank is not None}
            with self.subTest(around=around):
                self.assertEqual([rank for rank, _ in pieces], sorted(rank for rank, _ in pieces))
                if None not in around:
                    expected = [
                        [rank, sum(1 << i for i in range(4) if around[i] >= rank)]
                        for rank in sorted(present)
                    ]
                    self.assertEqual(pieces, expected)
                    continue
                for rank, index in pieces:
                    self.assertGreaterEqual(index, 16)
                    corner = (index - 16) // 4
                    self.assertIsNotNone(around[corner])
                    for flag, other in (
                        (index >> 1 & 1, around[(corner + 1) % 4]),
                        (index & 1, around[(corner + 3) % 4]),
                    ):
                        self.assertEqual(bool(flag), other is not None and other < rank)
                for corner, own in enumerate(around):
                    expected = set() if own is None else {rank for rank in present if rank <= own}
                    self.assertEqual(_ranks_on(pieces, corner), expected)

    def test_corner_only_contact_keeps_both_edges_straight(self):
        for around in ((0, None, 2, None), (None, 0, None, 2)):
            pieces = _block(around)
            self.assertTrue(pieces)
            for _, index in pieces:
                self.assertEqual((index - 16) % 4, 0)

    def test_one_wide_strip_survives(self):
        for name, turn in (("row", lambda x, y: (x, y)), ("column", lambda x, y: (y, x))):
            cells = {turn(x, y): "low" if y == 1 else "high" for x in range(4) for y in range(3)}
            strip = [cell for cell, terrain in cells.items() if terrain == "low"]
            self.assertEqual(len(strip), 4)
            blends = _blend(cells)
            for cell in strip:
                # The cell is the south-east quarter of the block at its
                # north-west corner, and so on round.
                for pieces, own in zip(blends[cell]["corners"], (2, 3, 0, 1), strict=True):
                    with self.subTest(strip=name, cell=cell, own=own):
                        self.assertEqual(_ranks_on(pieces, own), {0})

    def test_later_terrain_draws_over_earlier(self):
        cells = {(0, 0): "low", (1, 0): "high", (0, 1): "low", (1, 1): "high"}
        self.assertEqual(_blend(cells)[(0, 0)]["corners"][1], [[0, 15], [2, 6]])
        with override_settings(MAPS_TERRAIN_BLEND=["high", "mid", "low"]):
            self.assertEqual(_blend(cells)[(0, 0)]["corners"][1], [[0, 15], [2, 9]])

    def test_unlisted_is_crisp_on_both_sides(self):
        beside_unlisted = _blend({(0, 0): "low", (1, 0): "hall", (1, 1): ""})
        self.assertEqual(beside_unlisted[(1, 0)], {"rank": None, "corners": []})
        self.assertEqual(beside_unlisted[(1, 1)], {"rank": None, "corners": []})
        self.assertEqual(beside_unlisted[(0, 0)], _blend({(0, 0): "low"})[(0, 0)])

    def test_setting_unset_none_empty_duplicates_unknown_blank(self):
        tiles = [Tile(1, 0, 0, "low"), Tile(1, 1, 0, "")]
        for off in (None, [], (), [""]):
            with self.subTest(setting=off), override_settings(MAPS_TERRAIN_BLEND=off):
                self.assertEqual(blend_order(), ())
                self.assertEqual(blend_tiles(tiles), [None, None])
        with override_settings():
            del settings.MAPS_TERRAIN_BLEND
            self.assertEqual(blend_tiles(tiles), [None, None])
        with override_settings(MAPS_TERRAIN_BLEND=["mid", "", "nowhere", "low", "mid"]):
            self.assertEqual(blend_order(), ("mid", "nowhere", "low"))
            blends = blend_tiles(tiles)
            self.assertEqual(blends[0]["rank"], 2)
            self.assertEqual(blends[1], {"rank": None, "corners": []})
