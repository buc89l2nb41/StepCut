"""Shared by the MCP server and the web UI: paths, approval gate, background jobs."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMOS = ROOT / "demos"
RUNS = ROOT / "runs"


DEFAULT_AGENT_MODEL = "composer-2.5"  # Cursor model used unless STEPCUT_AGENT_MODEL or the UI picks another
CLAUDE = "claude"  # chat model id for the Claude Code signed in on this PC (its own default model)
DEFAULT_CHAT_MODEL = CLAUDE  # what the UI chat uses unless STEPCUT_CHAT_MODEL or the menu picks another


def agent_model(override: str | None = None) -> str:
    """Cursor model for `stepcut agent`."""
    from .envfile import load_env
    return override or load_env(ROOT).get("STEPCUT_AGENT_MODEL") or DEFAULT_AGENT_MODEL


def chat_model(override: str | None = None) -> str:
    """Model for the UI chat: "claude" (Claude Code) or a Cursor model id."""
    from .envfile import load_env
    return override or load_env(ROOT).get("STEPCUT_CHAT_MODEL") or DEFAULT_CHAT_MODEL


def is_claude(model: str | None) -> bool:
    return bool(model) and (model == CLAUDE or model.startswith(CLAUDE + ":"))


def find_claude() -> str | None:
    """claude.exe signed in on this PC: ~/.local/bin, the Claude desktop app's copy, then PATH."""
    import os
    import re
    import shutil
    exe = "claude.exe" if os.name == "nt" else "claude"
    found = [os.environ.get("STEPCUT_CLAUDE"), str(Path.home() / ".local" / "bin" / exe)]
    app = Path(os.environ.get("APPDATA", "")) / "Claude" / "claude-code"  # comes with the Claude desktop app
    if os.environ.get("APPDATA") and app.is_dir():
        vers = sorted((v for v in app.iterdir() if re.fullmatch(r"\d+\.\d+\.\d+", v.name)),
                      key=lambda v: tuple(int(x) for x in v.name.split(".")), reverse=True)
        if vers:
            found += [str(sub / exe) for sub in vers[0].iterdir()]
    found.append(shutil.which("claude"))
    return next((f for f in found if f and Path(f).is_file()), None)


_MODELS: dict = {}


def cursor_models() -> list[dict]:
    """`cursor-agent --list-models`, cached for 10 minutes."""
    import os
    import re
    import shutil
    import subprocess
    if _MODELS.get("at", 0) > time.time() - 600:
        return _MODELS["items"]
    from .envfile import load_env
    env = {**os.environ, "NO_COLOR": "1"}
    key = load_env(ROOT).get("CURSOR_API_KEY")
    if key:
        env["CURSOR_API_KEY"] = key
    exe = shutil.which("cursor-agent") or shutil.which("cursor-agent.cmd")
    if not exe:
        raise FileNotFoundError("cursor-agent is not on PATH")
    res = subprocess.run([exe, "--list-models"], env=env, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    out = re.sub(r"\x1b\[[0-9;]*m", "", res.stdout)  # colour codes appear when FORCE_COLOR is set
    items = []
    for line in out.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9][\w.\-\[\]=,]*)\s+-\s+(.+?)\s*$", line)
        if m:
            items.append({"id": m[1], "name": m[2].replace("​", "").strip()})
    if not items:  # not signed in, network: say why, and ask again next time
        raise RuntimeError((res.stderr or res.stdout or f"cursor-agent exited {res.returncode}").strip()[-300:])
    _MODELS.update(at=time.time(), items=items)
    return items


def slug(name: str) -> str:
    """Folder-safe project name for runs/ (letters, digits, - and _)."""
    import re
    return re.sub(r"[^A-Za-z0-9_-]", "", name) or "project"


def project_run_events(d: Path) -> list[Path]:
    """events.jsonl of every run of a project, newest first.

    Recordings go to runs/<slug(scenario.project)>/, so look there as well as under the brief's
    project name: an agent may write the scenario with a different project value."""
    import yaml
    names: dict[str, str] = {}
    for f in ("brief.yaml", "scenario.yaml"):
        p = d / f
        data = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}) if p.exists() else {}
        name = slug(str(data.get("project") or d.name))
        names.setdefault(name.lower(), name)  # one folder on Windows whatever the case
    found = {e.resolve(): e for n in names.values() for e in RUNS.glob(f"{n}/*/events.jsonl")}
    return sorted(found.values(), key=lambda e: e.parent.name, reverse=True)


def log_err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def project_dirs() -> list[Path]:
    """Project folders under demos/ (none yet on a fresh clone: demos/ is not in git)."""
    if not DEMOS.is_dir():
        return []
    return sorted(p for p in DEMOS.iterdir() if p.is_dir() and not p.name.startswith("_"))


def project_dir(project: str) -> Path:
    d = DEMOS / project.lower()
    if not d.is_dir() or d.name.startswith("_"):
        known = [p.name for p in project_dirs()]
        raise FileNotFoundError(f"unknown project '{project}'. Known: {known}")
    return d


def run_dir(run: str) -> Path:
    d = (RUNS / run).resolve()
    if RUNS.resolve() not in d.parents or not (d / "log.json").exists():
        raise FileNotFoundError(f"unknown run '{run}' (use list_runs)")
    return d


def run_id(d: Path) -> str:
    return str(Path(d).resolve().relative_to(RUNS.resolve())).replace("\\", "/")


# ------------------------------------------------------------------ UI mode
UI_FLAG = RUNS / ".ui.json"


def _pid_alive(pid: int) -> bool:
    if sys.platform != "win32":
        import os
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return bool(ok) and code.value == 259  # STILL_ACTIVE


def ui_active() -> bool:
    """True while the StepCut web UI is running: recording is then a human button only."""
    try:
        return _pid_alive(int(json.loads(UI_FLAG.read_text(encoding="utf-8"))["pid"]))
    except Exception:
        return False


# ------------------------------------------------------------------ approval
def scenario_hash(d: Path) -> str:
    return hashlib.sha256((d / "scenario.yaml").read_bytes()).hexdigest()


def approval_state(d: Path) -> dict:
    p = d / ".approval.json"
    if not p.exists() or not (d / "scenario.yaml").exists():
        return {"approved": False}
    a = json.loads(p.read_text(encoding="utf-8"))
    same = a.get("sha256") == scenario_hash(d)
    return {"approved": same, "allow_paid": same and a.get("allow_paid", False), "at": a.get("at"),
            "stale": not same}


def approve(d: Path, allow_paid: bool = False, by: str = "cli") -> dict:
    """Human-only: called from the CLI or the UI's Approve button, never exposed as an MCP tool."""
    a = {"sha256": scenario_hash(d), "allow_paid": allow_paid,
         "at": datetime.now().isoformat(timespec="seconds"), "by": by}
    (d / ".approval.json").write_text(json.dumps(a, indent=2), encoding="utf-8")
    return approval_state(d)


# ------------------------------------------------------------------ one-request mode
AUTO_HOURS = 6  # how long a human "start" lets the agent record on its own


def save_proposal(d: Path, summary: str, features: list, paid: list, minutes: int | None) -> dict:
    """The agent's plan before it starts, shown to the human as a start card in the UI."""
    prop = {"summary": summary, "features": features, "paid": paid, "minutes": minutes,
            "at": datetime.now().isoformat(timespec="seconds")}
    (d / ".proposal.json").write_text(json.dumps(prop, ensure_ascii=False, indent=2), encoding="utf-8")
    return prop


def proposal(d: Path) -> dict | None:
    p = d / ".proposal.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def grant_auto(d: Path, allow_paid: bool) -> dict:
    """Human-only (UI start button): the agent may now approve and record this project by itself."""
    g = {"allow_paid": bool(allow_paid), "at": datetime.now().isoformat(timespec="seconds"), "by": "ui"}
    (d / ".auto.json").write_text(json.dumps(g, indent=2), encoding="utf-8")
    return g


def auto_grant(d: Path) -> dict | None:
    """The human's start grant if it is still fresh, else None."""
    p = d / ".auto.json"
    if not p.exists():
        return None
    g = json.loads(p.read_text(encoding="utf-8"))
    try:
        age = (datetime.now() - datetime.fromisoformat(g["at"])).total_seconds()
    except (KeyError, ValueError):
        return None
    return g if age < AUTO_HOURS * 3600 else None


# ------------------------------------------------------------------ jobs
JOBS: dict[str, dict] = {}
_record_lock = threading.Lock()


def start_job(kind: str, fn, exclusive: bool = False, **kw) -> dict:
    """Run fn(log=..., **kw) in a thread. exclusive jobs (recordings) never overlap."""
    if exclusive and _record_lock.locked():
        busy = next((j["id"] for j in JOBS.values() if j.get("exclusive") and j["state"] == "running"), "?")
        return {"ok": False, "error": f"another recording is running ({busy})"}
    jid = f"{kind}-{uuid.uuid4().hex[:6]}"
    job = {"id": jid, "kind": kind, "state": "running", "started": time.time(), "log": [],
           "exclusive": exclusive, "args": {k: str(v) for k, v in kw.items()}}
    JOBS[jid] = job

    def log(msg):
        job["log"].append(str(msg))
        log_err(msg)

    def work():
        if exclusive:
            _record_lock.acquire()
        try:
            job["result"] = fn(log=log, **kw)
            job["state"] = "done"
        except Exception as exc:  # noqa: BLE001
            job["state"] = "failed"
            job["error"] = f"{type(exc).__name__}: {exc}"
            log_err(traceback.format_exc())
        finally:
            if exclusive:
                _record_lock.release()
            job["seconds"] = round(time.time() - job["started"], 1)

    threading.Thread(target=work, daemon=True).start()
    return {"ok": True, "job": jid, "state": "running"}


def job_state(jid: str) -> dict:
    j = JOBS.get(jid)
    if not j:
        return {"ok": False, "error": f"unknown job {jid}"}
    out = {k: v for k, v in j.items() if k != "log"}
    out["log_tail"] = j["log"][-40:]
    out["elapsed_s"] = round((j.get("seconds") and j["started"] + j["seconds"] or time.time()) - j["started"], 1)
    return out


def dry_job(d: Path, log, headless: bool = True) -> dict:
    """Test run (Playwright's own low-quality recording). Headless by default so it never takes over the screen."""
    from .runner import run
    from .stages import save_dry
    sha = scenario_hash(d)  # the version being tested, even if the file changes meanwhile
    rd = run(d, recorder="playwright", allow_paid=False, retries=0, log=log, headless=headless)
    take = json.loads((rd / "take1" / "steps.json").read_text(encoding="utf-8"))
    res = {"ok": take["ok"], "run": run_id(rd), "error": take.get("error"),
           "steps": [{k: s.get(k) for k in ("id", "ok", "error", "screenshot", "t_start", "t_end")}
                     for s in take["steps"]]}
    save_dry(d, sha, res)
    return res


def record_job(d: Path, allow_paid: bool, log, recorder: str = "screen", hidden: bool = False,
               fps: int | None = None) -> dict:
    from .__main__ import full_run
    if recorder not in ("screen", "screencast"):
        raise ValueError(f"unknown recorder {recorder}")
    s = full_run(d, recorder=recorder, allow_paid=allow_paid, log=log, headless=hidden and recorder == "screencast",
                 fps=fps)
    if s.get("run_dir"):
        s["run"] = run_id(Path(s["run_dir"]))
    return s
