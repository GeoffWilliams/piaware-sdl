# piaware-sdl

A radar scope for aircraft received by [PiAware](https://www.flightaware.com/adsb/piaware/). It reads `aircraft.json` from dump1090-fa and draws a plan-position indicator on the Pi's HDMI panel: range rings, a sweep, a coarse coastline, town names, and a callsign for each aircraft. Below 10,000 ft the return is green, up to 25,000 ft it is amber, above that it is blue, and an aircraft on the ground is grey.

When an aircraft passes within `overhead_range` the scope is replaced by a card with a photograph of that aircraft, the airline, the flight number, and the route when it is known.

The pictures below were drawn by the program from sample contacts around Sydney, not from a live receiver. The photograph is a public-domain NASA image of their Boeing 737-100, N515NA, so this page can show the frame. On a receiver the program fetches a picture of the aircraft that is actually overhead.

![Radar scope with sample contacts over the Sydney coast](doc/radar.png)

The scope at 40 nautical miles.

![Overhead card for an aircraft passing the receiver](doc/overhead.png)

The overhead card. Photograph: NASA.

Tap the left or right half of the screen to zoom, or use the arrow keys. `l` toggles the callsign labels. `esc` or `q` quits.

## Installation

### PiAware

Install [PiAware onto Raspberry Pi OS](https://www.flightaware.com/adsb/piaware/install), rather than flashing the FlightAware SD card image, so the rest of the system stays available.

### From this repository

```
sudo apt install python3-pygame python3-yaml
cp piaware-sdl.yaml.example piaware-sdl.yaml
python3 src/adsb_source.py
python3 src/piaware-sdl.py piaware-sdl.yaml
```

`adsb_source.py` only reads the aircraft feed, so you can check that half over SSH before anything is drawn. Create the settings file first, as described in [Configuration](#configuration).

### From the .deb

Download the most recent `.deb` from the [releases page](https://github.com/GeoffWilliams/piaware_sdl/releases). Use the `arm64` package on a Pi 3, 4, 5, or Zero 2, and `armhf` for 32-bit Raspberry Pi OS. The package name is `piaware-sdl`, because a Debian package name cannot contain `_`. It installs the program under `/opt/piaware-sdl`, reads `/etc/piaware-sdl/piaware-sdl.yaml`, keeps photographs in `/var/lib/piaware-sdl/photos`, and runs the `piaware-sdl` service.

```
sudo apt install ./piaware-sdl_1.0.0_arm64.deb
systemctl status piaware-sdl
```

Use the filename you downloaded. The `1.0.0` above is only an example.

SDL draws through KMS/DRM, which has to own a virtual terminal. The service takes `/dev/tty1`, the console on the HDMI connector. `getty@tty1` is the login prompt that normally sits on that terminal. If both are running, the scope can start when you launch it over SSH and then fail silently at boot. Installing the package disables `getty@tty1` so the radar can take the console. SSH is not on tty1, so logging in remotely still works. Removing the package enables `getty@tty1` again and gives the local console back.

If you are running the program yourself on the HDMI console, instead of from the package, free that terminal first:

```
sudo systemctl disable --now getty@tty1
```

## Configuration

The program takes the path of one YAML file and nothing else. Create that file before the first run.

From a checkout, copy the commented example and edit it:

```
cp piaware-sdl.yaml.example piaware-sdl.yaml
python3 src/piaware-sdl.py piaware-sdl.yaml
```

The `.deb` already installs a starting file at `/etc/piaware-sdl/piaware-sdl.yaml`. Edit that file. A later package upgrade keeps your changes. Restart after editing:

```
sudo systemctl restart piaware-sdl
```

The setting that usually needs a value is `site`, the receiver's latitude and longitude. Quote it:

```yaml
site: "-33.86,151.21"
```

Leave `site` empty to read the position from `receiver.json` beside `aircraft.json`. Without a position the scope has no coastline and cannot tell that an aircraft is overhead.

`source` is the path or URL of `aircraft.json`. `range` is the starting range in nautical miles: 10, 20, 40, 80, 150, or 250. Set `windowed: true` to open a window instead of taking the HDMI panel. Type photographs and airline logos are stored under `cache_dir` and reused. The example file lists every setting.

## Overhead

The picture of the actual airframe is used when one exists. Otherwise a photograph of the type is shown, a 737 or an R44 and so on. The card stays up for `overhead_time`, and longer if the aircraft is still inside `overhead_range`, then the radar returns. After `overhead_min_time` (default 10 seconds) a larger aircraft within 10 km, an A380 ahead of a 737, replaces it and is shown for a full `overhead_time`.

Type photographs and airline logos are kept indefinitely. The file name is the aircraft type, such as `B738.jpg`. Flight routes are remembered in the same directory for a day.

## Building the .deb

pygame has to be the system `python3-pygame`, because it is a thin wrapper around SDL. PyYAML has to be the system `python3-yaml` for the same reason: the `.deb` does not vendor either library. The package still creates a virtualenv with `--system-site-packages` so the service has a stable interpreter and `import pygame` and `import yaml` resolve to those system packages.

On the Pi itself, SDL needs the KMS/DRM libraries as well as pygame:

```
sudo apt install python3-pygame libegl-dev libgles2-mesa-dev libgl1-mesa-dri
```

The package is built inside a Raspberry Pi OS (trixie) container, so the virtualenv is created with the Pi's Python. This needs podman. On an x86 machine, register qemu once:

```
podman run --rm --privileged docker.io/multiarch/qemu-user-static --reset -p yes
./build.sh                 # arm64 (Pi 3, 4, 5, Zero 2)
ARCH=armhf ./build.sh      # 32-bit
```

The `.deb` lands in `dist/`. `src/version.py` and the top entry in `debian/changelog` have to be the same version.

## License

The program is released under the GNU General Public License, version 3 or any later version. See `LICENSE`.

`src/land.dat` and `src/places.dat` are Natural Earth data and remain in the public domain. The photograph in the overhead picture above is a NASA image and is in the public domain.
