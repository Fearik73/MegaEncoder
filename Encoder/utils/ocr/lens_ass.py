import re

BASE_H = 1080
SIZE = 60
FALLBACK_MARGIN = 110
TOP_MIN, TOP_MAX = 0.78, 0.97
TOL = 0.012
CENTRE_TOL = 0.012
SOLO_RISE = 0.03
LINE_PITCH = 1.6
OPEN_AT = 2.0
END_AFTER = 2.0
GOLD = "&H4EC1F2&"


def _time(t: float) -> str:
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _text(line: str) -> str:
    return re.sub(r"<[^>]+>", "", line).replace("{", "(").replace("}", ")")


def build_ass_geo(entries, width: int, height: int, size: int, margin: int, font: str, credits=()) -> str:
    side = round(height / 54)
    k = height / BASE_H
    head = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font},{size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,"
        f"1,0,2,{side},{side},{margin},1\n"
        f"Style: Top,{font},{size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,"
        f"1,0,8,{side},{side},{margin},1\n"
        f"Style: Credit,{font},{size},&H00FFFFFF,&H000000FF,&H00000000,&H96000000,0,0,0,0,100,100,{0.5 * k:g},0,1,"
        f"{2 * k:g},{k:g},2,{side},{side},{margin},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    rows = []
    for s, e, body, *own in entries:
        text = "\\N".join(_text(x) for x in body)
        style, ml, mr, mv = own[0] if own and own[0] else ("Default", 0, 0, 0)
        rows.append((s, f"Dialogue: 0,{_time(s)},{_time(e)},{style},,{ml},{mr},{mv},,{text}"))
    for s, e, raw in credits:
        rows.append((s, f"Dialogue: 1,{_time(s)},{_time(e)},Credit,,0,0,0,,{_credit_text(raw, e - s, k)}"))
    rows.sort(key=lambda r: r[0])
    return head + "\n".join(r for _, r in rows) + "\n"


def _hl(m) -> str:
    return "{\\c" + GOLD + "}" + m.group(1) + "{\\c&HFFFFFF&}"


def _credit_text(raw: str, dur: float, k: float = 1.0) -> str:
    raw = raw.strip().replace("\\n", "\\N").replace("{", "(").replace("}", ")")
    out = []
    for i, part in enumerate(raw.split("\\N")):
        part = re.sub(r"(?<=\bby )(\w+)", _hl, part)
        part = re.sub(r"(@\w+)", _hl, part)
        out.append((f"{{\\fs{round(48 * k)}\\fsp{1.5 * k:g}}}" if i else "") + part)
    fade = int(min(600, dur * 1000 / 4))
    return "{\\fad(" + str(fade) + "," + str(fade) + f")\\blur{1.2 * k:g}}}" + "\\N".join(out)


def credit_lines(t_start, last_end, texts, sec: float, final: bool):
    use = [(i, t) for i, t in enumerate(texts) if t and t.strip() not in ("", "-")]
    out = []
    for i, t in use:
        if i == 0 and t_start and t_start >= OPEN_AT + sec:
            out.append((OPEN_AT, OPEN_AT + sec, t))
    if final and last_end is not None:
        at = last_end + END_AFTER
        for i, t in use:
            if i:
                out.append((at, at + sec, t))
                at += sec
    return out


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def _common(xs):
    if not xs:
        return None
    med = _median(xs)
    best = max(xs, key=lambda x: (sum(abs(x - y) <= TOL for y in xs), -abs(x - med)))
    return _median([y for y in xs if abs(y - best) <= TOL])


def auto_layout(metas: list, video_w: int, video_h: int, gap: float):
    play_w, play_h = video_w, video_h
    k = play_h / BASE_H
    base = [m for m in metas if m.get("bands", 1) == 1] or metas
    base = sorted(base, key=lambda m: m.get("start", 0.0))
    tops = [m["top"] for m in base if TOP_MIN <= m["top"] <= TOP_MAX]
    if len(tops) > 200:
        tops = tops[:: -(-len(tops) // 200)]
    top = _common(tops)
    margin = round((1 - top) * play_h + gap * k) if top is not None else round(FALLBACK_MARGIN * k)
    return play_w, play_h, round(SIZE * k), margin, top


def top_ref(metas: list):
    bots = [m["bot"] for m in metas if m.get("side") == "top" and m.get("bands", 1) == 1 and "bot" in m]
    if len(bots) > 200:
        bots = bots[:: -(-len(bots) // 200)]
    return _common(bots)


def place(meta, play_w: int, play_h: int, margin: int, tref, gap: float, gap_top: float):
    k = play_h / BASE_H
    if not meta:
        return None
    if meta.get("side") == "top" and "cx" not in meta:
        return ("Top", 0, 0, round(tref * play_h + gap_top * k)) if tref is not None else None
    if "cx" not in meta or meta.get("conf", 0) < 0.9:
        return None
    allow = (SOLO_RISE + (max(1, meta.get("bands", 1)) - 1) * LINE_PITCH * meta.get("h1", 0.06)) * play_h
    if meta.get("side") == "top":
        style = "Top"
        own = meta["bot"] * play_h + gap_top * k
        base = tref * play_h + gap_top * k if tref is not None else own
    else:
        style = "Default"
        own = (1 - meta["top"]) * play_h + gap * k
        base = margin
    d = own - base
    mv = round(base if d <= TOL * play_h else base + min(d, allow))
    cx = meta["cx"]
    ml = mr = 0
    if abs(cx - 0.5) > CENTRE_TOL:
        side = round(play_h / 54)
        half = max(min(cx, 1 - cx) * play_w - side, 0.2 * play_w)
        ml = max(side, round(cx * play_w - half))
        mr = max(side, round((1 - cx) * play_w - half))
    return style, ml, mr, mv
