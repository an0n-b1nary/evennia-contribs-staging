"""Chromium acceptance pass over the reference game's map web surface (issue #7).

Python render tests prove the tile data reaches the page; this drives what
Leaflet actually draws with it. Every viewer logs in through the real website
form, plane IDs are read from `/map/` rather than assumed, and each check
writes the measurements it judged by, plus screenshots, to evidence/maps/.
"""

import base64
import json
import re
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DESKTOP = {"width": 1440, "height": 900}
NARROW = {"width": 390, "height": 844}
# Short windows: a 1366x768 laptop's browser, and a phone held sideways.
SHORT = {"laptop": {"width": 1366, "height": 657}, "landscape": {"width": 844, "height": 390}}

OVERWORLD = "Sandbox Overworld"
UNDERCROFT = "Sandbox Undercroft"
INTERIOR = "Consulate Interior"
OVERLAYS = ("Active now", "Recent activity", "Lore pins", "Hangouts")
# Overlays the live map turns on by itself.
DEFAULT_ON = {"Active now"}
# Map overlays with pins PINS_JS measures, and the kind it files them under.
PINNED = {"Recent activity": "heatmap", "Lore pins": "lore", "Hangouts": "hangouts"}
GARDEN = "Garden Walk"
# An overworld room with no scene, where someone can stand without posing.
QUIET = "Harbor Steps"
# Lore and hangout pins are this many pixels square at a fixed cell corner
# (PIN_PX in evennia_maps.js).
PIN_PX = 16

# Each drawn cell, in viewport pixels, with what kind of layer drew it.
CELLS_JS = """() => [...document.querySelectorAll(
    '#evennia-maps-live img.evennia-maps-tile,'
    + ' #evennia-maps-live path.evennia-maps-tile-blank,'
    + ' #evennia-maps-live path.evennia-maps-outline,'
    + ' #evennia-maps-live path.evennia-maps-portal-cell')].map((el) => {
  const r = el.getBoundingClientRect();
  const kind = el.tagName.toLowerCase() === 'img' ? 'sprite'
    : el.classList.contains('evennia-maps-portal-cell') ? 'portal'
    : el.classList.contains('evennia-maps-outline') ? 'outline' : 'blank';
  return {kind, x: r.left, y: r.top, w: r.width, h: r.height,
          src: el.getAttribute('src') || '', fill: el.getAttribute('fill') || '',
          loaded: kind !== 'sprite' || (el.complete && el.naturalWidth > 0),
          active: el.classList.contains('evennia-maps-tile-active')};
})"""

# Fixed-size pins and the portal glyph, by overlay, with their centres.
PINS_JS = """() => {
  const centre = (el) => { const r = el.getBoundingClientRect();
    return {cx: r.left + r.width / 2, cy: r.top + r.height / 2, w: r.width, h: r.height,
            text: el.textContent.trim(), cls: el.className.baseVal ?? el.className}; };
  const all = (sel) => [...document.querySelectorAll('#evennia-maps-live ' + sel)].map(centre);
  return {heatmap: all('path.evennia-maps-heatmap-marker'), lore: all('.evennia-maps-lore-marker'),
          hangouts: all('.evennia-maps-hangout-marker'), portal: all('.evennia-maps-portal-marker')};
}"""


KEYS = (".evennia-maps-activity-key", ".evennia-maps-terrain-key")
KEY_SUMMARIES = ", ".join(f"{key} summary" for key in KEYS)

# The Active now glows, with the pane that draws them and their stroke width.
GLOWS_JS = """() => [...document.querySelectorAll('#evennia-maps-live path.evennia-maps-now')]
  .map((el) => { const r = el.getBoundingClientRect();
    return {x: r.left, y: r.top, w: r.width, h: r.height, cls: el.getAttribute('class'),
            weight: parseFloat(el.getAttribute('stroke-width')),
            pane: el.closest('.leaflet-pane').className}; })"""

# The Active now pane's paths in paint order: c for a casing, g for a glow.
NOW_ORDER_JS = """() => [...document.querySelectorAll('.leaflet-evennia-maps-now-pane path')]
  .map((el) => el.classList.contains('evennia-maps-now-casing') ? 'c' : 'g').join('')"""

# The glows' dark casings: their boxes, and whether they take the pointer.
CASINGS_JS = """() => [...document.querySelectorAll('#evennia-maps-live path.evennia-maps-now-casing')]
  .map((el) => { const r = el.getBoundingClientRect();
    return {x: r.left, y: r.top, w: r.width, h: r.height,
            pointer: getComputedStyle(el).pointerEvents !== 'none'}; })"""

# The elements painted at a point, top first. The glow pane never takes the
# pointer, so hit testing is switched on for the glows just for this question.
PAINTED_AT_JS = """([x, y]) => {
  const pane = document.querySelector('.leaflet-evennia-maps-now-pane');
  const glows = [...document.querySelectorAll('path.evennia-maps-now')];
  const tiles = [...document.querySelectorAll(
    'img.evennia-maps-tile, path.evennia-maps-outline')];
  pane.style.pointerEvents = 'auto';
  glows.forEach((el) => { el.style.pointerEvents = 'visibleStroke'; });
  tiles.forEach((el) => { el.style.pointerEvents = 'auto'; });
  try {
    return document.elementsFromPoint(x, y).map((el) => el.tagName.toLowerCase() + '.'
      + (el.getAttribute('class') || '').trim().split(/\\s+/).join('.'));
  } finally {
    pane.style.pointerEvents = 'none';
    glows.forEach((el) => { el.style.pointerEvents = ''; });
    tiles.forEach((el) => { el.style.pointerEvents = ''; });
  }
}"""

# The colour of each point of a screenshot: what is drawn, whatever drew it.
PIXELS_JS = """async ([png, points]) => {
  const image = new Image();
  image.src = 'data:image/png;base64,' + png;
  await image.decode();
  const canvas = document.createElement('canvas');
  canvas.width = image.width;
  canvas.height = image.height;
  const g = canvas.getContext('2d', {willReadFrequently: true});
  g.drawImage(image, 0, 0);
  return points.map(([x, y]) => [...g.getImageData(x, y, 1, 1).data.slice(0, 3)]);
}"""

# The colour each tile should be: its sprite's middle, else its terrain's
# colour, else the default; and the bare canvas and the portal cells' fill.
COLOURS_JS = """async (tiles) => {
  const style = getComputedStyle(document.getElementById('evennia-maps-live') || document.body);
  const g = Object.assign(document.createElement('canvas'), {width: 1, height: 1})
    .getContext('2d', {willReadFrequently: true});
  const read = () => [...g.getImageData(0, 0, 1, 1).data.slice(0, 3)];
  const colour = (value) => { g.fillStyle = value; g.fillRect(0, 0, 1, 1); return read(); };
  const themed = (name, value) =>
    colour(style.getPropertyValue('--evennia-maps-' + name).trim() || value);
  const rooms = {};
  for (const tile of tiles) {
    if (tile.portals.length) {
      rooms[tile.room_name] = themed('portal-fill', '#2b2536');
    } else if (tile.sprite_url) {
      const image = new Image();
      image.src = tile.sprite_url;
      await image.decode();
      g.drawImage(image, image.width / 2, image.height / 2, 1, 1, 0, 0, 1, 1);
      rooms[tile.room_name] = read();
    } else {
      rooms[tile.room_name] = tile.terrain_color ? colour(tile.terrain_color)
        : themed('tile', '#3a3a3a');
    }
  }
  return {rooms, canvas: colour(style.backgroundColor), tile: themed('tile', '#3a3a3a')};
}"""

# Where the terrain layer puts the north-west corner of each [x, y] cell, and
# how wide it draws one; and how many layers and drawings there are.
ART_JS = """(cells) => {
  const groups = [...document.querySelectorAll('.leaflet-evennia-maps-art-pane g.evennia-maps-art')];
  const at = groups[0].getScreenCTM();
  return {groups: groups.length,
          drawings: document.querySelectorAll('.leaflet-evennia-maps-art-pane svg').length,
          pitch: at.a * 32,
          corners: cells.map(([x, y]) => {
            const p = new DOMPoint(x * 32, -(y + 1) * 32).matrixTransform(at);
            return [p.x, p.y]; })};
}"""

# The map's position and the drawn position of its terrain and its cells.
VIEW_JS = """() => [document.querySelector('.leaflet-map-pane').style.transform,
  document.querySelector('g.evennia-maps-art').getAttribute('transform'),
  document.querySelector('path.evennia-maps-outline').getAttribute('d')].join('|')"""

# Resolves once a zoom or pan started by now has ended. Pins glide by a CSS
# transition of their own, which on a busy machine outlasts Leaflet's timer.
SETTLED_JS = """() => new Promise((done) => {
  const map = document.getElementById('evennia-maps-live');
  const moving = () => map.querySelector('.leaflet-zoom-anim, .leaflet-pan-anim')
    || map.getAnimations({subtree: true}).some((a) => a.transitionProperty === 'transform');
  const wait = () => (moving() ? requestAnimationFrame(wait) : done());
  requestAnimationFrame(() => requestAnimationFrame(wait));
})"""

SET_HIDDEN_JS = """(hidden) => {
  Object.defineProperty(document, 'hidden', {configurable: true, get: () => hidden});
  Object.defineProperty(document, 'visibilityState',
    {configurable: true, get: () => (hidden ? 'hidden' : 'visible')});
  document.dispatchEvent(new Event('visibilitychange'));
}"""

# The tile feed itself, not a room detail under it.
TILE_FEED = re.compile(r"/api/v1/planes/\d+/tiles/(\?|$)")


def heat_weight(tile):
    """The Recent activity weight: RP seconds when the feed has them, else scenes."""
    if tile["recent_rp_seconds"] is not None:
        return tile["recent_rp_seconds"]
    return tile["recent_scene_count"]


def place_cells(cells, box, tiles, label="grid"):
    """Match drawn cells to feed tiles; ({origin, pitch, cells}, {room: cell}).

    Cells must be equal squares on one pitch, adjacent, and each feed tile must
    find a cell of the right kind and sprite at its own grid position, north
    up. Pure geometry, so it holds at any zoom. Leaflet clips SVG paths to the
    visible map, so a path cell not wholly inside `box` is counted but not
    measured; an outline is never clipped. Outlines don't say which terrain they
    are over, so a layout that fits in two places is an error too. Raises
    AssertionError unless exactly one placement fits.
    """
    assert len(cells) == len(tiles), (label, len(cells), len(tiles))

    def measurable(cell):
        # A path clipped away entirely collapses to an empty box.
        return cell["kind"] == "sprite" or (
            cell["w"] > 0
            and (
                cell["kind"] == "outline"
                or (
                    cell["x"] >= box["x"] - 1
                    and cell["y"] >= box["y"] - 1
                    and cell["x"] + cell["w"] <= box["x"] + box["width"] + 1
                    and cell["y"] + cell["h"] <= box["y"] + box["height"] + 1
                )
            )
        )

    def kind(tile):
        if tile["portals"]:
            return "portal"
        if tile["blend"]:
            return "outline"
        return "sprite" if tile["sprite_url"] else "blank"

    shown = [cell for cell in cells if measurable(cell)]
    assert shown, label
    pitch = shown[0]["w"]
    assert pitch > 0
    for cell in shown:
        assert abs(cell["w"] - pitch) <= 1 and abs(cell["h"] - pitch) <= 1, (label, cell)
    min_x = min(tile["x"] for tile in tiles)
    max_y = max(tile["y"] for tile in tiles)
    # Anchor the grid on one measured cell by trying each tile it could be.
    anchor = shown[0]
    fits = []
    for guess in tiles:
        if kind(guess) != anchor["kind"] or (
            anchor["kind"] == "sprite" and guess["sprite_url"] != anchor["src"]
        ):
            continue
        left = anchor["x"] - (guess["x"] - min_x) * pitch
        top = anchor["y"] - (max_y - guess["y"]) * pitch
        at = {}
        for cell in shown:
            column, row = (cell["x"] - left) / pitch, (cell["y"] - top) / pitch
            spot = (round(column), round(row))
            if abs(column - spot[0]) * pitch > 1 or abs(row - spot[1]) * pitch > 1 or spot in at:
                break
            at[spot] = cell
        else:
            placed, by_room = {}, {}
            for tile in tiles:
                # North is up: a larger y in the feed is a smaller screen row.
                spot = (tile["x"] - min_x, max_y - tile["y"])
                placed[tile["room_name"]] = list(spot)
                cell = at.pop(spot, None)
                if cell is None:
                    continue
                if cell["kind"] != kind(tile) or (
                    cell["kind"] == "sprite" and cell["src"] != tile["sprite_url"]
                ):
                    break
                by_room[tile["room_name"]] = cell
            else:
                if not at:
                    layout = {
                        "origin_px": [left, top],
                        "pitch_px": pitch,
                        "cells": placed,
                        "unmeasured_clipped": len(cells) - len(shown),
                    }
                    fits.append((layout, by_room))
    assert fits, f"{label}: no grid placement matches the feed: {cells}"
    assert len(fits) == 1, f"{label}: {len(fits)} grid placements match the feed: {cells}"
    return fits[0]


def close(colour, expected, tolerance=12):
    """Two RGB colours match, channel by channel."""
    return all(abs(a - b) <= tolerance for a, b in zip(colour, expected, strict=True))


def rgb_distance(first, second):
    return sum((a - b) ** 2 for a, b in zip(first, second, strict=True)) ** 0.5


class MapSuite:
    def __init__(self, session, timeout):
        self.session = session
        self.host = session.host
        self.base = f"http://127.0.0.1:{self.host.ports['http']}"
        self.timeout = timeout * 1000
        self.out = self.host.artifacts / "maps"
        self.out.mkdir(exist_ok=True)
        self.results = []
        self.observations = {}
        self.diagnostics = {}
        self.expected_status = set()
        self.pages = {}

    # -- harness ---------------------------------------------------------

    def case(self, name, function, fresh=True):
        try:
            if fresh:
                # Each check starts from a freshly fitted overworld, so one
                # failure never leaves the next check a half-driven page.
                self.live(self.player, self.ids[OVERWORLD])
                self.labelled = self.label_cells(self.player)
            function()
        except Exception as exc:  # A Playwright timeout is a failed check too.
            detail = str(exc) if isinstance(exc, AssertionError) and str(exc) else ""
            self.results.append(
                {"name": name, "passed": False, "error": detail or traceback.format_exc()}
            )
            return False
        self.results.append({"name": name, "passed": True})
        return True

    def note(self, key, value):
        self.observations[key] = value

    def shot(self, page, name, full_page=False):
        for spec in self.host.credentials.values():
            assert spec["password"] not in page.content(), "Credential visible in screenshot"
        page.screenshot(path=str(self.out / f"{name}.png"), full_page=full_page)

    def open(self, browser, viewer, viewport=DESKTOP):
        """A fresh context for `viewer` (None is anonymous), logged in by the form."""
        key = f"{viewer or 'anonymous'}@{viewport['width']}"
        sink = self.diagnostics.setdefault(
            key,
            {"console_errors": [], "page_errors": [], "failed_requests": [], "http_errors": []},
        )
        context = browser.new_context(viewport=viewport)
        context.set_default_timeout(self.timeout)
        page = context.new_page()
        page.on("pageerror", lambda error: sink["page_errors"].append(str(error)))

        def console(message):
            # A page this pass requested to prove it 404s logs its own load failure.
            path = urlsplit(message.location.get("url", "")).path
            if message.type == "error" and not any(
                path == expected for _, expected in self.expected_status
            ):
                sink["console_errors"].append(message.text)

        page.on("console", console)

        def failed(request):
            # Chromium reports a failed response the page never reads the body
            # of as aborted; that is expected for a failure this pass made.
            path = urlsplit(request.url).path
            if request.failure == "net::ERR_ABORTED" and any(
                path == expected for _, expected in self.expected_status
            ):
                return
            sink["failed_requests"].append({"url": request.url, "error": request.failure})

        page.on("requestfailed", failed)

        def response(resp):
            path = urlsplit(resp.url).path
            if resp.status >= 400 and (resp.status, path) not in self.expected_status:
                sink["http_errors"].append({"url": resp.url, "status": resp.status})

        page.on("response", response)
        if viewer:
            spec = self.host.credentials[viewer]
            page.goto(self.base + "/auth/login/")
            page.fill("input[name=username]", spec["name"])
            page.fill("input[name=password]", spec["password"])
            page.click("form button[type=submit], form input[type=submit]")
            page.wait_for_load_state("networkidle")
            assert "/auth/login" not in page.url, f"{viewer} login did not complete: {page.url}"
        self.pages[key] = page
        return page

    def planes(self, page):
        """Plane name -> pk, exactly as this viewer's /map/ lists them."""
        page.goto(self.base + "/map/")
        found = {}
        for link in page.locator("a[href^='/map/']").all():
            match = re.fullmatch(r"/map/(\d+)/", link.get_attribute("href") or "")
            if match:
                found[link.inner_text().strip()] = int(match.group(1))
        return found

    def tiles(self, page, plane_id):
        response = page.request.get(f"{self.base}/api/v1/planes/{plane_id}/tiles/")
        assert response.status == 200, response.status
        payload = response.json()
        assert not payload.get("next"), "Tile feed paginated; the pass reads one page"
        return payload["results"]

    def live(self, page, plane_id):
        page.goto(f"{self.base}/map/{plane_id}/live/", wait_until="networkidle")
        self.ready(page)

    def ready(self, page):
        # The room-list toggle unhides only after the tile feed has drawn.
        expect(page.locator("#evennia-maps-list-toggle")).to_be_visible()
        assert not page.locator(".evennia-maps-error").count(), page.locator(
            ".evennia-maps-error"
        ).all_inner_texts()
        page.wait_for_timeout(300)  # fitBounds animates.

    def cells(self, page):
        return page.evaluate(CELLS_JS)

    def hover_label(self, page, cell):
        page.mouse.move(cell["x"] + cell["w"] / 2, cell["y"] + cell["h"] / 2)
        tooltip = page.locator(".leaflet-tooltip").last
        expect(tooltip).to_be_visible()
        return tooltip.inner_text()

    def label_cells(self, page):
        """Hover every cell; room name -> (cell, tooltip text). Overlays must be off."""
        labelled = {}
        for cell in self.cells(page):
            text = self.hover_label(page, cell)
            # A portal's first line goes on to name its destinations after " · ".
            name = text.splitlines()[0].split(" · ")[0].strip()
            labelled[name] = (cell, text)
        page.mouse.move(1, 1)
        return labelled

    def layout(self, page, tiles, label):
        box = page.locator("#evennia-maps-live").bounding_box()
        return place_cells(self.cells(page), box, tiles, label)

    def grid_check(self, page, tiles, label):
        """`layout`, then hover every cell to confirm the tooltip names its room."""
        layout, by_room = self.layout(page, tiles, label)
        assert len(by_room) == len(tiles), (label, layout)
        labelled = self.label_cells(page)
        assert set(labelled) == set(by_room), (label, sorted(labelled), sorted(by_room))
        for name, (cell, _) in labelled.items():
            assert (cell["x"], cell["y"]) == (by_room[name]["x"], by_room[name]["y"]), (
                label,
                name,
            )
        return layout, labelled

    def overlay(self, page, name, on):
        box = page.locator(".leaflet-control-layers-overlays label", has_text=name).locator("input")
        if box.is_checked() != on:
            box.click()
        page.wait_for_timeout(200)

    def base_layer(self, page, name):
        page.locator(".leaflet-control-layers-base label", has_text=name).locator("input").check()
        page.wait_for_timeout(600)

    def zoom_to_limit(self, page, direction):
        button = page.locator(f".leaflet-control-zoom-{direction}")
        for _ in range(12):
            if "leaflet-disabled" in (button.get_attribute("class") or ""):
                break
            button.click()
            page.evaluate(SETTLED_JS)
        assert "leaflet-disabled" in (button.get_attribute("class") or "")

    def panel(self, page):
        panel = page.locator("#evennia-maps-panel")
        expect(panel).to_be_visible()
        expect(panel).not_to_have_attribute("aria-busy", "true")
        return panel

    def panel_contents(self, page):
        panel = self.panel(page)
        return {
            "title": panel.locator(".evennia-maps-panel-title").inner_text(),
            "meta": panel.locator(".evennia-maps-panel-meta").all_inner_texts(),
            "sections": panel.locator("h3").all_inner_texts(),
            "items": {
                section.locator("h3").inner_text(): section.locator("li").all_inner_texts()
                for section in panel.locator("section").all()
            },
            "links": [
                {"text": link.inner_text(), "href": link.get_attribute("href")}
                for link in panel.locator("a").all()
            ],
            "text": panel.inner_text(),
        }

    def links_resolve(self, page, links):
        statuses = {}
        for link in links:
            response = page.request.get(self.base + link["href"])
            statuses[link["href"]] = response.status
        assert all(status == 200 for status in statuses.values()), statuses
        return statuses

    def open_room(self, page, labelled, name):
        cell, _ = labelled[name]
        page.mouse.click(cell["x"] + cell["w"] / 2, cell["y"] + cell["h"] / 2)
        contents = self.panel_contents(page)
        assert contents["title"] == name, contents
        return contents

    # -- checklist ---------------------------------------------------------

    def entry(self):
        page = self.player
        names = sorted(self.player_planes)
        self.note("player_planes", names)
        for plane in (OVERWORLD, UNDERCROFT, INTERIOR, "Sandbox Scratch"):
            assert plane in self.player_planes, names
        self.shot(page, "map-index-player", full_page=True)
        page.goto(f"{self.base}/map/{self.ids[OVERWORLD]}/")
        svg = page.locator("svg.evennia-maps-svg")
        expect(svg).to_be_visible()
        drawn = svg.evaluate(
            """svg => [...svg.querySelectorAll('g.evennia-maps-tile')].map((g) => {
              const cell = g.querySelector('image, rect');
              const r = cell.getBoundingClientRect();
              const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
              return {title: g.querySelector('title').textContent,
                      kind: cell.getAttribute('class'),
                      x: +cell.getAttribute('x'), y: +cell.getAttribute('y'),
                      hit: hit === cell && hit.parentNode.querySelector('title').textContent};
            })"""
        )
        tiles = self.feed[OVERWORLD]
        by_room = {
            tile["room_name"]: next(d for d in drawn if d["title"].startswith(tile["room_name"]))
            for tile in tiles
        }
        assert len(drawn) == len(tiles), drawn
        archive, plaza = by_room["The Archive"], by_room["Sandbox Plaza"]
        assert archive["x"] == plaza["x"] and archive["y"] < plaza["y"], (archive, plaza)
        # Terrain is drawn beneath: a cell is an outline that still takes the
        # pointer, so its title shows on hover.
        for name, cell in by_room.items():
            assert cell["kind"] == "evennia-maps-outline", (name, cell)
            assert cell["hit"] == cell["title"], (name, cell)
        self.note("static_overworld", by_room)
        for hidden in ("The Warren", "Arrival Hall", "Posing Studio"):
            assert hidden not in page.content(), hidden
        self.shot(page, "map-static-overworld-player", full_page=True)
        self.static_blend(page)
        self.live(page, self.ids[OVERWORLD])
        assert page.evaluate("window.L && L.version") == "1.9.4"
        # leaflet.css positions the panes; without it they fall into normal flow.
        assert (
            page.evaluate("getComputedStyle(document.querySelector('.leaflet-pane')).position")
            == "absolute"
        )
        cells = self.cells(page)
        assert cells and all(cell["loaded"] for cell in cells), cells
        layout, labelled = self.grid_check(page, tiles, "overworld fitted")
        archive, plaza = layout["cells"]["The Archive"], layout["cells"]["Sandbox Plaza"]
        assert archive[0] == plaza[0] and archive[1] == plaza[1] - 1, layout
        assert "The Warren" not in labelled
        self.note("overworld_fitted", layout)
        self.shot(page, "live-overworld-player")
        self.labelled = labelled

    def static_blend(self, page):
        """The static map's own drawing, enlarged to 128 px a cell."""
        page.evaluate(
            """() => { const svg = document.querySelector('svg.evennia-maps-svg');
              for (const side of ['width', 'height']) {
                svg.setAttribute(side, svg.getAttribute(side) * 4); } }"""
        )
        boxes = page.evaluate(
            """() => {
              const cells = [...document.querySelectorAll('.evennia-maps-svg .evennia-maps-tile')];
              const named = (name) => cells.find(
                (g) => g.querySelector('title').textContent.startsWith(name)).querySelector('rect');
              named('The Causeway').scrollIntoView({block: 'center', inline: 'center'});
              // On whole pixels, so a sample is a known depth from a border.
              const left = named('The Causeway').getBoundingClientRect().left;
              document.querySelector('.evennia-maps-svg').style.marginLeft =
                `${Math.ceil(left) - left}px`;
              return ['Harbor Steps', 'The Causeway'].map((name) => {
                const r = named(name).getBoundingClientRect();
                return {x: r.left, y: r.top, w: r.width, h: r.height}; });
            }"""
        )
        page.mouse.move(1, 1)
        tiles = [t for t in self.feed[OVERWORLD] if t["room_name"] in (QUIET, "The Causeway")]
        rooms = self.colours(page, tiles)["rooms"]
        centres = [(b["x"] + b["w"] / 2, b["y"] + b["h"] / 2) for b in boxes]
        found = self.painted(page, centres)
        assert close(found[0], rooms[QUIET]) and close(found[1], rooms["The Causeway"]), found
        strays = self.edge_strays(page, *boxes, rooms[QUIET], rooms["The Causeway"])
        self.note("static_blended_edge", {"rows_showing_the_other": strays})
        self.shot(page, "map-static-blended-edge")

    def geometry_at_limits(self):
        page = self.player
        tiles = self.feed[OVERWORLD]
        for overlay in OVERLAYS:
            self.overlay(page, overlay, True)
        for direction, label in (("out", "min"), ("in", "max")):
            self.zoom_to_limit(page, direction)
            zoom = {"zoom": label}
            layout, _ = self.layout(page, tiles, f"overworld zoom {label}")
            zoom.update(layout)
            pins = page.evaluate(PINS_JS)
            # Where each kind of pin belongs, from the fitted grid, clipped or
            # not: the heatmap and the portal glyph at the cell's centre, lore
            # in its top-right corner and hangouts top-left, PIN_PX square.
            (left, top), pitch = layout["origin_px"], layout["pitch_px"]
            half = PIN_PX / 2
            feed = {tile["room_name"]: tile for tile in tiles}
            expected = {"heatmap": [], "lore": [], "hangouts": [], "portal": []}
            for name, (column, row) in layout["cells"].items():
                tile = feed[name]
                x0, y0 = left + column * pitch, top + row * pitch
                centre = (x0 + pitch / 2, y0 + pitch / 2)
                if heat_weight(tile):
                    expected["heatmap"].append(centre)
                if tile["portals"]:
                    expected["portal"].append(centre)
                if tile["has_lore"]:
                    expected["lore"].append((x0 + pitch - half, y0 + half))
                if tile["hangout_type"]:
                    expected["hangouts"].append((x0 + half, y0 + half))
            offsets = []
            for kind, markers in pins.items():
                assert len(markers) == len(expected[kind]), (label, kind, markers)
                for marker in markers:
                    nearest = min(
                        expected[kind],
                        key=lambda c, m=marker: (c[0] - m["cx"]) ** 2 + (c[1] - m["cy"]) ** 2,
                    )
                    offsets.append(
                        max(abs(nearest[0] - marker["cx"]), abs(nearest[1] - marker["cy"]))
                    )
                    zoom.setdefault("pin_size_px", {}).setdefault(kind, [marker["w"], marker["h"]])
            for kind in ("lore", "hangouts"):
                for marker in pins[kind]:
                    assert abs(marker["w"] - PIN_PX) <= 1 and abs(marker["h"] - PIN_PX) <= 1, (
                        label,
                        kind,
                        marker,
                    )
            assert max(offsets) <= 1.5, (label, max(offsets))
            zoom["max_pin_offset_px"] = max(offsets)
            self.note(f"overworld_zoom_{label}", zoom)
            self.shot(page, f"live-overworld-zoom-{label}")
        for overlay in OVERLAYS:
            self.overlay(page, overlay, overlay in DEFAULT_ON)

    def terrain(self):
        page = self.player
        legend = page.locator(".evennia-maps-terrain-key")
        expect(legend).to_be_visible()
        rows = legend.locator("li")
        entries = []
        for index in range(rows.count()):
            row = rows.nth(index)
            swatch = row.locator(".evennia-maps-swatch")
            tag = swatch.evaluate("node => node.tagName.toLowerCase()")
            loaded = swatch.evaluate("node => node.tagName !== 'IMG' || node.naturalWidth > 0")
            entries.append({"label": row.inner_text().strip(), "swatch": tag, "loaded": loaded})
        self.note("terrain_legend", entries)
        feed = {tile["room_name"]: tile for tile in self.feed[OVERWORLD]}
        scrub = feed["The Causeway"]["terrain_label"]
        labels = {entry["label"]: entry for entry in entries}
        assert labels.get(scrub, {}).get("swatch") == "span", entries
        assert all(entry["loaded"] for entry in entries), entries
        sprited = {t["terrain_label"] for t in feed.values() if t["sprite_url"]}
        assert {e["label"] for e in entries if e["swatch"] == "img"} == sprited, entries
        causeway, causeway_text = self.labelled["The Causeway"]
        assert causeway["kind"] == "outline", causeway
        assert scrub in causeway_text and "The Waterfront" in causeway_text, causeway_text
        washed = page.locator('path.evennia-maps-outline[fill-opacity="0.25"]')
        assert washed.count() == 0
        page.mouse.move(causeway["x"] + causeway["w"] / 2, causeway["y"] + causeway["h"] / 2)
        page.wait_for_timeout(150)
        assert washed.count() == 1
        box = washed.bounding_box()
        assert abs(box["x"] - causeway["x"]) <= 2 and abs(box["y"] - causeway["y"]) <= 2, box
        self.shot(page, "live-hover")
        page.mouse.move(1, 1)
        page.wait_for_timeout(150)
        assert washed.count() == 0

    def fallback_contrast(self):
        # The seed puts one fallback swatch beside sprites so the difference
        # can be seen. Sample what was actually drawn, cell by cell.
        page = self.player
        self.settle(page)
        tiles = {tile["room_name"]: tile for tile in self.feed[OVERWORLD]}
        names = [name for name, tile in tiles.items() if not tile["portals"]]
        painted = dict(zip(names, self.painted(page, self.centres(names)), strict=True))
        causeway = tiles["The Causeway"]
        assert causeway["terrain_color"] and not causeway["sprite_url"], causeway
        distances = {
            name: round(rgb_distance(painted[name], painted["The Causeway"]))
            for name in names
            if tiles[name]["sprite_url"]
        }
        self.note("fallback_contrast", {"painted": painted, "rgb_distance": distances})
        closest = min(distances, key=distances.get)
        assert distances[closest] >= 48, (
            f"The Causeway's {causeway['terrain_color']} is hard to tell from {closest} "
            f"(RGB distance {distances[closest]})"
        )

    # -- drawn terrain -----------------------------------------------------

    def painted(self, page, points):
        """The RGB on screen at each (x, y)."""
        png = base64.b64encode(page.screenshot()).decode()
        return page.evaluate(PIXELS_JS, [png, [[int(x), int(y)] for x, y in points]])

    def colours(self, page, tiles):
        return page.evaluate(COLOURS_JS, tiles)

    def settle(self, page):
        """Nothing over the terrain but the cells: no glow, pointer or tooltip."""
        self.overlay(page, "Active now", False)
        page.mouse.move(1, 1)
        expect(page.locator(".leaflet-tooltip")).to_have_count(0)

    def centres(self, names):
        """The middles of cells as last labelled."""
        cells = [self.labelled[name][0] for name in names]
        return [(cell["x"] + cell["w"] / 2, cell["y"] + cell["h"] / 2) for cell in cells]

    def edge_strays(self, page, west, east, west_rgb, east_rgb):
        """Rows, 3 px either side of two cells' shared border, that show the other's terrain."""
        rows = [west["y"] + at for at in range(2, int(west["h"]) - 2)]
        # The third pixel in from the border, on each side.
        inside_west = self.painted(page, [(east["x"] - 3, y) for y in rows])
        inside_east = self.painted(page, [(east["x"] + 2, y) for y in rows])
        strays = [
            sum(close(rgb, east_rgb) for rgb in inside_west),
            sum(close(rgb, west_rgb) for rgb in inside_east),
        ]
        assert min(strays) >= 10, ("the border is not a drawn edge", strays)
        return strays

    def visible_centres(self, page, by_room):
        """Room -> its cell's middle, for cells whose middle is on show in the map."""
        found = {}
        for name, cell in by_room.items():
            # A quarter in: a portal's glyph covers its middle. A tiny portal
            # is all border and glyph.
            if cell["kind"] == "portal" and cell["w"] < 16:
                continue
            part = 0.25 if cell["kind"] == "portal" else 0.5
            point = [cell["x"] + cell["w"] * part, cell["y"] + cell["h"] * part]
            if page.evaluate(
                "([x, y]) => { const hit = document.elementFromPoint(x, y);"
                " return !!(hit && hit.closest('.leaflet-overlay-pane')); }",
                point,
            ):
                found[name] = point
        return found

    def art_check(self, page, tiles, label, colours=True):
        """One terrain layer, lined up with the cells, each cell its own colour."""
        layout, by_room = self.layout(page, tiles, label)
        at = {tile["room_name"]: [tile["x"], tile["y"]] for tile in tiles}
        art = page.evaluate(ART_JS, [at[name] for name in by_room])
        assert art["groups"] == 1 and art["drawings"] == 1, (label, art)
        assert abs(art["pitch"] - layout["pitch_px"]) <= 0.5, (label, art, layout)
        for (name, cell), (x, y) in zip(by_room.items(), art["corners"], strict=True):
            # Leaflet rounds a cell's corners to whole pixels.
            assert abs(x - cell["x"]) <= 1 and abs(y - cell["y"]) <= 1, (label, name, x, y, cell)
        if not colours:
            return {"pitch_px": layout["pitch_px"]}
        expected = self.colours(page, tiles)["rooms"]
        points = self.visible_centres(page, by_room)
        assert points, label
        found = dict(zip(points, self.painted(page, points.values()), strict=True))
        wrong = {n: (rgb, expected[n]) for n, rgb in found.items() if not close(rgb, expected[n])}
        assert not wrong, (label, wrong)
        return {"pitch_px": layout["pitch_px"], "painted": found}

    def zoom(self, page, direction, steps):
        for _ in range(steps):
            page.locator(f".leaflet-control-zoom-{direction}").click()
            page.evaluate(SETTLED_JS)

    def route_feed(self, page, change):
        """Serve the overworld feed with its results passed through `change`; returns undo."""
        path = f"/api/v1/planes/{self.ids[OVERWORLD]}/tiles/"

        def is_tile_feed(url):
            return urlsplit(url).path == path

        def handler(route):
            response = route.fetch()
            payload = response.json()
            payload["results"] = change(payload["results"])
            payload["count"] = len(payload["results"])
            route.fulfill(response=response, json=payload)

        page.route(is_tile_feed, handler)
        return lambda: page.unroute(is_tile_feed, handler)

    def blended_edges(self):
        page = self.player
        tiles = self.feed[OVERWORLD]
        by_name = {tile["room_name"]: tile for tile in tiles}
        self.settle(page)
        noted = {"fitted": self.art_check(page, tiles, "blend fitted")}
        assert noted["fitted"]["pitch_px"] >= 128, noted
        cells = {name: cell for name, (cell, _) in self.labelled.items()}
        colours = self.colours(page, tiles)
        rooms, canvas = colours["rooms"], colours["canvas"]
        harbor, causeway = cells[QUIET], cells["The Causeway"]
        noted["harbor_causeway_rows"] = self.edge_strays(
            page, harbor, causeway, rooms[QUIET], rooms["The Causeway"]
        )

        def along(cell, side, depth):
            """Points along one side, `depth` px inside the cell (outside if negative)."""
            span = [part / 100 for part in range(12, 89, 2)]
            x0, y0, x1, y1 = cell["x"], cell["y"], cell["x"] + cell["w"], cell["y"] + cell["h"]
            if side in "ns":
                y = y0 + depth if side == "n" else y1 - depth
                return [(x0 + cell["w"] * part, y) for part in span]
            x = x0 + depth if side == "w" else x1 - depth
            return [(x, y0 + cell["h"] * part) for part in span]

        # A crisp cell keeps a straight border, and so does whatever is beside it.
        opposite = {"n": "s", "s": "n", "e": "w", "w": "e"}
        crisp = (
            ("Sandbox Plaza", "w", GARDEN),
            ("Sandbox Plaza", "s", QUIET),
            ("The Archive", "n", "The Overlook"),
        )
        for name, side, other in crisp:
            assert by_name[name]["blend"]["rank"] is None, by_name[name]
            for cell, edge in ((name, side), (other, opposite[side])):
                found = self.painted(page, along(cells[cell], edge, 3))
                assert all(close(rgb, rooms[cell]) for rgb in found), (cell, edge, found)
        # Terrain runs straight to an empty side, and not past it.
        for name, sides in (("The Overlook", "nwe"), (GARDEN, "nws"), (QUIET, "ws")):
            for side in sides:
                inner = self.painted(page, along(cells[name], side, 3))
                outer = self.painted(page, along(cells[name], side, -4))
                assert all(close(rgb, rooms[name]) for rgb in inner), (name, side, inner)
                assert all(close(rgb, canvas) for rgb in outer), (name, side, outer)
        self.shot(page, "live-blended-edges")

        self.zoom_to_limit(page, "in")
        noted["max"] = self.art_check(page, tiles, "blend zoom max")
        self.shot(page, "live-blended-zoom-max")
        self.zoom_to_limit(page, "out")
        # At the last step a cell is 2 px wide and its outline covers it.
        noted["min"] = self.art_check(page, tiles, "blend zoom min", colours=False)
        self.zoom(page, "in", 1)
        noted["min + 1"] = self.art_check(page, tiles, "blend zoom min + 1")

        # Four cells that all blend draw one whole piece, which the seeded map
        # never does: a higher terrain in the north-east corner alone.
        low, high = QUIET, "The Causeway"
        # The pieces at each corner point, as blending.blend_tiles() gives them.
        points = {
            (0, 2): [[0, 24]],
            (1, 2): [[0, 24], [0, 28], [1, 26]],
            (2, 2): [[1, 28]],
            (0, 1): [[0, 20], [0, 24]],
            (1, 1): [[0, 15], [1, 2]],
            (2, 1): [[0, 16], [0, 28], [1, 17]],
            (0, 0): [[0, 20]],
            (1, 0): [[0, 16], [0, 20]],
            (2, 0): [[0, 16]],
        }

        def two_by_two(results):
            """Three low cells and a high one in the north-east."""
            source = {tile["room_name"]: tile for tile in results}
            made = []
            for x, y in ((0, 1), (1, 1), (0, 0), (1, 0)):
                rank = int((x, y) == (1, 1))
                around = [(x, y + 1), (x + 1, y + 1), (x + 1, y), (x, y)]
                made.append(
                    {
                        **source[high if rank else low],
                        "x": x,
                        "y": y,
                        "room_id": 900 + len(made),
                        "room_name": f"Block {x} {y}",
                        "blend": {"rank": rank, "corners": [points[point] for point in around]},
                    }
                )
            return made

        undo = self.route_feed(page, two_by_two)
        try:
            self.live(page, self.ids[OVERWORLD])
            self.settle(page)
            cell = self.label_cells(page)["Block 1 1"][0]
            page.mouse.move(1, 1)
            expect(page.locator(".leaflet-tooltip")).to_have_count(0)
            assert cell["w"] >= 128, cell
            # In from the shared corner, the cell's south-west one.
            near, far = self.painted(
                page,
                [(cell["x"] + px, cell["y"] + cell["h"] - px) for px in (10, 30)],
            )
            assert close(near, rooms[low]) and close(far, rooms[high]), (near, far, rooms)
            noted["whole_piece"] = {"10 px in": near, "30 px in": far}
            self.shot(page, "live-blended-block")
        finally:
            undo()

        # A see-through sprite shows the tile colour, not the canvas, on a
        # crisp and on a blending cell. A terrain named like a property every
        # object has, or a tile without blend data, doesn't stop the map.
        clear = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg'/%3E"
        changes = {
            "Market Row": {"terrain": "constructor", "sprite_url": clear},
            QUIET: {"sprite_url": clear},
            "The Overlook": {"blend": None},
        }

        def unusual(results):
            return [{**tile, **changes.get(tile["room_name"], {})} for tile in results]

        undo = self.route_feed(page, unusual)
        try:
            self.live(page, self.ids[OVERWORLD])
            self.settle(page)
            found = dict(zip(changes, self.painted(page, self.centres(changes)), strict=True))
            assert close(found["Market Row"], colours["tile"]), (found, colours)
            assert close(found[QUIET], colours["tile"]), (found, colours)
            assert close(found["The Overlook"], rooms["The Overlook"]), (found, rooms)
            noted["unusual_tiles"] = found
        finally:
            undo()
        self.note("blended_edges", noted)

    def terrain_follows_a_drag(self):
        # Leaflet updates its drawings when a drag ends; the terrain must not
        # wait for that.
        page = self.player
        tiles = self.feed[OVERWORLD]
        self.settle(page)
        self.zoom_to_limit(page, "in")
        self.zoom(page, "out", 1)
        box = page.locator("#evennia-maps-live").bounding_box()
        view_x, top, height = box["x"] + box["width"] / 2, box["y"], box["height"]

        def overlook():
            _, by_room = self.layout(page, tiles, "drag")
            cell = by_room["The Overlook"]
            return cell["x"] + cell["w"] / 2, cell["y"] + cell["h"] / 2

        def drag(dx, dy, release=True):
            """Drag the map by up to one screenful; the pointer starts where there is room."""
            x = view_x - dx / 2
            y = top + height / 2 - dy / 2
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x + dx, y + dy, steps=12)
            if release:
                # Hold still first, or Leaflet throws the map on.
                page.wait_for_timeout(200)
                page.mouse.up()
                page.wait_for_timeout(400)

        # Push the Overlook out past the top edge, level with the view's middle.
        for _ in range(12):
            x, y = overlook()
            dx = max(-400, min(400, view_x - x))
            dy = max(-0.8 * height, min(0.0, top - 0.3 * height - y))
            if abs(dx) < 2 and dy > -2:
                break
            drag(dx, dy)
        x, y = overlook()
        outside = (top - y) / height
        assert outside > 0.1, ("the Overlook started inside the drawn area", outside)
        assert (top + 60 - y) < 0.9 * height, ("too far to bring back in one drag", outside)
        down = top + 60 - y
        drag(0, down, release=False)
        try:
            expected = self.colours(page, tiles)["rooms"]["The Overlook"]
            found = self.painted(page, [(x, top + 60)])[0]
            self.shot(page, "live-blended-mid-drag")
        finally:
            page.mouse.up()
        self.note(
            "terrain_follows_a_drag",
            {"started_outside": round(outside, 2), "dragged_px": down, "painted": found},
        )
        assert close(found, expected), ("bare canvas mid-drag", found, expected)

    def redraws_only_when_it_must(self):
        page = self.open(self.browser, "alice")
        page.clock.install()
        self.live(page, self.ids[OVERWORLD])
        page.clock.pause_at(page.evaluate("Date.now()") + 1000)
        self.settle(page)
        group = "document.querySelector('g.evennia-maps-art')"

        def refreshed(action):
            with page.expect_response(lambda response: TILE_FEED.search(response.url)):
                action()
            page.wait_for_timeout(300)

        page.evaluate(f"() => {{ {group}.kept = true; }}")
        refreshed(lambda: page.clock.run_for(60_000))
        assert page.evaluate(f"{group}.kept") is True, "an unchanged refresh redrew the terrain"

        # Only Harbor's edges change, and one piece has a rank no tile has: the
        # floor is drawn again, that piece in the default swatch colour.
        def altered(results):
            harbor = next(tile for tile in results if tile["room_name"] == QUIET)
            harbor["blend"]["corners"][3].append([9, 20])
            return results

        undo = self.route_feed(page, altered)
        try:
            refreshed(lambda: page.clock.run_for(60_000))
        finally:
            undo()
        assert page.evaluate(f"{group}.kept") is None, "a neighbour's change did not redraw"
        tiles = self.feed[OVERWORLD]
        _, by_room = self.layout(page, tiles, "after a neighbour changed")
        assert len(by_room) == len(tiles), sorted(by_room)
        harbor = by_room[QUIET]
        south_west = (harbor["x"] + harbor["w"] / 4, harbor["y"] + harbor["h"] * 3 / 4)
        north_east = (harbor["x"] + harbor["w"] * 3 / 4, harbor["y"] + harbor["h"] / 4)
        colours = self.colours(page, tiles)
        unknown, own = self.painted(page, [south_west, north_east])
        assert close(unknown, colours["tile"]) and close(own, colours["rooms"][QUIET]), (
            unknown,
            own,
        )
        refreshed(lambda: page.clock.run_for(60_000))
        noted = {"unknown_rank": unknown, "restored": self.art_check(page, tiles, "restored")}

        # Floors share one drawing, which holds only the floor on show.
        for name in (UNDERCROFT, OVERWORLD, UNDERCROFT):
            self.base_layer(page, name)
            noted[f"on {name}"] = self.art_check(page, self.feed[name], f"terrain of {name}")
        held = []

        def hold_first(route):
            if held:
                route.continue_()
            else:
                held.append(route)

        page.route(TILE_FEED, hold_first)
        page.clock.run_for(60_000)
        for _ in range(50):
            if held:
                break
            page.wait_for_timeout(100)
        assert held, "no refresh to hold"
        self.base_layer(page, OVERWORLD)
        with page.expect_response(lambda response: TILE_FEED.search(response.url)):
            held[0].continue_()
        page.unroute(TILE_FEED, hold_first)
        page.wait_for_timeout(500)
        noted["switched mid-refresh"] = self.art_check(page, tiles, "switched mid-refresh")
        self.shot(page, "live-blended-after-floor-switches")
        page.close()
        self.note("redraws", noted)

    def blending_off(self):
        """A feed with no blend data, as when MAPS_TERRAIN_BLEND is unset."""
        page = self.player

        def without_blend(results):
            return [{**tile, "blend": None} for tile in results]

        undo = self.route_feed(page, without_blend)
        try:
            self.live(page, self.ids[OVERWORLD])
            tiles = without_blend(self.feed[OVERWORLD])
            _, labelled = self.grid_check(page, tiles, "blending off")
            kinds = {name: cell["kind"] for name, (cell, _) in labelled.items()}
            assert not page.locator(".leaflet-evennia-maps-art-pane").count()
            assert not page.locator("path.evennia-maps-outline").count()
            assert kinds.pop("The Causeway") == "blank", kinds
            assert kinds.pop("Consulate Hall") == "portal", kinds
            assert set(kinds.values()) == {"sprite"}, kinds
            swatch = page.locator("path.evennia-maps-tile-blank")
            before = swatch.get_attribute("fill")
            self.hover_label(page, labelled["The Causeway"][0])
            after = swatch.get_attribute("fill")
            assert before != after, (before, after)
            self.hover_label(page, labelled["Market Row"][0])
            page.wait_for_timeout(150)
            hovered = page.locator("img.evennia-maps-tile:hover").evaluate(
                "node => getComputedStyle(node).filter"
            )
            assert "brightness" in hovered, hovered
            self.shot(page, "live-blending-off")
        finally:
            undo()
        self.note(
            "blending_off",
            {"kinds": kinds, "swatch_fill": [before, after], "sprite_filter": hovered},
        )

    def floors(self):
        page = self.player
        bases = page.locator(".leaflet-control-layers-base label").all_inner_texts()
        bases = [text.strip() for text in bases]
        assert bases == [UNDERCROFT, OVERWORLD] or bases == [OVERWORLD, UNDERCROFT], bases
        self.overlay(page, "Recent activity", True)
        assert page.locator("path.evennia-maps-heatmap-marker").count() == 2
        self.overlay(page, "Recent activity", False)
        self.base_layer(page, UNDERCROFT)
        under, _ = self.grid_check(page, self.feed[UNDERCROFT], "undercroft")
        page.locator("#evennia-maps-list-toggle").click()
        listing = page.locator("#evennia-maps-list").inner_text()
        assert "The Cistern" in listing and "Market Row" not in listing, listing
        page.locator("#evennia-maps-list-toggle").click()
        self.overlay(page, "Recent activity", True)
        assert page.locator("path.evennia-maps-heatmap-marker").count() == 0
        self.shot(page, "live-undercroft-player")
        self.overlay(page, "Recent activity", False)
        self.base_layer(page, OVERWORLD)
        back, self.labelled = self.grid_check(page, self.feed[OVERWORLD], "overworld again")
        page.locator("#evennia-maps-list-toggle").click()
        listing = page.locator("#evennia-maps-list").inner_text()
        assert "Market Row" in listing and "The Cistern" not in listing, listing
        page.locator("#evennia-maps-list-toggle").click()
        self.overlay(page, "Recent activity", True)
        assert page.locator("path.evennia-maps-heatmap-marker").count() == 2
        self.overlay(page, "Recent activity", False)
        self.note("floors", {"base_layers": bases, "undercroft": under, "overworld": back})

    def go_to_links(self, contents):
        return [link for link in contents["links"] if link["text"].startswith("Go to ")]

    def portals(self):
        page = self.player
        portal_cells = [cell for cell, _ in self.labelled.values() if cell["kind"] == "portal"]
        assert len(portal_cells) == 1, portal_cells
        hall, hall_text = self.labelled["Consulate Hall"]
        assert hall["kind"] == "portal", hall
        # The tooltip names the room and its portal, then the usual detail.
        assert hall_text.splitlines()[0].strip() == "Consulate Hall · Consulate Lobby (in)", (
            hall_text
        )
        markers = page.evaluate(PINS_JS)["portal"]
        assert [marker["text"] for marker in markers] == ["\u2198"], markers
        # The Plaza has a `down` exit onto the Undercroft: a floor, not a portal.
        assert self.labelled["Sandbox Plaza"][0]["kind"] == "outline"
        self.shot(page, "live-portal-before-click")
        hall_panel = self.open_room(page, self.labelled, "Consulate Hall")
        to_interior = f"/map/{self.ids[INTERIOR]}/live/"
        assert self.go_to_links(hall_panel) == [
            {"text": "Go to doors → Consulate Lobby (in)", "href": to_interior}
        ], hall_panel
        self.shot(page, "live-portal-panel")
        with page.expect_navigation():
            page.locator(
                "#evennia-maps-panel a", has_text="Go to doors → Consulate Lobby (in)"
            ).click()
        assert urlsplit(page.url).path == to_interior, page.url
        self.ready(page)
        interior, interior_labelled = self.grid_check(page, self.feed[INTERIOR], "interior")
        assert (
            not page.locator(".leaflet-control-layers-base").count()
            or not page.locator(".leaflet-control-layers-base label").count()
        )
        lobby, lobby_text = interior_labelled["Consulate Lobby"]
        assert lobby["kind"] == "portal", lobby
        assert lobby_text.splitlines()[0].strip() == "Consulate Lobby · Consulate Hall (out)", (
            lobby_text
        )
        interior_portals = [tile for tile in self.feed[INTERIOR] if tile["portals"]]
        markers = page.evaluate(PINS_JS)["portal"]
        assert len(markers) == len(interior_portals), (markers, interior_portals)
        assert {marker["text"] for marker in markers} == {"\u2196"}, markers
        self.shot(page, "live-interior-after-portal")
        lobby_panel = self.open_room(page, interior_labelled, "Consulate Lobby")
        to_overworld = f"/map/{self.ids[OVERWORLD]}/live/"
        assert self.go_to_links(lobby_panel) == [
            {"text": "Go to out → Consulate Hall (out)", "href": to_overworld}
        ], lobby_panel
        self.shot(page, "live-interior-portal-panel")
        with page.expect_navigation():
            page.locator(
                "#evennia-maps-panel a", has_text="Go to out → Consulate Hall (out)"
            ).click()
        assert urlsplit(page.url).path == to_overworld, page.url
        self.ready(page)
        # Keep this rendered test independent of the seed's single door.
        # Add a second visible destination to the actual feed to exercise
        # agreement and disagreement on the same Leaflet marker.
        agreed = True
        feed_path = f"/api/v1/planes/{self.ids[OVERWORLD]}/tiles/"

        def is_tile_feed(url):
            return urlsplit(url).path == feed_path

        def with_second_portal(route):
            response = route.fetch()
            payload = response.json()
            for tile in payload["results"]:
                if tile["room_name"] == "Consulate Hall":
                    tile["portals"].append(
                        {
                            "direction": "in" if agreed else "neutral",
                            "destination_name": "Annex",
                            "exit_names": ["Annex", "Covered Walk"],
                            "plane_id": self.ids[INTERIOR],
                        }
                    )
            route.fulfill(response=response, json=payload)

        page.route(is_tile_feed, with_second_portal)
        try:
            self.live(page, self.ids[OVERWORLD])
            expect(
                page.locator(".evennia-maps-portal-marker.evennia-maps-portal-in")
            ).to_have_count(1)
            agreed = False
            self.live(page, self.ids[OVERWORLD])
            expect(
                page.locator(".evennia-maps-portal-marker.evennia-maps-portal-neutral")
            ).to_have_count(1)
            mixed = self.open_room(page, self.label_cells(page), "Consulate Hall")
            assert len(self.go_to_links(mixed)) == 2, mixed
            assert any(
                link["text"] == "Go to Covered Walk → Annex" for link in self.go_to_links(mixed)
            ), mixed
            self.shot(page, "live-mixed-portal-panel")
        finally:
            page.unroute(is_tile_feed, with_second_portal)
        self.live(page, self.ids[OVERWORLD])
        self.note(
            "portal",
            {
                "hall_tooltip": hall_text,
                "hall_panel": hall_panel,
                "interior": interior,
                "lobby_tooltip": lobby_text,
                "lobby_panel": lobby_panel,
                "back_to": page.url,
            },
        )

    def overlays(self):
        page = self.player
        names = page.locator(".leaflet-control-layers-overlays label").all_inner_texts()
        assert [name.strip() for name in names] == list(OVERLAYS), names
        found = {}
        centres = {
            name: (cell["x"] + cell["w"] / 2, cell["y"] + cell["h"] / 2)
            for name, (cell, _) in self.labelled.items()
        }

        def room_at(marker):
            return min(
                centres,
                key=lambda name: (
                    (centres[name][0] - marker["cx"]) ** 2 + (centres[name][1] - marker["cy"]) ** 2
                ),
            )

        for overlay, kind in PINNED.items():
            self.overlay(page, overlay, True)
            pins = page.evaluate(PINS_JS)[kind]
            found[overlay] = [
                {
                    "room": room_at(pin),
                    "size": [pin["w"], pin["h"]],
                    "text": pin["text"],
                    "class": pin["cls"],
                }
                for pin in pins
            ]
            self.shot(page, f"live-overlay-{kind}")
            self.overlay(page, overlay, False)
            assert not page.evaluate(PINS_JS)[kind], f"{overlay} did not clear"
        self.note("overlays", found)
        heat = {pin["room"]: pin["size"][0] for pin in found["Recent activity"]}
        assert set(heat) == {"The Archive", "Market Row"}, heat
        assert heat["The Archive"] > heat["Market Row"], heat
        lore_rooms = {tile["room_name"] for tile in self.feed[OVERWORLD] if tile["has_lore"]}
        assert {pin["room"] for pin in found["Lore pins"]} == lore_rooms, found["Lore pins"]
        hangouts = {pin["room"]: (pin["text"], pin["class"]) for pin in found["Hangouts"]}
        assert len(hangouts) == 3 and len({text for text, _ in hangouts.values()}) == 3, hangouts
        assert len({cls for _, cls in hangouts.values()}) == 3, hangouts

    def room_information(self):
        page = self.player
        tips = {name: text for name, (_, text) in self.labelled.items()}
        self.note("tooltips_player", tips)
        feed = {tile["room_name"]: tile for tile in self.feed[OVERWORLD]}
        for name, text in tips.items():
            # Portal tooltips keep the room's own detail too (#225).
            tile = feed[name]
            assert tile["terrain_label"] in text, (name, text)
            assert tile["primary_region_name"] in text, (name, text)
        assert "The Commons" in tips["Market Row"], tips
        assert "The Waterfront" in tips["Harbor Steps"], tips
        assert "Event soon" in tips["Market Row"], tips
        market = self.open_room(page, self.labelled, "Market Row")
        self.note("panel_market_row", market)
        for section in ("Recent logs", "Upcoming events"):
            assert section in market["sections"], market
        statuses = self.links_resolve(page, market["links"])
        self.shot(page, "live-panel-market-row")
        region = page.locator("#evennia-maps-panel .evennia-maps-panel-meta a")
        assert region.inner_text() == "The Commons"
        region.click()
        page.wait_for_load_state("networkidle")
        assert re.fullmatch(r"/regions/\d+/", urlsplit(page.url).path), page.url
        expect(page.locator("h1")).to_contain_text("The Commons")
        self.live(page, self.ids[OVERWORLD])
        self.labelled = self.label_cells(page)
        harbor = self.open_room(page, self.labelled, "Harbor Steps")
        assert any("The Waterfront" in line for line in harbor["meta"]), harbor
        self.links_resolve(page, harbor["links"])
        page.keyboard.press("Escape")
        archive = self.open_room(page, self.labelled, "The Archive")
        assert "Recent logs" in archive["sections"], archive
        self.links_resolve(page, archive["links"])
        page.keyboard.press("Escape")
        self.note("panel_harbor_steps", harbor)
        self.note("panel_archive", archive)
        self.note("panel_link_statuses", statuses)

    def consulate_hall_information(self):
        # #225: the seed's only active scene and one of its two upcoming events
        # sit on the portal tile. Its panel must reach them by mouse and by
        # keyboard, with the portal's Go to link alongside.
        page = self.player
        tile = next(t for t in self.feed[OVERWORLD] if t["room_name"] == "Consulate Hall")
        assert tile["has_active_scene"] and tile["upcoming_events"], tile
        cell, tooltip = self.labelled["Consulate Hall"]
        assert cell["kind"] == "portal" and cell["active"], cell
        assert "Live scene" in tooltip and "Event soon" in tooltip, tooltip
        panel = self.open_room(page, self.labelled, "Consulate Hall")
        assert panel["items"].get("Happening now") == ["Kickoff Rehearsal"], panel
        assert any("Sandbox Kickoff" in item for item in panel["items"]["Upcoming events"]), panel
        statuses = self.links_resolve(page, panel["links"])
        self.shot(page, "live-consulate-hall-panel")
        page.keyboard.press("Escape")
        expect(page.locator("#evennia-maps-panel")).to_be_hidden()

        page.locator("#evennia-maps-list-toggle").click()
        button = page.locator("#evennia-maps-list button", has_text="Consulate Hall")
        listing = button.inner_text()
        assert listing == "Consulate Hall (portal)", listing
        button.focus()
        page.keyboard.press("Enter")
        keyboard_panel = self.panel_contents(page)
        assert keyboard_panel["title"] == "Consulate Hall", keyboard_panel
        assert page.evaluate(
            "document.getElementById('evennia-maps-panel').contains(document.activeElement)"
        )
        for _ in range(20):
            if (
                page.evaluate("document.activeElement.textContent")
                == "Go to doors → Consulate Lobby (in)"
            ):
                break
            page.keyboard.press("Tab")
        else:
            raise AssertionError("Tab never reached the panel's Go to link")
        with page.expect_navigation():
            page.keyboard.press("Enter")
        assert urlsplit(page.url).path == f"/map/{self.ids[INTERIOR]}/live/", page.url
        self.note(
            "consulate_hall",
            {
                "feed": {
                    "has_active_scene": tile["has_active_scene"],
                    "active_scenes": [scene["title"] for scene in tile["active_scenes"]],
                    "upcoming_events": [event["title"] for event in tile["upcoming_events"]],
                    "portals": tile["portals"],
                },
                "cell": cell,
                "tooltip": tooltip,
                "panel": panel,
                "panel_link_statuses": statuses,
                "room_list": listing,
                "keyboard_go_to": page.url,
            },
        )

    def keyboard(self):
        page = self.player
        # A drag that starts on an outline leaves no focus ring.
        x, y = self.centres(["Sandbox Plaza"])[0]
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 60, y, steps=5)
        page.wait_for_timeout(200)
        page.mouse.up()
        page.wait_for_timeout(400)
        # This game's other stylesheets hide focus rings too, which a host's may
        # not, so ask with only the contrib's own in force.
        dragged = page.evaluate(
            """([x, y]) => {
              const node = document.elementFromPoint(x, y);
              const others = [...document.styleSheets].filter(
                (sheet) => !sheet.disabled && !(sheet.href || '').includes('/evennia_maps/'));
              others.forEach((sheet) => { sheet.disabled = true; });
              const ring = getComputedStyle(node).outlineStyle;
              others.forEach((sheet) => { sheet.disabled = false; });
              return {cls: node.getAttribute('class'), ring,
                      focused: node === document.activeElement};
            }""",
            [x + 60, y],
        )
        assert "evennia-maps-outline" in dragged["cls"] and dragged["focused"], dragged
        assert dragged["ring"] == "none", dragged
        # The cell keeps focus. Coming back to the window must not bring its
        # tooltip back with the pointer elsewhere.
        page.mouse.move(1, 1)
        expect(page.locator(".leaflet-tooltip")).to_have_count(0)
        tooltips = page.evaluate(
            """() => {
              const cell = document.activeElement;
              cell.blur();
              cell.focus();
              return [cell === document.activeElement,
                      document.querySelectorAll('.leaflet-tooltip').length];
            }"""
        )
        assert tooltips == [True, 0], tooltips
        self.live(page, self.ids[OVERWORLD])
        toggle = page.locator("#evennia-maps-list-toggle")
        for _ in range(120):
            page.keyboard.press("Tab")
            # Rooms are reached through the room list: an outline is no Tab
            # stop. (Its tabIndex reads -1 even when Chromium stops on it.)
            assert not page.evaluate(
                "document.activeElement.matches('path.evennia-maps-outline')"
            ), "Tab stopped on a map cell"
            if page.evaluate("document.activeElement.id") == "evennia-maps-list-toggle":
                break
        else:
            raise AssertionError("Tab never reached the room-list toggle")
        page.keyboard.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        for _ in range(40):
            page.keyboard.press("Tab")
            if page.evaluate("document.activeElement.textContent") == "Market Row":
                break
        else:
            raise AssertionError("Tab never reached the Market Row button")
        page.keyboard.press("Enter")
        contents = self.panel_contents(page)
        assert contents["title"] == "Market Row", contents
        assert page.evaluate(
            "document.getElementById('evennia-maps-panel').contains(document.activeElement)"
        )
        page.wait_for_timeout(400)
        cell = self.layout(page, self.feed[OVERWORLD], "keyboard")[1]["Market Row"]
        assert self._hit(page, cell) == "Market Row", cell
        box = page.locator("#evennia-maps-live").bounding_box()
        offset = (
            abs(cell["x"] + cell["w"] / 2 - (box["x"] + box["width"] / 2)),
            abs(cell["y"] + cell["h"] / 2 - (box["y"] + box["height"] / 2)),
        )
        page.keyboard.press("Escape")
        expect(page.locator("#evennia-maps-panel")).to_be_hidden()
        assert page.evaluate("document.activeElement.textContent") == "Market Row"
        page.keyboard.press("Enter")
        self.panel(page)
        page.locator(".evennia-maps-panel-close").click()
        expect(page.locator("#evennia-maps-panel")).to_be_hidden()
        assert page.evaluate("document.activeElement.textContent") == "Market Row"
        self.note(
            "keyboard",
            {"centre_offset_px": offset, "panel": contents["title"], "dragged_cell": dragged},
        )
        page.mouse.move(1, 1)
        assert max(offset) <= 24, (
            f"Market Row is {offset} px from the map centre once its panel opens"
        )

    def _hit(self, page, cell):
        text = self.hover_label(page, cell)
        page.mouse.move(1, 1)
        return text.splitlines()[0]

    def narrow(self):
        page = self.player
        self.shot(page, "live-desktop-overview")
        self.open_room(page, self.labelled, "Market Row")
        self.shot(page, "live-desktop-panel-open")
        page.keyboard.press("Escape")
        narrow = self.open(self.browser, "alice", NARROW)
        self.live(narrow, self.ids[OVERWORLD])
        width = narrow.evaluate("[innerWidth, document.documentElement.scrollWidth]")
        assert width[1] <= width[0], width
        narrow.locator("#evennia-maps-list-toggle").click()
        narrow.locator("#evennia-maps-list button", has_text="Market Row").click()
        panel = self.panel(narrow)
        rect = panel.bounding_box()
        viewport = narrow.evaluate("[innerWidth, innerHeight]")
        sheet = {
            "position": panel.evaluate("node => getComputedStyle(node).position"),
            "rect": rect,
            "viewport": viewport,
        }
        assert sheet["position"] == "fixed", sheet
        assert abs(rect["x"]) <= 1 and abs(rect["width"] - viewport[0]) <= 1, sheet
        assert abs(rect["y"] + rect["height"] - viewport[1]) <= 1, sheet
        assert rect["height"] <= viewport[1] * 0.6 + 1, sheet
        # Every panel link is the element actually under its own centre.
        for link in panel.locator("a").all():
            link.scroll_into_view_if_needed()
            assert link.evaluate(
                "node => { const r = node.getBoundingClientRect();"
                " return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)"
                " === node; }"
            ), link.inner_text()
        width = narrow.evaluate("[innerWidth, document.documentElement.scrollWidth]")
        assert width[1] <= width[0], width
        self.shot(narrow, "live-narrow-panel-open")
        narrow.keyboard.press("Escape")
        expect(narrow.locator("#evennia-maps-panel")).to_be_hidden()
        controls = {}
        for selector in (
            ".leaflet-control-zoom-in",
            ".leaflet-control-layers",
            "#evennia-maps-list-toggle",
            ".evennia-maps-activity-key summary",
            ".evennia-maps-terrain-key summary",
        ):
            control = narrow.locator(selector).first
            control.scroll_into_view_if_needed()
            controls[selector] = control.evaluate(
                "node => { const r = node.getBoundingClientRect();"
                " const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);"
                " return {inside: r.left >= 0 && r.right <= innerWidth, reachable: node.contains(hit)}; }"
            )
        assert all(c["inside"] and c["reachable"] for c in controls.values()), controls
        # On a phone both keys start closed; closed or open, they never overlap.
        keys = {"narrow closed": self.keys_apart(narrow)}
        assert not any(keys["narrow closed"]["open"]), keys
        for summary in narrow.locator(KEY_SUMMARIES).all():
            summary.click()
        keys["narrow open"] = self.keys_apart(narrow)
        assert all(keys["narrow open"]["open"]), keys
        keys["desktop"] = self.keys_apart(page)
        assert all(keys["desktop"]["open"]), keys
        self.shot(narrow, "live-narrow-overview", full_page=True)
        sheet["controls"] = controls
        sheet["keys"] = keys
        self.note("narrow", sheet)

    def apart(self, page, first, second):
        """The two elements are shown and their boxes don't intersect."""
        boxes = [page.locator(selector).bounding_box() for selector in (first, second)]
        assert all(boxes), (first, second, boxes)
        a, b = boxes
        apart = (
            a["x"] + a["width"] <= b["x"]
            or b["x"] + b["width"] <= a["x"]
            or a["y"] + a["height"] <= b["y"]
            or b["y"] + b["height"] <= a["y"]
        )
        assert apart, (first, second, boxes)
        return boxes

    def keys_apart(self, page):
        """Both map keys are shown and their boxes don't intersect."""
        boxes = self.apart(page, *KEYS)
        opened = [
            page.locator(f"{selector} details").evaluate("node => node.open") for selector in KEYS
        ]
        return {"boxes": boxes, "open": opened}

    def layers_reachable(self, page):
        """Layer label -> whether its checkbox is the element hit at its centre."""
        reachable = {}
        for box in page.locator(".leaflet-control-layers label").all():
            box.scroll_into_view_if_needed()
            reachable[box.inner_text().strip()] = box.locator("input").evaluate(
                "node => { const r = node.getBoundingClientRect();"
                " return document.elementFromPoint(r.left + r.width / 2,"
                " r.top + r.height / 2) === node; }"
            )
        return reachable

    def short_windows(self):
        found = {}
        for label, viewport in SHORT.items():
            page = self.open(self.browser, "alice", viewport)
            self.live(page, self.ids[OVERWORLD])
            # The keys start closed, so the stack in the lower corner stays
            # clear of the layer control above it, and every layer is reachable.
            opened = [page.locator(f"{key} details").evaluate("node => node.open") for key in KEYS]
            boxes = {key: self.apart(page, ".leaflet-control-layers", key) for key in KEYS}
            reachable = self.layers_reachable(page)
            assert set(OVERLAYS) <= set(reachable), (label, reachable)
            assert len(reachable) == len(OVERLAYS) + 2, (label, reachable)  # two floors
            assert all(reachable.values()), (label, reachable)
            assert not any(opened), (label, opened)
            self.shot(page, f"live-short-{label}")
            found[label] = {
                "viewport": viewport,
                "open": opened,
                "boxes": boxes,
                "reachable": reachable,
            }
        self.note("short_windows", found)

        # A host with more floors or terrains than the screen-size rule
        # expects: a taller layer control on a desktop screen still finds the
        # keys closed, clear of it, and every layer reachable.
        page = self.open(self.browser, "alice")
        page.add_init_script(
            "document.addEventListener('DOMContentLoaded', () => {"
            " const s = document.createElement('style');"
            " s.textContent = '.leaflet-control-layers-base label{min-height:140px}';"
            " document.head.appendChild(s); });"
        )
        self.live(page, self.ids[OVERWORLD])
        opened = [page.locator(f"{key} details").evaluate("node => node.open") for key in KEYS]
        assert not any(opened), ("tall layer control", opened)
        boxes = {key: self.apart(page, ".leaflet-control-layers", key) for key in KEYS}
        reachable = self.layers_reachable(page)
        assert set(OVERLAYS) <= set(reachable), ("tall layer control", reachable)
        assert all(reachable.values()), ("tall layer control", reachable)
        self.shot(page, "live-tall-layers")
        page.close()
        self.note("tall_layers", {"open": opened, "boxes": boxes, "reachable": reachable})

    def anonymous(self):
        overworld = self.ids[OVERWORLD]
        hidden = sorted(set(self.staff_planes.values()) - set(self.player_planes.values()))
        assert hidden, "No staff-only plane to compare against"
        private = hidden[0]
        for path in (f"/map/{private}/live/", f"/map/{private}/"):
            self.expected_status.add((404, path))
        self.expected_status.add((403, f"/api/v1/planes/{overworld}/tiles/"))
        page = self.open(self.browser, None)
        response = page.goto(f"{self.base}/map/{overworld}/live/")
        redirected = urlsplit(page.url).path
        assert response.status == 200 and redirected == f"/map/{overworld}/", page.url
        expect(page.locator("svg").first).to_be_visible()
        assert not page.locator(".evennia-maps-error").count()
        self.shot(page, "anonymous-live-redirect", full_page=True)
        hidden_live = page.goto(f"{self.base}/map/{private}/live/")
        hidden_static = page.goto(f"{self.base}/map/{private}/")
        feed = page.request.get(f"{self.base}/api/v1/planes/{overworld}/tiles/")
        anonymous_planes = self.planes(page)
        self.note(
            "anonymous",
            {
                "live_redirect": [f"/map/{overworld}/live/", redirected],
                "hidden_plane_live": hidden_live.status,
                "hidden_plane_static": hidden_static.status,
                "tiles_feed": feed.status,
                "planes": sorted(anonymous_planes),
            },
        )
        assert hidden_live.status == 404 and hidden_static.status == 404
        assert feed.status in (401, 403), feed.status
        assert set(anonymous_planes) <= set(self.player_planes), anonymous_planes

    def privacy(self):
        hidden = {
            name: pk for name, pk in self.staff_planes.items() if name not in self.player_planes
        }
        player = self.player
        for pk in hidden.values():
            for path in (f"/map/{pk}/", f"/map/{pk}/live/"):
                self.expected_status.add((404, path))
        statuses = {
            name: [
                player.request.get(f"{self.base}/map/{pk}/").status,
                player.request.get(f"{self.base}/map/{pk}/live/").status,
                player.request.get(f"{self.base}/api/v1/planes/{pk}/tiles/").status,
            ]
            for name, pk in hidden.items()
        }
        assert all(set(codes) == {404} for codes in statuses.values()), statuses
        staff = self.staff
        self.live(staff, self.ids[OVERWORLD])
        staff_cells, staff_labelled = self.grid_check(
            staff, self.staff_feed[OVERWORLD], "overworld staff"
        )
        assert "The Warren" in staff_labelled and "The Warren" not in self.labelled
        self.shot(staff, "live-overworld-staff")
        self.live(self.player, self.ids[OVERWORLD])
        # Layer controls name only floors this viewer may see.
        player_bases = self.player.locator(".leaflet-control-layers-base label").all_inner_texts()
        staff_bases = staff.locator(".leaflet-control-layers-base label").all_inner_texts()
        for name in hidden:
            assert name not in self.player.content(), name
        # A portal whose destination is private is drawn only for viewers who may follow it.
        frontier = "Frontier Demonstration"
        portals = {}
        if frontier in self.player_planes:
            for role, page in (("player", self.player), ("staff", staff)):
                self.live(page, self.ids[frontier])
                portals[role] = page.locator("path.evennia-maps-portal-cell").count()
            assert portals["staff"] > portals["player"], portals
            self.shot(staff, "live-frontier-staff")
            self.shot(self.player, "live-frontier-player")
        # A staff-only floor's layer control, and that a player cannot reach it.
        stacked = {}
        for name, pk in hidden.items():
            self.live(staff, pk)
            labels = staff.locator(".leaflet-control-layers-base label").all_inner_texts()
            if len(labels) > 1:
                stacked[name] = [label.strip() for label in labels]
        self.note(
            "privacy",
            {
                "hidden_from_player": hidden,
                "player_statuses": statuses,
                "staff_overworld": staff_cells,
                "player_base_layers": [t.strip() for t in player_bases],
                "staff_base_layers": [t.strip() for t in staff_bases],
                "frontier_portal_cells": portals,
                "staff_only_stacks": stacked,
            },
        )

    def presence(self):
        session = self.session
        for actor in ("alice", "bob", "staff", "browser-observer"):
            session.connect(actor)
        alice = self.host.credentials["alice"]["name"]
        bob = self.host.credentials["bob"]["name"]
        for name in (alice, bob):
            result = session.send("staff", f"tel {name}=Market Row")
            assert "Traceback" not in result["output"], result
        result = session.send("bob", "+unfindable on")
        assert "Traceback" not in result["output"], result
        viewers = {
            "same room (alice)": self.player,
            "elsewhere (browser-observer)": self.open(self.browser, "browser-observer"),
            "staff": self.staff,
        }
        seen = {}
        for label, page in viewers.items():
            self.live(page, self.ids[OVERWORLD])
            feed = next(
                tile
                for tile in self.tiles(page, self.ids[OVERWORLD])
                if tile["room_name"] == "Market Row"
            )
            labelled = self.label_cells(page)
            panel = self.open_room(page, labelled, "Market Row")
            here = " ".join(panel["items"].get("Here now", []))
            seen[label] = {
                "feed_present": feed["present"],
                "tooltip": labelled["Market Row"][1],
                "panel_here_now": here,
            }
            self.shot(page, f"presence-{label.split(' ')[0]}")
            page.keyboard.press("Escape")
        self.note("presence", seen)
        same, elsewhere, staff = (seen[label] for label in viewers)
        assert bob in same["panel_here_now"] and alice in same["panel_here_now"], same
        assert alice in elsewhere["panel_here_now"] and bob not in elsewhere["panel_here_now"], (
            elsewhere
        )
        assert bob not in json.dumps(elsewhere["feed_present"]), elsewhere
        assert bob in staff["panel_here_now"], staff
        assert "1 here" in elsewhere["tooltip"], elsewhere
        assert "2 here" in same["tooltip"] and "2 here" in staff["tooltip"], seen

    def active_scene_highlight(self):
        # The seed's only active scene is on a portal, whose border takes the
        # active colour; opening a second scene shows it on an ordinary tile.
        hall, hall_text = self.labelled["Consulate Hall"]
        assert hall["kind"] == "portal" and hall["active"], hall
        assert "Live scene" in hall_text, hall_text
        alice = self.host.credentials["alice"]["name"]
        self.session.send("staff", f"tel {alice}=Market Row")
        result = self.session.send("alice", "+scene/open Map acceptance")
        assert re.search("opened|created|Scene #", result["output"], re.I), result["output"]
        page = self.player
        self.live(page, self.ids[OVERWORLD])
        labelled = self.label_cells(page)
        market, text = labelled["Market Row"]
        assert market["active"], market
        # The border really has the active colour, and the portal beside it,
        # which shares a border line, is drawn first.
        border = page.locator("path.evennia-maps-outline.evennia-maps-tile-active").evaluate_all(
            """nodes => nodes.map((node) => ({stroke: getComputedStyle(node).stroke,
              over: [...document.querySelectorAll('path.evennia-maps-portal-cell')].every(
                (portal) => portal.compareDocumentPosition(node)
                  & Node.DOCUMENT_POSITION_FOLLOWING)}))"""
        )
        assert border == [{"stroke": "rgb(255, 206, 84)", "over": True}], border
        assert "Live scene" in text, text
        panel = self.open_room(page, labelled, "Market Row")
        assert "Happening now" in panel["sections"], panel
        self.links_resolve(page, panel["links"])
        page.keyboard.press("Escape")
        self.zoom_to_limit(page, "in")
        self.shot(page, "live-active-scene-zoom-max")
        self.zoom_to_limit(page, "out")
        self.shot(page, "live-active-scene-zoom-min")
        self.live(page, self.ids[OVERWORLD])
        self.shot(page, "live-active-scene-fitted")
        self.note(
            "active_scene",
            {"consulate_hall": hall, "market_row": market, "tooltip": text, "panel": panel},
        )

    # -- activity --------------------------------------------------------

    def roleplay_in(self, room):
        """Alice and Bob pose in `room` until both their tracker sessions activate."""
        for actor in ("alice", "bob"):
            # Log in first: connecting expects the character's home room.
            self.session.connect(actor)
            name = self.host.credentials[actor]["name"]
            result = self.session.send("staff", f"tel {name}={room}")
            assert "Traceback" not in result["output"], result
        for index in range(3):
            for actor in ("alice", "bob"):
                result = self.session.send(actor, f"pose keeps the map busy {index}.")
                assert "Traceback" not in result["output"], result

    def glows(self, page, labelled):
        """Room name -> the Active now glow drawn around its cell."""
        centres = {
            name: (cell["x"] + cell["w"] / 2, cell["y"] + cell["h"] / 2)
            for name, (cell, _) in labelled.items()
        }
        found = {}
        for glow in page.evaluate(GLOWS_JS):
            cx, cy = glow["x"] + glow["w"] / 2, glow["y"] + glow["h"] / 2
            room = min(centres, key=lambda n: (centres[n][0] - cx) ** 2 + (centres[n][1] - cy) ** 2)
            assert room not in found, ("two glows on one cell", room)
            found[room] = glow
        return found

    def activity_key(self, page):
        box = page.locator(".evennia-maps-activity-key")
        return box.inner_text() if box.is_visible() else ""

    def active_now(self):
        self.session.send("bob", "+unfindable off")
        self.roleplay_in(GARDEN)
        # Someone simply standing in a room, with no scene or roleplay, never
        # lights it (D7). Sent home whatever happens, so later cases find the
        # observer where they expect.
        observer = self.host.credentials["browser-observer"]["name"]
        self.session.connect("browser-observer")
        try:
            result = self.session.send("staff", f"tel {observer}={QUIET}")
            assert "Traceback" not in result["output"], result
            self.active_now_checks(observer)
        finally:
            self.session.send("browser-observer", "home")

    def active_now_checks(self, observer):
        bob = self.host.credentials["bob"]["name"]
        page = self.player
        self.live(page, self.ids[OVERWORLD])
        feed = {t["room_name"]: t for t in self.tiles(page, self.ids[OVERWORLD])}
        assert feed[GARDEN]["rp_now"] and not feed[GARDEN]["has_active_scene"], feed[GARDEN]
        quiet = feed[QUIET]
        assert quiet["present"] == [observer], quiet
        assert not quiet["rp_now"] and not quiet["has_active_scene"], quiet
        lit = {
            name
            for name, tile in feed.items()
            if tile["rp_now"]
            or tile["has_active_scene"]
            or tile["inside"]["rp_now"]
            or tile["inside"]["has_active_scene"]
        }
        assert lit == {GARDEN, "Consulate Hall"}, lit

        # Layer control and the key: Active now starts on, the rest off.
        labels = page.locator(".leaflet-control-layers-overlays label")
        names = [text.strip() for text in labels.all_inner_texts()]
        assert names == list(OVERLAYS), names
        checked = [label.locator("input").is_checked() for label in labels.all()]
        assert checked == [name in DEFAULT_ON for name in OVERLAYS], checked
        key = self.activity_key(page)
        assert "Active now:" in key and "Recent activity" not in key, key
        self.overlay(page, "Recent activity", True)
        both = self.activity_key(page)
        assert "hours of roleplay here in the last 90 days" in both, both
        self.overlay(page, "Active now", False)
        assert not page.locator("path.evennia-maps-now").count()
        self.overlay(page, "Recent activity", False)
        assert self.activity_key(page) == "", "the key shows with no activity layer on"
        self.overlay(page, "Active now", True)
        # Every casing is painted before any glow, also after the layer is
        # added back, so a neighbour's casing never crosses a glow.
        order = page.evaluate(NOW_ORDER_JS)
        assert order == "c" * len(lit) + "g" * len(lit), order
        # The player's open/closed choice survives the key being hidden.
        assert page.locator(".evennia-maps-activity-key details").evaluate("n => n.open")
        page.locator(".evennia-maps-activity-key summary").click()
        self.overlay(page, "Active now", False)
        self.overlay(page, "Active now", True)
        closed = page.locator(".evennia-maps-activity-key details").evaluate("n => n.open")
        assert closed is False, "the Activity key reopened after its layer came back"
        page.locator(".evennia-maps-activity-key summary").click()

        labelled = self.label_cells(page)
        glows = self.glows(page, labelled)
        assert set(glows) == lit, sorted(glows)
        garden, garden_tip = labelled[GARDEN]
        assert garden["kind"] == "outline", garden
        # Alice and Bob are both there: two people, the second strength.
        assert "evennia-maps-now-2" in glows[GARDEN]["cls"], glows[GARDEN]
        assert "evennia-maps-now-pane" in glows[GARDEN]["pane"], glows[GARDEN]
        assert "RP happening now" in garden_tip and "2 here" in garden_tip, garden_tip
        hall, hall_tip = labelled["Consulate Hall"]
        assert "Live scene" in hall_tip and "RP happening now" not in hall_tip, hall_tip
        # The glow sits just outside the cell, so the live scene's border
        # (the portal cell's active stroke) stays visible inside it.
        assert hall["active"], hall
        ring = glows["Consulate Hall"]
        # On every side the stroke's inner edge clears the 1px border, which
        # straddles the cell's edge. GLOWS_JS boxes are the path without its
        # stroke, so they sit on the stroke's centre line.
        need = ring["weight"] / 2 + 0.5 - 0.01
        insets = (
            hall["x"] - ring["x"],
            ring["x"] + ring["w"] - hall["x"] - hall["w"],
            hall["y"] - ring["y"],
            ring["y"] + ring["h"] - hall["y"] - hall["h"],
        )
        assert all(inset >= need for inset in insets), (insets, need, ring, hall)
        # ...and stays just outside: at most w/2 + 1.5 px out.
        assert all(inset <= ring["weight"] / 2 + 1.5 + 0.01 for inset in insets), insets

        # Each glow has its dark casing, which never takes the pointer and
        # surrounds the glow.
        casings = page.evaluate(CASINGS_JS)
        assert len(casings) == len(glows), (casings, glows)
        assert all(not c["pointer"] for c in casings), casings
        for glow in glows.values():
            assert any(
                c["x"] <= glow["x"]
                and c["y"] <= glow["y"]
                and c["x"] + c["w"] >= glow["x"] + glow["w"]
                and c["y"] + c["h"] >= glow["y"] + glow["h"]
                for c in casings
            ), (glow, casings)

        # Painted above the cells: on the stroke, just outside the
        # Garden's cell, over a neighbouring tile, the glow comes first.
        line = glows[GARDEN]
        middle = (garden["x"] + garden["w"] / 2, garden["y"] + garden["h"] / 2)
        sides = {
            "west": [line["x"], middle[1]],
            "east": [line["x"] + line["w"], middle[1]],
            "north": [middle[0], line["y"]],
            "south": [middle[0], line["y"] + line["h"]],
        }
        painted = {side: page.evaluate(PAINTED_AT_JS, point) for side, point in sides.items()}
        over_tiles = 0
        for side, stack in painted.items():
            glow_at = next(i for i, el in enumerate(stack) if "evennia-maps-now" in el)
            tiles_at = [
                i
                for i, el in enumerate(stack)
                if {"evennia-maps-tile", "evennia-maps-outline"} & set(el.split("."))
            ]
            if tiles_at:
                over_tiles += 1
                assert glow_at < min(tiles_at), (side, stack)
        assert over_tiles, painted

        assert QUIET not in glows, sorted(glows)
        page.locator("#evennia-maps-list-toggle").click()
        item = page.locator("#evennia-maps-list li", has_text=GARDEN).inner_text()
        assert "RP happening now" in item, item
        quiet_item = page.locator("#evennia-maps-list li", has_text=QUIET).inner_text()
        assert "1 here" in quiet_item and "RP happening now" not in quiet_item, quiet_item
        page.locator("#evennia-maps-list-toggle").click()
        self.shot(page, "live-active-now")

        widths = {}
        for direction, label in (("out", "min"), ("in", "max")):
            self.zoom_to_limit(page, direction)
            pitch = self.layout(page, self.feed[OVERWORLD], f"active now zoom {label}")[0][
                "pitch_px"
            ]
            weights = [glow["weight"] for glow in page.evaluate(GLOWS_JS)]
            assert weights and all(w <= max(0.5, pitch / 4) + 0.01 for w in weights), (
                label,
                pitch,
                weights,
            )
            widths[label] = {"pitch_px": pitch, "glow_px": weights}
            # A zoom refits glows and casings in place; the order holds.
            order = page.evaluate(NOW_ORDER_JS)
            assert order == "c" * len(lit) + "g" * len(lit), (label, order)
            self.shot(page, f"live-active-now-zoom-{label}")

        # One of the two turns unfindable: the glow goes for a player
        # elsewhere, and stays for staff.
        result = self.session.send("bob", "+unfindable on")
        assert "Traceback" not in result["output"], result
        try:
            observer = self.open(self.browser, "browser-observer")
            self.live(observer, self.ids[OVERWORLD])
            hidden = self.glows(observer, self.label_cells(observer))
            assert GARDEN not in hidden, sorted(hidden)
            self.live(self.staff, self.ids[OVERWORLD])
            staff = self.glows(self.staff, self.label_cells(self.staff))
            assert GARDEN in staff, sorted(staff)
        finally:
            self.session.send("bob", "+unfindable off")
        self.note(
            "active_now",
            {
                "lit": sorted(lit),
                "garden": {"cell": garden, "glow": glows[GARDEN], "tooltip": garden_tip},
                "consulate_hall": {"cell": hall, "glow": ring},
                "painted_on_stroke": painted,
                "zoom_widths": widths,
                "unfindable": {"observer": sorted(hidden), "staff": sorted(staff), "bob": bob},
            },
        )

    def badges(self, page, labelled, name):
        """The whole text of each badge in `name`'s tooltip."""
        cell, _ = labelled[name]
        self.hover_label(page, cell)
        texts = (
            page.locator(".leaflet-tooltip").last.locator(".evennia-maps-badge").all_inner_texts()
        )
        page.mouse.move(1, 1)
        return [text.strip() for text in texts]

    def inside_activity(self):
        """Activity inside the Consulate lights Consulate Hall, counted, never named."""
        page = self.player
        interior = self.ids[INTERIOR]
        lobby_rp = "RP happening now inside, via Consulate Lobby"
        feed_path = f"/api/v1/planes/{self.ids[OVERWORLD]}/tiles/"
        state = {"present": ["Ashwren", "Brannoc", "Corwin"]}

        def is_tile_feed(url):
            return urlsplit(url).path == feed_path

        def busy_inside(route):
            response = route.fetch()
            payload = response.json()
            for tile in payload["results"]:
                if tile["room_name"] == "Consulate Hall":
                    tile.update(
                        has_active_scene=False,
                        active_scenes=[],
                        rp_now=False,
                        present=list(state["present"]),
                    )
                    counts = {
                        "present_count": 7,
                        "active_present_count": 2,
                        "has_active_scene": False,
                        "rp_now": True,
                        "active_scenes": [],
                        "upcoming_events": [],
                    }
                    tile["inside"] = {
                        **counts,
                        "interiors": [{"plane_id": interior, "via": "Consulate Lobby", **counts}],
                    }
            route.fulfill(response=response, json=payload)

        # (a) A fixed feed pins the rules. Strength counts the people in the
        # active rooms only: 2 inside, not the 7 inside (now-4) nor the 3 here
        # as well (now-3). Activity inside never takes the amber border.
        page.route(is_tile_feed, busy_inside)
        try:
            self.live(page, self.ids[OVERWORLD])
            labelled = self.label_cells(page)
            glow = self.glows(page, labelled)["Consulate Hall"]
            assert "evennia-maps-now-2" in glow["cls"].split(), glow
            hall, _ = labelled["Consulate Hall"]
            assert not hall["active"], hall
            fixed = self.badges(page, labelled, "Consulate Hall")
            assert "3 here · 7 inside" in fixed and lobby_rp in fixed, fixed
            self.shot(page, "live-inside-fixed")
            state["present"] = []
            self.live(page, self.ids[OVERWORLD])
            labelled = self.label_cells(page)
            alone = self.badges(page, labelled, "Consulate Hall")
            # Exactly "7 inside": no "N here" part once the hall is empty.
            assert "7 inside" in alone, alone
            assert not any(re.match(r"\d+ here", text) for text in alone), alone
        finally:
            page.unroute(is_tile_feed, busy_inside)

        # (b) Real roleplay in the Consulate Lobby reaches the map on its next
        # refresh, with no reload: the room-list focus stays put.
        self.session.send("bob", "+unfindable off")
        live = self.open(self.browser, "alice")
        live.clock.install()
        self.live(live, self.ids[OVERWORLD])
        live.clock.pause_at(live.evaluate("Date.now()") + 1000)
        labelled = self.label_cells(live)
        before_badges = self.badges(live, labelled, "Consulate Hall")
        assert not any("inside" in text for text in before_badges), before_badges
        before_glow = self.glows(live, labelled)["Consulate Hall"]
        live.locator("#evennia-maps-list-toggle").click()
        live.locator("#evennia-maps-list button", has_text="Market Row").focus()
        self.roleplay_in("Consulate Lobby")
        with live.expect_response(lambda response: TILE_FEED.search(response.url)):
            live.clock.run_for(60_000)
        live.wait_for_timeout(300)
        assert live.evaluate("document.activeElement.textContent").startswith("Market Row")
        note = live.locator("#evennia-maps-list li", has_text="Consulate Hall").inner_text()
        assert lobby_rp in note, note
        tile = next(
            t for t in self.tiles(live, self.ids[OVERWORLD]) if t["room_name"] == "Consulate Hall"
        )
        assert tile["inside"]["rp_now"] and tile["inside"]["present_count"] >= 2, tile["inside"]
        assert not tile["rp_now"], tile
        labelled = self.label_cells(live)
        after_badges = self.badges(live, labelled, "Consulate Hall")
        assert lobby_rp in after_badges, after_badges
        after_glow = self.glows(live, labelled)["Consulate Hall"]

        def level(glow):
            return int(re.search(r"evennia-maps-now-(\d)", glow["cls"]).group(1))

        assert level(after_glow) > level(before_glow), (before_glow, after_glow)
        assert labelled["Consulate Hall"][0]["active"], "the own live scene keeps the border"
        panel = self.open_room(live, labelled, "Consulate Hall")
        section = panel["items"].get("Inside, via Consulate Lobby")
        assert section and "Map inside, via Consulate Lobby" in section, panel
        names = [self.host.credentials[actor]["name"] for actor in ("alice", "bob")]
        inside_text = " ".join(section)
        assert not any(name in inside_text for name in names), section
        for text in (panel["text"], " ".join(after_badges), labelled["Consulate Hall"][1]):
            assert INTERIOR not in text, text
        map_link = [link for link in panel["links"] if link["text"].startswith("Map inside")]
        assert [link["href"] for link in map_link] == [f"/map/{interior}/live/"], map_link
        statuses = self.links_resolve(live, map_link)
        self.shot(live, "live-inside-panel")

        # (c) The open panel follows the next refresh: its "Inside" section
        # is rebuilt from the new tile, and the focus stays on the same link
        # while it exists, then falls back to the panel, never the page.
        refreshed_inside = {"counts": None}

        def changed_inside(route):
            response = route.fetch()
            payload = response.json()
            for tile in payload["results"]:
                if tile["room_name"] == "Consulate Hall":
                    counts = refreshed_inside["counts"]
                    tile["inside"] = {
                        **counts,
                        "interiors": (
                            [{"plane_id": interior, "via": "Consulate Lobby", **counts}]
                            if counts["present_count"]
                            else []
                        ),
                    }
            route.fulfill(response=response, json=payload)

        quiet = {
            "active_present_count": 0,
            "has_active_scene": False,
            "rp_now": False,
            "active_scenes": [],
            "upcoming_events": [],
        }
        live.route(is_tile_feed, changed_inside)
        try:
            map_inside = live.locator("#evennia-maps-panel a", has_text="Map inside")
            map_inside.focus()
            refreshed_inside["counts"] = {**quiet, "present_count": 4}
            with live.expect_response(lambda response: TILE_FEED.search(response.url)):
                live.clock.run_for(60_000)
            live.wait_for_timeout(300)
            quieter = self.panel_contents(live)
            assert quieter["title"] == "Consulate Hall", quieter
            assert "4 people" in quieter["text"], quieter["text"]
            assert "RP happening now" not in quieter["text"], quieter["text"]
            assert live.evaluate("document.activeElement.textContent").startswith(
                "Map inside, via Consulate Lobby"
            )
            refreshed_inside["counts"] = {**quiet, "present_count": 0}
            with live.expect_response(lambda response: TILE_FEED.search(response.url)):
                live.clock.run_for(60_000)
            live.wait_for_timeout(300)
            emptied = self.panel_contents(live)
            assert "Inside, via Consulate Lobby" not in emptied["sections"], emptied
            assert live.evaluate("document.activeElement.id") == "evennia-maps-panel"
        finally:
            live.unroute(is_tile_feed, changed_inside)
        live.keyboard.press("Escape")
        self.note(
            "inside_activity",
            {
                "fixed_glow": glow,
                "fixed_badges": fixed,
                "alone_badges": alone,
                "before": {"badges": before_badges, "glow": before_glow},
                "after": {"badges": after_badges, "glow": after_glow, "note": note},
                "feed_inside": tile["inside"],
                "panel": panel,
                "map_link_statuses": statuses,
                "refreshed_panel": {"quieter": quieter["text"], "emptied": emptied["sections"]},
            },
        )

    def refresh(self):
        self.session.send("bob", "+unfindable off")
        self.roleplay_in(GARDEN)
        # Bob turning unfindable must hide the Garden from this viewer, which
        # holds only if the observer isn't standing in the Garden too.
        result = self.session.send("browser-observer", "look")
        assert not result["output"].lstrip().startswith(GARDEN), result["output"]
        context_page = self.open(self.browser, "browser-observer")
        page = context_page
        requests = []
        page.on(
            "request",
            lambda request: requests.append(request.url) if TILE_FEED.search(request.url) else None,
        )
        page.clock.install()
        self.live(page, self.ids[OVERWORLD])
        assert len(requests) == 1 and "page_size=500" in requests[0], requests
        page.clock.pause_at(page.evaluate("Date.now()") + 1000)
        labelled = self.label_cells(page)
        assert GARDEN in self.glows(page, labelled)

        def refreshed(action):
            with page.expect_response(lambda response: TILE_FEED.search(response.url)):
                action()
            page.wait_for_timeout(300)

        # The keyboard focus on a room-list button and an open panel both
        # survive a refresh, and the map doesn't move.
        page.locator("#evennia-maps-list-toggle").click()
        page.locator("#evennia-maps-list button", has_text="Harbor Steps").click()
        title = self.panel_contents(page)["title"]
        page.locator("#evennia-maps-list button", has_text="Market Row").focus()
        view = page.evaluate(VIEW_JS)
        # The browser's own first focus may already have refreshed once (more
        # than five seconds after the load); count from here.
        page.wait_for_timeout(500)
        base = len(requests)
        seen = {"before": base}

        # Bob turns unfindable: the next minute's refresh takes the glow away
        # without a reload.
        self.session.send("bob", "+unfindable on")
        refreshed(lambda: page.clock.run_for(60_000))
        seen["after one minute"] = len(requests)
        assert len(requests) == base + 1, (seen, requests)
        page.wait_for_function(
            "() => document.querySelectorAll('path.evennia-maps-now').length === 1"
        )
        # The open room list redraws with the new data too.
        item = page.locator("#evennia-maps-list li", has_text=GARDEN).inner_text()
        assert "RP happening now" not in item, item
        assert self.panel_contents(page)["title"] == title
        assert page.evaluate("document.activeElement.textContent").startswith("Market Row")
        assert view == page.evaluate(VIEW_JS)

        # Hidden: nothing for five minutes. Visible again: one request at once.
        page.evaluate(SET_HIDDEN_JS, True)
        page.clock.run_for(5 * 60_000)
        page.wait_for_timeout(300)
        seen["hidden five minutes"] = len(requests)
        assert len(requests) == base + 1, (seen, requests)
        self.session.send("bob", "+unfindable off")
        refreshed(lambda: page.evaluate(SET_HIDDEN_JS, False))
        seen["visible again"] = len(requests)
        assert len(requests) == base + 2, (seen, requests)
        page.wait_for_function(
            "() => document.querySelectorAll('path.evennia-maps-now').length === 2"
        )

        # Focus and visibility together, a while later: one request, the
        # second event finding the first in flight.
        page.clock.run_for(6_000)
        refreshed(
            lambda: page.evaluate(
                "() => { window.dispatchEvent(new Event('focus'));"
                " document.dispatchEvent(new Event('visibilitychange')); }"
            )
        )
        page.wait_for_timeout(500)
        seen["focus and visible together"] = len(requests)
        assert len(requests) == base + 3, (seen, requests)
        # Focus again within a few seconds: nothing.
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(500)
        seen["focus again at once"] = len(requests)
        assert len(requests) == base + 3, (seen, requests)

        # Keyboard focus on the Activity key's heading survives a refresh too:
        # the key is redrawn only when its text changes.
        page.locator(".evennia-maps-activity-key summary").focus()
        refreshed(lambda: page.clock.run_for(60_000))
        assert page.evaluate(
            "document.activeElement.matches('.evennia-maps-activity-key summary')"
        ), page.evaluate("document.activeElement.outerHTML")
        self.shot(page, "live-refresh-after")

        # A floor switch while a refresh is in flight: the late Overworld
        # answer only fills its cache, and the Undercroft is drawn.
        held = []

        def hold_first(route):
            if held:
                route.continue_()
            else:
                held.append(route)

        page.route(TILE_FEED, hold_first)
        overworld, undercroft = self.ids[OVERWORLD], self.ids[UNDERCROFT]
        page.clock.run_for(60_000)
        for _ in range(50):
            if held:
                break
            page.wait_for_timeout(100)
        assert held and f"/planes/{overworld}/tiles/" in held[0].request.url, held
        self.base_layer(page, UNDERCROFT)
        with page.expect_response(lambda response: TILE_FEED.search(response.url)):
            held[0].continue_()
        page.unroute(TILE_FEED, hold_first)
        page.wait_for_timeout(500)
        listed = page.locator("#evennia-maps-list").inner_text()
        assert "The Cistern" in listed and GARDEN not in listed, listed
        below = self.tiles(page, undercroft)
        lit_below = sum(1 for tile in below if tile["rp_now"] or tile["has_active_scene"])
        assert page.locator("path.evennia-maps-now").count() == lit_below, lit_below
        # Back up a minute later: the Overworld's cache is stale, so one fetch.
        page.clock.run_for(61_000)
        page.wait_for_timeout(500)
        before = sum(f"/planes/{overworld}/tiles/" in url for url in requests)
        self.base_layer(page, OVERWORLD)
        page.wait_for_timeout(500)
        after = sum(f"/planes/{overworld}/tiles/" in url for url in requests)
        assert after - before == 1, (before, after, requests)
        listed = page.locator("#evennia-maps-list").inner_text()
        assert GARDEN in listed and "The Cistern" not in listed, listed
        seen["floor switch"] = {"lit_below": lit_below, "overworld_fetches": after - before}

        # Switching to a floor whose cache has gone stale while a refresh is in
        # flight: nothing extra is asked at once, and the stale floor is fetched
        # once when the refresh settles.
        held.clear()
        page.route(TILE_FEED, hold_first)
        # The timer last refreshed the Undercroft just before we left it; 65 s
        # leaves it stale.
        page.clock.run_for(65_000)
        for _ in range(50):
            if held:
                break
            page.wait_for_timeout(100)
        assert held and f"/planes/{overworld}/tiles/" in held[0].request.url, held

        def fetches(plane):
            return sum(f"/planes/{plane}/tiles/" in url for url in requests)

        below_before = fetches(undercroft)
        self.base_layer(page, UNDERCROFT)
        assert fetches(undercroft) == below_before, requests
        with page.expect_response(lambda response: f"/planes/{undercroft}/tiles/" in response.url):
            held[0].continue_()
        page.unroute(TILE_FEED, hold_first)
        page.wait_for_timeout(500)
        assert fetches(undercroft) == below_before + 1, requests
        listed = page.locator("#evennia-maps-list").inner_text()
        assert "The Cistern" in listed and GARDEN not in listed, listed
        seen["stale switch in flight"] = {"undercroft_fetches": fetches(undercroft) - below_before}

        # Away and back while this floor's refresh is in flight, and the
        # refresh then fails: the floor is drawn at once from its own last
        # good data, never with the other floor's glows or rooms, and stays so.
        glows_below = page.locator("path.evennia-maps-now").count()
        held.clear()
        page.route(TILE_FEED, hold_first)
        page.clock.run_for(60_000)
        for _ in range(50):
            if held:
                break
            page.wait_for_timeout(100)
        assert held and f"/planes/{undercroft}/tiles/" in held[0].request.url, held
        self.base_layer(page, OVERWORLD)
        listed = page.locator("#evennia-maps-list").inner_text()
        assert GARDEN in listed and "The Cistern" not in listed, listed
        self.base_layer(page, UNDERCROFT)
        listed = page.locator("#evennia-maps-list").inner_text()
        assert "The Cistern" in listed and GARDEN not in listed, ("back mid-refresh", listed)
        assert page.locator("path.evennia-maps-now").count() == glows_below, glows_below
        # A server error rather than a dropped request, so the diagnostics
        # case can allow exactly this one failure.
        self.expected_status.add((503, urlsplit(held[0].request.url).path))
        held[0].fulfill(status=503, body="")
        page.unroute(TILE_FEED, hold_first)
        page.wait_for_timeout(500)
        listed = page.locator("#evennia-maps-list").inner_text()
        assert "The Cistern" in listed and GARDEN not in listed, ("after failure", listed)
        assert page.locator("path.evennia-maps-now").count() == glows_below, glows_below
        assert not page.locator(".evennia-maps-error").is_visible(), page.locator(
            ".evennia-maps-error"
        ).inner_text()
        seen["back mid-refresh, refresh failed"] = {"glows": glows_below}
        self.note("refresh", {"requests": seen, "panel_title": title})

    # -- run ---------------------------------------------------------------

    def run(self):
        with sync_playwright() as playwright:
            self.browser = playwright.chromium.launch()
            try:
                self.player = self.open(self.browser, "alice")
                self.staff = self.open(self.browser, "staff")
                self.player_planes = self.planes(self.player)
                self.staff_planes = self.planes(self.staff)
                self.ids = self.player_planes
                self.feed = {name: self.tiles(self.player, pk) for name, pk in self.ids.items()}
                self.staff_feed = {
                    name: self.tiles(self.staff, pk) for name, pk in self.staff_planes.items()
                }
                self.note(
                    "revision_planes", {"player": self.player_planes, "staff": self.staff_planes}
                )
                cases = [
                    ("§1 entry routes, Leaflet load and fitted geometry", self.entry),
                    (
                        "§1 geometry and pin placement at both zoom extremes",
                        self.geometry_at_limits,
                    ),
                    ("§1 terrain colours, legend and hover, sprite and fallback", self.terrain),
                    (
                        "§1 the fallback cell is visibly distinct from sprites",
                        self.fallback_contrast,
                    ),
                    ("§1 terrain blends along drawn edges", self.blended_edges),
                    ("§1 terrain is drawn while the map is dragged", self.terrain_follows_a_drag),
                    ("§1 blending off draws each cell's own terrain", self.blending_off),
                    ("§2 base-layer control switches floors both ways", self.floors),
                    (
                        "§2 portal panels' Go to links cross planes both ways; "
                        "floors are not portals",
                        self.portals,
                    ),
                    ("§3 overlay controls toggle heat, lore and hangouts", self.overlays),
                    ("§3 tooltips, room panels and their links", self.room_information),
                    (
                        "§3 Consulate Hall's scene, event and portal by mouse and keyboard",
                        self.consulate_hall_information,
                    ),
                    ("§4 keyboard room list, panel focus and Escape", self.keyboard),
                    ("§4 narrow bottom sheet, reachability and screenshots", self.narrow),
                    (
                        "§4 short windows: the keys stay clear of the layer control",
                        self.short_windows,
                    ),
                    ("§5 anonymous redirect and hidden-plane 404s", self.anonymous),
                    (
                        "§5 player and staff views of private rooms, floors and portals",
                        self.privacy,
                    ),
                    (
                        "§6 Active now glow, tooltips, key, default layers and unfindable",
                        self.active_now,
                    ),
                    (
                        "§6 refresh without reload: interval, hidden, focus, in-flight, "
                        "panel, position and focus kept",
                        self.refresh,
                    ),
                    ("§6 terrain redraws only when it must", self.redraws_only_when_it_must),
                    ("§5 presence follows viewer permissions and +unfindable", self.presence),
                    (
                        "§1 active-scene highlight on portal and ordinary tiles",
                        self.active_scene_highlight,
                    ),
                    (
                        "§6 activity inside the Consulate lights Consulate Hall: glow, badge, "
                        "tooltip, panel",
                        self.inside_activity,
                    ),
                ]
                for name, function in cases:
                    self.case(name, function)
                self.case(
                    "browser diagnostics: no console, page or request errors", self.clean, False
                )
            finally:
                self.host.evidence.write("maps/observations.json", self.observations)
                self.host.evidence.write("maps/diagnostics.json", self.diagnostics)
                self.host.evidence.write(
                    "maps/browser.json",
                    {
                        "chromium": self.browser.version,
                        "viewports": [DESKTOP, NARROW, *SHORT.values()],
                    },
                )
                self.browser.close()
        return self.results

    def clean(self):
        dirty = {
            key: {kind: entries for kind, entries in sink.items() if entries}
            for key, sink in self.diagnostics.items()
        }
        dirty = {key: kinds for key, kinds in dirty.items() if kinds}
        assert not dirty, dirty


def run_maps(session, timeout=30):
    return MapSuite(session, timeout).run()
