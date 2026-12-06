"""StepCut MCP server (stdio). Any MCP client (Cursor agent, Claude Code) drives recording
and editing through these tools; nothing here clicks the screen or controls an editor.

Human gates that tools cannot bypass:
  * recording needs `python -m stepcut approve demos/<project>` for the exact scenario text
  * paid steps additionally need `approve --allow-paid`
"""
from __future__ import annotations

import json
import os
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from . import yamlio
from mcp.server.mcpserver import Image, MCPServer

from .core import (RUNS, approval_state, approve, auto_grant, dry_job, job_state, log_err, project_dir, project_dirs,
                   record_job, run_dir, save_proposal, start_job, ui_active)

mcp = MCPServer(
    "stepcut",
    instructions=(
        "StepCut records portfolio demo videos of local projects and edits them from a timestamped step log. "
        "Typical flow: get_project -> write_scenario -> dry_run (fix selectors until every step passes) -> "
        "run_scenario(recorder=screencast, hidden=true) (poll get_job) -> get_run / get_frames -> "
        "set_caption / edit_step / set_global -> render -> check. A hidden screencast of a scenario that "
        "passed dry_run needs no approval; paid steps and real-screen recordings (recorder=screen, desktop "
        "apps) need the human's approval. Captions are polite Korean (~합니다). "
        "Never call paid steps without approval. "
        "Before asking for a new recording, try the edit: set_order changes the scene order, and "
        "edit_step(take_from=...) reuses a step from another take (step_takes lists them)."
    ),
)


def _err(msg: str) -> dict:
    return {"ok": False, "error": msg}


def _safe(fn):
    """Return errors as data so the agent sees the reason (the SDK would hide it)."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as exc:  # noqa: BLE001
            _log(traceback.format_exc())
            return _err(f"{type(exc).__name__}: {exc}")
    return wrapper


_log = log_err


_project_dir = project_dir


_run_dir = run_dir




# ------------------------------------------------------------------ projects
@mcp.tool()
@_safe
def list_projects() -> list[dict]:
    """Projects that have a demos/<project>/ folder, with scenario approval state."""
    out = []
    for d in project_dirs():
        brief = yamlio.loads((d / "brief.yaml").read_text(encoding="utf-8")) if (d / "brief.yaml").exists() else {}
        out.append({"project": d.name, "title": brief.get("title", d.name), "repo": brief.get("repo"),
                    "has_scenario": (d / "scenario.yaml").exists(), **approval_state(d),
                    "mode": "ui" if ui_active() else "agent"})
    return out


@mcp.tool()
@_safe
def get_project(project: str) -> dict:
    """brief.yaml (what the video must show) and scenario.yaml text for a project."""
    d = _project_dir(project)
    read = lambda n: (d / n).read_text(encoding="utf-8") if (d / n).exists() else None  # noqa: E731
    from .refs import list_refs
    refs = list_refs(d.name)
    return {"brief": read("brief.yaml"), "scenario": read("scenario.yaml"), **approval_state(d),
            "references": refs["references"], "style": refs["style"],
            "hint": "Read every reference with view_reference before drafting; follow demos/_style rules."}


@mcp.tool()
@_safe
def get_references(project: str) -> dict:
    """References attached to a project (refs/ + brief.references) and the shared style texts."""
    from .refs import list_refs
    return list_refs(project)


@mcp.tool()
@_safe
def view_reference(project: str, file: str) -> list[Image | str] | dict:
    """Open one reference. Text returns its content; an image returns the image; a video returns
    ~12 sampled frames with timestamps, its length and scene-cut times (for pacing)."""
    from .refs import view_reference as view
    v = view(project, file)
    if v["kind"] == "image":
        return [Image(path=v["images"][0]), f"image {file}"]
    if v["kind"] == "video":
        head = (f"video {file}: {v['seconds']}s, {v['size'][0]}x{v['size'][1]}, "
                f"scene cuts at {v['scene_cuts'][:40]}; frames at " + ", ".join(f"{f['t']}s" for f in v["frames"]))
        return [head] + [Image(path=f["path"]) for f in v["frames"]]
    return v


@mcp.tool()
@_safe
def add_reference(project: str, path: str, use: str = "info", note: str = "") -> dict:
    """Copy a local file the human pointed to into demos/<project>/refs/ and list it in brief.yaml.
    use: pacing | must_look_like | captions | style | info."""
    from .refs import add_reference as add
    return add(project, src=Path(path), use=use, note=note)


@mcp.tool()
@_safe
def set_feature(project: str, feature_id: str, what: str = "", level: str = "must_show",
                how: str | None = None, remove: bool = False) -> dict:
    """Add, update or remove a feature to show in brief.yaml. level: must_show | nice_to_show."""
    d = _project_dir(project)
    p = d / "brief.yaml"
    brief = yamlio.loads(p.read_text(encoding="utf-8")) if p.exists() else {"project": project}
    for lv in ("must_show", "nice_to_show"):
        brief[lv] = [f for f in brief.get(lv, []) or [] if f.get("id") != feature_id]
    if not remove:
        item = {"id": feature_id, "what": what}
        if how:
            item["how"] = how
        brief.setdefault(level, []).append(item)
    p.write_text(yaml.safe_dump(brief, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return {"ok": True, "must_show": [f["id"] for f in brief.get("must_show", [])],
            "nice_to_show": [f["id"] for f in brief.get("nice_to_show", [])]}


@mcp.tool()
@_safe
def write_scenario(project: str, scenario_yaml: str) -> dict:
    """Save a new scenario.yaml (validated). This clears the human approval; run dry_run next."""
    d = _project_dir(project)
    try:
        data = yamlio.loads(scenario_yaml)
        assert isinstance(data, dict) and data.get("steps"), "scenario needs a steps list"
        ids = [s.get("id") for s in data["steps"]]
        assert len(ids) == len(set(ids)), "step ids must be unique"
        for s in data["steps"]:
            from .web import ACTIONS
            assert s.get("do") in ACTIONS, f"bad action in {s.get('id')}: {s.get('do')}"
    except Exception as exc:
        return _err(f"invalid scenario: {exc}")
    p = d / "scenario.yaml"
    if p.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (d / "history").mkdir(exist_ok=True)
        (d / "history" / f"scenario-{stamp}.yaml").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    p.write_text(scenario_yaml, encoding="utf-8")
    return {"ok": True, "steps": len(data["steps"]), **approval_state(d),
            "next": "dry_run until every step passes, then run_scenario(recorder=screencast, hidden=true) "
                    "yourself. Paid steps or the real screen (recorder=screen, desktop:) need the human: "
                    + ("their start already allows the scenario that passes" if auto_grant(d) else
                       "python -m stepcut approve demos/" + d.name)}


# ------------------------------------------------------------------ jobs
@mcp.tool()
@_safe
def get_job(job: str, wait_s: int = 0) -> dict:
    """State of a background job (run_scenario / dry_run): running | done | failed, with its log.
    wait_s (up to 50) waits that long for the job to finish before answering, instead of polling."""
    import time
    deadline = time.monotonic() + max(0, min(int(wait_s or 0), 50))
    st = job_state(job)
    while st.get("state") == "running" and time.monotonic() < deadline:
        time.sleep(1)
        st = job_state(job)
    return st


@mcp.tool()
@_safe
def dry_run(project: str) -> dict:
    """Replay the scenario in an invisible (headless) browser to test selectors.
    Needs no approval and does not touch the human's screen. Returns a job id; poll get_job."""
    return start_job("dry", dry_job, exclusive=False, d=_project_dir(project), headless=True)


@mcp.tool()
@_safe
def run_scenario(project: str, allow_paid: bool = False, recorder: str = "screen", hidden: bool = False) -> dict:
    """Record the scenario (retries failed takes), render a preview and check it.
    recorder: "screen" (ffmpeg screen capture, full screen app) or "screencast" (browser frames;
    with hidden=true the browser is not shown, so the human's screen stays free).
    A hidden screencast (recorder=screencast, hidden=true) of a scenario that passed dry_run needs no
    human approval: dry_run already ran the same steps in a hidden browser. Human approval (stepcut
    approve, the UI's Approve button, or the start button of propose_plan) is still needed for paid
    steps and for recordings that use the real screen (recorder=screen, or a scenario with desktop:).
    Returns a job id; wait with get_job."""
    from .stages import dry_state
    d = _project_dir(project)
    grant = auto_grant(d)
    quiet = recorder == "screencast" and bool(hidden) and not _uses_screen(d)
    if grant or quiet:
        if not dry_state(d)["passed"]:
            return _err("run dry_run on the current scenario until every step passes, then record")
    if grant:  # the human pressed start on the plan: approve what passed the test run, paid only if allowed
        allow_paid = allow_paid and grant["allow_paid"]
        if not approval_state(d)["approved"] or (allow_paid and not approval_state(d).get("allow_paid")):
            approve(d, allow_paid=grant["allow_paid"], by="auto (human start in UI)")
    elif quiet and not allow_paid:
        return start_job("run", record_job, exclusive=True, d=d, allow_paid=False, recorder=recorder, hidden=True)
    elif ui_active() and not approval_state(d)["approved"]:
        return _err("This recording needs the human: paid steps or the real screen. In the StepCut UI they "
                    "start it with the Record button, or with the start button of a plan (propose_plan). "
                    "Tell them it is ready and ask them to press it.")
    st = approval_state(d)
    if not st["approved"]:
        why = "changed since approval" if st.get("stale") else "not approved"
        return _err(f"scenario {why}; paid steps and real-screen recordings need the human. Ask them to run: "
                    f"python -m stepcut approve demos/{d.name}" + (" --allow-paid" if allow_paid else ""))
    if allow_paid and not st.get("allow_paid"):
        return _err(f"paid steps need: python -m stepcut approve demos/{d.name} --allow-paid")
    return start_job("run", record_job, exclusive=True, d=d, allow_paid=allow_paid, recorder=recorder,
                     hidden=bool(hidden))


def _uses_screen(d: Path) -> bool:
    """The scenario records the real screen beside the browser (desktop:), so it is not a hidden run."""
    try:
        return bool((yamlio.load_file(d / "scenario.yaml") or {}).get("desktop"))
    except Exception:
        return True


@mcp.tool()
@_safe
def propose_plan(project: str, summary: str, features: list[str], paid: list[str] | None = None,
                 minutes: int | None = None) -> dict:
    """Before making a video from one request: show the human the plan as a start card and stop.
    summary: one or two Korean sentences on what the video shows; features: what will be shown;
    paid: steps that would cost money (e.g. "AI 영상 생성 1회 (fal Kling)"), [] if none;
    minutes: rough time to finish. The human then presses start (with or without paid steps) and
    the next message says so; from then on work to the end without asking."""
    d = _project_dir(project)
    prop = save_proposal(d, summary, features, paid or [], minutes)
    return {"ok": True, "shown": prop, "next": "end your turn and wait for the human's start message"}


@mcp.tool()
@_safe
def get_stage(project: str) -> dict:
    """Where the project is in the six steps (brief, scenario, dry run, record, polish, final),
    with what is missing for each. Steps 3-6 go stale on their own when scenario.yaml changes."""
    from .stages import stage
    s = stage(_project_dir(project))
    return {"current": s["current"], "steps": s["steps"], "missing_features": s["missing_features"], "run": s["run"]}


# ------------------------------------------------------------------ runs
@mcp.tool()
@_safe
def list_runs(project: str | None = None) -> list[dict]:
    """Recorded runs, newest first."""
    out = []
    for log_p in sorted(RUNS.glob("*/*/log.json"), key=lambda p: p.parent.name, reverse=True):
        d = log_p.parent
        if not (d / "events.jsonl").exists():
            continue  # pre-StepCut format
        if project and d.parent.name.lower() != project.lower():
            continue
        s = json.loads((d / "summary.json").read_text(encoding="utf-8")) if (d / "summary.json").exists() else {}
        out.append({"run": f"{d.parent.name}/{d.name}", "recorder": s.get("recorder"), "takes": s.get("takes"),
                    "rendered": (d / "out" / "preview.mp4").exists() or (d / "out" / "final.mp4").exists()})
    return out


@mcp.tool()
@_safe
def get_run(run: str) -> dict:
    """Steps (source times, effective captions, overrides), output timing, feature coverage and sync."""
    from .edit import load_run, plan, probe
    r = load_run(_run_dir(run))
    info = probe(r["video"])
    pl = plan(r, info)
    fps = float(info["fps"])
    over = r["edit"].get("steps") or {}
    caps = {c["step"]: c["text"] for c in pl["captions"]}
    steps = []
    pos = {sid: i for i, sid in enumerate(pl["order"])}
    for s in sorted(r["log"]["steps"], key=lambda s: pos.get(s["id"], 1e9)):
        rng = pl["step_out"].get(s["id"])
        steps.append({"id": s["id"], "do": s["do"], "feature": s.get("feature"), "ok": s.get("ok"),
                      "source": [s["t_start"], s["t_end"]],
                      "output": [round(pl["intro_seconds"] + rng[0] / fps, 2), round(pl["intro_seconds"] + rng[1] / fps, 2)] if rng else None,
                      "caption": caps.get(s["id"], ""), "override": over.get(s["id"]),
                      "from": pl["taken_from"].get(s["id"])})
    return {"run": run, "steps": steps, "order": r["edit"].get("order"), "clips": r["edit"].get("clips"),
            "global": r["edit"].get("global"), "features": pl["features"],
            "sync": pl["sync"], "final_seconds": pl["final_seconds"], "intro_seconds": pl["intro_seconds"],
            "zoom_groups": len(pl["zoom_groups"])}


@mcp.tool()
@_safe
def get_events(run: str, step: str | None = None, src: str | None = None, limit: int = 120) -> list[dict]:
    """Event log on the recording clock (src: driver | page | net | step | sync | rec)."""
    from .events import load
    ev = load(_run_dir(run) / "events.jsonl")
    ev = [e for e in ev if (not step or e.get("step") == step) and (not src or e.get("src") == src)]
    return ev[:limit]


@mcp.tool()
@_safe
def get_frames(run: str, step: str | None = None, at: list[float] | None = None,
               timeline: str = "output") -> list[Image | str] | dict:
    """Frames as images. timeline=output uses the latest render (seconds on the final video);
    timeline=source uses the raw recording. With step, returns start / middle / end of that step."""
    from .render import frames
    paths = frames(_run_dir(run), at=at, step=step, timeline=timeline)
    return [Image(path=p) for p in paths] + ["frames: " + ", ".join(paths)]


# ------------------------------------------------------------------ edit
def _edit_change(run: str, tool: str, args: dict, change) -> dict:
    from .edit import load_edit, save_edit
    d = _run_dir(run)
    before = (d / "edit.yaml").read_text(encoding="utf-8") if (d / "edit.yaml").exists() else None
    data = load_edit(d)
    if before is None:
        before = (d / "edit.yaml").read_text(encoding="utf-8")
    msg = change(data)
    save_edit(d, data)
    with (d / "edit_history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "tool": tool, "args": args,
                            "before": before}, ensure_ascii=False) + "\n")
    return {"ok": True, "changed": msg, "next": "render(run) to see it"}


def _clips_note(run: str, res: dict, relevant: bool = True) -> dict:
    """Order / drop / trim / speed / from do nothing while a hand-made cut list is on."""
    from .edit import load_edit
    if relevant and res.get("ok") and load_edit(_run_dir(run)).get("clips"):
        res["note"] = ("this run has a hand-made cut list (clips): order, drop, trim, speed, wait and from "
                       "are ignored until set_clips(run, None). Edit the clips instead.")
    return res


@mcp.tool()
@_safe
def set_clips(run: str, clips: list[dict] | None) -> dict:
    """Hand-made cut list, like an editor timeline: [{in, out, speed?, from?}, ...] in source seconds of
    this recording (or of `from`, another take), in video order. Replaces the automatic cut (order, drop,
    trim, wait); captions, zoom and feature coverage still follow the steps. None goes back to the
    automatic cut. get_run shows the current list; the web editor writes the same list."""
    if clips is not None:
        clean = []
        for c in clips:
            a, b = float(c["in"]), float(c["out"])
            if b - a < 0.02:
                continue
            x = {"in": round(a, 3), "out": round(b, 3)}
            if c.get("speed") and float(c["speed"]) != 1.0:
                x["speed"] = round(float(c["speed"]), 3)
            if c.get("from"):
                from .edit import borrowed_run
                borrowed_run(_run_dir(run), str(c["from"]))
                x["from"] = str(c["from"])
            clean.append(x)
        if not clean:
            return _err("a cut list needs at least one clip")
        clips = clean

    def ch(data):
        if clips is None:
            data.pop("clips", None)
            return "automatic cut"
        data["clips"] = clips
        return f"{len(clips)} clips, {sum((c['out'] - c['in']) / c.get('speed', 1) for c in clips):.1f}s"
    return _edit_change(run, "set_clips", {"clips": len(clips) if clips else None}, ch)


def _step_ids(run: str) -> set[str]:
    return {s["id"] for s in json.loads((_run_dir(run) / "log.json").read_text(encoding="utf-8"))["steps"]}


@mcp.tool()
@_safe
def set_caption(run: str, step: str, text: str) -> dict:
    """Replace a step's caption (empty string = no caption). Polite Korean, short enough to read."""
    if step not in _step_ids(run):
        return _err(f"unknown step {step}")

    def ch(data):
        data["steps"].setdefault(step, {})["caption"] = text
        return f"{step}.caption"
    return _edit_change(run, "set_caption", {"step": step, "text": text}, ch)


@mcp.tool()
@_safe
def edit_step(run: str, step: str, drop: bool | None = None, trim_head: float | None = None,
              trim_tail: float | None = None, speed: float | None = None,
              zoom: float | bool | None = None, caption_at: str | None = None,
              take_from: str | None = None, caption_pos: list[float] | None = None,
              reset: bool = False) -> dict:
    """Per-step edit: drop the step, trim seconds from its head/tail, play it at a speed,
    set zoom (false = no zoom, number = zoom scale), caption_at (start = when the step begins,
    action = just before its click; click/select/upload default to action).
    take_from = another recording's run id (see list_runs / step_takes): use that take's footage for
    this step instead of re-recording; "" goes back to this recording.
    caption_pos = [x, y] as parts of the picture (0-1) where the caption's bottom centre sits; [] = default.
    reset=true clears overrides."""
    if step not in _step_ids(run):
        return _err(f"unknown step {step}")
    if take_from:
        try:
            other = _run_dir(take_from)
        except FileNotFoundError as exc:
            return _err(str(exc))
        if other == _run_dir(run):
            take_from = ""
        elif step not in _step_ids(take_from):
            return _err(f"step {step} is not in {take_from}")
    vals = {k: v for k, v in {"drop": drop, "trim_head": trim_head, "trim_tail": trim_tail,
                              "speed": speed, "zoom": zoom, "caption_at": caption_at}.items() if v is not None}

    def ch(data):
        if reset:
            data["steps"].pop(step, None)
            return f"{step} reset"
        cur = data["steps"].setdefault(step, {})
        cur.update(vals)
        if caption_pos is not None:
            if caption_pos:
                cur["caption_pos"] = [round(min(1, max(0, float(v))), 4) for v in caption_pos[:2]]
            else:
                cur.pop("caption_pos", None)
        if take_from is not None:
            if take_from:
                cur["from"] = take_from
            else:
                cur.pop("from", None)
        if not cur:
            data["steps"].pop(step)
        return f"{step}: {vals}" + (f", from {take_from or 'this recording'}" if take_from is not None else "")
    cut_keys = {"drop", "trim_head", "trim_tail", "speed"} & set(vals) or take_from is not None
    return _clips_note(run, _edit_change(run, "edit_step", {"step": step, **vals, "take_from": take_from, "reset": reset}, ch),
                       bool(cut_keys))


@mcp.tool()
@_safe
def set_order(run: str, order: list[str]) -> dict:
    """Scene order in the video, by step id, without re-recording. Listed steps come first in that
    order, the rest follow in recorded order. [] goes back to the recorded order."""
    ids = _step_ids(run)
    bad = [x for x in order if x not in ids]
    if bad:
        return _err(f"unknown steps {bad}")

    def ch(data):
        if order:
            data["order"] = list(dict.fromkeys(order))
        else:
            data.pop("order", None)
        return f"order = {data.get('order', 'as recorded')}"
    return _clips_note(run, _edit_change(run, "set_order", {"order": order}, ch))


@mcp.tool()
@_safe
def step_takes(run: str, step: str) -> list[dict]:
    """Other recordings of the same project that have this step, newest first: candidates for
    edit_step(take_from=...). ok = the step worked there; seconds = how long it ran."""
    d = _run_dir(run)
    out = []
    for o in sorted(d.parent.iterdir(), key=lambda p: p.name, reverse=True):
        if o == d or not (o / "log.json").exists() or not (o / "events.jsonl").exists():
            continue
        st = next((s for s in json.loads((o / "log.json").read_text(encoding="utf-8")).get("steps", [])
                   if s.get("id") == step), None)
        if not st:
            continue
        s = json.loads((o / "summary.json").read_text(encoding="utf-8")) if (o / "summary.json").exists() else {}
        if s.get("recorder") in (None, "playwright"):
            continue  # test runs are low-quality footage
        out.append({"run": f"{o.parent.name}/{o.name}", "ok": st.get("ok", True), "recorder": s.get("recorder"),
                    "seconds": round(st["t_end"] - st["t_start"], 2), "caption": st.get("caption", "")})
    return out


@mcp.tool()
@_safe
def set_global(run: str, key: str, value: Any) -> dict:
    """Set a global edit value by dotted key, e.g. wait=cut, speed=6, zoom.enabled=false,
    zoom.scale=1.3, intro.subtitle='...', outro.lines=['github.com/...'], subtitles.size=42."""
    def ch(data):
        cur = data["global"]
        parts = key.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = value
        return f"global.{key} = {value!r}"
    return _edit_change(run, "set_global", {"key": key, "value": value}, ch)


@mcp.tool()
@_safe
def history(run: str) -> list[dict]:
    """Edit history (newest last)."""
    p = _run_dir(run) / "edit_history.jsonl"
    if not p.exists():
        return []
    return [{k: v for k, v in json.loads(line).items() if k != "before"}
            for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


@mcp.tool()
@_safe
def undo(run: str) -> dict:
    """Undo the last edit change."""
    d = _run_dir(run)
    p = d / "edit_history.jsonl"
    lines = [line for line in p.read_text(encoding="utf-8").splitlines() if line.strip()] if p.exists() else []
    if not lines:
        return _err("nothing to undo")
    last = json.loads(lines[-1])
    (d / "edit.yaml").write_text(last["before"], encoding="utf-8")
    p.write_text("".join(line + "\n" for line in lines[:-1]), encoding="utf-8")
    return {"ok": True, "undone": {k: v for k, v in last.items() if k != "before"}}


# ------------------------------------------------------------------ output
@mcp.tool()
@_safe
def render(run: str, quality: str = "preview") -> dict:
    """Render the MP4 (quality: preview | final) with captions, intro/outro cards and click zoom."""
    from .render import render as do_render
    return do_render(_run_dir(run), "final" if quality == "final" else "preview", log=_log)


@mcp.tool()
@_safe
def check(run: str) -> dict:
    """Quality check: length, caption reading speed, sync, failed steps, must_show coverage,
    black / frozen frames in the latest render."""
    from .render import check as do_check
    return do_check(_run_dir(run))


@mcp.tool()
@_safe
def export_resolve(run: str) -> dict:
    """FCPXML + SRT of the main part for manual import into DaVinci Resolve (optional)."""
    from .edit import export_resolve as do_export
    return do_export(_run_dir(run))


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
