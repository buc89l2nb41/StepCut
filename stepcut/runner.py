"""Replays a scenario, records it, and writes the timestamped step log."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import yaml
from . import yamlio

from .envfile import load_env
from .events import EventLog
from .web import StepFailed, WebDriver

ROOT = Path(__file__).resolve().parent.parent


def load_scenario(path: Path) -> dict:
    if path.is_dir():
        path = path / "scenario.yaml"
    data = yamlio.loads(path.read_text(encoding="utf-8"))
    if data.get("driver", "web") != "web":
        raise SystemExit(f"driver '{data.get('driver')}' is not implemented yet (MVP: web)")
    for i, step in enumerate(data["steps"]):
        step.setdefault("id", f"step{i + 1}")
        step.setdefault("kind", "wait" if step["do"] == "wait" else "show")
    return data


def _url_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return r.status < 500
    except Exception:
        return False


def ensure_app(cfg: dict, log) -> subprocess.Popen | None:
    app = cfg["app"]
    ready = app.get("ready", app["url"])
    if _url_ok(ready):
        return None
    start = app.get("start")
    if not start:
        raise SystemExit(f"{ready} is not responding and the scenario has no app.start")
    log(f"starting app: {start['cmd']} (cwd {start['cwd']})")
    proc = subprocess.Popen(start["cmd"], cwd=start["cwd"], shell=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + float(start.get("timeout", 90))
    while time.monotonic() < deadline:
        if _url_ok(ready):
            return proc
        time.sleep(1)
    raise SystemExit(f"app did not become ready at {ready}")


class Clock:
    """Clock used when Playwright records the video itself (test runs)."""

    def __init__(self):
        self.t0 = time.monotonic()

    def now(self) -> float:
        return time.monotonic() - self.t0


def run_take(cfg: dict, take_dir: Path, recorder: str, allow_paid: bool, log) -> dict:
    steps = [s for s in cfg["steps"] if allow_paid or not s.get("paid")]
    skipped = [s["id"] for s in cfg["steps"] if s.get("paid") and not allow_paid]
    video_dir = take_dir / "pw-video" if recorder == "playwright" else None
    sc_rec = None
    desk_rec = None
    desk_off = 0.0
    port = None
    if recorder == "screencast":
        from .screencast import free_port
        port = free_port()
    driver = WebDriver(cfg, record_video_dir=video_dir, debug_port=port)
    result = {"recorder": recorder, "steps": [], "ok": False, "skipped_paid": skipped}
    t_wall = time.monotonic()
    try:
        driver.launch()
        if recorder == "screencast":
            from .screencast import ScreencastRecorder
            rc = cfg.get("record", {})
            sc_rec = ScreencastRecorder(port, driver.target_id("main"), take_dir / "frames",
                                        quality=int(rc.get("jpeg_quality", 80 if driver.page_mode else 92)), fps=int(rc.get("fps", 30)),
                                        size=driver.canvas(), bg=rc.get("background", "0x0d1117"))
            driver.wait(0.3)
            dk = cfg.get("desktop")
            if dk:  # the real screen, recorded alongside and put beside the phone afterwards
                from .screengrab import ScreenRecorder
                desk_rec = ScreenRecorder(take_dir / "desktop.mp4", fps=int(rc.get("fps", 30)),
                                          monitor=int(dk.get("monitor", 0)), draw_mouse=bool(dk.get("pointer", True)))
                desk_rec.start()
            sc_rec.start()
            if desk_rec:
                # desktop.mp4 second of recording time 0. ffmpeg reports its first frame late (encoder
                # start-up), so the picture runs behind the clock; `shift` (s, measured once per machine by
                # comparing one change on both sides) moves it back into step.
                desk_off = sc_rec.t0 - desk_rec.t0 + float(dk.get("shift", 0.0))
            driver.on_switch = lambda v: sc_rec.switch(driver.target_id(v), driver.screencast_size(v))
            clock = sc_rec
        elif recorder == "window":
            from .screengrab import WindowRecorder, find_window
            rc = cfg.get("record", {})
            token = f"__sc_rec_{int(time.time() * 1000)}"
            page = driver.views["main"]
            title = page.title()
            page.evaluate("t => { document.title = t; }", token)
            hwnd = find_window(token)
            page.evaluate("t => { document.title = t; }", title)
            sc_rec = WindowRecorder(take_dir / "window.mp4", hwnd, driver.canvas(), fps=int(rc.get("fps", 30)))
            driver.wait(float(rc.get("settle", 0.5)))
            sc_rec.start()
            clock = sc_rec
        elif recorder == "screen":
            from .screengrab import ScreenRecorder
            rc = cfg.get("record", {})
            sc_rec = ScreenRecorder(take_dir / "screen.mp4", fps=int(rc.get("fps", 30)),
                                    monitor=int(rc.get("monitor", 0)))
            time.sleep(float(rc.get("settle", 1.0)))  # let the full-screen (kiosk) window settle
            sc_rec.start()
            clock = sc_rec
        else:
            clock = Clock()
        events = EventLog(clock)
        driver.events = events
        events.emit("rec", "record-start", t=0.0, recorder=recorder)
        lead = float(cfg.get("edit", {}).get("lead_in", 0.6))
        driver.wait(0.15)
        result["sync_start"] = driver.sync_marker("start")
        driver.wait(max(0.0, lead - 0.25))
        for step in steps:
            events.step = step["id"]
            rec = {"id": step["id"], "do": step["do"], "kind": step["kind"],
                   "caption": step.get("caption", ""), "t_start": round(clock.now(), 3)}
            if step.get("feature"):
                rec["feature"] = step["feature"]
            result["steps"].append(rec)
            events.emit("step", "step-start", t=rec["t_start"], do=step["do"], feature=step.get("feature"))
            try:
                driver.do(step)
                rec["t_action_end"] = round(clock.now(), 3)
                driver.check(step.get("expect"), timeout=float(step.get("timeout", 10)))
                rec["t_checked"] = round(clock.now(), 3)
                events.emit("step", "check-ok", t=rec["t_checked"])
                driver.wait(float(step.get("hold", 0)))
                rec["t_end"] = round(clock.now(), 3)
                rec["ok"] = True
                driver.drain_page_events()
                events.emit("step", "step-end", t=rec["t_end"])
                log(f"  ok   {step['id']:<22} {rec['t_start']:7.2f}s -> {rec['t_end']:7.2f}s")
            except Exception as exc:
                rec["t_end"] = round(clock.now(), 3)
                rec["ok"] = False
                rec["error"] = str(exc).splitlines()[0][:300]
                driver.drain_page_events()
                events.emit("step", "step-fail", t=rec["t_end"], error=rec["error"])
                log(f"  FAIL {step['id']:<22} {rec['error']}")
                shot = take_dir / f"fail_{step['id']}.png"
                try:
                    driver.page.screenshot(path=str(shot))
                    rec["screenshot"] = str(shot)
                except Exception:
                    pass
                break
        else:
            result["ok"] = True
        events.step = None
        tail = float(cfg.get("edit", {}).get("tail", 1.0))
        if driver.view != "main":  # the end marker is drawn on the main page
            driver.do({"do": "switch", "to": "main"})
        driver.wait(max(0.0, tail - 0.4))
        result["sync_end"] = driver.sync_marker("end")
        driver.wait(0.3)
        driver.drain_page_events()
        result["t_last"] = round(clock.now(), 3)
        if sc_rec:
            events.emit("rec", f"{recorder}-stats", **sc_rec.stats())
        events.emit("rec", "record-stop")
    except Exception as exc:
        result.setdefault("error", str(exc).splitlines()[0][:300])
        log(f"  take error: {result['error']}")
    finally:
        if sc_rec:
            try:
                result["video"] = sc_rec.stop(take_dir / f"{recorder}.mp4", log=log)
                result["capture_size"] = [1920, 1080] if recorder == "screen" else list(driver.canvas())
                result[recorder] = sc_rec.stats()
                if sc_rec.error:
                    result.setdefault("error", sc_rec.error)
            except Exception as exc:  # noqa: BLE001
                result.setdefault("error", f"screencast encode failed: {exc}")
        if desk_rec:
            try:
                desk = desk_rec.stop(log=log)
                if desk and result.get("video"):
                    result["video"] = beside(result["video"], desk, desk_off, sc_rec.t_stop, driver, log)
                    result["desktop"] = {**desk_rec.stats(), "offset_s": round(desk_off, 3)}
            except Exception as exc:  # noqa: BLE001
                result.setdefault("error", f"desktop compose failed: {exc}")
        if driver.events:
            driver.events.save(take_dir / "events.jsonl")
        pw_video = driver.close()
        if recorder == "playwright" and pw_video:
            result["video"] = pw_video
        result["wall_s"] = round(time.monotonic() - t_wall, 2)
    return result


def beside(phone_mp4: str, desk_mp4: str, offset: float, t_end: float, driver: WebDriver, log) -> str:
    """Phone screencast (phone centred on the canvas) + real screen -> phone left, screen right."""
    import imageio_ffmpeg
    from .web import phone_layout
    cw, ch = driver.canvas()
    css = driver.view_css("phone")
    mid = phone_layout((cw, ch), css)                 # where the encoder centred the phone frames
    lay = phone_layout((cw, ch), css, beside=True)
    fw, fh = lay["max_w"], lay["max_h"]
    src = Path(phone_mp4)
    raw = src.with_name(src.stem + "_phone" + src.suffix)
    src.replace(raw)
    bg = (driver.cfg.get("record") or {}).get("background", "0x0d1117")
    graph = (f"color=c={bg}:s={cw}x{ch}:r=30[bg];"
             f"[0:v]crop={fw}:{fh}:{round(mid['ox'])}:{mid['oy']}[ph];"
             f"[1:v]scale={lay['desk_w']}:{lay['desk_h']}:flags=lanczos,setpts=PTS-STARTPTS[dk];"
             f"[bg][ph]overlay={round(lay['ox'])}:{lay['oy']}:shortest=0[a];"
             f"[a][dk]overlay={lay['desk_x']}:{lay['desk_y']}:eof_action=repeat,format=yuv420p[v]")
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(raw), "-ss", f"{max(offset, 0):.3f}", "-i", desk_mp4,
           "-filter_complex", graph, "-map", "[v]", "-t", f"{t_end:.3f}",
           "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-movflags", "+faststart", str(src)]
    subprocess.run(cmd, check=True)
    log(f"  desktop: placed beside the phone (screen starts {offset:+.3f}s) -> {src.name}")
    return str(src)


def run(scenario_path: Path, recorder: str = "screen", allow_paid: bool = False,
        retries: int | None = None, log=print, headless: bool = False, fps: int | None = None) -> Path:
    if scenario_path.is_dir():
        scenario_path = scenario_path / "scenario.yaml"
    cfg = load_scenario(scenario_path)
    if fps:
        cfg.setdefault("record", {})["fps"] = int(fps)
    if recorder not in ("screen", "screencast", "playwright", "window"):
        raise ValueError(f"unknown recorder '{recorder}' (screen, screencast, window or playwright)")
    if (cfg.get("window") or {}).get("mode") == "page" and recorder == "screen":
        raise ValueError("window.mode: page records with the screencast or window recorder")
    if recorder == "window" and (cfg.get("window") or {}).get("mode") != "page":
        raise ValueError("the window recorder needs window.mode: page")
    if recorder == "window" and (cfg.get("phone") or cfg.get("desktop")):
        raise ValueError("the window recorder does not follow a phone view yet (use screencast)")
    if headless:
        if recorder in ("screen", "window"):
            raise ValueError(f"{recorder} recording needs a visible window (use screencast for hidden runs)")
        cfg["_headless"] = True
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    from .core import slug
    run_dir = ROOT / "runs" / slug(cfg["project"]) / stamp
    run_dir.mkdir(parents=True)
    shutil.copy(scenario_path, run_dir / "scenario.yaml")
    if (scenario_path.parent / "brief.yaml").exists():
        shutil.copy(scenario_path.parent / "brief.yaml", run_dir / "brief.yaml")
    t0 = time.monotonic()
    app_proc = ensure_app(cfg, log)
    max_takes = 1 + (cfg.get("retries", 2) if retries is None else retries)
    takes = []
    good = None
    try:
        for n in range(1, max_takes + 1):
            take_dir = run_dir / f"take{n}"
            take_dir.mkdir()
            log(f"take {n}/{max_takes} ({recorder})")
            res = run_take(cfg, take_dir, recorder, allow_paid, log)
            res["take"] = n
            (take_dir / "steps.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            takes.append(res)
            if res["ok"] and res.get("video"):
                good = res
                break
            # Failed take: keep the file but mark it so it is never edited by mistake.
            if res.get("video") and Path(res["video"]).exists():
                failed = Path(res["video"])
                dest = take_dir / ("FAILED_" + failed.name)
                shutil.move(str(failed), dest)
                res["video"] = str(dest)
                (take_dir / "steps.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        if app_proc:
            app_proc.terminate()
    summary = {
        "project": cfg["project"], "scenario": str(scenario_path), "run_dir": str(run_dir),
        "recorder": recorder, "takes": len(takes), "retakes": len(takes) - 1,
        "ok": bool(good), "good_take": good["take"] if good else None,
        "video": good.get("video") if good else None,
        "record_wall_s": round(time.monotonic() - t0, 2),
    }
    if good:
        # Move the recording next to its log so a run folder is self-contained.
        src = Path(good["video"])
        dest = run_dir / f"{slug(cfg['project'])}_{stamp}{src.suffix}"
        if src.exists():
            shutil.move(str(src), dest)
        shutil.copy(run_dir / f"take{good['take']}" / "events.jsonl", run_dir / "events.jsonl")
        summary["video"] = str(dest)
        (run_dir / "log.json").write_text(json.dumps({**summary, "steps": good["steps"],
                                                      "t_last": good.get("t_last"),
                                                      "clock_drift_s": good.get("clock_drift_s"),
                                                      "capture_size": good.get("capture_size"),
                                                      "versions": good.get("versions"),
                                                      "skipped_paid": good.get("skipped_paid"),
                                                      "sync_start": good.get("sync_start"),
                                                      "sync_end": good.get("sync_end")},
                                                     ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (ROOT / "runs" / "LATEST.txt").write_text(str(run_dir), encoding="utf-8")
    return run_dir
