# Terrain swatches

Four 32x32 flat-colour PNGs, ~100 bytes each, referenced by
`MAPS_TERRAIN_TILESET` in `server/conf/settings.py`.

**These are placeholders, not art.** They exist so the web map has something
to draw besides plain terrain colours, which is the only way to demonstrate
that `MAPS_TERRAIN_TILESET` does anything. Replace them with real tile art of
the same dimensions and nothing else needs to change. The edges where terrains
blend are drawn by the map (`MAPS_TERRAIN_BLEND`), so the art should be a plain
square: opaque, with no border, repeating without a seam.

There is deliberately no `scrub.png`, even though `scrub` is a valid terrain
in `MAPS_TERRAIN_PRECEDENCE`. The seeded Causeway carries that terrain, so one
tile on the grid is always drawn in its `MAPS_TERRAINS` colour beside the
sprited ones. Adding `scrub.png` here (and a line in the tileset) would remove
that demonstration. The colour is kept at least 48 apart (RGB distance) from
every PNG here, so the difference can be seen; `test_maps_terrains.py` checks it.
