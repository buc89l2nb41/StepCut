"""StepCut web UI: discuss the video plan with the agent, approve, record, review.

  python -m stepcut ui        -> http://127.0.0.1:8790

Listens on 127.0.0.1 only. Buttons only a human may press (approve, record, attach, edit plan)
need a token that is generated per server start and embedded in the page.
"""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import yaml
from fastapi import Body, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .. import core
from ..chat import chat_for
from ..core import DEMOS, RUNS, approval_state, project_dir, project_dirs, run_dir, run_id, start_job

STATIC = Path(__file__).parent / "static"
TOKEN = secrets.token_urlsafe(24)
app = FastAPI(title="StepCut")


def _human(token: str | None) -> None:
    if token != TOKEN:
        raise HTTPException(403, "this action needs the StepCut page (human)")


def _yaml(p: Path) -> dict:
    return (yaml.safe_load(p.read_text(encoding="utf-8")) or {}) if p.exists() else {}


@app.exception_handler(FileNotFoundError)
async def _nf(_req, exc):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)


@app.get("/", response_class=HTMLResponse)
def index():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    return html.replace("__TOKEN__", TOKEN)


# ------------------------------------------------------------------ projects
@app.get("/api/projects")
def projects():
    out = []
    for d in project_dirs():
        b = _yaml(d / "brief.yaml")
        runs = core.project_run_events(d)
        from ..stages import stage
        try:
            sg = stage(d)
            step = {"n": sg["current_n"], "title": next(s["title"] for s in sg["steps"] if s["key"] == sg["current"]),
                    "all_done": all(s["done"] for s in sg["steps"])}
            shot = (sg["run"] or {}).get("run") or sg["dry"].get("run")  # newest picture of the app, for the cards
        except Exception:  # noqa: BLE001
            step, shot = None, None
        out.append({"project": d.name, "title": b.get("title", d.name), "repo": b.get("repo"),
                    "has_scenario": (d / "scenario.yaml").exists(), **approval_state(d),
                    "runs": len(runs), "step": step, "tagline": b.get("tagline", ""),
                    "shot_run": shot if shot and (RUNS / shot / "log.json").exists() else None})
    return {"projects": out, "recording": core._record_lock.locked()}


@app.post("/api/projects")
def new_project(name: str = Body(...), repo: str = Body(""), title: str = Body(""),
                x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    key = "".join(ch for ch in name.lower() if ch.isalnum() or ch in "-_")
    if not key:
        raise HTTPException(400, "name needs letters or digits")
    d = DEMOS / key
    if d.exists():
        raise HTTPException(409, f"{key} exists")
    d.mkdir(parents=True)
    brief = {"project": title or name, "repo": repo, "title": title or name, "tagline": "", "links": [],
             "length": [30, 60], "must_show": [], "nice_to_show": [], "avoid": [".env, API 키, 개인 계정이 보이는 화면"],
             "references": []}
    (d / "brief.yaml").write_text(yaml.safe_dump(brief, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return {"ok": True, "project": key}


_PICK = r"""
import json, sys, tkinter
from tkinter import filedialog
root = tkinter.Tk(); root.withdraw(); root.attributes("-topmost", True)
path = filedialog.askdirectory(parent=root, title="영상으로 만들 프로젝트 폴더를 고르세요",
                               initialdir=sys.argv[1] or None, mustexist=True)
print(json.dumps({"path": path or ""}))
"""


@app.post("/api/pick-folder")
def pick_folder(start: str = Body("", embed=True), x_stepcut_token: str | None = Header(None)):
    """Windows folder picker on this PC (the page alone cannot learn a folder's full path)."""
    import subprocess
    import sys
    _human(x_stepcut_token)
    start = start if start and Path(start).is_dir() else ""
    # its own process: tkinter wants the main thread, and the server's threads are not that
    res = subprocess.run([sys.executable, "-c", _PICK, start], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=900)
    try:
        path = json.loads(res.stdout.strip().splitlines()[-1])["path"]
    except (ValueError, IndexError, KeyError):
        raise HTTPException(500, "folder picker failed: " + (res.stderr or "").strip()[-300:])
    return {"ok": True, "path": path, "name": Path(path).name if path else ""}


@app.get("/api/p/{project}")
def project(project: str):
    from ..refs import list_refs
    d = project_dir(project)
    brief_t = (d / "brief.yaml").read_text(encoding="utf-8") if (d / "brief.yaml").exists() else ""
    scen_t = (d / "scenario.yaml").read_text(encoding="utf-8") if (d / "scenario.yaml").exists() else ""
    scen = yaml.safe_load(scen_t) if scen_t else {}
    steps = [{"id": s.get("id"), "do": s.get("do"), "caption": s.get("caption", ""), "feature": s.get("feature"),
              "paid": bool(s.get("paid")), "hold": s.get("hold")} for s in (scen or {}).get("steps", [])]
    b = yaml.safe_load(brief_t) if brief_t else {}
    runs = []
    for ev in core.project_run_events(d):
        r = ev.parent
        s = _yaml(r / "summary.json") if (r / "summary.json").exists() else {}
        out = r / "out"
        runs.append({"run": run_id(r), "recorder": s.get("recorder"), "takes": s.get("takes"),
                     "final": (out / "final.mp4").exists(), "preview": (out / "preview.mp4").exists()})
    return {"project": d.name, "brief": brief_t, "scenario": scen_t, "steps": steps, "approval": approval_state(d),
            **list_refs(d.name), "runs": runs, "brief_obj": b}


@app.put("/api/p/{project}/file/{name}")
def save_file(project: str, name: str, text: str = Body(..., embed=True), x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    if name not in ("brief.yaml", "scenario.yaml"):
        raise HTTPException(400, "only brief.yaml / scenario.yaml")
    try:
        yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HTTPException(400, f"YAML error: {exc}") from exc
    (project_dir(project) / name).write_text(text, encoding="utf-8")
    return {"ok": True, "approval": approval_state(project_dir(project))}


@app.get("/api/p/{project}/stage")
def project_stage(project: str, run: str | None = None):
    from ..stages import stage
    return stage(project_dir(project), run)


# ------------------------------------------------------------------ references
@app.post("/api/p/{project}/refs")
async def upload_ref(project: str, file: UploadFile = File(...), use: str = Form("info"), note: str = Form(""),
                     x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    from ..refs import add_reference
    data = await file.read()
    return add_reference(project, data=data, name=file.filename, use=use, note=note)


@app.delete("/api/p/{project}/refs")
def delete_ref(project: str, file: str, x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    from ..refs import remove_reference
    return remove_reference(project, file)


@app.get("/api/p/{project}/refs/file")
def ref_file(project: str, file: str):
    d = project_dir(project)
    p = (d / file).resolve()
    if d.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p)


# ------------------------------------------------------------------ chat
@app.get("/api/p/{project}/chat")
def chat_state(project: str):
    d = project_dir(project)
    st = chat_for(d.name).state()
    prop, grant = core.proposal(d), core.auto_grant(d)
    # the start card stays until the human presses start after this plan was made
    st["proposal"] = prop if prop and not (grant and grant["at"] >= prop["at"]) else None
    st["auto"] = grant
    return st


@app.post("/api/p/{project}/start")
def auto_start(project: str, allow_paid: bool = Body(False), model: str | None = Body(None),
               x_stepcut_token: str | None = Header(None)):
    """Human-only: start the agent's plan; it then records and finishes on its own."""
    _human(x_stepcut_token)
    d = project_dir(project)
    prop = core.proposal(d)
    if not prop:
        raise HTTPException(400, "no plan to start yet")
    core.grant_auto(d, allow_paid)
    paid = prop.get("paid") or []
    note = ("유료 단계도 허락합니다." if allow_paid else "유료 단계는 빼고 진행합니다.") if paid else "유료 단계는 없습니다."
    msg = (f"[시작 확인] 사람이 계획을 확인하고 시작을 눌렀습니다. {note} "
           "이제 묻지 말고 끝까지 진행해 주세요: 기능 정리 → 시나리오 → 시험 실행 → 녹화(run_scenario, hidden) → 확인·수정 → "
           "render → check → 최종 렌더. 끝나면 결과를 짧게 알려 주세요.")
    return chat_for(d.name).send(msg, kind="start", model=model or None, context=_stage_label(project))


@app.get("/api/models")
def models():
    """Chat models: Claude Code (signed in on this PC) first, then the Cursor models."""
    claude = [{"id": core.CLAUDE, "name": "Claude Code", "engine": "claude"}] if core.find_claude() else []
    try:
        items = [{**m, "engine": "cursor"} for m in core.cursor_models()]
    except Exception as exc:  # noqa: BLE001
        items, err = [], str(exc)
    else:
        err = None
    default = core.chat_model()
    if core.is_claude(default) and not claude and items:
        default = core.agent_model()  # no Claude Code on this PC: fall back to the Cursor default
    return {"default": default, "models": claude + items, "error": err, "claude": bool(claude)}


@app.post("/api/p/{project}/chat")
def chat_send(project: str, text: str = Body(...), model: str | None = Body(None),
              at: float | None = Body(None), run: str | None = Body(None),
              x_stepcut_token: str | None = Header(None)):
    """at/run: where the human's player stood, so "here" in the message means that moment."""
    _human(x_stepcut_token)
    ctx = _stage_label(project)
    if at is not None and run:
        run_dir(run)
        ctx = (ctx + "] [" if ctx else "") + (f"영상 위치: run `{run}`, 최종 영상 {at:.1f}초 지점. "
                                              f"get_frames(run=\"{run}\", at=[{at:.2f}])로 볼 수 있습니다")
    return chat_for(project_dir(project).name).send(text, model=model or None, context=ctx)


def _stage_label(project: str) -> str | None:
    from ..stages import label
    try:
        return label(project_dir(project))
    except Exception:  # noqa: BLE001
        return None


@app.post("/api/p/{project}/chat/stop")
def chat_stop(project: str, x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    chat_for(project_dir(project).name).stop()
    return {"ok": True}


@app.post("/api/p/{project}/chat/reset")
def chat_reset(project: str, x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    chat_for(project_dir(project).name).reset()
    return {"ok": True}


# ------------------------------------------------------------------ actions (human buttons)
@app.post("/api/p/{project}/dry_run")
def dry_run(project: str, visible: bool = Body(False, embed=True), x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    return start_job("dry", core.dry_job, exclusive=visible, d=project_dir(project), headless=not visible)


@app.post("/api/p/{project}/approve")
def approve(project: str, allow_paid: bool = Body(False, embed=True), x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    d = project_dir(project)
    if not (d / "scenario.yaml").exists():
        raise HTTPException(400, "no scenario yet")
    return core.approve(d, allow_paid=allow_paid, by="ui")


@app.post("/api/p/{project}/record")
def record(project: str, allow_paid: bool = Body(False), recorder: str = Body("screen"), hidden: bool = Body(False),
           fps: int = Body(30), x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    d = project_dir(project)
    st = approval_state(d)
    if not st["approved"]:
        raise HTTPException(400, "approve the current scenario first")
    if allow_paid and not st.get("allow_paid"):
        raise HTTPException(400, "paid steps were not approved")
    if recorder not in ("screen", "screencast"):
        raise HTTPException(400, "recorder must be screen or screencast")
    if fps not in (30, 60):
        raise HTTPException(400, "fps must be 30 or 60")
    return start_job("run", core.record_job, exclusive=True, d=d, allow_paid=allow_paid, recorder=recorder,
                     hidden=hidden, fps=fps)


@app.get("/api/jobs")
def jobs():
    return {"jobs": [core.job_state(j) for j in list(core.JOBS)][-20:]}


@app.get("/api/jobs/{job}")
def job(job: str):
    return core.job_state(job)


# ------------------------------------------------------------------ runs
@app.get("/api/runs/{run:path}/media/{name:path}")
def media(run: str, name: str):
    d = run_dir(run)
    p = (d / name).resolve()
    if d.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p)


@app.get("/api/runs/{run:path}/thumb/{step}")
def thumb(run: str, step: str):
    """A small still of one step (its last moment, where the result shows), cached in thumbs/.
    step "_poster" picks a step from the middle of the video."""
    d = run_dir(run)
    log = json.loads((d / "log.json").read_text(encoding="utf-8"))
    steps = [s for s in log.get("steps", []) if s.get("ok", True) and s.get("t_end") is not None]
    if step == "_poster":
        shown = [s for s in steps if s.get("caption")] or steps
        if not shown:
            raise HTTPException(404)
        st = shown[len(shown) * 2 // 3]
    else:
        st = next((s for s in steps if s["id"] == step), None)
        if not st:
            raise HTTPException(404)
    out = d / "thumbs" / f"{step}.jpg"
    if not out.exists():
        import subprocess
        import imageio_ffmpeg
        sync = _yaml(d / "sync.json") if (d / "sync.json").exists() else {}
        t = max(st["t_start"], st["t_end"] - 0.2) + float(sync.get("offset_s") or 0)
        out.parent.mkdir(exist_ok=True)
        tmp = out.with_suffix(f".{secrets.token_hex(3)}.jpg")
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, t):.3f}",
                        "-i", str(log["video"]), "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", str(tmp)], check=True)
        os.replace(tmp, out)
    return FileResponse(out, headers={"Cache-Control": "max-age=3600"})


@app.get("/api/runs/{run:path}/info")
def run_info(run: str):
    from ..mcp_server import check, get_run
    info = get_run(run)
    out = run_dir(run) / "out"
    info["videos"] = {k: f"/api/runs/{run}/media/out/{k}.mp4" for k in ("final", "preview") if (out / f"{k}.mp4").exists()}
    info["check"] = check(run)  # the plan is enough: the live editor needs no render
    return info


def _live_plan(run: str) -> tuple[dict, dict]:
    from ..edit import load_run, plan, probe
    r = load_run(run_dir(run))
    info = probe(r["video"])
    return plan(r, info), info


@app.get("/api/runs/{run:path}/plan")
def live_plan(run: str):
    """The edit plan in seconds, for the page to play the recording with the edit laid on top
    (no render): pieces in video order, captions, zooms, mosaics, cards."""
    pl, info = _live_plan(run)
    fps = float(info["fps"])
    srcs = pl["sources"]
    segs = [{"src": sg.get("src", 0), "in": sg["src_in"] / srcs[sg.get("src", 0)]["fps"],
             "out": sg["src_out"] / srcs[sg.get("src", 0)]["fps"], "speed": sg["speed"],
             "at": sg["out_in"] / fps, "dur": sg["out_dur"] / fps} for sg in pl["segments"]]
    g = pl["global"]
    from ..mcp_server import get_run
    from ..render import card_html
    steps = get_run(run)["steps"]
    style = g.get("style", "")
    cards = {}
    for kind in ("intro", "outro"):
        if pl[kind]:
            page, (vw, vh) = card_html(pl[kind], (info["width"], info["height"]), style)
            cards[kind] = {"html": page, "w": vw, "h": vh, "fade": style == "band"}
    return {
        "w": info["width"], "h": info["height"], "fps": fps,
        "sources": [f"/api/runs/{run}/source/{k}" for k in range(len(srcs))],
        "segments": segs, "main": pl["main_seconds"], "intro": pl["intro"], "outro": pl["outro"],
        "intro_s": pl["intro_seconds"], "total": pl["final_seconds"],
        "captions": [{"a": c["start"] / fps, "b": c["end"] / fps, "text": c["text"], "step": c["step"],
                      "pos": c.get("pos")} for c in pl["captions"]],
        "zooms": [{"a": z["a"], "b": z["b"], "scale": z["scale"], "cut": bool(z.get("cut")),
                   "points": [{"t": pt["t"], "x": pt["x"], "y": pt["y"]} for pt in z["points"]]} for z in pl["zoom_groups"]],
        "mosaics": pl["mosaics"], "style": g.get("style", ""), "subtitles": g["subtitles"],
        "steps": [{"id": st["id"], "caption": st["caption"], "output": st["output"], "from": st["from"],
                   "override": st["override"] or {}, "feature": st["feature"], "ok": st["ok"],
                   "source": st["source"]} for st in steps],
        "order": pl["order"], "cards": cards,
        # the hand-made cut list is on; refs say which recording each source is ("" = this one)
        "clips_mode": pl["clips"], "source_refs": [_ref(run, x["run"]) for x in srcs],
        "durations": [_duration(x["video"]) for x in srcs],
        "strips": [_strip_info(run, k, x) for k, x in enumerate(srcs)],
    }


def _ref(run: str, run_path: str) -> str:
    d = Path(run_path).resolve()
    return "" if d == run_dir(run).resolve() else f"{d.parent.name}/{d.name}"


_DUR: dict[str, float] = {}


def _duration(video: str) -> float:
    if video not in _DUR:
        from ..edit import probe
        _DUR[video] = float(probe(Path(video))["duration"] or 0)
    return _DUR[video]


STRIP_W = 160


def _strip_info(run: str, k: int, src: dict) -> dict:
    """A filmstrip of one source: one small frame every `every` seconds, side by side in one image."""
    import math
    dur = _duration(src["video"])
    every = max(1, math.ceil(dur / 400))
    return {"url": f"/api/runs/{run}/strip/{k}", "every": every, "w": STRIP_W,
            "h": round(STRIP_W * src["height"] / max(1, src["width"])), "n": max(1, math.ceil(dur / every))}


@app.get("/api/runs/{run:path}/strip/{k}")
def strip(run: str, k: int):
    """Filmstrip image for the timeline (made once per recording, kept in its thumbs/)."""
    import subprocess
    import imageio_ffmpeg
    pl, _ = _live_plan(run)
    if not 0 <= k < len(pl["sources"]):
        raise HTTPException(404)
    src = pl["sources"][k]
    video = Path(src["video"]).resolve()
    if RUNS.resolve() not in video.parents or not video.is_file():
        raise HTTPException(404)
    info = _strip_info(run, k, src)
    out = Path(src["run"]) / "thumbs" / f"strip-{info['every']}.jpg"
    if not out.exists():
        out.parent.mkdir(exist_ok=True)
        tmp = out.with_suffix(f".{secrets.token_hex(3)}.jpg")
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(video),
                        "-vf", f"fps=1/{info['every']},scale={STRIP_W}:{info['h']},tile={info['n']}x1",
                        "-frames:v", "1", "-q:v", "6", str(tmp)], check=True)
        os.replace(tmp, out)
    return FileResponse(out, headers={"Cache-Control": "max-age=3600"})


@app.post("/api/runs/{run:path}/clips")
def save_clips(run: str, clips: list[dict] | None = Body(None, embed=True), x_stepcut_token: str | None = Header(None)):
    """The cut list from the editor's timeline (null = back to the automatic cut). Answers with the
    new plan (captions and zoom follow the new cut) and a fresh check."""
    _human(x_stepcut_token)
    from ..mcp_server import check, set_clips
    res = set_clips(run, clips)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "edit failed"))
    return {"ok": True, "changed": res.get("changed"), "plan": live_plan(run), "check": check(run)}


@app.get("/api/runs/{run:path}/source/{k}")
def source_video(run: str, k: int):
    """Footage the plan plays from: this recording (0) or one that lends steps."""
    pl, _ = _live_plan(run)
    if not 0 <= k < len(pl["sources"]):
        raise HTTPException(404)
    p = Path(pl["sources"][k]["video"]).resolve()
    if RUNS.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, media_type="video/mp4")


@app.post("/api/runs/{run:path}/edit")
def direct_edit(run: str, op: str = Body(...), step: str | None = Body(None), text: str | None = Body(None),
                pos: list[float] | None = Body(None), trim_head: float | None = Body(None),
                trim_tail: float | None = Body(None), drop: bool | None = Body(None),
                order: list[str] | None = Body(None), size: int | None = Body(None),
                width: float | None = Body(None),
                x_stepcut_token: str | None = Header(None)):
    """Edits the human makes by hand in the editor (same history and undo as the agent's edits).
    op: caption (text) | caption_pos (pos, [] = default; step omitted = every caption) | caption_size (size,
    the caption font size in video pixels) | caption_width (width, 0.2-1 of the picture a line may fill before
    it wraps) | trim | drop | order.
    Answers with a fresh check, so the step bar knows the edit was checked."""
    _human(x_stepcut_token)
    from ..mcp_server import check, edit_step, set_caption, set_order
    if op == "caption" and step is not None and text is not None:
        res = set_caption(run, step, text.strip())
    elif op == "caption_pos" and pos is not None:
        if step:
            res = edit_step(run, step, caption_pos=pos)
        else:  # every caption: a global position, and the per-caption ones are cleared (one undo step)
            from ..mcp_server import _edit_change
            gpos = [round(float(v), 4) for v in pos[:2]] if pos else None

            def every(data):
                for o in (data.get("steps") or {}).values():
                    if isinstance(o, dict):
                        o.pop("caption_pos", None)
                data["global"].setdefault("subtitles", {})["pos"] = gpos
                return f"every caption at {gpos}" if gpos else "captions back to the default place"
            res = _edit_change(run, "caption_pos_all", {"pos": gpos}, every)
    elif op == "caption_size" and size is not None:
        from ..mcp_server import set_global
        res = set_global(run, "subtitles.size", max(20, min(120, int(size))))
    elif op == "caption_width" and width is not None:
        from ..mcp_server import set_global
        res = set_global(run, "subtitles.width", round(max(0.2, min(1.0, float(width))), 3))
    elif op == "trim" and step:
        res = edit_step(run, step, trim_head=None if trim_head is None else max(0.0, round(trim_head, 2)),
                        trim_tail=None if trim_tail is None else max(0.0, round(trim_tail, 2)))
    elif op == "drop" and step and drop is not None:
        res = edit_step(run, step, drop=drop)
    elif op == "order" and order is not None:
        res = set_order(run, order)
    else:
        raise HTTPException(400, f"bad edit {op}")
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "edit failed"))
    return {"ok": True, "changed": res.get("changed"), "check": check(run)}


@app.post("/api/runs/{run:path}/undo")
def undo_edit(run: str, x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    from ..mcp_server import check, undo
    res = undo(run)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "nothing to undo"))
    return {"ok": True, "undone": res.get("undone"), "check": check(run)}


@app.get("/api/runs/{run:path}/takes/{step}")
def takes(run: str, step: str):
    """Other recordings that have this step (to reuse a better take without re-recording)."""
    from ..mcp_server import step_takes
    return {"takes": step_takes(run, step)}


@app.post("/api/runs/{run:path}/scene")
def scene(run: str, step: str = Body(...), move: int | None = Body(None), take_from: str | None = Body(None),
          x_stepcut_token: str | None = Header(None)):
    """Scene edits from the scene list: move one place up/down, or take its footage from another take."""
    _human(x_stepcut_token)
    from ..mcp_server import check, edit_step, get_run, set_order
    if move:
        order = [s["id"] for s in get_run(run)["steps"]]  # already in video order
        if step not in order:
            raise HTTPException(404, f"unknown step {step}")
        i = order.index(step)
        j = max(0, min(len(order) - 1, i + (1 if move > 0 else -1)))
        order.insert(j, order.pop(i))
        res = set_order(run, order)
    elif take_from is not None:
        res = edit_step(run, step, take_from=take_from)
    else:
        raise HTTPException(400, "give move or take_from")
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "edit failed"))
    return {**res, "check": check(run)}


@app.post("/api/runs/{run:path}/render")
def render(run: str, quality: str = Body("preview", embed=True), x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    from ..render import render as do_render
    d = run_dir(run)
    return start_job("render", lambda log: do_render(d, "final" if quality == "final" else "preview", log=log))


@app.post("/api/runs/{run:path}/upload_kit")
def make_upload_kit(run: str, open_folder: bool = Body(True, embed=True), x_stepcut_token: str | None = Header(None)):
    _human(x_stepcut_token)
    from ..stages import upload_kit
    kit = upload_kit(run_dir(run))
    if open_folder and os.name == "nt":
        os.startfile(kit["folder"])  # noqa: S606  (local folder StepCut just wrote)
    return kit


# ------------------------------------------------------------------ lifecycle
@app.on_event("startup")
def _startup():
    core.UI_FLAG.parent.mkdir(exist_ok=True)
    core.UI_FLAG.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")


@app.on_event("shutdown")
def _shutdown():
    core.UI_FLAG.unlink(missing_ok=True)


def main(port: int = 8790, open_browser: bool = True) -> None:
    import threading
    import webbrowser

    import uvicorn
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}/")).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
