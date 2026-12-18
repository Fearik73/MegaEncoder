import asyncio
import contextvars
import difflib
import inspect
import io
import itertools
import os
import re
import subprocess
import threading
import time
from collections import Counter
from types import SimpleNamespace

import numpy as np

from Encoder.utils.ocr import config, ocr
from Encoder.utils.ocr.ocr import (
    _clean, _glare_ok, _groups, _only_simple, _outline, _persist_k, _refine, _sim, probe, region, set_lang,
)
from Encoder.utils.ocr.subs import clean, core_len


MIN_DUR = 0.8


GAP_FIX = 0.06


def _side(it: dict) -> str:
    return (it.get("meta") or {}).get("side", "bottom")


def tidy(items: list):
    chains = {}
    for it in items:
        chains.setdefault(_side(it), []).append(it)
    for ch in chains.values():
        for i, it in enumerate(ch):
            if i:
                prev = ch[i - 1]
                if it["start"] < prev["start"]:
                    it["start"] = prev["start"]
                if round(it["start"] * 100) <= round(prev["end"] * 100):
                    it["start"] = prev["end"] + GAP_FIX
            it["end"] = max(it["end"], it["start"] + MIN_DUR)
            if i + 1 < len(ch):
                nxt = ch[i + 1]["start"]
                if it["end"] > nxt:
                    it["end"] = max(it["start"] + 0.1, nxt)


def _strips(proc, rsize, rgb, n, sh, cw):
    while True:
        raw = proc.stdout.read(rsize)
        if len(raw) < rsize:
            return
        g = np.frombuffer(raw, np.uint8)
        if rgb:
            g = g.reshape(-1, 3).min(1)
        g = g.reshape(n * sh, cw)
        yield [np.ascontiguousarray(g[i * sh : (i + 1) * sh]) for i in range(n)]


def _pick(it, i):
    for g in it:
        yield g[i]


def _stream(grays):
    k = _persist_k()
    buf, base, nxt = [], 0, 0

    def make(n):
        i = n - base
        b = buf[i]
        m = b
        for j in range(max(0, i - k), min(len(buf), i + k + 1)):
            if j != i:
                m = np.minimum(m, buf[j])
        return _refine(b, m >= config.OCR_WHITE).tobytes()

    for g in grays:
        buf.append(_outline(g, _clean(g)))
        total = base + len(buf)
        while nxt <= total - 1 - k:
            yield make(nxt)
            nxt += 1
        drop = nxt - k - base
        if drop > 0:
            del buf[:drop]
            base += drop
    total = base + len(buf)
    while nxt < total:
        yield make(nxt)
        nxt += 1


def _short_ok(text, conf, meta, ref, pre):
    simple = _only_simple(text)
    aligned = None
    if len(ref) >= 3 and meta["bands"] == 1:
        mid = sorted(ref)[len(ref) // 2]
        aligned = abs(meta["top"] + meta["h1"] / 2 - mid) <= 0.02
        if not aligned:
            return False
    strict = simple and aligned is not True
    if strict and conf < 0.95:
        return False
    agree, seen = pre
    if seen == 0:
        return conf >= 0.9 and not simple
    return agree >= min(2 if strict else 1, seen)


DIGIT_RE = re.compile("[0-9０-９]")


def _png(arr) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, "PNG")
    return buf.getvalue()


class _Strip:

    def __init__(self, side: str, ys: int, c):
        self.side, self.ys, self.c = side, ys, c
        self.line = self.run = self.prev = None
        self.pcnt, self.miss, self.ref = 0, False, []

    def measure(self, buf, geom):
        c = self.c
        f = np.frombuffer(buf, np.uint8).reshape(c.sh, c.cw)
        t0, t1 = max(0, int(geom[0]) - 6), min(c.sh, int(geom[1]) + 7)
        win = f[t0:t1, int(c.cw * 0.2) : int(c.cw * 0.8)] >= config.OCR_WHITE
        rows = np.flatnonzero(win.sum(1) >= 8)
        if len(rows):
            top, bot = t0 + rows[0], t0 + rows[-1]
        else:
            top, bot = geom[0], geom[1]
        return {"top": (self.ys + top) / c.oh, "h1": (bot - top + 1) / c.oh, "bands": geom[2]}

    def extent(self, line, meta):
        c = self.c
        n = len(line["frames"])
        cxs, bots = [], []
        for i in sorted({n // 5, 2 * n // 5, 3 * n // 5, 4 * n // 5}):
            b = _box(np.frombuffer(line["frames"][min(i, n - 1)], np.uint8).reshape(c.sh, c.cw) >= config.OCR_WHITE)
            if b:
                cxs.append((c.x0 + (b[2] + b[3] + 1) / 2) / c.ow)
                bots.append((self.ys + b[1] + 1) / c.oh)
        if cxs:
            meta["cx"] = sorted(cxs)[len(cxs) // 2]
            meta["bot"] = sorted(bots)[len(bots) // 2]

    def finish(self, line):
        c = self.c
        n = line["n"]
        if n < 2:
            return None
        shift = _persist_k() / c.fps
        s, e = max(c.start, line["start"] - shift), line["last"] + c.half + shift
        res = _best_build(c.path, (c.ow, c.oh, c.sh, self.ys, c.cw, c.x0), line, (c.sh, c.cw))
        if res is None:
            return ("unread", s, e, c.frac(c.cur[0]), self.side) if e - s >= 0.8 else None
        text, conf, geom, idx = res
        if core_len(text) < config.OCR_MIN_CHARS:
            return None
        flags = set()
        if n < c.min_n:
            if conf < config.OCR_FLAG_CONF or len(text) < 2:
                return None
            flags.add("short")
        if conf < config.OCR_FLAG_CONF:
            flags.add("low")
        meta = self.measure(line["frames"][idx], geom)
        meta["conf"] = conf
        meta["side"] = self.side
        self.extent(line, meta)
        if line.get("lens_geo"):
            meta.update(line["lens_geo"])
        if DIGIT_RE.search(text):
            meta["img"] = line.get("png") or _png(np.frombuffer(line["frames"][idx], np.uint8).reshape(c.sh, c.cw))
        if core_len(text) <= 2:
            if not _short_ok(text, conf, meta, self.ref, line.get("agree") or (0, 0)):
                return None
        elif conf >= 0.9 and meta["bands"] == 1 and n >= c.min_n:
            self.ref.append(meta["top"] + meta["h1"] / 2)
        return ("line", {"start": s, "end": e, "text": text, "conf": conf, "flags": flags, "meta": meta, "side": self.side})

    def glare(self, run):
        c = self.c
        hits, shots, step = _glare_build(c.path, (c.ow, c.oh, c.sh, self.ys, c.cw, c.x0), run, c.is_cancelled)
        return ("glare", {
            "start": max(c.start, run["t0"] - c.half), "end": run["t1"] + c.half,
            "hits": hits, "step": step, "shots": shots, "side": self.side,
        })

    def feed(self, t, buf):
        c = self.c
        out = []
        mask = np.frombuffer(buf, np.uint8) >= config.OCR_WHITE
        cnt = int(np.count_nonzero(mask))
        if cnt > c.hi:
            self.miss = False
            if self.line:
                ev = self.finish(self.line)
                self.line = None
                if ev:
                    out.append(ev)
            self.prev = None
            if self.run is None:
                self.run = {"t0": t, "frames": [(t, buf)], "n": 0}
            self.run["t1"] = t
            self.run["last"] = (t, buf)
            self.run["n"] += 1
            if self.run["n"] % c.gstep == 0 and len(self.run["frames"]) < 240:
                self.run["frames"].append((t, buf))
            return out
        if self.run is not None:
            out.append(self.glare(self.run))
            self.run = None
        line = self.line
        ok = cnt >= (c.lo // 2 if line is not None else c.lo)
        same = False
        if ok and line is not None and self.prev is not None:
            union = int(np.count_nonzero(mask | self.prev))
            inter = int(np.count_nonzero(mask & self.prev))
            small, big = min(cnt, self.pcnt), max(cnt, self.pcnt)
            same = union > 0 and (
                inter / union >= config.OCR_SIM or (small >= 0.2 * big and inter / max(small, 1) >= 0.9)
            )
        if same:
            self.miss = False
            line["last"] = t
            line["n"] += 1
            if len(line["frames"]) < 160:
                line["frames"].append(buf)
                line["ts"].append(t)
        elif ok and line is not None and not self.miss:
            self.miss = True
            return out
        else:
            self.miss = False
            if line:
                ev = self.finish(line)
                self.line = None
                if ev:
                    out.append(ev)
            if ok:
                self.line = {"start": max(c.start, t - c.half), "last": t, "n": 1, "frames": [buf], "ts": [t]}
        self.prev = mask if ok else None
        self.pcnt = cnt
        return out

    def close(self):
        out = []
        if self.run is not None and not self.c.is_cancelled():
            out.append(self.glare(self.run))
        if self.line and not self.c.is_cancelled():
            ev = self.finish(self.line)
            if ev:
                out.append(ev)
        self.run = self.line = None
        return out


def _events(path, is_cancelled, start, end):
    W, H, dur = probe(path)
    if dur and start >= dur:
        raise RuntimeError("Start time is beyond the end of the video.")
    stop = min(end, dur) if (end and dur) else (end or dur)
    span = (stop - start) if stop else 0
    ow, oh, sh, y, cw, x0 = region(W, H)
    strips = [("bottom", y)]
    if config.OCR_TOP and 2 * sh <= oh:
        strips.append(("top", 0))
    n = len(strips)
    fps = config.OCR_FPS
    fsize = cw * sh
    rgb = config.OCR_COLOR != "any"
    rsize = fsize * n * (3 if rgb else 1)
    fmt = "rgb24" if rgb else "gray"
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path]
    if end:
        cmd += ["-t", f"{max(end - start, 0.1):.3f}"]
    if n == 1:
        crop = f"crop={cw}:{sh}:{x0}:{y}"
    else:
        crop = (f"split[a][b];[a]crop={cw}:{sh}:{x0}:{y}[bt];[b]crop={cw}:{sh}:{x0}:0[tp];[bt][tp]vstack")
    cmd += [
        "-an", "-sn",
        "-vf", f"fps={fps}:start_time=0,scale={ow}:{oh},{crop},format={fmt}",
        "-f", "rawvideo", "-pix_fmt", fmt, "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=rsize * 2)
    cur = [start]

    def frac(t):
        return min(1.0, max(0.0, (t - start) / span)) if span else 0.0

    c = SimpleNamespace(
        path=path, is_cancelled=is_cancelled, start=start, fps=fps, half=0.5 / fps,
        ow=ow, oh=oh, sh=sh, cw=cw, x0=x0,
        lo=int(fsize * config.OCR_MIN_FRAC), hi=int(fsize * config.OCR_MAX_FRAC),
        min_n=max(2, round(config.OCR_MIN_LINE * fps)), gstep=max(1, round(fps / 4)),
        cur=cur, frac=frac,
    )
    machines = [_Strip(side, ys, c) for side, ys in strips]
    try:
        tees = itertools.tee(_strips(proc, rsize, rgb, n, sh, cw), n)
        frames = zip(*[_stream(_pick(tee, i)) for i, tee in enumerate(tees)])
        idx, tick = 0, start
        for bufs in frames:
            if is_cancelled():
                return
            t = start + idx / fps
            cur[0] = t
            idx += 1
            for m, buf in zip(machines, bufs):
                yield from m.feed(t, buf)
            if t - tick >= 0.5:
                tick = t
                yield ("tick", t, frac(t), {m.side: (m.line["start"] if m.line else None) for m in machines})
        for m in machines:
            yield from m.close()
    finally:
        proc.kill()
        proc.stdout.close()
        proc.wait()


def scan(path: str, is_cancelled, start: float = 0.0, end=None, lang: str = "zh"):
    set_lang(lang)
    held, fr, beat = {}, 0.0, start

    def out(L):
        meta = {**(L.get("meta") or {"conf": 0.0}), "side": L["side"]}
        return (L["start"], L["end"], L["text"], fr, ",".join(sorted(L["flags"])), meta)

    for ev in _events(path, is_cancelled, start, end):
        kind = ev[0]
        if kind == "tick":
            fr = ev[2]
            for side in list(held):
                h, nxt = held[side], ev[3].get(side)
                if ev[1] - h["end"] > 1.2 and (nxt is None or nxt - h["end"] > 1.0):
                    yield out(held.pop(side))
            if ev[1] - beat >= 20:
                beat = ev[1]
                yield (None, None, None, fr, "beat", None)
        elif kind == "unread":
            if ev[4] in held:
                yield out(held.pop(ev[4]))
            yield (ev[1], ev[2], None, ev[3], "unread", None)
        elif kind == "line":
            L = ev[1]
            side = L["side"]
            h = held.get(side)
            if h:
                gl = "glare" in h["flags"]
                same_short = h["text"] == L["text"] and len(L["text"]) <= 2
                if L["start"] - h["end"] <= (1.0 if (gl or same_short) else 0.35) and _sim(h["text"], L["text"]) >= (0.7 if gl else 0.85):
                    if gl:
                        h["text"], h["conf"] = L["text"], L["conf"]
                    h["meta"] = h.get("meta") or L.get("meta")
                    h["end"] = max(h["end"], L["end"])
                    h["flags"] |= L["flags"]
                    continue
                yield out(h)
            held[side] = L
        elif kind == "glare":
            G = ev[1]
            side = G["side"]
            groups = _groups(G["hits"], G["step"])
            if not groups:
                if G["end"] - G["start"] >= 0.5:
                    if side in held:
                        yield out(held.pop(side))
                    yield (G["start"], G["end"], None, fr, "unread", None)
                continue
            for g in groups:
                if core_len(g["text"]) < config.OCR_MIN_CHARS:
                    continue
                if core_len(g["text"]) <= 2:
                    if _only_simple(g["text"]) or len(g["hits"]) < 2 or sum(1 for t, _ in g["hits"] if t == g["text"]) < 2:
                        continue
                gs = max(G["start"], g["t0"] - G["step"] / 2)
                ge = min(G["end"], g["t1"] + G["step"] / 2)
                img = None
                if DIGIT_RE.search(g["text"]):
                    ts = [t for t in G.get("shots", {}) if g["t0"] <= t <= g["t1"]]
                    if ts:
                        img = G["shots"][ts[len(ts) // 2]]
                h = held.get(side)
                if h and gs - h["end"] <= 1.0 and _sim(h["text"], g["text"]) >= 0.7:
                    h["end"] = max(h["end"], ge)
                    h["flags"].add("glare")
                    if img and not (h.get("meta") or {}).get("img"):
                        h["meta"] = {**(h.get("meta") or {"conf": 0.0}), "img": img}
                    continue
                if h:
                    yield out(h)
                held[side] = {"start": gs, "end": ge, "text": g["text"], "conf": g["conf"], "flags": {"glare"}, "side": side}
                if img:
                    held[side]["meta"] = {"conf": 0.0, "img": img}
    for h in sorted(held.values(), key=lambda x: x["start"]):
        yield out(h)


def merge(items: list, gap: float = 0.4):
    out, last = [], {}
    for it in items:
        prev = last.get(_side(it))
        if prev is not None and prev["zh"] == it["zh"] and it["start"] - prev["end"] <= gap:
            prev["end"] = it["end"]
            fl = set(filter(None, (prev.get("flag", "") + "," + it.get("flag", "")).split(",")))
            prev["flag"] = ",".join(sorted(fl))
        else:
            out.append(it)
            last[_side(it)] = it
    return out


MODE = contextvars.ContextVar("lens_mode", default="lens")


LENS_CONF = 0.95


_BLOCK_WORDS = ("429", "403", "too many", "captcha", "unusual traffic", "forbidden", "blocked", "consent", "sorry")


_LADDER = (60, 300, 900, 1800, 3600)


class LensCancelled(Exception):
    pass


class LensBlocked(RuntimeError):
    pass


class LensError(RuntimeError):
    pass


class _Suspect(Exception):
    pass


lens_state = {"requests": 0, "blocks": 0, "wait_until": 0.0, "why": "", "cancel": None}


_pace_lock = threading.Lock()


_next_at = [0.0]


_empty = [0]


_loop_box = {"loop": None, "api": None, "sig": None}


_loop_lock = threading.Lock()


def lens_reset():
    lens_state.update(requests=0, blocks=0, wait_until=0.0, why="")
    _empty[0] = 0


def _cancelled() -> bool:
    f = lens_state.get("cancel")
    return bool(f and f())


def _sleep(sec: float, why: str = ""):
    end = time.monotonic() + max(0.0, sec)
    if why:
        lens_state["wait_until"], lens_state["why"] = end, why
    try:
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return
            if _cancelled():
                raise LensCancelled()
            time.sleep(min(1.0, left))
    finally:
        if why:
            lens_state["wait_until"], lens_state["why"] = 0.0, ""


def _pace():
    gap = 60.0 / max(1, config.LENS_RPM)
    with _pace_lock:
        now = time.monotonic()
        at = max(now, _next_at[0])
        _next_at[0] = at + gap
    _sleep(at - now)


def _loop():
    with _loop_lock:
        if _loop_box["loop"] is None:
            lp = asyncio.new_event_loop()
            threading.Thread(target=lp.run_forever, daemon=True, name="lens-loop").start()
            _loop_box["loop"] = lp
    return _loop_box["loop"]


def _as_text(out) -> str:
    if out is None:
        return ""
    if isinstance(out, str):
        return out
    if isinstance(out, dict):
        for k in ("ocr_text", "full_text", "text", "result"):
            if isinstance(out.get(k), str):
                return out[k]
        return ""
    if isinstance(out, (list, tuple)):
        return "\n".join(_as_text(x) for x in out)
    return str(out)


def _make_api(cls, cfg: dict):
    if not cfg:
        return cls()
    try:
        return cls(config=cfg)
    except TypeError:
        if "proxy" in cfg:
            try:
                return cls(proxy=cfg["proxy"])
            except TypeError:
                pass
    raise LensError("this chrome-lens-py version does not accept LENS_PROXY / LENS_COOKIES, set both to - in /os")


async def _close_api():
    api, _loop_box["api"] = _loop_box["api"], None
    if api is not None and hasattr(api, "__aexit__"):
        try:
            await api.__aexit__(None, None, None)
        except Exception:
            pass


async def _call_raw(pil):
    sig = (config.LENS_PROXY, config.LENS_COOKIES)
    if _loop_box["api"] is None or _loop_box["sig"] != sig:
        await _close_api()
        from chrome_lens_py import LensAPI

        cfg = {}
        if config.LENS_PROXY.strip() not in ("", "-"):
            cfg["proxy"] = config.LENS_PROXY.strip()
        if config.LENS_COOKIES.strip() not in ("", "-") and os.path.isfile(config.LENS_COOKIES.strip()):
            cfg["headers"] = {"cookie": config.LENS_COOKIES.strip()}
        api = _make_api(LensAPI, cfg)
        if hasattr(api, "__aenter__"):
            api = (await api.__aenter__()) or api
        _loop_box["api"], _loop_box["sig"] = api, sig
    api = _loop_box["api"]
    out = api.process_image(pil) if hasattr(api, "process_image") else api.get_full_text(pil)
    if inspect.isawaitable(out):
        out = await out
    return out


class _Text(str):

    words = ()


def _words(out) -> list:
    if not isinstance(out, dict):
        return []
    got = []
    for w in out.get("word_data") or []:
        try:
            g = w["geometry"]
            if str(g.get("coordinate_type", "NORMALIZED")).upper() != "NORMALIZED":
                continue
            got.append((str(w.get("word", "")), float(g["center_x"]), float(g["center_y"]), float(g["width"]), float(g["height"])))
        except Exception:
            continue
    return got


async def _call(pil) -> str:
    out = await _call_raw(pil)
    text = _Text(_as_text(out))
    text.words = _words(out)
    return text


def lens_raw(pil):
    return asyncio.run_coroutine_threadsafe(_call_raw(pil), _loop()).result(timeout=90)


def lens_read(pil) -> str:
    loop = _loop()
    waited, blocks, soft = 0.0, 0, 0
    while True:
        if _cancelled():
            raise LensCancelled()
        _pace()
        try:
            fut = asyncio.run_coroutine_threadsafe(_call(pil), loop)
            try:
                text = fut.result(timeout=90)
            except BaseException:
                fut.cancel()
                raise
            lens_state["requests"] += 1
            if text.strip():
                _empty[0] = 0
                return text
            _empty[0] += 1
            if _empty[0] < config.LENS_EMPTY:
                return ""
            raise _Suspect(f"{_empty[0]} empty answers in a row")
        except LensCancelled:
            raise
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            if isinstance(e, (LensError, AttributeError, TypeError, ImportError)):
                raise LensError(msg)
            if isinstance(e, _Suspect) or any(w in msg.lower() for w in _BLOCK_WORDS):
                blocks += 1
                lens_state["blocks"] += 1
                wait_s = _LADDER[min(blocks - 1, len(_LADDER) - 1)]
                if waited + wait_s > config.LENS_MAX_WAIT * 60:
                    raise LensBlocked(msg)
                _sleep(wait_s, f"blocked ({msg[:70]})")
                waited += wait_s
                _empty[0] = 0
                continue
            soft += 1
            if soft > 3:
                raise LensError(msg)
            _sleep(5 * 3 ** (soft - 1), f"retrying ({msg[:70]})")


def clean_lens(text: str, lang: str) -> str:
    if lang == "en":
        return clean(text, lang)
    keep = "0123456789０１２３４５６７８９" if MODE.get() == "build" else ""
    out = "".join(c for c in text if "\u4e00" <= c <= "\u9fff" or "\u3400" <= c <= "\u4dbf" or c in keep)
    return re.sub("一{2,}", "一", out)


def _grab(path: str, t: float, geo):
    ow, oh, sh, y, cw, x0 = geo
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{max(t, 0.0):.3f}", "-i", path,
        "-an", "-sn", "-frames:v", "1",
        "-vf", f"scale={ow}:{oh},crop={cw}:{sh}:{x0}:{y},format=rgb24",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    try:
        raw = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120).stdout
    except Exception:
        return None
    need = cw * sh * 3
    if len(raw) < need:
        return None
    return np.frombuffer(raw[:need], np.uint8).reshape(sh, cw, 3)


def _box(m: np.ndarray):
    rows = np.flatnonzero(m.sum(1) >= 3)
    if not len(rows):
        return None
    runs = np.split(rows, np.flatnonzero(np.diff(rows) > 6) + 1)
    runs = [r for r in runs if r[-1] - r[0] + 1 >= 12] or runs
    top, bot = int(runs[0][0]), int(runs[-1][-1])
    cols = np.flatnonzero(m[top : bot + 1].sum(0) >= 2)
    if not len(cols):
        return None
    return top, bot, int(cols[0]), int(cols[-1]), runs


def _lens_geo(words, org, size, geo):
    ow, oh, sh, ys, cw, x0 = geo
    ws = sorted((w for w in words if clean_lens(w[0], ocr.LANG)), key=lambda w: w[2])
    if not ws:
        return None
    hmed = sorted(w[4] for w in ws)[len(ws) // 2] or 0.01
    rows = [[ws[0]]]
    for w in ws[1:]:
        if w[2] - sum(x[2] for x in rows[-1]) / len(rows[-1]) > 0.6 * hmed:
            rows.append([w])
        else:
            rows[-1].append(w)
    cy = [sum(x[2] for x in r) / len(r) for r in rows]
    chars = [sum(len(x[0]) for x in r) for r in rows]
    a = b = chars.index(max(chars))
    while a > 0 and cy[a] - cy[a - 1] <= 2.2 * hmed:
        a -= 1
    while b < len(rows) - 1 and cy[b + 1] - cy[b] <= 2.2 * hmed:
        b += 1
    first, last = rows[a], rows[b]
    kept = [w for r in rows[a : b + 1] for w in r]
    W, H = size
    top = min(w[2] - w[4] / 2 for w in first)
    h1 = max(w[2] + w[4] / 2 for w in first) - top
    bot = max(w[2] + w[4] / 2 for w in last)
    mid = (min(w[1] - w[3] / 2 for w in kept) + max(w[1] + w[3] / 2 for w in kept)) / 2
    return {
        "top": (ys + org[1] + top * H) / oh,
        "bot": (ys + org[1] + bot * H) / oh,
        "h1": h1 * H / oh,
        "cx": (x0 + org[0] + mid * W) / ow,
        "bands": b - a + 1,
    }


def _build_read(path: str, geo, t: float, box=None):
    rgb = _grab(path, t, geo)
    if rgb is None:
        return "", None, None
    sh, cw = rgb.shape[:2]
    org = (0, 0)
    if box:
        pad = 24
        org = (max(box[2] - pad, 0), max(box[0] - pad, 0))
        rgb = rgb[org[1] : min(box[1] + pad + 1, sh), org[0] : min(box[3] + pad + 1, cw)]
    crop = np.ascontiguousarray(rgb)
    pic = crop
    if pic.shape[0] < config.LENS_MIN_H:
        k = config.LENS_MIN_H / pic.shape[0]
        try:
            import cv2

            pic = cv2.resize(pic, None, fx=k, fy=k, interpolation=cv2.INTER_CUBIC)
        except Exception:
            pass
    from PIL import Image

    raw = lens_read(Image.fromarray(pic))
    text = clean_lens(raw, ocr.LANG)
    where = _lens_geo(getattr(raw, "words", ()), org, (crop.shape[1], crop.shape[0]), geo) if text else None
    return text, crop, where


def _best_build(path: str, geo, line: dict, shape):
    ts, frames = line["ts"], line["frames"]
    sh, cw = shape
    t0, t1 = ts[0], line["last"]
    picks = []
    for pos in (config.LENS_POS1, config.LENS_POS2):
        t = t0 + (t1 - t0) * pos
        i = min(range(len(ts)), key=lambda k: abs(ts[k] - t))
        if all(i != j for _, j in picks):
            picks.append((t, i))
    boxes = {i: _box(np.frombuffer(frames[i], np.uint8).reshape(sh, cw) >= config.OCR_WHITE) for _, i in picks}
    ok = [b for b in boxes.values() if b]
    area = (min(b[0] for b in ok), max(b[1] for b in ok), min(b[2] for b in ok), max(b[3] for b in ok)) if ok else None

    got, where = [], None
    for t, i in picks:
        text, crop, w = _build_read(path, geo, t, area)
        if text:
            got.append((text, i, crop))
            where = w or where
    line["lens_geo"] = where
    line["agree"] = (0, 0)
    if len(picks) == 2:
        line["agree"] = (1 if len(got) == 2 and _sim(got[0][0], got[1][0]) >= 0.8 else 0, 1)
    if not got:
        return None
    votes = Counter(g[0] for g in got)
    text = max(got, key=lambda g: (votes[g[0]], len(g[0])))[0]
    if len(got) == 2 and votes[text] == 1:
        sm = difflib.SequenceMatcher(None, got[0][0], got[1][0], autojunk=False)
        common = "".join(got[0][0][b.a : b.a + b.size] for b in sm.get_matching_blocks())
        if common:
            text = common
    first = got[0]
    b = boxes.get(first[1])
    geom = (float(b[4][0][0]), float(b[4][0][-1]), len(b[4])) if b else (0.0, float(sh - 1), 1)
    if first[2] is not None:
        line["png"] = _png(first[2])
    return text, LENS_CONF, geom, first[1]


def _glare_build(path: str, geo, run: dict, is_cancelled):
    t0, t1 = run["t0"], run["t1"]
    span = max(t1 - t0, 0.0)
    k = config.LENS_GLARE if span >= 1.0 else 1
    hits, shots = [], {}
    for j in range(k):
        if is_cancelled():
            break
        pos = config.LENS_POS1 + (config.LENS_POS2 - config.LENS_POS1) * j / (k - 1) if k > 1 else (config.LENS_POS1 + config.LENS_POS2) / 2
        text, crop, _ = _build_read(path, geo, t0 + span * pos)
        if not text or not _glare_ok((text, LENS_CONF)):
            continue
        mid = t0 + span * (j + 0.5) / k
        hits.append((mid, text, LENS_CONF))
        if DIGIT_RE.search(text) and crop is not None:
            shots[mid] = _png(crop)
    return hits, shots, max(0.25, span / k)
