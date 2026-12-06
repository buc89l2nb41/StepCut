"""Planning chat with an agent, one conversation per project.

Two engines, picked per message from the UI's model menu:
  claude  Claude Code signed in on this PC: `claude -p --output-format stream-json --resume <session>`.
          Runs on the signed-in plan only (no CLAUDE*/ANTHROPIC* variables are passed on), with the
          stepcut MCP tools and read-only file tools; shell, edits and the web are off.
  cursor  `cursor-agent -p --output-format stream-json --resume <chat id>`, limited by .cursor/cli.json.
Each engine keeps its own conversation id; switching engines hands over the recent messages.
History is kept in demos/<project>/chat/messages.jsonl.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from .core import ROOT, chat_model, find_claude, is_claude, log_err, project_dir
from .envfile import load_env

PREAMBLE = (
    "[StepCut UI] 프로젝트: {project}. AGENTS.md 규칙을 따릅니다. 사람이 하지 말라고 한 것은 하지 않습니다. "
    "생각 중간 메모를 포함해 모든 글은 한국어로 씁니다. "
    "[영상을 한 번에 만들어 달라는 부탁] 먼저 get_project와 대상 저장소의 README(brief.repo)를 읽고 무엇을 보여 줄지, "
    "돈이 드는 단계(바깥 유료 AI 호출 등)가 필요한지 판단합니다. 그다음 propose_plan으로 계획(무엇을 보여 줄지, 유료 단계, 걸릴 시간)을 "
    "올리고 짧게 알린 뒤 턴을 끝냅니다. 이때는 아직 파일을 바꾸지 않습니다. "
    "사람이 시작을 누르면 '[시작 확인]' 메시지가 옵니다. 그때부터는 묻지 말고 끝까지 진행합니다: "
    "set_feature로 꼭 보여 줄 기능 → write_scenario → dry_run(get_job wait_s=50으로 기다림, 실패하면 고쳐서 다시) → "
    "run_scenario(recorder=screencast, hidden=true; 앱이 desktop: 화면이면 recorder=screen) → get_job wait_s=50으로 끝날 때까지 기다림 → "
    "get_run / get_frames로 장면 확인 → set_caption / edit_step / set_order / set_global → render → check(오류가 없을 때까지) → "
    "render(quality=final). 유료를 허락받지 않았으면 paid: true 단계는 저절로 빠집니다. 끝나면 길이, 검사 결과, 사람이 눈으로 볼 것을 짧게 알립니다. "
    "[수정 부탁] 메시지 앞에 [영상 위치: ...]가 붙어 있으면 사람이 말하는 '여기'는 그 지점입니다. get_frames로 그 장면을 보고 "
    "set_caption / edit_step / set_global → render → check 순서로 고칩니다. "
    "장면 순서를 바꾸려면 set_order, 다른 녹화에서 더 잘 나온 장면을 쓰려면 step_takes로 찾은 뒤 edit_step(take_from=...)을 씁니다. 사람이 타임라인에서 컷을 직접 고쳤으면(get_run의 clips) 순서·길이는 set_clips로 고칩니다. "
    "이렇게도 고칠 수 없으면(어느 녹화에도 없는 장면, 화면이 잘못 찍힘) 이유를 말하고, 시나리오를 고쳐 다시 시험 실행과 녹화를 합니다. "
    "녹화: 시험 실행(dry_run)을 모두 통과한 시나리오는 run_scenario(recorder=screencast, hidden=true)로 사람 승인 없이 직접 녹화합니다. "
    "돈이 드는 단계(paid)를 넣거나, 진짜 화면을 쓰는 녹화(recorder=screen, 데스크톱 앱, desktop:)는 사람의 시작 버튼이나 ④ 승인·녹화가 있어야 하니 그때는 눌러 달라고 합니다. "
    "dry_run은 보이지 않는 브라우저에서 돌아 화면을 가리지 않습니다. 참고 자료(references, style)는 view_reference로 봅니다. "
    "UI는 6단계(①무엇을 보여 줄까 ②어떻게 찍을까 ③시험 실행 ④승인하고 녹화 ⑤다듬기 ⑥완성)로 진행 상황을 보여 주고, 매 메시지 앞에 사람이 보고 있는 단계가 붙습니다. "
    "답은 한국어로, 짧게, 무엇을 바꿨는지와 사람이 정할 것을 분명히 적어 주세요.\n\n"
)


def _env() -> dict:
    env = dict(os.environ)
    vals = load_env(ROOT)
    if vals.get("CURSOR_API_KEY"):
        env["CURSOR_API_KEY"] = vals["CURSOR_API_KEY"]
    return env


def _claude_env() -> dict:
    # no API key or Claude Code session variables: only the plan signed in on this PC can be used
    return {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "ANTHROPIC"))}


def _claude_exe() -> str:
    exe = find_claude()
    if not exe:
        raise FileNotFoundError("이 PC에서 Claude Code(claude.exe)를 찾지 못했습니다")
    return exe


CLAUDE_TOOLS = ["Read", "Glob", "Grep"]
CLAUDE_DENY = ["Read(**/.env)", "Read(**/.env.*)", "Read(//**/.env)", "Read(//**/.env.*)"]


def _kill(proc: subprocess.Popen) -> None:
    if os.name == "nt":  # the agent's MCP server is a child process: stop the whole tree
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.terminate()


def _exe() -> str:
    exe = shutil.which("cursor-agent") or shutil.which("cursor-agent.cmd")
    if not exe:
        raise FileNotFoundError("cursor-agent is not on PATH")
    return exe


def _tool_name(tc: dict) -> str:
    for key, val in tc.items():
        if key.endswith("ToolCall") and isinstance(val, dict):
            args = val.get("args", {}) or {}
            if key == "mcpToolCall":
                return args.get("toolName") or args.get("name", "mcp")
            if key == "getMcpToolsToolCall":
                return f"(lookup {args.get('toolName', '')})"
            return key.replace("ToolCall", "")
    return "tool"


class Chat:
    def __init__(self, project: str):
        self.project = project
        self.dir = project_dir(project) / "chat"
        self.dir.mkdir(exist_ok=True)
        self.lock = threading.Lock()
        self.live: dict | None = None
        self.proc: subprocess.Popen | None = None

    # ---- storage
    @property
    def chat_id(self) -> str | None:
        p = self.dir / "chat_id"
        return p.read_text(encoding="utf-8").strip() if p.exists() else None

    @property
    def claude_session(self) -> str | None:
        p = self.dir / "claude_session"
        return p.read_text(encoding="utf-8").strip() if p.exists() else None

    def _recap(self) -> str:
        """Recent messages, for an engine joining a conversation the other one started."""
        prev = self.messages()[:-1][-10:]
        if not prev:
            return ""
        lines = [f"- {'사람' if m['role'] == 'user' else '에이전트'}: {(m.get('text') or '').strip()[:600]}" for m in prev]
        return "[지금까지의 대화(다른 에이전트와 나눈 것)]\n" + "\n".join(lines) + "\n\n"

    def _new_chat(self) -> str:
        out = subprocess.run([_exe(), "create-chat"], env=_env(), capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60).stdout.strip()
        cid = out.splitlines()[-1].strip() if out else ""
        if len(cid) < 8:
            raise RuntimeError("cursor-agent create-chat returned no id (is CURSOR_API_KEY set?)")
        (self.dir / "chat_id").write_text(cid, encoding="utf-8")
        return cid

    def messages(self) -> list[dict]:
        p = self.dir / "messages.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def _append(self, msg: dict) -> None:
        with (self.dir / "messages.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(msg, ensure_ascii=False) + "\n")

    def reset(self) -> None:
        if self.live and self.live.get("running"):
            raise RuntimeError("a turn is running")
        for n in ("chat_id", "claude_session", "messages.jsonl"):
            (self.dir / n).unlink(missing_ok=True)

    # ---- turns
    def send(self, text: str, kind: str = "user", model: str | None = None, context: str | None = None) -> dict:
        with self.lock:
            if self.live and self.live.get("running"):
                return {"ok": False, "error": "agent is still answering"}
            use = chat_model(model)
            first = (self.claude_session if is_claude(use) else self.chat_id) is None
            self._append({"role": "user", "kind": kind, "text": text, "model": use,
                          "at": datetime.now().isoformat(timespec="seconds")})
            self.live = {"running": True, "text": "", "tools": [], "started": time.time(), "error": None,
                         "model_id": use}
            turn = self._claude_turn if is_claude(use) else self._turn
            threading.Thread(target=turn, args=(text, first, use, context), daemon=True).start()
            return {"ok": True}

    def _turn(self, text: str, first: bool, model: str, context: str | None = None) -> None:
        live = self.live
        try:
            cid = self.chat_id or self._new_chat()
            prompt = (PREAMBLE.format(project=self.project) + self._recap() if first else
                      f"[StepCut UI · {self.project}] ") + (f"[지금 단계: {context}] " if context else "") + text
            cmd = [_exe(), "-p", "--output-format", "stream-json", "--stream-partial-output", "--trust",
                   "--approve-mcps", "--workspace", str(ROOT), "--resume", cid, "--model", model]
            cmd.append(prompt)
            self.proc = subprocess.Popen(cmd, env=_env(), cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         text=True, encoding="utf-8", errors="replace")
            final = None
            for line in self.proc.stdout:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                t = ev.get("type")
                if t == "system" and ev.get("subtype") == "init":
                    live["model"] = ev.get("model")
                elif t == "assistant" and ev.get("timestamp_ms") is not None:
                    piece = "".join(c.get("text", "") for c in ev.get("message", {}).get("content", [])
                                    if c.get("type") == "text")
                    seg = live.setdefault("_seg", "")
                    if piece and seg and piece == seg:
                        continue  # full message repeating the deltas just streamed
                    live["text"] += piece
                    live["_seg"] = seg + piece
                elif t == "tool_call":
                    name = _tool_name(ev.get("tool_call", {}))
                    if name.startswith("(lookup"):
                        continue
                    live["_seg"] = ""
                    if ev.get("subtype") == "started":
                        live["tools"].append({"id": ev.get("call_id"), "name": name, "state": "running"})
                    else:
                        for tl in live["tools"]:
                            if tl["id"] == ev.get("call_id"):
                                tl["state"] = "done"
                elif t == "result":
                    final = ev.get("result")
                    if ev.get("is_error"):
                        live["error"] = str(final)[:500]
            self.proc.wait()
            if self.proc.returncode and not final:
                err = (self.proc.stderr.read() or "").strip()[-600:]
                live["error"] = live["error"] or f"cursor-agent exited {self.proc.returncode}: {err}"
            if final:
                live["text"] = final
        except Exception as exc:  # noqa: BLE001
            live["error"] = f"{type(exc).__name__}: {exc}"
            log_err(live["error"])
        finally:
            self._finish(live)

    def _finish(self, live: dict) -> None:
        live["running"] = False
        live["seconds"] = round(time.time() - live["started"], 1)
        self._append({"role": "agent", "text": live["text"] or "", "tools": [x["name"] for x in live["tools"]],
                      "error": live["error"], "model": live.get("model"), "seconds": live["seconds"],
                      "at": datetime.now().isoformat(timespec="seconds")})

    def _claude_turn(self, text: str, first: bool, model: str, context: str | None = None) -> None:
        live = self.live
        try:
            rules = PREAMBLE.format(project=self.project)
            if (ROOT / "AGENTS.md").exists():
                rules = (ROOT / "AGENTS.md").read_text(encoding="utf-8") + "\n\n" + rules
            prompt = ((self._recap() if first else "") + f"[StepCut UI · {self.project}] "
                      + (f"[지금 단계: {context}] " if context else "") + text)
            cmd = [_claude_exe(), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                   "--permission-mode", "dontAsk", "--setting-sources", "project",
                   "--strict-mcp-config", "--mcp-config", str(ROOT / ".mcp.json"),
                   "--tools", ",".join(CLAUDE_TOOLS),
                   "--allowedTools", ",".join(CLAUDE_TOOLS + ["mcp__stepcut"]),
                   "--disallowedTools", ",".join(CLAUDE_DENY),
                   "--append-system-prompt", rules]
            if ":" in model:  # "claude:sonnet" -> --model sonnet; plain "claude" keeps Claude Code's own default
                cmd += ["--model", model.split(":", 1)[1]]
            if not first:
                cmd += ["--resume", self.claude_session]
            self.proc = subprocess.Popen(cmd, env=_claude_env(), cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
            self.proc.stdin.write(prompt)
            self.proc.stdin.close()
            final = None
            for line in self.proc.stdout:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                t = ev.get("type")
                if ev.get("session_id"):
                    (self.dir / "claude_session").write_text(ev["session_id"], encoding="utf-8")
                if t == "system" and ev.get("subtype") == "init":
                    live["model"] = ev.get("model")
                elif t == "stream_event":
                    e = ev.get("event", {})
                    if e.get("type") == "content_block_start" and e.get("content_block", {}).get("type") == "text":
                        if live["text"] and not live["text"].endswith("\n\n"):
                            live["text"] += "\n\n"
                    elif e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                        live["text"] += e["delta"].get("text", "")
                elif t == "assistant":
                    for c in ev.get("message", {}).get("content", []):
                        if c.get("type") == "tool_use":
                            live["tools"].append({"id": c.get("id"), "state": "running",
                                                  "name": c.get("name", "tool").replace("mcp__stepcut__", "")})
                elif t == "user":
                    for c in ev.get("message", {}).get("content", []) or []:
                        if isinstance(c, dict) and c.get("type") == "tool_result":
                            for tl in live["tools"]:
                                if tl["id"] == c.get("tool_use_id"):
                                    tl["state"] = "done"
                elif t == "result":
                    final = ev.get("result")
                    if ev.get("is_error"):
                        live["error"] = str(final or ev.get("subtype"))[:500]
            self.proc.wait()
            if self.proc.returncode and not final and not live["error"]:
                err = (self.proc.stderr.read() or "").strip()[-600:]
                hint = " (Claude 앱에서 로그인을 확인해 주세요)" if "log" in err.lower() or "auth" in err.lower() else ""
                live["error"] = f"claude exited {self.proc.returncode}: {err}{hint}"
            if final:
                live["text"] = final
        except Exception as exc:  # noqa: BLE001
            live["error"] = f"{type(exc).__name__}: {exc}"
            log_err(live["error"])
        finally:
            self._finish(live)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            _kill(self.proc)

    def state(self) -> dict:
        return {"messages": self.messages(), "live": self.live, "chat_id": self.chat_id,
                "claude_session": self.claude_session}


_CHATS: dict[str, Chat] = {}


def chat_for(project: str) -> Chat:
    key = project.lower()
    if key not in _CHATS:
        _CHATS[key] = Chat(key)
    return _CHATS[key]
