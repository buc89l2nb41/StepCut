"""The six steps of making one video, worked out from files StepCut already keeps.

  1 brief     what to show        brief.yaml has must_show items
  2 scenario  how to shoot it     scenario.yaml exists and tags every must_show feature
  3 dry       test run            a headless run of *this* scenario passed (.dryrun.json)
  4 record    approve and record  approved, and a real recording of this scenario exists
  5 polish    review and fix      that recording's preview passes check after the last edit
  6 final     finish              final.mp4 rendered after the last edit

Changing scenario.yaml makes steps 3-6 stale on their own, because each one is tied to the
scenario's sha256. Edits are carried over to a new recording by step id (carry_edits).
"""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime
from pathlib import Path

import yaml

from .yamlio import load_file
from .core import approval_state, project_run_events, run_id, scenario_hash, slug

STEPS = [
    ("brief", "무엇을 보여 줄까"),
    ("scenario", "어떻게 찍을까"),
    ("dry", "시험 실행"),
    ("record", "승인하고 녹화"),
    ("polish", "다듬기"),
    ("final", "완성"),
]


def _yaml(p: Path) -> dict:
    return load_file(p)


def _sha(p: Path) -> str | None:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


# ------------------------------------------------------------------ test runs
def save_dry(d: Path, sha: str, result: dict) -> None:
    rec = {"sha256": sha, "ok": bool(result.get("ok")), "run": result.get("run"),
           "failed": [s["id"] for s in result.get("steps", []) if not s.get("ok")],
           "error": result.get("error"), "at": datetime.now().isoformat(timespec="seconds")}
    (d / ".dryrun.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")


def dry_state(d: Path) -> dict:
    p = d / ".dryrun.json"
    if not p.exists() or not (d / "scenario.yaml").exists():
        return {"passed": False, "ran": False}
    r = json.loads(p.read_text(encoding="utf-8"))
    same = r.get("sha256") == scenario_hash(d)
    return {"passed": same and r.get("ok", False), "ran": True, "stale": not same, "ok": r.get("ok"),
            "failed": r.get("failed", []), "error": r.get("error"), "at": r.get("at"), "run": r.get("run")}


# ------------------------------------------------------------------ runs
def project_runs(d: Path) -> list[Path]:
    """Real recordings (not test runs) of a project, newest first."""
    out = []
    for ev in project_run_events(d):
        r = ev.parent
        s = json.loads((r / "summary.json").read_text(encoding="utf-8")) if (r / "summary.json").exists() else {}
        if s.get("recorder") in (None, "playwright") or not s.get("ok", True):
            continue
        out.append(r)
    return sorted(out, key=lambda p: p.name, reverse=True)


def _mtime(p: Path) -> float:
    return p.stat().st_mtime if p.exists() else 0.0


def run_state(r: Path, current_sha: str | None) -> dict:
    out = r / "out"
    chk = json.loads((out / "check.json").read_text(encoding="utf-8")) if (out / "check.json").exists() else None
    edited = max(_mtime(r / "edit.yaml"), _mtime(r / "log.json"))
    checked_after_edit = bool(chk) and chk.get("checked_at", 0) >= edited
    final_fresh = (out / "final.mp4").exists() and _mtime(out / "final.mp4") >= edited
    return {
        "run": run_id(r), "current": _sha(r / "scenario.yaml") == current_sha,
        "preview": (out / "preview.mp4").exists(), "final": (out / "final.mp4").exists(),
        "final_fresh": final_fresh, "check_ok": bool(chk and chk.get("ok")) and checked_after_edit,
        "checked": bool(chk), "check_stale": bool(chk) and not checked_after_edit,
        "carried_from": _yaml(r / "edit.yaml").get("carried_from"),
        "upload_kit": (out / "upload").is_dir(),
    }


def stage(d: Path, run: str | None = None) -> dict:
    """Status of the six steps for a project (and the chosen or newest recording)."""
    brief = _yaml(d / "brief.yaml")
    must = [f["id"] for f in brief.get("must_show", []) or [] if isinstance(f, dict) and f.get("id")]
    scen = _yaml(d / "scenario.yaml")
    tagged = {s.get("feature") for s in scen.get("steps", []) or []}
    missing = [m for m in must if m not in tagged]
    sha = scenario_hash(d) if (d / "scenario.yaml").exists() else None
    dry = dry_state(d)
    appr = approval_state(d)
    runs = project_runs(d)
    chosen = next((r for r in runs if run_id(r) == run), None) if run else None
    if chosen is None:
        chosen = next((r for r in runs if _sha(r / "scenario.yaml") == sha), runs[0] if runs else None)
    rs = run_state(chosen, sha) if chosen else None
    recorded = bool(rs and rs["current"])

    st = {
        "brief": {"done": bool(must), "note": f"꼭 보여 줄 기능 {len(must)}개" if must else "꼭 보여 줄 기능을 정해 주세요"},
        "scenario": {"done": bool(scen.get("steps")) and not missing,
                     "note": ("시나리오가 아직 없습니다" if not scen.get("steps") else
                              f"시나리오에 빠진 기능: {', '.join(missing)}" if missing else
                              f"단계 {len(scen['steps'])}개, 꼭 보여 줄 기능 모두 포함")},
        # a finished recording of this scenario has run every step for real, so it counts as a pass
        # (recordings made from the CLI or an agent never wrote .dryrun.json)
        "dry": {"done": dry["passed"] or recorded, "stale": dry.get("stale", False) and not recorded,
                "note": ("지금 시나리오로 모든 단계 통과" if dry["passed"] else
                         "지금 시나리오로 찍은 녹화가 있어 통과로 봅니다" if recorded else
                         "시나리오가 바뀌어 다시 시험해야 합니다" if dry.get("stale") else
                         f"실패한 단계: {', '.join(dry.get('failed') or []) or dry.get('error') or '?'}" if dry.get("ran") else
                         "아직 시험하지 않았습니다")},
        "record": {"done": bool(appr["approved"] and rs and rs["current"]),
                   "stale": bool(appr.get("stale") or (rs and not rs["current"])),
                   "note": ("승인 전입니다" if not appr["approved"] and not appr.get("stale") else
                            "시나리오가 바뀌어 다시 승인해야 합니다" if appr.get("stale") else
                            "승인됨, 아직 녹화하지 않았습니다" if not rs or not rs["current"] else
                            f"녹화 {rs['run'].split('/')[-1]}")},
        "polish": {"done": bool(rs and rs["current"] and rs["check_ok"]),
                   "stale": bool(rs and rs["check_stale"]),
                   "note": ("녹화가 없습니다" if not rs else
                            "편집을 바꾼 뒤 다시 검사해야 합니다" if rs["check_stale"] else
                            "검사 통과" if rs["check_ok"] else
                            "검사에 오류가 있습니다" if rs["checked"] else "아직 검사하지 않았습니다")},
        "final": {"done": bool(rs and rs["current"] and rs["final_fresh"]),
                  "note": ("최종 영상 완성" + (" · 업로드 준비됨" if rs and rs["upload_kit"] else "")
                           if rs and rs["final_fresh"] else
                           "편집이 바뀌어 최종 렌더를 다시 해야 합니다" if rs and rs["final"] else "최종 렌더 전")},
    }
    order = [k for k, _ in STEPS]
    # a step only counts once everything before it is done
    blocked = False
    for k in order:
        if blocked:
            st[k]["done"] = False
        blocked = blocked or not st[k]["done"]
    current = next((k for k in order if not st[k]["done"]), "final")
    return {"steps": [{"key": k, "title": t, "n": i + 1, **st[k]} for i, (k, t) in enumerate(STEPS)],
            "current": current, "current_n": order.index(current) + 1, "run": rs, "dry": dry,
            "approval": appr, "missing_features": missing,
            "runs": [run_state(r, sha) for r in runs]}


def label(d: Path) -> str:
    s = stage(d)
    return f"{s['current_n']} {dict(STEPS)[s['current']]}"


# ------------------------------------------------------------------ carry edits to a new recording
def carry_edits(new_run: Path, log=print) -> dict | None:
    """Copy edit.yaml decisions from the newest earlier recording of the same project.

    Global settings come over as they are; per-step overrides only for step ids the new
    recording still has. Returns what was carried, or None when there is nothing to carry.
    """
    from .edit import default_edit, save_edit
    proj = new_run.parent
    prev = None
    for r in sorted(proj.iterdir(), key=lambda p: p.name, reverse=True):
        if r == new_run or not r.is_dir() or r.name >= new_run.name or not (r / "edit.yaml").exists():
            continue
        s = json.loads((r / "summary.json").read_text(encoding="utf-8")) if (r / "summary.json").exists() else {}
        if s.get("recorder") in (None, "playwright"):
            continue
        prev = r
        break
    if not prev:
        return None
    old = _yaml(prev / "edit.yaml")
    if not old.get("steps") and old.get("global") == default_edit(prev).get("global"):
        return None  # nothing was edited there
    ids = {s["id"] for s in json.loads((new_run / "log.json").read_text(encoding="utf-8")).get("steps", [])}
    fresh = default_edit(new_run)
    g = {**fresh["global"], **(old.get("global") or {})}
    # footage borrowed from older takes stays with the old recording: the new one has its own
    kept = {k: {kk: vv for kk, vv in v.items() if kk != "from"} for k, v in (old.get("steps") or {}).items()
            if k in ids and isinstance(v, dict)}
    kept = {k: v for k, v in kept.items() if v}
    # the scenario's own per-step edits stay; earlier hand edits win where both set a key
    steps = {k: {**(fresh["steps"].get(k) or {}), **(kept.get(k) or {})} for k in {*fresh["steps"], *kept}}
    skipped = sorted(k for k in (old.get("steps") or {}) if k not in ids)
    data = {"global": g, "steps": steps, "carried_from": run_id(prev), "carry_skipped": skipped}
    if old.get("order"):
        data["order"] = [x for x in old["order"] if x in ids]
    save_edit(new_run, data)
    with (new_run / "edit_history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": time.time(), "op": "carry_edits", "from": run_id(prev),
                            "steps": sorted(kept), "skipped": skipped}, ensure_ascii=False) + "\n")
    log(f"carried edits from {run_id(prev)}: {len(kept)} steps" + (f", skipped {skipped}" if skipped else ""))
    return {"from": run_id(prev), "steps": sorted(kept), "skipped": skipped}


# ------------------------------------------------------------------ upload kit
def upload_kit(run_dir: Path) -> dict:
    """Everything needed to upload by hand: video, title, description, captions, thumbnail."""
    out = run_dir / "out"
    final = out / "final.mp4"
    if not final.exists():
        raise FileNotFoundError("render the final video first")
    brief = _yaml(run_dir / "brief.yaml")
    kit = out / "upload"
    kit.mkdir(exist_ok=True)
    title = brief.get("title") or brief.get("project") or "demo"
    tagline = brief.get("tagline", "")
    shown = [f.get("what") for f in brief.get("must_show", []) or [] if isinstance(f, dict) and f.get("what")]
    links = brief.get("links", []) or []
    desc = "\n".join(x for x in [
        tagline, "",
        *(["영상에서 보여 주는 것:"] + [f"- {w}" for w in shown] + [""] if shown else []),
        *([f"https://{l}" if not str(l).startswith("http") else str(l) for l in links]),
    ]).strip() + "\n"
    name = slug(title)
    shutil.copy2(final, kit / f"{name}.mp4")
    (kit / "title.txt").write_text(f"{title} - {tagline}".strip(" -") + "\n", encoding="utf-8")
    (kit / "description.txt").write_text(desc, encoding="utf-8")
    if (out / "captions.srt").exists():
        shutil.copy2(out / "captions.srt", kit / f"{name}.ko.srt")
    if (out / "intro.png").exists():
        shutil.copy2(out / "intro.png", kit / "thumbnail.png")
    return {"ok": True, "folder": str(kit), "files": sorted(p.name for p in kit.iterdir()),
            "title": (kit / "title.txt").read_text(encoding="utf-8").strip(), "description": desc}
