# Roborock, with the map refresh fix

## TL;DR

- **Stops a cleaning Roborock from slowing Home Assistant down.** While a vacuum cleans, the built-in integration reprocesses its map twice every 30 seconds, briefly freezing Home Assistant each time, even if no dashboard shows the map.
- **This version only refreshes the map when something actually shows it**, and processes it once.
- **Adds one action** that lists the map's rooms and the dock position, which [Sextant](https://github.com/davidcoulson/sextant) uses to line the vacuum's map up with your floor plan.
- **Drop-in and reversible:** it keeps your existing Roborock setup, devices and entities. Remove it in HACS and the built-in integration takes over again.

Home Assistant's built-in `roborock` integration at **2026.12.3**, with one
change. Installed as a custom component it takes the place of the built-in
one and keeps the same config entry, devices and entities.

## What it fixes

While a vacuum is cleaning, the built-in integration fetches and parses its
map every 30 seconds, twice over (`discover_home()` re-parses every cached
map on each call, then `home.refresh()` parses the current one). Each parse
blocks Home Assistant's event loop for a few hundred milliseconds, whether
or not anything shows the map. Measured on one install: two stalls of about
0.33 s every 31 s for as long as a vacuum was cleaning (or stuck mid-clean).

Here:

- `discover_home()` is no longer called on every map update; `refresh()`
  already runs discovery until it has completed.
- The timed refresh only runs while an enabled entity shows live map
  content: a map image, or the *Current room* sensor. Disable those and a
  cleaning vacuum costs nothing. A change of vacuum state still refreshes
  once, so room names stay current.

And one addition: a **`roborock.get_vacuum_map_rooms`** action (response
only) that returns the current map's rooms - name, segment id and bounds -
with the dock (`charger`) and the robot's position, all in the map's own
millimetre frame, the one `get_vacuum_current_position` uses. It is what
[Sextant](https://github.com/davidcoulson/sextant) lines a vacuum's map up
with its floor plan from. It parses the map once per call, like
`get_vacuum_current_position`.

The fix touches three files from core: `coordinator.py`, `image.py`,
`sensor.py`; the action adds to `vacuum.py`, `services.py`,
`services.yaml`, `strings.json` and the English translation.
`override.patch` is the exact difference from Home Assistant's files, and
`core-tests.patch` adds the two tests for the fix to Home Assistant's own
`tests/components/roborock/test_image.py`. With both applied to 2026.12.3,
Home Assistant's Roborock test suite passes (328 tests). The run needs a
`"version"` added to core's `manifest.json`, which this component reads and
core's copy does not have.

## Install

HACS → ⋮ → Custom repositories → add this repository as an **Integration**,
download **Roborock (map refresh fix)**, restart Home Assistant. Then
disable the map image entities and the *Current room* sensors you do not
use.

To go back, remove it in HACS and restart: the built-in integration takes
over again.

## Upgrading Home Assistant

Each release is built on one Home Assistant version and pins the same
`python-roborock` as that version (2026.12: 7.26.1; the 2026.10 releases: 7.12.0; the 2026.9.3.x releases:
7.4.2). Running a release on a different Home Assistant makes it install the
other library version and run that version's code. After a Home Assistant
upgrade, update this component to the matching release, or remove it if the
fix has landed upstream.

To rebuild it for a new version: copy the new
`homeassistant/components/roborock` over `custom_components/roborock`, apply
`override.patch`, copy `translations/` from the running container, add the
`get_vacuum_map_rooms` strings to `translations/en.json`, and set `"version"`
in `manifest.json`.

## Licence

Home Assistant is licensed under Apache 2.0 (see `LICENSE.md`); this is a
modified copy of its `roborock` component. Not affiliated with or endorsed by
the Home Assistant project.
