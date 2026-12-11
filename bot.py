"""
Telegram Website Capture Bot
============================
Capture complete website: HTML, CSS, JS, Images, Fonts, Media, and API endpoints.
Pack everything into a ZIP and send via Telegram.
"""

import os
import re
import io
import zipfile
import asyncio
import logging
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin, urlparse
from typing import Set, List, Dict

import httpx
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters
)
from dotenv import load_dotenv

load_dotenv()

# ---------------- Configuration ----------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
MAX_FILE_MB = 45               # Telegram bot API limit ~50MB
MAX_FILES = 200                # Safety cap per capture
TIMEOUT = 20
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("bot")


# ---------------- URL helpers ----------------
def normalize_url(raw: str) -> str:
    raw = raw.strip()
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    return raw


def safe_filename(url: str, prefix: str = "file") -> str:
    """Generate a safe unique filename from a URL."""
    p = urlparse(url)
    name = os.path.basename(p.path) or "index"
    name = re.sub(r"[^\w.\-]", "_", name)
    # add hash of query to avoid collisions
    if p.query:
        h = str(abs(hash(p.query)))[:8]
        base, dot, ext = name.rpartition(".")
        name = f"{base}_{h}.{ext}" if dot else f"{name}_{h}"
    if not os.path.splitext(name)[1]:
        name += ".bin"
    return f"{prefix}/{name}"


def unique(seq):
    seen = set()
    out = []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ---------------- Core extraction ----------------
def extract_assets(html: str, base_url: str) -> Dict[str, List[str]]:
    soup = BeautifulSoup(html, "lxml")
    css, js, images, fonts, media, misc = [], [], [], [], [], []

    # CSS
    for link in soup.find_all("link"):
        rel = " ".join(link.get("rel", [])).lower()
        href = link.get("href")
        if not href:
            continue
        u = urljoin(base_url, href)
        if "stylesheet" in rel:
            css.append(u)
        elif "icon" in rel:
            images.append(u)
        elif "font" in rel or "preload" in rel:
            fonts.append(u)
        else:
            misc.append(u)

    # JS
    for s in soup.find_all("script"):
        src = s.get("src")
        if src:
            js.append(urljoin(base_url, src))

    # Images
    for img in soup.find_all("img"):
        for attr in ("src", "data-src", "data-original", "data-lazy-src"):
            if img.get(attr):
                images.append(urljoin(base_url, img.get(attr)))
        if img.get("srcset"):
            for part in img["srcset"].split(","):
                u = part.strip().split(" ")[0]
                if u:
                    images.append(urljoin(base_url, u))

    # <picture> <source>
    for src in soup.find_all("source"):
        if src.get("srcset"):
            for part in src["srcset"].split(","):
                u = part.strip().split(" ")[0]
                if u:
                    images.append(urljoin(base_url, u))

    # <video>/<audio>
    for tag in soup.find_all(["video", "audio"]):
        if tag.get("src"):
            media.append(urljoin(base_url, tag["src"]))
        for src in tag.find_all("source"):
            if src.get("src"):
                media.append(urljoin(base_url, src["src"]))

    # Inline <style> background-image URLs
    for style in soup.find_all("style"):
        text = style.string or ""
        for m in re.finditer(r"url\(['\"]?([^'\")]+)['\"]?\)", text):
            u = urljoin(base_url, m.group(1))
            ext = os.path.splitext(urlparse(u).path)[1].lower()
            if ext in (".woff", ".woff2", ".ttf", ".otf", ".eot"):
                fonts.append(u)
            elif ext in (".mp4", ".webm", ".ogg", ".mp3", ".wav"):
                media.append(u)
            else:
                images.append(u)

    return {
        "css": unique(css),
        "js": unique(js),
        "images": unique(images),
        "fonts": unique(fonts),
        "media": unique(media),
        "misc": unique(misc),
    }


def extract_css_urls(css_text: str, css_url: str) -> List[str]:
    """Extract @import and url() from CSS text."""
    urls = []
    for m in re.finditer(r"@import\s+(?:url\()?['\"]?([^'\"\)]+)", css_text):
        urls.append(urljoin(css_url, m.group(1)))
    for m in re.finditer(r"url\(['\"]?([^'\")]+)['\"]?\)", css_text):
        urls.append(urljoin(css_url, m.group(1)))
    return unique(urls)


def extract_js_api_endpoints(js_text: str) -> List[str]:
    """Find possible API endpoints referenced inside JS."""
    patterns = [
        r"['\"]((?:https?://|/)[^'\"]+?api[^'\"]*)['\"]",
        r"fetch\(\s*['\"]([^'\"]+)['\"]",
        r"axios\.(?:get|post|put|delete)\(\s*['\"]([^'\"]+)['\"]",
        r"\.open\(\s*['\"][A-Z]+['\"]\s*,\s*['\"]([^'\"]+)['\"]",
    ]
    found = []
    for pat in patterns:
        for m in re.finditer(pat, js_text):
            found.append(m.group(1))
    return unique(found)[:100]


# ---------------- Downloader ----------------
async def fetch(client: httpx.AsyncClient, url: str):
    try:
        r = await client.get(url, timeout=TIMEOUT, headers=HEADERS, follow_redirects=True)
        if r.status_code == 200 and r.content:
            return r
    except Exception as e:
        log.debug(f"fetch fail {url}: {e}")
    return None


async def build_zip(base_url: str, progress_cb=None) -> (bytes, dict):
    """Fetch everything and return (zip_bytes, summary)."""
    base_url = normalize_url(base_url)
    parsed = urlparse(base_url)
    site = parsed.netloc.replace(":", "_") or "site"

    files: Dict[str, bytes] = {}
    summary = {
        "html": 0, "css": 0, "js": 0, "images": 0,
        "fonts": 0, "media": 0, "api": 0, "errors": 0,
    }
    all_api = set()

    async with httpx.AsyncClient() as client:
        # 1. main HTML
        main = await fetch(client, base_url)
        if main is None:
            raise RuntimeError("Homepage fetch করা যায়নি। URL চেক করুন।")

        html_text = main.text
        files[f"{site}/index.html"] = main.content
        summary["html"] += 1

        # 2. extract assets
        assets = extract_assets(html_text, base_url)
        asset_urls = (
            assets["css"] + assets["js"] + assets["images"]
            + assets["fonts"] + assets["media"] + assets["misc"]
        )
        asset_urls = unique(asset_urls)[:MAX_FILES]

        if progress_cb:
            await progress_cb(f"📦 {len(asset_urls)} ফাইল পাওয়া গেছে, download শুরু...")

        # 3. download all in parallel
        sem = asyncio.Semaphore(8)

        async def fetch_one(u: str):
            async with sem:
                return u, await fetch(client, u)

        results = await asyncio.gather(*(fetch_one(u) for u in asset_urls))

        # 4. handle results, recurse into CSS
        css_recurse = []
        for u, resp in results:
            if resp is None:
                summary["errors"] += 1
                continue
            kind = (
                "css" if u in assets["css"]
                else "js" if u in assets["js"]
                else "fonts" if u in assets["fonts"]
                else "media" if u in assets["media"]
                else "images"
            )
            files[safe_filename(u, kind)] = resp.content
            summary[kind] += 1

            if kind == "css":
                css_recurse.extend(extract_css_urls(resp.text, u))
            elif kind == "js":
                all_api.update(extract_js_api_endpoints(resp.text))

        # 5. download css-imported assets (fonts/images)
        css_recurse = [u for u in unique(css_recurse) if u.startswith("http")][:150]
        if css_recurse:
            results2 = await asyncio.gather(*(fetch_one(u) for u in css_recurse))
            for u, resp in results2:
                if resp is None:
                    continue
                ext = os.path.splitext(urlparse(u).path)[1].lower()
                kind = "fonts" if ext in (".woff", ".woff2", ".ttf", ".otf", ".eot") else "images"
                files[safe_filename(u, kind)] = resp.content
                summary[kind] += 1

        # 6. inline JS api endpoints
        soup = BeautifulSoup(html_text, "lxml")
        for s in soup.find_all("script"):
            if s.string:
                all_api.update(extract_js_api_endpoints(s.string))

        summary["api"] = len(all_api)

        # 7. Build extra info files
        info = {
            "source_url": base_url,
            "captured_at": __import__("datetime").datetime.utcnow().isoformat() + "Z",
            "summary": summary,
            "all_css": assets["css"],
            "all_js": assets["js"],
            "all_images": assets["images"],
            "all_fonts": assets["fonts"],
            "all_media": assets["media"],
            "api_endpoints": sorted(all_api),
        }
        import json as _json
        files[f"{site}/_info.json"] = _json.dumps(info, indent=2, ensure_ascii=False).encode()
        files[f"{site}/_api_endpoints.txt"] = "\n".join(sorted(all_api)).encode()
        files[f"{site}/_assets_list.txt"] = "\n".join(
            [f"[CSS] {x}" for x in assets["css"]] +
            [f"[JS ] {x}" for x in assets["js"]] +
            [f"[IMG] {x}" for x in assets["images"]] +
            [f"[FNT] {x}" for x in assets["fonts"]] +
            [f"[MED] {x}" for x in assets["media"]]
        ).encode()

    # 8. zip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name, data in files.items():
            z.writestr(name, data)
    buf.seek(0)
    return buf.getvalue(), summary


# ---------------- Telegram handlers ----------------
WELCOME = (
    "🌐 *Website Full Capture Bot*\n\n"
    "যেকোনো website এর *সম্পূর্ণ* ফাইল capture করে ZIP আকারে পাঠাবো:\n\n"
    "✅ HTML, CSS, JS\n"
    "✅ Images, Fonts, Media\n"
    "✅ API endpoints\n"
    "✅ Assets list ও metadata (JSON)\n\n"
    "👉 শুধু একটা website URL পাঠাও:\n"
    "`https://example.com`"
)


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(WELCOME, parse_mode="Markdown")


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 *কিভাবে ব্যবহার করবে*\n\n"
        "1️⃣ যেকোনো URL পাঠাও (যেমন `https://example.com`)\n"
        "2️⃣ Bot HTML parse করে সব asset খুঁজে বের করে\n"
        "3️⃣ সব ফাইল download করে ZIP করে পাঠায়\n\n"
        "⚠️ সীমা: সর্বোচ্চ ~45MB ZIP, ~200 ফাইল/site\n"
        "⚠️ JS-rendered SPA site হলে শুধু initial DOM capture হবে।",
        parse_mode="Markdown",
    )


async def handle_url(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if not text:
        return

    url = normalize_url(text)
    if not re.match(r"^https?://[^\s]+\.[^\s]+", url):
        await update.message.reply_text("❌ দয়া করে সঠিক URL পাঠাও (যেমন https://example.com)")
        return

    msg = await update.message.reply_text(f"⏳ Capture শুরু হচ্ছে...\n`{url}`",
                                          parse_mode="Markdown")

    async def progress(txt: str):
        try:
            await msg.edit_text(f"⏳ {txt}\n`{url}`", parse_mode="Markdown")
        except Exception:
            pass

    try:
        zip_bytes, summary = await build_zip(url, progress_cb=progress)
    except Exception as e:
        log.exception("build_zip error")
        await msg.edit_text(f"❌ Error: {e}")
        return

    size_mb = len(zip_bytes) / (1024 * 1024)
    if size_mb > MAX_FILE_MB:
        await msg.edit_text(
            f"⚠️ ZIP সাইজ {size_mb:.1f} MB — Telegram limit ({MAX_FILE_MB}MB) ছাড়িয়েছে।"
        )
        return

    host = urlparse(url).netloc.replace(":", "_").replace(".", "_") or "site"
    fname = f"{host}_capture.zip"

    await msg.edit_text(
        f"✅ Capture সম্পন্ন!\n\n"
        f"📄 HTML: {summary['html']}\n"
        f"🎨 CSS: {summary['css']}\n"
        f"⚡ JS: {summary['js']}\n"
        f"🖼️ Images: {summary['images']}\n"
        f"🔤 Fonts: {summary['fonts']}\n"
        f"🎬 Media: {summary['media']}\n"
        f"🔌 API endpoints: {summary['api']}\n"
        f"⚠️ Failed: {summary['errors']}\n"
        f"📦 ZIP: {size_mb:.2f} MB"
    )

    await update.message.reply_document(
        document=io.BytesIO(zip_bytes),
        filename=fname,
        caption=f"🌐 {url}",
        read_timeout=120,
        write_timeout=120,
        connect_timeout=30,
    )


# ---------------- Health server (Render Free Web Service) ----------------
class Ping(BaseHTTPRequestHandler):
    """Tiny HTTP endpoint so Render sees an open PORT and UptimeRobot can ping."""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def run_health_server():
    port = int(os.getenv("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), Ping).serve_forever()


# ---------------- main ----------------
def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable সেট করো!")

    threading.Thread(target=run_health_server, daemon=True).start()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))

    log.info("Bot starting...")
    app.run_polling(drop_pending_updates=True)


import asyncio

def main():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        loop.run_until_complete(start_bot())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
