import asyncio
import os
import time

from pyrogram.errors import FloodWait
from pyrogram.types import InputMediaDocument, InputMediaPhoto

from Encoder.utils.helpers import safe_reply
from Encoder.utils.logs.tasklog import tlog
from Encoder.utils.ocr import config as ocfg, lens, lens_ass, ocr, ui
from Encoder.utils.ocr.subs import core_len, srt_time
from Encoder.utils.ocr.ui import dur, esc, hms, kv, sc
from Encoder.utils.tasks.cancel import is_cancelled
from Encoder.utils.tasks.ocr_job import _Cancelled, _LiveFile, _reply_doc

NUM_SHOTS = 30
_LOCK = asyncio.Lock()


def _extra(lines: int) -> list:
    st = lens.lens_state
    out = [kv("lines", lines), kv("lens requests", st["requests"])]
    if st["blocks"]:
        out.append(kv("blocks", st["blocks"]))
    left = st["wait_until"] - time.monotonic()
    if left > 0:
        out.append(kv("waiting", f"{dur(left)} - {esc(st['why'])}"))
    return out


def _stopped(kind, lines, took, resume, reason) -> str:
    items = [kv("lines", lines), kv("stopped at", hms(resume)), kv("time taken", dur(took))]
    note = (f"<code>{esc(str(reason)[:200])}</code>\n"
            + sc("the files above hold everything read so far. to continue, send ") + f"/{kind}" + sc(" again with the start time ")
            + f"<code>{hms(resume)}</code>")
    return ui.box("ʟᴇɴꜱ ꜱᴛᴏᴘᴘᴇᴅ ⚠️", items, note)


def _ass_text(items, metas, video_size, font, t_start, final):
    bottom = [m for m in metas if m.get("side", "bottom") == "bottom"]
    pw, ph, fsize, margin, _ = lens_ass.auto_layout(bottom, video_size[0], video_size[1], ocfg.ASS_GAP)
    tref = lens_ass.top_ref(metas)
    entries = [
        (p["start"], p["end"], [p["zh"]],
         lens_ass.place(p.get("meta"), pw, ph, margin, tref, ocfg.ASS_GAP, ocfg.ASS_GAP_TOP))
        for p in items
    ]
    last_end = max((p["end"] for p in items), default=None)
    credits = lens_ass.credit_lines(
        t_start, last_end, (ocfg.ASS_OPEN, ocfg.ASS_THANKS), ocfg.ASS_CREDIT_SEC, final,
    )
    return lens_ass.build_ass_geo(entries, pw, ph, fsize, margin, font, credits)


async def run_lens(kind, msg, status, task_id, t_start, t_end, video_path, dest_dir, base):
    if _LOCK.locked():
        await status.show("waiting for another lens job", force=True)
    while _LOCK.locked():
        if is_cancelled(task_id):
            raise _Cancelled
        await asyncio.sleep(2)
    async with _LOCK:
        lens.lens_reset()
        lens.lens_state["cancel"] = lambda: is_cancelled(task_id)
        token = lens.MODE.set(kind)
        try:
            await _scan_and_send(kind, msg, status, task_id, t_start, t_end, video_path, dest_dir, base)
        finally:
            lens.MODE.reset(token)
            lens.lens_state["cancel"] = None


async def _scan_and_send(kind, msg, status, task_id, t_start, t_end, video_path, dest_dir, base):
    t_begin = time.monotonic()
    video_size = await asyncio.to_thread(ocr.video_size, video_path)
    items, metas, unread = [], [], []
    live = None
    if video_size:
        live = _LiveFile(
            msg, os.path.join(dest_dir, f"{base}.arial.ass"),
            lambda its, fin: _ass_text(its, metas, video_size, ocfg.ASS_FONT, t_start, fin),
            "live ass",
        )
    gen = lens.scan(video_path, lambda: is_cancelled(task_id), t_start, t_end)
    frac, reason = 0.0, None
    try:
        while True:
            fut = asyncio.ensure_future(asyncio.to_thread(next, gen, None))
            while not (await asyncio.wait({fut}, timeout=3))[0]:
                await status.show("scanning", frac, _extra(len(items)))
            try:
                r = fut.result()
            except lens.LensCancelled:
                raise _Cancelled
            except (lens.LensBlocked, lens.LensError) as e:
                reason = e
                break
            if r is None:
                break
            s, e, text, frac, flag, meta = r
            if meta and meta["conf"] >= 0.9 and "glare" not in flag:
                metas.append({**meta, "start": s})
            if text is None and flag == "unread":
                unread.append((s, e))
            if text is not None:
                items.append({"start": s, "end": e, "zh": text, "flag": flag, "meta": meta})
                items.sort(key=lambda p: p["start"])
                if live:
                    await live.update(items)
            await status.show("scanning", frac, _extra(len(items)))
    finally:
        try:
            gen.close()
        except ValueError:
            pass
    if is_cancelled(task_id):
        raise _Cancelled
    os.remove(video_path)

    items = [p for p in lens.merge(items) if core_len(p["zh"]) >= ocfg.OCR_MIN_CHARS]
    partial = reason is not None
    resume = items[-1]["end"] if items else t_start
    if not items:
        if partial:
            return await status.finish(_stopped(kind, 0, time.monotonic() - t_begin, resume, reason))
        return await status.end(ui.nothing())
    tlog(task_id, "ocr", f"{kind}: {len(items)} subtitle lines read" + (" (partial)" if partial else ""))
    lens.tidy(items)

    if video_size:
        for font, tag in ((ocfg.ASS_FONT, "arial"), (ocfg.ASS_FONT_CJK, "cjk")):
            caption = f"<b>⧉ {sc('ass subtitles')}</b>\n{kv('font', esc(font))}\n{kv('lines', len(items))}"
            if tag == "arial" and live and await live.update(items, force=True, caption=caption, final=not partial):
                continue
            path = os.path.join(dest_dir, f"{base}.{tag}.ass")
            with open(path, "w", encoding="utf-8") as f:
                f.write(_ass_text(items, metas, video_size, font, t_start, not partial))
            await _reply_doc(msg, path, caption)

    took = time.monotonic() - t_begin
    if partial:
        await status.finish(_stopped(kind, len(items), took, resume, reason))
    else:
        await status.finish(ui.done(len(items), took, ".ass"))
    await _unread_report(msg, unread)
    if kind == "build":
        await _number_report(msg, items, dest_dir)


async def _unread_report(msg, unread):
    if not unread:
        return
    spans = []
    for s, e in sorted(unread):
        if spans and s - spans[-1][1] <= 1.0:
            spans[-1][1] = max(spans[-1][1], e)
        else:
            spans.append([s, e])
    lines = "\n".join(f"{srt_time(a)[:8]} - {srt_time(b)[:8]}" for a, b in spans[:25])
    await safe_reply(msg, f"<b>⧉ {sc('unread lines')} ({len(spans)})</b>\n{lines}")


async def _send_part(msg, part, photo):
    for _ in range(2):
        try:
            if len(part) == 1:
                n, path = part[0]
                await (msg.reply_photo if photo else msg.reply_document)(path, caption=f"#{n}", quote=True)
            else:
                cls = InputMediaPhoto if photo else InputMediaDocument
                await msg.reply_media_group([cls(p, caption=f"#{n}") for n, p in part], quote=True)
            return True
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            print(f"[OCR] number images failed: {e!r}")
            return False
    return False


async def _number_report(msg, items, dest_dir):
    nums = [p for p in items if lens.DIGIT_RE.search(p["zh"])]
    if not nums:
        return
    chunk = f"<b>⧉ {sc('number lines')} ({len(nums)})</b>"
    for i, p in enumerate(nums, 1):
        row = f"#{i} • {srt_time(p['start'])} → {srt_time(p['end'])} • {esc(p['zh'])}"
        if len(chunk) + len(row) + 1 > 3800:
            await safe_reply(msg, chunk)
            chunk = row
        else:
            chunk += "\n" + row
    await safe_reply(msg, chunk)
    shots = []
    for i, p in enumerate(nums, 1):
        img = (p.get("meta") or {}).get("img")
        if img and len(shots) < NUM_SHOTS:
            path = os.path.join(dest_dir, f"num_{i}.png")
            with open(path, "wb") as f:
                f.write(img)
            shots.append((i, path))
    for k in range(0, len(shots), 10):
        part = shots[k:k + 10]
        if not await _send_part(msg, part, True):
            await _send_part(msg, part, False)
