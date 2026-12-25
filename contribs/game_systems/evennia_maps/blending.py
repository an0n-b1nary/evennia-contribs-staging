# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Blended terrain edges for evennia_maps.

``MAPS_TERRAIN_BLEND`` lists the terrains that blend, lowest first. Where two of
them meet, the later one draws over the earlier one along a drawn edge. A terrain
that isn't listed keeps a crisp square, and nothing is drawn onto it.

**Blocks.** The drawing is made of pieces that sit between four neighbouring
cells: each piece is one cell wide and centred on the point where the four meet,
so its corners are the room centres. The same shapes serve every terrain, each
filled with its own sprite or colour.

**Only what the viewer sees.** ``blend_tiles()`` works from the tiles it is
given, so callers pass tiles that are already privacy-filtered. A border is
drawn as an edge only where the cells on both sides are visible and blend. An
empty, hidden or crisp neighbour gives a straight border, and nothing in the
result tells the three apart.

Both maps use this module: the static map through ``svg_art()``, the live map
through the ``blend`` field of the tile feed and ``edge_shapes()``. Nothing is
stored, and nothing here queries the database.
"""

from functools import lru_cache
from uuid import uuid4

from django.conf import settings

# Pieces on a unit square, drawn clockwise. Corners are numbered clockwise from
# the north-west, and every edge of the square is crossed at its midpoint, so
# neighbouring pieces always meet.
_CORNER = (  # the north-west corner alone
    ("M", (0, 0)),
    ("L", (0.5, 0)),
    ("C", (0.55, 0.2), (0.38, 0.24), (0.36, 0.36)),
    ("C", (0.24, 0.38), (0.2, 0.55), (0, 0.5)),
    ("Z",),
)
_ALL_BUT_CORNER = (  # everything but the north-west corner
    ("M", (0.5, 0)),
    ("L", (1, 0)),
    ("L", (1, 1)),
    ("L", (0, 1)),
    ("L", (0, 0.5)),
    ("C", (0.2, 0.55), (0.24, 0.38), (0.36, 0.36)),
    ("C", (0.38, 0.24), (0.55, 0.2), (0.5, 0)),
    ("Z",),
)
_SIDE = (  # the two northern corners
    ("M", (0, 0)),
    ("L", (1, 0)),
    ("L", (1, 0.5)),
    ("C", (0.85, 0.44), (0.78, 0.4), (0.66, 0.47)),
    ("C", (0.52, 0.56), (0.4, 0.6), (0.3, 0.54)),
    ("C", (0.2, 0.47), (0.12, 0.46), (0, 0.5)),
    ("Z",),
)
_FULL = (("M", (0, 0)), ("L", (1, 0)), ("L", (1, 1)), ("L", (0, 1)), ("Z",))

# The north-west quarter: its border with the next corner clockwise (north-east)
# runs down to the centre, its border with the previous one (south-west) back out.
_QUARTER_START = (("M", (0, 0)), ("L", (0.5, 0)))
_NEXT_STRAIGHT = (("L", (0.5, 0.5)),)
_NEXT_WAVY = (
    ("C", (0.54, 0.12), (0.46, 0.2), (0.47, 0.3)),
    ("C", (0.48, 0.4), (0.5, 0.44), (0.5, 0.5)),
)
_PREVIOUS_STRAIGHT = (("L", (0, 0.5)),)
_PREVIOUS_WAVY = (
    ("C", (0.44, 0.5), (0.4, 0.55), (0.3, 0.54)),
    ("C", (0.2, 0.53), (0.12, 0.46), (0, 0.5)),
)

# From a cell's (x, y) to its corner points, clockwise from the north-west. A
# point is named after the cell to its north-east. North is up.
_CELL_POINTS = ((0, 1), (1, 1), (1, 0), (0, 0))


def blend_order():
    """The terrains that blend, lowest first; empty when blending is off."""
    listed = getattr(settings, "MAPS_TERRAIN_BLEND", None) or ()
    return tuple(dict.fromkeys(terrain for terrain in listed if terrain))


def _rotate(piece, turns):
    """Turn a unit-square piece clockwise by *turns* quarter turns."""

    def turn(point):
        for _ in range(turns):
            point = (1 - point[1], point[0])
        return point

    return tuple((command, *(turn(point) for point in points)) for command, *points in piece)


def _number(value):
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _relative_path(piece, size):
    """A unit-square piece as an SVG path of relative commands, *size* across."""
    path = []
    here = start = (0, 0)
    for command, *points in piece:
        if command == "Z":
            path.append("z")
            here = start
            continue
        # Rounded before subtracting, so rounding errors don't add up.
        points = [(round(x * size, 2), round(y * size, 2)) for x, y in points]
        path.append(
            command.lower()
            + " ".join(f"{_number(x - here[0])},{_number(y - here[1])}" for x, y in points)
        )
        here = points[-1]
        if command == "M":
            start = here
    return "".join(path)


@lru_cache(maxsize=8)
def edge_shapes(size=32):
    """
    The shared edge shapes, as SVG path fragments for a cell *size* across.

    Every fragment uses relative commands and starts from the block's top-left
    corner, half a cell up and left of the point where the four cells meet. Put
    ``M<x>,<y>`` in front to place one.

    - ``0..15``: a whole block, by which corners it covers (north-west 1,
      north-east 2, south-east 4, south-west 8).
    - ``16 + 4 * corner + 2 * next + previous``: one corner's quarter, corners
      numbered 0 to 3 clockwise from the north-west. ``next`` is 1 where the
      border with the next corner clockwise is a drawn edge, and ``previous``
      likewise; 0 is a straight border.

    Returns:
        tuple[str]: 32 fragments. The first is empty.
    """
    blocks = {0: (), 5: _CORNER + _rotate(_CORNER, 2), 15: _FULL}
    blocks[10] = _rotate(blocks[5], 1)
    for corner in range(4):
        blocks[1 << corner] = _rotate(_CORNER, corner)
        blocks[15 ^ (1 << corner)] = _rotate(_ALL_BUT_CORNER, corner)
        blocks[(1 << corner) | (1 << (corner + 1) % 4)] = _rotate(_SIDE, corner)
    quarters = [
        _rotate(_QUARTER_START + to_next + to_previous + (("Z",),), corner)
        for corner in range(4)
        for to_next in (_NEXT_STRAIGHT, _NEXT_WAVY)
        for to_previous in (_PREVIOUS_STRAIGHT, _PREVIOUS_WAVY)
    ]
    return tuple(
        _relative_path(piece, size) for piece in [*(blocks[mask] for mask in range(16)), *quarters]
    )


def _block_pieces(around):
    """
    The pieces drawn where four cells meet.

    Args:
        around: the four cells' ranks, clockwise from the north-west; None for a
            cell that is empty, hidden or crisp.

    Returns:
        list: ``[rank, shape index]`` pairs, lowest rank first.
    """
    # Compare with None throughout: the lowest rank is 0.
    visible = [corner for corner in range(4) if around[corner] is not None]
    pieces = []
    for rank in sorted({around[corner] for corner in visible}):
        covered = [other is not None and other >= rank for other in around]
        if len(visible) == 4:
            pieces.append([rank, sum(1 << corner for corner in range(4) if covered[corner])])
            continue
        lower = [other is not None and other < rank for other in around]
        pieces.extend(
            [rank, 16 + 4 * corner + 2 * lower[(corner + 1) % 4] + lower[(corner + 3) % 4]]
            for corner in visible
            if covered[corner]
        )
    return pieces


def blend_tiles(tiles):
    """
    The blending data for each tile, in the same order.

    Args:
        tiles: RoomTiles the viewer may see. Only ``plane_id``, ``x``, ``y`` and
            ``terrain`` are read. Cells blend with their neighbours on the same
            plane, diagonals included.

    Returns:
        list: one entry per tile. None when blending is off. ``{"rank": None,
            "corners": []}`` for a terrain that isn't listed. Otherwise the
            terrain's position in the setting and, for the cell's corners
            clockwise from the north-west, the pieces drawn there: ``[rank,
            index into edge_shapes()]``, lowest first.
    """
    rank_of = {terrain: rank for rank, terrain in enumerate(blend_order())}
    if not rank_of:
        return [None] * len(tiles)
    ranks = {
        (tile.plane_id, tile.x, tile.y): rank_of[tile.terrain]
        for tile in tiles
        if tile.terrain in rank_of
    }
    points = {}

    def pieces_at(plane_id, x, y):
        key = (plane_id, x, y)
        if key not in points:
            around = [
                ranks.get((plane_id, *cell))
                for cell in ((x - 1, y), (x, y), (x, y - 1), (x - 1, y - 1))
            ]
            points[key] = _block_pieces(around)
        return points[key]

    return [
        {
            "rank": rank_of[tile.terrain],
            "corners": [
                pieces_at(tile.plane_id, tile.x + dx, tile.y + dy) for dx, dy in _CELL_POINTS
            ],
        }
        if tile.terrain in rank_of
        else {"rank": None, "corners": []}
        for tile in tiles
    ]


def svg_art(cells, size):
    """
    The terrain layers of the static map.

    Args:
        cells: the tile dicts of ``views.build_svg_context()``, with ``blend``,
            ``terrain``, ``sprite``, ``color``, ``svg_x`` and ``svg_y``.
        size: pixels per cell.

    Returns:
        dict: ``blended`` layers in drawing order, then ``crisp`` ones, one per
            terrain. Each layer has an ``id`` that is unique on the page,
            ``sprite``, ``color`` and the path data ``d``.
    """
    shapes = edge_shapes(size)
    uid = uuid4().hex[:8]
    styles = {}
    points = {}
    squares = {}
    for cell in cells:
        blend, x, y = cell["blend"], cell["svg_x"], cell["svg_y"]
        if blend["rank"] is None:
            styles.setdefault(("crisp", cell["terrain"]), cell)
            squares.setdefault(cell["terrain"], []).append(f"M{x},{y}{shapes[15]}")
            continue
        styles.setdefault(("blended", blend["rank"]), cell)
        around = ((x, y), (x + size, y), (x + size, y + size), (x, y + size))
        # Cells share their corner points; each is drawn once.
        points.update(zip(around, blend["corners"], strict=True))

    blocks = {}
    for (x, y), pieces in points.items():
        at = f"M{_number(x - size / 2)},{_number(y - size / 2)}"
        for rank, index in pieces:
            blocks.setdefault(rank, []).append(at + shapes[index])

    def layer(number, kind, key, parts):
        style = styles[(kind, key)]
        return {
            "id": f"evennia-maps-art-{uid}-{number}",
            "sprite": style["sprite"],
            "color": style["color"],
            "d": "".join(parts),
        }

    return {
        "blended": [layer(rank, "blended", rank, blocks[rank]) for rank in sorted(blocks)],
        "crisp": [
            layer(f"c{number}", "crisp", terrain, parts)
            for number, (terrain, parts) in enumerate(squares.items())
        ],
    }
