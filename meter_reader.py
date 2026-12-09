#!/usr/bin/env python3
"""
Offline gas meter dial reader (American Meter / Honeywell AC-250 index, 4 dials).

Reads the 4 analog dials from the ESP32-CAM / AI-on-the-edge image with classic
computer vision (no AI service, no internet), applies the same rules as the
Claude prompt (alternating CW/CCW dials, "last digit passed", cross-check with
the dial to the right, one decimal from the last dial) and publishes the result
to Home Assistant over MQTT.

Usage:
    python3 meter_reader.py                 # run forever: every full hour (interval_minutes)
    python3 meter_reader.py --once          # one reading, then exit (for cron)
    python3 meter_reader.py --file x.jpg    # read a local image file instead of the camera
    python3 meter_reader.py --file x.jpg --no-mqtt   # same, without sending to Home Assistant

Config: meter_reader.ini (same folder). Every run writes debug.jpg showing the
detected dials and pointer lines, so you can check what the program sees.
"""
import argparse
import configparser
import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime

import cv2
import numpy as np



HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULTS = {
    "camera": {
        "image_url": "http://192.168.68.121/img_tmp/raw.jpg",
        "rotate_degrees": "180",
        "timeout_seconds": "15",
    },
    "dials": {
        # cw / ccw for dials 1..4, left to right in the upright image
        "directions": "ccw, cw, ccw, cw",
        # Leave empty for automatic detection, or fix them: "x,y,r; x,y,r; x,y,r; x,y,r"
        "positions": "",
        # Per-dial angle correction in degrees (+ = clockwise), to remove a small
        # constant bias you might see on one dial. Normally 0.
        "angle_offsets": "0, 0, 0, 0",
        # Pixels darker than this fraction of the dial face brightness count as
        # pointer. Raise slightly (0.6) if pointers look broken up in debug.jpg.
        "dark_fraction": "0.55",
    },
    "reading": {
        "decimals": "1",
    },
    "mqtt": {
        "enabled": "true",
        "host": "192.168.68.125",
        "port": "1883",
        "username": "mqtt",
        "password": "",
        "topic": "gasmeter_local/reading",
        "client_id": "gasmeter_local_reader",
    },
    "run": {
        "interval_minutes": "60",
        # if a reading is low-confidence/unreadable, try again after this many
        # minutes, up to `retries` times, before the next regular reading
        "retry_minutes": "5",
        "retries": "2",
        "debug_image": "debug.jpg",
        "state_file": "state.json",
        # last trusted reading, used to reject impossible jumps
        "history_file": "history.json",
    },
    "plausibility": {
        "enabled": "true",
        # most gas a home can use per hour, in the meter's units (CCF);
        # a furnace + water heater + stove at full power is about 1-1.5 CCF/h
        "max_rate_per_hour": "1.5",
        # how far a reading may come out below the last trusted one
        # (small measuring noise) before it is called implausible
        "tolerance": "0.3",
        # after this many readings in a row that agree with each other but
        # not with the remembered value (spread over at least 90 minutes),
        # trust the new readings instead
        "reanchor_after": "3",
    },
}


# --------------------------------------------------------------------------- config
def load_config(path):
    # interpolation=None: allow '%' in passwords
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(DEFAULTS)
    if os.path.exists(path):
        cfg.read(path)
    return cfg


# --------------------------------------------------------------------------- image
def fetch_image(cfg, path=None):
    if path:
        img = cv2.imread(path)
        if img is None:
            raise RuntimeError(f"Cannot read image file {path}")
        return img
    url = cfg["camera"]["image_url"]
    timeout = float(cfg["camera"]["timeout_seconds"])
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data = np.frombuffer(resp.read(), np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"Downloaded data from {url} is not an image")
    return img


def rotate(img, degrees):
    """Rotate counterclockwise by `degrees` (OpenCV convention), keeping size."""
    if abs(degrees) < 1e-6:
        return img
    if abs(abs(degrees) - 180) < 1e-6:
        return cv2.rotate(img, cv2.ROTATE_180)
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), degrees, 1.0)
    return cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_REPLICATE)


def remove_overlay(img):
    """Remove pure-green grid/ROI lines drawn by AI-on-the-edge screenshots."""
    b, g, r = [c.astype(int) for c in cv2.split(img)]
    mask = ((g > 150) & (r < 120) & (b < 120)).astype(np.uint8) * 255
    if mask.sum() == 0:
        return img
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
    return cv2.inpaint(img, mask, 3, cv2.INPAINT_TELEA)


# --------------------------------------------------------------------------- dials
def normalize(gray):
    """Stretch contrast so dark/bright exposures look alike."""
    lo, hi = np.percentile(gray, (1, 99))
    if hi - lo < 10:
        return gray
    out = (gray.astype(np.float32) - lo) * (255.0 / (hi - lo))
    return np.clip(out, 0, 255).astype(np.uint8)


def _hough(gray, min_r, max_r, min_dist):
    blur = cv2.medianBlur(gray, 5)
    found = []
    for p2 in (30, 24, 18):
        c = cv2.HoughCircles(blur, cv2.HOUGH_GRADIENT, dp=1.2, minDist=min_dist,
                             param1=60, param2=p2, minRadius=min_r, maxRadius=max_r)
        if c is not None:
            found += [tuple(map(float, x)) for x in c[0]]
    return found


def find_dials(gray):
    """Find the 4 large dial rings in one row (full-image search).

    Picks the group of 4 circles that best forms an evenly spaced horizontal
    row of equal-size dials. Returns [(x, y, r)] left to right, or None.
    """
    h, w = gray.shape
    min_r, max_r = int(w * 0.06), int(w * 0.16)
    c = _hough(gray, min_r, max_r, int(1.4 * min_r))
    best = None
    for x0, y0, r0 in c:
        row = [(x, y, r) for x, y, r in c
               if abs(y - y0) < 0.25 * r0 and abs(r - r0) < 0.2 * r0]
        row.sort(key=lambda t: t[0])
        dedup = []
        for t in row:
            if not dedup or t[0] - dedup[-1][0] > 1.5 * r0:
                dedup.append(t)
        for i in range(len(dedup) - 3):
            g = dedup[i:i + 4]
            xs = [t[0] for t in g]
            gaps = np.diff(xs)
            rm = np.median([t[2] for t in g])
            # dials sit 2.0-2.6 radii apart and evenly spaced
            if not (1.8 * rm < gaps.mean() < 2.8 * rm):
                continue
            score = np.std(gaps) / gaps.mean() + np.std([t[1] for t in g]) / rm
            if best is None or score < best[0]:
                best = (score, g)
    if best is None or best[0] > 0.25:
        return None
    rm = float(np.median([t[2] for t in best[1]]))
    return [(x, y, rm) for x, y, _ in best[1]]


def refine_dials(gray, saved):
    """Fine-tune saved dial positions with a small local search (camera can
    shift a few pixels between photos). Keeps the saved value if unsure."""
    h, w = gray.shape
    out = []
    for x0, y0, r0 in saved:
        pad = int(1.5 * r0)
        xa, xb = int(max(x0 - pad, 0)), int(min(x0 + pad, w))
        ya, yb = int(max(y0 - pad, 0)), int(min(y0 + pad, h))
        sub = gray[ya:yb, xa:xb]
        cands = _hough(sub, int(0.85 * r0), int(1.15 * r0), int(r0))
        cands = [(x + xa, y + ya, r) for x, y, r in cands]
        cands = [c for c in cands if math.hypot(c[0] - x0, c[1] - y0) < 0.45 * r0]
        if cands:
            x, y, _ = min(cands, key=lambda c: math.hypot(c[0] - x0, c[1] - y0))
            out.append((x, y))
        else:
            out.append(None)
    found = [(o[0] - s[0], o[1] - s[1]) for o, s in zip(out, saved) if o is not None]
    if not found:
        return list(saved)
    # dials not found locally move with the median shift of the ones that were
    dx = float(np.median([f[0] for f in found]))
    dy = float(np.median([f[1] for f in found]))
    return [(o[0], o[1], s[2]) if o is not None else (s[0] + dx, s[1] + dy, s[2])
            for o, s in zip(out, saved)]


def _circmean(a, weights=None):
    w = np.ones_like(a) if weights is None else weights
    s = np.sum(w * np.sin(np.radians(a)))
    c = np.sum(w * np.cos(np.radians(a)))
    return (math.degrees(math.atan2(s, c)) + 360) % 360


def _angdiff(a, b):
    return np.abs((np.asarray(a) - b + 180) % 360 - 180)


def pointer_angle_once(gray, cx, cy, r, kernel, dark_fraction):
    """Angle of the pointer TIP in degrees, 0 = 12 o'clock, increasing clockwise.

    The pointer is a dark shape with a WIDE body/counterweight and a long THIN
    tail whose end is the tip. Steps:
      1. dark pixels inside the dial, thin printed digits removed (opening)
      2. the dark blob that touches the dial centre = the pointer
      3. erase thin parts with a large opening -> only the wide body remains
      4. pointer minus body = thin parts; the longest one reaching outwards
         is the tail, and its outer half gives the tip direction
    Falls back to "farthest dark pixel" if no tail is found.
    """
    h, w = gray.shape
    x0, x1 = int(max(cx - r, 0)), int(min(cx + r + 1, w))
    y0, y1 = int(max(cy - r, 0)), int(min(cy + r + 1, h))
    sub = gray[y0:y1, x0:x1]
    yy, xx = np.mgrid[y0:y1, x0:x1]
    dx, dy = xx - cx, yy - cy
    rr = np.hypot(dx, dy)

    bg = np.percentile(sub[rr < 0.95 * r], 75)   # dial face brightness
    dark = (sub < bg * dark_fraction) & (rr < 0.92 * r)
    m = dark.astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel, kernel))
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, k)

    n, lab, stats, _ = cv2.connectedComponentsWithStats(m)
    best, best_d = None, 1e9
    for i in range(1, n):
        if stats[i, cv2.CC_STAT_AREA] < 30:
            continue
        d = rr[lab == i].min()
        if d < best_d:
            best, best_d = i, d
    if best is None or best_d > 0.35 * r:
        return None, None
    sel = lab == best

    # --- isolate the thin tail ---
    blob = sel.astype(np.uint8) * 255
    bk = max(5, int(round(0.30 * r)) | 1)
    body = cv2.morphologyEx(blob, cv2.MORPH_OPEN,
                            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (bk, bk)))
    body = cv2.dilate(body, np.ones((5, 5), np.uint8))
    thin = (sel & (body == 0)).astype(np.uint8) * 255
    n2, lab2, stats2, _ = cv2.connectedComponentsWithStats(thin)
    tail, tail_span = None, 0.0
    for j in range(1, n2):
        if stats2[j, cv2.CC_STAT_AREA] < 12:
            continue
        s = lab2 == j
        pr = rr[s]
        if pr.max() < 0.55 * r:          # must reach out towards the numbers
            continue
        span = pr.max() - pr.min()
        if span > tail_span:
            tail, tail_span = s, span
    if tail is not None:
        pr = rr[tail]
        outer = tail & (rr > pr.min() + 0.5 * (pr.max() - pr.min()))
        a = (math.degrees(math.atan2(dx[outer].mean(), -dy[outer].mean())) + 360) % 360
        return a, (sel, (y0, x0))

    # --- fallback: direction of the farthest dark pixels ---
    pr = rr[sel]
    ang = (np.degrees(np.arctan2(dx[sel], -dy[sel])) + 360) % 360
    far = pr >= np.percentile(pr, 97)
    a0 = _circmean(ang[far])
    tip = (_angdiff(ang, a0) < 30) & (pr > 0.40 * r)
    if tip.sum() < 5:
        return None, None
    a = _circmean(ang[tip], weights=pr[tip])
    return a, (sel, (y0, x0))


def pointer_angle(gray, cx, cy, r, dark_fraction):
    """Measure with several kernel sizes and take the consensus (robust)."""
    results = []
    for f in (0.06, 0.08, 0.10, 0.12, 0.14):
        k = max(3, int(round(f * r)) | 1)
        a, blob = pointer_angle_once(gray, cx, cy, r, k, dark_fraction)
        if a is not None:
            results.append((a, blob))
    if not results:
        return None, 999.0, None
    angles = np.array([a for a, _ in results])
    # consensus: the angle that most other measurements agree with
    votes = [np.sum(_angdiff(angles, a) < 10) for a in angles]
    center = angles[int(np.argmax(votes))]
    good = angles[_angdiff(angles, center) < 10]
    a = _circmean(good)
    spread = float(np.max(_angdiff(good, a))) if len(good) > 1 else 0.0
    agreement = len(good) / len(angles)
    if agreement < 0.5:
        spread = max(spread, 30.0)
    blob = results[int(np.argmax(votes))][1]
    return a, spread, blob


def angle_to_position(angle, direction):
    """Dial position 0.0-10.0 from tip angle (0 = 12 o'clock, clockwise)."""
    if direction == "cw":
        return (angle / 36.0) % 10
    return ((360 - angle) % 360 / 36.0) % 10


# --------------------------------------------------------------------------- logic
def combine(positions, decimals):
    """Turn 4 raw dial positions into a reading, like the Claude prompt does.

    The last dial gives its exact position (digit + decimal). Each dial to the
    left is resolved using the dial to its right: its true position is
    digit + (value of right dial) / 10, so digit = round(position - right/10).
    This handles 'pointer looks like it's on a number' cases automatically.
    """
    p = positions
    value = [None] * 4
    digit = [None] * 4
    residual = [0.0] * 4
    value[3] = round(p[3] % 10, decimals)
    digit[3] = int(math.floor(value[3])) % 10
    for i in (2, 1, 0):
        frac = value[i + 1] / 10.0
        d = int(round(p[i] - frac)) % 10
        expected = d + frac
        residual[i] = float(abs((p[i] - expected + 5) % 10 - 5))
        digit[i] = d
        value[i] = d + frac
    reading = digit[0] * 1000 + digit[1] * 100 + digit[2] * 10 + value[3]
    return round(reading, decimals), digit, residual


FLIP_PENALTY = 0.35


def combine_candidates(positions, decimals):
    """Every way of reading the 4 pointers, best first.

    A pointer's tip and counterweight can be confused (position + 5), so all 16
    tip/counterweight combinations are tried. The cost is how badly the dials
    disagree with each other, plus a penalty for each flip, so flips only win
    when they clearly fit better."""
    out = []
    for mask in range(16):
        flips = [(mask >> i) & 1 for i in range(4)]
        p = [(positions[i] + 5 * flips[i]) % 10 for i in range(4)]
        reading, digits, residuals = combine(p, decimals)
        cost = sum(residuals[:3]) + FLIP_PENALTY * sum(flips)
        out.append({"cost": cost, "reading": reading, "digits": digits,
                    "residuals": residuals, "flips": flips, "positions": p})
    out.sort(key=lambda c: c["cost"])
    return out


def combine_best(positions, decimals):
    c = combine_candidates(positions, decimals)[0]
    return c["reading"], c["digits"], c["residuals"], c["flips"], c["positions"]


# ------------------------------------------------------------- plausibility
# a different way of reading the pointers is only taken if it fits the dials
# almost as well as the best one
MAX_EXTRA_COST = 0.6


def history_path(cfg):
    return os.path.join(HERE, cfg["run"].get("history_file", "history.json"))


def load_history(cfg):
    try:
        with open(history_path(cfg)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_history(cfg, hist):
    with open(history_path(cfg), "w") as f:
        json.dump(hist, f, indent=2)


def _window(last, hours, rate, tol):
    return last - tol, last + rate * max(hours, 0.0) + tol


def check_plausible(cfg, candidates, now, hist, good=True):
    """Pick the reading that fits both the dials and the last trusted reading.

    Returns (candidate, status, hist). status is one of:
      "unconfirmed" - nothing remembered yet; this reading is kept and must be
                    confirmed by the next one before it is trusted
      "first"     - nothing remembered yet, confirmed by the previous reading
      "ok"        - best reading is plausible
      "corrected" - best reading was impossible, another pointer reading fits
      "reanchored"- several readings in a row agree with each other but not
                    with the remembered value: the remembered value was wrong
      "implausible" - nothing fits; reading must not be trusted
    hist is the updated history (the caller saves it only if the reading is
    used). `good` = the dials themselves look reliable; only such readings
    can confirm a first value or re-anchor."""
    pl = cfg["plausibility"] if cfg.has_section("plausibility") else {}
    rate = float(pl.get("max_rate_per_hour", 1.5))
    tol = float(pl.get("tolerance", 0.3))
    need = int(pl.get("reanchor_after", 3))
    best = candidates[0]
    hist = dict(hist or {})
    last = hist.get("trusted")
    if not last:
        # never trust a single reading: wait for a second one that agrees
        prev = [p for p in hist.get("pending", []) if now - p["time"] < 6 * 3600]
        if good and prev:
            a = prev[-1]
            lo, hi = _window(a["reading"], (now - a["time"]) / 3600.0, rate, tol)
            if lo <= best["reading"] <= hi:
                hist["pending"] = []
                return best, "first", hist
        hist["pending"] = [{"reading": best["reading"], "time": now}] if good else prev
        return best, "unconfirmed", hist
    hours = (now - last["time"]) / 3600.0
    lo, hi = _window(last["reading"], hours, rate, tol)
    for c in candidates:
        if c["cost"] > best["cost"] + MAX_EXTRA_COST:
            break
        if lo <= c["reading"] <= hi:
            hist["pending"] = []
            return c, ("ok" if c is best else "corrected"), hist
    # nothing fits the remembered value. Are recent rejected readings
    # consistent with each other? Then the remembered value was the mistake.
    pending = [p for p in hist.get("pending", []) if now - p["time"] < 6 * 3600]
    if not good:   # an unclear photo says nothing about the remembered value
        hist["pending"] = pending
        return best, "implausible", hist
    pending.append({"reading": best["reading"], "time": now})
    pending = pending[-need:]
    hist["pending"] = pending
    if len(pending) >= need and pending[-1]["time"] - pending[0]["time"] >= 90 * 60:
        consistent = all(
            _window(a["reading"], (b["time"] - a["time"]) / 3600.0, rate, tol)[0]
            <= b["reading"] <=
            _window(a["reading"], (b["time"] - a["time"]) / 3600.0, rate, tol)[1]
            for a, b in zip(pending, pending[1:]))
        if consistent:
            hist["pending"] = []
            return best, "reanchored", hist
    return best, "implausible", hist


def confidence_from(residuals, spreads):
    """high / medium / low for one reading.

    Dials 1-3 only decide a whole digit, and each is cross-checked against the
    dial to its right (cross_check_error, in digits). That check is what
    matters for them, so their angle_spread (how much the 4 measurements of one
    pointer disagree, in degrees) only has a loose sanity limit.
    Dial 4 gives the decimal and has nothing to check it against, so its
    angle_spread keeps the strict limit: about 1 degree on a clean photo,
    above 3 the pointer was not seen cleanly (glare, blur)."""
    worst_res = max(residuals[:3])
    spread_123 = max(spreads[:3])
    spread_4 = spreads[3]
    if worst_res <= 0.30 and spread_123 <= 6 and spread_4 <= 2:
        return "high"
    if worst_res <= 0.45 and spread_123 <= 10 and spread_4 <= 3:
        return "medium"
    return "low"


# --------------------------------------------------------------------------- debug
def draw_debug(img, dials, angles, positions, blobs, reading, conf, path):
    dbg = img.copy()
    for i, ((cx, cy, r), a, p, blob) in enumerate(zip(dials, angles, positions, blobs)):
        if blob is not None:
            sel, (y0, x0) = blob
            ys, xs = np.where(sel)
            dbg[ys + y0, xs + x0] = (0.4 * dbg[ys + y0, xs + x0] + (0, 0, 150)).astype(np.uint8)
        cv2.circle(dbg, (int(cx), int(cy)), int(r), (255, 120, 0), 1)
        if a is not None:
            x2 = int(cx + 0.95 * r * math.sin(math.radians(a)))
            y2 = int(cy - 0.95 * r * math.cos(math.radians(a)))
            cv2.line(dbg, (int(cx), int(cy)), (x2, y2), (0, 255, 255), 2)
            cv2.putText(dbg, f"{p:.2f}", (int(cx - r * 0.5), int(cy - r - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        cv2.putText(dbg, f"D{i + 1}", (int(cx - 12), int(cy + r + 18)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 120, 0), 1)
    label = f"{reading}  ({conf})" if reading is not None else "NOT READABLE"
    cv2.putText(dbg, label, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4)
    cv2.putText(dbg, label, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)
    cv2.imwrite(path, dbg)


# --------------------------------------------------------------------------- main step
def parse_positions(text):
    text = text.strip()
    if not text:
        return None
    out = []
    for part in text.split(";"):
        x, y, r = [float(v) for v in part.split(",")]
        out.append((x, y, r))
    if len(out) != 4:
        raise ValueError("dials.positions needs 4 'x,y,r' entries separated by ';'")
    return out


def calibration_path(cfg):
    return os.path.join(HERE, cfg["run"].get("calibration_file", "calibration.json"))


def load_calibration(cfg):
    try:
        with open(calibration_path(cfg)) as f:
            return [tuple(d) for d in json.load(f)["dials"]]
    except (OSError, ValueError, KeyError):
        return None


def save_calibration(cfg, dials):
    with open(calibration_path(cfg), "w") as f:
        json.dump({"saved": datetime.now().astimezone().isoformat(timespec="seconds"),
                   "dials": [[round(x, 1), round(y, 1), round(r, 1)] for x, y, r in dials]},
                  f, indent=2)


def locate_dials(cfg, gray, recalibrate=False):
    """Fixed positions from config > saved calibration (fine-tuned) > auto-detect."""
    fixed = parse_positions(cfg["dials"]["positions"])
    if fixed:
        return fixed, "config"
    saved = None if recalibrate else load_calibration(cfg)
    if saved:
        return refine_dials(gray, saved), "calibration"
    found = find_dials(gray)
    if found:
        found = refine_dials(gray, found)   # sharpen the centres locally
    return found, "auto"


def read_meter(cfg, image_path=None, recalibrate=False, use_history=None):
    if use_history is None:
        use_history = not image_path   # test files never change the history
    img = fetch_image(cfg, image_path)
    if not image_path:   # keep a copy of the original camera image for troubleshooting
        cv2.imwrite(os.path.join(HERE, cfg["run"].get("last_image", "last_image.jpg")), img)
    img = rotate(img, float(cfg["camera"]["rotate_degrees"]))
    img = remove_overlay(img)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray_n = normalize(gray)               # contrast-stretched copy for finding dials

    directions = [d.strip().lower() for d in cfg["dials"]["directions"].split(",")]
    offsets = [float(v) for v in cfg["dials"]["angle_offsets"].split(",")]
    dark_fraction = float(cfg["dials"]["dark_fraction"])
    decimals = int(cfg["reading"]["decimals"])

    dials, dial_source = locate_dials(cfg, gray_n, recalibrate)
    result = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "image_readable": False,
        "reading": 0,
        "confidence": "low",
        "dials": [],
    }
    debug_path = os.path.join(HERE, cfg["run"]["debug_image"])
    if not dials:
        result["error"] = "could not find the 4 dials"
        cv2.imwrite(debug_path, img)
        return result

    angles, spreads, blobs, positions = [], [], [], []
    for (cx, cy, r), d, off in zip(dials, directions, offsets):
        a, spread, blob = pointer_angle(gray, cx, cy, r, dark_fraction)
        if a is not None:
            a = (a + off) % 360
        angles.append(a)
        spreads.append(spread)
        blobs.append(blob)
        positions.append(None if a is None else angle_to_position(a, d))

    if any(p is None for p in positions):
        result["error"] = "pointer not found on dial(s) " + ", ".join(
            str(i + 1) for i, p in enumerate(positions) if p is None)
        draw_debug(img, dials, angles, [p or 0 for p in positions], blobs, None, "low", debug_path)
        return result

    candidates = combine_candidates(positions, decimals)
    plaus, hist = None, None
    use_history = use_history and cfg["plausibility"].getboolean("enabled")
    if use_history:
        hist_before = load_history(cfg)
        now = time.time()
        good = confidence_from(candidates[0]["residuals"], spreads) != "low"
        chosen, plaus, hist = check_plausible(cfg, candidates, now, hist_before, good)
        if plaus not in ("implausible", "unconfirmed") and \
                confidence_from(chosen["residuals"], spreads) != "low":
            prev = (hist_before.get("trusted") or {}).get("reading")
            if plaus in ("reanchored", "first") or prev is None:
                value = chosen["reading"]
            else:
                value = max(prev, chosen["reading"])   # never move the trusted value down
            hist["trusted"] = {"reading": value, "time": now,
                               "at": datetime.now().astimezone().isoformat(timespec="seconds")}
        save_history(cfg, hist)
    else:
        chosen = candidates[0]
    reading, digits, residuals = chosen["reading"], chosen["digits"], chosen["residuals"]
    flips, positions = chosen["flips"], chosen["positions"]
    angles = [(a + 180 * f) % 360 for a, f in zip(angles, flips)]
    conf = confidence_from(residuals, spreads)
    if (any(flips) or plaus in ("corrected", "reanchored")) and conf == "high":
        conf = "medium"   # a correction was needed: trust it a little less
    if plaus == "unconfirmed":
        conf = "low"
        result["error"] = ("first reading after a fresh start: waiting for the next "
                           "reading to confirm it")
    if plaus == "implausible":
        conf = "low"
        last = hist_before["trusted"]
        result["error"] = (f"implausible: {reading} vs last trusted reading "
                           f"{last['reading']} at {last.get('at', '?')}")
    result.update({
        "image_readable": True,
        "reading": reading,
        "confidence": conf,
        "dials": [
            {"dial": i + 1, "direction": directions[i], "angle": round(angles[i], 1),
             "position": round(positions[i], 2), "digit": digits[i],
             "cross_check_error": round(residuals[i], 2), "angle_spread": round(spreads[i], 1),
             "tip_corrected": bool(flips[i])}
            for i in range(4)
        ],
        "plausibility": plaus or "off",
        "dial_positions": [{"x": round(x), "y": round(y), "r": round(r)} for x, y, r in dials],
        "dial_source": dial_source,
    })
    # remember where the dials are after the first good automatic detection
    if dial_source == "auto" and conf == "high":
        save_calibration(cfg, dials)
        result["calibration_saved"] = True
    draw_debug(img, dials, angles, positions, blobs, reading, conf, debug_path)
    return result


# --------------------------------------------------------------------------- output
def publish_mqtt(cfg, payload):
    import paho.mqtt.client as mqtt
    m = cfg["mqtt"]
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=m["client_id"])
    except AttributeError:  # paho-mqtt 1.x
        client = mqtt.Client(client_id=m["client_id"])
    if m["username"]:
        client.username_pw_set(m["username"], m["password"])
    client.connect(m["host"], int(m["port"]), keepalive=30)
    client.loop_start()
    info = client.publish(m["topic"], json.dumps(payload), qos=1, retain=False)
    info.wait_for_publish(timeout=10)
    client.loop_stop()
    client.disconnect()


def save_state(cfg, payload):
    path = os.path.join(HERE, cfg["run"]["state_file"])
    with open(path, "w") as f:
        json.dump(payload, f, indent=2)


def run_once(cfg, image_path=None, use_mqtt=True, recalibrate=False):
    try:
        result = read_meter(cfg, image_path, recalibrate)
    except Exception as e:  # network errors etc. - report, keep running
        result = {"timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                  "image_readable": False, "reading": 0, "confidence": "low",
                  "error": f"{type(e).__name__}: {e}"}
    print(json.dumps(result, indent=None if use_mqtt else 2), flush=True)
    save_state(cfg, result)
    if use_mqtt and cfg["mqtt"].getboolean("enabled"):
        try:
            publish_mqtt(cfg, result)
        except Exception as e:
            print(f"MQTT publish failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return result


def main():
    ap = argparse.ArgumentParser(description="Offline gas meter dial reader")
    ap.add_argument("--config", default=os.path.join(HERE, "meter_reader.ini"))
    ap.add_argument("--once", action="store_true", help="take one reading and exit")
    ap.add_argument("--file", "--image", dest="image", metavar="FILE",
                    help="read this local image file instead of the camera URL")
    ap.add_argument("--no-mqtt", action="store_true", help="do not publish to MQTT")
    ap.add_argument("--calibrate", action="store_true",
                    help="find the dials again (after moving the camera) and save them")
    args = ap.parse_args()

    cfg = load_config(args.config)
    if args.once or args.image or args.calibrate:
        run_once(cfg, args.image, use_mqtt=not (args.no_mqtt or args.calibrate),
                 recalibrate=args.calibrate)
        return
    interval = float(cfg["run"]["interval_minutes"]) * 60
    retry_wait = float(cfg["run"]["retry_minutes"]) * 60
    retries = int(cfg["run"]["retries"])
    while True:
        result = run_once(cfg, use_mqtt=not args.no_mqtt)
        # a failed reading is retried a few minutes later (same hour), so one
        # bad photo doesn't leave a gap
        for _ in range(retries):
            if result.get("image_readable") and result.get("confidence") != "low":
                break
            time.sleep(retry_wait)
            result = run_once(cfg, use_mqtt=not args.no_mqtt)
        # wait until the next clock-aligned slot (with 60 minutes: every full
        # hour, e.g. 10:00, 11:00) so readings line up with Home Assistant's
        # hourly statistics
        now = time.time()
        offset = datetime.now().astimezone().utcoffset().total_seconds()
        next_slot = (math.floor((now + offset) / interval) + 1) * interval - offset
        time.sleep(max(5, next_slot - now + 2))


if __name__ == "__main__":
    main()
