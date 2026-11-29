# -*- coding: utf-8 -*-
"""
MATHAZZ AI PRO · WEB DASHBOARD V31.2 (Instant + Lily 4K)
=======================================
The existing bot file is NOT modified. This file:
  1. imports the bot module (MATHAZZ_AI_V*.py) as a library,
  2. starts a small web server (standard library only) on $PORT in a background thread,
  3. then calls the bot's own main() so Telegram keeps working exactly as before.

Railway start command:   python mathazz_web_V31.1.py
Required variable:       WEB_PASSWORD   (login password for the website)
Optional variables:      WEB_CORE_FILE  (bot filename; default = newest MATHAZZ_AI_V*.py next to this file)
                         WEB_CHAT_ID    (Telegram id Lily uses for memory/target; default = first ADMIN_IDS)
                         WEB_ONLY=1     (serve the website without starting Telegram polling; for testing)

Website = two workspaces only: Instant signal dashboard and Lily + TradingView.
"""
import os
import re
import sys
import json
import glob
import hmac
import time
import html
import math
import hashlib
import secrets
import threading
import traceback
import importlib.util
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
core = None                                   # the imported bot module


# ----------------------------------------------------------------------------- core loading
def _find_core_file():
    name = (os.environ.get("WEB_CORE_FILE") or "").strip()
    if name:
        return name if os.path.isabs(name) else os.path.join(HERE, name)
    cands = glob.glob(os.path.join(HERE, "MATHAZZ_AI_V*.py"))
    if not cands:                                   # any file name: detect the bot by its content
        me = os.path.abspath(__file__)
        for p in glob.glob(os.path.join(HERE, "*.py")):
            if os.path.abspath(p) == me or os.path.getsize(p) < 200000:
                continue
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
            except OSError:
                continue
            if "def chat_answer(" in txt and "BOT_TOKEN" in txt and "def main(" in txt:
                cands.append(p)
    if not cands:
        found = sorted(os.listdir(HERE))
        raise SystemExit("Bot file not found in " + HERE + ". Files here: " + ", ".join(found[:40])
                         + ". Upload the bot file next to mathazz_web.py or set WEB_CORE_FILE=<its file name>.")
    best = max(cands, key=os.path.getmtime)
    print("WEB: using bot file", os.path.basename(best))
    return best


def load_core():
    path = _find_core_file()
    spec = importlib.util.spec_from_file_location("mathazz_core", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mathazz_core"] = mod
    spec.loader.exec_module(mod)              # the bot's `if __name__ == "__main__"` guard keeps it from starting
    print("WEB: bot module loaded from", os.path.basename(path))
    return mod


# ----------------------------------------------------------------------------- auth
WEB_PASSWORD = (os.environ.get("WEB_PASSWORD") or "").strip()
if not WEB_PASSWORD:
    WEB_PASSWORD = secrets.token_urlsafe(9)
    print("WEB: WEB_PASSWORD is not set. Temporary password for this run:", WEB_PASSWORD,
          "(set WEB_PASSWORD in Railway Variables to keep one)")
elif len(WEB_PASSWORD) < 8:
    print("WEB: WARNING - WEB_PASSWORD is shorter than 8 characters.")
_TOKEN = hmac.new(WEB_PASSWORD.encode("utf-8"), b"mathazz-web-session-v1", hashlib.sha256).hexdigest()
_FAILS = {}                                    # ip -> [timestamps]
_FAILS_LOCK = threading.Lock()


def _login_blocked(ip):
    now = time.time()
    with _FAILS_LOCK:
        arr = [t for t in _FAILS.get(ip, []) if now - t < 300]
        _FAILS[ip] = arr
        return len(arr) >= 6


def _login_fail(ip):
    with _FAILS_LOCK:
        _FAILS.setdefault(ip, []).append(time.time())


# ----------------------------------------------------------------------------- helpers
def _clean(o):
    """JSON-safe copy: no NaN/inf, no unknown objects."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (str, int, bool)) or o is None:
        return o
    return str(o)


_ALLOWED_TAG = re.compile(r"(</?(?:b|i|u|s|code|pre)>)")


def _safe_html(s):
    """Lily answers Telegram-HTML. Keep only b/i/u/s/code/pre; escape everything else."""
    out = []
    for tok in _ALLOWED_TAG.split(str(s or "")):
        if _ALLOWED_TAG.fullmatch(tok):
            out.append(tok)
        else:
            out.append(html.escape(html.unescape(tok)))
    return "".join(out)


class _TTL:
    def __init__(self, ttl):
        self.ttl, self.d, self.lock = ttl, {}, threading.Lock()

    def get(self, key, fn):
        now = time.time()
        with self.lock:
            hit = self.d.get(key)
            if hit and now - hit[0] < self.ttl:
                return hit[1]
        val = fn()
        with self.lock:
            self.d[key] = (time.time(), val)
        return val


_CANDLES = _TTL(4)
_SIGNAL = _TTL(15)
_PNG = _TTL(20)
_RENDER_LOCK = threading.Lock()                # matplotlib is not thread-safe


def symbols_and_tfs():
    # Website selector is limited to instruments with a real Deriv symbol mapping.
    deriv_map = getattr(core, "DERIV_SYMBOL_MAP", {}) or {}
    preferred = ("XAUUSD", "BTCUSD", "EURUSD", "GBPUSD", "USDJPY", "ETHUSD")
    syms = [s for s in preferred if s in deriv_map and s in getattr(core, "SYMBOLS_MAP", {})]
    if not syms:
        syms = [s for s in getattr(core, "LYLI_ALLOWED_SYMBOLS", ("XAUUSD",))
                if s in getattr(core, "SYMBOLS_MAP", {})]
    tfs = [t for t in ("M1", "M5", "M15", "H1", "H4")
           if t in getattr(core, "ALL_TFS", ("M1", "M5", "M15", "H1", "H4"))]
    return list(syms), tfs


def _validate(symbol, tf):
    syms, tfs = symbols_and_tfs()
    symbol = str(symbol or syms[0]).upper()
    tf = str(tf or "M15").upper()
    if symbol not in syms:
        raise ValueError("Unsupported symbol: " + symbol)
    if tf not in tfs:
        raise ValueError("Unsupported timeframe: " + tf)
    return symbol, tf


# ----------------------------------------------------------------------------- data (uses the bot's own functions)
def _deriv_candle_row(symbol, tf):
    """Fetch the chart's OHLC directly from the bot's Deriv candle client (no silent Yahoo/Twelve switch)."""
    if symbol not in (getattr(core, "DERIV_SYMBOL_MAP", {}) or {}):
        raise RuntimeError("No Deriv symbol mapping is configured for " + symbol)
    candles, err = core._deriv_candles(symbol, tf)
    if not candles or len(candles) < 2:
        raise RuntimeError("Deriv candles unavailable: " + str(err or "insufficient history"))
    tick = None
    try:
        tick = core._deriv_quote(symbol)
    except Exception:
        tick = None
    price = float(tick["price"]) if isinstance(tick, dict) and tick.get("price") else float(candles[-1].close)
    ts = getattr(candles[-1], "ts", None)
    try:
        epoch = core._lyli_time_seconds(ts)
    except Exception:
        epoch = None
    age = max(0.0, time.time() - epoch) if epoch else None
    tf_seconds = {"M1":60,"M5":300,"M15":900,"H1":3600,"H4":14400}.get(tf, 900)
    fresh = "FRESH" if age is not None and age <= tf_seconds * 2 else "STALE"
    return {"candles": candles, "price": price,
            "source": "Deriv spot + Deriv candles" if tick else "Deriv candles (tick unavailable)",
            "freshness": fresh, "age_seconds": age, "candle_time": str(ts)}


def get_candles(symbol, tf, limit=300):
    def _load():
        row = _deriv_candle_row(symbol, tf)
        out = []
        for c in row["candles"][-limit:]:
            try:
                t = core._lyli_time_seconds(getattr(c, "ts", None))
            except Exception:
                t = None
            out.append({"t": t, "o": float(c.open), "h": float(c.high), "l": float(c.low), "c": float(c.close),
                        "v": getattr(c, "volume", None)})
        return {"symbol": symbol, "tf": tf, "price": row["price"], "source": row["source"],
                "freshness": row["freshness"], "age_s": row.get("age_seconds"),
                "candle_time": row.get("candle_time"), "candles": out}
    return _CANDLES.get((symbol, tf), _load)


def get_analysis(symbol):
    return _SIGNAL.get(symbol, lambda: core.build_ict_analysis(symbol, force=False))


def _plan_view(plan, direction=None):
    """Normalize each native engine's plan without changing its decision."""
    p = dict(plan or {}) if isinstance(plan, dict) else {}
    tps = p.get("tps") if isinstance(p.get("tps"), (list, tuple)) else []
    out = {
        "direction": p.get("direction") or p.get("dir") or direction or "WAIT",
        "entry": p.get("entry"),
        "sl": p.get("sl"),
        "tp1": p.get("tp1", tps[0] if len(tps) > 0 else None),
        "tp2": p.get("tp2", tps[1] if len(tps) > 1 else None),
        "tp3": p.get("tp3", tps[2] if len(tps) > 2 else None),
        "rr": p.get("rr", (p.get("rrs") or [None])[0] if isinstance(p.get("rrs"), (list, tuple)) else None),
        "zone": p.get("zone") or p.get("model"),
        "timeframe": p.get("timeframe") or p.get("tf"),
        "grade": p.get("grade"),
    }
    return {k: v for k, v in out.items() if v is not None}


def _market_source(symbol, tf="M5"):
    try:
        return getattr(core, "_LIVE_SRC", {}).get((symbol, tf)) or getattr(core, "_SRC", {}).get((symbol, tf)) or "Unknown"
    except Exception:
        return "Unknown"


def _source_audit(symbol):
    """Expose the actual last source used by each core timeframe; never imply a backup is Deriv."""
    src_map = getattr(core, "_SRC", {}) or {}
    audit = {tf: src_map.get((symbol, tf)) for tf in ("M1", "M5", "M15", "M30", "H1", "H2", "H4")
             if src_map.get((symbol, tf))}
    if not audit:
        return {}, "NOT YET VERIFIED"
    required = ("M1", "M5", "M15", "H1", "H4")
    all_deriv = all(str(v).lower() == "deriv" for v in audit.values())
    if all_deriv and all(tf in audit for tf in required):
        return audit, "DERIV ONLY"
    if all_deriv:
        return audit, "DERIV · PARTIAL TIMEFRAMES"
    return audit, "BACKUP / MIXED SOURCE"


def get_instant_dashboard(symbol):
    """Read the real Instant engine and its own cached monitor result."""
    chat_id = web_chat_id()
    old_ctx = getattr(core._TG_CTX, "v", None)
    core._TG_CTX.v = {"chat_id": chat_id, "thread_id": None}
    try:
        settings = core.get_settings(chat_id) if hasattr(core, "get_settings") else {}
        compact, _buttons = core.view_instant(symbol, settings, force=False)
        key = core._instant_ckey(symbol, settings) if hasattr(core, "_instant_ckey") else None
        cached = {}
        lock = getattr(core, "_INSTANT_LOCK", None)
        if lock:
            with lock:
                cached = dict(getattr(core, "_INSTANT_CACHE", {}).get(key) or {})
        else:
            cached = dict(getattr(core, "_INSTANT_CACHE", {}).get(key) or {})
        ctx = getattr(core._INSTANT_CTX, "data", None) or {}
        monitor = cached.get("monitor") or {}
        frames = {}
        for tf, candles in (ctx.get("frames") or {}).items():
            if not candles:
                continue
            try:
                structure = core.analyze_structure(candles)
                frames[tf] = {
                    "bias": core.get_trend_by_ema(candles),
                    "structure": structure.get("event", "N/A"),
                    "atr": core.calc_atr(candles),
                    "last_close": float(candles[-1].close),
                }
            except Exception:
                continue
        plan = _plan_view({
            "direction": monitor.get("direction"),
            "entry": monitor.get("entry"), "sl": monitor.get("sl"),
            "tp1": monitor.get("tp1"), "tp2": monitor.get("tp2"),
        }, monitor.get("direction"))
        detail = cached.get("details") or compact or ""
        return _clean({
            "mode": "instant", "symbol": symbol, "engine": "Instant",
            "status": monitor.get("signal_tier") or monitor.get("mode") or monitor.get("kind") or "WAIT",
            "direction": monitor.get("direction") or "WAIT",
            "confidence": monitor.get("confidence"),
            "price": monitor.get("live") or ctx.get("live"),
            "source": _market_source(symbol, "M5"),
            "source_audit": _source_audit(symbol)[0],
            "data_integrity": _source_audit(symbol)[1],
            "plan": plan,
            "market": {
                "h4_bias": monitor.get("h4_bias") or ctx.get("h4"),
                "h1_bias": monitor.get("h1_bias") or ctx.get("h1"),
                "m5_event": monitor.get("m5_event"),
                "m1_event": monitor.get("m1_event"),
                "session": monitor.get("session") or (ctx.get("sess") or {}).get("name"),
                "regime": monitor.get("regime") or ctx.get("regime"),
                "atr5": monitor.get("atr5") or ctx.get("atr5"),
                "health_ok": ctx.get("health_ok"),
                "flow": ctx.get("flow"),
            },
            "blockers": monitor.get("blockers") or [],
            "frames": frames,
            "detail": str(detail)[:12000],
            "updated_at": cached.get("t") or time.time(),
        })
    finally:
        if old_ctx is None:
            try:
                del core._TG_CTX.v
            except AttributeError:
                pass
        else:
            core._TG_CTX.v = old_ctx


def get_analyze_dashboard(symbol):
    """Expose the independent Analyze engine, including its CRT confirmation gate."""
    a = core.build_analyze(symbol, force=False)
    if not isinstance(a, dict):
        return {"mode": "analyze", "symbol": symbol, "error": "Analyze engine returned no result"}
    if a.get("error"):
        return {"mode": "analyze", "symbol": symbol, "error": str(a.get("error"))}
    now = a.get("now") if isinstance(a.get("now"), dict) else {}
    trade = a.get("trade_plan") if isinstance(a.get("trade_plan"), dict) else {}
    mode = str(now.get("mode") or now.get("side") or "WAIT").upper()
    plan = _plan_view(trade, mode.replace("LIMIT ", ""))
    zones = []
    for side, arr in (("BUY", a.get("buys") or []), ("SELL", a.get("sells") or [])):
        for z in arr[:5]:
            if isinstance(z, dict):
                zone_row = {k: z.get(k) for k in ("dir", "tf", "low", "high", "score", "model", "grade", "inside", "nearby") if z.get(k) is not None}
                zone_row["side"] = side
                zones.append(zone_row)
    live = a.get("live_quote") if isinstance(a.get("live_quote"), dict) else {}
    return _clean({
        "mode": "analyze", "symbol": symbol, "engine": "Analyze",
        "status": mode, "direction": plan.get("direction") or mode,
        "price": a.get("live") or live.get("price"),
        "source": a.get("price_source") or a.get("source") or _market_source(symbol, "M5"),
        "source_audit": _source_audit(symbol)[0], "data_integrity": _source_audit(symbol)[1],
        "bias": a.get("bias"), "regime": a.get("market_regime"),
        "session": a.get("session"), "state": a.get("state"),
        "plan": plan, "now": now,
        "crt": a.get("crt_analyze") or {},
        "intelligence": a.get("analyze_intelligence") or a.get("adaptive") or {},
        "frame_context": a.get("frame_context") or {},
        "zones": zones,
        "avoid": a.get("avoid") or [],
        "verdict": a.get("verdict"),
        "updated_at": time.time(),
    })


def get_pro_dashboard(symbol):
    """Native ICT PRO dashboard and its plan; charts use the same Deriv-backed core cache."""
    a = get_analysis(symbol)
    if not isinstance(a, dict):
        return {"mode": "pro", "symbol": symbol, "error": "ICT PRO engine returned no result"}
    if a.get("error"):
        return {"mode": "pro", "symbol": symbol, "error": str(a.get("error"))}
    plan = _plan_view(a.get("plan") or {}, (a.get("bias") or "WAIT"))
    frames = {}
    for tf, frame in (a.get("frames") or {}).items():
        if isinstance(frame, dict):
            frames[tf] = {k: frame.get(k) for k in ("bias", "event", "displacement", "atr") if frame.get(k) is not None}
            liq = frame.get("liquidity") or {}
            pdv = frame.get("pd") or {}
            if liq:
                frames[tf]["sweep"] = liq.get("sweep")
            if pdv:
                frames[tf]["premium_discount"] = pdv.get("zone")
    live = a.get("live_quote") if isinstance(a.get("live_quote"), dict) else {}
    reasons = a.get("reasons") if isinstance(a.get("reasons"), (list, tuple)) else []
    return _clean({
        "mode": "pro", "symbol": symbol, "engine": "ICT PRO",
        "status": a.get("status"), "direction": plan.get("direction") or a.get("bias") or "WAIT",
        "bias": a.get("bias"), "alignment": a.get("alignment"),
        "score": a.get("score"), "price": live.get("price") or a.get("price"),
        "source": live.get("source") or a.get("price_source") or _market_source(symbol, "M5"),
        "source_audit": _source_audit(symbol)[0], "data_integrity": _source_audit(symbol)[1],
        "plan": plan, "frames": frames,
        "intelligence": a.get("ict_intelligence") or {},
        "learning": a.get("ict_learning") or {},
        "reasons": [re.sub(r"<[^>]+>", "", str(x))[:220] for x in reasons[:10]],
        "updated_at": time.time(),
    })


_DASHBOARD = _TTL(5)


def dashboard_view(mode, symbol):
    mode = str(mode or "instant").lower()
    if mode not in ("instant", "analyze", "pro"):
        raise ValueError("Unsupported dashboard mode")
    fn = {"instant": get_instant_dashboard, "analyze": get_analyze_dashboard,
          "pro": get_pro_dashboard}[mode]
    return _DASHBOARD.get((mode, symbol), lambda: fn(symbol))


def signal_view(symbol):
    return get_pro_dashboard(symbol)


def render_png(symbol, tf):
    def _make():
        with _RENDER_LOCK:
            row = _deriv_candle_row(symbol, tf)
            try:
                a = get_analysis(symbol)
                plan = (a.get("plan") or {}) if isinstance(a, dict) and not a.get("error") else {}
            except Exception:
                plan = {}
            path, _overlays, fmt = core._lyli_render_chart(symbol, tf, row["candles"], row["source"], row["price"], plan)
            if fmt != "PNG":
                raise RuntimeError("PNG renderer unavailable (matplotlib is not installed)")
            with open(path, "rb") as f:
                return f.read()
    return _PNG.get((symbol, tf), _make)


def web_chat_id():
    raw = (os.environ.get("WEB_CHAT_ID") or "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    admins = sorted(getattr(core, "ADMIN_IDS", set()) or [])
    return admins[0] if admins else 0


def lily_chat(message, symbol):
    message = str(message or "").strip()[:1500]
    if not message:
        raise ValueError("Empty message")
    chat_id = web_chat_id()
    # chart requests: let the website show the bot's pro chart instead of a text answer
    try:
        if core._lyli_is_chart_request(message):
            sym, tf = core._lyli_detect_symbol_tf(message)
            syms, tfs = symbols_and_tfs()
            sym = sym if sym in syms else (symbol if symbol in syms else syms[0])
            tf = tf if tf in tfs else "M15"
            return {"answer_html": "🌸 <b>កញ្ញាលីលី</b>៖ កំពុងគូស Chart " + html.escape(sym) + " " + html.escape(tf)
                                   + " ជូនលោកម្ចាស់…", "chart": {"symbol": sym, "tf": tf}}
    except Exception:
        traceback.print_exc()
    try:
        core._TG_CTX.v = {"chat_id": chat_id, "thread_id": None}
    except Exception:
        pass
    ans = core.chat_answer(chat_id, None, chat_id, message)
    if isinstance(ans, (tuple, list)):
        ans = ans[0] if ans else ""
    return {"answer_html": _safe_html(ans), "chart": None}


# ----------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "MathazzWeb/3.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):          # keep Railway logs quiet
        pass

    # -- plumbing
    def _ip(self):
        xf = self.headers.get("X-Forwarded-For", "")
        return (xf.split(",")[0].strip() if xf else self.client_address[0]) or "?"

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(_clean(obj), ensure_ascii=False))

    def _authed(self):
        h = self.headers.get("Authorization", "")
        return h.startswith("Bearer ") and hmac.compare_digest(h[7:].strip(), _TOKEN)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 20000:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # -- routes
    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if u.path == "/api/health":
                return self._json(200, {"ok": True})
            if u.path == "/api/config":
                syms, tfs = symbols_and_tfs()
                return self._json(200, {"symbols": syms, "timeframes": tfs})
            if not u.path.startswith("/api/"):
                return self._send(404, "Not found", "text/plain; charset=utf-8")
            if not self._authed():
                return self._json(401, {"error": "auth"})
            if u.path == "/api/candles":
                s, tf = _validate(q.get("symbol"), q.get("tf"))
                return self._json(200, get_candles(s, tf))
            if u.path in ("/api/dashboard", "/api/signal"):
                s, _tf = _validate(q.get("symbol"), "M15")
                mode = q.get("mode") or ("pro" if u.path == "/api/signal" else "instant")
                return self._json(200, dashboard_view(mode, s))
            if u.path == "/api/chart.png":
                s, tf = _validate(q.get("symbol"), q.get("tf"))
                return self._send(200, render_png(s, tf), "image/png")
            return self._json(404, {"error": "not found"})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except BrokenPipeError:
            return
        except Exception as exc:
            traceback.print_exc()
            return self._json(502, {"error": type(exc).__name__ + ": " + str(exc)[:200]})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            if u.path == "/api/login":
                ip = self._ip()
                if _login_blocked(ip):
                    return self._json(429, {"error": "too many attempts, wait 5 minutes"})
                pw = str(self._body().get("password") or "")
                if hmac.compare_digest(pw.encode("utf-8"), WEB_PASSWORD.encode("utf-8")):
                    return self._json(200, {"token": _TOKEN})
                _login_fail(ip)
                return self._json(401, {"error": "wrong password"})
            if not self._authed():
                return self._json(401, {"error": "auth"})
            if u.path == "/api/chat":
                b = self._body()
                return self._json(200, lily_chat(b.get("message"), str(b.get("symbol") or "").upper()))
            return self._json(404, {"error": "not found"})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except BrokenPipeError:
            return
        except Exception as exc:
            traceback.print_exc()
            return self._json(502, {"error": type(exc).__name__ + ": " + str(exc)[:200]})


def start_web():
    port = int(os.environ.get("PORT") or os.environ.get("WEB_PORT") or 8080)
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="mathazz-web", daemon=True).start()
    print("WEB: dashboard listening on port", port)
    return srv


# ----------------------------------------------------------------------------- front-end (single page, no external files)
PAGE = r'''<!doctype html>
<html lang="km"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>MATHAZZ AI PRO V31.2 · Instant + Lily TradingView</title>
<style>
:root{--bg:#0b0e14;--panel:#131722;--panel2:#1b2030;--line:#2a2e39;--tx:#d1d4dc;--mut:#8a8f9c;--up:#26a69a;--dn:#ef5350;--acc:#2962ff;--gold:#f0b90b}
*{box-sizing:border-box}html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--tx);font:14px/1.55 "Noto Sans Khmer","Khmer OS Battambang","Khmer OS",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;overflow:hidden}
header{height:52px;display:flex;align-items:center;gap:10px;padding:0 12px;background:var(--panel);border-bottom:1px solid var(--line);padding-top:env(safe-area-inset-top,0)}
.brand{font-weight:700;letter-spacing:.5px;color:var(--gold);white-space:nowrap}
.brand small{color:var(--mut);font-weight:400;margin-left:6px}
select,button,textarea,input{font:inherit;color:var(--tx)}
select{background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:5px 8px}
.tfs{display:flex;gap:2px;overflow-x:auto}
.tf{background:none;border:0;padding:5px 9px;border-radius:6px;color:var(--mut);cursor:pointer}
.tf.on{background:var(--panel2);color:var(--tx)}
.sp{flex:1}
.dot{width:9px;height:9px;border-radius:50%;background:#555;display:inline-block;margin-right:6px}
.dot.ok{background:var(--up)}.dot.bad{background:var(--dn)}
#stat{color:var(--mut);font-size:12px;white-space:nowrap}
.dashnav{height:48px;display:flex;align-items:center;gap:8px;padding:6px 12px;background:#0d111a;border-bottom:1px solid var(--line);overflow-x:auto}
.dashbtn{background:#151b28;border:1px solid #293247;color:#9ba5b7;padding:7px 15px;border-radius:8px;white-space:nowrap;cursor:pointer;transition:background .15s,border-color .15s,color .15s}
.dashbtn:hover{border-color:#52617d;color:#e4e9f2}
.dashbtn.on{background:#20375c;border-color:#4777bd;color:#fff;box-shadow:inset 0 0 0 1px rgba(110,160,235,.12)}
/* Each trading engine gets its own clean, full-width workspace.
   Chart and engine output are stacked, not squeezed into competing columns. */
main{display:grid;grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(300px,58%) minmax(220px,42%);height:calc(100% - 94px);min-height:0;gap:0}
body:not(.lily-mode) main>.col:first-child{grid-row:1;min-height:0}
body:not(.lily-mode) #mainright{grid-row:2;min-height:0}
body:not(.lily-mode) #chat{display:none}
body:not(.lily-mode) #sig{display:flex;flex:1;max-height:none;min-height:0;overflow:auto}
body.lily-mode main{grid-template-columns:minmax(0,1fr) minmax(320px,430px);grid-template-rows:minmax(0,1fr)}
body.lily-mode #sig{display:none}
body.lily-mode #chat{display:flex;flex:1;min-height:0}
body.lily-mode #mainright{grid-row:auto;min-height:0}
.col{display:flex;flex-direction:column;min-height:0;min-width:0}
.panel{background:var(--panel);border:1px solid var(--line);margin:8px;border-radius:10px;display:flex;flex-direction:column;min-height:0;min-width:0;box-shadow:0 8px 24px rgba(0,0,0,.12)}
.tabs{display:flex;gap:2px;padding:8px 12px;border-bottom:1px solid var(--line);align-items:center;min-height:38px}
#engineTitle{font-size:12px;letter-spacing:.08em;color:var(--tx)}
.tab{background:none;border:0;color:var(--mut);padding:5px 12px;border-radius:6px;cursor:pointer}
.tab.on{background:var(--panel2);color:var(--tx)}
#legend{margin-left:auto;font-size:12px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.chartbox{position:relative;flex:1;min-height:240px}
#cv{position:absolute;inset:0;touch-action:none;cursor:crosshair}
#pngbox{display:none;flex:1;overflow:auto;padding:8px;text-align:center}
#pngbox img{max-width:100%;border-radius:6px}
.muted{color:var(--mut)}
#sig{flex:1;max-height:none;overflow:auto}
#sigbody{padding:16px 16px 20px}
.sec{padding:10px 12px}
.price{font-size:26px;font-weight:700}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:var(--panel2);border:1px solid var(--line)}
.plan{display:grid;grid-template-columns:repeat(2,1fr);gap:6px;margin:8px 0}
.plan div{background:var(--panel2);border-radius:6px;padding:6px 8px;font-variant-numeric:tabular-nums}
.plan b{display:block;font-size:11px;color:var(--mut);font-weight:400}
.plan .e{color:#7aa2ff}.plan .s{color:var(--dn)}.plan .t{color:var(--up)}
ul.rs{margin:6px 0 0;padding-left:18px;color:var(--mut);font-size:13px}
#chat{flex:1;min-height:0}
#msgs{flex:1;overflow:auto;padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.m{max-width:94%;padding:8px 11px;border-radius:10px;white-space:pre-wrap;word-break:break-word}
.m.u{align-self:flex-end;background:var(--acc);color:#fff}
.m.a{align-self:flex-start;background:var(--panel2);border:1px solid var(--line)}
.m pre{background:#0b0e14;padding:6px 8px;border-radius:6px;overflow:auto;margin:6px 0}
.chips{display:flex;gap:6px;flex-wrap:wrap;padding:0 12px 6px}
.chip{background:var(--panel2);border:1px solid var(--line);border-radius:14px;padding:3px 10px;font-size:12px;cursor:pointer;color:var(--mut)}
.inp{display:flex;gap:6px;padding:8px;border-top:1px solid var(--line)}
textarea{flex:1;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:8px 10px;resize:none;height:42px;max-height:120px}
.send{background:var(--acc);border:0;color:#fff;border-radius:8px;padding:0 16px;cursor:pointer}
.send:disabled{opacity:.5}
#login{position:fixed;inset:0;background:rgba(5,7,12,.94);display:none;align-items:center;justify-content:center;z-index:9}
#login form{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:22px;width:min(340px,90vw);display:flex;flex-direction:column;gap:10px}
#login input{background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:9px 11px}
#login .err{color:var(--dn);min-height:20px;font-size:13px}
@media(max-width:900px){
 body{overflow:auto}
 main{display:flex;flex-direction:column;height:auto;min-height:calc(100% - 94px)}
 .dashnav{height:auto;min-height:48px;flex-wrap:nowrap}
 main{gap:0}
 main>.col:first-child{min-height:0}
 .chartbox{min-height:340px;flex:none;height:52vh}
 #pngbox{min-height:340px;flex:none}
 #sig{max-height:none;min-height:300px;flex:none}
 body.lily-mode main{display:flex;flex-direction:column}
 body.lily-mode #chat{min-height:420px}
 body.lily-mode #chat{min-height:420px}
 #msgs{max-height:55vh}
 #stat{display:none}
}

/* V30.7: Instant is a signal-only workspace; Lily + TradingView restores V30.1 split layout. */
body.instant-mode main{display:grid;grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(0,1fr);height:calc(100% - 94px)}
body.instant-mode main>.col:first-child{display:none}
body.instant-mode #mainright{grid-row:1;min-height:0}
body.instant-mode #sig{display:flex;flex:1;max-height:none;min-height:0;overflow:auto}
body.instant-mode #chat{display:none}
body.lily-mode main{display:grid;grid-template-columns:minmax(0,1fr) minmax(320px,430px);grid-template-rows:minmax(0,1fr);height:calc(100% - 94px);gap:0}
body.lily-mode main>.col:first-child{display:flex;grid-row:auto;min-height:0}
body.lily-mode #mainright{display:flex;grid-row:auto;min-height:0}
body.lily-mode #sig{display:none}
body.lily-mode #chat{display:flex;flex:1;min-height:0}
body.lily-mode .panel{margin:6px;border-radius:8px;box-shadow:none}
body.lily-mode .tabs{padding:6px 8px;min-height:0}
@media(max-width:900px){
 body.instant-mode main{display:flex;flex-direction:column;height:auto;min-height:calc(100% - 94px)}
 body.instant-mode main>.col:first-child{display:none}
 body.instant-mode #mainright{display:flex;min-height:calc(100vh - 150px)}
 body.instant-mode #sig{min-height:300px;flex:1}
 body.lily-mode main{display:flex;flex-direction:column;height:auto;min-height:calc(100% - 94px)}
 body.lily-mode main>.col:first-child{display:flex}
 body.lily-mode #mainright{display:flex}
 body.lily-mode #chat{min-height:420px}
}

/* V30.7 visual rebuild: clean terminal hierarchy, consistent spacing and responsive workspaces. */
:root{--bg:#080d16;--panel:#101927;--panel2:#172337;--line:#26364c;--tx:#e7edf6;--mut:#91a0b5;--up:#20c997;--dn:#ff647c;--acc:#3978f6;--gold:#f4c45e;--shadow:0 12px 32px rgba(0,0,0,.24)}
html,body{min-height:100%;background:radial-gradient(ellipse at 50% -20%,#14243a 0%,#080d16 58%);}
body{font-size:13px;letter-spacing:.01em}
header{height:62px;padding:0 22px;gap:16px;background:rgba(12,19,31,.96);border-bottom:1px solid #25344a;box-shadow:0 5px 20px rgba(0,0,0,.18);}
.brand{font-size:15px;letter-spacing:.08em;color:#f6ca6a}.brand small{font-size:10px;letter-spacing:.12em;color:#8e9db2}
#sym{min-width:112px;background:#142136;border:1px solid #31445e;border-radius:8px;padding:8px 10px;font-weight:650}
.tfs{gap:4px}.tf{padding:7px 11px;border-radius:7px;font-size:12px}.tf.on{background:#263b59;color:#fff;box-shadow:inset 0 0 0 1px #49668e}
#stat{font-size:11px;letter-spacing:.03em}.dot{width:7px;height:7px}
.dashnav{height:58px;padding:8px 22px;gap:9px;background:rgba(9,15,25,.96);border-bottom:1px solid #25344a}
.dashbtn{padding:9px 16px;border-radius:8px;background:#111d2d;border-color:#293b54;color:#aab8ca;font-weight:600;font-size:12px}
.dashbtn.on{background:linear-gradient(135deg,#274a78,#1b3558);border-color:#5b86bd;color:#fff;box-shadow:0 4px 14px rgba(36,92,157,.2)}
main{height:calc(100dvh - 120px);min-height:0;gap:0;grid-template-rows:minmax(300px,56%) minmax(260px,44%);}
.col{min-height:0;padding:0 10px}
.panel{background:linear-gradient(180deg,rgba(18,29,45,.98),rgba(13,22,35,.98));border:1px solid #293b52;border-radius:12px;margin:8px 10px;box-shadow:var(--shadow);overflow:hidden}
.tabs{min-height:46px;padding:9px 16px;border-bottom:1px solid #26374e;background:rgba(23,36,55,.72);gap:8px}
#engineTitle{font-size:11px;font-weight:800;letter-spacing:.13em;color:#e9c878}
.tab{padding:6px 12px;font-size:11px;border:1px solid transparent}.tab.on{background:#243a57;border-color:#3c587a;color:#fff}
#legend{font-size:11px;color:#91a3bb}
.chartbox{min-height:260px;background:linear-gradient(180deg,#0d1726,#0a1320)}
#pngbox{background:#0b1422}
#sig{border-color:#2c405b}
#sigbody{padding:18px 20px 24px;line-height:1.65}
.sec{padding:13px 16px}
.price{font-size:30px;letter-spacing:-.025em;color:#f4f7fb}
.badge{padding:3px 9px;border-radius:6px;background:#1a2a40;border-color:#314761;font-size:10px;font-weight:650;letter-spacing:.03em}
.plan{gap:10px;margin:12px 0}.plan div{padding:10px 12px;border:1px solid #293c54;border-radius:9px;background:linear-gradient(145deg,#17263a,#111e30)}.plan b{font-size:10px;letter-spacing:.08em;text-transform:uppercase}.plan div:not(.e):not(.s):not(.t){color:#e4edf8}
ul.rs{line-height:1.7;color:#a5b3c6}
#chat{border-color:#30435d}
#chat>.tabs{min-height:52px;font-weight:750;color:#f2d38a}
#msgs{padding:16px;gap:12px}
.m{max-width:92%;padding:10px 13px;border-radius:12px;line-height:1.65;font-size:13px}
.m.u{background:linear-gradient(135deg,#2867d8,#2455ad)}.m.a{background:#17263a;border-color:#2b405a}
.chips{padding:4px 14px 10px;gap:7px}.chip{padding:5px 11px;background:#17263a;border-color:#30445f;color:#b9c7d9}
.inp{padding:12px;border-top:1px solid #26374e;background:#101b2b;gap:8px}
textarea{height:44px;background:#0d1828;border-color:#30445f;border-radius:9px;padding:10px 12px}
.send{min-width:72px;border-radius:9px;background:linear-gradient(135deg,#3978f6,#285cc2);font-weight:700}
/* Instant: one focused signal workspace, no chart/chat clutter. */
body.instant-mode main{display:flex;height:calc(100dvh - 120px);padding:12px 18px 18px}
body.instant-mode main>.col:first-child{display:none}
body.instant-mode #mainright{display:flex;flex:1;min-height:0;padding:0;max-width:1500px;width:100%;margin:0 auto}
body.instant-mode #sig{display:flex;flex:1;max-height:none;min-height:0;margin:0;border-radius:14px}
body.instant-mode #sigbody{padding:24px clamp(18px,3vw,42px);max-width:1440px;width:100%;margin:0 auto}
body.instant-mode #chat{display:none}
/* Lily workspace: chart is the primary canvas, assistant is a stable side panel. */
body.lily-mode main{display:grid;grid-template-columns:minmax(0,1.85fr) minmax(340px,.85fr);grid-template-rows:minmax(0,1fr);height:calc(100dvh - 120px);padding:10px 12px 14px;gap:10px}
body.lily-mode main>.col:first-child{display:flex;min-height:0;padding:0}
body.lily-mode #mainright{display:flex;min-height:0;padding:0}
body.lily-mode .panel{margin:0;height:100%}
body.lily-mode #sig{display:none}
body.lily-mode #chat{display:flex;flex:1;min-height:0}
body.lily-mode #msgs{min-height:0}
@media(max-width:900px){
 body{overflow:auto}
 header{height:auto;min-height:58px;padding:8px 12px;gap:8px;flex-wrap:wrap}
 .brand{font-size:13px}.dashnav{height:auto;min-height:52px;padding:8px 10px;gap:6px}
 .dashbtn{padding:8px 11px;font-size:11px}
 main{height:auto;min-height:calc(100dvh - 116px);display:flex;flex-direction:column;padding:0 5px 10px}
 main>.col:first-child{min-height:360px;padding:0}
 .chartbox{height:48vh;min-height:320px;flex:none}
 #sig{min-height:340px;flex:none}
 body.instant-mode main{height:auto;min-height:calc(100dvh - 116px);padding:10px}
 body.instant-mode #mainright{min-height:calc(100dvh - 145px)}
 body.instant-mode #sig{min-height:calc(100dvh - 160px)}
 body.instant-mode #sigbody{padding:18px}
 body.lily-mode main{display:flex;flex-direction:column;height:auto;min-height:calc(100dvh - 116px);padding:8px;gap:10px}
 body.lily-mode main>.col:first-child{min-height:390px}
 body.lily-mode #mainright{min-height:540px}
 body.lily-mode #chat{min-height:540px}
 #msgs{max-height:none;min-height:300px}
 #stat{display:none}
}
@media(max-width:520px){
 .tfs{max-width:100%;overflow-x:auto}.tf{padding:6px 8px}
 .plan{grid-template-columns:repeat(2,minmax(0,1fr))}
 #sigbody{padding:14px!important}.price{font-size:25px}
 .dashnav{overflow-x:auto}.dashbtn{flex:0 0 auto}
}

/* V31.1 · Match the user's light dashboard reference. */
body.instant-mode #sig{background:#fff;border:1px solid #e0e3e8;box-shadow:none;color:#172033;border-radius:18px}
body.instant-mode #sig>.tabs{display:none}
body.instant-mode #sigbody{max-width:none;width:100%;padding:12px 14px 14px;color:#172033}
.instant-top{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0 0 14px;min-height:24px}
.instant-top-direction{font-size:clamp(18px,1.25vw,25px);font-weight:850;letter-spacing:-.025em;line-height:1.15}
.instant-top-direction.buy{color:#059669}.instant-top-direction.sell{color:#dc2626}.instant-top-direction.wait{color:#64748b}
.instant-live{font-size:12px;line-height:1;padding:5px 9px;border-radius:999px;background:#d8f4e4;color:#047857;font-weight:750}
.instant-levels{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;width:100%;margin:0 auto}
.instant-level{min-width:0;min-height:80px;padding:11px 12px;border:0;border-radius:13px;background:#f1f3f6;display:flex;flex-direction:column;align-items:flex-start;justify-content:center;gap:7px;box-shadow:none}
.instant-level b{font-size:12px;font-weight:500;letter-spacing:0;color:#64748b}
.instant-level span{font-size:clamp(20px,1.25vw,27px);font-weight:650;line-height:1.15;letter-spacing:-.025em;color:#111827;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;text-align:left}
.instant-level.entry{background:#e8effc}.instant-level.entry b{color:#3b82f6}
.instant-level.target{background:#e3f4ef}.instant-level.target b{color:#10b981}
.instant-level.confidence{background:#fbf4e3}.instant-level.confidence b,.instant-level.confidence span{color:#e6a000}
.instant-stopline{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-top:9px;padding:9px 12px;border-top:1px solid #eceff3;color:#dc4545;font-size:13px}
.instant-stopline strong{font-size:clamp(18px,1.15vw,24px);font-weight:650;color:#111827;font-variant-numeric:tabular-nums}
.instant-note{text-align:left;margin-top:7px;color:#64748b;font-size:12px;line-height:1.5}
@media(max-width:600px){.instant-levels{grid-template-columns:repeat(2,minmax(0,1fr))}.instant-level{min-height:76px}.instant-level span{font-size:clamp(20px,5.5vw,25px)}.instant-top-direction{font-size:20px}}

/* V31.1 · 4K-ready Instant workspace: scalable typography, wide canvas, crisp cards. */
.metric-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:18px 0}
.metric{min-width:0;padding:16px 18px;border:1px solid #2b405b;border-radius:12px;background:linear-gradient(145deg,#17283e,#101c2d);display:flex;flex-direction:column;gap:7px}
.metric b{font-size:11px;letter-spacing:.09em;color:#91a7c2;font-weight:750}
.metric span{font-size:clamp(15px,1vw,21px);font-weight:750;color:#edf4ff;overflow-wrap:anywhere}
.statusline{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin:8px 0 14px}
.statusline .price{font-size:clamp(27px,2vw,42px);font-variant-numeric:tabular-nums}
.subhead{margin-top:20px;color:#f0cc79;font-size:12px;font-weight:800;letter-spacing:.1em}
.detailbox{margin-top:14px;padding:16px;border:1px solid #2b405b;border-radius:12px;background:#0d1929;white-space:pre-wrap;overflow-wrap:anywhere}
body.instant-mode main{padding:clamp(12px,1.2vw,28px) clamp(16px,2vw,48px) clamp(16px,1.5vw,32px)}
body.instant-mode #mainright{max-width:2400px}
body.instant-mode #sigbody{max-width:2200px;padding:clamp(24px,2.2vw,56px) clamp(22px,3vw,72px);}
body.instant-mode #sig{border-radius:18px;border-color:#344c6a;box-shadow:0 18px 55px rgba(0,0,0,.32)}
.plan{grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin:18px 0}
.plan div{padding:clamp(12px,1vw,22px);border-radius:12px;font-size:clamp(15px,1vw,21px)}
.plan b{font-size:clamp(10px,.65vw,13px)}
ul.rs{font-size:clamp(13px,.78vw,17px);line-height:1.9}
@media(min-width:2200px){
 body{font-size:16px}
 header{height:78px;padding-inline:42px}
 .brand{font-size:19px}
 .dashnav{height:72px;padding-inline:42px}
 .dashbtn{font-size:15px;padding:12px 22px}
 main{height:calc(100dvh - 150px)}
 body.instant-mode main,body.lily-mode main{height:calc(100dvh - 150px)}
 body.instant-mode #sigbody{max-width:2500px}
 .metric-grid{gap:18px;margin:24px 0}
 .metric{padding:22px 26px}
}
@media(min-width:3400px){
 body{font-size:18px}
 body.instant-mode #mainright{max-width:3000px}
 body.instant-mode #sigbody{max-width:2800px}
 .metric{padding:28px 32px}
 .tabs{min-height:64px}
}
@media(max-width:900px){.metric-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.plan{grid-template-columns:repeat(2,minmax(0,1fr))}}
/* V31.1 · Dark signal cards, preserving the reference layout and spacing. */
body.instant-mode #sig{background:#0b1220!important;border:1px solid #263449!important;box-shadow:0 12px 34px rgba(0,0,0,.28)!important;border-radius:18px!important;color:#e5edf8!important}
body.instant-mode #sigbody{max-width:none!important;width:100%!important;padding:12px 14px 16px!important;color:#e5edf8!important;overflow:visible!important;}
body.instant-mode .instant-level{background:#172235!important;border:1px solid #26364d!important;box-shadow:inset 0 1px 0 rgba(255,255,255,.025)!important;}
body.instant-mode .instant-level.entry{background:#172943!important;border-color:#29466d!important;}
body.instant-mode .instant-level.entry b{color:#83b4ff!important;}
body.instant-mode .instant-level.target{background:#132d2b!important;border-color:#24534d!important;}
body.instant-mode .instant-level.target b{color:#5ee0bd!important;}
body.instant-mode .instant-level.confidence{background:#342a17!important;border-color:#6a5122!important;}
body.instant-mode .instant-level.confidence b,body.instant-mode .instant-level.confidence span{color:#ffc44d!important;}
body.instant-mode .instant-level span{color:#f3f7ff!important;}
body.instant-mode .instant-stopline{margin-top:10px;padding:11px 12px 8px!important;border-top:1px solid #334155!important;color:#fb7185!important;font-weight:750!important;min-height:38px;}
body.instant-mode .instant-stopline strong{color:#f8fafc!important;}
body.instant-mode .instant-top-direction.buy{color:#34d399!important}body.instant-mode .instant-top-direction.sell{color:#fb7185!important}body.instant-mode .instant-top-direction.wait{color:#cbd5e1!important}
body.instant-mode .instant-note{color:#a9b8cc!important}


/* V31.2 · Premium Dark Terminal details and six-card signal grid. */
body.instant-mode .instant-levels{grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:0 0 16px}
body.instant-mode .instant-level{min-height:88px;padding:13px 15px;border-radius:12px;align-items:flex-start;justify-content:center}
body.instant-mode .instant-level.stop{background:#351e2a!important;border-color:#713347!important}
body.instant-mode .instant-level.stop b{color:#fb91a6!important}
body.instant-mode .instant-level.stop span{color:#fff1f3!important}
body.instant-mode .instant-detail-section{margin-top:15px;padding:15px 16px;border:1px solid #26384f;border-radius:13px;background:linear-gradient(145deg,#111e30,#0e1929)}
body.instant-mode .instant-section-title{font-size:11px;font-weight:800;letter-spacing:.13em;color:#e7c878;margin-bottom:12px}
body.instant-mode .instant-detail-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
body.instant-mode .instant-detail{min-width:0;padding:11px 12px;border-radius:9px;background:#17263a;border:1px solid #293d56;display:flex;flex-direction:column;gap:6px}
body.instant-mode .instant-detail b,.instant-info-list b{font-size:10px;letter-spacing:.07em;color:#8fa4bf;font-weight:700}
body.instant-mode .instant-detail span{font-size:14px;font-weight:650;color:#edf4ff;overflow-wrap:anywhere}
body.instant-mode .instant-info-list{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
body.instant-mode .instant-info-list>div{display:flex;flex-direction:column;gap:6px;padding:10px 12px;background:#17263a;border:1px solid #293d56;border-radius:9px;min-width:0}
body.instant-mode .instant-info-list span{font-size:13px;color:#e5edf8;overflow-wrap:anywhere;line-height:1.55}
body.instant-mode .instant-analysis{font-size:13px;line-height:1.8;color:#c8d5e6;white-space:pre-wrap;overflow-wrap:anywhere}
body.instant-mode .instant-footer{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-top:14px;padding:12px 3px 0;border-top:1px solid #26384f;color:#8fa4bf;font-size:10px;letter-spacing:.07em;font-weight:700}
@media(max-width:900px){body.instant-mode .instant-detail-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:600px){body.instant-mode .instant-levels{grid-template-columns:repeat(2,minmax(0,1fr))}body.instant-mode .instant-detail-grid,body.instant-mode .instant-info-list{grid-template-columns:1fr}}

</style></head><body>
<header>
 <div class="brand">MATHAZZ AI <small>V31.2 PRO</small></div>
 <select id="sym"></select>
 <div class="tfs" id="tfs"></div>
 <div class="sp"></div>
 <div id="stat"><span class="dot" id="dot"></span><span id="statt">…</span></div>
</header>
<nav class="dashnav" aria-label="Dashboards">
 <button class="dashbtn on" id="dashInstant">⚡ Instant</button>
 <button class="dashbtn" id="dashLily">🌸 Lily + TradingView</button>
</nav>
<main>
 <div class="col">
  <div class="panel" style="flex:1">
   <div class="tabs">
    <button class="tab on" id="tabLive">Live Chart</button>
    <button class="tab" id="tabPng">Pro TradingView</button>
    <div id="legend"></div>
   </div>
   <div class="chartbox" id="live"><canvas id="cv"></canvas></div>
   <div id="pngbox"><div class="muted" id="pngmsg">ចុចផ្ទាំងនេះដើម្បីផ្ទុក Chart</div><img id="png" alt=""></div>
  </div>
 </div>
 <div class="col" id="mainright">
  <div class="panel" id="sig"><div class="tabs"><strong id="engineTitle">⚡ INSTANT ENGINE</strong><span class="muted" style="margin-left:auto;font-size:11px">SEPARATE ENGINE WORKSPACE</span></div><div class="sec" id="sigbody"><span class="muted">កំពុងទាញទិន្នន័យ Engine…</span></div></div>
  <div class="panel" id="chat">
   <div class="tabs"><span style="padding:5px 8px">🌸 កញ្ញាលីលី</span></div>
   <div id="msgs"><div class="m a">🌸 សួស្ដីលោកម្ចាស់! សួរខ្ញុំអំពីមាស ឬ BTC បាន ឬសុំឲ្យខ្ញុំគូស Chart។</div></div>
   <div class="chips" id="chips"></div>
   <div class="inp"><textarea id="q" placeholder="សួរ Lily… (Enter = ផ្ញើ)"></textarea><button class="send" id="send">ផ្ញើ</button></div>
  </div>
 </div>
</main>
<div id="login"><form id="lf"><b>🔐 MATHAZZ AI PRO</b><input id="pw" type="password" placeholder="Password" autocomplete="current-password"><button class="send" style="padding:9px">ចូល</button><div class="err" id="lerr"></div></form></div>
<script>
const $=s=>document.querySelector(s);
let TOKEN=localStorage.getItem('mz_token')||'';
const S={symbol:'XAUUSD',tf:'M15',mode:'instant',view:'instant',candles:[],bars:120,off:0,hover:null,plan:null,tab:'live',ema20:[],ema50:[],meta:null,sig:null,started:false};
try{const sv=JSON.parse(localStorage.getItem('mz_view')||'{}');if(sv.symbol)S.symbol=sv.symbol;if(sv.tf)S.tf=sv.tf}catch(e){}

async function api(path,opt){
  opt=opt||{};opt.headers=Object.assign({'Authorization':'Bearer '+TOKEN},opt.headers||{});
  const r=await fetch(path,opt);
  if(r.status===401){showLogin();throw new Error('auth')}
  return r;
}
function showLogin(){$('#login').style.display='flex';setTimeout(()=>$('#pw').focus(),50)}
$('#lf').addEventListener('submit',async e=>{
  e.preventDefault();$('#lerr').textContent='';
  try{
    const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:$('#pw').value})});
    const j=await r.json();
    if(!r.ok){$('#lerr').textContent=j.error||'Error';return}
    TOKEN=j.token;localStorage.setItem('mz_token',TOKEN);$('#pw').value='';$('#login').style.display='none';start();
  }catch(err){$('#lerr').textContent='Connection error'}
});

/* ---------- header controls ---------- */
function saveView(){try{localStorage.setItem('mz_view',JSON.stringify({symbol:S.symbol,tf:S.tf}))}catch(e){}}
function buildControls(cfg){
  const sel=$('#sym');sel.innerHTML='';
  cfg.symbols.forEach(s=>{const o=document.createElement('option');o.value=o.textContent=s;sel.appendChild(o)});
  if(!cfg.symbols.includes(S.symbol))S.symbol=cfg.symbols[0];
  if(!cfg.timeframes.includes(S.tf))S.tf=cfg.timeframes.includes('M15')?'M15':cfg.timeframes[0];
  sel.value=S.symbol;
  const box=$('#tfs');box.innerHTML='';
  cfg.timeframes.forEach(t=>{const b=document.createElement('button');b.className='tf';b.textContent=t;b.dataset.tf=t;b.onclick=()=>{S.tf=t;onViewChange()};box.appendChild(b)});
  sel.onchange=()=>{S.symbol=sel.value;onViewChange()};
  syncControls();
}
function syncControls(){
  $('#sym').value=S.symbol;
  document.querySelectorAll('.tf').forEach(b=>b.classList.toggle('on',b.dataset.tf===S.tf));
}
function onViewChange(){
  saveView();syncControls();S.candles=[];S.off=0;S.plan=null;draw();
  if(S.view==='lily'){loadCandles();if(S.tab==='png')loadPng();}
  else {S.meta=null;loadSignal();}
}

/* ---------- data ---------- */
let busyC=false,busyS=false;
function setStat(ok,t){$('#dot').className='dot '+(ok?'ok':'bad');$('#statt').textContent=t}
async function loadCandles(){
  if(busyC)return;busyC=true;
  try{
    const r=await api('/api/candles?symbol='+S.symbol+'&tf='+S.tf);const j=await r.json();
    if(!r.ok)throw new Error(j.error||r.status);
    if(j.symbol!==S.symbol||j.tf!==S.tf)return;
    S.candles=j.candles.filter(c=>c.o!=null);S.meta=j;
    const cl=S.candles.map(c=>c.c);S.ema20=ema(cl,20);S.ema50=ema(cl,50);
    setStat(j.freshness==='FRESH',j.source+' · '+(j.freshness==='FRESH'?'LIVE':'ចាស់/មិនទាន់បញ្ជាក់'));
    draw();renderSignal();
  }catch(e){if(e.message!=='auth')setStat(false,String(e.message||e).slice(0,60))}
  finally{busyC=false}
}
async function loadSignal(){
  if(busyS)return;busyS=true;
  try{
    const r=await api('/api/dashboard?mode='+encodeURIComponent(S.mode)+'&symbol='+encodeURIComponent(S.symbol));
    const j=await r.json();
    if(r.ok&&j.symbol===S.symbol&&j.mode===S.mode){S.sig=j;S.plan=(j.plan&&Object.keys(j.plan).length)?j.plan:null;renderSignal();draw()}
    else if(!r.ok){$('#sigbody').innerHTML='<span class="muted">'+esc(j.error||'Error')+'</span>'}
  }catch(e){if(e.message!=='auth')$('#sigbody').innerHTML='<span class="muted">'+esc(String(e.message||e))+'</span>'}
  finally{busyS=false}
}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function dec(p){return p>=100?2:p>=1?4:6}
function fmt(p){return p==null?'-':Number(p).toFixed(dec(Math.abs(p)))}
function metric(label,value,cls=''){return '<div class="metric"><b>'+esc(label)+'</b><span class="'+cls+'">'+esc(value==null||value===''?'-':value)+'</span></div>'}
function planHtml(p){
  if(!p||(!p.entry&&!p.sl&&!p.tp1&&!p.tp2))return '<div class="muted" style="margin:8px 0">មិនទាន់មាន Trade Plan ដែលបានបញ្ជាក់។</div>';
  let h='<div class="plan">';
  h+='<div style="grid-column:1/3"><b>DIRECTION</b><span class="'+(String(p.direction||'').includes('BUY')?'bull':String(p.direction||'').includes('SELL')?'bear':'warn')+'">'+esc(p.direction||'WAIT')+'</span></div>';
  h+='<div class="e"><b>ENTRY</b>'+fmt(p.entry)+'</div><div class="s"><b>STOP LOSS</b>'+fmt(p.sl)+'</div>';
  ['tp1','tp2','tp3'].forEach(k=>{if(p[k]!=null)h+='<div class="t"><b>'+k.toUpperCase()+'</b>'+fmt(p[k])+'</div>'});
  if(p.rr!=null)h+='<div><b>R:R</b>'+esc(Array.isArray(p.rr)?p.rr.join(' / '):p.rr)+'</div>';
  h+='</div>';return h;
}
function listHtml(title,items){
  if(!Array.isArray(items)||!items.length)return '';
  return '<div class="subhead">'+esc(title)+'</div><ul class="rs">'+items.slice(0,7).map(x=>'<li>'+esc(typeof x==='string'?x:JSON.stringify(x))+'</li>').join('')+'</ul>';
}
function renderSignal(){
  const sg=S.sig||{},m=S.meta;let h='';
  // V31.1 Instant: BUY/SELL replaces the old title; SL is the final line below five cards.
  if(S.mode==='instant'){
    const p=sg.plan||{};
    const rawDirection=String(sg.direction||p.direction||sg.status||'WAIT').toUpperCase();
    const isBuy=rawDirection.includes('BUY')||rawDirection.includes('LONG')||rawDirection.includes('BULL');
    const isSell=rawDirection.includes('SELL')||rawDirection.includes('SHORT')||rawDirection.includes('BEAR');
    const direction=isBuy?'BUY':isSell?'SELL':'WAIT';
    const directionClass=isBuy?'buy':isSell?'sell':'wait';
    const directionIcon=isBuy?'▲':isSell?'▼':'●';
    h+='<div class="instant-top"><div class="instant-top-direction '+directionClass+'">'+directionIcon+' '+direction+'</div><span class="instant-live">LIVE</span></div>';
    h+='<div class="instant-levels">';
    [['ENTRY',p.entry,'entry'],['TP1',p.tp1,'target'],['TP2',p.tp2,'target'],['TP3',p.tp3,'target']].forEach(([label,value,kind])=>{
      h+='<div class="instant-level '+kind+'"><b>'+label+'</b><span>'+fmt(value)+'</span></div>';
    });
    const confidence=sg.confidence==null?'-':String(sg.confidence).includes('%')?sg.confidence:sg.confidence+'%';
    h+='<div class="instant-level confidence"><b>CONFIDENCE</b><span>'+esc(confidence)+'</span></div>';
    h+='<div class="instant-level stop"><b>STOP LOSS</b><span>'+fmt(p.sl)+'</span></div>';
    h+='</div>';
    if(sg.error){h+='<div class="muted instant-note">'+esc(sg.error)+'</div>';}
    else if(!p.entry&&!p.sl&&!p.tp1&&!p.tp2&&!p.tp3){h+='<div class="instant-note">មិនទាន់មាន Entry / SL / TP ដែលបានបញ្ជាក់។</div>';}

    // Details are rendered only when the engine supplies real values; never fabricate analysis.
    const market=sg.market||sg.market_details||{};
    const first=(obj,keys)=>{for(const k of keys){const v=obj&&obj[k];if(v!==undefined&&v!==null&&v!=='')return v;}return null;};
    const showVal=v=>Array.isArray(v)?v.join(' · '):(typeof v==='object'?JSON.stringify(v):String(v));
    const details=[];
    const trend=first(market,['trend','market_trend','bias','regime'])||first(sg,['trend','bias']);
    const structure=first(market,['structure','market_structure','m5_event','structure_event'])||first(sg,['structure','market_structure']);
    const timeframe=first(market,['timeframe','timeframes','tf','confirmation_tf'])||S.tf;
    const rr=first(p,['rr','risk_reward','riskReward'])||first(market,['risk_reward','rr']);
    if(trend)details.push(['MARKET TREND',showVal(trend)]);
    if(structure)details.push(['MARKET STRUCTURE',showVal(structure)]);
    if(timeframe)details.push(['TIMEFRAME',showVal(timeframe)]);
    if(rr)details.push(['RISK / REWARD',showVal(rr)]);
    if(details.length){
      h+='<section class="instant-detail-section"><div class="instant-section-title">MARKET DETAILS</div><div class="instant-detail-grid">';
      details.forEach(([a,b])=>h+='<div class="instant-detail"><b>'+esc(a)+'</b><span>'+esc(b)+'</span></div>');
      h+='</div></section>';
    }
    const sr=first(sg,['support_resistance','supportResistance','sr_levels','zones'])||first(market,['support_resistance','sr_levels','zones']);
    if(sr){
      let rows=[];
      if(Array.isArray(sr)) rows=sr.slice(0,6).map(x=>typeof x==='object'?[first(x,['label','type','side','name'])||'LEVEL',first(x,['price','level','value','zone'])]:['LEVEL',x]);
      else if(typeof sr==='object') rows=Object.entries(sr).slice(0,6).map(([k,v])=>[k,showVal(v)]);
      else rows=[['LEVELS',sr]];
      h+='<section class="instant-detail-section"><div class="instant-section-title">SUPPORT &amp; RESISTANCE</div><div class="instant-info-list">';
      rows.forEach(([a,b])=>h+='<div><b>'+esc(a)+'</b><span>'+esc(b==null?'-':showVal(b))+'</span></div>');
      h+='</div></section>';
    }
    const liquidity=first(sg,['liquidity','liquidity_analysis','liquidity_map'])||first(market,['liquidity','liquidity_analysis']);
    const ob=first(sg,['order_block','orderblock','order_blocks','ob_analysis'])||first(market,['order_block','orderblock','order_blocks']);
    if(liquidity||ob){
      h+='<section class="instant-detail-section"><div class="instant-section-title">LIQUIDITY / ORDER BLOCK</div><div class="instant-info-list">';
      if(liquidity)h+='<div><b>LIQUIDITY</b><span>'+esc(showVal(liquidity))+'</span></div>';
      if(ob)h+='<div><b>ORDER BLOCK</b><span>'+esc(showVal(ob))+'</span></div>';
      h+='</div></section>';
    }
    const lily=first(sg,['lily_analysis','analysis_text','explanation','reasoning','summary','analysis'])||first(market,['analysis','summary']);
    if(lily){
      h+='<section class="instant-detail-section"><div class="instant-section-title">LILY’S ANALYSIS</div><div class="instant-analysis">'+esc(showVal(lily))+'</div></section>';
    }
    const status=first(sg,['status','signal_status','state'])||direction;
    const source=first(sg,['source','data_source','provider']);
    const freshness=first(sg,['freshness','data_integrity','data_status']);
    h+='<div class="instant-footer"><span>SIGNAL STATUS · '+esc(showVal(status))+'</span>';
    if(source||freshness)h+='<span>'+esc([source,freshness].filter(Boolean).map(showVal).join(' · '))+'</span>';
    h+='</div>';
    $('#sigbody').innerHTML=h;return;
  }
  const price=sg.price!=null?sg.price:(m&&m.symbol===S.symbol?m.price:null);
  h+='<div class="statusline"><span class="price">'+fmt(price)+'</span><span class="badge">'+esc(S.symbol)+' · '+esc(S.tf)+'</span><span class="badge">'+esc(sg.engine||S.mode)+'</span></div>';
  if(sg.error){h+='<div class="muted">'+esc(sg.error)+'</div>';$('#sigbody').innerHTML=h;return}
  const direction=String(sg.direction||sg.status||'WAIT').toUpperCase();
  const dirClass=direction.includes('BUY')||direction.includes('BULL')?'bull':direction.includes('SELL')||direction.includes('BEAR')?'bear':'warn';
  h+='<div class="statusline"><b class="'+dirClass+'">'+esc(direction)+'</b><span class="badge">'+esc(sg.status||'WAIT')+'</span><span class="badge">Feed: '+esc(sg.source||'-')+'</span><span class="badge">'+esc(sg.data_integrity||'SOURCE UNKNOWN')+'</span></div>';
  h+=planHtml(sg.plan||{});
  if(S.mode==='instant'){
    const x=sg.market||{};
    h+='<div class="metric-grid">'+metric('CONFIDENCE',sg.confidence==null?'-':sg.confidence+'%')+
      metric('H4 BIAS',x.h4_bias)+metric('H1 BIAS',x.h1_bias)+metric('MARKET REGIME',x.regime)+
      metric('SESSION',x.session)+metric('M5 STRUCTURE',x.m5_event)+metric('M1 STRUCTURE',x.m1_event)+
      metric('ATR M5',x.atr5==null?'-':fmt(x.atr5))+'</div>';
    h+=listHtml('BLOCKERS / WAIT CONDITIONS',sg.blockers||[]);
    if(x.flow)h+='<div class="detailbox">'+esc(typeof x.flow==='string'?x.flow:JSON.stringify(x.flow,null,2))+'</div>';
  }else if(S.mode==='analyze'){
    h+='<div class="metric-grid">'+metric('ANALYZE BIAS',sg.bias)+metric('REGIME',sg.regime)+
      metric('SESSION',sg.session&&sg.session.name?sg.session.name:sg.session&&sg.session.quality?sg.session.quality:sg.session)+
      metric('CRT CONFIRMATION',sg.crt&&sg.crt.status||'N/A')+'</div>';
    if(sg.state)h+='<div class="detailbox">'+esc(Array.isArray(sg.state)?sg.state.join(' · '):JSON.stringify(sg.state))+'</div>';
    if(sg.crt&&sg.crt.reason)h+=listHtml('CRT STATUS',[sg.crt.reason]);
    if(sg.zones&&sg.zones.length)h+=listHtml('NEAREST ANALYZE ZONES',sg.zones.map(z=>(z.side||z.dir)+' '+(z.tf||'')+' '+fmt(z.low)+'–'+fmt(z.high)+' · score '+(z.score??'-')));
    h+=listHtml('AVOID / RISK NOTES',sg.avoid||[]);
    if(sg.now&&sg.now.why)h+=listHtml('ENGINE DECISION',[sg.now.why]);
  }else{
    h+='<div class="metric-grid">'+metric('ICT BIAS',sg.bias)+metric('MTF ALIGNMENT',sg.alignment)+
      metric('ICT SCORE',sg.score==null?'-':sg.score)+metric('SOURCE',sg.source)+'</div>';
    const fs=sg.frames||{},rows=Object.keys(fs).sort().map(tf=>tf+': '+(fs[tf].bias||'-')+' · '+(fs[tf].event||'-')+(fs[tf].sweep?' · '+fs[tf].sweep:''));
    h+=listHtml('MULTI-TIMEFRAME ICT READ',rows);
    h+=listHtml('ICT PRO REASONS',sg.reasons||[]);
  }
  if(sg.frame_context&&S.mode==='analyze'){
    const fc=sg.frame_context,rows=Object.keys(fc).sort().map(tf=>tf+': '+(fc[tf].bias||'-')+' · '+(fc[tf].event||'-')+' · '+(fc[tf].pd_zone||'-'));
    h+=listHtml('TIMEFRAME CONTEXT',rows);
  }
  if(sg.source_audit&&Object.keys(sg.source_audit).length){
    const audit=Object.keys(sg.source_audit).sort().map(tf=>tf+': '+sg.source_audit[tf]);
    h+=listHtml('DATA SOURCE BY TIMEFRAME',audit);
  }
  h+='<div class="muted" style="font-size:11px;margin-top:8px">Updated '+new Date((sg.updated_at||Date.now()/1000)*1000).toLocaleTimeString()+' · Engine output from the existing Python bot</div>';
  if(sg.detail)h+='<details><summary class="muted" style="cursor:pointer;margin-top:8px">Full native Instant detail</summary><div class="detailbox">'+esc(sg.detail)+'</div></details>';
  $('#sigbody').innerHTML=h||'<span class="muted">កំពុងវិភាគ…</span>';
}
function ema(a,n){const k=2/(n+1),o=[];let e=null;for(let i=0;i<a.length;i++){e=e==null?a[i]:a[i]*k+e*(1-k);o.push(i<n-1?null:e)}return o}

/* ---------- canvas chart ---------- */
function niceStep(range,target){const raw=range/target,p=Math.pow(10,Math.floor(Math.log10(raw))),f=raw/p;return (f<1.5?1:f<3.5?2:f<7.5?5:10)*p}
function tlabel(t){if(!t)return '';const d=new Date(t*1000),p=n=>String(n).padStart(2,'0');
  return (S.tf==='H4'||S.tf==='H1')&&d.getHours()===0?p(d.getMonth()+1)+'-'+p(d.getDate()):p(d.getHours())+':'+p(d.getMinutes())}
function draw(){
  const cv=$('#cv'),box=cv.parentElement,dpr=window.devicePixelRatio||1,W=box.clientWidth,H=box.clientHeight;
  if(!W||!H)return;
  if(cv.width!==Math.round(W*dpr)||cv.height!==Math.round(H*dpr)){cv.width=Math.round(W*dpr);cv.height=Math.round(H*dpr)}
  const g=cv.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);g.fillStyle='#131722';g.fillRect(0,0,W,H);
  const C=S.candles;
  if(!C.length){g.fillStyle='#8a8f9c';g.font='14px sans-serif';g.fillText('កំពុងទាញទិន្នន័យ…',16,28);return}
  const R=70,B=22,T=8,L=4,pw=W-R-L,ph=H-B-T,nb=S.bars;
  S.off=Math.max(0,Math.min(S.off,Math.max(0,C.length-10)));
  const end=C.length-S.off,start=Math.max(0,end-nb),vis=C.slice(start,end),gap=nb-vis.length,bw=pw/nb;
  let hi=-1e18,lo=1e18;vis.forEach(c=>{if(c.h>hi)hi=c.h;if(c.l<lo)lo=c.l});
  const pad=(hi-lo)*.07||1;hi+=pad;lo-=pad;
  const y=p=>T+(hi-p)/(hi-lo)*ph,xi=i=>L+(i+gap)*bw+bw/2;
  g.font='11px system-ui,sans-serif';g.textBaseline='middle';
  // grid + price scale
  const st=niceStep(hi-lo,7);g.strokeStyle='#222736';g.lineWidth=1;g.fillStyle='#8a8f9c';g.textAlign='left';
  for(let p=Math.ceil(lo/st)*st;p<hi;p+=st){const yy=Math.round(y(p))+.5;g.beginPath();g.moveTo(L,yy);g.lineTo(W-R,yy);g.stroke();g.fillText(fmt(p),W-R+6,yy)}
  // time axis
  g.textAlign='center';const k=Math.max(1,Math.ceil(90/bw));
  for(let i=0;i<vis.length;i++){if((start+i)%k===0){const x=Math.round(xi(i))+.5;g.strokeStyle='#1c2030';g.beginPath();g.moveTo(x,T);g.lineTo(x,T+ph);g.stroke();g.fillStyle='#8a8f9c';g.fillText(tlabel(vis[i].t),x,H-B/2)}}
  // volume
  let vm=0;vis.forEach(c=>{if(c.v>vm)vm=c.v});
  if(vm>0){vis.forEach((c,i)=>{const h=c.v/vm*ph*.14;g.fillStyle=c.c>=c.o?'rgba(38,166,154,.25)':'rgba(239,83,80,.25)';g.fillRect(xi(i)-bw*.35,T+ph-h,bw*.7,h)})}
  // candles
  vis.forEach((c,i)=>{
    const up=c.c>=c.o,col=up?'#26a69a':'#ef5350',x=xi(i);
    g.strokeStyle=col;g.fillStyle=col;g.lineWidth=1;
    g.beginPath();g.moveTo(Math.round(x)+.5,y(c.h));g.lineTo(Math.round(x)+.5,y(c.l));g.stroke();
    const top=y(Math.max(c.o,c.c)),bh=Math.max(1,Math.abs(y(c.o)-y(c.c)));
    g.fillRect(x-bw*.35,top,Math.max(1,bw*.7),bh);
  });
  // EMA
  [[S.ema20,'#f0b90b'],[S.ema50,'#7aa2ff']].forEach(([arr,col])=>{
    g.strokeStyle=col;g.lineWidth=1.3;g.beginPath();let on=false;
    for(let i=0;i<vis.length;i++){const v=arr[start+i];if(v==null){on=false;continue}const x=xi(i),yy=y(v);if(!on){g.moveTo(x,yy);on=true}else g.lineTo(x,yy)}
    g.stroke()});
  // plan lines
  const pl=S.plan;
  if(pl){[['ENTRY',pl.entry,'#7aa2ff'],['SL',pl.sl,'#ef5350'],['TP1',pl.tp1,'#26a69a'],['TP2',pl.tp2,'#26a69a'],['TP3',pl.tp3,'#26a69a']].forEach(([n,p,col])=>{
    if(typeof p!=='number'||p<lo||p>hi)return;const yy=Math.round(y(p))+.5;
    g.setLineDash([6,4]);g.strokeStyle=col;g.lineWidth=1.2;g.beginPath();g.moveTo(L,yy);g.lineTo(W-R,yy);g.stroke();g.setLineDash([]);
    g.fillStyle=col;g.fillRect(L+4,yy-8,n.length*7+10,16);g.fillStyle='#fff';g.textAlign='left';g.fillText(n,L+9,yy)})}
  // last price
  const lc=C[C.length-1],ly=Math.round(y(lc.c))+.5,lcol=lc.c>=lc.o?'#26a69a':'#ef5350';
  if(S.off===0&&lc.c>=lo&&lc.c<=hi){g.setLineDash([2,3]);g.strokeStyle=lcol;g.beginPath();g.moveTo(L,ly);g.lineTo(W-R,ly);g.stroke();g.setLineDash([]);
    g.fillStyle=lcol;g.fillRect(W-R,ly-9,R,18);g.fillStyle='#fff';g.textAlign='left';g.fillText(fmt(lc.c),W-R+6,ly)}
  // crosshair + legend
  let c=lc;
  if(S.hover){
    const hx=S.hover.x,hy=S.hover.y;
    if(hx>=L&&hx<=W-R&&hy>=T&&hy<=T+ph){
      let idx=Math.floor((hx-L)/bw)-gap;idx=Math.max(0,Math.min(vis.length-1,idx));c=vis[idx]||lc;
      g.setLineDash([3,3]);g.strokeStyle='#5d6272';g.lineWidth=1;
      g.beginPath();g.moveTo(Math.round(xi(idx))+.5,T);g.lineTo(Math.round(xi(idx))+.5,T+ph);g.stroke();
      g.beginPath();g.moveTo(L,Math.round(hy)+.5);g.lineTo(W-R,Math.round(hy)+.5);g.stroke();g.setLineDash([]);
      const hp=hi-(hy-T)/ph*(hi-lo);g.fillStyle='#363a45';g.fillRect(W-R,hy-9,R,18);g.fillStyle='#fff';g.textAlign='left';g.fillText(fmt(hp),W-R+6,hy);
    }
  }
  const chg=c.c-c.o;
  $('#legend').innerHTML='O '+fmt(c.o)+'  H '+fmt(c.h)+'  L '+fmt(c.l)+'  C '+fmt(c.c)+'  <span style="color:'+(chg>=0?'#26a69a':'#ef5350')+'">'+(chg>=0?'+':'')+fmt(chg)+'</span>';
}
(function(){
  const cv=$('#cv');let drag=null;
  cv.addEventListener('pointerdown',e=>{cv.setPointerCapture(e.pointerId);drag={x:e.clientX,off:S.off}});
  cv.addEventListener('pointermove',e=>{
    const r=cv.getBoundingClientRect();S.hover={x:e.clientX-r.left,y:e.clientY-r.top};
    if(drag){const bw=(r.width-74)/S.bars;S.off=Math.max(0,drag.off+Math.round((e.clientX-drag.x)/bw))}
    draw()});
  cv.addEventListener('pointerup',()=>{drag=null});
  cv.addEventListener('pointerleave',()=>{S.hover=null;draw()});
  cv.addEventListener('wheel',e=>{e.preventDefault();S.bars=Math.max(30,Math.min(400,Math.round(S.bars*(e.deltaY>0?1.12:.89))));draw()},{passive:false});
  cv.addEventListener('dblclick',()=>{S.bars=120;S.off=0;draw()});
  new ResizeObserver(draw).observe(cv.parentElement);
})();

/* ---------- pro PNG tab ---------- */
function setTab(t){
  S.tab=t;$('#tabLive').classList.toggle('on',t==='live');$('#tabPng').classList.toggle('on',t==='png');
  $('#live').style.display=t==='live'?'block':'none';$('#pngbox').style.display=t==='png'?'block':'none';
  $('#legend').style.display=t==='live'?'block':'none';
  if(t==='png')loadPng();else draw();
}
$('#tabLive').onclick=()=>setTab('live');$('#tabPng').onclick=()=>setTab('png');
function setMode(view){
  if(!['instant','lily'].includes(view))return;
  S.view=view;
  S.mode='instant';
  const title=$('#engineTitle');if(title)title.textContent='⚡ INSTANT SIGNAL GENERATOR';
  document.body.classList.toggle('lily-mode',view==='lily');
  document.body.classList.toggle('instant-mode',view==='instant');
  $('#dashInstant').classList.toggle('on',view==='instant');
  $('#dashLily').classList.toggle('on',view==='lily');
  if(view==='lily'){
    setTab('png');
    $('#pngmsg').textContent='🌸 Lily + TradingView · '+S.symbol+' '+S.tf;
    loadCandles();
  }else{
    S.candles=[];S.meta=null;S.plan=null;setTab('live');
    loadSignal();
  }
}
$('#dashInstant').onclick=()=>setMode('instant');
$('#dashLily').onclick=()=>setMode('lily');
let pngUrl=null;
async function loadPng(){
  $('#pngmsg').style.display='block';$('#pngmsg').textContent='🌸 កំពុងគូស Chart '+S.symbol+' '+S.tf+'…';$('#png').style.display='none';
  try{
    const r=await api('/api/chart.png?symbol='+S.symbol+'&tf='+S.tf);
    if(!r.ok){const j=await r.json();throw new Error(j.error||r.status)}
    const b=await r.blob();if(pngUrl)URL.revokeObjectURL(pngUrl);pngUrl=URL.createObjectURL(b);
    $('#png').src=pngUrl;$('#png').style.display='inline-block';$('#pngmsg').style.display='none';
  }catch(e){if(e.message!=='auth')$('#pngmsg').textContent='⚠️ '+String(e.message||e)}
}

/* ---------- Lily chat ---------- */
const msgs=$('#msgs');
function addMsg(cls,content,isHtml){const d=document.createElement('div');d.className='m '+cls;if(isHtml)d.innerHTML=content;else d.textContent=content;msgs.appendChild(d);msgs.scrollTop=msgs.scrollHeight;return d}
let sending=false;
async function send(text){
  text=(text||'').trim();if(!text||sending)return;sending=true;$('#send').disabled=true;
  addMsg('u',text);const w=addMsg('a','🌸 កំពុងគិត…');
  try{
    const r=await api('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:text,symbol:S.symbol})});
    const j=await r.json();
    if(!r.ok)throw new Error(j.error||r.status);
    w.innerHTML=j.answer_html||'…';
    if(j.chart){S.symbol=j.chart.symbol;S.tf=j.chart.tf;saveView();syncControls();S.candles=[];if(S.view!=='instant')loadCandles();if(S.view!=='lily')loadSignal();setTab('png')}
  }catch(e){if(e.message!=='auth')w.textContent='⚠️ '+String(e.message||e)}
  finally{sending=false;$('#send').disabled=false;msgs.scrollTop=msgs.scrollHeight}
}
$('#send').onclick=()=>{const q=$('#q');const v=q.value;q.value='';send(v)};
$('#q').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();$('#send').click()}});
['វិភាគមាសឥឡូវ','BTC now','គូស chart មាស M15','គូស chart BTC H1'].forEach(t=>{const c=document.createElement('span');c.className='chip';c.textContent=t;c.onclick=()=>send(t);$('#chips').appendChild(c)});

/* ---------- boot ---------- */
function loop(fn,ms){const run=()=>{if(!document.hidden&&TOKEN)fn();setTimeout(run,ms)};setTimeout(run,ms)}
async function start(){
  if(S.started){onViewChange();return}S.started=true;
  document.body.classList.toggle('instant-mode',S.view==='instant');
  document.body.classList.toggle('lily-mode',S.view==='lily');
  if(S.view!=='instant')loadCandles();
  if(S.view!=='lily')loadSignal();
  loop(()=>{if(S.view!=='instant')loadCandles()},8000);
  loop(()=>{if(S.view!=='lily')loadSignal()},12000);
}
(async function(){
  try{const r=await fetch('/api/config');buildControls(await r.json())}catch(e){}
  if(!TOKEN){showLogin()}else{start()}
})();
</script></body></html>
'''


# ----------------------------------------------------------------------------- entry point
def main():
    global core
    core = load_core()
    start_web()
    if (os.environ.get("WEB_ONLY") or "").strip() in ("1", "true", "yes", "on"):
        print("WEB_ONLY=1: Telegram polling is NOT started.")
        while True:
            time.sleep(3600)
    core.main()                                  # unchanged Telegram bot (blocks forever)


if __name__ == "__main__":
    main()
