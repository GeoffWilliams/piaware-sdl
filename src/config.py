#!/usr/bin/env python3
# Copyright (C) 2026 Geoff Williams <geoff@declarativesystems.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See the LICENSE file.

"""Load the radar settings from a YAML file.

Every former command-line switch lives here. The program is started with the
path to that file and nothing else.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from adsb_source import DEFAULT_AIRCRAFT_JSON
from overhead import parse_meters, parse_seconds

try:
    import yaml
except ImportError:  # pragma: no cover - the Pi package is python3-yaml
    yaml = None

RANGE_SCALES = (10, 20, 40, 80, 150, 250)

# Defaults match the old command-line defaults, so a short file still runs.
DEFAULTS = {
    "source": DEFAULT_AIRCRAFT_JSON,
    "site": None,
    "range": 80,
    "fps": 30,
    "windowed": False,
    "size": 720,
    "connector": None,
    "no_labels": False,
    "overhead_range": "100m",
    "overhead_time": "1m",
    "overhead_min_time": "10s",
    "no_overhead": False,
    "photo_contact": "https://flightaware.com/adsb/piaware/",
    "cache_dir": None,
}


class ConfigError(Exception):
    """The config file is missing, unreadable, or not the shape we expect."""


@dataclass
class Config:
    source: str
    site: str | None
    range: int
    fps: int
    windowed: bool
    size: int
    connector: int | None
    no_labels: bool
    overhead_range: float
    overhead_time: float
    overhead_min_time: float
    no_overhead: bool
    photo_contact: str
    cache_dir: Path


def load_config(path: str | Path) -> Config:
    """Read a YAML settings file. Unknown keys are an error."""
    if yaml is None:
        raise ConfigError("python3-yaml is not installed (sudo apt install python3-yaml)")

    file = Path(path)
    try:
        text = file.read_text()
    except OSError as exc:
        raise ConfigError("could not read {}: {}".format(file, exc)) from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError("could not parse {}: {}".format(file, exc)) from exc

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("{} must be a YAML mapping of settings".format(file))

    unknown = sorted(set(data) - set(DEFAULTS))
    if unknown:
        raise ConfigError("{}: unknown settings: {}".format(file, ", ".join(unknown)))

    values = dict(DEFAULTS)
    values.update(data)
    try:
        return Config(
            source=_text(values["source"], "source"),
            site=_optional_text(values["site"], "site"),
            range=_choice(values["range"], "range", RANGE_SCALES),
            fps=_positive_int(values["fps"], "fps"),
            windowed=_bool(values["windowed"], "windowed"),
            size=_positive_int(values["size"], "size"),
            connector=_optional_int(values["connector"], "connector"),
            no_labels=_bool(values["no_labels"], "no_labels"),
            overhead_range=parse_meters(values["overhead_range"]),
            overhead_time=parse_seconds(values["overhead_time"]),
            overhead_min_time=parse_seconds(values["overhead_min_time"]),
            no_overhead=_bool(values["no_overhead"], "no_overhead"),
            photo_contact=_text(values["photo_contact"], "photo_contact"),
            cache_dir=_cache_dir(values["cache_dir"], file),
        )
    except ValueError as exc:
        raise ConfigError("{}: {}".format(file, exc)) from exc


def _cache_dir(value, config_file: Path) -> Path:
    """Where type photographs and airline logos are kept.

    Omitted means ~/.cache/piaware_sdl/photos. A relative path is taken from
    the directory that holds the config file.
    """
    if value is None:
        return Path.home() / ".cache" / "piaware_sdl" / "photos"
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cache_dir must be a path")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        path = config_file.resolve().parent / path
    return path


def _text(value, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("{} must be a string".format(key))
    return value.strip()


def _optional_text(value, key: str) -> str | None:
    if value is None:
        return None
    return _text(value, key)


def _bool(value, key: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError("{} must be true or false".format(key))


def _positive_int(value, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("{} must be a positive integer".format(key))
    return value


def _optional_int(value, key: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("{} must be an integer or empty".format(key))
    return value


def _choice(value, key: str, allowed) -> int:
    number = _positive_int(value, key)
    if number not in allowed:
        raise ValueError("{} must be one of {}".format(
            key, ", ".join(str(item) for item in allowed)))
    return number
