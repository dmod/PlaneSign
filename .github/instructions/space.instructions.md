---
description: "Use when changing Space mode: space.py, space_scene.py, space_bodies.py or icons/space/. Covers the orrery's model, the tour and its camera, card text limits, rendering speed on the Pi and keeping space black on the LEDs."
applyTo: "planesign/space*.py, icons/space/**"
---
# Space Mode

Space mode flies a camera around a brass orrery floating in space: an overview that cranks the planets a year ahead and back, then a close-up of the Sun and each planet with fact cards. `space.py` runs the tour and draws the text, `space_scene.py` renders the scene, and `space_bodies.py` holds the bodies, their textures and facts.

## The Model
- It is an orrery, not a scale model. Each planet sits in its true heliocentric direction from DE421, but track radii come from `track_radius` and bodies are drawn far larger than life. Keep directions real: phases, sunlit hemispheres, ring tilts, the Moon's direction and the home ping all follow from them.
- Earth turns with its real orientation, so day and night at the sign's location are true; the other planets spin at stylized rates. Moons orbit at stylized distances and speeds that keep each planet's real period ratios.
- Everything in the crank is a real position; do not add fictional bodies to it.

## Tour And Camera
- `Tour.at(seconds)` is a pure function of the tour clock, so `render_moment` can draw any moment offline. A web UI request (`/space/tour/<stop>`) starts a new `Tour` whose first flight leaves from the current camera.
- Close-ups come from `best_view`, which scores camera headings (lit limb toward the panel's edge, Saturn's rings open, Earth looking down on home, no other body or the Sun's glow in frame). Add a constraint there rather than hand-placing a camera: the right view changes with the date.
- Flights arc out to a lookout between the two framings. A lookout placed from the targets alone flew the camera through the Sun on the overview-to-Sun leg, where both targets sit at the origin.

## Text
- A card line holds at most 16 characters of 5x7 beside the planet. Check the longest live values (light-minutes, constellation names, rise and set times in 12- and 24-hour form), not typical ones.
- Live cards are computed once per visit, as the camera sets off, because their almanac searches are too slow to run every frame on the Pi.

## Rendering
- The Pi has to hold about 20 fps, roughly six times slower than a desktop. Work on whole arrays: tracks and arms are each one batched projection, and per-frame Python loops cover only the bodies. Time any new draw call over a full tour offline.
- Point-sampling thin features (rings, bands, tracks) sparkles as the camera moves. Large disks get exact coverage at the limb, small ones are supersampled or splatted as shaded disks, and rings are averaged over each pixel's footprint.
- Space must stay black on the panel: glows stop at `GLOW_FLOOR` and the frame switches off values under `BLACK_FLOOR`. A faint tint over a large area reads as haze on the LEDs even though the browser preview looks clean; count dim pixels in `/frame.txt` after changing a glow.
- `icons/space/earth.png` is land coverage at one degree, rasterized from `datafiles/countries.geojson` with `datafiles/water.geojson` cut out. City lights come from airport density in `datafiles/airports.csv`. Without either file Earth still draws, with no continents or no lights.
