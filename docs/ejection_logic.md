# Ejection logic (V2)

> PlateLoop - how the toolhead pushes printed parts off the plate,
> one by one, without any extra hardware.
>
> This document is the design reference for `app/gcode.py`
> (`build_ejection_snippet` / `ejection_keyframes`). The animation frames
> are validated against the generated gcode in the test suite.

---

## 1. Purpose

The ejection logic describes what happens between two print copies:

**print ends -> parts pushed off the plate individually -> plate empty ->
next print starts.**

It is designed for Bambu Lab **bedslinger** mechanics (A1): the **bed**
moves in Y, the **toolhead** (with the pusher edge mounted on it) parks in
place. CoreXY models (X1/P1/H2) move the toolhead instead - the same
commands produce the same physical result, which is why they are supported
with a "needs test print" caveat in the app.

---

## 2. Kinematics (A1)

Derived from a real, natively sliced A1 `.gcode.3mf` file.

| Command | Meaning |
|---|---|
| `Y = rear_limit` (~262) | Bed fully FORWARD - toolhead is BEHIND the plate (park position) |
| `Y = front_lip` (~0) | Bed fully BACK - toolhead is in FRONT of the plate (push end) |
| Y decreasing | Toolhead pushes the object FORWARD over the plate's front edge |

**Rule:** the pusher always starts behind the plate (`Y = rear_limit`),
where nothing stands. The push = Y monotonically decreasing to
`front_lip`.

**Other vendors (schema v5).** Only some profiles carry a park position
beyond the printable area (Elegoo Centauri/Carbon and Anycubic Kobra S1 do).
For every other non-Bambu model the database stores
`rear_command_limit_source = no_park` and `rear_limit = printable.y`: the
pusher starts at the rear bed edge, so the rear-most object must keep the
toolhead footprint (~35 mm) clear of that edge. All non-Bambu models are
marked *needs a test print* until this is confirmed on hardware.

---

## 3. Parameters

### 3.1 UI parameters (set by the user)

| Parameter | Code name | Description | Default |
|---|---|---|---|
| Lift height | `t_lift` | Extra height above the tallest bounding box on the plate | 5 mm |
| Push height | `push_z` | Gap between pusher and print plate while descending | 0.4 mm |
| Target temperature | `cool_temp_bed` | Bed temperature to cool down to (temperature mode); bed target in fixed-time mode | 30 °C |
| Cooldown time | `cool_time_s` | `0` = wait for `cool_temp_bed` (`M190`); `> 0` = fixed cooldown in seconds (chained `G4`, max 90 s per line), never stalls | 2700 s = 45 min (API/UI); 0 in the library functions |
| Safety wait | `safety_wait_s` | Wait time after reaching the target temperature | 60 s |

### 3.2 Printer parameters (from `printers.json`, see
[PRINTER_DB_SOURCES.md](PRINTER_DB_SOURCES.md))

| Parameter | Description | A1 value |
|---|---|---|
| `rear_command_limit` | Y position: bed fully extended (pusher behind the plate) | 262.5 mm |
| `front_lip_y` | Y position: plate front edge (push end) | 0 mm |
| `printable.x` | Printable width | 256 mm |
| `printable.y` | Printable depth | 256 mm |

If no park zone exists (`rear_command_limit_source = no_park`), the pusher
starts at `rear_command_limit = printable.y` instead.

### 3.3 Parsed from the 3MF file

| Source | Description |
|---|---|
| `parse_object_bboxes()` | Bounding boxes of all objects: `x_min`, `x_max`, `y_min`, `y_max` |
| `max_z_height` | Tallest object height on the plate (gcode header) |

### 3.4 Derived values

| Value | Formula | Description |
|---|---|---|
| `safe_z` | `max_z_height + t_lift` | Height where the pusher clears every object |
| `push_end_y` | `front_lip_y` | Y end position of the push (plate fully retracted) |
| `plate_center_x` | `printable.x / 2` | X center of the print plate |

---

## 4. Flow

### Phase 1 - preparation (once, after the print ends)

| Step | Action | Parameter |
|---|---|---|
| 1 | **Print done** - last gcode move finished, retract filament | `E-6` (fixed) |
| 2 | **Lift the toolhead** to `safe_z` | `safe_z = max_z_height + t_lift`, capped at the printer's Z limit (`printable.z`). The A1 start gcode turns the soft endstops off, so a higher Z would drive into the hard stop. A part closer than 2 mm to the Z limit is refused. |
| 2b | **Hotend and fans off** while the part cools: a nozzle idling hot over the plate oozes and burns PLA onto the tip, and the A1 probes the bed with that tip before the next print | `M104 S0`, `M106 S0` (+ `P2`/`P3` on Bambu) |
| 3 | **Bed fully forward** - Y to `rear_limit` (pusher behind the plate) | `rear_limit` |

### Phase 2 - object selection + ejection (repeat until the plate is empty)

| Step | Action | Detail |
|---|---|---|
| 6 | **Find the next object** | The part whose bounding box edge is closest to the toolhead in Y (at `Y = rear_limit` = the rear-most object). |
| 6.1 | *Tie-breaker* | On equal distance - the part whose bbox center is **closest to X = 0**. |
| 7 | **Toolhead X position** | X to the bbox center of the chosen part, **at `safe_z`**. The nozzle never moves sideways at `push_z` along the rear edge (the A1 wiper brush sits there). |
| 4b | **Park-avoid zone** | If the X position lies in a `park_avoid` zone of the printer (A1: wiper brush, X 10–75), Y moves in front of it (A1: `Y 258`) before descending. |
| 5 | **Descend the toolhead** to `push_z` (pusher at min gap above the plate) | `push_z` |
| 8 | **Cool down** | Fixed time: bed heater off (`M140 S0`) + `G4 S<cool_time_s>`, split into lines of at most 90 s (Bambu firmware caps a single `G4` at 90 s). Temperature mode: `M140` + `M190` wait for `cool_temp_bed`. G-code has no "wait for temperature with a timeout". |
| 9 | **Safety wait** | Wait `safety_wait_s` (`G4`, split into lines of at most 90 s). |
| 10 | **Push** | Y fully retract to `push_end_y` - the part is pushed forward over the plate's front edge. |
| 11 | **Lift + bed fully forward** | First lift to `safe_z`, then Y back to `rear_limit` - this also applies after the last object: the pusher NEVER sweeps the plate at `push_z`. |
| - | **Continue at step 6** until the plate is empty. | |

### Phase 3 - closing

| Step | Action |
|---|---|
| 12 | **Plate empty** -> re-heat: bed to print temperature, nozzle only to 140 °C standby. The next print's start gcode cleans the nozzle, levels the bed and waits for the print temperature before the first layer. |

---

## 5. Object selection (detail)

Objects are selected **dynamically in every cycle**, not pre-sorted.

**Criterion:** smallest Y distance between the bbox edge (`y_max`) and the
toolhead at `Y = rear_limit`:

```
distance = rear_limit - object.y_max
```

The smallest distance = the rear-most object = pushed first.

**Tie-breaker (6.1):** on equal distance, pick the object whose bbox
center `(x_min + x_max) / 2` is closest to `X = 0`.

**Push-lane limitation:** if the X band of a front part overlaps the
toolhead lane or the X span of the part pushed before it, the rear part
shoves the front part along (cascade) or both jam - the pusher cannot
travel over standing parts. The app **warns** about such layouts before
printing (no hard block; a cascade may still work).

**Clearance checks (hard block, HTTP 422):** before building, the app
replays the push order and refuses the plate when
- the toolhead would descend onto a part: a part in the toolhead's X band
  ends less than half the toolhead depth + 2 mm in front of the push start,
- the X gantry would hit a part: during a push the gantry rod
  (`toolhead.height_to_rod` above the nozzle, A1: 25 mm) sweeps over every
  part outside the push path that reaches further back than
  `dist_to_rod` (A1: 56.5 mm) from the push end - on CoreXY machines over
  every part. Parts taller than the rod height minus `push_z` and 2 mm
  margin collide. Printers without rod data count every such part,
- `max_z_height` leaves less than 2 mm to the printer's Z limit,
- in temperature mode the ejection temperature is not below the print bed
  temperature (the bed would heat instead of cool).
`/api/stats` lists the same reasons as warnings, so the UI shows them
before the build.

---

## 6. Multi-plate sequencing

`build_multi_plate_sequence` merges several plate gcodes into ONE job:

- plates run in ascending order, each with its own number of prints
  (`plate_prints`, 0 = skip),
- every print (including the very last) is followed by that plate's
  ejection push,
- **no print draws the purge line**: every print, the first one included,
  uses its plate's purge-free start. A purge line of the first print stays
  on the front edge, where the next start dabs the nozzle; the hot nozzle
  picked it up and dropped it at the brush, into the Y mechanics
  ([test run 2026-12-17](test-runs/2026-12-17-a1-benchy-x2.md)). On later
  prints it would extrude onto an ejected part. The Bambu start still
  flushes ~100 mm next to the bed. Only the sections that extrude onto
  the plate are dropped (`nozzle load line`, `extrude cali test` up to the
  next section banner). Nozzle cleaning (`wipe nozzle`), the off-plate flow
  calibration, bed leveling and the textured-PEI offset stay. The dropped
  section held the start's only wait for the print temperature, so the
  purge-free start ends with `G1 Z5` + `M109 S<print temp>`,
- re-heat targets the NEXT job's bed temperature; the nozzle only goes to
  140 °C standby,
- the native shutdown runs only after the very last job.

---

[← Back to README](../README.md) · [Installation](installation.md) · [Usage](usage.md) · [Configuration](configuration.md) · [Print window](print-window.md) · [Printers](printers.md) · [Safety](safety.md) · [Troubleshooting](troubleshooting.md) · [Development](development.md)
