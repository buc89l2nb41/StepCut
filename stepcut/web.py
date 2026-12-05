"""Playwright driver for web projects.

Elements are found by role / label / text / CSS (never screen coordinates). Because the
recording hides the real mouse, a drawn cursor is moved to each element before it is
clicked so the viewer can follow the action.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Locator, Page, sync_playwright

from .events import MARKER_JS, PAGE_EVENTS_JS

ACTIONS = {"goto", "click", "hover", "type", "select", "upload", "scroll", "wait", "pause", "accept_dialogs",
           "drag", "move", "wheel", "press", "keys", "eval", "slide", "switch"}
GPU_ARGS = ["--use-angle=d3d11", "--enable-gpu", "--ignore-gpu-blocklist", "--mute-audio", "--hide-scrollbars"]

CURSOR_JS = r"""
(() => {
  if (window.__scCursor) return;
  const make = () => {
    if (window.__scHideCursor || document.getElementById('__sc_cursor')) return;
    const c = document.createElement('div');
    c.id = '__sc_cursor';
    const touch = navigator.maxTouchPoints > 0 && matchMedia('(pointer: coarse)').matches;
    c.innerHTML = touch
      ? '<div style="width:34px;height:34px;margin:-15px 0 0 -13px;border-radius:50%;background:rgba(255,255,255,.55);border:2px solid rgba(20,20,20,.55)"></div>'
      : '<svg width="28" height="28" viewBox="0 0 28 28"><path d="M4 2 L4 22 L9.5 17 L13 25 L16.5 23.5 L13 15.5 L20 15.5 Z" fill="#fff" stroke="#111" stroke-width="1.6" stroke-linejoin="round"/></svg>';
    Object.assign(c.style, {position:'fixed', left:'0', top:'0', width:'28px', height:'28px',
      zIndex:'2147483647', pointerEvents:'none', transform:'translate(-200px,-200px)',
      transition:'transform 0ms linear', filter:'drop-shadow(0 1px 2px rgba(0,0,0,.5))'});
    document.documentElement.appendChild(c);
  };
  window.__scCursor = {
    x: -200, y: -200,
    move(x, y, ms) { make(); const c = document.getElementById('__sc_cursor'); this.x = x; this.y = y; if (!c) return;
      c.style.transition = `transform ${ms}ms cubic-bezier(.4,0,.2,1)`;
      c.style.transform = `translate(${x - 4}px, ${y - 2}px)`; this.x = x; this.y = y; },
    pulse() { if (window.__scHideCursor) return; const r = document.createElement('div');
      Object.assign(r.style, {position:'fixed', left:(this.x-18)+'px', top:(this.y-18)+'px', width:'36px', height:'36px',
        borderRadius:'50%', border:'3px solid #ffd54a', zIndex:'2147483646', pointerEvents:'none',
        transition:'transform 380ms ease-out, opacity 380ms ease-out', transform:'scale(.4)', opacity:'1'});
      document.documentElement.appendChild(r); requestAnimationFrame(() => { r.style.transform='scale(1.3)'; r.style.opacity='0'; });
      setTimeout(() => r.remove(), 450); }
  };
  // while dragging, the drawn cursor follows the real mouse with no extra round trip per move
  addEventListener('mousemove', e => { const k = window.__scCursor; if (!k.follow) return; make();
    const c = document.getElementById('__sc_cursor'); if (!c) return; c.style.transition = 'none';
    c.style.transform = `translate(${e.clientX - 4}px, ${e.clientY - 2}px)`; k.x = e.clientX; k.y = e.clientY; }, true);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', make); else make();
})();
"""


class StepFailed(Exception):
    pass


def _scope(page: Page, target: Any):
    """A target dict with `frame: <part of the iframe URL>` is looked up inside that iframe."""
    if isinstance(target, dict) and target.get("frame"):
        part = target["frame"]
        fr = next((f for f in page.frames if part in f.url), None)
        if fr is None:
            raise StepFailed(f"no iframe whose URL contains {part!r}")
        return fr
    return page


def locate(page: Page, target: Any) -> Locator:
    page = _scope(page, target)
    if isinstance(target, str):
        loc = page.locator(target)
    elif isinstance(target, dict):
        exact = target.get("exact", False)
        if "role" in target:
            name = target.get("name")
            if isinstance(name, str) and name.startswith("/") and name.endswith("/"):
                name = re.compile(name[1:-1])
            loc = page.get_by_role(target["role"], name=name, exact=exact)
        elif "label" in target:
            loc = page.get_by_label(target["label"], exact=exact)
        elif "text" in target:
            loc = page.get_by_text(target["text"], exact=exact)
        elif "placeholder" in target:
            loc = page.get_by_placeholder(target["placeholder"], exact=exact)
        elif "alt" in target:
            loc = page.get_by_alt_text(target["alt"], exact=exact)
        elif "css" in target:
            loc = page.locator(target["css"])
        else:
            raise ValueError(f"unknown target: {target}")
        if "has_text" in target:
            loc = loc.filter(has_text=target["has_text"])
    else:
        raise ValueError(f"unknown target: {target!r}")
    nth = target.get("nth") if isinstance(target, dict) else None
    return loc.nth(nth) if nth is not None else loc.first


def browser_channel(pw) -> dict:
    """{} when Playwright's own Chromium is installed, else use the installed Google Chrome."""
    if Path(pw.chromium.executable_path).exists():
        return {}
    # Chrome shows a warning bar for --no-sandbox, so keep its sandbox on.
    return {"channel": "chrome", "chromium_sandbox": True}


def phone_layout(canvas: tuple[int, int], css: tuple[float, float], beside: bool = False) -> dict:
    """Where a phone view sits on the recording canvas: centred, nearly full height.

    beside=True (scenario `desktop:`): the phone sits on the left and the real screen, recorded at the
    same time, fills the rest (`desk_*` = its box on the canvas, 16:9)."""
    cw, ch = canvas
    margin = round(ch * 0.03)
    fh = ch - 2 * margin
    k = fh / css[1]
    fw = round(css[0] * k)
    lay = {"k": k, "ox": (cw - fw) / 2, "oy": margin, "max_w": fw, "max_h": fh}
    if beside:
        lay["ox"] = 2 * margin
        dx = lay["ox"] + fw + round(margin * 1.6)
        dw = (cw - 2 * margin - dx) // 2 * 2
        dh = round(dw * 9 / 16) // 2 * 2
        lay.update(desk_x=dx, desk_y=(ch - dh) // 2, desk_w=dw, desk_h=dh)
    return lay


class WebDriver:
    WINDOW_CLASS = "Chrome_WidgetWin_1"
    EXE = "chrome.exe"

    def __init__(self, cfg: dict, record_video_dir: Path | None = None, debug_port: int | None = None):
        self.cfg = cfg
        self.debug_port = debug_port  # extra DevTools port for the built-in screencast recorder
        self.window = cfg.get("window", {})
        self.record_video_dir = record_video_dir
        self._pw = None
        self._browser = None
        self.ctx = None
        self.views: dict[str, Page] = {}
        self.view = "main"
        self._profile = None
        self.events = None   # EventLog, attached once the recording clock runs
        self.on_switch = None  # runner hook: the recorder follows the visible view
        self.dpr = 1.0

    @property
    def page(self) -> Page | None:
        return self.views.get(self.view)

    @property
    def page_mode(self) -> bool:
        """window.mode: page = fixed page size at a set pixel ratio (hi-DPI screencast)."""
        return self.window.get("mode") == "page"

    def canvas(self) -> tuple[int, int]:
        """Size of the recorded picture in pixels."""
        if self.page_mode:
            s = float(self.window.get("scale", 1.0))
            return round(self.window.get("width", 1440) * s), round(self.window.get("height", 810) * s)
        return 1920, 1080

    def view_css(self, view: str | None = None) -> tuple[float, float]:
        pg = self.views[view or self.view]
        vp = pg.viewport_size
        if vp:
            return vp["width"], vp["height"]
        return tuple(pg.evaluate("() => [innerWidth, innerHeight]"))

    def px(self, x: float, y: float) -> list[int]:
        """Page CSS point -> pixel on the recorded canvas."""
        if self.view == "main":
            return [round(x * self.dpr), round(y * self.dpr)]
        lay = phone_layout(self.canvas(), self.view_css(), bool(self.cfg.get("desktop")))
        return [round(lay["ox"] + x * lay["k"]), round(lay["oy"] + y * lay["k"])]

    def screencast_size(self, view: str | None = None) -> tuple[int, int]:
        """maxWidth/maxHeight the screencast asks for while this view is shown."""
        view = view or self.view
        if view == "main":
            return self.canvas()
        lay = phone_layout(self.canvas(), self.view_css(view), bool(self.cfg.get("desktop")))
        return lay["max_w"], lay["max_h"]

    def wait(self, sec: float) -> None:
        """Waits on the page's own loop (time.sleep would stall Playwright's event pump)."""
        if sec > 0:
            self.page.wait_for_timeout(sec * 1000)

    # ---- lifecycle ---------------------------------------------------
    def _blur_js(self) -> str | None:
        sels = self.cfg.get("blur") or []
        if not sels:
            return None
        css = ",".join(sels) + "{filter:blur(7px)!important}"
        return ("(() => { const add = () => { if (document.getElementById('__sc_blur')) return;"
                " const st = document.createElement('style'); st.id = '__sc_blur'; st.textContent = %r;"
                " document.documentElement.appendChild(st); };"
                " if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', add); else add(); })();"
                % css)

    def _prep_context(self, ctx) -> None:
        if self.cfg.get("cursor") is False:  # games: show the page as a player sees it
            ctx.add_init_script("window.__scHideCursor = true;")
        ctx.add_init_script(CURSOR_JS)
        ctx.add_init_script(PAGE_EVENTS_JS)
        if self._blur_js():
            ctx.add_init_script(self._blur_js())

    def _prep_page(self, page: Page) -> None:
        page.set_default_timeout(15000)
        page.wait_for_load_state("domcontentloaded")
        if self.cfg.get("cursor") is False:
            page.evaluate("window.__scHideCursor = true;")
        page.evaluate(CURSOR_JS)
        page.evaluate(PAGE_EVENTS_JS)
        if self._blur_js():
            page.evaluate(self._blur_js())
        page.on("requestfinished", self._on_request)
        # A click that opens a file picker would show an OS dialog (with the user's folders) on screen.
        # With a listener attached, Playwright never shows it; uploads use set_input_files instead.
        page.on("filechooser", self._on_filechooser)

    def launch(self) -> None:
        self._pw = sync_playwright().start()
        if self.page_mode:
            self._launch_page_mode()
            return
        self._profile = tempfile.mkdtemp(prefix="stepcut-profile-")
        url = self.cfg["app"]["url"]
        scale = float(self.window.get("scale", 1.0))
        args = [f"--app={url}", f"--force-device-scale-factor={scale}", "--disable-infobars",
                "--no-first-run", "--no-default-browser-check", "--disable-features=Translate"]
        if self.window.get("fullscreen", True):
            args.append("--kiosk")  # full screen without the Esc toast or the exit (x) button
        else:
            w, h = self.window.get("width", 1600), self.window.get("height", 900)
            args += [f"--window-size={w},{h}", "--window-position=40,40"]
        kwargs: dict[str, Any] = dict(headless=False, args=args, no_viewport=True,
                                      ignore_default_args=["--enable-automation"],
                                      locale="ko-KR")
        headless = bool(self.cfg.get("_headless"))
        if headless:
            # Test runs: same 1920x1080 picture, but no window on the human's screen.
            kwargs = dict(headless=True, channel="chromium", locale="ko-KR", device_scale_factor=scale,
                          viewport={"width": round(1920 / scale), "height": round(1080 / scale)},
                          args=["--disable-features=Translate", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
        if self.debug_port:
            kwargs["args"] = kwargs["args"] + [f"--remote-debugging-port={self.debug_port}"]
        if self.record_video_dir:
            kwargs["record_video_dir"] = str(self.record_video_dir)
            kwargs["record_video_size"] = {"width": 1920, "height": 1080}
        # Without Playwright's own Chromium, the installed Chrome runs on a fresh temporary profile.
        kwargs.update(browser_channel(self._pw))
        self.ctx = self._pw.chromium.launch_persistent_context(self._profile, **kwargs)
        self._prep_context(self.ctx)
        page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.views["main"] = page
        if headless:
            page.goto(url, wait_until="domcontentloaded")
        self._prep_page(page)
        self.dpr = float(page.evaluate("() => devicePixelRatio"))

    def _launch_page_mode(self) -> None:
        """Fixed CSS page size (window.width x height) drawn at window.scale: a 1440x744 page at
        4/3 gives 1920x992 frames. Optional `phone:` view = a second, mobile-emulated page with touch."""
        w, h = int(self.window.get("width", 1440)), int(self.window.get("height", 810))
        scale = float(self.window.get("scale", 1.0))
        headless = bool(self.cfg.get("_headless") or self.window.get("headless"))
        # The scale is the browser's own pixel ratio (not emulation): the screencast then sends
        # frames at full size, e.g. 1920x992 for a 1440x744 page.
        args = ["--disable-features=Translate", "--no-first-run", "--no-default-browser-check",
                f"--force-device-scale-factor={scale}", f"--window-size={w},{h}"]
        if self.window.get("gpu", True):
            args += GPU_ARGS
        if self.debug_port:
            args.append(f"--remote-debugging-port={self.debug_port}")
        kw: dict[str, Any] = dict(headless=headless, args=args, ignore_default_args=["--enable-automation"])
        # The installed Chrome has the GPU path in headless mode too (Playwright's headless shell does not).
        chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if self.window.get("channel", "chrome") == "chrome" and chrome.exists():
            kw["channel"] = "chrome"
        else:
            kw.update(browser_channel(self._pw))
        self._browser = self._pw.chromium.launch(**kw)
        ctx_kw: dict[str, Any] = dict(no_viewport=True, locale="ko-KR")
        if self.record_video_dir:
            ctx_kw["record_video_dir"] = str(self.record_video_dir)
            cw, ch = self.canvas()
            ctx_kw["record_video_size"] = {"width": cw, "height": ch}
        self.ctx = self._browser.new_context(**ctx_kw)
        self._prep_context(self.ctx)
        page = self.ctx.new_page()
        self.views["main"] = page
        self._fit_window(page, w, h)
        page.goto(self.cfg["app"]["url"], wait_until="domcontentloaded", timeout=90000)
        self._prep_page(page)
        self.dpr = scale
        ph = self.cfg.get("phone")
        if ph:
            dev = dict(self._pw.devices[ph["device"]]) if ph.get("device") else {}
            dev.pop("default_browser_type", None)
            if ph.get("width"):
                dev.update(viewport={"width": ph["width"], "height": ph["height"]},
                           device_scale_factor=float(ph.get("scale", 3)), is_mobile=True, has_touch=True)
            pctx = self._browser.new_context(locale="ko-KR", **dev)
            self._prep_context(pctx)
            pp = pctx.new_page()
            # ${VAR} in the phone url keeps private addresses (e.g. a Tailscale IP) out of the scenario file
            pp.goto(os.path.expandvars(ph.get("url", self.cfg["app"]["url"])), wait_until="domcontentloaded", timeout=90000)
            self._prep_page(pp)
            self.views["phone"] = pp
        if self.window.get("warmup"):
            page.wait_for_timeout(float(self.window["warmup"]) * 1000)

    @staticmethod
    def _fit_window(page: Page, w: int, h: int) -> None:
        """Resize the browser window until the page itself is exactly w x h CSS pixels."""
        cdp = page.context.new_cdp_session(page)
        try:
            wid = cdp.send("Browser.getWindowForTarget")["windowId"]
            for _ in range(4):
                iw, ih = page.evaluate("() => [innerWidth, innerHeight]")
                if (iw, ih) == (w, h):
                    return
                b = cdp.send("Browser.getWindowBounds", {"windowId": wid})["bounds"]
                cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {
                    "left": 0, "top": 0, "width": b["width"] + w - iw, "height": b["height"] + h - ih}})
                page.wait_for_timeout(300)
            iw, ih = page.evaluate("() => [innerWidth, innerHeight]")
            # Window sizes snap to device pixels at fractional scales; 1-2 px over is scaled to fit.
            if abs(iw - w) > 3 or abs(ih - h) > 3:
                raise RuntimeError(f"page is {iw}x{ih}, wanted {w}x{h}")
        finally:
            cdp.detach()

    def _on_filechooser(self, _chooser) -> None:
        if self.events:
            self.events.emit("driver", "filechooser-suppressed")

    def _on_request(self, req) -> None:
        if not self.events or req.resource_type not in ("fetch", "xhr", "document"):
            return
        try:
            tm = req.timing
            resp = req.response()
        except Exception:
            return
        start = tm.get("startTime", 0)
        if start <= 0:
            return
        end = tm.get("responseEnd", -1)
        url = req.url.split("?")[0]
        self.events.emit_epoch("net", "request", start, method=req.method, url=url,
                               status=resp.status if resp else None,
                               ms=round(end, 1) if end and end > 0 else None)

    def drain_page_events(self) -> None:
        if not self.events:
            return
        try:
            items = self.page.evaluate("() => (window.__scEvents || []).splice(0)")
        except Exception:
            return
        for it in items:
            epoch = it.pop("epoch")
            typ = it.pop("type")
            if "x" in it:
                it["px"] = self.px(it["x"], it["y"])
            self.events.emit_epoch("page", typ, epoch, view=self.view if self.view != "main" else None, **it)

    def sync_marker(self, label: str, frames: int = 10) -> float:  # ~170 ms: long enough for 7 fps screencasts
        """Shows the magenta corner block; returns its paint time on the recording clock."""
        epoch = self.page.evaluate(MARKER_JS, frames)
        ev = self.events.emit_epoch("sync", "marker", epoch, label=label, frames=frames)
        return ev["t"]

    def target_id(self, view: str | None = None) -> str:
        pg = self.views[view or self.view]
        cdp = pg.context.new_cdp_session(pg)
        try:
            return cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        finally:
            cdp.detach()

    def window_title(self) -> str:
        return self.page.title()

    def close(self) -> str | None:
        video_path = None
        try:
            main = self.views.get("main")
            if main and main.video:
                video_path = main.video.path()
            if self.ctx:
                self.ctx.close()
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()
            if self._profile:
                shutil.rmtree(self._profile, ignore_errors=True)
        return str(video_path) if video_path else None

    # ---- cursor ------------------------------------------------------
    def _cursor_pos(self) -> list[float]:
        return self.page.evaluate("() => window.__scCursor ? [window.__scCursor.x, window.__scCursor.y] : [-200,-200]")

    def _move_xy(self, x: float, y: float, ms: int | None = None) -> None:
        pos = self._cursor_pos()
        dist = math.hypot(x - pos[0], y - pos[1]) if pos[0] > -100 else 600
        ms = int(min(900, max(280, dist * 0.7))) if ms is None else int(ms)
        if self.events:
            self.events.emit("driver", "cursor-move", px=self.px(x, y), ms=ms)
        self.page.evaluate("([x,y,ms]) => window.__scCursor && window.__scCursor.move(x,y,ms)", [x, y, ms])
        if not self._touch():
            self.page.mouse.move(x, y, steps=8)  # real hover state for the app
        self.wait(ms / 1000 + 0.08)
        self._last_px = self.px(x, y)

    def _point(self, loc: Locator, at: list | None = None) -> tuple[float, float]:
        loc.scroll_into_view_if_needed()
        box = loc.bounding_box()
        if not box:
            raise StepFailed("element has no box (not visible)")
        self._last_box = [round(v * self.dpr) for v in (box["x"], box["y"], box["width"], box["height"])]
        if isinstance(at, dict):  # {dx, dy}: CSS pixels from the element's centre
            return (box["x"] + box["width"] / 2 + float(at.get("dx", 0)),
                    box["y"] + box["height"] / 2 + float(at.get("dy", 0)))
        fx, fy = at or (0.5, 0.5)  # [fx, fy]: fraction of the element's box
        return box["x"] + box["width"] * fx, box["y"] + box["height"] * fy

    def _move_to(self, loc: Locator, at: list | None = None) -> None:
        x, y = self._point(loc, at)
        self._move_xy(x, y)

    def _touch(self) -> bool:
        return self.view != "main" or bool(self.cfg.get("_touch_main"))

    def _emit_target(self, kind: str, step: dict, **data) -> None:
        if self.events:
            self.events.emit("driver", kind, target=str(step.get("target")),
                             px=getattr(self, "_last_px", None), box=getattr(self, "_last_box", None),
                             view=self.view if self.view != "main" else None, **data)

    def _xy(self, step: dict) -> tuple[float, float]:
        """`point: [x, y]` or `point_js: "() => [x, y]"` (CSS px of the page or `frame:`)."""
        if "point_js" in step:
            x, y = _scope(self.page, step).evaluate(step["point_js"])
            return float(x), float(y)
        x, y = step["point"]
        return float(x), float(y)

    def _pulse(self) -> None:
        self.page.evaluate("() => window.__scCursor && window.__scCursor.pulse()")

    def _glide(self, pts: list[tuple[float, float]], seconds: float) -> None:
        """Mouse (button state unchanged) and drawn cursor along a path in `seconds` of real time.
        Positions come from the clock, so a busy page gets fewer moves, never a slower drag."""
        segs = list(zip(pts, pts[1:]))
        lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in segs]
        total = sum(lens) or 1.0
        bounds, acc = [], 0.0
        for ln in lens:
            bounds.append((acc / total, (acc + ln) / total))
            acc += ln
        follow = not self._touch()
        if follow:
            self.page.evaluate("() => { if (window.__scCursor) window.__scCursor.follow = true; }")
        t0 = time.monotonic()
        try:
            while True:
                u = min(1.0, (time.monotonic() - t0) / max(seconds, 0.05))
                i = next((j for j, (lo, hi) in enumerate(bounds) if u <= hi), len(segs) - 1)
                lo, hi = bounds[i]
                k = (u - lo) / ((hi - lo) or 1)
                k = k * k * (3 - 2 * k)
                (a, b) = segs[i]
                x, y = a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k
                self.page.mouse.move(x, y)
                if not follow:
                    self.page.evaluate("([x,y]) => window.__scCursor && window.__scCursor.move(x,y,0)", [x, y])
                if u >= 1.0:
                    break
                self.page.wait_for_timeout(12)
        finally:
            if follow:
                self.page.evaluate("() => { if (window.__scCursor) window.__scCursor.follow = false; }")
        self._last_px = self.px(*pts[-1])

    def _touch_drag(self, pts: list[tuple[float, float]], seconds: float, fingers: int = 1) -> None:
        """Touch drag along a path in real time via CDP touch events (Playwright has only tap).
        A second finger rides 44 CSS px to the right; the drawn round cursor follows the first."""
        cdp = self.page.context.new_cdp_session(self.page)
        def tps(x: float, y: float) -> list[dict]:
            return [{"x": x + 44 * i, "y": y, "id": i} for i in range(max(1, fingers))]
        segs = list(zip(pts, pts[1:])) or [(pts[0], pts[0])]
        lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in segs]
        total = sum(lens) or 1.0
        bounds, acc = [], 0.0
        for ln in lens:
            bounds.append((acc / total, (acc + ln) / total))
            acc += ln
        try:
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": tps(*pts[0])})
            t0 = time.monotonic()
            while True:
                u = min(1.0, (time.monotonic() - t0) / max(seconds, 0.05))
                i = next((j for j, (lo, hi) in enumerate(bounds) if u <= hi), len(segs) - 1)
                lo, hi = bounds[i]
                k = (u - lo) / ((hi - lo) or 1)
                k = k * k * (3 - 2 * k)
                (a, b) = segs[i]
                x, y = a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k
                cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": tps(x, y)})
                self.page.evaluate("([x,y]) => window.__scCursor && window.__scCursor.move(x,y,0)", [x, y])
                if u >= 1.0:
                    break
                self.page.wait_for_timeout(16)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        finally:
            cdp.detach()
        self._last_px = self.px(*pts[-1])

    # ---- actions -----------------------------------------------------
    def do(self, step: dict) -> None:
        action = step["do"]
        page = self.page
        self._last_px = self._last_box = None
        if action == "switch":
            to = step.get("to", "main")
            if to not in self.views:
                raise StepFailed(f"no view {to!r} (scenario needs a phone: section)")
            self.drain_page_events()
            self.view = to
            if self.on_switch:
                self.on_switch(to)
            self.page.bring_to_front()
            pos = self._cursor_pos()
            if pos[0] < -100:  # first time on this view: park the cursor so it is visible
                w, h = self.view_css()
                self.page.evaluate("([x,y]) => window.__scCursor.move(x,y,0)", [w * 0.6, h * 0.62])
        elif action == "goto":
            page.goto(step.get("url", self.cfg["app"]["url"]), wait_until=step.get("until_load", "networkidle"))
            page.evaluate(CURSOR_JS)
            page.evaluate("() => window.__scCursor.move(innerWidth*0.55, innerHeight*0.55, 0)")
        elif action == "click" and "target" not in step:
            # a place with no element: `point: [x, y]` or `point_js` (CSS px), e.g. a spot in a 3D canvas
            x, y = self._xy(step)
            self._move_xy(x, y, step.get("ms"))
            self._pulse()
            self._emit_target("click", step)
            (page.touchscreen.tap(x, y) if self._touch() else page.mouse.click(x, y))
            if step.get("after"):
                self.wait(float(step["after"]))
        elif action == "click":
            loc = locate(page, step["target"])
            loc.wait_for(state="visible")
            self._move_to(loc, step.get("at"))
            self._pulse()
            self._emit_target("click", step)
            if step.get("at"):
                x, y = self._point(loc, step["at"])
                (page.touchscreen.tap(x, y) if self._touch() else page.mouse.click(x, y))
            elif self._touch():
                loc.tap()
            else:
                loc.click(force=bool(step.get("force")))
            if step.get("after"):
                self.wait(float(step["after"]))
        elif action == "hover":
            loc = locate(page, step["target"])
            loc.wait_for(state="visible")
            self._move_to(loc, step.get("at"))
        elif action == "move":
            if "target" in step:
                loc = locate(page, step["target"])
                x, y = self._point(loc, step.get("at"))
            else:
                x, y = self._xy(step)
            self._move_xy(x, y, step.get("ms"))
        elif action == "drag":
            if "path_js" in step:  # absolute CSS points computed in the page
                pts = [tuple(p) for p in _scope(page, step).evaluate(step["path_js"])]
            else:
                loc = locate(page, step["target"])
                loc.wait_for(state="visible")
                path = step.get("path") or [step.get("from", [0.5, 0.5]), step["to"]]
                pts = [self._point(loc, p) for p in path]
            self._move_xy(*pts[0])
            self._emit_target("drag", step)
            if self._touch():  # finger drag (fingers: 2 = two-finger scroll/pinch pads)
                self._touch_drag(pts, float(step.get("seconds", 1.0)), int(step.get("fingers", 1)))
            else:
                page.mouse.down()
                self._glide(pts, float(step.get("seconds", 1.0)))
                page.mouse.up()
        elif action == "slide":
            # range input: grab the thumb where the value is now, drag it to `to` (0..1)
            loc = locate(page, step["target"])
            loc.scroll_into_view_if_needed()
            box = loc.bounding_box()
            if not box:
                raise StepFailed("slider has no box")
            now = float(loc.evaluate("e => (e.value - e.min) / ((e.max - e.min) || 1)"))
            xs = lambda q: box["x"] + 8 + (box["width"] - 16) * q
            yc = box["y"] + box["height"] / 2
            self._move_xy(xs(now), yc)
            if step.get("click"):
                # pages that redraw the panel on every input lose a drag: glide there, then click the track
                self._glide([(xs(now), yc), (xs(float(step["to"])), yc)], float(step.get("seconds", 1.0)))
                self._pulse()
                self._emit_target("click", step)
                page.mouse.click(xs(float(step["to"])), yc)
            else:
                self._emit_target("drag", step)
                page.mouse.down()
                self._glide([(xs(now), yc), (xs(float(step["to"])), yc)], float(step.get("seconds", 1.0)))
                page.mouse.up()
        elif action == "wheel":
            if "target" in step:
                loc = locate(page, step["target"])
                self._move_to(loc, step.get("at"))
            elif "point" in step:
                self._move_xy(*step["point"])
            for _ in range(int(step.get("times", 1))):
                page.mouse.wheel(step.get("dx", 0), step.get("dy", 100))
                self.wait(float(step.get("interval", 0.12)))
        elif action == "press":
            if "target" in step:
                locate(page, step["target"]).focus()
            for _ in range(int(step.get("times", 1))):
                page.keyboard.press(step["key"])
                if self.events:
                    self.events.emit("driver", "press", key=step["key"])
                self.wait(float(step.get("interval", 0.25)))
        elif action == "keys":
            # hold keys like a player: seq of {key | keys: [...], hold: s} and {wait: s}, `repeat` times
            kb = page.keyboard
            for _ in range(int(step.get("repeat", 1))):
                for it in step["seq"]:
                    if "wait" in it:
                        self.wait(float(it["wait"]))
                        continue
                    if "down" in it or "up" in it:  # keep a key held across items (e.g. W while turning)
                        for k in ([it["down"]] if isinstance(it.get("down"), str) else it.get("down", [])):
                            kb.down(k)
                        for k in ([it["up"]] if isinstance(it.get("up"), str) else it.get("up", [])):
                            kb.up(k)
                        continue
                    ks = it.get("keys") or [it["key"]]
                    for k in ks:
                        kb.down(k)
                    self.wait(float(it.get("hold", 0.08)))
                    for k in reversed(ks):
                        kb.up(k)
            if self.events:
                self.events.emit("driver", "keys")
        elif action == "eval":
            if "target" in step:
                locate(page, step["target"]).evaluate(step["js"])
            else:
                _scope(page, step).evaluate(step["js"])
        elif action == "type":
            loc = locate(page, step["target"])
            loc.wait_for(state="visible")
            self._move_to(loc)
            self._pulse()
            loc.tap() if self._touch() else loc.click()
            if step.get("clear", True):
                loc.fill("")
            self._emit_target("type", step, text=step["text"])
            loc.press_sequentially(step["text"], delay=int(step.get("delay_ms", 70)))
            if step.get("enter"):
                loc.press("Enter")
            if self.events:
                self.events.emit("driver", "type-end")
        elif action == "select":
            loc = locate(page, step["target"])
            self._move_to(loc)
            self._pulse()
            self._emit_target("click", step)
            if "index" in step:
                loc.select_option(index=int(step["index"]))
            else:
                loc.select_option(step["value"])
        elif action == "upload":
            # File dialogs are OS windows; set the file directly and show the cursor on the control.
            loc = locate(page, step["target"])
            try:
                self._move_to(loc)
                self._pulse()
            except StepFailed:
                pass  # hidden <input type=file> is fine
            self._emit_target("upload", step, file=Path(step["file"]).name)
            loc.set_input_files(step["file"])
        elif action == "scroll":
            if self.events:
                self.events.emit("driver", "scroll")
            block = step.get("block", "center")
            if "target" in step:
                loc = locate(page, step["target"])
                loc.evaluate("(e, b) => e.scrollIntoView({behavior: 'smooth', block: b})", block)
            else:
                page.evaluate("(dy) => window.scrollBy({top: dy, behavior: 'smooth'})", step.get("by", 400))
            self.wait(0.6)
        elif action == "wait":
            self.check(step.get("until", {}), timeout=float(step.get("timeout", 60)))
        elif action == "pause":
            pass
        elif action == "accept_dialogs":
            page.once("dialog", lambda d: d.accept())
        else:
            raise ValueError(f"unknown action: {action}")
        self._focus(step)

    def _focus(self, step: dict) -> None:
        """`focus: {scale, target | point}`: zoom in on one place for the rest of the step."""
        f = step.get("focus")
        if not f or not self.events:
            return
        if isinstance(f, (int, float)):
            f = {"scale": f}
        if "target" in f:
            x, y = self._point(locate(self.page, f["target"]), f.get("at"))
        elif "point" in f:
            x, y = f["point"]
        else:
            x, y = self._cursor_pos()
        self.events.emit("driver", "focus", px=self.px(x, y), scale=float(f.get("scale", 1.5)))

    # ---- checks ------------------------------------------------------
    def check(self, expect: dict | None, timeout: float = 10.0) -> None:
        if not expect:
            return
        page = self.page
        ms = int(timeout * 1000)
        try:
            if "visible" in expect:
                locate(page, expect["visible"]).wait_for(state="visible", timeout=ms)
            if "hidden" in expect:
                locate(page, expect["hidden"]).wait_for(state="hidden", timeout=ms)
            if "text" in expect:
                page.get_by_text(expect["text"]).first.wait_for(state="visible", timeout=ms)
            if "js" in expect:
                _scope(page, expect).wait_for_function(expect["js"], timeout=ms)
            if "value" in expect:
                spec = expect["value"]
                loc = locate(page, spec["target"])
                deadline = time.monotonic() + timeout
                while loc.input_value() != spec["equals"]:
                    if time.monotonic() > deadline:
                        raise StepFailed(f"value is {loc.input_value()!r}, expected {spec['equals']!r}")
                    page.wait_for_timeout(100)
            if "images_loaded" in expect:
                sel = expect["images_loaded"]
                page.wait_for_function(
                    "(sel) => { const imgs=[...document.querySelectorAll(sel)]; return imgs.length>0 && imgs.every(i=>i.complete && i.naturalWidth>0); }",
                    arg=sel, timeout=ms)
        except StepFailed:
            raise
        except Exception as exc:  # Playwright TimeoutError etc.
            raise StepFailed(f"check failed {expect}: {str(exc).splitlines()[0]}") from exc
