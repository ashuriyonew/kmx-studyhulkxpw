"""
StudyHulkXPW Extractor Bot
- Telegram bot (Pyrogram) that extracts video (HLS) + PDF URLs from studyhulkxpw.ai.studio
- Auth: cookies (accessToken, refreshToken, sh_device_id, sh_key_verify, GAESA, cf_clearance)
- Output format: `TITLE || URL` (safe delimiter, URLs me ':' hota hai isliye '||' use kiya)
- PDF: proxy chain — `/batches-2/api/pdf-proxy?url=<encoded_proxyUrl>&name=<filename>`
- Features: /fullbatch (Subject-wise, Topic-wise, TODAY)
- Deployable on Render Web Service (uses PORT for health check)
"""

import asyncio
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from urllib.parse import unquote, urlparse, parse_qs, quote

# Pyrogram needs a current loop during import
_boot_loop = asyncio.new_event_loop()
asyncio.set_event_loop(_boot_loop)

from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
import aiohttp
import math

# ==========================================
# CONFIGURATION
# ==========================================
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

if not API_ID or not API_HASH or not BOT_TOKEN:
    raise RuntimeError("Missing API_ID, API_HASH or BOT_TOKEN env vars.")

BASE_URL = "https://studyhulkxpw.ai.studio"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

app = Client("studyhulkxpw_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

user_cache = {}
user_state = {}

# ==========================================
# SAFE DELIMITER
# URL me ':' hota hai, isliye '||' use karo (URL me kabhi nahi aata)
# ==========================================
LINE_DELIM = " || "


# ==========================================
# HELPERS
# ==========================================
async def safe_delete(message):
    try:
        await message.delete()
    except Exception:
        pass


async def safe_edit_or_send(message, text, reply_markup=None):
    try:
        return await message.edit_text(text, reply_markup=reply_markup)
    except Exception:
        try:
            return await message.reply_text(text, reply_markup=reply_markup)
        except Exception:
            return None


def get_headers(referer=None):
    return {
        "accept": "*/*",
        "accept-language": "en-US,en;q=0.9",
        "cache-control": "no-cache",
        "pragma": "no-cache",
        "priority": "u=1, i",
        "referer": referer or f"{BASE_URL}/study?tab=batches-2",
        "sec-ch-ua": '"Chromium";v="158", "Not.A/Brand";v="24", "Google Chrome";v="158"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": USER_AGENT,
    }


def get_cookies(cookie_str):
    out = {}
    if not cookie_str:
        return out
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def clean_topic(t):
    """Remove problematic chars from title (delimiter, newlines, etc.)"""
    s = str(t or "Unknown")
    s = s.replace("||", "").replace("\n", " ").replace("\r", " ").replace("  ", " ")
    return s.strip()


def safe_filename(name):
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name)).strip(" ._") or "output"


def _dedupe_lines(lines):
    """Dedupe by URL. Handles both 'title || url' and 'title:url' formats."""
    out = []
    seen = set()
    for line in lines:
        if not isinstance(line, str):
            continue
        m = re.search(r"https?://\S+", line)
        if not m:
            out.append(line)
            continue
        url = m.group(0).rstrip("\n\r).,>")
        if url in seen:
            continue
        seen.add(url)
        out.append(line)
    return out


def build_pdf_proxy_url(proxy_url, name=""):
    """
    proxyUrl looks like: /batches-3/api/proxy/pdf?url=https%3A%2F%2F...&name=...
    We wrap it in the outer pdf-proxy:
      /batches-2/api/pdf-proxy?url=<encoded_proxyUrl>&name=<filename>
    Returns absolute URL on BASE_URL.
    """
    if not proxy_url:
        return None
    # Extract filename from name= param if available
    fname = name or ""
    try:
        qs = parse_qs(urlparse(proxy_url).query)
        if not fname:
            fname = qs.get("name", [""])[0]
    except Exception:
        pass
    # Build absolute inner proxy URL
    inner = proxy_url if proxy_url.startswith("http") else (BASE_URL + proxy_url)
    # Encode inner as query param for outer pdf-proxy
    encoded_inner = quote(inner, safe="")
    out = f"{BASE_URL}/batches-2/api/pdf-proxy?url={encoded_inner}"
    if fname:
        out += f"&name={quote(fname, safe='')}"
    return out


def make_absolute(url):
    if not url:
        return None
    if url.startswith("http"):
        return url
    return BASE_URL + url


def format_line(title, url):
    """Safe format: `title || url` — URL me ':' hota hai isliye '||' use kiya."""
    t = clean_topic(title)
    return f"{t}{LINE_DELIM}{url}"


# ==========================================
# PROGRESS UI
# ==========================================
def progress_text(title, done, total, urls, started_at, extra=""):
    elapsed = max(0.1, time.monotonic() - started_at)
    pct = int(done * 100 / total) if total else 0
    width = 18
    filled = int(width * pct / 100)
    bar = "█" * filled + "░" * (width - filled)
    speed = done / elapsed
    return (
        f"🚀 **{title}**\n\n"
        f"`{bar}` **{pct}%**\n\n"
        f"🔗 URLs: **{urls}**\n"
        f"✅ Completed: **{done}/{total}**\n"
        f"⚡ Speed: **{speed:.1f}/s**\n"
        f"⏱ Time: **{int(elapsed)}s**"
        + (f"\n{extra}" if extra else "")
    )


# ==========================================
# PAGINATION KEYBOARDS
# ==========================================
def get_paginated_keyboard(data_list, page, prefix, text_key, icon=""):
    limit = 20
    total_pages = max(1, math.ceil(len(data_list) / limit))
    page = max(0, min(page, total_pages - 1))
    start = page * limit
    end = start + limit
    buttons = []
    for i in range(start, min(end, len(data_list))):
        item = data_list[i]
        txt = f"{icon} {item.get(text_key, 'Unknown')}"
        if len(txt) > 55:
            txt = txt[:52] + "..."
        buttons.append([InlineKeyboardButton(txt, callback_data=f"{prefix}_{i}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"page_{prefix}_{page-1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"page_{prefix}_{page+1}"))
    if nav:
        buttons.append(nav)
    return InlineKeyboardMarkup(buttons)


def get_multi_select_keyboard(data_list, selected, page, prefix, text_key, icon="", limit=18):
    total_pages = max(1, math.ceil(len(data_list) / limit))
    page = max(0, min(page, total_pages - 1))
    start, end = page * limit, min((page + 1) * limit, len(data_list))
    buttons = []
    for i in range(start, end):
        item = data_list[i]
        name = str(item.get(text_key, "Unknown"))
        if len(name) > 48:
            name = name[:45] + "..."
        mark = "☑️" if i in selected else "☐"
        buttons.append([InlineKeyboardButton(f"{mark} {icon} {name}", callback_data=f"{prefix}_toggle_{i}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Back", callback_data=f"page_{prefix}_{page-1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"page_{prefix}_{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([
        InlineKeyboardButton("☑️ Select All", callback_data=f"{prefix}_all"),
        InlineKeyboardButton("🔄 Clear", callback_data=f"{prefix}_clear"),
    ])
    buttons.append([InlineKeyboardButton("🚀 Extract Selected", callback_data=f"{prefix}_continue")])
    return InlineKeyboardMarkup(buttons)


# ==========================================
# API CALLS
# ==========================================
async def api_batches(session, cookie_str, page=1, limit=24, q=None):
    params = {"page": page, "limit": limit}
    if q:
        params["q"] = q
    try:
        async with session.get(
            f"{BASE_URL}/batches-2/api/batches",
            params=params,
            headers=get_headers(),
            cookies=get_cookies(cookie_str),
            timeout=aiohttp.ClientTimeout(total=25),
        ) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            data = await resp.json()
            return data, None
    except Exception as e:
        return None, f"Err: {str(e)[:60]}"


async def api_search_batches(session, cookie_str, name):
    all_batches = []
    seen = set()
    page = 1
    while page <= 100:
        data, err = await api_batches(session, cookie_str, page=page, limit=24, q=name)
        if err or not data:
            break
        batches = data.get("batches") or []
        if not batches:
            break
        for b in batches:
            bid = b.get("id")
            if bid and bid not in seen:
                seen.add(bid)
                all_batches.append(b)
        total_pages = data.get("totalPages", 1)
        if page >= total_pages:
            break
        page += 1
    return all_batches, None


async def api_batch_detail(session, cookie_str, batch_id):
    try:
        async with session.get(
            f"{BASE_URL}/batches-2/api/batch/{batch_id}",
            headers=get_headers(f"{BASE_URL}/study?tab=batches-2&batch={batch_id}"),
            cookies=get_cookies(cookie_str),
            timeout=aiohttp.ClientTimeout(total=25),
        ) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            data = await resp.json()
            return data.get("batch", {}), None
    except Exception as e:
        return None, f"Err: {str(e)[:60]}"


async def api_topics(session, cookie_str, batch_id, subject_id):
    try:
        async with session.get(
            f"{BASE_URL}/batches-2/api/batch/{batch_id}/topics",
            params={"subjectId": subject_id},
            headers=get_headers(f"{BASE_URL}/study?tab=batches-2&batch={batch_id}"),
            cookies=get_cookies(cookie_str),
            timeout=aiohttp.ClientTimeout(total=25),
        ) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            data = await resp.json()
            return data.get("folders", []), None
    except Exception as e:
        return None, f"Err: {str(e)[:60]}"


async def api_topic_content(session, cookie_str, batch_id, subject_id, topic_id,
                            subject_name="", topic_name=""):
    params = {
        "subjectId": subject_id,
        "topicId": topic_id,
        "subjectName": subject_name,
        "topicName": topic_name,
    }
    try:
        async with session.get(
            f"{BASE_URL}/batches-2/api/batch/{batch_id}/topic-content",
            params=params,
            headers=get_headers(f"{BASE_URL}/study?tab=batches-2&batch={batch_id}"),
            cookies=get_cookies(cookie_str),
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            data = await resp.json()
            return {
                "lectures": data.get("lectures", []) or [],
                "pdfs": data.get("pdfs", []) or [],
            }, None
    except Exception as e:
        return None, f"Err: {str(e)[:60]}"


async def api_lecture_detail(session, cookie_str, lecture_id, batch_id, subject_id):
    try:
        async with session.get(
            f"{BASE_URL}/batches-2/api/lecture/{lecture_id}",
            params={"batchId": batch_id, "subjectId": subject_id},
            headers=get_headers(f"{BASE_URL}/study?tab=batches-2&batch={batch_id}"),
            cookies=get_cookies(cookie_str),
            timeout=aiohttp.ClientTimeout(total=25),
        ) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            data = await resp.json()
            lect = data.get("lecture", {}) or {}
            return lect, None
    except Exception as e:
        return None, f"Err: {str(e)[:60]}"


async def api_live(session, cookie_str, batch_id):
    try:
        async with session.get(
            f"{BASE_URL}/batches-2/api/batch/{batch_id}/live",
            headers=get_headers(f"{BASE_URL}/study?tab=batches-2&batch={batch_id}"),
            cookies=get_cookies(cookie_str),
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            data = await resp.json()
            return {
                "liveClasses": data.get("liveClasses", []) or [],
                "todaysNotes": data.get("todaysNotes", []) or [],
            }, None
    except Exception as e:
        return None, f"Err: {str(e)[:60]}"


# ==========================================
# EXTRACTION
# ==========================================
async def _maybe_update_progress(progress, progress_msg, progress_name, started_at):
    if not progress_msg:
        return
    if progress["done"] % 5 != 0 and progress["done"] != 1:
        return
    try:
        total = max(progress.get("total", 0), progress["done"])
        await progress_msg.edit_text(
            progress_text(progress_name, progress["done"], total, progress["urls"], started_at)
        )
    except Exception:
        pass


async def extract_topic(session, cookie_str, batch_id, subject_id,
                        topic, subject_name,
                        progress, progress_name, started_at, progress_msg):
    out = []
    topic_id = topic.get("id")
    topic_name = topic.get("name", "")
    if not topic_id:
        return out

    content, err = await api_topic_content(
        session, cookie_str, batch_id, subject_id, topic_id,
        subject_name=subject_name, topic_name=topic_name,
    )
    if err or not content:
        out.append(f"❌ [{err}]")
        return out

    # 1. Videos (lectures)
    for v in sorted(content["lectures"], key=lambda x: str(x.get("date") or "")):
        vid = v.get("id") or v.get("videoId")
        title = clean_topic(v.get("title") or "Unknown")
        if not vid:
            continue
        lect, lerr = await api_lecture_detail(session, cookie_str, vid, batch_id, subject_id)
        if lect:
            stream = lect.get("streamUrl", "")
            if stream:
                url = make_absolute(stream)
                out.append(format_line(title, url))
                progress["urls"] += 1
            else:
                out.append(f"{title} — ❌ [Empty streamUrl]")
            # attachments (PDFs) from lecture detail
            for att in (lect.get("attachments") or []):
                att_title = clean_topic(att.get("title") or "PDF")
                pdf_url = build_pdf_proxy_url(
                    att.get("proxyUrl") or att.get("downloadUrl"),
                    name=att.get("fileName") or att_title,
                )
                if pdf_url:
                    out.append(format_line(att_title, pdf_url))
                    progress["urls"] += 1
        else:
            out.append(f"{title} — ❌ [{lerr}]")
        progress["done"] += 1
        await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    # 2. PDFs
    for p in sorted(content["pdfs"], key=lambda x: str(x.get("date") or "")):
        title = clean_topic(p.get("title") or "PDF")
        pdf_url = build_pdf_proxy_url(
            p.get("proxyUrl") or p.get("downloadUrl"),
            name=p.get("fileName") or title,
        )
        if pdf_url:
            out.append(format_line(title, pdf_url))
            progress["urls"] += 1
        else:
            out.append(f"{title} — ❌ [No proxy URL]")
        progress["done"] += 1
        await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    return _dedupe_lines(out)


async def extract_today(session, cookie_str, batch_id,
                        progress, progress_name, started_at, progress_msg):
    out = []
    data, err = await api_live(session, cookie_str, batch_id)
    if err or not data:
        out.append(f"❌ [live API error: {err}]")
        return out

    live_classes = data.get("liveClasses", [])
    todays_notes = data.get("todaysNotes", [])

    for lc in live_classes:
        vid = lc.get("id") or lc.get("videoId")
        title = clean_topic(lc.get("title") or "Live Class")
        subj_id = lc.get("subjectId", "")
        subj_name = clean_topic(lc.get("subjectName") or "Subject")
        if not vid:
            continue
        lect, lerr = await api_lecture_detail(session, cookie_str, vid, batch_id, subj_id)
        if lect:
            stream = lect.get("streamUrl", "")
            if stream:
                url = make_absolute(stream)
                out.append(format_line(f"[{subj_name}] {title}", url))
                progress["urls"] += 1
            else:
                out.append(f"[{subj_name}] {title} — ❌ [Empty streamUrl]")
            for att in (lect.get("attachments") or []):
                att_title = clean_topic(att.get("title") or "PDF")
                pdf_url = build_pdf_proxy_url(
                    att.get("proxyUrl") or att.get("downloadUrl"),
                    name=att.get("fileName") or att_title,
                )
                if pdf_url:
                    out.append(format_line(f"[{subj_name}] {att_title}", pdf_url))
                    progress["urls"] += 1
        else:
            out.append(f"[{subj_name}] {title} — ❌ [{lerr}]")
        progress["done"] += 1
        await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    for note in todays_notes:
        if not isinstance(note, dict):
            continue
        title = clean_topic(note.get("title") or "Note")
        pdf_url = build_pdf_proxy_url(
            note.get("proxyUrl") or note.get("downloadUrl"),
            name=note.get("fileName") or title,
        )
        if pdf_url:
            out.append(format_line(title, pdf_url))
            progress["urls"] += 1
        progress["done"] += 1
        await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    return _dedupe_lines(out)


# ==========================================
# STATE: TEXT HANDLERS
# ==========================================
@app.on_message(filters.command("start") & filters.private)
async def start_cmd(client, message):
    await safe_delete(message)
    await message.reply_text(
        f"👋 **Welcome {message.from_user.mention}!**\n\n"
        "Main **studyhulkxpw.ai.studio** ka extractor bot hoon.\n\n"
        "🚀 **Commands:**\n"
        "👉 `/fullbatch` — Batch ka poora content (videos + PDFs + TODAY)\n"
        "👉 `/cancel` — Chal raha kaam rok do\n\n"
        "**Output format:** `TITLE || URL`\n"
        "(URL me `:` hota hai isliye `||` delimiter use kiya — koi confusion nahi)\n\n"
        "**PDF links:** `/batches-2/api/pdf-proxy?url=...` (proxy chain, direct download)\n\n"
        "👨‍💻 **Developer:** (tumhara naam)"
    )


@app.on_message(filters.command("cancel") & filters.private)
async def cancel_cmd(client, message):
    chat_id = message.chat.id
    await safe_delete(message)
    if chat_id in user_state:
        del user_state[chat_id]
        await message.reply_text("🚫 Process terminated. `/fullbatch` se naya session start karo.")
    else:
        await message.reply_text("Koi active process nahi hai.")


@app.on_message(filters.command("fullbatch") & filters.private)
async def fullbatch_cmd(client, message):
    chat_id = message.chat.id
    await safe_delete(message)
    user_cache[chat_id] = {"mode": "fullbatch"}
    user_state[chat_id] = "WAIT_COOKIE"
    await message.reply_text(
        "🔑 **Step 1/2 — Cookies do**\n\n"
        "Browser me `studyhulkxpw.ai.studio` kholo → F12 → **Network** → "
        "koi bhi API request pe click karo → **Request Headers** me se `Cookie:` "
        "ki poori value copy karke yahan bhejo.\n\n"
        "Format (example):\n"
        "`GAESA=...; sh_device_id=...; sh_key_verify=...; accessToken=...; refreshToken=...; cf_clearance=...`\n\n"
        "⚠️ **accessToken** + **cf_clearance** zaroori hain."
    )


@app.on_message(filters.text & filters.private & ~filters.command(["start", "fullbatch", "cancel"]))
async def handle_steps(client, message):
    chat_id = message.chat.id
    if chat_id not in user_state:
        return
    state = user_state[chat_id]
    text = (message.text or "").strip()

    if state == "WAIT_COOKIE":
        if "accessToken=" not in text:
            await message.reply_text("❌ `accessToken=` missing. Poori cookie string bhejo.")
            return
        user_cache[chat_id]["cookie"] = text
        user_state[chat_id] = "WAIT_BATCH_NAME"
        await safe_delete(message)
        await client.send_message(chat_id, "✅ Cookies saved.\n\n**Step 2/2 — Batch ka naam bhejo** (jaise `Yakeen`, `Lakshya`):")
        return

    if state == "WAIT_BATCH_NAME":
        cookie_str = user_cache[chat_id]["cookie"]
        await safe_delete(message)
        wait = await client.send_message(chat_id, f"🔍 `{text}` search kar raha hoon...")
        async with aiohttp.ClientSession() as session:
            batches, err = await api_search_batches(session, cookie_str, text)
        if err or not batches:
            await wait.edit_text("❌ Koi batch nahi mila. Doosra naam try karo ya `/cancel`.")
            return
        user_cache[chat_id]["fb_batches"] = batches
        user_state[chat_id] = "SELECT_BATCH"
        markup = get_paginated_keyboard(batches, 0, "fb_b", "name", "🔖")
        await wait.edit_text(f"✅ **{len(batches)}** batches mile. Select karo:", reply_markup=markup)
        return


# ==========================================
# CALLBACKS: PAGINATION
# ==========================================
@app.on_callback_query(filters.regex(r"^page_(fb_b|fb_s|fb_c)_(\d+)$"))
async def handle_pagination(client, cb):
    prefix = cb.matches[0].group(1)
    page = int(cb.matches[0].group(2))
    chat_id = cb.message.chat.id
    cache = user_cache.get(chat_id, {})

    if prefix == "fb_b":
        data = cache.get("fb_batches", [])
        markup = get_paginated_keyboard(data, page, "fb_b", "name", "🔖")
        text = f"✅ **{len(data)}** batches. Select karo:"
    elif prefix == "fb_s":
        data = cache.get("fb_subjects", [])
        sel = cache.setdefault("fb_selected_subjects", set())
        markup = get_multi_select_keyboard(data, sel, page, "fb_s", "name", "📘", limit=18)
        text = f"📚 **Select Subjects**\nSelected: **{len(sel)}/{len(data)}**"
    elif prefix == "fb_c":
        data = cache.get("fb_topics", [])
        sel = cache.setdefault("fb_selected_topics", set())
        markup = get_multi_select_keyboard(data, sel, page, "fb_c", "name", "📁", limit=18)
        text = f"📖 **Select Topics**\nSelected: **{len(sel)}/{len(data)}**"
    else:
        return await cb.answer()

    await cb.answer()
    await cb.message.edit_text(text, reply_markup=markup)


# ==========================================
# CALLBACKS: BATCH SELECT
# ==========================================
@app.on_callback_query(filters.regex(r"^fb_b_(\d+)$"))
async def handle_batch_select(client, cb):
    idx = int(cb.matches[0].group(1))
    chat_id = cb.message.chat.id
    cache = user_cache.get(chat_id, {})
    batches = cache.get("fb_batches", [])
    if idx < 0 or idx >= len(batches):
        return await cb.answer("Batch not found", show_alert=True)

    b = batches[idx]
    cache["batch_id"] = b.get("id")
    cache["batch_name"] = b.get("name", "Batch")
    await cb.answer()

    buttons = [
        [InlineKeyboardButton("📚 Subject Wise", callback_data="fb_mode_subject")],
        [InlineKeyboardButton("📖 Topic Wise", callback_data="fb_mode_chapter")],
        [InlineKeyboardButton("📅 Today", callback_data="fb_mode_today")],
    ]
    await cb.message.edit_text(
        f"📦 **Batch:** {cache['batch_name']}\n\nExtraction mode select karo:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


# ==========================================
# CALLBACKS: MODE SELECT
# ==========================================
@app.on_callback_query(filters.regex(r"^fb_mode_(subject|chapter|today)$"))
async def handle_mode(client, cb):
    chat_id = cb.message.chat.id
    mode = cb.matches[0].group(1)
    cache = user_cache.get(chat_id, {})
    cache["fb_mode"] = mode
    await cb.answer()

    if mode == "today":
        await cb.message.edit_text("📅 **Today** ka data load kar raha hoon... (thoda time lag sakta hai)")
        await run_today_extraction(client, cb.message, chat_id)
        return

    cookie_str = cache["cookie"]
    batch_id = cache["batch_id"]
    await cb.message.edit_text("📚 Batch detail load kar raha hoon...")

    async with aiohttp.ClientSession() as session:
        batch, err = await api_batch_detail(session, cookie_str, batch_id)
    if err or not batch:
        await cb.message.edit_text(f"❌ Batch detail error: {err}")
        return

    subjects = batch.get("subjects", []) or []
    cache["fb_subjects"] = subjects
    if not subjects:
        await cb.message.edit_text("❌ Is batch me koi subject nahi mila.")
        return

    if mode == "chapter":
        buttons = []
        for i, s in enumerate(subjects):
            name = clean_topic(s.get("name") or "Unknown")
            if len(name) > 50:
                name = name[:47] + "..."
            buttons.append([InlineKeyboardButton(f"📘 {name}", callback_data=f"fb_chsubj_{i}")])
        await cb.message.edit_text(
            "📖 **Topic Wise** — pehle subject select karo:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    cache["fb_selected_subjects"] = set()
    markup = get_multi_select_keyboard(subjects, set(), 0, "fb_s", "name", "📘", limit=18)
    await cb.message.edit_text(
        f"📚 **Select Subjects**\nSelected: **0/{len(subjects)}**",
        reply_markup=markup,
    )


# ==========================================
# SUBJECT MULTI-SELECT
# ==========================================
@app.on_callback_query(filters.regex(r"^fb_s_toggle_(\d+)$"))
async def fb_s_toggle(client, cb):
    i = int(cb.matches[0].group(1))
    chat_id = cb.message.chat.id
    sel = user_cache[chat_id].setdefault("fb_selected_subjects", set())
    if i in sel:
        sel.remove(i)
    else:
        sel.add(i)
    data = user_cache[chat_id]["fb_subjects"]
    page = i // 18
    markup = get_multi_select_keyboard(data, sel, page, "fb_s", "name", "📘", limit=18)
    await cb.answer("Selected" if i in sel else "Removed")
    await cb.message.edit_text(
        f"📚 **Select Subjects**\nSelected: **{len(sel)}/{len(data)}**",
        reply_markup=markup,
    )


@app.on_callback_query(filters.regex(r"^fb_s_all$"))
async def fb_s_all(client, cb):
    chat_id = cb.message.chat.id
    data = user_cache[chat_id]["fb_subjects"]
    sel = set(range(len(data)))
    user_cache[chat_id]["fb_selected_subjects"] = sel
    await cb.answer("All selected")
    await cb.message.edit_text(
        f"📚 **Select Subjects**\nSelected: **{len(sel)}/{len(data)}**",
        reply_markup=get_multi_select_keyboard(data, sel, 0, "fb_s", "name", "📘", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_s_clear$"))
async def fb_s_clear(client, cb):
    chat_id = cb.message.chat.id
    data = user_cache[chat_id]["fb_subjects"]
    user_cache[chat_id]["fb_selected_subjects"] = set()
    await cb.answer("Cleared")
    await cb.message.edit_text(
        f"📚 **Select Subjects**\nSelected: **0/{len(data)}**",
        reply_markup=get_multi_select_keyboard(data, set(), 0, "fb_s", "name", "📘", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_s_continue$"))
async def fb_s_continue(client, cb):
    chat_id = cb.message.chat.id
    sel = user_cache[chat_id].get("fb_selected_subjects", set())
    if not sel:
        return await cb.answer("Kam se kam ek subject select karo", show_alert=True)
    await cb.answer("Extraction shuru...")
    await run_subject_extraction(client, cb.message, chat_id)


# ==========================================
# TOPIC WISE FLOW
# ==========================================
@app.on_callback_query(filters.regex(r"^fb_chsubj_(\d+)$"))
async def fb_chsubj_select(client, cb):
    i = int(cb.matches[0].group(1))
    chat_id = cb.message.chat.id
    cache = user_cache[chat_id]
    subjects = cache.get("fb_subjects", [])
    if i < 0 or i >= len(subjects):
        return await cb.answer("Not found", show_alert=True)
    s = subjects[i]
    cache["fb_subj_id"] = s.get("subjectId") or s.get("id", "")
    cache["fb_subj_name"] = clean_topic(s.get("name") or "Subject")
    await cb.answer()
    await cb.message.edit_text(f"📖 **{cache['fb_subj_name']}**\n\nTopics load kar raha hoon...")

    async with aiohttp.ClientSession() as session:
        topics, err = await api_topics(session, cache["cookie"], cache["batch_id"], cache["fb_subj_id"])
    if err or not topics:
        await cb.message.edit_text("❌ Is subject me koi topic nahi mila.")
        return
    cache["fb_topics"] = topics
    cache["fb_selected_topics"] = set()
    markup = get_multi_select_keyboard(topics, set(), 0, "fb_c", "name", "📁", limit=18)
    await cb.message.edit_text(
        f"📖 **{cache['fb_subj_name']} — Topics**\nSelected: **0/{len(topics)}**",
        reply_markup=markup,
    )


@app.on_callback_query(filters.regex(r"^fb_c_toggle_(\d+)$"))
async def fb_c_toggle(client, cb):
    i = int(cb.matches[0].group(1))
    chat_id = cb.message.chat.id
    sel = user_cache[chat_id].setdefault("fb_selected_topics", set())
    if i in sel:
        sel.remove(i)
    else:
        sel.add(i)
    data = user_cache[chat_id]["fb_topics"]
    page = i // 18
    markup = get_multi_select_keyboard(data, sel, page, "fb_c", "name", "📁", limit=18)
    await cb.answer("Selected" if i in sel else "Removed")
    await cb.message.edit_text(
        f"📖 **Select Topics**\nSelected: **{len(sel)}/{len(data)}**",
        reply_markup=markup,
    )


@app.on_callback_query(filters.regex(r"^fb_c_all$"))
async def fb_c_all(client, cb):
    chat_id = cb.message.chat.id
    data = user_cache[chat_id]["fb_topics"]
    sel = set(range(len(data)))
    user_cache[chat_id]["fb_selected_topics"] = sel
    await cb.answer("All selected")
    await cb.message.edit_text(
        f"📖 **Select Topics**\nSelected: **{len(sel)}/{len(data)}**",
        reply_markup=get_multi_select_keyboard(data, sel, 0, "fb_c", "name", "📁", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_c_clear$"))
async def fb_c_clear(client, cb):
    chat_id = cb.message.chat.id
    data = user_cache[chat_id]["fb_topics"]
    user_cache[chat_id]["fb_selected_topics"] = set()
    await cb.answer("Cleared")
    await cb.message.edit_text(
        f"📖 **Select Topics**\nSelected: **0/{len(data)}**",
        reply_markup=get_multi_select_keyboard(data, set(), 0, "fb_c", "name", "📁", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_c_continue$"))
async def fb_c_continue(client, cb):
    chat_id = cb.message.chat.id
    sel = user_cache[chat_id].get("fb_selected_topics", set())
    if not sel:
        return await cb.answer("Kam se kam ek topic select karo", show_alert=True)
    await cb.answer("Extraction shuru...")
    await run_topic_extraction(client, cb.message, chat_id)


# ==========================================
# EXTRACTION RUNNERS
# ==========================================
async def run_subject_extraction(client, message, chat_id):
    cache = user_cache[chat_id]
    cookie_str = cache["cookie"]
    batch_id = cache["batch_id"]
    batch_name = cache["batch_name"]
    subjects = cache["fb_subjects"]
    indices = sorted(cache.get("fb_selected_subjects", set()))
    selected = [subjects[i] for i in indices]

    started_at = time.monotonic()
    progress = {"done": 0, "urls": 0, "total": 0, "message": message}

    await message.edit_text("🚀 **Subjects prepare kar raha hoon...**")

    sent_files = 0
    try:
        async with aiohttp.ClientSession() as session:
            for subj in selected:
                subj_name = clean_topic(subj.get("name") or "Subject")
                subj_id = subj.get("subjectId") or subj.get("id", "")

                await message.edit_text(progress_text(
                    f"📚 {subj_name} — topics load",
                    progress["done"], max(progress["total"], progress["done"]),
                    progress["urls"], started_at,
                ))

                topics, err = await api_topics(session, cookie_str, batch_id, subj_id)
                if err or not topics:
                    continue

                subj_lines = []
                for t in topics:
                    if not (t.get("notesCount") or t.get("videosCount")):
                        continue
                    t_lines = await extract_topic(
                        session, cookie_str, batch_id, subj_id, t, subj_name,
                        progress, f"📚 {subj_name} → {t.get('name','')}", started_at, message,
                    )
                    if t_lines:
                        subj_lines.append(f"\n===== {t.get('name','')} =====")
                        subj_lines.extend(t_lines)

                subj_lines = _dedupe_lines(subj_lines)
                if not subj_lines:
                    continue

                file_bytes = ("\ufeff" + "\n".join(subj_lines).strip()).encode("utf-8")
                f = BytesIO(file_bytes)
                f.name = f"{safe_filename(batch_name)}_{safe_filename(subj_name)}.txt"
                await client.send_document(
                    chat_id, f,
                    caption=(
                        f"📚 **Subject:** {subj_name}\n"
                        f"🔗 **URLs:** {len([x for x in subj_lines if 'http' in x])}\n"
                        f"📦 **Batch:** {batch_name}"
                    ),
                )
                sent_files += 1

        if not sent_files:
            await message.edit_text("❌ Koi content nahi mila.")
            return
        await safe_delete(message)
    except Exception as e:
        try:
            await message.edit_text(f"❌ Error: {str(e)[:300]}")
        except Exception:
            pass


async def run_topic_extraction(client, message, chat_id):
    cache = user_cache[chat_id]
    cookie_str = cache["cookie"]
    batch_id = cache["batch_id"]
    batch_name = cache["batch_name"]
    subj_id = cache["fb_subj_id"]
    subj_name = cache["fb_subj_name"]
    topics = cache["fb_topics"]
    indices = sorted(cache.get("fb_selected_topics", set()))
    selected = [topics[i] for i in indices]

    started_at = time.monotonic()
    progress = {"done": 0, "urls": 0, "total": 0, "message": message}

    await message.edit_text("🚀 **Topics prepare kar raha hoon...**")

    all_lines = []
    try:
        async with aiohttp.ClientSession() as session:
            for t in selected:
                t_lines = await extract_topic(
                    session, cookie_str, batch_id, subj_id, t, subj_name,
                    progress, f"📖 {t.get('name','')}", started_at, message,
                )
                if t_lines:
                    all_lines.append(f"\n===== {t.get('name','')} =====")
                    all_lines.extend(t_lines)

        all_lines = _dedupe_lines(all_lines)
        if not all_lines:
            await message.edit_text("❌ Koi content nahi mila.")
            return

        file_bytes = ("\ufeff" + "\n".join(all_lines).strip()).encode("utf-8")
        f = BytesIO(file_bytes)
        f.name = f"{safe_filename(batch_name)}_{safe_filename(subj_name)}_topics.txt"
        await client.send_document(
            chat_id, f,
            caption=(
                f"📖 **Subject:** {subj_name}\n"
                f"📝 **Topics:** {len(selected)}\n"
                f"🔗 **URLs:** {len([x for x in all_lines if 'http' in x])}\n"
                f"📦 **Batch:** {batch_name}"
            ),
        )
        await safe_delete(message)
    except Exception as e:
        try:
            await message.edit_text(f"❌ Error: {str(e)[:300]}")
        except Exception:
            pass


async def run_today_extraction(client, message, chat_id):
    cache = user_cache[chat_id]
    cookie_str = cache["cookie"]
    batch_id = cache["batch_id"]
    batch_name = cache["batch_name"]

    started_at = time.monotonic()
    progress = {"done": 0, "urls": 0, "total": 0, "message": message}

    await message.edit_text("📅 **Today data load kar raha hoon...** (thoda time lag sakta hai)")

    try:
        async with aiohttp.ClientSession() as session:
            lines = await extract_today(
                session, cookie_str, batch_id,
                progress, "📅 Today", started_at, message,
            )

        lines = _dedupe_lines(lines)
        if not lines:
            await message.edit_text("❌ Aaj ka koi content nahi mila (live classes ya notes).")
            return

        file_bytes = ("\ufeff" + "\n".join(lines).strip()).encode("utf-8")
        f = BytesIO(file_bytes)
        f.name = f"{safe_filename(batch_name)}_today.txt"
        await client.send_document(
            chat_id, f,
            caption=(
                f"📅 **Today's Content**\n"
                f"🔗 **URLs:** {len([x for x in lines if 'http' in x])}\n"
                f"📦 **Batch:** {batch_name}"
            ),
        )
        await safe_delete(message)
    except Exception as e:
        try:
            await message.edit_text(f"❌ Error: {str(e)[:300]}")
        except Exception:
            pass


# ==========================================
# HEALTH SERVER (for Render Web Service)
# ==========================================
class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, name="health", daemon=True)
    t.start()
    print(f"Health server on 0.0.0.0:{port}", flush=True)
    return server


# ==========================================
# MAIN
# ==========================================
def main():
    start_health_server()
    print("Starting StudyHulkXPW bot...", flush=True)
    try:
        app.run()
    except Exception as e:
        print(f"BOT STARTUP FAILED: {type(e).__name__}: {e}", flush=True)
        raise
    finally:
        print("Bot stopped.", flush=True)


if __name__ == "__main__":
    main()
