import os
import re
import sys
import json
import base64
import asyncio
import logging
import urllib.parse
import requests
from aiohttp import web
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ----------------- LOGGING CONFIG -----------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# ----------------- ENVIRONMENT VARIABLES -----------------
TELEGRAM_BOT_TOKEN = os.getenv("BOT_TOKEN")
PORT = int(os.getenv("PORT", 10000))

if not TELEGRAM_BOT_TOKEN:
    logger.error("BOT_TOKEN environment variable not set!")
    sys.exit(1)

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


# ----------------- UNPACKER & DECODER UTILS -----------------
def unpack_packed_js(packed_text: str) -> str:
    """Unpacks Dean Edwards P.A.C.K.E.R. JavaScript obfuscation."""
    pattern = r"eval\(function\(p,a,c,k,e,[rd]\)\{.*?\}\('(.*?)',(\d+),(\d+),'(.*?)'\.split\('\|'\)"
    match = re.search(pattern, packed_text, re.DOTALL)
    if not match:
        return ""
    payload, radix, count, symtab = match.groups()
    radix = int(radix)
    count = int(count)
    symtab = symtab.split("|")

    def encode_base(n, b):
        digits = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        if n == 0:
            return "0"
        res = ""
        while n > 0:
            res = digits[n % b] + res
            n //= b
        return res

    lookup = {}
    for i in range(count):
        key = encode_base(i, radix)
        lookup[key] = symtab[i] if i < len(symtab) and symtab[i] else key

    return re.sub(r"\b[0-9a-zA-Z]+\b", lambda m: lookup.get(m.group(0), m.group(0)), payload)


# ----------------- MULTI-STRATEGY DISKWALA RESOLVER -----------------
class DiskwalaResolver:
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://diskwala.com/",
    }

    @classmethod
    def clean_url(cls, raw_input: str) -> str:
        raw_input = raw_input.strip()
        if not raw_input.startswith("http"):
            return f"https://diskwala.com/file/{raw_input}"
        return raw_input

    @classmethod
    def extract_file_id(cls, url: str) -> str:
        match = re.search(r"(?:file|d|play|share|e|embed)/([a-zA-Z0-9_\-]+)", url)
        if match:
            return match.group(1)
        return url.rstrip("/").split("/")[-1]

    @classmethod
    def resolve(cls, target_input: str) -> dict:
        url = cls.clean_url(target_input)
        file_id = cls.extract_file_id(url)
        session = requests.Session()
        session.headers.update(cls.HEADERS)

        logger.info(f"[*] Resolving: {url} (ID: {file_id})")

        # 1. Fetch the main webpage
        try:
            resp = session.get(url, timeout=15, allow_redirects=True)
            html = resp.text
            final_url = resp.url
        except Exception as e:
            logger.error(f"Failed to fetch {url}: {e}")
            html = ""
            final_url = url

        # Strategy A: Scan HTML for standard <video> and <source> tags
        direct_sources = re.findall(r'<source[^>]+src=["\']([^"\']+)["\']', html, re.I) + \
                         re.findall(r'<video[^>]+src=["\']([^"\']+)["\']', html, re.I)
        for src in direct_sources:
            if src.startswith("http") and not src.endswith(".html"):
                return {"stream_url": src, "filename": f"{file_id}.mp4"}

        # Strategy B: Search for JavaScript video variables & JSON states
        js_patterns = [
            r'file\s*:\s*["\'](https?://[^"\']+\.(?:mp4|m3u8|mkv)[^"\']*)["\']',
            r'sources\s*:\s*\[\s*\{\s*file\s*:\s*["\'](https?://[^"\']+)["\']',
            r'src\s*:\s*["\'](https?://[^"\']+\.(?:mp4|m3u8|mkv)[^"\']*)["\']',
            r'["\']?(?:stream_url|download_url|direct_link)["\']?\s*:\s*["\'](https?://[^"\']+)["\']',
            r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});',
        ]

        for pattern in js_patterns:
            matches = re.findall(pattern, html, re.I)
            for m in matches:
                if isinstance(m, str) and m.startswith("http"):
                    return {"stream_url": m, "filename": f"{file_id}.mp4"}
                elif isinstance(m, str) and m.startswith("{"):
                    try:
                        data = json.loads(m)
                        stream = (
                            data.get("file", {}).get("stream_url")
                            or data.get("stream_url")
                            or data.get("download_url")
                        )
                        name = data.get("file", {}).get("name") or f"{file_id}.mp4"
                        if stream:
                            return {"stream_url": stream, "filename": name}
                    except Exception:
                        pass

        # Strategy C: Unpack Dean Edwards Packed JS
        if "eval(function(p,a,c,k,e," in html:
            unpacked = unpack_packed_js(html)
            if unpacked:
                unpacked_urls = re.findall(r'(https?://[^\s"\'<>]+(?:\.mp4|\.m3u8|\.mkv)[^\s"\'<>]*)', unpacked)
                if unpacked_urls:
                    return {"stream_url": unpacked_urls[0], "filename": f"{file_id}.mp4"}

        # Strategy D: Check Iframe & Embed Players
        iframes = re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', html, re.I)
        for iframe_src in iframes:
            if not iframe_src.startswith("http"):
                iframe_src = urllib.parse.urljoin(final_url, iframe_src)
            try:
                iframe_resp = session.get(iframe_src, timeout=10, headers={"Referer": final_url})
                iframe_html = iframe_resp.text
                iframe_streams = re.findall(r'file\s*:\s*["\'](https?://[^"\']+)["\']', iframe_html) + \
                                 re.findall(r'<source[^>]+src=["\']([^"\']+)["\']', iframe_html)
                for stream in iframe_streams:
                    if stream.startswith("http"):
                        return {"stream_url": stream, "filename": f"{file_id}.mp4"}
            except Exception:
                continue

        # Strategy E: Fallback to Public Web API endpoints
        api_endpoints = [
            f"https://diskwala.com/api/v1/file/details/{file_id}",
            f"https://diskwala.com/api/file/{file_id}",
            f"https://api.diskwala.com/api/v1/file/get/{file_id}",
            f"https://api.diskwala.com/api/v2/android/file/details",
        ]

        for api_url in api_endpoints:
            try:
                if "android" in api_url:
                    r = session.post(api_url, json={"id": file_id, "file_id": file_id}, timeout=8)
                else:
                    r = session.get(api_url, timeout=8)

                if r.status_code == 200:
                    res_data = r.json()
                    stream = (
                        res_data.get("stream_url")
                        or res_data.get("download_url")
                        or res_data.get("data", {}).get("stream_url")
                        or res_data.get("data", {}).get("download_url")
                    )
                    filename = (
                        res_data.get("filename")
                        or res_data.get("data", {}).get("filename")
                        or f"{file_id}.mp4"
                    )
                    if stream:
                        return {"stream_url": stream, "filename": filename}
            except Exception:
                continue

        return {}


# ----------------- TELEGRAM BOT HANDLERS -----------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "👋 **Diskwala Video Downloader Bot**\n\n"
        "Send me any Diskwala link (e.g. `https://diskwala.com/file/...` or raw ID) "
        "and I will extract and download the video for you."
    )
    await update.message.reply_text(welcome_text, parse_mode="Markdown")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if not text:
        return

    status_msg = await update.message.reply_text("🔍 Extracting video stream from Diskwala...")

    loop = asyncio.get_running_loop()
    meta = await loop.run_in_executor(None, DiskwalaResolver.resolve, text)

    if not meta or not meta.get("stream_url"):
        await status_msg.edit_text(
            "❌ **Unable to find video stream.**\n\n"
            "• Make sure the link is public.\n"
            "• The video might have been removed by Diskwala.\n"
            "• Try sending the full web link instead of just the ID."
        )
        return

    stream_url = meta["stream_url"]
    filename = meta["filename"]
    clean_filename = re.sub(r'[\\/*?:"<>|]', "", filename)
    if not clean_filename.endswith(".mp4"):
        clean_filename += ".mp4"

    file_path = os.path.join(DOWNLOAD_DIR, clean_filename)

    await status_msg.edit_text(f"⏳ Downloading video: `{clean_filename}`\nPlease wait...", parse_mode="Markdown")

    def download_worker():
        headers = {
            "User-Agent": DiskwalaResolver.HEADERS["User-Agent"],
            "Referer": "https://diskwala.com/",
        }
        with requests.get(stream_url, headers=headers, stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(file_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

    try:
        await loop.run_in_executor(None, download_worker)
    except Exception as e:
        logger.error(f"Download error: {e}")
        await status_msg.edit_text(
            f"❌ **Direct download failed.**\n\n"
            f"🔗 **Download directly here:** [Click to Download]({stream_url})",
            parse_mode="Markdown"
        )
        return

    file_size_mb = os.path.getsize(file_path) / (1024 * 1024)

    # Telegram's standard bot upload limit is 50MB
    if file_size_mb > 50:
        await status_msg.edit_text(
            f"⚠️ **File size ({file_size_mb:.2f} MB) exceeds Telegram's 50MB bot upload limit.**\n\n"
            f"🔗 **Direct High-Speed Download:**\n[Click Here to Download Video]({stream_url})",
            parse_mode="Markdown"
        )
        if os.path.exists(file_path):
            os.remove(file_path)
        return

    await status_msg.edit_text("📤 Uploading video to Telegram...")

    try:
        with open(file_path, "rb") as video_file:
            await update.message.reply_video(
                video=video_file,
                filename=clean_filename,
                caption=f"🎬 **{clean_filename}**\n💾 Size: `{file_size_mb:.2f} MB`",
                supports_streaming=True,
                parse_mode="Markdown"
            )
        await status_msg.delete()
    except Exception as e:
        logger.error(f"Upload error: {e}")
        await status_msg.edit_text(
            f"❌ Telegram upload failed.\n\n🔗 **Direct Link:** [Download Video]({stream_url})",
            parse_mode="Markdown"
        )
    finally:
        if os.path.exists(file_path):
            os.remove(file_path)


# ----------------- DUMMY WEB SERVER FOR RENDER KEEP-ALIVE -----------------
async def health_check(request):
    return web.Response(text="Diskwala Bot is live and healthy!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Render HTTP health check server running on port {PORT}")


# ----------------- MAIN RUNNER -----------------
async def main():
    await start_web_server()

    bot_app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", start_command))
    bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    async with bot_app:
        await bot_app.start()
        await bot_app.updater.start_polling()
        logger.info("Bot Polling successfully started.")
        await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())
