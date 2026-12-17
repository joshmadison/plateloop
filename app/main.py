"""FastAPI app: upload sliced 3MF, configure sequence, download looped .gcode.3mf."""
import base64
import io
import json
import logging
import math
import os
import urllib.parse
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response

from . import schedule as sched
from .gcode import (
    EjectionUnsafe,
    build_multi_plate_sequence,
    ejection_clearance_problems,
    ejection_keyframes,
    parse_max_z_height,
    parse_print_temps,
    schedule_pause_block,
)
from .gcode_bbox import (
    bbox_from_gcode,
    find_push_lane_conflicts,
    parse_object_bboxes,
    print_end_position,
)
from .legal import render_legal
from .middleware import PublicGuardsMiddleware
from .printer_db import (
    PRINTERS,
    PROVENANCE_LEVELS,
    STRUCTURES,
    SUITABILITY_LEVELS,
    VENDORS,
    get_printer,
    is_known_printer,
    resolve_display_name,
)
from .schedule import job_duration_s
from .site import DEFAULT_SUPPORT_LABEL, DEFAULT_SUPPORT_URL
from .threemf import (
    extract_plate_gcodes,
    extract_thumbnail,
    parse_3mf,
    repack_single_plate_3mf,
)

_DISABLE_DOCS = os.environ.get("DISABLE_DOCS", "0").strip().lower() in {"1", "true", "yes"}

app = FastAPI(
    title="PlateLoop",
    version="0.4.0",
    docs_url=None if _DISABLE_DOCS else "/docs",
    redoc_url=None if _DISABLE_DOCS else "/redoc",
    openapi_url=None if _DISABLE_DOCS else "/openapi.json",
)
app.add_middleware(PublicGuardsMiddleware)
log = logging.getLogger("plateloop")

MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "300"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
MAX_OUTPUT_MB = int(os.environ.get("MAX_OUTPUT_MB", "200"))
MAX_OUTPUT_BYTES = MAX_OUTPUT_MB * 1024 * 1024

_STATIC = Path(__file__).parent / "static"
_ASSETS_DIR = _STATIC / "assets"

# Explicit allow-list of static assets. No directory serving: only these files
# can be fetched, so nothing else under app/ is ever exposed.
_ASSETS = {
    "base.css": "text/css; charset=utf-8",
    "logo.svg": "image/svg+xml",
    "favicon.svg": "image/svg+xml",
    "favicon.ico": "image/x-icon",
    "apple-touch-icon.png": "image/png",
    "fonts/space-grotesk-latin.woff2": "font/woff2",
    "fonts/space-grotesk-latin-ext.woff2": "font/woff2",
    "fonts/jetbrains-mono-latin.woff2": "font/woff2",
    "fonts/OFL-SpaceGrotesk.txt": "text/plain; charset=utf-8",
    "fonts/OFL-JetBrainsMono.txt": "text/plain; charset=utf-8",
}
# Fonts never change under the same name; CSS/icons may change between releases.
_IMMUTABLE_SUFFIXES = (".woff2",)


# ============ upload handling ============

async def read_upload(file: UploadFile, require_3mf: bool = True) -> bytes:
    """Validate size + extension BEFORE reading the full body; capped chunked
    read so a missing/lying Content-Length cannot buffer-overflow RAM."""
    if file.size and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File larger than {MAX_UPLOAD_MB} MB")
    if require_3mf and file.filename and not file.filename.lower().endswith(".3mf"):
        raise HTTPException(400, "Please upload a .3mf file")
    chunks = []
    read_total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        read_total += len(chunk)
        if read_total > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"File larger than {MAX_UPLOAD_MB} MB")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(400, "Empty file")
    return data


async def parse_upload(file: UploadFile) -> tuple:
    """Read + parse a 3MF upload. Returns (info, data)."""
    data = await read_upload(file)
    try:
        info = await run_in_threadpool(parse_3mf, io.BytesIO(data), file.filename or "upload.3mf")
    except Exception as exc:
        raise HTTPException(400, f"Could not parse 3MF: {exc}") from exc
    return info, data


async def load_gcode_3mf(file: UploadFile) -> tuple:
    """Read + parse a sliced gcode 3MF. Returns (info, data, {plate: gcode}).

    400 unless it is a sliced gcode 3MF; 400 when no plate gcode can be read.
    """
    info, data = await parse_upload(file)
    if not info.is_gcode_3mf:
        raise HTTPException(
            400,
            "This looks like a project 3MF without sliced gcode. Please slice in Bambu Studio first "
            "(File > Export > Plate as .gcode.3mf).",
        )
    try:
        gcodes = await run_in_threadpool(extract_plate_gcodes, io.BytesIO(data))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return info, data, gcodes


# ============ routes ============

@app.get("/", response_class=HTMLResponse)
async def index():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    support_url = os.environ.get("SUPPORT_URL", DEFAULT_SUPPORT_URL).strip()
    support_label = (
        os.environ.get("SUPPORT_LABEL", DEFAULT_SUPPORT_LABEL).strip()
        or DEFAULT_SUPPORT_LABEL
    )
    config = (
        f"window.APP_MAX_UPLOAD_MB = {MAX_UPLOAD_MB};"
        f"window.APP_SUPPORT_URL = {json.dumps(support_url).replace('</', '<\\/')};"
        f"window.APP_SUPPORT_LABEL = {json.dumps(support_label, ensure_ascii=False).replace('</', '<\\/')};"
    )
    return html.replace("</head>", f"<script>{config}</script></head>")


@app.get("/about", response_class=HTMLResponse)
async def about():
    # The support button lives only in the app header; /about stays unobtrusive.
    return (_STATIC / "about.html").read_text(encoding="utf-8")


@app.get("/impressum", response_class=HTMLResponse)
async def impressum():
    return render_legal("impressum")


@app.get("/imprint", response_class=HTMLResponse)
async def imprint():
    return render_legal("imprint")


@app.get("/datenschutz", response_class=HTMLResponse)
async def datenschutz():
    return render_legal("datenschutz")


@app.get("/privacy", response_class=HTMLResponse)
async def privacy():
    return render_legal("privacy")


@app.get("/legal.css")
async def legal_css():
    css = (_STATIC / "legal" / "legal.css").read_text(encoding="utf-8")
    return Response(
        content=css,
        media_type="text/css",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _asset_response(name: str) -> Response:
    media_type = _ASSETS.get(name)
    if media_type is None:
        raise HTTPException(404, "Not found")
    cache = (
        "public, max-age=31536000, immutable"
        if name.endswith(_IMMUTABLE_SUFFIXES)
        else "public, max-age=86400"
    )
    return Response(
        content=(_ASSETS_DIR / name).read_bytes(),
        media_type=media_type,
        headers={"Cache-Control": cache},
    )


@app.get("/assets/{name:path}")
async def asset(name: str):
    return _asset_response(name)


@app.get("/favicon.ico")
async def favicon_ico():
    return _asset_response("favicon.ico")


@app.get("/apple-touch-icon.png")
async def apple_touch_icon():
    return _asset_response("apple-touch-icon.png")


@app.get("/api/printers")
async def api_printers():
    """Printer compatibility table for the Printers page (flat API view)."""
    suit_order = {"verified": 0, "expected": 1, "needs-test": 2}
    rows = []
    for name, p in PRINTERS.items():
        machine = p.get("machine", {})
        kin = p.get("kinematics", {})
        th = p.get("toolhead", {})
        printable = machine.get("printable", {})
        struct = STRUCTURES.get(machine.get("structure", ""), {})
        suit = SUITABILITY_LEVELS.get(p.get("suitability", ""), {})
        prov = PROVENANCE_LEVELS.get(kin.get("rear_command_limit_source", ""), {})
        vendor_id = p.get("vendor", "")
        vendor = VENDORS.get(vendor_id, {})
        rows.append({
            "name": p.get("name", name),
            "vendor": vendor_id,
            "vendor_label": vendor.get("label", vendor_id),
            "vendor_order": vendor.get("order", 99),
            "printable_x": printable.get("x"),
            "printable_y": printable.get("y"),
            "printable_z": printable.get("z"),
            "rear_command_limit": kin.get("rear_command_limit"),
            "rear_command_limit_source": kin.get("rear_command_limit_source"),
            "rear_command_limit_label": prov.get("label", ""),
            "toolhead_clearance_radius": th.get("clearance_radius"),
            "toolhead_body_height": th.get("body_height"),
            "structure": machine.get("structure", ""),
            "structure_label": struct.get("label", machine.get("structure", "")),
            "mechanism_short": struct.get("mechanism_short", ""),
            "suitability": p.get("suitability", "needs-test"),
            "suitability_label": suit.get("label", p.get("suitability", "")),
            "note": p.get("suitability_note", ""),
        })
    rows.sort(key=lambda r: (r["vendor_order"], suit_order.get(r["suitability"], 9), r["name"]))
    vendors = []
    for vid, v in sorted(VENDORS.items(), key=lambda kv: kv[1].get("order", 99)):
        count = sum(1 for r in rows if r["vendor"] == vid)
        if count:
            vendors.append({"id": vid, "label": v.get("label", vid),
                            "order": v.get("order", 99), "count": count})
    return {"printers": rows, "vendors": vendors}


@app.post("/api/inspect")
async def api_inspect(file: UploadFile = File(...)):
    info, _ = await parse_upload(file)
    return {
        "filename": info.filename,
        "is_gcode_3mf": info.is_gcode_3mf,
        "max_z_height": info.max_z_height,
        "plates": [
            {
                "index": p.index,
                "min_object_height": p.min_object_height,
                "max_z_height": p.max_z_height,
                "objects": [{"name": o.name, "height_mm": o.height_mm} for o in p.objects],
            }
            for p in info.plates
        ],
        "warnings": info.warnings,
    }


def _nearest_plate_object_name(tobj: dict, plate_objects: list) -> str | None:
    """Name of the slicer-metadata object whose 2D box centre is closest.

    Used when slice_info has no id->name map: matching by position keeps
    each gcode object paired with its own name instead of repeating the
    first one for every object on the plate.
    """
    cx = (tobj["x_min"] + tobj["x_max"]) / 2
    cy = (tobj["y_min"] + tobj["y_max"]) / 2
    best, best_d = None, float("inf")
    for o in plate_objects or []:
        if not (o.x_max > o.x_min and o.y_max > o.y_min):
            continue
        d = ((o.x_min + o.x_max) / 2 - cx) ** 2 + ((o.y_min + o.y_max) / 2 - cy) ** 2
        if d < best_d:
            best, best_d = o.name, d
    return best


def _fmt_duration(sec: float) -> str:
    if sec <= 0:
        return "—"
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    return f"{h}h {m}m" if h else f"{m}m {s}s" if m else f"{s}s"


@app.post("/api/stats")
async def api_stats(file: UploadFile = File(...)):
    """Per-plate stats + thumbnails: dimensions, times, filament usage."""
    info, data = await parse_upload(file)
    warnings = list(info.warnings)
    if info.printer_model and not is_known_printer(info.printer_model):
        warnings.append(
            f"Printer '{info.printer_model}' is not in the printer database - "
            "A1 geometry assumed, push depths may differ"
        )

    true_printer = get_printer(info.printer_model or "A1")
    bed_limit = true_printer["machine"]["printable"]["y"] + 8.0
    try:
        gcodes = await run_in_threadpool(extract_plate_gcodes, io.BytesIO(data))
    except ValueError as exc:
        gcodes = {}
        warnings.append(str(exc))

    def _thumb_b64(plate_idx: int) -> str:
        try:
            thumb = extract_thumbnail(io.BytesIO(data), "large", plate_idx)
            if thumb:
                return "data:image/png;base64," + base64.b64encode(thumb).decode()
        except Exception:
            pass  # thumbnail is optional
        return ""

    plates_out = []
    all_objects = []
    for p in info.plates:
        gcode = gcodes.get(p.index, "")
        true_bbox = None
        true_objects = []
        if gcode:
            try:
                true_bbox = await run_in_threadpool(bbox_from_gcode, gcode, bed_limit)
                true_objects = await run_in_threadpool(
                    parse_object_bboxes, gcode, bed_limit, info.object_names
                )
            except Exception:
                true_bbox, true_objects = None, []

        plate_objects = [
            {
                "plate": p.index,
                "name": o.name,
                "height_mm": o.height_mm,
                "width_mm": o.width_mm,
                "depth_mm": o.depth_mm,
            }
            for o in p.objects
        ]

        if true_objects:
            # One row per OBJECT_ID group - the reliable per-object source.
            # Names come from slice_info <object identify_id=...> when present,
            # else from the plate-JSON name (single-object files), else "Object <id>".
            fallback_name = plate_objects[0]["name"] if plate_objects else None
            total_moves = sum(t["moves"] for t in true_objects)
            n_multi = len(true_objects) > 1
            all_layers = max(1, p.layer_count or 1)
            new_objects = []
            for gi, tobj in enumerate(true_objects):
                share = (tobj["moves"] / total_moves) if total_moves else 0.0
                name = (tobj.get("name")
                         or _nearest_plate_object_name(tobj, p.objects)
                         or fallback_name or f"Object {tobj['id']}")
                entry = {
                    "multi": n_multi,
                    "plate": p.index,
                    "obj_id": tobj["id"],
                    "name": name,
                    # real per-object height from the gcode; the plate-wide
                    # value is only a fallback (it is the TALLEST object)
                    "height_mm": tobj.get("z_max") or p.min_object_height or p.max_z_height,
                    "width_mm": round(tobj["x_max"] - tobj["x_min"], 2),
                    "depth_mm": round(tobj["y_max"] - tobj["y_min"], 2),
                    "x_min": tobj["x_min"],
                    "x_max": tobj["x_max"],
                    "y_min": tobj["y_min"],
                    "y_max": tobj["y_max"],
                    "index": gi + 1,
                    "share_pct": round(share * 100, 1),
                    "layers_est": max(1, round(all_layers * share)) if n_multi else all_layers,
                    "filament_g_est": round((p.filament_weight_g or 0) * share, 2) if n_multi else round(p.filament_weight_g or 0, 2),
                    "print_time_sec_est": round((p.print_time_sec or 0) * share) if n_multi else round(p.print_time_sec or 0),
                }
                new_objects.append(entry)
            plate_objects = new_objects
            half_w = true_printer.get("toolhead", {}).get("footprint", {}).get("width", 36.0) / 2.0
            named = [{**t, "name": e["name"]} for t, e in zip(true_objects, new_objects, strict=True)]
            plate_top = p.max_z_height or max((t.get("z_max") or 0) for t in true_objects) or 20.0
            for msg in ejection_clearance_problems(named, true_printer, plate_top):
                warnings.append(f"Plate {p.index}: the build will be refused - {msg}")
            for rear, at_risk in find_push_lane_conflicts(true_objects, half_w):
                rn = rear.get("name") or f"Object {rear['id']}"
                an = at_risk.get("name") or f"Object {at_risk['id']}"
                warnings.append(
                    f"Plate {p.index}: '{rn}' and '{an}' share the same push lane "
                    "(too close in X for the toolhead) - the rear object can push the "
                    "front object off the plate too (cascade) or jam; watch the first cycle"
                )
        elif true_bbox and plate_objects:
            plate_objects[0]["width_mm"] = round(true_bbox["x_max"] - true_bbox["x_min"], 2)
            plate_objects[0]["depth_mm"] = round(true_bbox["y_max"] - true_bbox["y_min"], 2)
            plate_objects[0]["x_min"] = true_bbox["x_min"]
            plate_objects[0]["x_max"] = true_bbox["x_max"]
            plate_objects[0]["y_min"] = true_bbox["y_min"]
            plate_objects[0]["y_max"] = true_bbox["y_max"]
        elif p.objects:
            warnings.append(f"Plate {p.index}: could not derive true size from gcode - using slicer metadata")

        all_objects.extend(plate_objects)
        plates_out.append({
            "index": p.index,
            "print_time_sec": p.print_time_sec,
            "print_time_human": _fmt_duration(p.print_time_sec),
            "total_time_sec": p.total_time_sec,
            "layer_count": p.layer_count,
            "filament_weight_g": p.filament_weight_g,
            "filament_length_m": round(p.filament_length_mm / 1000, 2),
            "first_layer_bed_temp": p.first_layer_bed_temp,
            "max_z_height": p.max_z_height,
            "filaments": p.filaments,
            "thumbnail": _thumb_b64(p.index),
            "objects": plate_objects,
        })

    return {
        "filename": info.filename,
        "is_gcode_3mf": info.is_gcode_3mf,
        "slicer_version": info.slicer_version,
        "printer_model": resolve_display_name(info.printer_model, info.printer_model_full),
        "plate_count": len(plates_out),
        "print_time_sec": info.print_time_sec,
        "print_time_human": _fmt_duration(info.print_time_sec),
        "total_time_sec": info.total_time_sec,
        "total_time_human": _fmt_duration(info.total_time_sec),
        "layer_count": info.layer_count,
        "filament_weight_g": info.filament_weight_g,
        "filament_length_m": round(info.filament_length_mm / 1000, 2),
        "first_layer_bed_temp": info.first_layer_bed_temp,
        "max_z_height": info.max_z_height,
        "filaments": info.filaments,
        "objects": all_objects,
        "thumbnail": plates_out[0]["thumbnail"] if plates_out else "",
        "plates": plates_out,
        "warnings": warnings,
    }


@app.post("/api/thumbnail")
async def api_thumbnail(file: UploadFile = File(...)):
    """Raw plate render PNG from the 3MF."""
    data = await read_upload(file)
    try:
        thumb = await run_in_threadpool(extract_thumbnail, io.BytesIO(data), "large")
    except Exception:
        raise HTTPException(400, "Could not read this 3MF (corrupt or not a ZIP?)") from None
    if not thumb:
        raise HTTPException(404, "No plate thumbnail in this 3MF")
    return Response(content=thumb, media_type="image/png")


@app.post("/api/animation")
async def api_animation(
    file: UploadFile = File(...),
    plate: int = Form(1, ge=1, le=20),
    t_lift: float = Form(5.0, ge=1.0, le=50.0),
    push_z: float = Form(0.4, ge=0.1, le=2.0),
    cool_temp_bed: int = Form(30, ge=20, le=100),
    safety_wait_s: int = Form(60, ge=0, le=600),
    # 0 = wait for cool_temp_bed (M190); >0 = timed cooldown in seconds
    cool_time_s: int = Form(2700, ge=0, le=3600),
):
    """Animation keyframes for ONE plate, mirroring the generated ejection gcode."""
    info, _data, gcodes = await load_gcode_3mf(file)
    if plate not in gcodes:
        raise HTTPException(404, f"Plate {plate} not found in this 3MF (plates: {sorted(gcodes)})")
    gcode = gcodes[plate]

    true_printer = get_printer(info.printer_model or "A1")
    bed_limit = true_printer["machine"]["printable"]["y"] + 8.0
    bbox = await run_in_threadpool(bbox_from_gcode, gcode, bed_limit)
    if not bbox:
        raise HTTPException(400, "No extrusion moves found - cannot derive object position")
    print_end_pos = await run_in_threadpool(print_end_position, gcode, bed_limit)
    objects = await run_in_threadpool(parse_object_bboxes, gcode, bed_limit, info.object_names)

    plate_info = next((p for p in info.plates if p.index == plate), None)
    max_z_height = (plate_info.max_z_height if plate_info else 0.0) or parse_max_z_height(gcode) or 20.0

    kf = ejection_keyframes(
        max_z_height=max_z_height,
        t_lift=t_lift,
        push_z=push_z,
        cool_temp_bed=cool_temp_bed,
        safety_wait_s=safety_wait_s,
        cool_time_s=cool_time_s,
        printer=true_printer,
        objects=objects,
        print_end_pos=print_end_pos,
    )
    kf["object_bbox"] = bbox
    kf["objects_bboxes"] = objects
    kf["max_z_height"] = max_z_height
    kf["eject_enabled"] = True
    kf["plate"] = plate
    kf["plate_count"] = len(gcodes)
    kf["printer_detected"] = resolve_display_name(info.printer_model, info.printer_model_full)
    return kf


def _job_durations(info, active: dict, plate_objects: dict, cool_time_s: int, safety_wait_s: int) -> list[int]:
    """Estimated wall time of every copy, in build order (plates ascending)."""
    out = []
    for idx in sorted(active):
        p = next((p for p in info.plates if p.index == idx), None)
        n_obj = len(plate_objects.get(idx) or []) or 1
        for _ in range(active[idx]):
            out.append(job_duration_s(
                (p.print_time_sec if p else 0) or 0, n_obj, cool_time_s, safety_wait_s, first=not out,
            ))
    return out


def _parse_schedule(start: str, window_from: str, window_to: str) -> tuple:
    """(start_s, Window) from HH:MM strings, 422 on bad input."""
    try:
        start_s = sched.parse_hhmm(start)
        window = sched.Window(sched.parse_hhmm(window_from), sched.parse_hhmm(window_to))
    except ValueError as e:
        raise HTTPException(422, f"schedule: {e}") from None
    return start_s, window


def _plan(durations: list[int], start_s: int, window) -> dict:
    try:
        return sched.plan(durations, start_s, window)
    except ValueError as e:
        raise HTTPException(422, f"schedule: {e}") from None


@app.get("/api/schedule")
async def api_schedule(
    jobs: str,
    start: str = "20:00",
    window_from: str = "20:00",
    window_to: str = "07:00",
):
    """Plan copies into a daily print window (preview for the UI).

    jobs: comma-separated wall time of every copy in seconds, in build order.
    Times in the answer are seconds after the planned start; `day` counts
    calendar days from the start day (0 = the start day).
    """
    try:
        durations = [int(x) for x in jobs.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(422, "jobs must be comma-separated integers") from None
    if not durations or len(durations) > 2000 or any(d < 0 or d > 7 * sched.DAY_S for d in durations):
        raise HTTPException(422, "jobs: 1..2000 durations of 0..604800 s each")
    start_s, window = _parse_schedule(start, window_from, window_to)
    p = _plan(durations, start_s, window)

    def clock(t: int) -> dict:
        return {"day": (start_s + t) // sched.DAY_S, "time": sched.fmt_hhmm(start_s + t)}

    return {
        "total_s": p["total_s"],
        "finish": clock(p["total_s"]),
        "waiting_s": sum(j["wait_s"] for j in p["jobs"]),
        "drift_s": p["drift_s"],
        "jobs": [{**j, "start": clock(j["start_s"]), "end": clock(j["end_s"])} for j in p["jobs"]],
        "sessions": [
            {**s_, "start": clock(s_["start_s"]), "end": clock(s_["end_s"])}
            for s_ in sched.sessions(p["jobs"])
        ],
    }


@app.post("/api/sequence")
async def api_sequence(
    file: UploadFile = File(...),
    plate_prints: str = Form(...),
    t_lift: float = Form(5.0, ge=1.0, le=50.0),
    push_z: float = Form(0.4, ge=0.1, le=2.0),
    cool_temp_bed: int = Form(30, ge=20, le=100),
    safety_wait_s: int = Form(60, ge=0, le=600),
    # 0 = wait for cool_temp_bed (M190); >0 = timed cooldown in seconds
    cool_time_s: int = Form(2700, ge=0, le=3600),
    min_height_mm: float = Form(7.0, ge=0, le=100),
    # print-window schedule; empty schedule_start = print right away
    schedule_start: str = Form(""),
    window_from: str = Form("20:00"),
    window_to: str = Form("07:00"),
):
    """Build ONE gcode that runs all selected plates sequentially.

    plate_prints: JSON {"1": 10, "2": 5} = TOTAL prints per plate (0 = skip).
    schedule_start: HH:MM the user will press print. When set, copies only
    start inside the daily window [window_from, window_to); the printer waits
    (heaters and fans off) in between.
    """
    scheduled = bool(schedule_start.strip())
    if scheduled:
        start_s, window = _parse_schedule(schedule_start, window_from, window_to)
    info, data, gcodes = await load_gcode_3mf(file)

    # ----- selection: total prints per plate -----
    if not plate_prints.strip():
        raise HTTPException(422, "plate_prints is required: JSON like {\"1\": 10}")
    try:
        raw = json.loads(plate_prints)
    except json.JSONDecodeError:
        raise HTTPException(422, "plate_prints must be a JSON object like {\"1\": 10}") from None
    if not isinstance(raw, dict):
        raise HTTPException(422, "plate_prints must be a JSON object like {\"1\": 10}")
    selected: dict = {}
    for key, val in raw.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            raise HTTPException(422, f"plate_prints: invalid plate index {key!r}") from None
        if (isinstance(val, bool) or not isinstance(val, (int, float))
                or not math.isfinite(val) or float(val) != int(val)):
            raise HTTPException(
                422, f"plate_prints: prints for plate {idx} must be an integer (got {val!r})"
            )
        n = int(val)
        if idx not in gcodes:
            raise HTTPException(422, f"Plate {idx} is not present in this 3MF (plates: {sorted(gcodes)})")
        if n < 0 or n > 99:
            raise HTTPException(422, f"plate_prints: {n} prints for plate {idx} out of range 0..99")
        selected[idx] = n

    active = {idx: n for idx, n in selected.items() if n > 0}
    if not active:
        raise HTTPException(422, "No plates selected - set at least one plate to 1 or more prints")

    # The merged gcode repeats each plate's executable block once per copy.
    # Refuse jobs that would obviously exhaust the container's memory.
    if MAX_OUTPUT_BYTES > 0:
        estimated_bytes = sum(len(gcodes[idx]) * n for idx, n in active.items())
        if estimated_bytes > MAX_OUTPUT_BYTES:
            raise HTTPException(
                422,
                f"Estimated output is larger than {MAX_OUTPUT_MB} MB - "
                "reduce prints per plate or split the job",
            )

    # ----- per-plate objects / max_z -----
    true_printer = get_printer(info.printer_model or "A1")
    bed_limit = true_printer["machine"]["printable"]["y"] + 8.0
    plate_objects: dict = {}
    plate_max_z: dict = {}
    for idx in sorted(active):
        gcode = gcodes[idx]
        p = next((p for p in info.plates if p.index == idx), None)
        plate_objects[idx] = await run_in_threadpool(parse_object_bboxes, gcode, bed_limit, info.object_names)
        mz = (p.max_z_height if p else 0.0) or parse_max_z_height(gcode)
        plate_max_z[idx] = mz if mz > 0 else 20.0

    # ----- height check per selected plate -----
    # Prefer the per-object heights measured in the gcode: the slicer metadata
    # has no per-object height and falls back to the plate's tallest object,
    # which would let a flat part next to a tall one slip through.
    if min_height_mm > 0:
        for idx in sorted(active):
            p = next((p for p in info.plates if p.index == idx), None)
            measured = [o["z_max"] for o in plate_objects[idx] if o.get("z_max")]
            if measured and len(measured) == len(plate_objects[idx]):
                lowest = min(measured)
            elif p and p.objects:
                lowest = p.min_object_height
            else:
                continue
            if lowest < min_height_mm:
                raise HTTPException(
                    422,
                    f"Plate {idx}: object height {lowest}mm is below required "
                    f"{min_height_mm}mm (risk of toolhead jam). Slice a taller object or lower the check.",
                )

    # ----- collision / clearance check per selected plate -----
    problems = []
    for idx in sorted(active):
        for msg in ejection_clearance_problems(
            plate_objects[idx], true_printer, plate_max_z[idx], push_z=push_z, t_lift=t_lift,
        ):
            problems.append(f"Plate {idx}: {msg}")
        # cooling to a temperature at/above the print bed temperature heats
        # the bed instead of releasing the part
        bed_temp = parse_print_temps(gcodes[idx])[0]
        if cool_time_s == 0 and bed_temp and cool_temp_bed >= bed_temp:
            problems.append(
                f"Plate {idx}: ejection bed temp {cool_temp_bed} °C is not below the print bed "
                f"temperature ({bed_temp} °C) - the bed would heat instead of cool"
            )
    if problems:
        raise HTTPException(422, "Ejection is not safe: " + " | ".join(problems))

    durations = _job_durations(info, active, plate_objects, cool_time_s, safety_wait_s)
    job_waits: dict = {}
    total_prediction = float(sum(durations))
    if scheduled:
        plan = _plan(durations, start_s, window)
        total_prediction = float(plan["total_s"])
        bambu = true_printer.get("vendor") == "bambu"
        for no, j in enumerate(plan["jobs"], 1):
            if j["wait_s"] > 0:
                job_waits[no] = schedule_pause_block(
                    j["wait_s"], no, len(durations),
                    resume_at=sched.fmt_hhmm(start_s + j["start_s"]), bambu=bambu,
                )

    try:
        new_gcode, _notes = await run_in_threadpool(
            build_multi_plate_sequence,
            {idx: gcodes[idx] for idx in active},
            active,
            t_lift=t_lift,
            push_z=push_z,
            cool_temp_bed=cool_temp_bed,
            safety_wait_s=safety_wait_s,
            cool_time_s=cool_time_s,
            eject_enabled=True,
            min_height_mm=min_height_mm,
            printer=true_printer,
            plate_objects=plate_objects,
            plate_max_z=plate_max_z,
            job_waits=job_waits,
        )
    except EjectionUnsafe as exc:
        raise HTTPException(422, f"Ejection is not safe: {exc}") from None

    # slice_info totals of the remaining plate: printed weight/time of ALL jobs
    total_prints = sum(active.values())
    total_weight = 0.0
    per_filament: dict = {}
    for idx, n in active.items():
        p = next((p for p in info.plates if p.index == idx), None)
        if not p:
            continue
        total_weight += (p.filament_weight_g or sum(f.get("weight_g", 0) for f in p.filaments)) * n
        for f in p.filaments:
            key = (f.get("type", ""), f.get("color", ""))
            entry = per_filament.setdefault(key, {"used_g": 0.0, "used_m": 0.0})
            entry["used_g"] += (f.get("weight_g", 0) or 0) * n
            entry["used_m"] += (f.get("used_m", 0) or 0) * n

    keep_plate = min(active)
    out_buf = await run_in_threadpool(
        repack_single_plate_3mf,
        io.BytesIO(data),
        new_gcode,
        keep_plate,
        {"prediction_sec": total_prediction, "weight_g": total_weight,
         "per_filament": per_filament, "plate_prints": dict(active)},
    )
    payload = out_buf.getvalue()

    stem = Path(file.filename or "model.gcode.3mf").stem
    # the file only works when started at the planned time: say so in the name
    when = f"_start-{sched.fmt_hhmm(start_s).replace(':', '')}" if scheduled else ""
    out_name = f"{stem}_x{total_prints}{when}.gcode.3mf"
    quoted = urllib.parse.quote(out_name)
    return Response(
        content=payload,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename=\"sequence.gcode.3mf\"; filename*=UTF-8''{quoted}",
            "X-Sequence-Info": f"prints={total_prints}; plates={len(active)}",
        },
    )


# ============ error handling ============

@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=500, content={"detail": "Internal server error - check the app logs"})


if __name__ == "__main__":
    import uvicorn

    # Single worker on purpose: the rate limiter and build cap are in-process.
    # In production Caddy is the only reachable peer, so its X-Forwarded-For is
    # trusted for per-client limits via FORWARDED_ALLOW_IPS=*.
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
    )
