# Copyright (C) 2026 Geoff Williams <geoff@declarativesystems.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See the LICENSE file.
#
# land.dat and places.dat are Natural Earth data and stay in the public domain.

"""A coarse land/sea chart for the radar scope.

The shapes are Natural Earth 1:50,000,000 land polygons, public domain,
quantized to 0.01 degree in land.dat. Town names are Natural Earth populated
places of at least 20,000 people, in places.dat. Both cover the whole world.
The shore is rough on purpose: enough to recognise a coast, not a chart you
would navigate by.

Polygons and towns are projected into nautical miles east and north of the
receiver, including across the date line. A polygon that covers the receiver
but whose shore is outside the current range is filled as solid land. Longer
ranges keep only the larger towns, so the scope does not fill up with names.
"""

from __future__ import annotations

import math
import struct
from pathlib import Path

from adsb_source import EARTH_RADIUS_NM

_NM_PER_DEG = EARTH_RADIUS_NM * math.pi / 180.0
_POLYGONS = None
_PLACES = None
_MAX_LABELS = 8

# Population floor at each range ring. The steps match the scope's zoom.
_MIN_POP = (
    (10, 20000),
    (20, 20000),
    (40, 40000),
    (80, 60000),
    (150, 100000),
    (250, 150000),
)


def render_chart(pygame, radius: int, site: tuple[float, float], range_scale: float,
                 ocean, land, coast, town=None, font=None):
    """A circle-masked chart surface, or None if the land data cannot be read.

    The surface is the same size as the sweep layer: ``radius * 2 + 2``, with
    the receiver at its centre.
    """
    polygons = _polygons()
    if not polygons:
        return None

    size = radius * 2 + 2
    centre = radius + 1
    limit = float(range_scale) + 0.5
    layer = pygame.Surface((size, size))
    layer.fill(ocean)

    site_lat, site_lon = site
    pad_lat = limit / _NM_PER_DEG + 0.05
    pad_lon = pad_lat / max(0.2, math.cos(math.radians(site_lat))) + 0.05

    def project(lat: float, lon: float) -> tuple[float, float]:
        return _project(site_lat, site_lon, lat, lon)

    def pix(east: float, north: float) -> tuple[int, int]:
        return (int(round(centre + east / range_scale * radius)),
                int(round(centre - north / range_scale * radius)))

    for rings in polygons:
        exterior, *holes = rings
        hits = _bbox_hits(exterior[1], site_lat, site_lon, pad_lat, pad_lon)
        on_land = _contains(site_lat, site_lon, exterior)
        in_hole = False
        if on_land:
            for hole in holes:
                if _contains(site_lat, site_lon, hole):
                    on_land = False
                    in_hole = True
                    break
        if not hits and not on_land and not in_hole:
            continue

        if not hits and on_land:
            layer.fill(land)
        elif not hits and in_hole:
            layer.fill(ocean)
            continue

        if hits:
            clipped = _clip_polygon([project(lat, lon) for lat, lon in exterior[0]], limit)
            if len(clipped) >= 3:
                pygame.draw.polygon(layer, land, [pix(*point) for point in clipped])
            elif on_land:
                layer.fill(land)
            for hole in holes:
                if not _bbox_hits(hole[1], site_lat, site_lon, pad_lat, pad_lon):
                    if _contains(site_lat, site_lon, hole):
                        layer.fill(ocean)
                    continue
                clipped_hole = _clip_polygon(
                    [project(lat, lon) for lat, lon in hole[0]], limit)
                if len(clipped_hole) >= 3:
                    pygame.draw.polygon(layer, ocean, [pix(*point) for point in clipped_hole])
                elif _contains(site_lat, site_lon, hole):
                    # The lake covers the whole scope, so the shore is off the edge.
                    layer.fill(ocean)

        for ring in rings:
            if not _bbox_hits(ring[1], site_lat, site_lon, pad_lat, pad_lon):
                continue
            for line in _coast_lines(ring[0], project, limit):
                pygame.draw.lines(layer, coast, False, [pix(*point) for point in line], 1)

    if font is not None and town is not None:
        _draw_towns(pygame, layer, font, town, site_lat, site_lon,
                    range_scale, centre, radius, pix)

    return _circle_mask(pygame, layer, radius, centre)


def _project(site_lat: float, site_lon: float, lat: float, lon: float) -> tuple[float, float]:
    """Nautical miles east and north of the receiver. Longitude wraps at ±180."""
    dlon = (lon - site_lon + 180.0) % 360.0 - 180.0
    east = math.radians(dlon) * math.cos(math.radians(site_lat)) * EARTH_RADIUS_NM
    north = math.radians(lat - site_lat) * EARTH_RADIUS_NM
    return east, north


def _min_pop(range_scale: float) -> int:
    for limit, population in _MIN_POP:
        if range_scale <= limit:
            return population
    return _MIN_POP[-1][1]


def towns_in_view(site_lat: float, site_lon: float, range_scale: float):
    """Major towns inside this range, largest first. Overlap is decided later."""
    minimum = _min_pop(range_scale)
    reach = float(range_scale) * 0.90
    found = []
    largest = None
    for lat, lon, population, name in _places():
        east, north = _project(site_lat, site_lon, lat, lon)
        if math.hypot(east, north) > reach:
            continue
        item = (population, name, east, north)
        if largest is None or population > largest[0]:
            largest = item
        if population >= minimum:
            found.append(item)
    # A small capital still gets its name when nothing larger is in range.
    if not found and largest is not None:
        found.append(largest)
    found.sort(reverse=True)
    return found


def _draw_towns(pygame, layer, font, colour, site_lat, site_lon,
                range_scale, centre, radius, pix) -> None:
    placed = []
    inset = radius - 10
    for _population, name, east, north in towns_in_view(site_lat, site_lon, range_scale):
        if len(placed) >= _MAX_LABELS:
            break
        x, y = pix(east, north)
        glyph = font.render(name, True, colour)
        for side in (1, -1):
            rect = glyph.get_rect()
            if side > 0:
                rect.midleft = (x + 6, y)
            else:
                rect.midright = (x - 6, y)
            if not _rect_inside(rect, centre, inset):
                continue
            padded = rect.inflate(8, 4)
            if any(padded.colliderect(other) for other in placed):
                continue
            pygame.draw.circle(layer, colour, (x, y), 2)
            layer.blit(glyph, rect)
            placed.append(padded)
            break


def _rect_inside(rect, centre: int, limit: int) -> bool:
    for px in (rect.left, rect.right):
        for py in (rect.top, rect.bottom):
            dx = px - centre
            dy = py - centre
            if dx * dx + dy * dy > limit * limit:
                return False
    return True


def _places():
    global _PLACES
    if _PLACES is None:
        _PLACES = _load_places(Path(__file__).with_name("places.dat"))
    return _PLACES


def _load_places(path: Path):
    blob = path.read_bytes()
    if blob[:4] != b"PLCS":
        raise ValueError("places.dat is not a town file")
    version, count = struct.unpack_from("<HH", blob, 4)
    if version != 1:
        raise ValueError("unsupported places.dat version")
    pos = 8
    places = []
    for _ in range(count):
        lat, lon, population, length = struct.unpack_from("<hhIB", blob, pos)
        pos += 9
        name = blob[pos:pos + length].decode("ascii")
        pos += length
        places.append((lat / 100.0, lon / 100.0, population, name))
    if pos != len(blob):
        raise ValueError("places.dat is truncated")
    return places


def _polygons():
    global _POLYGONS
    if _POLYGONS is None:
        _POLYGONS = _load(Path(__file__).with_name("land.dat"))
    return _POLYGONS


def _load(path: Path):
    blob = path.read_bytes()
    if blob[:4] != b"PLND":
        raise ValueError("land.dat is not a chart file")
    version, count = struct.unpack_from("<HH", blob, 4)
    if version != 1:
        raise ValueError("unsupported land.dat version")
    pos = 8
    polygons = []
    for _ in range(count):
        (nrings,) = struct.unpack_from("<H", blob, pos)
        pos += 2
        rings = []
        for _ring in range(nrings):
            (npts,) = struct.unpack_from("<H", blob, pos)
            pos += 2
            points = []
            for _point in range(npts):
                lat, lon = struct.unpack_from("<hh", blob, pos)
                pos += 4
                points.append((lat / 100.0, lon / 100.0))
            if len(points) >= 3:
                lats = [point[0] for point in points]
                lons = [point[1] for point in points]
                rings.append((points, (min(lats), max(lats), min(lons), max(lons))))
        if rings:
            polygons.append(rings)
    if pos != len(blob):
        raise ValueError("land.dat is truncated")
    return polygons


def _bbox_hits(bbox, lat: float, lon: float, pad_lat: float, pad_lon: float) -> bool:
    min_lat, max_lat, min_lon, max_lon = bbox
    if max_lat < lat - pad_lat or min_lat > lat + pad_lat:
        return False
    west, east = lon - pad_lon, lon + pad_lon
    return (_intervals_overlap(min_lon, max_lon, west, east)
            or _intervals_overlap(min_lon - 360.0, max_lon - 360.0, west, east)
            or _intervals_overlap(min_lon + 360.0, max_lon + 360.0, west, east))


def _contains(lat: float, lon: float, ring) -> bool:
    """True when the receiver sits inside this shore ring."""
    points, (min_lat, max_lat, min_lon, max_lon) = ring
    if lat < min_lat or lat > max_lat or lon < min_lon or lon > max_lon:
        return False
    inside = False
    count = len(points)
    for index in range(count):
        lat1, lon1 = points[index]
        lat2, lon2 = points[(index + 1) % count]
        if (lat1 > lat) == (lat2 > lat):
            continue
        cross = lon1 + (lon2 - lon1) * (lat - lat1) / (lat2 - lat1)
        if lon < cross:
            inside = not inside
    return inside


def _intervals_overlap(a0: float, a1: float, b0: float, b1: float) -> bool:
    return a0 <= b1 and b0 <= a1


def _clip_polygon(points, limit: float):
    """Clip a polygon in nautical miles to the square around the receiver."""
    clipped = points
    for inside, border in (
        (lambda point: point[0] >= -limit, lambda a, b: _cross(a, b, 0, -limit)),
        (lambda point: point[0] <= limit, lambda a, b: _cross(a, b, 0, limit)),
        (lambda point: point[1] >= -limit, lambda a, b: _cross(a, b, 1, -limit)),
        (lambda point: point[1] <= limit, lambda a, b: _cross(a, b, 1, limit)),
    ):
        if not clipped:
            return []
        nxt = []
        previous = clipped[-1]
        previous_in = inside(previous)
        for current in clipped:
            current_in = inside(current)
            if current_in:
                if not previous_in:
                    nxt.append(border(previous, current))
                nxt.append(current)
            elif previous_in:
                nxt.append(border(previous, current))
            previous = current
            previous_in = current_in
        clipped = nxt
    return _dedupe(clipped)


def _cross(start, end, axis: int, value: float):
    delta = end[axis] - start[axis]
    if delta == 0:
        return (value, start[1]) if axis == 0 else (start[0], value)
    t = (value - start[axis]) / delta
    return (start[0] + t * (end[0] - start[0]), start[1] + t * (end[1] - start[1]))


def _coast_lines(points, project, limit: float):
    """Shore segments that cross the visible square, joined into polylines."""
    lines = []
    current = []
    count = len(points)
    for index in range(count):
        segment = _clip_segment(project(*points[index]),
                                project(*points[(index + 1) % count]), limit)
        if segment is None:
            if len(current) >= 2:
                lines.append(current)
            current = []
            continue
        start, end = segment
        if not current:
            current = [start, end]
        elif _near(current[-1], start):
            current.append(end)
        else:
            lines.append(current)
            current = [start, end]
    if len(current) >= 2:
        lines.append(current)
    return lines


def _clip_segment(start, end, limit: float):
    """Liang–Barsky clip of one shore segment to the visible square."""
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, start[0] + limit), (dx, limit - start[0]),
                 (-dy, start[1] + limit), (dy, limit - start[1])):
        if abs(p) < 1e-9:
            if q < 0:
                return None
            continue
        t = q / p
        if p < 0:
            if t > t1:
                return None
            if t > t0:
                t0 = t
        else:
            if t < t0:
                return None
            if t < t1:
                t1 = t
    return ((start[0] + t0 * dx, start[1] + t0 * dy),
            (start[0] + t1 * dx, start[1] + t1 * dy))


def _dedupe(points):
    kept = []
    for point in points:
        if not kept or not _near(kept[-1], point):
            kept.append(point)
    if len(kept) >= 2 and _near(kept[0], kept[-1]):
        kept.pop()
    return kept


def _near(a, b) -> bool:
    return abs(a[0] - b[0]) < 0.01 and abs(a[1] - b[1]) < 0.01


def _circle_mask(pygame, layer, radius: int, centre: int):
    mask = pygame.Surface(layer.get_size(), pygame.SRCALPHA)
    mask.fill((0, 0, 0, 0))
    pygame.draw.circle(mask, (255, 255, 255, 255), (centre, centre), radius)
    masked = layer.convert_alpha()
    masked.blit(mask, (0, 0), special_flags=pygame.BLEND_RGBA_MULT)
    return masked
