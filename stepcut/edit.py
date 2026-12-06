"""Edit model: log.json + events.jsonl + edit.yaml -> an edit plan (segments, captions,
zoom windows, cards), plus SRT / FCPXML exports.

log.json and events.jsonl are never changed. All edit decisions live in edit.yaml:

  global: {wait, speed, keep, auto_wait, min_wait, min_caption, zoom: {...}, intro: {...},
           outro: {...}, subtitles: {...}, style, mosaic: [...], crf, poster_at}
  steps:  {<step id>: {caption, caption_at, caption_pos, drop, trim_head, trim_tail, speed, zoom,
                       wait, wait_speed, keep, cuts, from}}
  order:  [step ids]  scene order in the video (the rest follow as recorded)

A scenario step may carry `edit: {...}`; it becomes that step's starting override here.
`mosaic: [{box: [x, y, w, h], steps: [ids]}]` pixelates a box of the recorded picture
(pixels, before zoom) during those steps, or the whole video without `steps`.
"""
from __future__ import annotations

import copy
import json
import re
import subprocess
from fractions import Fraction
from pathlib import Path
from xml.sax.saxutils import quoteattr

import imageio_ffmpeg
import yaml
from . import yamlio

from . import events as evlib
from .sync import measure

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

DEFAULT_GLOBAL = {
    "wait": "speed", "speed": 8, "keep": 0.4, "auto_wait": 2.0, "min_wait": 1.2, "min_caption": 1.8,
    "lead": 0.4, "tail": 0.5,
    "zoom": {"enabled": True, "scale": 1.35, "on": ["click", "type", "upload"],
             "before": 0.55, "after": 0.7, "ramp": 0.35},
    "subtitles": {"burn": True, "font": "Malgun Gothic", "size": 46, "margin": 54},
    "intro": {"enabled": True, "seconds": 2.6},
    "outro": {"enabled": True, "seconds": 2.6},
}


# ---------------------------------------------------------------- files
def probe(video: Path) -> dict:
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(video)], capture_output=True, text=True,
                         encoding="utf-8", errors="replace").stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0
    v = re.search(r"Video: .*?, (\d{3,5})x(\d{3,5}).*?, ([\d.]+) (?:fps|tbr)", out)
    w, h, fps = (int(v[1]), int(v[2]), float(v[3])) if v else (1920, 1080, 60.0)
    known = {23.98: Fraction(1001, 24000), 29.97: Fraction(1001, 30000), 59.94: Fraction(1001, 60000)}
    frame = next((fd for k, fd in known.items() if abs(fps - k) < 0.01), Fraction(1, round(fps)))
    return {"duration": dur, "width": w, "height": h, "frame": frame, "fps": 1 / frame}


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def default_edit(run_dir: Path) -> dict:
    """Initial edit.yaml: scenario `edit:` defaults + titles from brief.yaml."""
    cfg = yamlio.loads((run_dir / "scenario.yaml").read_text(encoding="utf-8"))
    g = {k: v for k, v in (cfg.get("edit") or {}).items() if k not in ("lead_in",)}
    if cfg.get("mosaic"):
        g.setdefault("mosaic", cfg["mosaic"])
    brief_p = run_dir / "brief.yaml"
    brief = yamlio.loads(brief_p.read_text(encoding="utf-8")) if brief_p.exists() else {}
    title = brief.get("title") or cfg["project"]
    tagline = brief.get("tagline", "")
    g.setdefault("intro", {}).update({k: v for k, v in {"title": title, "subtitle": tagline}.items()
                                      if k not in g["intro"]})
    g.setdefault("outro", {}).update({k: v for k, v in {"title": title, "lines": brief.get("links", [])}.items()
                                      if k not in g["outro"]})
    steps = {st["id"]: dict(st["edit"]) for st in cfg.get("steps", []) if st.get("id") and st.get("edit")}
    return {"global": g, "steps": steps}


def load_edit(run_dir: Path) -> dict:
    p = run_dir / "edit.yaml"
    if not p.exists():
        save_edit(run_dir, default_edit(run_dir))
    data = yamlio.loads(p.read_text(encoding="utf-8")) or {}
    data.setdefault("global", {})
    data.setdefault("steps", {})
    return data


def save_edit(run_dir: Path, data: dict) -> None:
    (run_dir / "edit.yaml").write_text(
        "# StepCut edit decisions. log.json / events.jsonl stay untouched; render rebuilds from these.\n"
        + yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def load_run(run_dir: Path) -> dict:
    run_dir = Path(run_dir).resolve()
    log = json.loads((run_dir / "log.json").read_text(encoding="utf-8"))
    brief_p = run_dir / "brief.yaml"
    return {
        "dir": run_dir, "log": log,
        "events": evlib.load(run_dir / "events.jsonl"),
        "edit": load_edit(run_dir),
        "brief": yamlio.loads(brief_p.read_text(encoding="utf-8")) if brief_p.exists() else {},
        "video": Path(log["video"]),
    }


def get_sync(run: dict, info: dict) -> dict:
    p = run["dir"] / "sync.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    s = measure(run["video"], run["log"], float(info["fps"]))
    p.write_text(json.dumps(s, indent=2), encoding="utf-8")
    return s


# ---------------------------------------------------------------- plan
def output_order(ids: list[str], order: list | None) -> list[str]:
    """Steps in the order they appear in the video: `order` first, then the rest as recorded."""
    known = set(ids)
    head = list(dict.fromkeys(str(x) for x in (order or []) if str(x) in known))
    return head + [i for i in ids if i not in head]


def _source(run: dict, info: dict, g: dict) -> dict:
    """One recording as footage: its clock (log -> video), steps on the video clock, usable span."""
    log = run["log"]
    sync = get_sync(run, info)
    off = float(sync.get("offset_s") or 0.0)
    ss, se = sync.get("sync_start") or {}, sync.get("sync_end") or {}
    if ss.get("video") is not None and se.get("video") is not None and se["logged"] > ss["logged"]:
        o1, o2 = ss["video"] - ss["logged"], se["video"] - se["logged"]

        def at(t: float) -> float:  # log clock -> video clock, linear between the two markers
            return t + o1 + (o2 - o1) * (t - ss["logged"]) / (se["logged"] - ss["logged"])
    else:
        def at(t: float) -> float:
            return t + off
    steps = [dict(s, t_start=at(s["t_start"]), t_end=at(s["t_end"]),
                  t_action_end=at(s.get("t_action_end", s["t_end"])),
                  t_checked=at(s.get("t_checked", s["t_end"]))) for s in log["steps"]]
    dur = info["duration"] or 1e9
    lo = steps[0]["t_start"] - float(g["lead"])
    if log.get("sync_start") is not None:
        lo = max(lo, at(log["sync_start"]) + 0.15)
    hi = steps[-1]["t_end"] + float(g["tail"])
    if log.get("sync_end") is not None:
        hi = min(hi, at(log["sync_end"]) - 0.05)
    return {"run": run, "info": info, "sync": sync, "off": off, "at": at, "steps": steps,
            "index": {s["id"]: i for i, s in enumerate(steps)}, "lo": max(0.0, lo), "hi": min(hi, dur),
            "fps": float(info["fps"]), "cap": log.get("capture_size") or [info["width"], info["height"]]}


def borrowed_run(run_dir: Path, ref: str) -> Path:
    """Folder of another recording named in a step's `from:` (run id like Project/20261205-120000)."""
    from .core import RUNS
    d = (RUNS / str(ref)).resolve()
    if RUNS.resolve() not in d.parents or not (d / "log.json").exists():
        raise FileNotFoundError(f"from: no recording '{ref}' (use list_runs)")
    return d


def plan(run: dict, info: dict) -> dict:
    log, ed = run["log"], run["edit"]
    g = _deep_merge(DEFAULT_GLOBAL, ed.get("global"))
    over = ed.get("steps") or {}
    fps = float(info["fps"])
    main = _source(run, info, g)
    sync, off = main["sync"], main["off"]
    steps = main["steps"]  # this recording's steps (captions, features and markers follow these ids)
    srcs = [main]
    src_of: dict[str, int] = {}

    def src_index(ref: str | None) -> int:
        """Index in srcs of a recording (None / "" = this one), loading it the first time."""
        if not ref:
            return 0
        d = borrowed_run(run["dir"], ref)
        k = next((i for i, x in enumerate(srcs) if x["run"]["dir"] == d), None)
        if k is None:
            other = load_run(d)
            srcs.append(_source(other, probe(other["video"]), g))
            k = len(srcs) - 1
        return k

    def source_for(sid: str) -> int:
        """Index in srcs of the recording a step's footage comes from (steps.<id>.from)."""
        if sid in src_of:
            return src_of[sid]
        ref = (over.get(sid) or {}).get("from")
        k = src_index(ref)
        if ref and sid not in srcs[k]["index"]:
            raise ValueError(f"step '{sid}' is not in {ref}")
        src_of[sid] = k
        return k

    def src_step(sid: str) -> dict:
        x = srcs[source_for(sid)]
        return x["steps"][x["index"][sid]]

    raw: list[dict] = []

    def add(a, b, sp, sid, k, clip=None):
        if b - a > 1e-3:
            raw.append({"a": a, "b": b, "speed": sp, "step": sid, "src": k, "clip": clip})

    order = output_order([s["id"] for s in steps], ed.get("order"))
    # clips: a cut list made by hand in the editor ([{in, out, speed?, from?}, ...], source seconds, in
    # video order). It replaces the automatic cut (order, drop, trim, wait, from); captions, zoom and
    # coverage still follow the steps, found by where each piece sits in its recording.
    clips = ed.get("clips") or []
    for ci, c in enumerate(clips):
        k = src_index(c.get("from"))
        x = srcs[k]
        a = max(0.0, float(c["in"]))
        b = min(float(c["out"]), x["info"]["duration"] or 1e9)
        sp = float(c.get("speed") or 1.0)
        last = None
        for i, st in enumerate(x["steps"]):
            s0 = st["t_start"] if i else -1e9
            s1 = x["steps"][i + 1]["t_start"] if i + 1 < len(x["steps"]) else 1e9
            p0, p1 = max(a, s0), min(b, s1)
            if p1 <= p0:
                continue
            sid = st["id"] if st["id"] in main["index"] else (last or steps[0]["id"])
            last = sid
            src_of.setdefault(sid, k)
            add(p0, p1, sp, sid, k, ci)
    for sid in ([] if clips else order):
        o = over.get(sid) or {}
        if o.get("drop"):
            continue
        k = source_for(sid)
        x = srcs[k]
        i = x["index"][sid]
        s = x["steps"][i]
        # a step covers its own recording from its start to the next recorded step's start
        a = x["lo"] if i == 0 else s["t_start"]
        b = x["steps"][i + 1]["t_start"] if i + 1 < len(x["steps"]) else x["hi"]
        a += float(o.get("trim_head", 0))
        b -= float(o.get("trim_tail", 0))
        if b <= a:
            continue
        if o.get("speed"):
            # cuts: [[from, to], ...] seconds from the step's start, left out of the video (a long step shown in parts)
            cur = a
            for c0, c1 in sorted(o.get("cuts") or []):
                add(cur, min(b, s["t_start"] + float(c0)), float(o["speed"]), sid, k)
                cur = max(cur, s["t_start"] + float(c1))
            add(cur, b, float(o["speed"]), sid, k)
            continue
        act, chk = s["t_action_end"], s["t_checked"]
        w_mode, w_speed = o.get("wait", g["wait"]), float(o.get("wait_speed", g["speed"]))
        keep = float(o.get("keep", g["keep"]))
        waits = []
        if s["kind"] == "wait":
            waits.append((max(a, s["t_start"]), min(b, chk)))
        elif chk - act > float(g["auto_wait"]):
            waits.append((max(a, act), min(b, chk)))
        cur = a
        for wa, wb in waits:
            if wb <= wa:
                continue
            add(cur, wa, 1.0, sid, k)
            if wb - wa < float(g["min_wait"]):
                add(wa, wb, 1.0, sid, k)
            elif w_mode == "cut" and wb - wa > 2 * keep + 0.2:
                add(wa, wa + keep, 1.0, sid, k)
                add(wb - keep, wb, 1.0, sid, k)
            elif w_mode == "cut":
                add(wa, wb, 1.0, sid, k)
            else:
                add(wa, wb, w_speed, sid, k)
            cur = wb
        add(cur, b, 1.0, sid, k)

    segs, out = [], 0
    step_out: dict[str, list[int]] = {}
    # Scene cuts (output frames): source time jumps between two steps (drop, trim, reorder, another
    # recording). A wait cut inside one step stays on the same picture, so it is not a scene cut.
    cuts: list[int] = []
    prev: tuple[int, int, str] | None = None  # source, end frame and step of the last kept piece
    for r in raw:
        k = r["src"]
        sf = srcs[k]["fps"]
        fi, fo = round(r["a"] * sf), round(r["b"] * sf)
        if fo <= fi:
            continue
        if prev and (prev[0] != k or prev[1] != fi) and prev[2] != r["step"]:
            cuts.append(out)
        prev = (k, fo, r["step"])

        def odur(f0, f1, sp=r["speed"], sf=sf):  # output frames for source frames f0..f1
            return max(1, round((f1 - f0) * fps / sf / sp))
        # pieces that touch become one segment, but two hand-made clips stay two (a blade cut stays)
        if (segs and segs[-1]["src"] == k and segs[-1]["speed"] == r["speed"] and segs[-1]["src_out"] == fi
                and segs[-1].get("clip") == r["clip"]):
            segs[-1]["src_out"] = fo
            segs[-1]["out_dur"] = odur(segs[-1]["src_in"], fo)
        else:
            segs.append({"src": k, "src_in": fi, "src_out": fo, "speed": r["speed"], "clip": r["clip"],
                         "out_in": out, "out_dur": odur(fi, fo),
                         "kind": "wait" if r["speed"] != 1.0 else "show"})
        out = segs[-1]["out_in"] + segs[-1]["out_dur"]
        dur_f = odur(fi, fo)
        rng = step_out.setdefault(r["step"], [out - dur_f, out])
        rng[1] = out
    total = out

    def to_out(t_src: float, k: int = 0) -> float | None:
        f = t_src * srcs[k]["fps"]
        for s in segs:
            if s["src"] == k and s["src_in"] <= f < s["src_out"]:
                d = (f - s["src_in"]) / s["speed"]
                if srcs[k]["fps"] != fps:
                    d *= fps / srcs[k]["fps"]
                return float((s["out_in"] + d) / fps)
        return None

    by_id = {s["id"]: s for s in steps}
    shown = [by_id[sid] for sid in sorted(step_out, key=lambda i: step_out[i][0])]

    # captions + markers (main-relative frames)
    captions, markers = [], []
    min_cap = round(float(g["min_caption"]) * fps)
    # Steps whose result appears on click: the caption starts just before the click, not while
    # the cursor is still travelling there (default per action, override with caption_at).
    caption_at_default = {"click": "action", "select": "action", "upload": "action"}
    cap_start: dict[str, int] = {}
    for s in shown:
        a, b = step_out[s["id"]]
        mode = (over.get(s["id"]) or {}).get("caption_at") or caption_at_default.get(s["do"], "start")
        if mode == "action":
            t = to_out(src_step(s["id"])["t_action_end"] - float(g.get("caption_lead", 0.25)), source_for(s["id"]))
            if t is not None:
                a = min(max(a, round(t * fps)), b - 1)
        cap_start[s["id"]] = a
    def _text(s):
        return (over.get(s["id"]) or {}).get("caption", s.get("caption", ""))
    # only captioned steps end the caption before them; a step without one keeps it up
    starts = sorted(cap_start[s["id"]] for s in shown if _text(s))
    shown_steps = shown
    for i, s in enumerate(shown_steps):
        a, b = cap_start[s["id"]], step_out[s["id"]][1]
        text = _text(s)
        if text:  # also cover the caption-less steps right after it
            for t in shown_steps[i + 1:]:
                if _text(t):
                    break
                b = step_out[t["id"]][1]
        markers.append({"frame": step_out[s["id"]][0], "name": s["id"], "note": text,
                        "color": "Blue" if src_step(s["id"]).get("ok", True) else "Red"})
        if text:
            nxt = min([x for x in starts if x > a] + [total])
            cap = {"start": a, "end": max(b, min(a + min_cap, nxt)), "text": text, "step": s["id"]}
            # caption_pos: [x, y] as parts of the picture, the caption's bottom centre sits there
            pos = (over.get(s["id"]) or {}).get("caption_pos") or (g.get("subtitles") or {}).get("pos")
            if pos:
                cap["pos"] = [float(pos[0]), float(pos[1])]
            captions.append(cap)
    # keep the previous caption up while the cursor travels to the next click (no blank gap)
    hold_gap = round(float(g.get("caption_hold_gap", 3.0)) * fps)
    for c, n in zip(captions, captions[1:]):
        if 0 < n["start"] - c["end"] <= hold_gap:
            c["end"] = n["start"]

    # zoom windows on clicks (output seconds)
    zooms = []
    zc = g["zoom"]
    cap = main["cap"]
    sx, sy = info["width"] / max(1, cap[0]), info["height"] / max(1, cap[1])

    def src_events():
        """Driver events of the footage actually used, with output time and output-pixel scale."""
        for k, x in enumerate(srcs):
            kx, ky = info["width"] / max(1, x["cap"][0]), info["height"] / max(1, x["cap"][1])
            for ev in x["run"]["events"]:
                if ev.get("src") != "driver" or not ev.get("px"):
                    continue
                sid = ev.get("step")
                # this recording's events, except for steps whose footage comes from elsewhere
                if (src_of.get(sid, 0) if sid in by_id else 0) != k:
                    continue
                yield ev, to_out(x["at"](ev["t"]), k), kx, ky
    if zc.get("enabled", True):
        for ev, t, sx, sy in src_events():
            if ev.get("type") not in zc["on"]:
                continue
            o = over.get(ev.get("step"), {}) or {}
            if o.get("zoom") is False:
                continue
            if t is None:
                continue
            scale = float(o["zoom"]) if isinstance(o.get("zoom"), (int, float)) and o["zoom"] is not True else float(zc["scale"])
            # A zoom stays inside its own shot: it starts from the full picture after a cut, and one
            # that would run past the next cut is held up to it ("cut": no ramp down).
            f = t * fps + 1e-6
            lo_cut = max([c for c in cuts if c <= f], default=0)
            hi_cut = min([c for c in cuts if c > f], default=None)
            za, zb = max(lo_cut / fps, t - zc["before"]), t + zc["after"]
            held = hi_cut is not None and zb > (hi_cut - 0.5) / fps
            if held:
                zb = (hi_cut - 0.5) / fps  # between the last frame of this shot and the first of the next
            zooms.append({"t": round(t, 3), "x": ev["px"][0] * sx, "y": ev["px"][1] * sy, "scale": scale,
                          "step": ev.get("step"), "a": za, "b": zb, "cut": held, "shot": lo_cut})
    # focus: a step-long zoom on one place (driver event "focus"); click zooms inside it are dropped
    focus_groups: list[dict] = []
    for ev, t, sx, sy in src_events():
        if ev.get("type") != "focus":
            continue
        rng = step_out.get(ev.get("step"))
        if not rng or t is None:
            continue
        za, zb = max(t, rng[0] / fps), rng[1] / fps
        hi_cut = min([c for c in cuts if c > za * fps + 1e-6], default=None)
        held = hi_cut is not None and zb >= (hi_cut - 0.5) / fps
        if held:
            zb = (hi_cut - 0.5) / fps
        pt = {"t": round(za, 3), "x": ev["px"][0] * sx, "y": ev["px"][1] * sy}
        focus_groups.append({"a": za, "b": zb, "scale": float(ev.get("scale", 1.5)), "points": [pt],
                             "cut": held, "shot": None, "focus": True})
    merged: list[dict] = []
    for fg in focus_groups:  # focus steps close together pan from one point to the next (no out-and-in)
        if merged and fg["a"] - merged[-1]["b"] < 2.0 and not merged[-1]["cut"]:
            m = merged[-1]
            m["b"], m["cut"], m["scale"] = fg["b"], fg["cut"], max(m["scale"], fg["scale"])
            m["points"] += fg["points"]
        else:
            merged.append(fg)
    focus_groups = merged
    if focus_groups:
        zooms = [z for z in zooms if not any(fg["a"] - zc["after"] < z["t"] < fg["b"] + zc["before"]
                                             for fg in focus_groups)]

    # merge overlapping windows into groups (pan between points inside a group)
    groups: list[dict] = []
    for z in zooms:
        if groups and z["a"] <= groups[-1]["b"] and z["shot"] == groups[-1]["shot"]:
            gp = groups[-1]
            gp["b"] = max(gp["b"], z["b"])
            gp["cut"] = gp["cut"] or z["cut"]
            gp["points"].append(z)
            gp["scale"] = max(gp["scale"], z["scale"])
        else:
            groups.append({"a": z["a"], "b": z["b"], "scale": z["scale"], "points": [z],
                           "cut": z["cut"], "shot": z["shot"]})
    groups = sorted(groups + focus_groups, key=lambda gp: gp["a"])
    for gp, nxt in zip(groups, groups[1:]):  # never two zooms at once
        if gp["b"] > nxt["a"]:
            gp["b"] = nxt["a"]
    groups = [gp for gp in groups if gp["b"] - gp["a"] > 0.05]
    for gp in groups:
        gp["b"] = min(gp["b"], total / fps)

    # mosaic boxes (output seconds of the main part)
    mosaics = []
    sx, sy = info["width"] / max(1, cap[0]), info["height"] / max(1, cap[1])
    for m in g.get("mosaic") or []:
        box = [round(v * (sx if i % 2 == 0 else sy)) for i, v in enumerate(m["box"])]
        if m.get("steps"):
            rngs = [step_out[sid] for sid in m["steps"] if sid in step_out]
            spans = [(r[0] / fps, r[1] / fps) for r in rngs]
        else:
            spans = [(0.0, total / fps)]
        for a_, b_ in spans:
            mosaics.append({"box": box, "a": round(a_, 3), "b": round(b_, 3)})

    # feature coverage (output seconds)
    feats: dict[str, dict] = {}
    for s in steps:
        f = s.get("feature")
        if not f:
            continue
        rng = step_out.get(s["id"])
        shown = (rng[1] - rng[0]) / fps if rng else 0.0
        cur = feats.setdefault(f, {"feature": f, "seconds": 0.0, "at": None, "steps": []})
        cur["seconds"] = round(cur["seconds"] + shown, 2)
        cur["steps"].append(s["id"])
        if rng and cur["at"] is None and shown > 0:
            cur["at"] = round(rng[0] / fps, 2)
        if rng and not src_step(s["id"]).get("ok", True):
            cur["failed"] = True

    intro = g["intro"] if g["intro"].get("enabled", True) else None
    outro = g["outro"] if g["outro"].get("enabled", True) else None
    intro_s = float(intro["seconds"]) if intro else 0.0
    return {
        "global": g, "sync": sync, "offset_s": off,
        "sources": [{"run": str(x["run"]["dir"]), "video": str(x["run"]["video"]), "width": x["info"]["width"],
                     "height": x["info"]["height"], "fps": x["fps"], "frame": x["info"]["frame"]} for x in srcs],
        "order": order, "clips": bool(clips), "taken_from": {sid: srcs[k]["run"]["dir"].parent.name + "/" + srcs[k]["run"]["dir"].name
                                       for sid, k in src_of.items() if k},
        "failed_shown": [sid for sid in step_out if not src_step(sid).get("ok", True)],
        "segments": segs, "markers": markers, "captions": captions, "zoom_groups": groups, "mosaics": mosaics,
        "features": list(feats.values()), "step_out": step_out,
        "total_frames": total, "main_seconds": round(total / fps, 3),
        "intro": intro, "outro": outro, "intro_seconds": intro_s,
        "final_seconds": round(intro_s + total / fps + (float(outro["seconds"]) if outro else 0.0), 2),
    }


# ---------------------------------------------------------------- exports
def _srt_time(sec: float) -> str:
    ms = round(sec * 1000)
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(captions: list[dict], frame: Fraction, path: Path, shift: float = 0.0) -> None:
    lines = []
    for i, c in enumerate(captions, 1):
        a, b = float(c["start"] * frame) + shift, float(c["end"] * frame) + shift
        lines += [str(i), f"{_srt_time(a)} --> {_srt_time(b)}", c["text"], ""]
    path.write_text("\n".join(lines), encoding="utf-8-sig")


def _t(frames: int, frame: Fraction) -> str:
    v = frames * frame
    return f"{v.numerator}/{v.denominator}s" if v.denominator != 1 else f"{v.numerator}s"


def write_fcpxml(pl: dict, info: dict, video: Path, name: str, path: Path) -> None:
    """Main part only (cuts, speed-ups, markers). Zoom and cards are in the MP4 render."""
    fr = info["frame"]
    srcs = pl.get("sources") or [{"video": str(video), "frame": fr, "fps": info["fps"]}]
    src_fr = [Fraction(x["frame"]) if not isinstance(x["frame"], Fraction) else x["frame"] for x in srcs]
    clips = []
    for i, s in enumerate(pl["segments"]):
        k = s.get("src", 0)
        sfr = src_fr[k]
        inner = []
        for m in pl["markers"]:
            if s["out_in"] <= m["frame"] < s["out_in"] + s["out_dur"]:
                src = s["src_in"] + round((m["frame"] - s["out_in"]) * s["speed"] * fr / sfr)
                inner.append(f'        <marker start="{_t(src, sfr)}" duration="{_t(1, sfr)}" '
                             f'value={quoteattr(m["name"])} note={quoteattr(m["note"])}/>')
        if s["speed"] != 1.0:
            inner.insert(0, "        <timeMap>\n"
                         f'          <timept time="0s" value="{_t(s["src_in"], sfr)}" interp="linear"/>\n'
                         f'          <timept time="{_t(s["out_dur"], fr)}" value="{_t(s["src_out"], sfr)}" interp="linear"/>\n'
                         "        </timeMap>")
        clip_name = quoteattr("%02d_%s" % (i + 1, s["kind"]))
        clips.append(f'      <asset-clip ref="a{k}" name={clip_name} offset="{_t(s["out_in"], fr)}" '
                     f'start="{_t(s["src_in"], sfr)}" duration="{_t(s["out_dur"], fr)}" tcFormat="NDF">\n'
                     + "\n".join(inner) + ("\n" if inner else "") + "      </asset-clip>")
    fd = f"{fr.numerator}/{fr.denominator}s"
    assets = []
    for k, x in enumerate(srcs):
        v = Path(x["video"])
        vi = info if k == 0 else probe(v)
        frames_n = round(vi["duration"] * vi["fps"])
        assets.append(f'    <asset id="a{k}" name={quoteattr(v.stem)} start="0s" duration="{_t(frames_n, src_fr[k])}" '
                      f'hasVideo="1" hasAudio="0" format="r1">\n'
                      f'      <media-rep kind="original-media" src={quoteattr(v.resolve().as_uri())}/>\n    </asset>')
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r1" frameDuration="{fd}" width="{info['width']}" height="{info['height']}"/>
{chr(10).join(assets)}
  </resources>
  <library>
    <event name="StepCut">
      <project name={quoteattr(name)}>
        <sequence format="r1" duration="{_t(pl['total_frames'], fr)}" tcStart="0s" tcFormat="NDF">
          <spine>
{chr(10).join(clips)}
          </spine>
        </sequence>
      </project>
    </event>
  </library>
</fcpxml>
"""
    path.write_text(xml, encoding="utf-8")


def export_resolve(run_dir: Path) -> dict:
    run = load_run(run_dir)
    info = probe(run["video"])
    pl = plan(run, info)
    name = f"{run['log']['project']} {run['dir'].name}"
    fcpxml, srt = run["dir"] / "timeline.fcpxml", run["dir"] / "timeline_captions.srt"
    write_fcpxml(pl, info, run["video"], name, fcpxml)
    write_srt(pl["captions"], info["frame"], srt)
    return {"fcpxml": str(fcpxml), "srt": str(srt),
            "note": "Resolve: File > Import > Timeline (FCPXML), then drag the SRT onto the timeline. "
                    "Zoom and intro/outro cards exist only in the MP4 render."}
