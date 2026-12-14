#!/usr/bin/env python3
# Copyright (C) 2026 Geoff Williams <geoff@declarativesystems.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See the LICENSE file.

"""
Replace the radar with a picture while an aircraft is overhead.

"Overhead" is a horizontal distance from the receiver, default 100 m. A jet
covers that in well under a second, and aircraft.json only updates about once
a second, so the check follows the track between fixes (and a few seconds
back along the heading) instead of trusting the latest dot alone.

The picture then stays up for a configurable hold (default one minute) so a
fast pass is actually readable. If the aircraft is still inside the range
when the hold ends, the picture stays until it leaves. The radar comes back
once both are true: the hold has elapsed, and the aircraft has gone.

Several aircraft inside the range at once: the largest is shown. A larger
one already on screen is not replaced until overhead_min_time (default 10 s)
has passed. After that, a larger aircraft within 10 km takes over and the
hold starts again.
"""

from __future__ import annotations

import json
import math
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from adsb_source import Contact

EARTH_RADIUS_M = 6371000.0
OVERHEAD_MAX_AGE_S = 15.0     # ignore positions older than this for the trigger
PASS_WINDOW_S = 5.0           # how far back along the track we look for a pass
PHOTO_CACHE_S = 24 * 3600     # planespotters allows the JSON to be cached this long
PHOTO_RETRY_S = 30.0
ROUTE_CACHE_S = 24 * 3600     # a callsign's route can change, so this one does expire
INTEREST_RADIUS_M = 10000.0  # a larger aircraft this close can take over the picture

_CALLSIGN = re.compile(r"^([A-Z]{3})([0-9][0-9A-Z]*)$")
_HEX = re.compile(r"^[0-9a-fA-F]{6}$")

# Mid-band estimates, used when the airframe type is unknown. Kilograms.
CATEGORY_KG = {
    "A5": 250000,   # heavy, 300,000 lb and above
    "A4": 116000,   # high-vortex large (757)
    "A3": 90000,    # large, 75,000 to 300,000 lb
    "A2": 20000,    # small, 15,500 to 75,000 lb
    "A6": 15000,    # high performance
    "A7": 6000,     # rotorcraft
    "A1": 3000,     # light, under 15,500 lb
    "B2": 2000,     # lighter than air
    "B1": 600,      # glider
    "B4": 300,      # ultralight
    "B6": 200,      # UAV
}

# Approximate max takeoff weight in kilograms, for "which one is bigger".
# Order matters more than the last tonne.
TYPE_MTOW_KG = {
    "A388": 575000, "A380": 575000,
    "B748": 448000, "B744": 397000, "B743": 378000, "B742": 378000,
    "A346": 368000, "A345": 372000, "A343": 277000, "A342": 275000,
    "B77W": 352000, "B77L": 347000, "B773": 299000, "B772": 298000,
    "A35K": 316000, "A359": 280000,
    "MD11": 286000, "DC10": 264000,
    "B78X": 254000, "B789": 254000, "B788": 228000,
    "A339": 251000, "A338": 242000, "A333": 242000, "A332": 242000,
    "B764": 204000, "B763": 187000, "B762": 179000,
    "A306": 171000, "A310": 164000,
    "B753": 122000, "B752": 116000,
    "A21N": 97000, "A321": 93500, "B39M": 88000, "B3XM": 90000,
    "B739": 85000, "B38M": 82000, "A20N": 79000, "B738": 79000,
    "A320": 78000, "A319": 75500, "B737": 70000, "A318": 68000,
    "B736": 66000, "B734": 68000, "B733": 63000,
    "BCS3": 70000, "BCS1": 63000,
    "B712": 55000, "E295": 62000, "E290": 56000,
    "E195": 52000, "E190": 52000, "E75L": 40000, "E170": 39000,
    "CRJX": 42000, "CRJ9": 38000, "CRJ7": 34000, "CRJ2": 23000,
    "E145": 22000, "E135": 20000,
    "GLF6": 45000, "GLEX": 45000, "GLF5": 41000, "GL7T": 48000,
    "FA8X": 33000, "FA7X": 32000, "CL60": 22000, "CL35": 18000,
    "C68A": 14000, "C56X": 9000, "C510": 3900,
    "DH8D": 30000, "DH8C": 19000, "DH8A": 16000,
    "AT76": 23000, "AT75": 23000, "AT46": 19000, "AT45": 19000,
    "SB20": 23000, "SF34": 13000,
    "B350": 6800, "BE20": 5700, "PC12": 4700, "C208": 4000,
    "C172": 1100, "C182": 1400, "C206": 1600,
    "A139": 6800, "S92": 12000, "EC45": 3600, "EC35": 2900,
    "B06": 1500, "R44": 1100,
}

ROTOR_TYPES = {
    "R22", "R44", "R66", "B06", "B407", "B412", "B429", "B430",
    "S76", "S92", "EC20", "EC30", "EC35", "EC45", "EC55", "EC75",
    "A109", "A139", "A169", "A189", "AS50", "AS55", "GAZL", "H125",
}

# ICAO telephony / callsign prefix to a name. ADS-B callsigns look like QFA401.
AIRLINES = {
    "AAL": "American Airlines",
    "AAY": "Allegiant Air",
    "ABW": "AirBridgeCargo",
    "ACA": "Air Canada",
    "AEA": "Air Europa",
    "AEE": "Aegean Airlines",
    "AFL": "Aeroflot",
    "AFR": "Air France",
    "AIC": "Air India",
    "AIQ": "Thai AirAsia",
    "AKJ": "Akasa Air",
    "ALK": "SriLankan Airlines",
    "AMX": "Aeromexico",
    "ANA": "All Nippon Airways",
    "ANG": "Air Niugini",
    "ANO": "Airnorth",
    "ANZ": "Air New Zealand",
    "APJ": "Peach",
    "ARG": "Aerolineas Argentinas",
    "ASA": "Alaska Airlines",
    "ASL": "Air Serbia",
    "ASY": "Royal Australian Air Force",
    "AUA": "Austrian",
    "AVA": "Avianca",
    "AWQ": "Indonesia AirAsia",
    "AXM": "AirAsia",
    "AZA": "ITA Airways",
    "AZU": "Azul",
    "BAF": "Belgian Air Force",
    "BAW": "British Airways",
    "BEE": "Flybe",
    "BEL": "Brussels Airlines",
    "BOX": "AeroLogic",
    "BTK": "Batik Air",
    "CAL": "China Airlines",
    "CAO": "Air China Cargo",
    "CCA": "Air China",
    "CEB": "Cebu Pacific",
    "CES": "China Eastern",
    "CFE": "BA CityFlyer",
    "CFG": "Condor",
    "CFC": "Canadian Armed Forces",
    "CHH": "Hainan Airlines",
    "CKK": "China Cargo Airlines",
    "CLX": "Cargolux",
    "CMP": "Copa Airlines",
    "CPA": "Cathay Pacific",
    "CRK": "Hong Kong Airlines",
    "CSA": "Czech Airlines",
    "CSN": "China Southern",
    "CTN": "Croatia Airlines",
    "CXA": "Xiamen Airlines",
    "DAL": "Delta Air Lines",
    "DLH": "Lufthansa",
    "EDV": "Endeavor Air",
    "EIN": "Aer Lingus",
    "EJU": "easyJet Europe",
    "ELY": "El Al",
    "ETH": "Ethiopian Airlines",
    "ETD": "Etihad",
    "EVA": "EVA Air",
    "EWG": "Eurowings",
    "EXS": "Jet2",
    "EZY": "easyJet",
    "FAF": "French Air Force",
    "FDB": "flydubai",
    "FDX": "FedEx",
    "FIN": "Finnair",
    "FJI": "Fiji Airways",
    "GAF": "German Air Force",
    "GFA": "Gulf Air",
    "GIA": "Garuda Indonesia",
    "GLO": "Gol",
    "GTI": "Atlas Air",
    "HAL": "Hawaiian Airlines",
    "HKE": "Hong Kong Express",
    "HVN": "Vietnam Airlines",
    "IAM": "Italian Air Force",
    "IBE": "Iberia",
    "IBS": "Iberia Express",
    "ICE": "Icelandair",
    "IGO": "IndiGo",
    "ITY": "ITA Airways",
    "JAL": "Japan Airlines",
    "JBU": "JetBlue",
    "JIA": "PSA Airlines",
    "JJP": "Jetstar Japan",
    "JNA": "Jin Air",
    "JST": "Jetstar",
    "JZA": "Jazz Aviation",
    "KAC": "Kuwait Airways",
    "KAL": "Korean Air",
    "KLM": "KLM",
    "KQA": "Kenya Airways",
    "LAN": "LATAM",
    "LNI": "Lion Air",
    "LOG": "Loganair",
    "LOT": "LOT",
    "LPE": "LATAM Peru",
    "MAS": "Malaysia Airlines",
    "MEA": "Middle East Airlines",
    "MPH": "Martinair",
    "MSR": "EgyptAir",
    "NAX": "Norwegian",
    "NKS": "Spirit",
    "NOZ": "Norwegian",
    "NWK": "Network Aviation",
    "NZM": "Mount Cook Airline",
    "OMA": "Oman Air",
    "PAL": "Philippine Airlines",
    "PGT": "Pegasus",
    "PIA": "Pakistan International",
    "POE": "Porter Airlines",
    "QFA": "Qantas",
    "QJE": "QantasLink",
    "QLK": "QantasLink",
    "QTR": "Qatar Airways",
    "QXE": "Horizon Air",
    "RAM": "Royal Air Maroc",
    "RCH": "US Air Force",
    "ROT": "TAROM",
    "RPA": "Republic Airways",
    "RRR": "Royal Air Force",
    "RXA": "Regional Express",
    "RYR": "Ryanair",
    "SAA": "South African Airways",
    "SAS": "SAS",
    "SEJ": "SpiceJet",
    "SHT": "British Airways",
    "SIA": "Singapore Airlines",
    "SKW": "SkyWest",
    "SLK": "SilkAir",
    "SVA": "Saudia",
    "SWA": "Southwest Airlines",
    "SWR": "SWISS",
    "SXS": "SunExpress",
    "TAM": "LATAM Brasil",
    "TAP": "TAP Air Portugal",
    "TAY": "ASL Airlines",
    "TGW": "Scoot",
    "THA": "Thai Airways",
    "THY": "Turkish Airlines",
    "TOM": "TUI",
    "TRA": "Transavia",
    "TSC": "Air Transat",
    "TVF": "Transavia",
    "UAE": "Emirates",
    "UAL": "United Airlines",
    "UPS": "UPS",
    "UTY": "Alliance Airlines",
    "VIR": "Virgin Atlantic",
    "VIV": "Viva",
    "VJC": "VietJet",
    "VLG": "Vueling",
    "VOI": "Volaris",
    "VOZ": "Virgin Australia",
    "VTI": "Vistara",
    "WJA": "WestJet",
    "WUK": "Wizz Air",
    "WZZ": "Wizz Air",
    "XAX": "AirAsia X",
}

# IATA code for the airline logo. Only set where the mark is the operating airline.
AIRLINE_IATA = {
    "AAL": "AA", "AAY": "G4", "ACA": "AC", "AEA": "UX", "AEE": "A3",
    "AFL": "SU", "AFR": "AF", "AIC": "AI", "AIQ": "FD", "ALK": "UL",
    "AMX": "AM", "ANA": "NH", "ANG": "PX", "ANO": "TL", "ANZ": "NZ",
    "APJ": "MM", "ARG": "AR", "ASA": "AS", "AUA": "OS", "AVA": "AV",
    "AXM": "AK", "AZA": "AZ", "AZU": "AD", "BAW": "BA", "BEL": "SN",
    "BOX": "3S", "BTK": "ID", "CAL": "CI", "CCA": "CA", "CEB": "5J",
    "CES": "MU", "CFE": "CJ", "CFG": "DE", "CHH": "HU", "CLX": "CV",
    "CMP": "CM", "CPA": "CX", "CRK": "HX", "CSA": "OK", "CSN": "CZ",
    "CTN": "OU", "CXA": "MF", "DAL": "DL", "DLH": "LH", "EIN": "EI",
    "ELY": "LY", "ETH": "ET", "ETD": "EY", "EVA": "BR", "EWG": "EW",
    "EZY": "U2", "FDB": "FZ", "FDX": "FX", "FIN": "AY", "FJI": "FJ",
    "GFA": "GF", "GIA": "GA", "GLO": "G3", "HAL": "HA", "HVN": "VN",
    "IBE": "IB", "ICE": "FI", "IGO": "6E", "ITY": "AZ", "JAL": "JL",
    "JBU": "B6", "JJP": "GK", "JNA": "LJ", "JST": "JQ", "KAC": "KU",
    "KAL": "KE", "KLM": "KL", "KQA": "KQ", "LNI": "JT", "LOT": "LO",
    "MAS": "MH", "MEA": "ME", "MSR": "MS", "NAX": "DY", "NKS": "NK",
    "NOZ": "DY", "NWK": "QF", "OMA": "WY", "PAL": "PR", "PGT": "PC",
    "PIA": "PK", "QFA": "QF", "QJE": "QF", "QLK": "QF", "QTR": "QR",
    "RAM": "AT", "ROT": "RO", "RXA": "ZL", "RYR": "FR", "SAA": "SA",
    "SAS": "SK", "SEJ": "SG", "SHT": "BA", "SIA": "SQ", "SVA": "SV",
    "SWA": "WN", "SWR": "LX", "TAM": "LA", "TAP": "TP", "TGW": "TR",
    "THA": "TG", "THY": "TK", "TOM": "BY", "TRA": "HV", "TSC": "TS",
    "UAE": "EK", "UAL": "UA", "UPS": "5X", "UTY": "QQ", "VIR": "VS",
    "VJC": "VJ", "VLG": "VY", "VOI": "Y4", "VOZ": "VA", "WJA": "WS",
    "WZZ": "W6", "XAX": "D7",
}

# ICAO type designator to a Wikipedia article that has a photograph of that type.
TYPE_ARTICLES = {
    "A306": "Airbus A300", "A310": "Airbus A310",
    "A318": "Airbus A320 family", "A319": "Airbus A320 family",
    "A320": "Airbus A320 family", "A321": "Airbus A320 family",
    "A20N": "Airbus A320neo family", "A21N": "Airbus A320neo family",
    "A332": "Airbus A330", "A333": "Airbus A330",
    "A338": "Airbus A330neo", "A339": "Airbus A330neo",
    "A342": "Airbus A340", "A343": "Airbus A340",
    "A345": "Airbus A340", "A346": "Airbus A340",
    "A359": "Airbus A350", "A35K": "Airbus A350",
    "A388": "Airbus A380", "A380": "Airbus A380",
    "B733": "Boeing 737 Next Generation", "B734": "Boeing 737 Next Generation",
    "B736": "Boeing 737 Next Generation", "B737": "Boeing 737 Next Generation",
    "B738": "Boeing 737 Next Generation", "B739": "Boeing 737 Next Generation",
    "B38M": "Boeing 737 MAX", "B39M": "Boeing 737 MAX", "B3XM": "Boeing 737 MAX",
    "B712": "Boeing 717",
    "B742": "Boeing 747", "B743": "Boeing 747", "B744": "Boeing 747", "B748": "Boeing 747-8",
    "B752": "Boeing 757", "B753": "Boeing 757",
    "B762": "Boeing 767", "B763": "Boeing 767", "B764": "Boeing 767",
    "B772": "Boeing 777", "B773": "Boeing 777", "B77L": "Boeing 777", "B77W": "Boeing 777",
    "B788": "Boeing 787 Dreamliner", "B789": "Boeing 787 Dreamliner", "B78X": "Boeing 787 Dreamliner",
    "BCS1": "Airbus A220", "BCS3": "Airbus A220",
    "E135": "Embraer ERJ family", "E145": "Embraer ERJ family",
    "E170": "Embraer E-Jet family", "E190": "Embraer E-Jet family",
    "E195": "Embraer E-Jet family", "E75L": "Embraer E-Jet family",
    "E290": "Embraer E-Jet E2 family", "E295": "Embraer E-Jet E2 family",
    "CRJ2": "Bombardier CRJ", "CRJ7": "Bombardier CRJ",
    "CRJ9": "Bombardier CRJ", "CRJX": "Bombardier CRJ",
    "DH8A": "De Havilland Canada Dash 8", "DH8C": "De Havilland Canada Dash 8",
    "DH8D": "De Havilland Canada Dash 8",
    "AT45": "ATR 42", "AT46": "ATR 42", "AT75": "ATR 72", "AT76": "ATR 72",
    "SF34": "Saab 340", "SB20": "Saab 2000",
    "C172": "Cessna 172", "C182": "Cessna 182", "C206": "Cessna 206",
    "C208": "Cessna 208 Caravan", "PC12": "Pilatus PC-12",
    "B350": "Beechcraft Super King Air", "BE20": "Beechcraft Super King Air",
    "R22": "Robinson R22", "R44": "Robinson R44", "R66": "Robinson R66",
    "B06": "Bell 206", "EC35": "Airbus Helicopters H135",
    "A139": "AgustaWestland AW139", "S92": "Sikorsky S-92",
    "MD11": "McDonnell Douglas MD-11", "DC10": "McDonnell Douglas DC-10",
}


_SUFFIXES = (
    " PTY. LTD.", " PTY LTD", " LIMITED", " LTD.", " LTD",
    " INCORPORATED", " INC.", " INC", " L.L.C.", " LLC", " GMBH",
)


def parse_meters(text) -> float:
    """'100', '100m' or '1.5km' -> metres. Used by the command line."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        value = float(text)
    else:
        raw = str(text).strip().lower().replace(" ", "")
        if raw.endswith("km"):
            value = float(raw[:-2]) * 1000.0
        elif raw.endswith("m"):
            value = float(raw[:-1])
        else:
            value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("range must be a positive number of metres")
    return value


def parse_seconds(text) -> float:
    """'60', '90s', '1m' or '1.5min' -> seconds."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        value = float(text)
    else:
        raw = str(text).strip().lower().replace(" ", "")
        if raw.endswith("min"):
            value = float(raw[:-3]) * 60.0
        elif raw.endswith("m"):
            value = float(raw[:-1]) * 60.0
        elif raw.endswith("s"):
            value = float(raw[:-1])
        else:
            value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError("time must be a positive duration")
    return value


def photo_user_agent(contact: str | None) -> str:
    """Planespotters rejects clients that do not say who to write back to."""
    who = (contact or "").strip() or "https://flightaware.com/adsb/piaware/"
    if "@" in who and "://" not in who and not who.startswith("mailto:"):
        who = "mailto:" + who
    return "piaware_sdl/1.0 (+{})".format(who)


def project_m(lat: float, lon: float, bearing_deg: float, distance_m: float) -> tuple[float, float]:
    """Point reached by travelling distance_m along a true bearing."""
    distance = distance_m / EARTH_RADIUS_M
    bearing = math.radians(bearing_deg)
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)
    phi2 = math.asin(
        math.sin(phi1) * math.cos(distance)
        + math.cos(phi1) * math.sin(distance) * math.cos(bearing)
    )
    lam2 = lam1 + math.atan2(
        math.sin(bearing) * math.sin(distance) * math.cos(phi1),
        math.cos(distance) - math.sin(phi1) * math.sin(phi2),
    )
    lon2 = (math.degrees(lam2) + 540.0) % 360.0 - 180.0
    return math.degrees(phi2), lon2


def _local_xy(lat: float, lon: float, site_lat: float, site_lon: float) -> tuple[float, float]:
    """Metres east and north of the receiver. Fine for a few kilometres."""
    x = math.radians(lon - site_lon) * math.cos(math.radians(site_lat)) * EARTH_RADIUS_M
    y = math.radians(lat - site_lat) * EARTH_RADIUS_M
    return x, y


def distance_to_segment_m(site: tuple[float, float],
                          start: tuple[float, float],
                          end: tuple[float, float]) -> float:
    """How close the straight track from start to end comes to the receiver."""
    ax, ay = _local_xy(start[0], start[1], site[0], site[1])
    bx, by = _local_xy(end[0], end[1], site[0], site[1])
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq < 1.0:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / length_sq))
    return math.hypot(ax + t * dx, ay + t * dy)


def _nice_word(word: str) -> str:
    if any(ch.isdigit() for ch in word):
        return word
    if word.isupper() and len(word) <= 3:
        return word
    if word.isupper():
        return word.title()
    return word


def nice_name(value: str | None) -> str | None:
    """Turn 'QANTAS AIRWAYS LIMITED' into 'Qantas Airways'."""
    if not value:
        return None
    text = " ".join(str(value).split()).upper()
    changed = True
    while changed and text:
        changed = False
        for suffix in _SUFFIXES:
            if text.endswith(suffix):
                text = text[: -len(suffix)].rstrip(" ,.")
                changed = True
    if not text:
        return None
    return " ".join(_nice_word(word) for word in text.split())


def format_registration(value: str | None) -> str | None:
    if not value:
        return None
    text = " ".join(str(value).split()).upper()
    if not text:
        return None
    compact = text.replace("-", "")
    if re.fullmatch(r"VH[A-Z]{3}", compact):
        return "VH-" + compact[2:]
    return text


def _looks_like_registration(callsign: str) -> bool:
    compact = callsign.replace("-", "")
    if re.fullmatch(r"VH[A-Z]{3}", compact):
        return True
    if re.fullmatch(r"N[0-9]{1,5}[A-Z]{0,2}", compact):
        return True
    if re.fullmatch(r"G[A-Z]{4}", compact):
        return True
    return False


def _airline_from_operator(operator: str | None) -> str | None:
    """Use the database operator only when it reads as an airline, not a lessor."""
    name = nice_name(operator)
    if not name:
        return None
    folded = name.lower()
    if any(word in folded for word in (" air", "air ", "airline", "airways", "aviation")):
        return name
    return None


def size_kg(contact: Contact) -> float:
    """Bigger number means a bigger aircraft. Unknown is zero."""
    code = (contact.type_code or "").upper()
    if code in TYPE_MTOW_KG:
        return float(TYPE_MTOW_KG[code])
    category = (contact.category or "").upper()
    if CATEGORY_KG.get(category, 0) > 0:
        return float(CATEGORY_KG[category])
    callsign = (contact.callsign or "").strip().upper()
    if callsign and callsign != (contact.icao or "").upper() and _CALLSIGN.match(callsign):
        return 80000.0
    return 0.0


# Plain words for the ADS-B emitter category. The letter codes are what
# dump1090 writes; the screen should say helicopter, not A7.
_CATEGORY_WORD = {
    "A1": "light plane",
    "A2": "small plane",
    "A3": "plane",
    "A4": "plane",
    "A5": "heavy plane",
    "A6": "plane",
    "A7": "helicopter",
    "B1": "glider",
    "B2": "balloon",
    "B3": "skydiver",
    "B4": "ultralight",
    "B6": "drone",
    "B7": "spacecraft",
    "C1": "vehicle",
    "C2": "vehicle",
    "C3": "vehicle",
    "C4": "vehicle",
}


def craft_word(category: str | None, type_code: str | None,
               description: str | None, kind: str) -> str:
    """drone, plane, helicopter, and the other names a pass-by should use."""
    text = "{} {}".format(description or "", type_code or "").lower()
    if any(word in text for word in ("drone", "uav", "unmanned")):
        word = "drone"
    elif "helicopter" in text or "gyrocopter" in text:
        word = "helicopter"
    elif "model" in text:
        word = "model"
    elif "glider" in text:
        word = "glider"
    elif "balloon" in text:
        word = "balloon"
    else:
        word = _CATEGORY_WORD.get((category or "").upper())
        if word is None:
            if kind == "rotor":
                word = "helicopter"
            elif kind == "jet":
                word = "plane"
            elif kind == "light":
                word = "light plane"
            else:
                word = "aircraft"
    return word[:1].upper() + word[1:]


def overhead_facts(card) -> list[str]:
    """Short lines for the overhead card when there is no photograph."""
    lines = [craft_word(card.category, card.type_code, card.type_name, card.kind)]
    if card.speed_kt:
        lines.append("{:.0f} kt".format(card.speed_kt))
    if card.track_deg is not None:
        lines.append("heading {:03.0f}".format(card.track_deg % 360.0))
    return lines


def silhouette_kind(contact: Contact, size: float, commercial: bool) -> str:
    category = (contact.category or "").upper()
    code = (contact.type_code or "").upper()
    if category == "A7" or code in ROTOR_TYPES:
        return "rotor"
    if category in {"A1", "B1", "B3", "B4"}:
        return "light"
    if category in {"A2", "A3", "A4", "A5", "A6"} or size >= 8000 or commercial:
        return "jet"
    return "light"


def airline_iata(contact: Contact) -> str | None:
    """IATA code for the airline logo, when the callsign is an airline flight."""
    callsign = (contact.callsign or "").strip().upper()
    if not callsign or callsign == (contact.icao or "").upper():
        return None
    match = _CALLSIGN.match(callsign)
    if match:
        return AIRLINE_IATA.get(match.group(1))
    return AIRLINE_IATA.get(callsign)


def type_article(type_code: str | None) -> str | None:
    if not type_code:
        return None
    return TYPE_ARTICLES.get(type_code.strip().upper())


def _kept_on_disk(key: str) -> bool:
    """Type photographs and airline logos are the images we store."""
    return key.startswith("type:") or key.startswith("logo:")


def _is_image(data: bytes) -> bool:
    if len(data) < 100 or len(data) > 2_000_000:
        return False
    return data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"


def type_cache_key(type_code: str | None, type_name: str | None) -> str | None:
    code = (type_code or "").strip().upper()
    if code:
        return "type:" + code
    name = (type_name or "").strip()
    if not name:
        return None
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()[:48]
    if not slug:
        return None
    return "type:name:" + slug


def describe(contact: Contact) -> tuple[str, str | None, str | None, str]:
    """Title, flight callsign or None, type line or None, silhouette kind.

    The flight number is only set when the callsign is an airline flight.
    """
    callsign = (contact.callsign or "").strip().upper()
    icao = (contact.icao or "").upper()
    has_callsign = bool(callsign) and callsign != icao

    airline = None
    flight = None
    if has_callsign:
        match = _CALLSIGN.match(callsign)
        if match:
            code = match.group(1)
            airline = AIRLINES.get(code) or _airline_from_operator(contact.operator) or code
            flight = callsign
        elif callsign in AIRLINES:
            airline = AIRLINES[callsign]

    registration = format_registration(contact.registration)
    if registration is None and has_callsign and flight is None and _looks_like_registration(callsign):
        registration = format_registration(callsign)

    type_line = nice_name(contact.description) or ((contact.type_code or "").upper() or None)

    if airline:
        title = airline
    elif registration:
        title = registration
    elif has_callsign:
        title = callsign
    else:
        title = icao or "Aircraft"

    parts = []
    if type_line:
        parts.append(type_line)
    if registration and registration != title:
        parts.append(registration)
    detail = "  /  ".join(parts) if parts else None
    kind = silhouette_kind(contact, size_kg(contact), airline is not None)
    return title, flight, detail, kind


@dataclass
class OverheadCard:
    """What the screen should show instead of the radar."""

    icao: str
    callsign: str
    registration: str | None
    title: str
    flight: str | None
    detail: str | None
    altitude_ft: float | None
    close_m: float
    size_kg: float
    kind: str
    shown_at: float
    iata: str | None = None
    type_code: str | None = None
    type_name: str | None = None
    category: str | None = None
    speed_kt: float | None = None
    track_deg: float | None = None


class OverheadTracker:
    """Decides when the picture is up, and which aircraft it is of."""

    def __init__(self, radius_m: float = 100.0, hold_s: float = 60.0,
                 min_time_s: float = 10.0):
        self.radius_m = radius_m
        self.hold_s = hold_s
        self.min_time_s = min_time_s
        self.pass_window_s = PASS_WINDOW_S
        self.card: OverheadCard | None = None
        self._prev: dict[str, tuple[float, float, float]] = {}
        self._cooldown: set[str] = set()

    def update(self, contacts: list[Contact],
               site: tuple[float, float] | None,
               now: float) -> OverheadCard | None:
        close: dict[str, float] = {}
        if site is not None:
            for contact in contacts:
                if self._eligible(contact):
                    close[contact.icao] = self._close_m(contact, site, now)
        self._release_cooldown(contacts, close)

        candidates = [
            contact for contact in contacts
            if close.get(contact.icao, 1e12) <= self.radius_m
            and contact.icao not in self._cooldown
        ]
        candidates.sort(key=lambda contact: (
            -size_kg(contact), close[contact.icao], contact.icao))

        if self.card is None:
            if candidates:
                self.card = self._card(candidates[0], close[candidates[0].icao], now, False)
            self._remember(contacts, now)
            return self.card

        live = next((contact for contact in contacts if contact.icao == self.card.icao), None)
        card_size = size_kg(live) if live is not None else self.card.size_kg
        # Overhead starts the picture. After the minimum, a larger aircraft
        # within INTEREST_RADIUS_M replaces it and gets a full hold of its own.
        interesting = [
            contact for contact in contacts
            if self._eligible(contact)
            and contact.icao not in self._cooldown
            and contact.range_m <= max(self.radius_m, INTEREST_RADIUS_M)
        ]
        interesting.sort(key=lambda contact: (
            -size_kg(contact), contact.range_m, contact.icao))
        best = interesting[0] if interesting else None
        dwell = now - self.card.shown_at
        if (best is not None and best.icao != self.card.icao
                and size_kg(best) > card_size and dwell >= self.min_time_s):
            self.card = self._card(best, close.get(best.icao, best.range_m), now, False)
            self._remember(contacts, now)
            return self.card

        if live is not None:
            self.card = self._card(live, close.get(live.icao, self.card.close_m), now, True)

        held = (now - self.card.shown_at) < self.hold_s
        if held or self._still_inside(contacts):
            self._remember(contacts, now)
            return self.card

        finished = self.card.icao
        self._cooldown.add(finished)
        others = [contact for contact in candidates if contact.icao != finished]
        if others:
            self.card = self._card(others[0], close[others[0].icao], now, False)
        else:
            self.card = None
        self._remember(contacts, now)
        return self.card

    def _eligible(self, contact: Contact) -> bool:
        return not contact.on_ground and contact.age_s <= OVERHEAD_MAX_AGE_S

    def _still_inside(self, contacts: list[Contact]) -> bool:
        if self.card is None:
            return False
        for contact in contacts:
            if (contact.icao == self.card.icao
                    and self._eligible(contact)
                    and contact.range_m <= self.radius_m):
                return True
        return False

    def _close_m(self, contact: Contact, site: tuple[float, float], now: float) -> float:
        """Closest the recent track comes to the receiver, in metres."""
        best = contact.range_m
        current = (contact.lat, contact.lon)
        previous = self._prev.get(contact.icao)
        if previous is not None:
            age = now - previous[2]
            if 0.0 < age <= self.pass_window_s:
                best = min(best, distance_to_segment_m(site, current, (previous[0], previous[1])))
        if contact.track_deg is not None and contact.speed_kt and contact.speed_kt > 1.0:
            back_m = contact.speed_kt * 0.514444 * self.pass_window_s
            if back_m >= 1.0:
                back = project_m(
                    contact.lat, contact.lon,
                    (contact.track_deg + 180.0) % 360.0,
                    back_m,
                )
                best = min(best, distance_to_segment_m(site, current, back))
        return best

    def _release_cooldown(self, contacts: list[Contact], close: dict[str, float]) -> None:
        """Allow the same aircraft to trigger again only after it has clearly left."""
        if not self._cooldown:
            return
        limit = max(self.radius_m * 4.0, 500.0)
        present = {contact.icao: contact for contact in contacts}
        release = []
        for icao in self._cooldown:
            contact = present.get(icao)
            if contact is None:
                release.append(icao)
                continue
            away = contact.range_m > limit and close.get(icao, contact.range_m) > self.radius_m
            if away:
                release.append(icao)
        for icao in release:
            self._cooldown.discard(icao)

    def _remember(self, contacts: list[Contact], now: float) -> None:
        seen = set()
        for contact in contacts:
            self._prev[contact.icao] = (contact.lat, contact.lon, now)
            seen.add(contact.icao)
        for icao, (_, _, seen_at) in list(self._prev.items()):
            if icao not in seen and now - seen_at > 120.0:
                del self._prev[icao]

    def _card(self, contact: Contact, close_m: float, now: float, continue_same: bool) -> OverheadCard:
        shown_at = now
        closest = close_m
        if continue_same and self.card is not None and self.card.icao == contact.icao:
            shown_at = self.card.shown_at
            closest = min(self.card.close_m, close_m)
        title, flight, detail, kind = describe(contact)
        return OverheadCard(
            icao=contact.icao,
            callsign=contact.callsign,
            registration=contact.registration,
            title=title,
            flight=flight,
            detail=detail,
            altitude_ft=contact.altitude_ft,
            close_m=closest,
            size_kg=size_kg(contact),
            kind=kind,
            shown_at=shown_at,
            iata=airline_iata(contact),
            type_code=(contact.type_code or "").upper() or None,
            type_name=nice_name(contact.description),
            category=(contact.category or "").upper() or None,
            speed_kt=contact.speed_kt,
            track_deg=contact.track_deg,
        )


def registration_queries(registration: str | None) -> list[str]:
    """Forms of a registration worth asking the photo API about."""
    if not registration:
        return []
    text = registration.strip().upper()
    if not text:
        return []
    queries = [text]
    compact = text.replace("-", "")
    if re.fullmatch(r"VH[A-Z]{3}", compact):
        hyphenated = "VH-" + compact[2:]
        if hyphenated not in queries:
            queries.append(hyphenated)
    return queries


@dataclass
class PhotoInfo:
    fetched_at: float
    image_url: str | None
    photographer: str | None
    link: str | None
    image_bytes: bytes | None = None


class PhotoLibrary:
    """Fetch a photograph for an overhead aircraft.

    A photograph of the type (a 737, an R44) and the airline logo are written
    under cache_dir and kept. The file name is the type code, for example
    B738.jpg, so the next aircraft of that type does not download it again.
    A picture of one particular airframe is loaded for the current display
    only: the photo site asks clients not to store those image files.
    """

    def __init__(self, contact: str | None = None, cache_dir: Path | None = None):
        self.user_agent = photo_user_agent(contact)
        self.cache_dir = cache_dir or (Path.home() / ".cache" / "piaware_sdl" / "photos")
        self._records: dict[str, PhotoInfo] = {}
        self._inflight: set[str] = set()
        self._retry_after: dict[str, float] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="photo-fetch", daemon=True)
        self._thread.start()

    def request(self, icao: str, registration: str | None) -> None:
        """Photograph of this exact airframe, from planespotters."""
        icao = (icao or "").strip().lower()
        if not _HEX.fullmatch(icao):
            return
        self._schedule("airframe:" + icao, ("airframe", "airframe:" + icao, icao, registration))

    def request_type(self, type_code: str | None, type_name: str | None) -> None:
        """Photograph of the aircraft type, for example a 737, when the airframe has none."""
        key = type_cache_key(type_code, type_name)
        if key is None:
            return
        self._request_kept(key, ("type", key, (type_code or "").upper(), type_name))

    def request_logo(self, iata: str | None) -> None:
        iata = (iata or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{2}", iata):
            return
        self._request_kept("logo:" + iata, ("logo", "logo:" + iata, iata, None))

    def _request_kept(self, key: str, task: tuple) -> None:
        """Use the image already stored for this type or logo. Download only if it is missing."""
        with self._lock:
            record = self._records.get(key)
            if record is not None and record.image_bytes:
                return
        if record is None:
            cached = self._read_image(key)
            if cached is not None:
                with self._lock:
                    self._records[key] = cached
                return
        self._schedule(key, task)

    def _schedule(self, key: str, task: tuple) -> None:
        now = time.monotonic()
        with self._lock:
            if key in self._inflight or now < self._retry_after.get(key, 0.0):
                return
            record = self._records.get(key)
            if record and record.image_bytes and _kept_on_disk(key):
                return
            if record and time.time() - record.fetched_at < PHOTO_CACHE_S:
                if record.image_url is None or record.image_bytes:
                    self._retry_after[key] = now + 3600.0
                    return
            self._inflight.add(key)
            self._retry_after[key] = now + PHOTO_RETRY_S
        self._queue.put(task)

    def current(self, icao: str) -> tuple[bytes | None, str | None]:
        """JPEG or PNG bytes, and the photographer to credit, if we have them."""
        with self._lock:
            record = self._records.get("airframe:" + (icao or "").strip().lower())
            if record is None or not record.image_bytes:
                return None, None
            return record.image_bytes, record.photographer

    def picture(self, icao: str, type_code: str | None, type_name: str | None = None) -> tuple[bytes | None, str | None, str, str]:
        """Best picture: the airframe itself, otherwise a photo of the type.

        Returns image bytes, photographer or None, 'airframe' or 'type' or '',
        and 'ready', 'loading', or 'none'. 'none' means every lookup that
        applies has finished without a photograph.
        """
        with self._lock:
            air_key = "airframe:" + (icao or "").strip().lower()
            type_key = type_cache_key(type_code, type_name)
            airframe = self._records.get(air_key)
            if airframe is not None and airframe.image_bytes:
                return airframe.image_bytes, airframe.photographer, "airframe", "ready"
            typed = self._records.get(type_key or "")
            if typed is not None and typed.image_bytes:
                return typed.image_bytes, None, "type", "ready"
            if self._photo_pending(air_key) or self._photo_pending(type_key):
                return None, None, "", "loading"
            return None, None, "", "none"

    def _photo_pending(self, key: str | None) -> bool:
        """True while a lookup is in flight or waiting to try again.

        The caller must already hold self._lock. A stored record with no
        image URL is a finished answer: that source has no photograph.
        """
        if not key:
            return False
        if key in self._inflight:
            return True
        record = self._records.get(key)
        if record is None:
            return key in self._retry_after
        if record.image_bytes:
            return False
        return bool(record.image_url)

    def logo(self, iata: str | None) -> bytes | None:
        if not iata:
            return None
        with self._lock:
            record = self._records.get("logo:" + iata.strip().upper())
            if record is None:
                return None
            return record.image_bytes

    def _run(self) -> None:
        while True:
            kind, key, arg1, arg2 = self._queue.get()
            try:
                self._fetch(kind, key, arg1, arg2)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._inflight.discard(key)

    def _fetch(self, kind: str, key: str, arg1, arg2) -> None:
        if kind in ("type", "logo"):
            self._fetch_kept(kind, key, arg1, arg2)
            return
        record = self._read_disk(key)
        if record is None or time.time() - record.fetched_at >= PHOTO_CACHE_S:
            record = self._query(arg1, arg2)
            if record is None:
                return
            self._write_disk(key, record)
        if record.image_url and not record.image_bytes:
            record.image_bytes = self._fetch_bytes(record.image_url)
            if not record.image_bytes:
                with self._lock:
                    self._records[key] = record
                    self._retry_after[key] = time.monotonic() + PHOTO_RETRY_S
                return
        with self._lock:
            self._records[key] = record
            self._retry_after[key] = time.monotonic() + 20 * 3600.0

    def _fetch_kept(self, kind: str, key: str, arg1, arg2) -> None:
        """Download a type photograph or logo once, then leave the file in place."""
        record = self._read_image(key)
        if record is None:
            if kind == "type":
                record = self._query_type(arg1, arg2)
            else:
                record = self._query_logo(arg1)
            if record is None:
                return
            if record.image_url and not record.image_bytes:
                record.image_bytes = self._fetch_bytes(record.image_url)
            if not record.image_bytes:
                with self._lock:
                    self._records[key] = record
                    self._retry_after[key] = time.monotonic() + PHOTO_CACHE_S
                return
            self._write_image(key, record.image_bytes)
        with self._lock:
            self._records[key] = record

    def _query(self, icao: str, registration: str | None) -> PhotoInfo | None:
        urls = ["https://api.planespotters.net/pub/photos/hex/{}".format(icao)]
        for registration_form in registration_queries(registration):
            urls.append(
                "https://api.planespotters.net/pub/photos/reg/{}".format(
                    urllib.parse.quote(registration_form, safe="-")
                )
            )
        saw_response = False
        for url in urls:
            payload = self._get_json(url)
            if payload is None:
                continue
            saw_response = True
            photos = payload.get("photos") or []
            if not photos:
                continue
            photo = photos[0] or {}
            large = (photo.get("thumbnail_large") or {}).get("src")
            small = (photo.get("thumbnail") or {}).get("src")
            image_url = large or small
            if not isinstance(image_url, str) or not image_url.startswith("https://"):
                continue
            photographer = photo.get("photographer")
            link = photo.get("link")
            return PhotoInfo(
                fetched_at=time.time(),
                image_url=image_url,
                photographer=photographer.strip() if isinstance(photographer, str) and photographer.strip() else None,
                link=link.strip() if isinstance(link, str) and link.strip() else None,
            )
        if not saw_response:
            return None
        return PhotoInfo(fetched_at=time.time(), image_url=None, photographer=None, link=None)

    def _query_type(self, type_code: str, type_name: str | None) -> PhotoInfo | None:
        titles = []
        article = type_article(type_code)
        if article:
            titles.append(article)
        if type_name and any(ch.isspace() for ch in type_name):
            found = self._wiki_search(type_name)
            if found and found not in titles:
                titles.append(found)
        if not titles:
            return PhotoInfo(fetched_at=time.time(), image_url=None, photographer=None, link=None)
        saw_response = False
        for title in titles:
            info = self._wiki_summary(title)
            if info is None:
                continue
            saw_response = True
            if info.image_url:
                return info
        if not saw_response:
            return None
        return PhotoInfo(fetched_at=time.time(), image_url=None, photographer=None, link=None)

    def _wiki_search(self, query: str) -> str | None:
        url = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": "1",
            "format": "json",
        })
        payload = self._get_json(url)
        if not payload:
            return None
        hits = ((payload.get("query") or {}).get("search") or [])
        if not hits:
            return None
        title = hits[0].get("title")
        if not isinstance(title, str) or "disambiguation" in title.lower():
            return None
        return title

    def _wiki_summary(self, title: str) -> PhotoInfo | None:
        url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(
            title.replace(" ", "_"), safe="")
        payload = self._get_json(url)
        if payload is None:
            return None
        if payload.get("type") == "disambiguation" or "title" not in payload:
            return PhotoInfo(fetched_at=time.time(), image_url=None, photographer=None, link=None)
        thumb = (payload.get("thumbnail") or {}).get("source")
        if not isinstance(thumb, str) or not thumb.startswith("https://"):
            return PhotoInfo(fetched_at=time.time(), image_url=None, photographer=None, link=None)
        return PhotoInfo(
            fetched_at=time.time(),
            image_url=thumb,
            photographer=None,
            link="https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"), safe=""),
        )

    def _query_logo(self, iata: str) -> PhotoInfo | None:
        url = "https://pics.avs.io/al_square/200/200/{}.png".format(iata)
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(request, timeout=8.0) as response:
                data = response.read(2_000_001)
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404):
                return PhotoInfo(fetched_at=time.time(), image_url=None, photographer=None, link=None)
            return None
        except Exception:
            return None
        if not _is_image(data):
            return PhotoInfo(fetched_at=time.time(), image_url=None, photographer=None, link=None)
        return PhotoInfo(
            fetched_at=time.time(),
            image_url=url,
            photographer=None,
            link=None,
            image_bytes=data,
        )

    def _get_json(self, url: str) -> dict | None:
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(request, timeout=8.0) as response:
                raw = response.read(200_000)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"photos": []}
            return None
        except Exception:
            return None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("error") and not payload.get("photos"):
            return None
        return payload

    def _fetch_bytes(self, url: str) -> bytes | None:
        if not url.startswith("https://"):
            return None
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(request, timeout=8.0) as response:
                data = response.read(2_000_001)
        except Exception:
            return None
        if _is_image(data):
            return data
        return None

    def _image_stem(self, key: str) -> str | None:
        """B738 for a type, logo-QF for an airline. Nothing else is stored as an image."""
        if key.startswith("type:"):
            name = key[len("type:"):].replace(":", "-")
        elif key.startswith("logo:"):
            name = "logo-" + key.split(":", 1)[1]
        else:
            return None
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
            return None
        return name

    def _read_image(self, key: str) -> PhotoInfo | None:
        stem = self._image_stem(key)
        if stem is None:
            return None
        for extension in (".jpg", ".png"):
            path = self.cache_dir / (stem + extension)
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if _is_image(data):
                return PhotoInfo(
                    fetched_at=time.time(),
                    image_url=None,
                    photographer=None,
                    link=None,
                    image_bytes=data,
                )
        return None

    def _write_image(self, key: str, data: bytes) -> None:
        stem = self._image_stem(key)
        if stem is None or not _is_image(data):
            return
        extension = ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".jpg"
        path = self.cache_dir / (stem + extension)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(extension + ".tmp")
            temporary.write_bytes(data)
            temporary.replace(path)
        except OSError:
            return

    def _path(self, key: str) -> Path | None:
        if key.startswith("airframe:"):
            name = key.split(":", 1)[1]
        else:
            name = key.replace(":", "-")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
            return None
        return self.cache_dir / "{}.json".format(name)

    def _read_disk(self, key: str) -> PhotoInfo | None:
        path = self._path(key)
        if path is None:
            return None
        try:
            payload = json.loads(path.read_text())
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        try:
            fetched_at = float(payload.get("fetched_at") or 0.0)
        except (TypeError, ValueError):
            return None
        if fetched_at <= 0:
            return None
        image_url = payload.get("image_url")
        if image_url is not None and (not isinstance(image_url, str) or not image_url.startswith("https://")):
            image_url = None
        photographer = payload.get("photographer")
        link = payload.get("link")
        return PhotoInfo(
            fetched_at=fetched_at,
            image_url=image_url,
            photographer=photographer if isinstance(photographer, str) and photographer else None,
            link=link if isinstance(link, str) and link else None,
        )

    def _write_disk(self, key: str, record: PhotoInfo) -> None:
        path = self._path(key)
        if path is None:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps({
                "fetched_at": record.fetched_at,
                "image_url": record.image_url,
                "photographer": record.photographer,
                "link": record.link,
            }))
            temporary.replace(path)
        except Exception:
            return


def airport_label(airport) -> str | None:
    """City and code, for example 'Sydney (SYD)'. Nothing if the record is empty."""
    if not isinstance(airport, dict):
        return None
    city = airport.get("municipality")
    name = airport.get("name")
    iata = airport.get("iata_code")
    icao = airport.get("icao_code")
    place = city.strip() if isinstance(city, str) and city.strip() else None
    if place is None and isinstance(name, str) and name.strip():
        place = name.strip()
    code = iata.strip().upper() if isinstance(iata, str) and iata.strip() else None
    if code is None and isinstance(icao, str) and icao.strip():
        code = icao.strip().upper()
    if place and code and place.upper() != code:
        return "{} ({})".format(place, code)
    return place or code


def route_line(origin, destination) -> str | None:
    """'Sydney (SYD) to Melbourne (MEL)', or None unless both ends are known."""
    start = airport_label(origin)
    end = airport_label(destination)
    if not start or not end:
        return None
    return "{} to {}".format(start, end)


def _route_key(callsign: str | None) -> str | None:
    text = (callsign or "").strip().upper()
    if not _CALLSIGN.match(text):
        return None
    return text


class RouteBook:
    """Origin and destination for an airline callsign.

    Looked up from adsbdb and remembered for a day. A callsign with no route
    is remembered too, so the screen does not ask again on every frame.
    """

    def __init__(self, cache_dir: Path, contact: str | None = None):
        self.cache_dir = cache_dir
        self.user_agent = photo_user_agent(contact)
        self._lock = threading.Lock()
        self._lines: dict[str, str | None] = {}
        self._known: set[str] = set()
        self._inflight: set[str] = set()
        self._retry_after: dict[str, float] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="route-fetch", daemon=True)
        self._thread.start()

    def request(self, callsign: str | None) -> None:
        key = _route_key(callsign)
        if key is None:
            return
        with self._lock:
            if key in self._known or key in self._inflight:
                return
            if time.monotonic() < self._retry_after.get(key, 0.0):
                return
        cached = self._read(key)
        if cached is not None:
            with self._lock:
                self._known.add(key)
                self._lines[key] = cached[0]
            return
        with self._lock:
            if key in self._inflight:
                return
            self._inflight.add(key)
            self._retry_after[key] = time.monotonic() + PHOTO_RETRY_S
        self._queue.put(key)

    def line(self, callsign: str | None) -> str | None:
        key = _route_key(callsign)
        if key is None:
            return None
        with self._lock:
            return self._lines.get(key)

    def _run(self) -> None:
        while True:
            key = self._queue.get()
            try:
                self._fetch(key)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._inflight.discard(key)

    def _fetch(self, key: str) -> None:
        cached = self._read(key)
        if cached is not None:
            line = cached[0]
        else:
            payload = self._get(key)
            if payload is None:
                return
            route = ((payload.get("response") or {}).get("flightroute") or {})
            line = route_line(route.get("origin"), route.get("destination"))
            self._write(key, line)
        with self._lock:
            self._known.add(key)
            self._lines[key] = line

    def _get(self, key: str) -> dict | None:
        url = "https://api.adsbdb.com/v0/callsign/" + urllib.parse.quote(key)
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(request, timeout=8.0) as response:
                raw = response.read(200_000)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"response": {}}
            return None
        except Exception:
            return None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        return payload

    def _path(self, key: str) -> Path:
        return self.cache_dir / "route-{}.json".format(key)

    def _read(self, key: str) -> tuple | None:
        """(line or None) when the file is fresh. None means it is not cached."""
        try:
            payload = json.loads(self._path(key).read_text())
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        try:
            fetched_at = float(payload.get("fetched_at") or 0.0)
        except (TypeError, ValueError):
            return None
        if fetched_at <= 0 or time.time() - fetched_at >= ROUTE_CACHE_S:
            return None
        line = payload.get("line")
        if line is None:
            return (None,)
        if isinstance(line, str) and line.strip():
            return (line.strip(),)
        return None

    def _write(self, key: str, line: str | None) -> None:
        path = self._path(key)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"fetched_at": time.time(), "line": line}))
            temporary.replace(path)
        except OSError:
            return


def _self_test() -> None:
    """Geometry and 'which aircraft, and for how long' checks. No display, no network."""
    from adsb_source import parse_contacts

    site = (-33.87, 151.21)
    checks = 0

    def expect(condition, message):
        nonlocal checks
        checks += 1
        if not condition:
            raise AssertionError(message)

    point = project_m(site[0], site[1], 0, 100)
    expect(abs(distance_to_segment_m(site, point, point) - 100) < 2, "100 m north")

    def placed(icao, north_m, east_m, **kwargs):
        lat = site[0] + math.degrees(north_m / EARTH_RADIUS_M)
        lon = site[1] + math.degrees(east_m / (EARTH_RADIUS_M * math.cos(math.radians(site[0]))))
        distance = math.hypot(north_m, east_m)
        kwargs.setdefault("range_nm", distance / 1852.0)
        kwargs.setdefault("bearing_deg", math.degrees(math.atan2(east_m, north_m)) % 360.0)
        kwargs.setdefault("callsign", icao.upper())
        kwargs.setdefault("altitude_ft", 3000.0)
        kwargs.setdefault("on_ground", False)
        kwargs.setdefault("track_deg", None)
        kwargs.setdefault("speed_kt", None)
        kwargs.setdefault("age_s", 0.2)
        return Contact(icao=icao, lat=lat, lon=lon, **kwargs)

    passed = project_m(site[0], site[1], 180, 400)
    overhead = Contact(
        icao="aaaaaa", callsign="QFA1",
        range_nm=400 / 1852.0, bearing_deg=180,
        altitude_ft=8000, on_ground=False,
        track_deg=180, speed_kt=160, age_s=0.2,
        lat=passed[0], lon=passed[1], category="A3", type_code="B738",
    )
    tracker = OverheadTracker(radius_m=100, hold_s=60)
    card = tracker.update([overhead], site, 0.0)
    expect(card is not None and card.flight == "QFA1", "track lookback catches a fast pass")
    expect(card.title == "Qantas", "airline from the callsign")

    abeam_point = project_m(site[0], site[1], 90, 400)
    abeam = Contact(
        icao="bbbbbb", callsign="VHABC",
        range_nm=400 / 1852.0, bearing_deg=90,
        altitude_ft=1500, on_ground=False,
        track_deg=180, speed_kt=160, age_s=0.2,
        lat=abeam_point[0], lon=abeam_point[1],
    )
    quiet = OverheadTracker(radius_m=100, hold_s=60)
    expect(quiet.update([abeam], site, 0.0) is None, "abeam traffic is not overhead")

    light = placed("111111", 30, 0, category="A1", callsign="VHXYZ")
    heavy = placed("222222", 0, 80, category="A5", callsign="UAE2", type_code="A388")
    medium = placed("333333", 40, 40, category="A3", callsign="QFA9", type_code="B738")
    both = OverheadTracker(radius_m=100, hold_s=60)
    shown = both.update([light, heavy, medium], site, 0.0)
    expect(shown is not None and shown.icao == "222222", "largest aircraft wins")

    ground = placed("444444", 10, 0, on_ground=True, category="A5", type_code="A388")
    expect(OverheadTracker(100, 60).update([ground], site, 0.0) is None, "on the ground does not count")

    hold = OverheadTracker(radius_m=100, hold_s=60)
    near = placed("555555", 40, 0, category="A3", callsign="JST400", type_code="A320")
    expect(hold.update([near], site, 0.0) is not None, "inside the radius")
    far = placed("555555", 8000, 0, category="A3", callsign="JST400", type_code="A320",
                 track_deg=0, speed_kt=0)
    expect(hold.update([far], site, 1.0) is not None, "picture stays after the aircraft leaves")
    expect(hold.update([far], site, 61.0) is None, "radar returns once the hold is over and it has gone")

    staying = OverheadTracker(radius_m=100, hold_s=60)
    expect(staying.update([near], site, 0.0) is not None, "hover start")
    still = staying.update([near], site, 90.0)
    expect(still is not None and still.shown_at == 0.0, "stays up while it is still overhead")

    switch = OverheadTracker(radius_m=100, hold_s=60, min_time_s=10)
    first = switch.update([light], site, 0.0)
    expect(first is not None and first.icao == "111111", "light aircraft first")
    second = switch.update([light, heavy], site, 5.0)
    expect(second is not None and second.icao == "111111" and second.shown_at == 0.0,
           "a larger aircraft waits out the minimum")
    third = switch.update([light, heavy], site, 10.0)
    expect(third is not None and third.icao == "222222" and third.shown_at == 10.0,
           "a larger aircraft takes over after the minimum and starts a new hold")
    fourth = switch.update([light, heavy], site, 15.0)
    expect(fourth is not None and fourth.icao == "222222", "a smaller one does not take over")
    heavy_left = placed("222222", 8000, 0, category="A5", callsign="UAE2", type_code="A388",
                        track_deg=0, speed_kt=0)
    expect(switch.update([heavy_left], site, 69.0) is not None, "the replacement keeps the full hold")
    expect(switch.update([heavy_left], site, 71.0) is None, "the radar returns after that hold")

    nearby = OverheadTracker(radius_m=100, hold_s=60, min_time_s=10)
    local = placed("111111", 30, 0, category="A3", callsign="QFA9", type_code="B738")
    distant = placed("222222", 4000, 0, category="A5", callsign="UAE2", type_code="A388")
    expect(nearby.update([local], site, 0.0).icao == "111111", "the overhead 737 is shown")
    expect(nearby.update([local, distant], site, 9.0).icao == "111111", "the A380 waits for the minimum")
    taken = nearby.update([local, distant], site, 10.0)
    expect(taken is not None and taken.icao == "222222" and taken.shown_at == 10.0,
           "an A380 within 10 km replaces the 737")
    expect(nearby.update([local, distant], site, 25.0).icao == "222222",
           "the 737 does not take the picture back")

    brief = OverheadTracker(radius_m=100, hold_s=1.0)
    expect(brief.update([near], site, 0.0) is not None, "short hold starts")
    leaving = placed("555555", 250, 0, category="A3", callsign="JST400",
                     track_deg=0, speed_kt=80, type_code="A320")
    expect(brief.update([leaving], site, 2.0) is None, "ends after the hold once it has left")
    expect(brief.update([leaving], site, 2.5) is None, "does not immediately show the same pass again")

    payload = {"aircraft": [{
        "hex": "abc123",
        "flight": "QFA401",
        "lat": site[0],
        "lon": site[1] + 0.0001,
        "alt_baro": 12500,
        "gs": 220,
        "track": 90,
        "category": "A3",
        "t": "B738",
        "r": "VHVXA",
        "desc": "BOEING 737-800",
        "ownOp": "QANTAS AIRWAYS LIMITED",
        "seen_pos": 0.4,
    }]}
    parsed = parse_contacts(payload, site[0], site[1])
    expect(len(parsed) == 1 and parsed[0].type_code == "B738", "type code parsed")
    expect(parsed[0].registration == "VHVXA", "registration parsed")
    title, flight, detail, kind = describe(parsed[0])
    expect(title == "Qantas" and flight == "QFA401", "Qantas flight number")
    expect(airline_iata(parsed[0]) == "QF", "Qantas logo code")
    expect(type_article("B738") == "Boeing 737 Next Generation", "737 photograph article")
    expect(detail is not None and "737-800" in detail and "VH-VXA" in detail, "type and registration line")
    expect(kind == "jet", "airliner silhouette")
    expect(craft_word("B6", None, None, "light") == "Drone", "a UAV is a drone")
    expect(craft_word("A7", None, None, "rotor") == "Helicopter", "a rotorcraft is a helicopter")
    expect(craft_word(None, None, "radio model", "light") == "Model", "a model stays a model")
    drone = placed("dddddd", 0, 0, category="B6", speed_kt=40, track_deg=15)
    drone_card = OverheadTracker(100, 60)._card(drone, 12, 0.0, False)
    expect(overhead_facts(drone_card)[0] == "Drone", "overhead card names a drone")
    expect("40 kt" in overhead_facts(drone_card), "overhead card keeps the speed")
    expect(nice_name("KLM") == "KLM", "short airline names stay uppercase")
    expect(parse_meters("100m") == 100 and parse_meters("1.5km") == 1500, "range parsing")
    expect(parse_seconds("1m") == 60 and parse_seconds("90s") == 90, "duration parsing")
    expect(size_kg(heavy) > size_kg(medium) > size_kg(light), "A380 beats a 737 beats a light aircraft")
    sydney = {"municipality": "Sydney", "iata_code": "SYD"}
    melbourne = {"municipality": "Melbourne", "iata_code": "MEL"}
    expect(route_line(sydney, melbourne) == "Sydney (SYD) to Melbourne (MEL)", "route line")
    expect(route_line(sydney, None) is None, "a route needs both ends")
    expect(route_line(None, None) is None, "no route is omitted")
    import tempfile
    cache_parent = Path(tempfile.mkdtemp())
    (cache_parent / "route-QFA401.json").write_text(json.dumps({
        "fetched_at": time.time(),
        "line": "Sydney (SYD) to Melbourne (MEL)",
    }))
    book = RouteBook(cache_dir=cache_parent)
    book.request("QFA401")
    expect(book.line("QFA401") == "Sydney (SYD) to Melbourne (MEL)", "a stored route is reused")
    book.request("VHXYZ")
    expect(book.line("VHXYZ") is None, "a registration is not a route lookup")

    cache = Path(tempfile.mkdtemp())
    jpeg = b"\xff\xd8\xff" + b"\x00" * 120
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 120
    (cache / "B738.jpg").write_bytes(jpeg)
    (cache / "logo-QF.png").write_bytes(png)
    library = PhotoLibrary(cache_dir=cache)
    library.request_type("B738", "Boeing 737-800")
    cached_bytes, _, cached_kind, cached_state = library.picture("abc123", "B738", "Boeing 737-800")
    expect(cached_bytes == jpeg and cached_kind == "type" and cached_state == "ready",
           "a stored 737 photograph is reused")
    library._records["airframe:ffffff"] = PhotoInfo(time.time(), None, None, None)
    library._records["type:NOPE"] = PhotoInfo(time.time(), None, None, None)
    missing, _, _, missing_state = library.picture("ffffff", "NOPE", None)
    expect(missing is None and missing_state == "none", "a finished lookup with no photograph")
    library._inflight.add("airframe:eeeeee")
    _, _, _, loading_state = library.picture("eeeeee", None, None)
    expect(loading_state == "loading", "a photograph still being fetched")
    library._inflight.discard("airframe:eeeeee")
    library.request_logo("QF")
    expect(library.logo("QF") == png, "a stored airline logo is reused")
    library._write_image("type:A388", jpeg)
    expect((cache / "A388.jpg").read_bytes() == jpeg, "the type code is the file name")
    expect(not any(cache.glob("*.tmp")), "reading the cache does not download")

    print("overhead self-test ok ({} checks)".format(checks))


if __name__ == "__main__":
    _self_test()
