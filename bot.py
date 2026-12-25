"""
StudyHulkXPW Extractor Bot
- Telegram bot (Pyrogram) for https://studyhulkxpw.ai.studio
- Auth: accessToken cookie (JWT)
- Decryption: FNV-1a + xorshift32 XOR (confirmed)
- Deployable on Render Web Service (PORT health check)
"""

import asyncio
import base64
import json
import math
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO

# Pyrogram needs current loop during import
_boot_loop = asyncio.new_event_loop()
asyncio.set_event_loop(_boot_loop)

from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
import aiohttp

# ==========================================
# CONFIG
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
B64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

app = Client("studyhulkxpw_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

user_cache = {}
user_state = {}

# ==========================================
# DECRYPTION (confirmed algorithm)
# ==========================================
def _fnv1a_xorshift(seed_str: str, length: int):
    h = 0x811c9dc5
    for ch in seed_str:
        h ^= ord(ch)
        h = (h * 0x1000193) & 0xFFFFFFFF
    state = h if h else 0x9e3779b9
    out = []
    for _ in range(length):
        state ^= (state << 13) & 0xFFFFFFFF
        state &= 0xFFFFFFFF
        state ^= state >> 17
        state ^= (state << 5) & 0xFFFFFFFF
        state &= 0xFFFFFFFF
        out.append(state & 0xFF)
    return out


def _b64decode_custom(s: str) -> bytes:
    cleaned = "".join(c for c in s if c in B64_ALPHABET)
    while len(cleaned) % 4:
        cleaned += "="
    return base64.b64decode(cleaned)


def decrypt_payload(enc: str):
    """Decrypt {v,d} envelope's d field."""
    dot = enc.find(".")
    if dot < 0:
        raise ValueError("bad payload")
    prefix = enc[:dot]
    raw = bytearray(_b64decode_custom(enc[dot + 1:]))
    raw.reverse()
    key = _fnv1a_xorshift("p9Wm4rc0::sEaLv1" + prefix, len(raw))
    dec = bytes((b ^ k) & 0xFF for b, k in zip(raw, key))
    # percent-decode equivalent
    s = "".join(chr(b) for b in dec)
    return json.loads(urllib.parse.unquote(s))


def maybe_decrypt(payload):
    """If {v:'1', d:...} envelope, decrypt; else return as-is."""
    if isinstance(payload, dict) and payload.get("v") == "1" and isinstance(payload.get("d"), str):
        return decrypt_payload(payload["d"])
    return payload


# ==========================================
# HELPERS
# ==========================================
async def safe_delete(message):
    try:
        await message.delete()
    except Exception:
        pass


def get_headers(access_token: str, referer=None):
    return {
        "accept": "*/*",
        "accept-language": "en-US,en;q=0.9",
        "cache-control": "no-cache",
        "pragma": "no-cache",
        "priority": "u=1, i",
        "referer": referer or f"{BASE_URL}/study/batches",
        "sec-ch-ua": '"Chromium";v="158", "Not.A/Brand";v="24", "Google Chrome";v="158"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": USER_AGENT,
    }


def get_cookies(access_token: str):
    return {"accessToken": access_token}


def clean_topic(t):
    return str(t or "Unknown").replace("||", "").replace("  ", " ").strip()


def safe_filename(name):
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name)).strip(" ._") or "output"


def _dedupe_lines(lines):
    out, seen = [], set()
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


def progress_text(title, done, total, urls, started_at):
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
    )


# ==========================================
# PAGINATION KEYBOARDS
# ==========================================
def get_paginated_keyboard(data_list, page, prefix, text_key, icon=""):
    limit = 20
    total_pages = max(1, math.ceil(len(data_list) / limit))
    page = max(0, min(page, total_pages - 1))
    start, end = page * limit, min((page + 1) * limit, len(data_list))
    buttons = []
    for i in range(start, end):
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
async def api_get(session, access_token, path, params=None, referer=None):
    """GET with auto-decrypt."""
    url = f"{BASE_URL}{path}"
    try:
        async with session.get(url, params=params,
                               headers=get_headers(access_token, referer),
                               cookies=get_cookies(access_token),
                               timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            text = await resp.text()
            try:
                data = json.loads(text)
            except Exception:
                return None, "Invalid JSON"
            return maybe_decrypt(data), None
    except Exception as e:
        return None, f"Err: {str(e)[:60]}"


async def api_fetch_pages(session, access_token, path, params, referer=None, max_pages=100):
    """Fetch pages until empty data."""
    all_items, seen = [], set()
    for page in range(1, max_pages + 1):
        p = dict(params)
        p["page"] = page
        data, err = await api_get(session, access_token, path, p, referer)
        if err or not data:
            if page == 1:
                return [], err
            break
        items = data.get("data", []) if isinstance(data, dict) else []
        if not isinstance(items, list) or not items:
            break
        new_count = 0
        for it in items:
            key = None
            if isinstance(it, dict):
                key = it.get("_id") or it.get("id") or it.get("slug")
                if key is None:
                    key = json.dumps(it, sort_keys=True, ensure_ascii=False, default=str)
            else:
                key = repr(it)
            key = str(key)
            if key in seen:
                continue
            seen.add(key)
            all_items.append(it)
            new_count += 1
        if new_count == 0:
            break
    return all_items, None


async def api_search_batches(session, access_token, name):
    """Search batches via /api/searchBatch."""
    all_batches, seen, page = [], set(), 1
    while page <= 50:
        data, err = await api_get(
            session, access_token, "/api/searchBatch",
            {"name": name, "page": page},
            referer=f"{BASE_URL}/study/batches",
        )
        if err or not data:
            break
        batches = data.get("data") or []
        if not batches:
            break
        for b in batches:
            bid = b.get("_id") or b.get("batchId")
            if bid and bid not in seen:
                seen.add(bid)
                all_batches.append(b)
        total_pages = data.get("totalPages", 1)
        if page >= total_pages:
            break
        page += 1
    return all_batches, None


async def api_batch_info(session, access_token, batch_id):
    """GET /api/BatchInfo?BatchId=X&Type=details"""
    data, err = await api_get(
        session, access_token, "/api/BatchInfo",
        {"BatchId": str(batch_id), "Type": "details"},
        referer=f"{BASE_URL}/study/batches/{batch_id}",
    )
    if err or not data:
        return {}, []
    d = data.get("data", {}) if isinstance(data, dict) else data
    subjects = d.get("subjects", []) or []
    return {}, subjects


async def api_subject_chapters(session, access_token, batch_id, subj_slug):
    """GET /api/SubjectInfo?BatchId=X&SubjectId=Y&page=N"""
    referer = f"{BASE_URL}/study/batches/{batch_id}/subjects/{subj_slug}"
    chapters, err = await api_fetch_pages(
        session, access_token, "/api/SubjectInfo",
        {"BatchId": str(batch_id), "SubjectId": str(subj_slug)},
        referer=referer,
    )
    out = []
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        slug = str(ch.get("slug") or ch.get("_id") or "")
        name = clean_topic(ch.get("name") or ch.get("chapterName") or "Unknown Chapter")
        if slug:
            item = dict(ch)
            item["slug"] = slug
            item["name"] = name or "Unknown Chapter"
            out.append(item)
    return out


async def api_topic_content(session, access_token, batch_id, subj_slug, topic_slug, content_type):
    """GET /api/TopicInfo?BatchId=X&SubjectId=Y&TopicId=Z&ContentType=W&page=N"""
    referer = f"{BASE_URL}/study/batches/{batch_id}/subjects/{subj_slug}/subject-topics/{topic_slug}"
    items, err = await api_fetch_pages(
        session, access_token, "/api/TopicInfo",
        {
            "BatchId": str(batch_id),
            "SubjectId": str(subj_slug),
            "TopicId": str(topic_slug),
            "ContentType": content_type,
        },
        referer=referer,
    )
    return items


async def api_lecture_stream(session, access_token, batch_id, subj_slug, video_id, title=""):
    """GET /api/lecture-stream?batchId=X&subjectId=Y&childId=Z&title=T&videoId=Z"""
    referer = (
        f"{BASE_URL}/watch?batchId={batch_id}&SubjectId={subj_slug}"
        f"&ChildId={video_id}&Type=penpencilvdo"
    )
    data, err = await api_get(
        session, access_token, "/api/lecture-stream",
        {
            "batchId": str(batch_id),
            "subjectId": str(subj_slug),
            "childId": str(video_id),
            "title": title or "",
            "videoId": str(video_id),
        },
        referer=referer,
    )
    if err or not data:
        return None, err or "empty"
    if not data.get("success"):
        return None, data.get("message", "API failed")
    d = data.get("data", {}) or {}
    # url is relative path like /api/lm/.../index.m3u8
    url = d.get("url") or d.get("videoUrl") or d.get("m3u8_url") or ""
    if url:
        if url.startswith("/"):
            return f"{BASE_URL}{url}", None
        return url, None
    return None, "No url in response"


async def api_get_pdf(session, access_token, batch_id, subj_slug, pdf_id, attachment_id=None, topic_slug=None):
    """GET /api/GetPdf?BatchId=X&SubjectId=Y&PdfId=Z[&AttachmentId=A]"""
    if topic_slug:
        referer = f"{BASE_URL}/study/batches/{batch_id}/subjects/{subj_slug}/subject-topics/{topic_slug}"
    else:
        referer = f"{BASE_URL}/study/batches/{batch_id}/subjects/{subj_slug}"
    params = {
        "BatchId": str(batch_id),
        "SubjectId": str(subj_slug),
        "PdfId": str(pdf_id),
    }
    if attachment_id:
        params["AttachmentId"] = str(attachment_id)
    data, err = await api_get(session, access_token, "/api/GetPdf", params, referer)
    if err or not data:
        return None, err or "empty"
    if not data.get("success"):
        return None, data.get("message", "API failed")
    d = data.get("data", {}) or {}
    # Could be {baseUrl, key} or direct url — handle both
    if d.get("url"):
        return d["url"], None
    base = d.get("baseUrl", "")
    key = d.get("key", "")
    if base and key:
        return f"{base}{key}", None
    if d.get("signedUrl"):
        return d["signedUrl"], None
    return None, "Missing url"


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


async def extract_chapter(session, access_token, batch_id, subj_slug, chapter,
                          progress, progress_name, started_at, progress_msg):
    out = []
    chapter_slug = chapter["slug"]

    # 1. Regular videos
    videos = await api_topic_content(session, access_token, batch_id, subj_slug, chapter_slug, "videos")
    for v in sorted(videos, key=lambda x: str(x.get("date") or x.get("startTime") or "")):
        vid = v.get("_id") or v.get("id")
        title = clean_topic(v.get("topic") or v.get("name") or "Unknown")
        if not vid:
            continue
        url, err = await api_lecture_stream(session, access_token, batch_id, subj_slug, vid, title)
        if url:
            out.append(f"{title}:{url}")
            progress["urls"] += 1
        else:
            out.append(f"{title}:❌ [{err}]")
        progress["done"] += 1
        await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    # 2. Class notes
    notes = await api_topic_content(session, access_token, batch_id, subj_slug, chapter_slug, "notes")
    for n in sorted(notes, key=lambda x: str(x.get("date") or x.get("startTime") or "")):
        topic_id = n.get("_id")
        for hw in (n.get("homeworkIds") or []):
            if not isinstance(hw, dict):
                continue
            hw_title = clean_topic(hw.get("topic") or "Notes")
            for att in (hw.get("attachmentIds") or []):
                att_id = att.get("_id") if isinstance(att, dict) else str(att)
                if not topic_id or not att_id:
                    continue
                url, err = await api_get_pdf(
                    session, access_token, batch_id, subj_slug,
                    topic_id, att_id, topic_slug=chapter_slug,
                )
                if url:
                    out.append(f"{hw_title}:{url}")
                    progress["urls"] += 1
                else:
                    out.append(f"{hw_title}:❌ [{err}]")
                progress["done"] += 1
                await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    # 3. DPP notes
    dpp_notes = await api_topic_content(session, access_token, batch_id, subj_slug, chapter_slug, "DppNotes")
    for n in sorted(dpp_notes, key=lambda x: str(x.get("date") or x.get("startTime") or "")):
        topic_id = n.get("_id")
        for hw in (n.get("homeworkIds") or []):
            if not isinstance(hw, dict):
                continue
            hw_title = clean_topic(hw.get("topic") or "DPP")
            for att in (hw.get("attachmentIds") or []):
                att_id = att.get("_id") if isinstance(att, dict) else str(att)
                if not topic_id or not att_id:
                    continue
                url, err = await api_get_pdf(
                    session, access_token, batch_id, subj_slug,
                    topic_id, att_id, topic_slug=chapter_slug,
                )
                if url:
                    out.append(f"{hw_title}:{url}")
                    progress["urls"] += 1
                else:
                    out.append(f"{hw_title}:❌ [{err}]")
                progress["done"] += 1
                await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    # 4. DPP solution videos
    dpp_videos = await api_topic_content(session, access_token, batch_id, subj_slug, chapter_slug, "DppVideos")
    for v in sorted(dpp_videos, key=lambda x: str(x.get("date") or x.get("startTime") or "")):
        vid = v.get("_id") or v.get("id")
        title = clean_topic(v.get("topic") or v.get("name") or "DPP Video")
        if not vid:
            continue
        url, err = await api_lecture_stream(session, access_token, batch_id, subj_slug, vid, title)
        if url:
            out.append(f"{title}:{url}")
            progress["urls"] += 1
        else:
            out.append(f"{title}:❌ [{err}]")
        progress["done"] += 1
        await _maybe_update_progress(progress, progress_msg, progress_name, started_at)

    return _dedupe_lines(out)


# ==========================================
# HANDLERS
# ==========================================
@app.on_message(filters.command("start") & filters.private)
async def start_cmd(client, message):
    await safe_delete(message)
    await message.reply_text(
        f"👋 **Welcome {message.from_user.mention}!**\n\n"
        "Main **studyhulkxpw.ai.studio** ka extractor bot hoon.\n\n"
        "🚀 **Commands:**\n"
        "👉 `/fullbatch` — Batch ka poora content extract karo\n"
        "👉 `/cancel` — Chal raha kaam rok do\n\n"
        "**Kaise kaam karta hai:**\n"
        "1️⃣ Tum apna `accessToken` do (browser cookie se)\n"
        "2️⃣ Batch name search karo\n"
        "3️⃣ Subject/Chapter select karo\n"
        "4️⃣ Bot TXT file bhej dega — saare links ke saath\n\n"
        "📌 **accessToken kaise nikaale:**\n"
        "Browser me site kholo → F12 → Application → Cookies → `accessToken` copy karo"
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
    user_state[chat_id] = "WAIT_TOKEN"
    await message.reply_text(
        "🔑 **Step 1/2 — accessToken do**\n\n"
        "Browser me `studyhulkxpw.ai.studio` kholo → F12 → **Application** → **Cookies** → "
        "`accessToken` ki value copy karo aur yahan bhejo.\n\n"
        "Format: `eyJhbGciOiJIUzI1NiIs...` (JWT token)"
    )


@app.on_message(filters.text & filters.private & ~filters.command(["start", "fullbatch", "cancel"]))
async def handle_steps(client, message):
    chat_id = message.chat.id
    if chat_id not in user_state:
        return
    state = user_state[chat_id]
    text = (message.text or "").strip()

    if state == "WAIT_TOKEN":
        if not text.startswith("eyJ"):
            await message.reply_text("❌ Galat format. `accessToken` JWT hota hai — `eyJ` se shuru hota hai.")
            return
        user_cache[chat_id]["access_token"] = text
        user_state[chat_id] = "WAIT_BATCH_NAME"
        await safe_delete(message)
        await client.send_message(chat_id, "✅ Token saved.\n\n**Step 2/2 — Batch ka naam bhejo** (jaise `Yakeen`, `Lakshya`):")
        return

    if state == "WAIT_BATCH_NAME":
        access_token = user_cache[chat_id]["access_token"]
        await safe_delete(message)
        wait = await client.send_message(chat_id, f"🔍 `{text}` search kar raha hoon...")
        async with aiohttp.ClientSession() as session:
            batches, err = await api_search_batches(session, access_token, text)
        if err or not batches:
            await wait.edit_text("❌ Koi batch nahi mila. Doosra naam try karo ya `/cancel`.")
            return
        user_cache[chat_id]["fb_batches"] = batches
        user_state[chat_id] = "SELECT_BATCH"
        markup = get_paginated_keyboard(batches, 0, "fb_b", "batchName", "🔖")
        await wait.edit_text(f"✅ **{len(batches)}** batches mile. Select karo:", reply_markup=markup)
        return


@app.on_callback_query(filters.regex(r"^page_(fb_b|fb_s|fb_c)_(\d+)$"))
async def handle_pagination(client, cb):
    prefix = cb.matches[0].group(1)
    page = int(cb.matches[0].group(2))
    chat_id = cb.message.chat.id
    cache = user_cache.get(chat_id, {})

    if prefix == "fb_b":
        data = cache.get("fb_batches", [])
        markup = get_paginated_keyboard(data, page, "fb_b", "batchName", "🔖")
        text = f"✅ **{len(data)}** batches. Select karo:"
    elif prefix == "fb_s":
        data = cache.get("fb_subjects", [])
        sel = cache.setdefault("fb_selected_subjects", set())
        markup = get_multi_select_keyboard(data, sel, page, "fb_s", "subject", "📘", limit=18)
        text = f"📚 **Select Subjects**\nSelected: **{len(sel)}/{len(data)}**"
    elif prefix == "fb_c":
        data = cache.get("fb_chapters", [])
        sel = cache.setdefault("fb_selected_chapters", set())
        markup = get_multi_select_keyboard(data, sel, page, "fb_c", "name", "📁", limit=18)
        text = f"📖 **Select Chapters**\nSelected: **{len(sel)}/{len(data)}**"
    else:
        return await cb.answer()

    await cb.answer()
    await cb.message.edit_text(text, reply_markup=markup)


@app.on_callback_query(filters.regex(r"^fb_b_(\d+)$"))
async def handle_batch_select(client, cb):
    idx = int(cb.matches[0].group(1))
    chat_id = cb.message.chat.id
    cache = user_cache.get(chat_id, {})
    batches = cache.get("fb_batches", [])
    if idx < 0 or idx >= len(batches):
        return await cb.answer("Batch not found", show_alert=True)
    b = batches[idx]
    cache["batch_id"] = b.get("_id") or b.get("batchId")
    cache["batch_name"] = b.get("batchName") or b.get("name", "Batch")
    await cb.answer()
    buttons = [
        [InlineKeyboardButton("📚 Subject Wise", callback_data="fb_mode_subject")],
        [InlineKeyboardButton("📖 Chapter Wise", callback_data="fb_mode_chapter")],
    ]
    await cb.message.edit_text(
        f"📦 **Batch:** {cache['batch_name']}\n\nExtraction mode select karo:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@app.on_callback_query(filters.regex(r"^fb_mode_(subject|chapter)$"))
async def handle_mode(client, cb):
    chat_id = cb.message.chat.id
    mode = cb.matches[0].group(1)
    cache = user_cache.get(chat_id, {})
    cache["fb_mode"] = mode
    await cb.answer()

    access_token = cache["access_token"]
    batch_id = cache["batch_id"]
    await cb.message.edit_text("📚 Subjects load kar raha hoon...")

    async with aiohttp.ClientSession() as session:
        _, subjects = await api_batch_info(session, access_token, batch_id)
    cache["fb_subjects"] = subjects

    if not subjects:
        await cb.message.edit_text("❌ Is batch me koi subject nahi mila.")
        return

    if mode == "chapter":
        buttons = []
        for i, s in enumerate(subjects):
            name = clean_topic(s.get("subject") or s.get("name") or "Unknown")
            if len(name) > 50:
                name = name[:47] + "..."
            buttons.append([InlineKeyboardButton(f"📘 {name}", callback_data=f"fb_chsubj_{i}")])
        await cb.message.edit_text(
            "📖 **Chapter Wise** — pehle subject select karo:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    cache["fb_selected_subjects"] = set()
    markup = get_multi_select_keyboard(subjects, set(), 0, "fb_s", "subject", "📘", limit=18)
    await cb.message.edit_text(
        f"📚 **Select Subjects**\nSelected: **0/{len(subjects)}**",
        reply_markup=markup,
    )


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
    markup = get_multi_select_keyboard(data, sel, page, "fb_s", "subject", "📘", limit=18)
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
        reply_markup=get_multi_select_keyboard(data, sel, 0, "fb_s", "subject", "📘", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_s_clear$"))
async def fb_s_clear(client, cb):
    chat_id = cb.message.chat.id
    data = user_cache[chat_id]["fb_subjects"]
    user_cache[chat_id]["fb_selected_subjects"] = set()
    await cb.answer("Cleared")
    await cb.message.edit_text(
        f"📚 **Select Subjects**\nSelected: **0/{len(data)}**",
        reply_markup=get_multi_select_keyboard(data, set(), 0, "fb_s", "subject", "📘", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_s_continue$"))
async def fb_s_continue(client, cb):
    chat_id = cb.message.chat.id
    sel = user_cache[chat_id].get("fb_selected_subjects", set())
    if not sel:
        return await cb.answer("Kam se kam ek subject select karo", show_alert=True)
    await cb.answer("Extraction shuru...")
    await run_subject_extraction(client, cb.message, chat_id)


@app.on_callback_query(filters.regex(r"^fb_chsubj_(\d+)$"))
async def fb_chsubj_select(client, cb):
    i = int(cb.matches[0].group(1))
    chat_id = cb.message.chat.id
    cache = user_cache[chat_id]
    subjects = cache.get("fb_subjects", [])
    if i < 0 or i >= len(subjects):
        return await cb.answer("Not found", show_alert=True)
    s = subjects[i]
    cache["fb_subj_slug"] = s.get("slug", "")
    cache["fb_subj_name"] = clean_topic(s.get("subject") or s.get("name") or "Subject")
    await cb.answer()
    await cb.message.edit_text(f"📖 **{cache['fb_subj_name']}**\n\nChapters load kar raha hoon...")

    async with aiohttp.ClientSession() as session:
        chapters = await api_subject_chapters(session, cache["access_token"], cache["batch_id"], cache["fb_subj_slug"])
    if not chapters:
        await cb.message.edit_text("❌ Is subject me koi chapter nahi mila.")
        return
    cache["fb_chapters"] = chapters
    cache["fb_selected_chapters"] = set()
    markup = get_multi_select_keyboard(chapters, set(), 0, "fb_c", "name", "📁", limit=18)
    await cb.message.edit_text(
        f"📖 **{cache['fb_subj_name']} — Chapters**\nSelected: **0/{len(chapters)}**",
        reply_markup=markup,
    )


@app.on_callback_query(filters.regex(r"^fb_c_toggle_(\d+)$"))
async def fb_c_toggle(client, cb):
    i = int(cb.matches[0].group(1))
    chat_id = cb.message.chat.id
    sel = user_cache[chat_id].setdefault("fb_selected_chapters", set())
    if i in sel:
        sel.remove(i)
    else:
        sel.add(i)
    data = user_cache[chat_id]["fb_chapters"]
    page = i // 18
    markup = get_multi_select_keyboard(data, sel, page, "fb_c", "name", "📁", limit=18)
    await cb.answer("Selected" if i in sel else "Removed")
    await cb.message.edit_text(
        f"📖 **Select Chapters**\nSelected: **{len(sel)}/{len(data)}**",
        reply_markup=markup,
    )


@app.on_callback_query(filters.regex(r"^fb_c_all$"))
async def fb_c_all(client, cb):
    chat_id = cb.message.chat.id
    data = user_cache[chat_id]["fb_chapters"]
    sel = set(range(len(data)))
    user_cache[chat_id]["fb_selected_chapters"] = sel
    await cb.answer("All selected")
    await cb.message.edit_text(
        f"📖 **Select Chapters**\nSelected: **{len(sel)}/{len(data)}**",
        reply_markup=get_multi_select_keyboard(data, sel, 0, "fb_c", "name", "📁", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_c_clear$"))
async def fb_c_clear(client, cb):
    chat_id = cb.message.chat.id
    data = user_cache[chat_id]["fb_chapters"]
    user_cache[chat_id]["fb_selected_chapters"] = set()
    await cb.answer("Cleared")
    await cb.message.edit_text(
        f"📖 **Select Chapters**\nSelected: **0/{len(data)}**",
        reply_markup=get_multi_select_keyboard(data, set(), 0, "fb_c", "name", "📁", limit=18),
    )


@app.on_callback_query(filters.regex(r"^fb_c_continue$"))
async def fb_c_continue(client, cb):
    chat_id = cb.message.chat.id
    sel = user_cache[chat_id].get("fb_selected_chapters", set())
    if not sel:
        return await cb.answer("Kam se kam ek chapter select karo", show_alert=True)
    await cb.answer("Extraction shuru...")
    await run_chapter_extraction(client, cb.message, chat_id)


# ==========================================
# EXTRACTION RUNNERS
# ==========================================
async def run_subject_extraction(client, message, chat_id):
    cache = user_cache[chat_id]
    access_token = cache["access_token"]
    batch_id = cache["batch_id"]
    batch_name = cache["batch_name"]
    subjects = cache["fb_subjects"]
    indices = sorted(cache.get("fb_selected_subjects", set()))
    selected = [subjects[i] for i in indices]

    started_at = time.monotonic()
    progress = {"done": 0, "urls": 0, "total": 0}
    await message.edit_text("🚀 **Subjects prepare kar raha hoon...**")

    sent_files = 0
    try:
        async with aiohttp.ClientSession() as session:
            for subj in selected:
                subj_name = clean_topic(subj.get("subject") or subj.get("name") or "Subject")
                subj_slug = subj.get("slug", "")
                await message.edit_text(progress_text(
                    f"📚 {subj_name} — chapters load",
                    progress["done"], max(progress["total"], progress["done"]),
                    progress["urls"], started_at,
                ))
                chapters = await api_subject_chapters(session, access_token, batch_id, subj_slug)
                if not chapters:
                    continue
                subj_lines = []
                for ch in chapters:
                    ch_lines = await extract_chapter(
                        session, access_token, batch_id, subj_slug, ch,
                        progress, f"📚 {subj_name} → {ch['name']}", started_at, message,
                    )
                    if ch_lines:
                        subj_lines.append(f"\n===== {ch['name']} =====")
                        subj_lines.extend(ch_lines)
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


async def run_chapter_extraction(client, message, chat_id):
    cache = user_cache[chat_id]
    access_token = cache["access_token"]
    batch_id = cache["batch_id"]
    batch_name = cache["batch_name"]
    subj_slug = cache["fb_subj_slug"]
    subj_name = cache["fb_subj_name"]
    chapters = cache["fb_chapters"]
    indices = sorted(cache.get("fb_selected_chapters", set()))
    selected = [chapters[i] for i in indices]

    started_at = time.monotonic()
    progress = {"done": 0, "urls": 0, "total": 0}
    await message.edit_text("🚀 **Chapters prepare kar raha hoon...**")

    all_lines = []
    try:
        async with aiohttp.ClientSession() as session:
            for ch in selected:
                ch_lines = await extract_chapter(
                    session, access_token, batch_id, subj_slug, ch,
                    progress, f"📖 {ch['name']}", started_at, message,
                )
                if ch_lines:
                    all_lines.append(f"\n===== {ch['name']} =====")
                    all_lines.extend(ch_lines)
        all_lines = _dedupe_lines(all_lines)
        if not all_lines:
            await message.edit_text("❌ Koi content nahi mila.")
            return
        file_bytes = ("\ufeff" + "\n".join(all_lines).strip()).encode("utf-8")
        f = BytesIO(file_bytes)
        f.name = f"{safe_filename(batch_name)}_{safe_filename(subj_name)}_chapters.txt"
        await client.send_document(
            chat_id, f,
            caption=(
                f"📖 **Subject:** {subj_name}\n"
                f"📝 **Chapters:** {len(selected)}\n"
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


# ==========================================
# HEALTH SERVER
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
