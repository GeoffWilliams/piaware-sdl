#!/usr/bin/env python3
# Copyright (C) 2026 Geoff Williams <geoff@declarativesystems.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See the LICENSE file.

"""
A PPI radar scope for ADS-B contacts, drawn with pygame straight to KMS/DRM.

Built for a 720x720 square HDMI panel on a Raspberry Pi running PiAware.
No X server, no Wayland, no desktop -- SDL takes the display directly.
A coarse green coastline and major town names are drawn under the sweep,
around the receiver.

    sudo apt install python3-pygame python3-yaml
    python3 piaware-sdl.py piaware-sdl.yaml

Testing on a laptop or over VNC: set windowed: true in that file.

Controls:
    tap left / right half     zoom in / out
    left / right arrows       zoom in / out
    l                         toggle labels
    esc or q                  quit

When an aircraft passes within overhead_range (default 100 m) the scope is
replaced by a picture of that aircraft, plus the airline logo, flight number
and route when they are known. The picture holds for overhead_time (default
1 minute). If the aircraft is still inside that range when the minute is up,
the picture stays until it leaves, and the radar then returns. A larger
aircraft within 10 km can take over after overhead_min_time (default 10 s),
and then gets a full overhead_time of its own.
"""

from __future__ import annotations

import io
import math
import os
import sys
import time

from adsb_source import AircraftSource
from chart import render_chart
from config import RANGE_SCALES, ConfigError, load_config
from overhead import (
    OVERHEAD_MAX_AGE_S,
    OverheadTracker,
    PhotoLibrary,
    RouteBook,
    airline_iata,
    nice_name,
    overhead_facts,
)

BG          = (0, 0, 0)
SCOPE_FILL  = (3, 14, 9)
LAND        = (7, 24, 16)       # a hint of terrain, still darker than the rings
COAST       = (18, 62, 40)      # the shore, dim until the sweep passes over it
TOWN        = (48, 112, 76)     # town names, quieter than aircraft labels
GRATICULE   = (14, 48, 33)
RING        = (26, 84, 56)
RING_OUTER  = (44, 126, 84)
SWEEP       = (95, 227, 155)
TEXT_DIM    = (61, 138, 99)
TEXT_BRIGHT = (198, 226, 210)
TEXT_HERO   = (236, 244, 238)
TEXT_WARN   = (226, 120, 96)

BAND_GROUND  = (150, 150, 150)
BAND_LOW     = (95, 227, 155)     # below 10,000 ft
BAND_MID     = (239, 185, 74)     # 10,000 to 25,000 ft
BAND_HIGH    = (127, 179, 255)    # above 25,000 ft
BAND_UNKNOWN = (110, 130, 120)

SWEEP_PERIOD_S = 4.0        # seconds per revolution
SWEEP_TRAIL_DEG = 100.0     # length of the fading tail
SWEEP_SEGMENTS = 28
SWEEP_GAIN = 0.55           # how bright the sweep gets

STALE_S = 60.0              # drop contacts older than this
PREFETCH_M = 3000.0         # grab a photo once an aircraft is this close


def load_font(pygame, size: int, bold: bool = False):
    """A real outline font when the Pi has one, otherwise pygame's built-in."""
    roots = (
        "/usr/share/fonts/truetype/dejavu",
        "/usr/share/fonts/truetype/liberation",
        "/usr/share/fonts/truetype/freefont",
    )
    names = (
        ("DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "FreeSansBold.ttf")
        if bold else
        ("DejaVuSans.ttf", "LiberationSans-Regular.ttf", "FreeSans.ttf")
    )
    for root in roots:
        for name in names:
            path = os.path.join(root, name)
            if os.path.isfile(path):
                return pygame.font.Font(path, size)
    return pygame.font.Font(None, size)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def dim(colour, factor: float):
    """Scale a colour's brightness, clamped to a valid range."""
    return (int(clamp(colour[0] * factor, 0, 255)),
            int(clamp(colour[1] * factor, 0, 255)),
            int(clamp(colour[2] * factor, 0, 255)))


def band_colour(contact):
    if contact.on_ground:
        return BAND_GROUND
    if contact.altitude_ft is None:
        return BAND_UNKNOWN
    if contact.altitude_ft < 10000:
        return BAND_LOW
    if contact.altitude_ft < 25000:
        return BAND_MID
    return BAND_HIGH


class RadarScope:
    """Owns the geometry and all the drawing."""

    def __init__(self, screen):
        import pygame

        self.pygame = pygame
        self.screen = screen
        width, height = screen.get_size()
        base = min(width, height)

        self.cx = width // 2
        self.cy = height // 2 - int(base * 0.012)
        self.radius = base // 2 - int(base * 0.058)

        self.font_label = pygame.font.Font(None, max(16, int(base * 0.031)))
        self.font_small = pygame.font.Font(None, max(14, int(base * 0.027)))
        self.font_status = pygame.font.Font(None, max(18, int(base * 0.040)))
        self.font_kicker = load_font(pygame, max(18, int(base * 0.034)))
        self.font_airline = load_font(pygame, max(28, int(base * 0.055)), bold=True)
        self.font_flight = load_font(pygame, max(46, int(base * 0.088)), bold=True)
        self.font_detail = load_font(pygame, max(18, int(base * 0.032)))
        self.font_credit = load_font(pygame, max(14, int(base * 0.024)))
        self._photo_cache = None

        size = self.radius * 2 + 2
        self.sweep_layer = pygame.Surface((size, size))
        self.sweep_rect = self.sweep_layer.get_rect(center=(self.cx, self.cy))
        self.sweep_centre = (self.radius + 1, self.radius + 1)
        self._chart = None
        self._chart_key = None

    def polar(self, range_nm: float, bearing: float, range_scale: float):
        """Range and bearing to screen pixels. Bearing 0 is up, clockwise."""
        r = (range_nm / range_scale) * self.radius
        theta = math.radians(bearing)
        return (self.cx + r * math.sin(theta), self.cy - r * math.cos(theta))

    def edge(self, bearing: float, radius: float):
        theta = math.radians(bearing)
        return (self.cx + radius * math.sin(theta), self.cy - radius * math.cos(theta))

    def _chart_surface(self, site, range_scale: int):
        """The land/sea disc for this receiver and range, built once per zoom."""
        if site is None:
            return None
        key = (round(site[0], 4), round(site[1], 4), range_scale, self.radius)
        if key != self._chart_key:
            self._chart = render_chart(
                self.pygame, self.radius, site, range_scale,
                SCOPE_FILL, LAND, COAST, TOWN, self.font_small)
            self._chart_key = key
        return self._chart

    def draw_graticule(self, range_scale: int, site=None) -> None:
        pygame = self.pygame
        centre = (self.cx, self.cy)

        chart = self._chart_surface(site, range_scale)
        if chart is None:
            pygame.draw.circle(self.screen, SCOPE_FILL, centre, self.radius)
        else:
            self.screen.blit(chart, self.sweep_rect)

        for step in (1, 2, 3):
            pygame.draw.circle(self.screen, RING, centre,
                               int(self.radius * step / 4), 1)
        pygame.draw.circle(self.screen, RING_OUTER, centre, self.radius, 2)

        pygame.draw.line(self.screen, GRATICULE,
                         (self.cx - self.radius, self.cy),
                         (self.cx + self.radius, self.cy), 1)
        pygame.draw.line(self.screen, GRATICULE,
                         (self.cx, self.cy - self.radius),
                         (self.cx, self.cy + self.radius), 1)

        for degrees in range(0, 360, 10):
            major = degrees % 30 == 0
            length = 10 if major else 5
            colour = RING_OUTER if major else RING
            pygame.draw.line(self.screen, colour,
                             self.edge(degrees, self.radius - length),
                             self.edge(degrees, self.radius), 1)

        for degrees, letter in ((0, "N"), (90, "E"), (180, "S"), (270, "W")):
            glyph = self.font_small.render(letter, True, TEXT_DIM)
            x, y = self.edge(degrees, self.radius - 26)
            self.screen.blit(glyph, glyph.get_rect(center=(int(x), int(y))))

        for step in (2, 4):
            label = "{:g}".format(range_scale * step / 4)
            glyph = self.font_small.render(label, True, dim(TEXT_DIM, 0.75))
            y = self.cy + int(self.radius * step / 4) - glyph.get_height() - 2
            self.screen.blit(glyph, (self.cx + 6, y))

    def draw_sweep(self, angle: float) -> None:
        pygame = self.pygame
        self.sweep_layer.fill(BG)
        cx, cy = self.sweep_centre

        for index in range(SWEEP_SEGMENTS):
            trailing = angle - SWEEP_TRAIL_DEG * (index + 1) / SWEEP_SEGMENTS
            leading = angle - SWEEP_TRAIL_DEG * index / SWEEP_SEGMENTS
            brightness = (1.0 - index / SWEEP_SEGMENTS) ** 2.4 * SWEEP_GAIN
            if brightness <= 0.004:
                continue

            points = [(cx, cy)]
            for degrees in (trailing, leading):
                theta = math.radians(degrees)
                points.append((cx + self.radius * math.sin(theta),
                               cy - self.radius * math.cos(theta)))
            pygame.draw.polygon(self.sweep_layer, dim(SWEEP, brightness), points)

        theta = math.radians(angle)
        pygame.draw.line(self.sweep_layer, dim(SWEEP, 0.85), (cx, cy),
                         (cx + self.radius * math.sin(theta),
                          cy - self.radius * math.cos(theta)), 2)

        self.screen.blit(self.sweep_layer, self.sweep_rect,
                         special_flags=pygame.BLEND_RGB_ADD)

    def draw_contacts(self, contacts, range_scale: int,
                      sweep_angle: float, show_labels: bool) -> int:
        pygame = self.pygame
        drawn = 0

        for contact in contacts:
            colour = band_colour(contact)

            # Radar persistence: brightest as the sweep passes, decaying until
            # it comes round again, then scaled by how fresh the data actually is.
            delta = (sweep_angle - contact.bearing_deg) % 360.0
            swept = 0.28 + 0.72 * (1.0 - delta / 360.0) ** 2.5
            fresh = clamp(1.0 - contact.age_s / STALE_S, 0.15, 1.0)
            intensity = swept * fresh

            if contact.range_nm > range_scale:
                pygame.draw.line(self.screen, dim(colour, intensity * 0.5),
                                 self.edge(contact.bearing_deg, self.radius - 16),
                                 self.edge(contact.bearing_deg, self.radius - 4), 2)
                continue

            drawn += 1
            x, y = self.polar(contact.range_nm, contact.bearing_deg, range_scale)

            if contact.track_deg is not None and contact.speed_kt:
                # Where it will be in one minute.
                ahead_nm = contact.speed_kt / 60.0
                length = (ahead_nm / range_scale) * self.radius
                theta = math.radians(contact.track_deg)
                pygame.draw.line(self.screen, dim(colour, intensity * 0.55),
                                 (int(x), int(y)),
                                 (int(x + length * math.sin(theta)),
                                  int(y - length * math.cos(theta))), 1)

            pygame.draw.circle(self.screen, dim(colour, intensity), (int(x), int(y)), 4)

            if show_labels:
                self._draw_label(contact, x, y, colour, intensity)

        return drawn

    def _draw_label(self, contact, x: float, y: float, colour, intensity: float) -> None:
        lines = [contact.callsign]
        detail = contact.level
        if contact.speed_kt:
            detail += "  {:.0f}".format(contact.speed_kt)
        lines.append(detail)

        text_colour = dim(colour, clamp(intensity * 1.15, 0.3, 1.0))
        offset_y = int(y) - 6
        for index, line in enumerate(lines):
            font = self.font_label if index == 0 else self.font_small
            glyph = font.render(line, True, text_colour)
            left = int(x) + 9
            if left + glyph.get_width() > self.screen.get_width() - 4:
                left = int(x) - 9 - glyph.get_width()
            self.screen.blit(glyph, (left, offset_y))
            offset_y += glyph.get_height() - 2

    def draw_status(self, shown: int, total: int, range_scale: int,
                    data_age: float, error) -> None:
        y = self.screen.get_height() - self.font_status.get_height() - 6

        left = "{}/{} contacts".format(shown, total)
        centre = "{} nm".format(range_scale)
        right = time.strftime("%H:%M:%S")

        if error:
            left = error
            colour_left = TEXT_WARN
        elif data_age > 5.0:
            left = "data stale"
            colour_left = TEXT_WARN
        else:
            colour_left = TEXT_DIM

        self.screen.blit(self.font_status.render(left, True, colour_left), (14, y))

        glyph = self.font_status.render(centre, True, TEXT_BRIGHT)
        self.screen.blit(glyph, glyph.get_rect(
            midtop=(self.screen.get_width() // 2, y)))

        glyph = self.font_status.render(right, True, TEXT_DIM)
        self.screen.blit(glyph, glyph.get_rect(
            topright=(self.screen.get_width() - 14, y)))

    def draw_message(self, message: str) -> None:
        glyph = self.font_status.render(message, True, TEXT_WARN)
        self.screen.blit(glyph, glyph.get_rect(center=(self.cx, self.cy)))

    def draw_overhead(self, card, photo_bytes, credit, logo_bytes=None, route=None,
                      photo_state: str = "none") -> None:
        """Full-screen card: picture, airline logo, flight number, route."""
        pygame = self.pygame
        width, height = self.screen.get_size()
        margin = max(16, int(min(width, height) * 0.045))
        gap = max(6, int(min(width, height) * 0.016))
        photo = self._decode_photo(card.icao, photo_bytes)
        logo = self._decode_photo("logo-" + (card.iata or ""), logo_bytes) if logo_bytes else None

        lines = []
        if card.flight:
            lines.append((self.font_airline, card.title, TEXT_BRIGHT))
            lines.append((self.font_flight, card.flight, TEXT_HERO))
        else:
            lines.append((self.font_flight, card.title, TEXT_HERO))
        if route:
            lines.append((self.font_detail, route, TEXT_BRIGHT))
        if card.detail:
            lines.append((self.font_detail, card.detail, TEXT_DIM))
        lines.append((self.font_detail, _overhead_meta(card), TEXT_BRIGHT))

        line_gap = max(2, gap // 3)
        text_h = 0
        for index, (font, _text, _colour) in enumerate(lines):
            if index:
                text_h += line_gap
            text_h += font.get_linesize()
        credit_h = self.font_credit.get_linesize() if credit else 0
        kicker_h = self.font_kicker.get_linesize()

        max_photo_w = width - 2 * margin
        max_photo_h = int(height * 0.50)
        if photo is not None:
            source_w, source_h = photo.get_size()
            scale = min(max_photo_w / source_w, max_photo_h / source_h)
            photo_w = max(1, int(source_w * scale))
            photo_h = max(1, int(source_h * scale))
        else:
            photo_w = min(max_photo_w, int(min(width, height) * 0.78))
            photo_h = int(photo_w * 0.42)

        block_h = kicker_h + gap + photo_h + gap + text_h
        if credit:
            block_h += gap + credit_h
        top = max(margin // 2, (height - block_h) // 2)

        kicker = self.font_kicker.render("OVERHEAD", True, SWEEP)
        self.screen.blit(kicker, kicker.get_rect(midtop=(width // 2, top)))
        clock = self.font_small.render(time.strftime("%H:%M:%S"), True, TEXT_DIM)
        self.screen.blit(clock, clock.get_rect(topright=(width - margin, top)))

        y = top + kicker_h + gap
        plate = pygame.Rect(0, 0, photo_w, photo_h)
        plate.centerx = width // 2
        plate.y = y
        if photo is not None:
            fitted = pygame.transform.smoothscale(photo, (photo_w, photo_h))
            self.screen.blit(fitted, plate)
            pygame.draw.rect(self.screen, RING_OUTER, plate, 1)
        else:
            pygame.draw.rect(self.screen, SCOPE_FILL, plate)
            pygame.draw.rect(self.screen, RING, plate, 1)
            if photo_state == "loading":
                note = "loading"
            else:
                note = "no image available"
            rows = [(note, TEXT_BRIGHT)]
            for fact in overhead_facts(card):
                rows.append((fact, TEXT_DIM))
            self._fill_plate(plate, rows)

        y = plate.bottom + gap
        max_text = width - 2 * margin
        for index, (font, text, colour) in enumerate(lines):
            if index:
                y += line_gap
            if index == 0 and logo is not None and card.iata:
                y = self._blit_logo_line(logo, text, font, colour, width // 2, y, max_text)
            else:
                y = self._blit_fit(text, font, colour, width // 2, y, max_text)

        if credit:
            self._blit_fit(credit, self.font_credit, dim(TEXT_DIM, 0.85),
                           width // 2, y + gap, max_text)

    def _blit_logo_line(self, logo, text, font, colour, center_x, y, max_width) -> int:
        """Airline mark to the left of the name, the pair centred on the screen."""
        pygame = self.pygame
        glyph = font.render(text, True, colour)
        logo_side = max(glyph.get_height(), 28)
        fitted = pygame.transform.smoothscale(logo, (logo_side, logo_side))
        gap = max(8, logo_side // 5)
        total = fitted.get_width() + gap + glyph.get_width()
        if max_width > 0 and total > max_width and glyph.get_width() > 0:
            room = max(1, max_width - fitted.get_width() - gap)
            new_height = max(1, int(glyph.get_height() * room / glyph.get_width()))
            glyph = pygame.transform.smoothscale(glyph, (room, new_height))
            total = fitted.get_width() + gap + glyph.get_width()
        height = max(fitted.get_height(), glyph.get_height())
        left = int(center_x - total / 2)
        self.screen.blit(fitted, (left, int(y + (height - fitted.get_height()) / 2)))
        self.screen.blit(glyph, (left + fitted.get_width() + gap,
                                 int(y + (height - glyph.get_height()) / 2)))
        return int(y + height)

    def _blit_fit(self, text, font, colour, center_x, y, max_width) -> int:
        glyph = font.render(text, True, colour)
        if max_width > 0 and glyph.get_width() > max_width:
            new_height = max(1, int(glyph.get_height() * max_width / glyph.get_width()))
            glyph = self.pygame.transform.smoothscale(glyph, (int(max_width), new_height))
        rect = glyph.get_rect(midtop=(int(center_x), int(y)))
        self.screen.blit(glyph, rect)
        return rect.bottom

    def _fill_plate(self, plate, rows) -> None:
        """Centre a few lines in the photograph space."""
        gap = max(4, plate.h // 28)
        glyphs = []
        limit = max(1, plate.w - 24)
        for text, colour in rows:
            glyph = self.font_detail.render(text, True, colour)
            if glyph.get_width() > limit:
                new_height = max(1, int(glyph.get_height() * limit / glyph.get_width()))
                glyph = self.pygame.transform.smoothscale(glyph, (limit, new_height))
            glyphs.append(glyph)
        total = sum(glyph.get_height() for glyph in glyphs) + gap * (len(glyphs) - 1)
        y = plate.centery - total / 2
        for glyph in glyphs:
            rect = glyph.get_rect(midtop=(plate.centerx, int(y)))
            self.screen.blit(glyph, rect)
            y += glyph.get_height() + gap

    def _decode_photo(self, icao, photo_bytes):
        if not photo_bytes:
            return None
        key = (icao, len(photo_bytes), photo_bytes[:24])
        if self._photo_cache and self._photo_cache[0] == key:
            return self._photo_cache[1]
        pygame = self.pygame
        try:
            try:
                surface = pygame.image.load(io.BytesIO(photo_bytes), "aircraft.jpg")
            except TypeError:
                surface = pygame.image.load(io.BytesIO(photo_bytes))
            try:
                surface = surface.convert()
            except Exception:
                pass
        except Exception:
            return None
        self._photo_cache = (key, surface)
        return surface


def _overhead_meta(card) -> str:
    if card.altitude_ft is None:
        altitude = None
    elif card.altitude_ft >= 18000:
        altitude = "FL{:03d}".format(int(round(card.altitude_ft / 100.0)))
    else:
        altitude = "{:,.0f} ft".format(card.altitude_ft)
    if card.close_m < 50:
        where = "overhead"
    else:
        where = "{:.0f} m".format(round(card.close_m))
    if altitude:
        return "{}    {}".format(altitude, where)
    return where


def _queue_pictures(photos, icao, registration, type_code, type_name, iata) -> None:
    photos.request(icao, registration)
    photos.request_type(type_code, type_name)
    if iata:
        photos.request_logo(iata)


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] in ("-h", "--help"):
        print("usage: piaware-sdl.py CONFIG.yaml", file=sys.stderr)
        return 0 if len(sys.argv) == 2 else 2
    try:
        cfg = load_config(sys.argv[1])
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # These must be set before SDL initialises its video backend.
    if cfg.connector is not None:
        os.environ["SDL_KMSDRM_CONNECTOR_INDEX"] = str(cfg.connector)
    if not cfg.windowed:
        os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")

    import pygame

    site = None
    if cfg.site:
        latitude, longitude = (float(part) for part in cfg.site.split(","))
        site = (latitude, longitude)

    source = AircraftSource(source=cfg.source, site=site).start()

    # Only what we need. pygame.init() would also start the audio mixer, which
    # fills the journal with ALSA errors on a Pi with no sound card configured.
    pygame.display.init()
    pygame.font.init()
    pygame.mouse.set_visible(False)

    if cfg.windowed:
        screen = pygame.display.set_mode((cfg.size, cfg.size))
        pygame.display.set_caption("ADS-B radar")
    else:
        screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)

    scope = RadarScope(screen)
    clock = pygame.time.Clock()

    overhead = None
    photos = None
    if not cfg.no_overhead:
        overhead = OverheadTracker(
            radius_m=cfg.overhead_range,
            hold_s=cfg.overhead_time,
            min_time_s=cfg.overhead_min_time,
        )
        photos = PhotoLibrary(contact=cfg.photo_contact, cache_dir=cfg.cache_dir)
        routes = RouteBook(cache_dir=cfg.cache_dir, contact=cfg.photo_contact)

    range_index = RANGE_SCALES.index(cfg.range)
    show_labels = not cfg.no_labels
    running = True
    started = time.monotonic()
    announced = None

    def zoom(direction: int) -> int:
        return int(clamp(range_index + direction, 0, len(RANGE_SCALES) - 1))

    while running:
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False

            elif event.type == pygame.KEYDOWN:
                if event.key in (pygame.K_ESCAPE, pygame.K_q):
                    running = False
                elif event.key in (pygame.K_LEFT, pygame.K_MINUS):
                    range_index = zoom(-1)
                elif event.key in (pygame.K_RIGHT, pygame.K_EQUALS, pygame.K_PLUS):
                    range_index = zoom(1)
                elif event.key == pygame.K_l:
                    show_labels = not show_labels

            elif event.type == pygame.FINGERDOWN:
                range_index = zoom(-1 if event.x < 0.5 else 1)

            elif event.type == pygame.MOUSEBUTTONDOWN:
                fraction = event.pos[0] / screen.get_width()
                range_index = zoom(-1 if fraction < 0.5 else 1)

        range_scale = RANGE_SCALES[range_index]
        now = time.monotonic()
        sweep_angle = ((now - started) / SWEEP_PERIOD_S * 360.0) % 360.0
        contacts, data_age, error = source.snapshot()

        card = None
        if overhead is not None and source.site is not None:
            fresh = contacts if data_age <= OVERHEAD_MAX_AGE_S else []
            card = overhead.update(fresh, source.site, now)
            nearby = sorted(
                (contact for contact in fresh
                 if not contact.on_ground
                 and contact.range_m <= max(PREFETCH_M, cfg.overhead_range)),
                key=lambda contact: contact.range_m,
            )
            for contact in nearby[:4]:
                _queue_pictures(
                    photos, contact.icao, contact.registration,
                    contact.type_code, nice_name(contact.description),
                    airline_iata(contact),
                )
            if card is not None:
                _queue_pictures(
                    photos, card.icao, card.registration,
                    card.type_code, card.type_name, card.iata,
                )

        screen.fill(BG)
        if card is not None:
            token = (card.icao, card.shown_at)
            if announced != token:
                announced = token
                if card.flight and card.flight != card.title:
                    label = "{} {}".format(card.title, card.flight)
                else:
                    label = card.title
                print("overhead: {}  {:.0f} m".format(label, card.close_m), flush=True)
            blob, photographer, kind, photo_state = photos.picture(
                card.icao, card.type_code, card.type_name)
            if kind == "airframe" and photographer:
                credit = "Photo: {}  /  planespotters.net".format(photographer)
            elif kind == "airframe":
                credit = "planespotters.net"
            elif kind == "type":
                credit = "Photo: Wikimedia Commons"
            else:
                credit = None
            if card.flight:
                routes.request(card.flight)
            scope.draw_overhead(
                card, blob, credit, photos.logo(card.iata),
                routes.line(card.flight), photo_state,
            )
        else:
            announced = None
            scope.draw_graticule(range_scale, source.site)
            scope.draw_sweep(sweep_angle)

            if source.site is None:
                scope.draw_message("no receiver position -- set site in the config")
                shown = 0
            else:
                shown = scope.draw_contacts(contacts, range_scale, sweep_angle, show_labels)

            scope.draw_status(shown, len(contacts), range_scale, data_age, error)
        pygame.display.flip()
        clock.tick(cfg.fps)

    source.stop()
    pygame.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())