/**
 * evennia_maps — Leaflet dynamic map.
 *
 * Reads its config from data-* attributes on #evennia-maps-live (see
 * templates/evennia_maps/plane_live_map.html) rather than being handed
 * server-rendered tile data — tiles are privacy-filtered per request by
 * the API's PlaneViewSet.tiles(), so this file always asks the API fresh
 * instead of caching a payload across navigations.
 *
 * Z-stack layers: each sibling elevation in the same zstack is its own
 * MapPlane/dataset, not a toggle over one payload. Every sibling gets an
 * empty L.layerGroup up front so the layer control has a stable object to
 * hold; the group is *populated in place* the first time that elevation is
 * selected. Swapping in a different group object instead would leave the
 * control pointing at the discarded one.
 *
 * Portals are geometry-inferred server-side (tile.portals: one entry per
 * destination room on another coordinate space, already privacy-filtered).
 * A portal cell opens the room panel like any other room; the panel lists
 * one "Go to <destination>" link per portal, and the tooltip names them.
 *
 * Activity inside: a portal cell also shows what is going on in the places
 * its "in" doors lead into (tile.inside, rolled up server-side from the
 * nested plane's visible rooms, counts only): "N inside" next to "N here",
 * "RP happening now inside, via <door's destination>" and the like in the
 * tooltip and room list, the Active now glow, and one "Inside, via ..."
 * panel section per interior with a link to its map. Never anyone's name.
 * tile.inside is kept out of shapeKey(), so activity changing inside never
 * redraws a cell.
 *
 * Overlays: "Active now", "Recent activity", lore pins and hangout markers
 * are toggleable Leaflet overlay layers built from fields already present on
 * each tile — no extra fetch. Every overlay is privacy-filtered server-side
 * exactly like the base tile data; this file never re-derives visibility.
 *
 * Active now (on by default) is one glow per cell where a live scene
 * (has_active_scene) or roleplay happening now (rp_now, from
 * evennia_rptracker) is going on, in the room or inside a place its door
 * leads into (tile.inside); it is stronger when more people are in the
 * active rooms. Presence alone, here or inside, never lights a cell. The glow sits in a
 * pane of its own above the cells, so no cell ever covers it.
 * Recent activity (off by default) is a circle per cell sized by hours of
 * roleplay in the last 90 days (recent_rp_seconds), or by scenes logged
 * (recent_scene_count) when the feed sends no RP weight. A key in the corner
 * says what each layer that is on measures.
 *
 * Refresh: the tiles of the floor on show are fetched again every minute
 * while the tab is visible, and once when the tab regains focus or becomes
 * visible, one request each (planes of up to 500 tiles). Nothing is fetched
 * while the tab is hidden. A refresh updates tooltips, badges, overlays and
 * the room list in place; the open room panel, the map position and the
 * keyboard focus stay where they are. An open panel's "Inside" sections are
 * rebuilt from the new tile (they come from the tile feed), keeping the focus
 * on the same link where it still exists. A failed refresh keeps the last
 * data and tries again next time.
 *
 * The room panel: clicking a tile (or its room-list button) asks the
 * room-detail route about that one room and shows the answer beside the
 * map, or as a bottom sheet on a narrow screen. That is where per-viewer
 * content lives — lore your character knows, who is in the room with you —
 * plus whatever sections partner contribs add (see evennia_maps/detail.py).
 * Without the route, or if it fails, the panel shows what the tile feed
 * already carries.
 *
 * Terrain display (label, colour, sprite) comes from MAPS_TERRAINS on the
 * server (terrain.terrain_style), so this file never needs the vocabulary.
 * With MAPS_TERRAIN_BLEND set, the terrain of a whole floor is one layer
 * beneath the cells (makeArtLayer), drawn from the edge shapes in
 * data-blend-shapes and each tile's blend field, and a cell is a transparent
 * outline above it. Otherwise each cell draws its own sprite or colour.
 * Tiles brighten on hover and carry a tooltip; a terrain legend sits in the
 * corner, and a room list beneath the map gives keyboard and screen-reader
 * users every tile, each with a button that opens the same panel.
 *
 * Who's here (tile.present, from evennia_social) is a "N here" badge and a
 * list of names in the panel; people inside a portal cell's interiors are
 * only ever a count ("2 here · 5 inside", or "5 inside"). The server has already left out characters
 * who chose not to be found, so this file shows what it is given.
 *
 * Overlay data arrives only from whichever partner contribs the game has
 * installed (evennia_regions/scenes/lore/calendar/social). Absent ones simply
 * leave their field at its empty value, and an outbound URL template that
 * came back empty means that contrib's pages aren't mounted — the link is
 * dropped rather than pointed at nothing.
 */
(function () {
  "use strict";

  // One grid cell is TILE_PX *map units* across, matching views.py's TILE_SIZE
  // so the live map and the static SVG agree on scale.
  //
  // Cells are drawn as imageOverlay/rectangle in map units rather than as
  // fixed-size marker icons. Under L.CRS.Simple one map unit is one pixel at
  // zoom 0, so a marker placed at a raw grid coordinate sits one pixel from its
  // neighbour while being drawn TILE_PX pixels wide - every tile on a plane
  // lands inside a single tile's footprint. Geometry in map units scales with
  // zoom, which a marker's iconSize (screen pixels) cannot.
  var TILE_PX = 32;

  // Refresh: once a minute while visible, at most once per MIN_GAP_MS for
  // focus and visibility events, and one request for a plane of up to
  // PAGE_SIZE tiles (the API's maximum page size).
  var REFRESH_MS = 60000;
  var MIN_GAP_MS = 5000;
  var PAGE_SIZE = 500;

  // The Recent activity window, the same 90 days the providers count over.
  var RECENT_DAYS = 90;

  // Active now: the glow's stroke width in screen pixels at each strength,
  // capped at a quarter of the cell's on-screen size so it never swamps the
  // neighbours when zoomed out.
  var GLOW_PX = [0, 3, 5, 7, 9];
  var CASING_PX = 1;
  var NOW_PANE = "evennia-maps-now";

  // Blended terrain: its pane, beneath the cells, and the edge shapes from
  // blending.edge_shapes(), read once by init(). Null when blending is off.
  var ART_PANE = "evennia-maps-art";
  var SVG_NS = "http://www.w3.org/2000/svg";
  var blendShapes = null;

  // Colours for the cells Leaflet draws as SVG paths. A path takes its colours
  // from Leaflet's inline attributes rather than from CSS, so init() reads the
  // same --evennia-maps-* custom properties the stylesheet uses; these are the
  // stylesheet's defaults, kept when a property is unset. "tile" is also the
  // swatch for a terrain with neither a sprite nor a colour.
  var palette = {
    tile: "#3a3a3a",
    edge: "rgba(255, 255, 255, 0.25)",
    hover: "#ffffff",
    active: "#ffce54",
    portal: "#b39ddb",
    "portal-fill": "#2b2536",
  };

  function readPalette(element) {
    var style = window.getComputedStyle(element);
    Object.keys(palette).forEach(function (name) {
      var value = style.getPropertyValue("--evennia-maps-" + name).trim();
      if (value) {
        palette[name] = value;
      }
    });
  }

  function cellBounds(tile) {
    // Leaflet takes [lat, lng]; under CRS.Simple lat is y and increases upward,
    // which matches the static SVG's (max_y - y) flip. North is up in both.
    return [
      [tile.y * TILE_PX, tile.x * TILE_PX],
      [(tile.y + 1) * TILE_PX, (tile.x + 1) * TILE_PX],
    ];
  }

  function cellCenter(tile) {
    // The portal glyph and the heatmap sit at the middle of the cell. Pins stay
    // fixed-size on purpose - a pin that scaled with zoom would be unreadable
    // zoomed out.
    return [(tile.y + 0.5) * TILE_PX, (tile.x + 0.5) * TILE_PX];
  }

  // Lore and hangout pins are this many screen pixels square, anchored to a
  // fixed corner of the cell so several pins on one cell never cover each
  // other or the portal glyph: lore top-right, hangout top-left.
  var PIN_PX = 16;

  function cellCorner(tile, side) {
    // The cell's top edge (north is up), on its left or right side.
    return [(tile.y + 1) * TILE_PX, (side === "right" ? tile.x + 1 : tile.x) * TILE_PX];
  }

  function isPortal(tile) {
    return !!(tile.portals && tile.portals.length);
  }

  function cellKind(tile) {
    // What draws a cell: a portal cell; an outline over the terrain layer when
    // blending is on; otherwise its own sprite or colour swatch.
    if (isPortal(tile)) {
      return "portal";
    }
    if (blendShapes && tile.blend) {
      return "outline";
    }
    return tile.sprite_url ? "sprite" : "swatch";
  }

  var EMPTY_INSIDE = {
    present_count: 0,
    active_present_count: 0,
    has_active_scene: false,
    rp_now: false,
    active_scenes: [],
    upcoming_events: [],
    interiors: [],
  };

  function inside(tile) {
    // Activity in the places a portal cell's "in" doors lead into, rolled up
    // server-side: counts and links only, never who.
    return tile.inside || EMPTY_INSIDE;
  }

  function hasEvents(interior) {
    return !!(interior.upcoming_events && interior.upcoming_events.length);
  }

  function insideVias(tile, test) {
    // Interiors are named after the room their door leads into, never by
    // their plane's name.
    return (inside(tile).interiors || [])
      .filter(test)
      .map(function (interior) {
        return interior.via;
      })
      .join(", ");
  }

  function portalLabel(portal) {
    // Raw text: escape it where HTML is built (the tooltip), never where it is
    // set as textContent (the panel's links).
    var direction = portal.direction;
    var label = portal.destination_name;
    if (direction === "in" || direction === "out") {
      label += " (" + direction + ")";
    }
    return label;
  }

  function portalPanelLabel(portal) {
    var names = (portal.exit_names || []).filter(function (name) {
      return name !== portal.destination_name;
    });
    var label = portalLabel(portal);
    if (names.length) {
      return names.join(", ") + " → " + label;
    }
    return label;
  }

  function hangoutLabel(type) {
    if (!type) {
      return "";
    }
    // The owning contrib defines the vocabulary; render whatever we're
    // handed rather than keeping a second copy of the list here, which
    // would silently drop a newly-added type.
    return String(type).charAt(0).toUpperCase() + String(type).slice(1);
  }

  function hangoutSlug(type) {
    // escapeHtml() does not escape quotes, so a value interpolated into an
    // attribute needs its own filter — CSS class names are [a-z0-9_-] anyway.
    return String(type).toLowerCase().replace(/[^a-z0-9_-]/g, "");
  }

  function urlFor(template, id) {
    // Templates are reversed with a 0 placeholder pk server-side. An empty
    // template means the owning contrib's URLs are not mounted.
    return template ? template.replace("/0/", "/" + id + "/") : "";
  }

  function fetchAllTiles(urlTemplate, planeId) {
    var tiles = [];

    function fetchPage(pageUrl) {
      return fetch(pageUrl, { headers: { Accept: "application/json" } })
        .then(function (resp) {
          if (!resp.ok) {
            throw new Error("tiles fetch failed: " + resp.status);
          }
          return resp.json();
        })
        .then(function (payload) {
          tiles = tiles.concat(payload.results || []);
          if (payload.next) {
            return fetchPage(payload.next);
          }
          return tiles;
        });
    }

    var first = urlFor(urlTemplate, planeId);
    first += (first.indexOf("?") === -1 ? "?" : "&") + "page_size=" + PAGE_SIZE;
    return fetchPage(first);
  }

  function escapeHtml(text) {
    var div = document.createElement("div");
    div.textContent = text === null || text === undefined ? "" : text;
    return div.innerHTML;
  }

  function tileLayer(tile) {
    var bounds = cellBounds(tile);
    var kind = cellKind(tile);
    if (kind === "outline") {
      // The terrain is drawn beneath (makeArtLayer). noClip keeps the path at
      // the cell's true box when it is partly out of view, so it can be
      // measured.
      return L.rectangle(bounds, {
        className:
          "evennia-maps-outline" + (tile.has_active_scene ? " evennia-maps-tile-active" : ""),
        color: cellStroke(tile),
        weight: 1,
        fillColor: palette.hover,
        fillOpacity: 0,
        noClip: true,
      });
    }
    if (kind === "sprite") {
      // sprite_url comes from MAPS_TERRAIN_TILESET, which is operator-
      // controlled; Leaflet sets it as the src of an <img> it owns, so there is
      // no markup interpolation to escape here. The cell's border and its
      // active-scene highlight are CSS on that <img>.
      return L.imageOverlay(tile.sprite_url, bounds, {
        className:
          "evennia-maps-tile" + (tile.has_active_scene ? " evennia-maps-tile-active" : ""),
        alt: "",
        interactive: true,
      });
    }
    // No sprite for this terrain: draw the cell itself. Stroke and fill are
    // path options rather than CSS because an SVG path takes its colours from
    // Leaflet's inline attributes.
    return L.rectangle(bounds, {
      className: "evennia-maps-tile-blank",
      color: tile.has_active_scene ? palette.active : palette.edge,
      weight: 1,
      fillColor: tile.terrain_color || palette.tile,
      fillOpacity: 1,
    });
  }

  function lighten(hex, amount) {
    // terrain_color is validated server-side as #rgb, #rgba, #rrggbb or
    // #rrggbbaa; alpha is dropped, which is fine for a hover fill. A themed
    // fallback fill may be any CSS colour, so a non-hex value is left as is
    // and the hover shows through the stroke alone.
    if (!/^#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$/i.test(hex)) {
      return hex;
    }
    var digits = hex.slice(1);
    if (digits.length <= 4) {
      digits = digits
        .slice(0, 3)
        .split("")
        .map(function (d) {
          return d + d;
        })
        .join("");
    }
    var channels = [0, 2, 4].map(function (i) {
      var value = parseInt(digits.slice(i, i + 2), 16);
      return Math.round(value + (255 - value) * amount);
    });
    return "rgb(" + channels.join(", ") + ")";
  }

  function addHover(layer, record) {
    // Sprite tiles are <img> elements and brighten through CSS (:hover); the
    // others are SVG paths whose fill is an inline Leaflet attribute, so they
    // are restyled here instead. The colours are read from the cell's record,
    // not captured, because a refresh can change them.
    var kind = cellKind(record.tile);
    if (kind === "sprite") {
      return;
    }
    if (kind === "outline") {
      // A light wash over the terrain beneath, as lighten() gives a swatch.
      layer.on("mouseover", function () {
        layer.setStyle({ fillOpacity: 0.25, color: palette.hover, weight: 2 });
      });
      layer.on("mouseout", function () {
        layer.setStyle({ fillOpacity: 0, color: record.stroke, weight: 1 });
      });
      return;
    }
    layer.on("mouseover", function () {
      layer.setStyle({ fillColor: lighten(record.fill, 0.25), color: palette.hover, weight: 2 });
    });
    layer.on("mouseout", function () {
      layer.setStyle({ fillColor: record.fill, color: record.stroke, weight: 1 });
    });
  }

  function badges(tile) {
    var items = [];
    var here = (tile.present || []).length;
    var within = inside(tile).present_count || 0;
    if (here && within) {
      items.push(here + " here · " + within + " inside");
    } else if (here) {
      items.push(here + " here");
    } else if (within) {
      items.push(within + " inside");
    }
    if (tile.has_active_scene) {
      items.push("Live scene");
    }
    if (inside(tile).has_active_scene) {
      items.push(
        "Live scene inside, via " +
          insideVias(tile, function (interior) {
            return interior.has_active_scene;
          })
      );
    }
    if (tile.rp_now) {
      items.push("RP happening now");
    }
    if (inside(tile).rp_now) {
      items.push(
        "RP happening now inside, via " +
          insideVias(tile, function (interior) {
            return interior.rp_now;
          })
      );
    }
    if (tile.upcoming_events && tile.upcoming_events.length) {
      items.push("Event soon");
    }
    if (inside(tile).upcoming_events && inside(tile).upcoming_events.length) {
      items.push("Event soon inside, via " + insideVias(tile, hasEvents));
    }
    if (tile.has_lore) {
      items.push("Lore here");
    }
    if (tile.hangout_type) {
      items.push(hangoutLabel(tile.hangout_type));
    }
    return items;
  }

  function tooltipContent(tile) {
    // Everything here is escaped: room and region names are player- or
    // staff-authored, and bindTooltip renders HTML.
    var html = "<strong>" + escapeHtml(tile.room_name) + "</strong>";
    if (isPortal(tile)) {
      html +=
        " · " +
        tile.portals
          .map(function (portal) {
            return escapeHtml(portalLabel(portal));
          })
          .join(", ");
    }
    var detail = [tile.terrain_label, tile.primary_region_name].filter(Boolean);
    if (detail.length) {
      html += "<div>" + escapeHtml(detail.join(" · ")) + "</div>";
    }
    var flags = badges(tile);
    if (flags.length) {
      html +=
        '<div class="evennia-maps-badges">' +
        flags
          .map(function (flag) {
            return '<span class="evennia-maps-badge">' + escapeHtml(flag) + "</span>";
          })
          .join(" ") +
        "</div>";
    }
    return html;
  }

  function portalLayers(tile) {
    // Two layers: the cell, which scales, and the glyph, which does not - the
    // arrow has to stay legible at every zoom, so it is a pin like the lore and
    // hangout markers rather than part of the cell. A live scene turns the
    // cell's border to the active colour; fill and glyph stay the portal's.
    var direction = tile.portals[0].direction;
    var agrees = tile.portals.every(function (portal) { return portal.direction === direction; });
    var marker = agrees && direction === "in" ? "in" :
      agrees && direction === "out" ? "out" : "neutral";
    var glyph = marker === "in" ? "&#8600;" : marker === "out" ? "&#8598;" : "&#8635;";
    return [
      L.rectangle(cellBounds(tile), {
        className:
          "evennia-maps-portal-cell" + (tile.has_active_scene ? " evennia-maps-tile-active" : ""),
        color: tile.has_active_scene ? palette.active : palette.portal,
        weight: 1,
        fillColor: palette["portal-fill"],
        fillOpacity: 1,
      }),
      L.marker(cellCenter(tile), {
        icon: L.divIcon({
          className: "",
          html: '<div class="evennia-maps-portal-marker evennia-maps-portal-' +
            marker + '">' + glyph + "</div>",
          iconSize: [TILE_PX, TILE_PX],
        }),
        interactive: false,
      }),
    ];
  }

  function fillTemplate(template, ids) {
    // Each id replaces the first "/0/" left, so a template reversed with two
    // placeholder pks takes the plane and then the room.
    var url = template;
    ids.forEach(function (id) {
      url = url.replace("/0/", "/" + id + "/");
    });
    return url;
  }

  function detailFromTile(tile, urls) {
    // The panel without the room-detail route, or when it fails: what the
    // tile feed already carries, and no partner sections.
    function linked(items, template) {
      return (items || []).map(function (item) {
        return { id: item.id, title: item.title, url: urlFor(template, item.id) };
      });
    }
    return {
      room_name: tile.room_name,
      room_url: urlFor(urls.room, tile.room_id),
      description: "",
      terrain_label: tile.terrain_label,
      hangout_type: tile.hangout_type,
      region: tile.primary_region_id
        ? {
            name: tile.primary_region_name,
            url: urlFor(urls.region, tile.primary_region_id),
          }
        : null,
      present: tile.present || [],
      active_scenes: linked(tile.active_scenes, urls.scene),
      recent_scenes: linked(tile.recent_scenes, urls.scene),
      upcoming_events: linked(tile.upcoming_events, urls.event),
      sections: [],
    };
  }

  function el(tag, className, text) {
    // The panel is built from DOM nodes and textContent only: room names,
    // descriptions, titles and partner sections are all player- or
    // staff-authored, so none of it ever passes through markup.
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = text;
    }
    return node;
  }

  function linkOrText(label, url) {
    // URLs come from the server: reversed route templates, or section links
    // the room-detail route has already limited to site-relative paths.
    if (!url) {
      return document.createTextNode(label);
    }
    var link = el("a", "", label);
    link.href = url;
    return link;
  }

  function panelSection(title, summary, items) {
    var wrap = el("section", "evennia-maps-panel-section");
    wrap.appendChild(el("h3", "", title));
    if (summary) {
      wrap.appendChild(el("p", "evennia-maps-panel-summary", summary));
    }
    if (items && items.length) {
      var list = el("ul");
      items.forEach(function (item) {
        var row = el("li", item.locked ? "evennia-maps-panel-locked" : "");
        row.appendChild(linkOrText(item.label, item.url));
        if (item.note) {
          row.appendChild(el("span", "evennia-maps-panel-note", item.note));
        } else if (item.locked) {
          // Locked is styled, but never only styled: say it too.
          row.appendChild(el("span", "evennia-maps-panel-note", "not yet known"));
        }
        list.appendChild(row);
      });
      wrap.appendChild(list);
    }
    return wrap;
  }

  function insideSectionsFor(tile, urls) {
    // One section per interior with anything going on, from the tile feed
    // (the room-detail route is about the clicked room only). Counts, never
    // names.
    return (inside(tile).interiors || [])
      .filter(function (interior) {
        return (
          interior.present_count || interior.has_active_scene || interior.rp_now || hasEvents(interior)
        );
      })
      .map(function (interior) {
        var people = interior.present_count || 0;
        var summary = [];
        if (people) {
          summary.push(people + (people === 1 ? " person" : " people"));
        }
        if (interior.has_active_scene) {
          summary.push("Live scene");
        }
        if (interior.rp_now) {
          summary.push("RP happening now");
        }
        if (hasEvents(interior)) {
          summary.push("Event soon");
        }
        var items = (interior.active_scenes || [])
          .map(function (scene) {
            return { label: scene.title, url: urlFor(urls.scene, scene.id) };
          })
          .concat(
            (interior.upcoming_events || []).map(function (event) {
              return { label: event.title, url: urlFor(urls.event, event.id) };
            })
          );
        items.push({
          label: "Map inside, via " + interior.via,
          url: urlFor(urls.liveMap, interior.plane_id),
        });
        return { title: "Inside, via " + interior.via, summary: summary.join(" · "), items: items };
      });
  }

  function renderPanel(titleEl, body, detail, actions, insideSections) {
    titleEl.textContent = "";
    titleEl.appendChild(linkOrText(detail.room_name, detail.room_url));
    body.textContent = "";

    var meta = [];
    if (detail.terrain_label) {
      meta.push(document.createTextNode(detail.terrain_label));
    }
    if (detail.region && detail.region.name) {
      meta.push(linkOrText(detail.region.name, detail.region.url));
    }
    if (detail.hangout_type) {
      meta.push(document.createTextNode(hangoutLabel(detail.hangout_type)));
    }
    if (meta.length) {
      var line = el("p", "evennia-maps-panel-meta");
      meta.forEach(function (node, index) {
        if (index) {
          line.appendChild(document.createTextNode(" · "));
        }
        line.appendChild(node);
      });
      body.appendChild(line);
    }
    if (actions && actions.length) {
      // Real links, so Enter, middle-click and "open in new tab" all work.
      var group = el("div", "evennia-maps-panel-actions");
      group.setAttribute("role", "group");
      group.setAttribute("aria-label", "Portals");
      actions.forEach(function (action) {
        var link = el("a", "btn btn-sm btn-outline-secondary", action.label);
        link.href = action.url;
        group.appendChild(link);
      });
      body.appendChild(group);
    }
    if (detail.description) {
      body.appendChild(el("p", "evennia-maps-panel-desc", detail.description));
    }
    if (detail.present && detail.present.length) {
      body.appendChild(
        panelSection(
          "Here now",
          "",
          detail.present.map(function (name) {
            return { label: name };
          })
        )
      );
    }
    [
      ["Happening now", detail.active_scenes],
      ["Recent logs", detail.recent_scenes],
      ["Upcoming events", detail.upcoming_events],
    ].forEach(function (pair) {
      if (pair[1] && pair[1].length) {
        body.appendChild(
          panelSection(
            pair[0],
            "",
            pair[1].map(function (item) {
              return { label: item.title, url: item.url };
            })
          )
        );
      }
    });
    // The "Inside" sections sit in a wrapper of their own, so a refresh can
    // rebuild them without touching the rest of the panel.
    var insideWrap = el("div", "evennia-maps-panel-inside");
    fillInside(insideWrap, insideSections);
    body.appendChild(insideWrap);
    (detail.sections || []).forEach(function (section) {
      body.appendChild(panelSection(section.title, section.summary, section.items));
    });
    syncEmptyNote(body);
  }

  function fillInside(wrap, insideSections) {
    wrap.textContent = "";
    (insideSections || []).forEach(function (section) {
      wrap.appendChild(panelSection(section.title, section.summary, section.items));
    });
  }

  function syncEmptyNote(body) {
    // "Nothing else is known" shows exactly when the panel has nothing else.
    var note = body.querySelector(".evennia-maps-panel-empty");
    var content = Array.prototype.some.call(body.children, function (node) {
      if (node === note || node.classList.contains("evennia-maps-panel-error")) {
        return false;
      }
      if (node.classList.contains("evennia-maps-panel-inside")) {
        return node.children.length > 0;
      }
      return true;
    });
    if (content && note) {
      body.removeChild(note);
    } else if (!content && !note) {
      body.appendChild(el("p", "evennia-maps-panel-empty", "Nothing else is known about this place yet."));
    }
  }

  function makePanel(map, detailUrlTemplate, urls) {
    // One panel per page, reused for every room. A request token drops a
    // slow answer for a room the player has already clicked away from.
    var panel = document.getElementById("evennia-maps-panel");
    if (!panel) {
      return null;
    }
    var titleEl = panel.querySelector(".evennia-maps-panel-title");
    var body = panel.querySelector(".evennia-maps-panel-body");
    var closeButton = panel.querySelector(".evennia-maps-panel-close");
    var request = 0;
    var trigger = null;
    var triggerRoom = null;
    // The room on show and its "Inside" sections, which a refresh replaces.
    var openRoom = null;
    var openPlane = null;
    var insideNow = [];

    function setOpen(open) {
      panel.hidden = !open;
      // Beside the map the panel takes width from it, so Leaflet re-measures.
      map.invalidateSize();
    }

    function close() {
      request += 1;
      openRoom = null;
      openPlane = null;
      setOpen(false);
      if (trigger && document.body.contains(trigger)) {
        trigger.focus();
      }
      trigger = null;
    }

    closeButton.addEventListener("click", close);
    panel.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      }
    });

    function open(tile, planeId, from) {
      var mine = (request += 1);
      trigger = from || null;
      triggerRoom = from ? tile.room_id : null;
      var fallback = detailFromTile(tile, urls);
      // From the tile feed, which has already left out portals the viewer
      // may not see, so the fetched and the fallback panel agree.
      var actions = (tile.portals || []).map(function (portal) {
        return {
          label: "Go to " + portalPanelLabel(portal),
          url: urlFor(urls.liveMap, portal.plane_id),
        };
      });
      openRoom = tile.room_id;
      openPlane = planeId;
      insideNow = insideSectionsFor(tile, urls);
      setOpen(true);
      if (!detailUrlTemplate) {
        renderPanel(titleEl, body, fallback, actions, insideNow);
        panel.focus();
        return;
      }
      titleEl.textContent = tile.room_name;
      body.textContent = "";
      body.appendChild(el("p", "evennia-maps-panel-empty", "Loading…"));
      panel.setAttribute("aria-busy", "true");
      panel.focus();
      fetch(fillTemplate(detailUrlTemplate, [planeId, tile.room_id]), {
        headers: { Accept: "application/json" },
      })
        .then(function (resp) {
          if (!resp.ok) {
            throw new Error("room detail fetch failed: " + resp.status);
          }
          return resp.json();
        })
        .then(function (detail) {
          if (mine === request) {
            // insideNow, not the sections at open: a refresh may have landed.
            renderPanel(titleEl, body, detail, actions, insideNow);
          }
        })
        .catch(function () {
          if (mine !== request) {
            return;
          }
          renderPanel(titleEl, body, fallback, actions, insideNow);
          body.insertBefore(
            el("p", "evennia-maps-panel-error", "Some details about this place couldn't be loaded."),
            body.firstChild
          );
        })
        .then(function () {
          if (mine === request) {
            panel.removeAttribute("aria-busy");
          }
        });
    }

    function retarget(roomId, button) {
      // The room list was rebuilt under an open panel: closing it should
      // still return focus to that room's (new) button.
      if (trigger && triggerRoom === roomId) {
        trigger = button;
      }
    }

    function refreshInside(planeId, tile) {
      // A refresh brought a new tile for the room on show: its "Inside"
      // sections come from the tile feed, so rebuild them. The room-detail
      // part is left as it was fetched, as for any other room.
      if (panel.hidden || openPlane !== planeId || openRoom !== tile.room_id) {
        return;
      }
      insideNow = insideSectionsFor(tile, urls);
      var wrap = body.querySelector(".evennia-maps-panel-inside");
      if (!wrap) {
        // Still loading: the answer renders insideNow when it lands.
        return;
      }
      var focused = wrap.contains(document.activeElement) ? document.activeElement : null;
      var focusKey =
        focused && focused.tagName === "A"
          ? focused.getAttribute("href") + "\n" + focused.textContent
          : null;
      fillInside(wrap, insideNow);
      syncEmptyNote(body);
      if (focused) {
        // The same link if it is still there, otherwise the panel: never
        // let the focus fall back to the page.
        var again = Array.prototype.find.call(wrap.querySelectorAll("a"), function (link) {
          return focusKey && link.getAttribute("href") + "\n" + link.textContent === focusKey;
        });
        (again || panel).focus();
      }
    }

    return { open: open, close: close, retarget: retarget, refreshInside: refreshInside };
  }

  function rpWeighted(tiles) {
    // The tracker answers the weight for the whole feed or not at all: a
    // number on every tile, or null on every tile.
    return tiles.some(function (tile) {
      return tile.recent_rp_seconds !== null && tile.recent_rp_seconds !== undefined;
    });
  }

  function heatRadius(weight, rpMode) {
    // Hours of roleplay saturate at about 16 hours; scene counts at 6.
    return rpMode ? Math.min(4 + 3 * Math.sqrt(weight), 16) : Math.min(4 + weight * 2, 16);
  }

  function hoursLabel(seconds) {
    var hours = seconds / 3600;
    if (hours < 1) {
      return "Under an hour of roleplay in the last " + RECENT_DAYS + " days";
    }
    var shown = hours < 10 ? Math.round(hours * 10) / 10 : Math.round(hours);
    return "About " + shown + " hour" + (shown === 1 ? "" : "s") +
      " of roleplay in the last " + RECENT_DAYS + " days";
  }

  function heatmapMarker(tile, rpMode) {
    var weight;
    var label;
    if (rpMode) {
      var seconds = tile.recent_rp_seconds || 0;
      if (!seconds) {
        return null;
      }
      weight = seconds / 3600;
      label = hoursLabel(seconds);
    } else {
      weight = tile.recent_scene_count || 0;
      if (!weight) {
        return null;
      }
      label = weight + " scene" + (weight === 1 ? "" : "s") + " in the last " + RECENT_DAYS + " days";
    }
    return L.circleMarker(cellCenter(tile), {
      radius: heatRadius(weight, rpMode),
      className: "evennia-maps-heatmap-marker",
    }).bindTooltip(label);
  }

  function ownActive(tile) {
    return !!(tile.has_active_scene || tile.rp_now);
  }

  function isActiveNow(tile) {
    // Presence alone never lights a cell, here or inside; it only
    // strengthens the glow.
    return ownActive(tile) || !!(inside(tile).has_active_scene || inside(tile).rp_now);
  }

  function glowLevel(tile) {
    // People in the active rooms only: this room if it is active, plus the
    // active rooms inside. Not everyone inside, and not people here when
    // only something inside is active.
    var people =
      (ownActive(tile) ? (tile.present || []).length : 0) + (inside(tile).active_present_count || 0);
    return people >= 7 ? 4 : people >= 4 ? 3 : people >= 2 ? 2 : 1;
  }

  function glowWeight(level, zoom) {
    var cellPx = TILE_PX * Math.pow(2, zoom);
    return Math.max(0.5, Math.min(GLOW_PX[level], cellPx / 4));
  }

  function outsetBounds(tile, px, zoom) {
    // The cell's bounds pushed out by px screen pixels on every side.
    var out = px / Math.pow(2, zoom);
    var bounds = cellBounds(tile);
    return [
      [bounds[0][0] - out, bounds[0][1] - out],
      [bounds[1][0] + out, bounds[1][1] + out],
    ];
  }

  function glowOffset(weight) {
    // Leaflet rounds path points to whole pixels, so the glow's centre line
    // goes a whole number of pixels out: far enough that the stroke's inner
    // edge stays clear of the cell's 1px border on all four sides.
    return Math.ceil(weight / 2 + 0.5);
  }

  function glowBounds(tile, weight, zoom) {
    // Drawn just outside the cell, so a live scene's 1px border stays visible
    // inside it.
    return outsetBounds(tile, glowOffset(weight), zoom);
  }

  function casingBounds(tile, weight, zoom) {
    // A thin dark line against the glow's outer edge, so it stands out on
    // light terrain as well as on the dark ground.
    return outsetBounds(tile, glowOffset(weight) + weight / 2 + CASING_PX / 2, zoom);
  }

  function nowMarker(tile, renderer, zoom) {
    // Returns [casing, glow] (casing first, so it is drawn underneath), or
    // null when the room isn't active now.
    if (!isActiveNow(tile)) {
      return null;
    }
    var level = glowLevel(tile);
    var weight = glowWeight(level, zoom);
    var casing = L.rectangle(casingBounds(tile, weight, zoom), {
      pane: NOW_PANE,
      renderer: renderer,
      className: "evennia-maps-now-casing",
      interactive: false,
      fill: false,
      weight: CASING_PX,
    });
    var glow = L.rectangle(glowBounds(tile, weight, zoom), {
      pane: NOW_PANE,
      renderer: renderer,
      className: "evennia-maps-now evennia-maps-now-" + level,
      interactive: false,
      fill: false,
      weight: weight,
    });
    glow.nowTile = tile;
    glow.nowLevel = level;
    glow.nowCasing = casing;
    return [casing, glow];
  }

  function fitGlow(glow, zoom) {
    if (!glow.nowTile) {
      return; // a casing: its glow refits it
    }
    var weight = glowWeight(glow.nowLevel, zoom);
    glow.setStyle({ weight: weight });
    glow.setBounds(glowBounds(glow.nowTile, weight, zoom));
    glow.nowCasing.setBounds(casingBounds(glow.nowTile, weight, zoom));
  }

  function lorePinMarker(tile) {
    if (!tile.has_lore) {
      return null;
    }
    return L.marker(cellCorner(tile, "right"), {
      icon: L.divIcon({
        className: "",
        html: '<div class="evennia-maps-lore-marker">&#9733;</div>',
        iconSize: [PIN_PX, PIN_PX],
        iconAnchor: [PIN_PX, 0],
      }),
    }).bindTooltip("Lore is associated with this area.");
  }

  function hangoutMarker(tile) {
    if (!tile.hangout_type) {
      return null;
    }
    var label = hangoutLabel(tile.hangout_type);
    return L.marker(cellCorner(tile, "left"), {
      icon: L.divIcon({
        className: "",
        html:
          '<div class="evennia-maps-hangout-marker evennia-maps-hangout-' +
          hangoutSlug(tile.hangout_type) +
          '">' +
          escapeHtml(label.charAt(0)) +
          "</div>",
        iconSize: [PIN_PX, PIN_PX],
        iconAnchor: [0, 0],
      }),
    }).bindTooltip(escapeHtml(label));
  }

  function cellStroke(tile) {
    // A live scene in this room only: activity inside never takes the border.
    if (tile.has_active_scene) {
      return palette.active;
    }
    return isPortal(tile) ? palette.portal : palette.edge;
  }

  function svgNode(name, attributes, parent) {
    var node = document.createElementNS(SVG_NS, name);
    Object.keys(attributes).forEach(function (key) {
      node.setAttribute(key, attributes[key]);
    });
    if (parent) {
      parent.appendChild(node);
    }
    return node;
  }

  function makeArtLayer(tiles, renderer) {
    // One floor's terrain: a path per blending terrain, lowest first, then a
    // path of squares per crisp one, each filled with its sprite or colour.
    // Only the pieces in the renderer's view are drawn, because a whole large
    // plane is slow to paint when zoomed in. Works in zoom-0 pixels: the cell
    // at (x, y) has its top left at (x * TILE_PX, -(y + 1) * TILE_PX), so a
    // sprite pattern of one cell lines up with every cell.
    //
    // Uses Leaflet's private renderer._container, _bounds, _zoom and _update;
    // the page pins Leaflet 1.9.4 with an integrity hash.
    var layer = new L.Layer();
    var idPrefix = "evennia-maps-art-" + L.stamp(layer) + "-";
    var group = svgNode("g", { class: "evennia-maps-art" });
    var defs = svgNode("defs", {}, group);
    var patterns = 0;

    function terrainPath(tile) {
      // No tile has this rank only if the floor changed between two pages of
      // the feed; the default swatch stands in until the next refresh.
      var fill = (tile && tile.terrain_color) || palette.tile;
      if (tile && tile.sprite_url) {
        var id = idPrefix + patterns++;
        var pattern = svgNode(
          "pattern",
          { id: id, width: TILE_PX, height: TILE_PX, patternUnits: "userSpaceOnUse" },
          defs
        );
        // What shows through a see-through sprite, as on a sprite cell.
        svgNode("rect", { width: TILE_PX, height: TILE_PX, fill: palette.tile }, pattern);
        svgNode(
          "image",
          {
            href: tile.sprite_url,
            width: TILE_PX,
            height: TILE_PX,
            preserveAspectRatio: "xMidYMid slice",
          },
          pattern
        );
        fill = "url(#" + id + ")";
      }
      return svgNode("path", { class: "evennia-maps-art-fill", fill: fill }, group);
    }

    var tileByRank = {};
    var pointsByKey = {};
    // No prototype: a terrain may be named "constructor".
    var crispByTerrain = Object.create(null);
    var portalCells = [];
    tiles.forEach(function (tile) {
      var blend = tile.blend;
      // A portal may be the only cell with a terrain its neighbours draw.
      if (blend && blend.rank !== null && !tileByRank[blend.rank]) {
        tileByRank[blend.rank] = tile;
      }
      if (isPortal(tile)) {
        portalCells.push(tile);
      } else if (!blend) {
        // The setting changed between two pages of the feed. This cell draws
        // its own terrain.
        return;
      } else if (blend.rank === null) {
        (crispByTerrain[tile.terrain] = crispByTerrain[tile.terrain] || []).push(tile);
      } else {
        // Corners clockwise from the north-west. Cells share their corner
        // points; each is drawn once.
        [[0, 1], [1, 1], [1, 0], [0, 0]].forEach(function (offset, corner) {
          var x = tile.x + offset[0];
          var y = tile.y + offset[1];
          pointsByKey[x + "," + y] = {
            left: (x - 0.5) * TILE_PX,
            top: -(y + 0.5) * TILE_PX,
            pieces: blend.corners[corner],
          };
        });
      }
    });
    var points = Object.keys(pointsByKey).map(function (key) {
      return pointsByKey[key];
    });
    var rankPaths = {};
    points.forEach(function (point) {
      point.pieces.forEach(function (piece) {
        rankPaths[piece[0]] = null;
      });
    });
    var ranks = Object.keys(rankPaths).sort(function (a, b) {
      return a - b;
    });
    ranks.forEach(function (rank) {
      rankPaths[rank] = terrainPath(tileByRank[rank]);
    });
    var squares = Object.keys(crispByTerrain).map(function (terrain) {
      var cells = crispByTerrain[terrain];
      return { cells: cells, path: terrainPath(cells[0]) };
    });
    // Portal cells are opaque, but Leaflet redraws cells only when a drag
    // ends; this keeps the terrain beneath one from showing until then.
    squares.push({
      cells: portalCells,
      path: svgNode(
        "path",
        { class: "evennia-maps-art-fill", fill: palette["portal-fill"] },
        group
      ),
    });

    function redraw() {
      var map = layer._map;
      var scale = map.getZoomScale(map.getZoom(), 0);
      var origin = map.latLngToLayerPoint([0, 0]);
      var min = renderer._bounds.min.subtract(origin).divideBy(scale);
      var max = renderer._bounds.max.subtract(origin).divideBy(scale);

      function inView(left, top) {
        return (
          left + TILE_PX > min.x && left < max.x && top + TILE_PX > min.y && top < max.y
        );
      }

      group.setAttribute(
        "transform",
        "translate(" + origin.x + " " + origin.y + ") scale(" + scale + ")"
      );
      var parts = {};
      ranks.forEach(function (rank) {
        parts[rank] = [];
      });
      points.forEach(function (point) {
        if (inView(point.left, point.top)) {
          point.pieces.forEach(function (piece) {
            parts[piece[0]].push("M" + point.left + "," + point.top + blendShapes[piece[1]]);
          });
        }
      });
      ranks.forEach(function (rank) {
        rankPaths[rank].setAttribute("d", parts[rank].join(""));
      });
      squares.forEach(function (square) {
        var d = "";
        square.cells.forEach(function (tile) {
          var left = tile.x * TILE_PX;
          var top = -(tile.y + 1) * TILE_PX;
          if (inView(left, top)) {
            d += "M" + left + "," + top + blendShapes[15];
          }
        });
        square.path.setAttribute("d", d);
      });
    }

    function follow() {
      // Leaflet updates a renderer when a drag ends. Terrain covers the whole
      // map, so update as soon as the view leaves what is drawn. While zooming,
      // Leaflet scales the drawing itself.
      var map = layer._map;
      if (map.getZoom() !== renderer._zoom) {
        return;
      }
      var view = L.bounds(
        map.containerPointToLayerPoint([0, 0]),
        map.containerPointToLayerPoint(map.getSize())
      );
      if (!renderer._bounds.contains(view)) {
        renderer._update();
      }
    }

    layer.onAdd = function (map) {
      if (!map.hasLayer(renderer)) {
        renderer.addTo(map);
      }
      renderer._container.appendChild(group);
      renderer.on("update", redraw);
      map.on("move", follow);
      redraw();
    };
    layer.onRemove = function (map) {
      map.off("move", follow);
      renderer.off("update", redraw);
      group.remove();
    };
    return layer;
  }

  function buildCells(group, tiles, onSelect, artRenderer) {
    // Returns {room_id: record}. A record holds the cell's current tile and
    // colours; click and hover read it, so a refresh can update a cell in
    // place without rebinding anything.
    group.clearLayers();
    var records = {};
    var ordered = tiles;
    var blended = tiles.some(function (tile) {
      return cellKind(tile) === "outline";
    });
    if (blended) {
      group.addLayer(makeArtLayer(tiles, artRenderer()));
      // Neighbouring cells share a border line. Portals go first, so theirs
      // never covers a neighbour's live-scene border.
      ordered = tiles.filter(isPortal).concat(
        tiles.filter(function (tile) {
          return !isPortal(tile);
        })
      );
    }
    ordered.forEach(function (tile) {
      // A portal cell is a room like any other: same tooltip, same panel. Its
      // panel carries the "Go to" links.
      var cellLayers = isPortal(tile) ? portalLayers(tile) : [tileLayer(tile)];
      var cell = cellLayers[0];
      var record = {
        tile: tile,
        cell: cell,
        fill: cell.options.fillColor,
        stroke: cell.options.color,
      };
      records[tile.room_id] = record;
      cell.bindTooltip(tooltipContent(tile), {
        sticky: true,
        direction: "top",
        className: "evennia-maps-tooltip",
      });
      cell.on("click", function () {
        onSelect(record.tile, null);
      });
      addHover(cell, record);
      if (cellKind(tile) === "outline") {
        // A tooltip makes an SVG path a Tab stop in Chromium, and a drag that
        // starts on one leaves a focus ring. The room list is the keyboard
        // route to every room.
        cell.on("add", function () {
          cell.getElement().setAttribute("tabindex", "-1");
          // A mouse press still focuses the path, and Leaflet opens a tooltip
          // on focus: it would jump to the cell's middle, and come back when
          // the window regains focus. Hover alone opens it, as on a sprite.
          L.DomEvent.off(cell.getElement(), "focus blur");
        });
      }
      cellLayers.forEach(function (layer) {
        group.addLayer(layer);
      });
    });
    return records;
  }

  function updateCell(record, tile) {
    // Shape (terrain, sprite, colour, portals) is unchanged here; only what a
    // refresh can change on a cell in place: tooltip and live-scene border.
    record.tile = tile;
    record.cell.setTooltipContent(tooltipContent(tile));
    var element = record.cell.getElement ? record.cell.getElement() : null;
    var kind = cellKind(tile);
    if (kind === "sprite") {
      var className =
        "evennia-maps-tile" + (tile.has_active_scene ? " evennia-maps-tile-active" : "");
      record.cell.options.className = className;
      if (element) {
        element.classList.toggle("evennia-maps-tile-active", !!tile.has_active_scene);
      }
      return;
    }
    record.stroke = cellStroke(tile);
    record.cell.setStyle({ color: record.stroke });
    if (kind !== "swatch" && element) {
      element.classList.toggle("evennia-maps-tile-active", !!tile.has_active_scene);
    }
  }

  function buildOverlays(groups, tiles, nowRenderer, zoom) {
    // Shared across floors, so rebuilt whole from the floor on show. Clearing
    // and refilling in one task paints once.
    var rpMode = rpWeighted(tiles);
    groups.now.clearLayers();
    groups.heatmap.clearLayers();
    groups.lore.clearLayers();
    groups.hangouts.clearLayers();
    // Every casing before any glow, so a neighbour's casing never crosses a
    // glow already drawn.
    var glows = [];
    tiles.forEach(function (tile) {
      var marker = nowMarker(tile, nowRenderer, zoom);
      if (marker) {
        groups.now.addLayer(marker[0]);
        glows.push(marker[1]);
      }
      var heatmap = heatmapMarker(tile, rpMode);
      if (heatmap) {
        groups.heatmap.addLayer(heatmap);
      }
      var lorePin = lorePinMarker(tile);
      if (lorePin) {
        groups.lore.addLayer(lorePin);
      }
      var hangout = hangoutMarker(tile);
      if (hangout) {
        groups.hangouts.addLayer(hangout);
      }
    });
    glows.forEach(function (glow) {
      groups.now.addLayer(glow);
    });
    return rpMode;
  }

  function shapeKey(tile) {
    return JSON.stringify([
      tile.room_id,
      tile.x,
      tile.y,
      tile.terrain,
      tile.sprite_url,
      tile.terrain_color,
      tile.portals,
      // A neighbour's change alters the edges drawn on this cell.
      tile.blend,
    ]);
  }

  function planeShape(tiles) {
    return tiles.map(shapeKey).sort().join("\n");
  }

  function terrainKey(tiles) {
    return terrainRows(tiles)
      .map(function (tile) {
        return [tile.terrain, tile.terrain_label, tile.sprite_url, tile.terrain_color].join("|");
      })
      .join("\n");
  }

  function listKey(tiles) {
    return tiles
      .map(function (tile) {
        return [tile.room_id, tile.room_name, tile.primary_region_name, isPortal(tile)].join("|");
      })
      .sort()
      .join("\n");
  }

  function boundsFor(tiles) {
    if (!tiles.length) {
      return null;
    }
    var xs = tiles.map(function (t) {
      return t.x;
    });
    var ys = tiles.map(function (t) {
      return t.y;
    });
    // Cells occupy [n, n+1), so the far edge is max + 1 - a box drawn to max
    // alone would clip the last row and column out of the fitted view.
    return L.latLngBounds(
      [Math.min.apply(null, ys) * TILE_PX, Math.min.apply(null, xs) * TILE_PX],
      [(Math.max.apply(null, ys) + 1) * TILE_PX, (Math.max.apply(null, xs) + 1) * TILE_PX]
    );
  }

  function swatch(tile) {
    // Built as DOM nodes rather than HTML so sprite URLs and colours never
    // pass through markup.
    var node;
    if (tile.sprite_url) {
      node = document.createElement("img");
      node.src = tile.sprite_url;
      node.alt = "";
    } else {
      node = document.createElement("span");
      node.style.background = tile.terrain_color || palette.tile;
    }
    node.className = "evennia-maps-swatch";
    return node;
  }

  function terrainRows(tiles) {
    var seen = {};
    var rows = [];
    tiles.forEach(function (tile) {
      if (tile.terrain && !isPortal(tile) && !seen[tile.terrain]) {
        seen[tile.terrain] = true;
        rows.push(tile);
      }
    });
    return rows.sort(function (a, b) {
      return (a.terrain_label || a.terrain).localeCompare(b.terrain_label || b.terrain);
    });
  }

  // Narrow or short screens start with both keys closed, so the stacked pair
  // never covers the map or the layer control above it; the player's choice
  // is kept after that. Read once, for the first render only.
  var KEYS_START_OPEN = !(
    window.matchMedia && window.matchMedia("(max-width: 640px), (max-height: 760px)").matches
  );

  function renderLegend(box, tiles) {
    // A refresh re-renders the key only when the terrains changed; keep the
    // player's open/closed choice when it does, even across a floor with no
    // terrain rows.
    var previous = box.querySelector("details");
    if (previous) {
      box.dataset.open = String(previous.open);
    }
    var wasOpen = box.dataset.open ? box.dataset.open === "true" : KEYS_START_OPEN;
    box.textContent = "";
    var rows = terrainRows(tiles);
    box.hidden = !rows.length;
    if (!rows.length) {
      return;
    }
    var details = document.createElement("details");
    details.open = wasOpen;
    var summary = document.createElement("summary");
    summary.textContent = "Terrain";
    details.appendChild(summary);
    var list = document.createElement("ul");
    rows.forEach(function (tile) {
      var item = document.createElement("li");
      item.appendChild(swatch(tile));
      item.appendChild(document.createTextNode(tile.terrain_label || tile.terrain));
      list.appendChild(item);
    });
    details.appendChild(list);
    box.appendChild(details);
  }

  function roomNote(tile) {
    return [tile.terrain_label].concat(badges(tile)).filter(Boolean).join(" · ");
  }

  function setRoomNote(entry, tile) {
    var text = roomNote(tile);
    if (!text) {
      if (entry.note) {
        entry.note.remove();
        entry.note = null;
      }
      return;
    }
    if (!entry.note) {
      entry.note = document.createElement("span");
      entry.note.className = "text-muted small ml-2";
      entry.item.appendChild(entry.note);
    }
    if (entry.note.textContent !== text) {
      entry.note.textContent = text;
    }
  }

  function renderRoomList(listEl, tiles, currentTile, onSelect) {
    // The keyboard and screen-reader route to every tile: rooms grouped by
    // region, each a button that centres the map on the room and opens its
    // panel, returning focus to the button when the panel closes. Returns
    // {room_id: {button, item, note}} so a refresh can update the notes in
    // place. A button opens the room as it is now (currentTile), not as it
    // was when the list was drawn.
    var entries = {};
    listEl.textContent = "";
    var groups = {};
    tiles.forEach(function (tile) {
      var name = tile.primary_region_name || "No region";
      (groups[name] = groups[name] || []).push(tile);
    });
    Object.keys(groups)
      .sort()
      .forEach(function (name) {
        var heading = document.createElement("h2");
        heading.className = "h6 mt-3";
        heading.textContent = name;
        listEl.appendChild(heading);
        var list = document.createElement("ul");
        list.className = "list-unstyled";
        groups[name]
          .sort(function (a, b) {
            return a.room_name.localeCompare(b.room_name);
          })
          .forEach(function (tile) {
            var item = document.createElement("li");
            var button = document.createElement("button");
            button.type = "button";
            button.className = "btn btn-link btn-sm p-0";
            button.textContent = tile.room_name + (isPortal(tile) ? " (portal)" : "");
            button.dataset.roomId = tile.room_id;
            button.addEventListener("click", function () {
              onSelect(currentTile(tile.room_id) || tile, button);
            });
            item.appendChild(button);
            var entry = { button: button, item: item, note: null };
            setRoomNote(entry, tile);
            entries[tile.room_id] = entry;
            list.appendChild(item);
          });
        listEl.appendChild(list);
      });
    return entries;
  }

  function activityKeyLines(showNow, showRecent, rpMode) {
    var lines = [];
    if (showNow) {
      lines.push(
        "Active now: a glow marks a live scene or roleplay happening now, in the room " +
          "or inside a place its door leads into; it is stronger when more people are there."
      );
    }
    if (showRecent) {
      lines.push(
        "Recent activity: circle size shows " +
          (rpMode ? "hours of roleplay" : "scenes logged") +
          " here in the last " + RECENT_DAYS + " days."
      );
    }
    return lines;
  }

  function renderActivityKey(box, lines) {
    // Plain text, so it reads the same to a screen reader as it looks; hidden
    // while neither activity layer is on. Keeps its open/closed state, even
    // across a spell with both layers off.
    var previous = box.querySelector("details");
    if (previous) {
      box.dataset.open = String(previous.open);
    }
    var wasOpen = box.dataset.open ? box.dataset.open === "true" : KEYS_START_OPEN;
    box.textContent = "";
    box.hidden = !lines.length;
    if (!lines.length) {
      return;
    }
    var details = document.createElement("details");
    details.open = wasOpen;
    var summary = document.createElement("summary");
    summary.textContent = "Activity";
    details.appendChild(summary);
    lines.forEach(function (text) {
      var line = document.createElement("p");
      line.textContent = text;
      details.appendChild(line);
    });
    box.appendChild(details);
  }

  function showError(container, message) {
    // Sibling of the map container, not a child — Leaflet owns the
    // container's children and would clear an injected node.
    var banner = container.parentNode.querySelector(".evennia-maps-error");
    if (!banner) {
      banner = document.createElement("div");
      banner.className = "evennia-maps-error";
      container.parentNode.insertBefore(banner, container.nextSibling);
    }
    banner.textContent = message;
  }

  function clearError(container) {
    var banner = container.parentNode.querySelector(".evennia-maps-error");
    if (banner) {
      banner.remove();
    }
  }

  function init() {
    var container = document.getElementById("evennia-maps-live");
    if (!container) {
      return;
    }
    if (typeof L === "undefined") {
      showError(container, "The map library could not be loaded.");
      return;
    }
    readPalette(container);
    blendShapes = JSON.parse(container.dataset.blendShapes || "null");

    var tilesUrlTemplate = container.dataset.tilesUrlTemplate;
    var layers = JSON.parse(container.dataset.layers || "[]");
    var currentPlaneId = parseInt(container.dataset.planeId, 10);

    var map = L.map(container, { crs: L.CRS.Simple, minZoom: -4, maxZoom: 4 });
    map.setView([0, 0], 0);

    // The Active now glow gets a pane above the tiles (overlayPane is 400)
    // and below markers and tooltips. In the cells' own pane, sprite cells
    // (<img> elements) or cells drawn later would cover it. The pane never
    // takes the pointer, so the cell beneath keeps its tooltip, hover and
    // click.
    var nowPane = map.createPane(NOW_PANE);
    nowPane.style.zIndex = 450;
    nowPane.style.pointerEvents = "none";
    var nowRenderer = L.svg({ pane: NOW_PANE });

    // Blended terrain gets a pane and a renderer beneath the cells, made the
    // first time a floor needs them and shared by every floor.
    var sharedArtRenderer = null;

    function artRenderer() {
      if (!sharedArtRenderer) {
        var artPane = map.createPane(ART_PANE);
        artPane.style.zIndex = 350;
        artPane.style.pointerEvents = "none";
        sharedArtRenderer = L.svg({ pane: ART_PANE });
      }
      return sharedArtRenderer;
    }

    // One group per sibling elevation, created eagerly and empty so the
    // layer control holds a stable object; contents arrive lazily.
    var groupsById = {};
    // A floor's first fetch, while it is pending or after it succeeded.
    var firstLoad = {};
    layers.forEach(function (layer) {
      groupsById[layer.id] = L.layerGroup();
    });
    if (!groupsById[currentPlaneId]) {
      groupsById[currentPlaneId] = L.layerGroup();
    }

    // Overlay groups are shared across elevations (only one elevation is
    // ever the active base layer), so they're rebuilt from that elevation's
    // tiles on every load() rather than kept per-plane like groupsById.
    var overlayGroups = {
      now: L.layerGroup(),
      heatmap: L.layerGroup(),
      lore: L.layerGroup(),
      hangouts: L.layerGroup(),
    };

    var urls = {
      room: container.dataset.roomUrlTemplate,
      region: container.dataset.regionUrlTemplate,
      scene: container.dataset.sceneUrlTemplate,
      event: container.dataset.eventUrlTemplate,
      liveMap: container.dataset.liveMapUrlTemplate,
    };
    var panel = makePanel(map, container.dataset.tileDetailUrlTemplate, urls);

    // What is on show, so a refresh can update it in place.
    var activePlaneId = currentPlaneId;
    var cellsByPlane = {}; // planeId -> {room_id: record}
    var shapeByPlane = {}; // planeId -> planeShape() of what was drawn
    var fetchedAt = {}; // planeId -> Date.now() of its cached tiles
    // planeId -> the floor's last tiles fetched successfully. A floor switch
    // draws from these, never from a refresh still on its way, so a floor
    // always shows its own glows and room list.
    var tilesByPlane = {};
    var listEntries = {};
    var shownListKey = null;
    var shownTerrainKey = null;
    var rpMode = false;

    function currentTile(roomId) {
      var record = (cellsByPlane[activePlaneId] || {})[roomId];
      return record ? record.tile : null;
    }

    function selectFor(planeId) {
      return function (tile, from) {
        if (panel) {
          panel.open(tile, planeId, from);
        }
        if (from) {
          // The room panel can resize the map. Centre once its width is set.
          map.setView(cellCenter(tile), Math.max(map.getZoom(), 1), { animate: false });
        }
        if (!panel) {
          L.popup()
            .setLatLng(cellCenter(tile))
            .setContent("<strong>" + escapeHtml(tile.room_name) + "</strong>")
            .openOn(map);
        }
      };
    }

    var legend = L.control({ position: "bottomright" });
    legend.onAdd = function () {
      var box = L.DomUtil.create("div", "evennia-maps-terrain-key");
      L.DomEvent.disableClickPropagation(box);
      L.DomEvent.disableScrollPropagation(box);
      box.hidden = true;
      return box;
    };
    legend.addTo(map);

    // Same corner as the terrain key, so Leaflet stacks the two rather than
    // letting them overlap on a narrow screen.
    var activityKey = L.control({ position: "bottomright" });
    activityKey.onAdd = function () {
      var box = L.DomUtil.create("div", "evennia-maps-activity-key");
      L.DomEvent.disableClickPropagation(box);
      L.DomEvent.disableScrollPropagation(box);
      box.hidden = true;
      return box;
    };
    activityKey.addTo(map);

    var shownActivityKey = null;

    function updateActivityKey() {
      // Re-rendered only when its text changes, so a refresh doesn't take
      // keyboard focus off its summary.
      var lines = activityKeyLines(
        map.hasLayer(overlayGroups.now),
        map.hasLayer(overlayGroups.heatmap),
        rpMode
      );
      var key = lines.join("\n");
      if (key === shownActivityKey) {
        return;
      }
      shownActivityKey = key;
      renderActivityKey(activityKey.getContainer(), lines);
    }

    var listToggle = document.getElementById("evennia-maps-list-toggle");
    var listEl = document.getElementById("evennia-maps-list");
    if (listToggle && listEl) {
      listToggle.addEventListener("click", function () {
        var open = listToggle.getAttribute("aria-expanded") === "true";
        listToggle.setAttribute("aria-expanded", open ? "false" : "true");
        listEl.hidden = open;
      });
    }

    function renderList(planeId, tiles, force) {
      if (!listToggle || !listEl) {
        return;
      }
      var key = listKey(tiles);
      if (!force && key === shownListKey) {
        tiles.forEach(function (tile) {
          if (listEntries[tile.room_id]) {
            setRoomNote(listEntries[tile.room_id], tile);
          }
        });
        return;
      }
      // Rooms came, went or were renamed: draw the list again, and put the
      // keyboard focus back on the same room's button if it was in the list.
      var focused = listEl.contains(document.activeElement)
        ? document.activeElement.dataset.roomId
        : null;
      listEntries = renderRoomList(listEl, tiles, currentTile, selectFor(planeId));
      shownListKey = key;
      listToggle.hidden = !tiles.length;
      Object.keys(listEntries).forEach(function (roomId) {
        if (panel) {
          panel.retarget(Number(roomId), listEntries[roomId].button);
        }
      });
      if (focused && listEntries[focused]) {
        listEntries[focused].button.focus();
      }
    }

    function renderTerrain(tiles, force) {
      var key = terrainKey(tiles);
      if (force || key !== shownTerrainKey) {
        renderLegend(legend.getContainer(), tiles);
        shownTerrainKey = key;
      }
    }

    function draw(planeId, tiles, fit) {
      // Everything for one floor, from scratch: the first load, a floor
      // switch, or a refresh that changed the floor's rooms or their shape.
      cellsByPlane[planeId] = buildCells(
        groupsById[planeId],
        tiles,
        selectFor(planeId),
        artRenderer
      );
      shapeByPlane[planeId] = planeShape(tiles);
      rpMode = buildOverlays(overlayGroups, tiles, nowRenderer, map.getZoom());
      renderTerrain(tiles, true);
      renderList(planeId, tiles, true);
      updateActivityKey();
      refreshPanel(planeId, tiles);
      var bounds = fit ? boundsFor(tiles) : null;
      if (bounds) {
        map.fitBounds(bounds, { padding: [40, 40], maxZoom: 2 });
      }
    }

    function applyTiles(planeId, tiles) {
      // A refresh of the floor on show. The panel and the view are left alone.
      var records = cellsByPlane[planeId];
      if (!records || shapeByPlane[planeId] !== planeShape(tiles)) {
        draw(planeId, tiles, !records);
        return;
      }
      tiles.forEach(function (tile) {
        updateCell(records[tile.room_id], tile);
      });
      rpMode = buildOverlays(overlayGroups, tiles, nowRenderer, map.getZoom());
      renderTerrain(tiles, false);
      renderList(planeId, tiles, false);
      updateActivityKey();
      refreshPanel(planeId, tiles);
    }

    function refreshPanel(planeId, tiles) {
      if (panel) {
        tiles.forEach(function (tile) {
          panel.refreshInside(planeId, tile);
        });
      }
    }

    // The tile feed is fetched once per floor and cached; a successful
    // refresh replaces the cache, so a later floor switch shows fresh data. A
    // failed one leaves the last good data in place.
    function fetchPlane(planeId) {
      return fetchAllTiles(tilesUrlTemplate, planeId).then(function (tiles) {
        tilesByPlane[planeId] = tiles;
        fetchedAt[planeId] = Date.now();
        return tiles;
      });
    }

    function load(planeId, fit) {
      if (tilesByPlane[planeId]) {
        // Drawn at once from the last good data. A refresh of this floor still
        // on its way redraws it when it lands (see refresh).
        draw(planeId, tilesByPlane[planeId], fit);
        return Promise.resolve();
      }
      if (!firstLoad[planeId]) {
        firstLoad[planeId] = fetchPlane(planeId);
      }
      return firstLoad[planeId]
        .then(function () {
          if (planeId === activePlaneId) {
            draw(planeId, tilesByPlane[planeId], fit);
          }
        })
        .catch(function () {
          // Most often a 403: the tiles API requires an authenticated
          // account, while this page itself may be public. A later switch
          // or refresh tries again.
          delete firstLoad[planeId];
          if (planeId === activePlaneId) {
            showError(container, "Could not load map tiles. You may need to log in.");
          }
        });
    }

    // Refresh loop. inFlight stays true until the first load settles, so a
    // tab that turns visible mid-load doesn't ask twice.
    var inFlight = true;
    var timer = null;
    var lastRefreshAt = 0;

    function scheduleNext() {
      clearTimeout(timer);
      timer = null;
      if (!document.hidden) {
        timer = setTimeout(function () {
          timer = null;
          refresh("timer");
        }, REFRESH_MS);
      }
    }

    function stale(planeId) {
      return !fetchedAt[planeId] || Date.now() - fetchedAt[planeId] >= REFRESH_MS;
    }

    function refresh(reason) {
      if (document.hidden || inFlight) {
        return;
      }
      // Focus and visibility often fire together; the timer and a floor
      // switch are never throttled.
      if (reason !== "timer" && reason !== "switch" && Date.now() - lastRefreshAt < MIN_GAP_MS) {
        if (!timer) {
          scheduleNext();
        }
        return;
      }
      var planeId = activePlaneId;
      if (firstLoad[planeId] && !tilesByPlane[planeId]) {
        // The floor's first fetch is still on its way: that is the fresh data.
        scheduleNext();
        return;
      }
      inFlight = true;
      clearTimeout(timer);
      timer = null;
      fetchPlane(planeId)
        .then(function (tiles) {
          clearError(container);
          // A floor switch mid-request leaves this answer in the cache only.
          if (planeId === activePlaneId) {
            applyTiles(planeId, tiles);
          }
        })
        .catch(function () {
          // Keep showing (and caching) the last good data; try again next tick.
        })
        .then(function () {
          inFlight = false;
          lastRefreshAt = Date.now();
          if (activePlaneId !== planeId && stale(activePlaneId)) {
            refresh("switch");
          } else {
            scheduleNext();
          }
        });
    }

    groupsById[currentPlaneId].addTo(map);
    overlayGroups.now.addTo(map);
    load(currentPlaneId, true).then(function () {
      closeKeysClearOfLayers();
      inFlight = false;
      lastRefreshAt = Date.now();
      scheduleNext();
    });

    function closeKeysClearOfLayers() {
      // The screen-size rule above fits the usual floors and terrains. A host
      // with more of them can still grow the layer control down into the open
      // keys, so close both once, after the first draw, if they would reach
      // it. The player's later choice stands.
      var layersBox = container.querySelector(".leaflet-control-layers");
      var keyTops = [activityKey.getContainer(), legend.getContainer()]
        .filter(function (box) {
          return !box.hidden;
        })
        .map(function (box) {
          return box.getBoundingClientRect().top;
        });
      if (
        layersBox &&
        keyTops.length &&
        Math.min.apply(null, keyTops) < layersBox.getBoundingClientRect().bottom + 10
      ) {
        container
          .querySelectorAll(
            ".evennia-maps-terrain-key details, .evennia-maps-activity-key details"
          )
          .forEach(function (details) {
            details.open = false;
          });
      }
    }

    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        clearTimeout(timer);
        timer = null;
      } else {
        refresh("visible");
      }
    });
    window.addEventListener("focus", function () {
      refresh("focus");
    });

    map.on("zoomend", function () {
      var zoom = map.getZoom();
      overlayGroups.now.eachLayer(function (glow) {
        fitGlow(glow, zoom);
      });
    });
    map.on("overlayadd overlayremove", updateActivityKey);

    var overlayLayers = {
      "Active now": overlayGroups.now,
      "Recent activity": overlayGroups.heatmap,
      "Lore pins": overlayGroups.lore,
      Hangouts: overlayGroups.hangouts,
    };

    if (layers.length > 1) {
      var baseLayers = {};
      layers.forEach(function (layer) {
        baseLayers[layer.name] = groupsById[layer.id];
      });
      L.control.layers(baseLayers, overlayLayers, { collapsed: false }).addTo(map);
      map.on("baselayerchange", function (event) {
        var selected = layers.find(function (layer) {
          return groupsById[layer.id] === event.layer;
        });
        if (selected) {
          activePlaneId = selected.id;
          var cached = !!tilesByPlane[selected.id];
          load(selected.id, true);
          if (cached && stale(selected.id)) {
            refresh("switch");
          }
        }
      });
    } else {
      L.control.layers(null, overlayLayers, { collapsed: false }).addTo(map);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
