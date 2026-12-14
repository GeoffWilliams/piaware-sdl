#!/usr/bin/env python3
# Copyright (C) 2026 Geoff Williams <geoff@declarativesystems.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See the LICENSE file.

"""
Poll dump1090-fa's aircraft.json and turn contacts into polar coordinates
relative to the receiver.

Written for the FlightAware PiAware image, which runs dump1090-fa and writes
/run/dump1090-fa/aircraft.json roughly once a second. That file lives in RAM,
so polling it costs essentially nothing.

Nothing in here imports pygame -- this half is pure data, so you can test it
over SSH without a screen attached:

    python3 adsb_source.py
"""

from __future__ import annotations

import json
import math
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

EARTH_RADIUS_NM = 3440.065
METERS_PER_NM = 1852.0

DEFAULT_AIRCRAFT_JSON = "/run/dump1090-fa/aircraft.json"
DEFAULT_RECEIVER_JSON = "/run/dump1090-fa/receiver.json"


@dataclass
class Contact:
    """One aircraft, expressed relative to the receiver."""

    icao: str
    callsign: str
    range_nm: float
    bearing_deg: float          # true bearing, 0 = north, clockwise
    altitude_ft: float | None
    on_ground: bool
    track_deg: float | None     # direction of travel
    speed_kt: float | None
    age_s: float                # seconds since this position was last updated
    lat: float
    lon: float
    category: str | None = None       # ADS-B emitter category, e.g. "A5"
    type_code: str | None = None      # ICAO type designator from the aircraft database
    registration: str | None = None
    description: str | None = None
    operator: str | None = None

    @property
    def range_m(self) -> float:
        """Horizontal distance from the receiver, in metres."""
        return self.range_nm * METERS_PER_NM

    @property
    def level(self) -> str:
        """Altitude as a flight-level style string."""
        if self.on_ground:
            return "GND"
        if self.altitude_ft is None:
            return "---"
        return "FL{:03d}".format(int(round(self.altitude_ft / 100.0)))


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = phi2 - phi1
    d_lam = math.radians(lon2 - lon1)
    a = (math.sin(d_phi / 2.0) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2)
    return 2.0 * EARTH_RADIUS_NM * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial true bearing from point 1 to point 2, in degrees."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_lam = math.radians(lon2 - lon1)
    y = math.sin(d_lam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lam)
    return math.degrees(math.atan2(y, x)) % 360.0


def _load(source: str) -> dict:
    """Read a dump1090 json file from disk or over http."""
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=3.0) as response:
            return json.load(response)
    return json.loads(Path(source).read_text())


def _receiver_source(aircraft_source: str) -> str:
    """Given the path/url of aircraft.json, work out where receiver.json is."""
    if aircraft_source.endswith("aircraft.json"):
        return aircraft_source[: -len("aircraft.json")] + "receiver.json"
    return DEFAULT_RECEIVER_JSON


def discover_site(receiver_source: str) -> tuple[float, float] | None:
    """Read the receiver's own lat/lon, as configured in PiAware."""
    try:
        data = _load(receiver_source)
    except Exception:
        return None
    lat, lon = data.get("lat"), data.get("lon")
    if lat is None or lon is None:
        return None
    return float(lat), float(lon)


def _altitude(entry: dict) -> tuple[float | None, bool]:
    """Pull altitude out of an aircraft entry. alt_baro may be the string 'ground'."""
    raw = entry.get("alt_baro")
    if raw is None:
        raw = entry.get("alt_geom")
    if raw == "ground":
        return None, True
    if raw is None:
        return None, False
    try:
        return float(raw), False
    except (TypeError, ValueError):
        return None, False


def _text(entry: dict, *keys) -> str | None:
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str):
            value = value.strip()
            if value:
                return value
    return None


def _number(entry: dict, *keys) -> float | None:
    for key in keys:
        value = entry.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return None


def parse_contacts(payload: dict,
                   site_lat: float,
                   site_lon: float,
                   max_age_s: float = 60.0) -> list[Contact]:
    """Turn a decoded aircraft.json into a list of Contacts, nearest first.

    Aircraft heard on Mode S only (no position) are skipped -- there is nowhere
    to draw them.
    """
    contacts: list[Contact] = []

    for entry in payload.get("aircraft", []):
        lat, lon = entry.get("lat"), entry.get("lon")
        if lat is None or lon is None:
            continue

        age = _number(entry, "seen_pos", "seen")
        age = 0.0 if age is None else age
        if age > max_age_s:
            continue

        altitude, on_ground = _altitude(entry)
        icao = str(entry.get("hex", "?")).strip().lower()
        callsign = str(entry.get("flight", "")).strip().upper() or icao.upper()
        category = _text(entry, "category")
        type_code = _text(entry, "t", "type")

        contacts.append(Contact(
            icao=icao,
            callsign=callsign,
            range_nm=haversine_nm(site_lat, site_lon, float(lat), float(lon)),
            bearing_deg=bearing_deg(site_lat, site_lon, float(lat), float(lon)),
            altitude_ft=altitude,
            on_ground=on_ground,
            track_deg=_number(entry, "track", "true_heading"),
            speed_kt=_number(entry, "gs", "tas"),
            age_s=age,
            lat=float(lat),
            lon=float(lon),
            category=category.upper() if category else None,
            type_code=type_code.upper() if type_code else None,
            registration=_text(entry, "r", "reg"),
            description=_text(entry, "desc"),
            operator=_text(entry, "ownOp", "op"),
        ))

    contacts.sort(key=lambda c: c.range_nm)
    return contacts


class AircraftSource:
    """Polls aircraft.json on a background thread so the draw loop never blocks."""

    def __init__(self,
                 source: str = DEFAULT_AIRCRAFT_JSON,
                 site: tuple[float, float] | None = None,
                 interval: float = 1.0,
                 max_age_s: float = 60.0):
        self.source = source
        self.interval = interval
        self.max_age_s = max_age_s
        self.site = site or discover_site(_receiver_source(source))

        self._lock = threading.Lock()
        self._contacts: list[Contact] = []
        self._updated_at = 0.0
        self._error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> "AircraftSource":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> tuple[list[Contact], float, str | None]:
        """Return (contacts, seconds since last successful poll, error or None)."""
        with self._lock:
            age = time.monotonic() - self._updated_at if self._updated_at else float("inf")
            return list(self._contacts), age, self._error

    def _run(self) -> None:
        while not self._stop.is_set():
            self._poll_once()
            self._stop.wait(self.interval)

    def _poll_once(self) -> None:
        if self.site is None:
            self.site = discover_site(_receiver_source(self.source))

        try:
            payload = _load(self.source)
        except FileNotFoundError:
            self._set_error("no aircraft.json -- is dump1090-fa running?")
            return
        except Exception as exc:
            self._set_error(str(exc)[:60])
            return

        if self.site is None:
            self._set_error("receiver position unknown")
            return

        try:
            contacts = parse_contacts(payload, self.site[0], self.site[1], self.max_age_s)
        except Exception as exc:
            self._set_error("parse failed: {}".format(str(exc)[:40]))
            return

        with self._lock:
            self._contacts = contacts
            self._updated_at = time.monotonic()
            self._error = None

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._error = message


def main() -> int:
    """Print what the scope would draw. Useful for checking things over SSH."""
    source = AircraftSource()
    if source.site is None:
        print("Could not find the receiver position.")
        print("Set your site location in PiAware, or pass coordinates to the radar.")
        return 1

    print("Receiver at {:.4f}, {:.4f}".format(*source.site))
    source._poll_once()
    contacts, _, error = source.snapshot()

    if error:
        print("Error: {}".format(error))
        return 1

    print("{} contacts with positions".format(len(contacts)))
    if contacts:
        nearest = contacts[0]
        print("Nearest: {} at {:.0f} m".format(nearest.callsign, nearest.range_m))
    print()
    for contact in contacts[:20]:
        print("  {:<9} {:>6.1f} nm  {:>5.1f}deg  {:<6} {:>4} kt  {:>4.0f}s ago".format(
            contact.callsign,
            contact.range_nm,
            contact.bearing_deg,
            contact.level,
            int(contact.speed_kt) if contact.speed_kt else 0,
            contact.age_s,
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())