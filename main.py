import os
import re
import sys
import time
import asyncio
import logging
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

# ----------------- CONFIGURATION -----------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("BOT_TOKEN")
DISKWALA_AUTH_TOKEN = os.getenv("DISKWALA_AUTH_TOKEN", None) # Optional Bearer token
PORT = int(os.getenv("PORT", 8080))

if not TELEGRAM_BOT_TOKEN:
    logger.error("BOT_TOKEN environment variable not set!")
    sys.exit(1)

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


# ----------------- DISKWALA CLIENT -----------------
class DiskwalaAPI:
    API_V2_BASE = "https://api.diskwala.com/api/v2/android/"
    API_V1_BASE = "https://api.diskwala.com/api/v1/"
    APP_VERSION = "28.0"

    @classmethod
    def get_headers(cls):
        headers = {
            "X-App-Version": cls.APP_VERSION,
            "Accept-Language": "en-US",
            "User-Agent": f"DiskWala-Android/{cls.APP_VERSION}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        }
        if DISKWALA_AUTH_TOKEN:
            headers["Authorization"] = f"Bearer {DISKWALA_AUTH_TOKEN}"
        return headers

    @staticmethod
    def extract_file_id(url_or_id: str) -> str:
        url_or_id = url_or_id.strip()
        match = re.search(r"(?:file|d|share)/([a-zA-Z0-9_\-]+)", url_or_id)
        if match:
            return match.group(1)
        return url_or_id.rstrip("/").split("/")[-1]

    @classmethod
    def resolve_stream(cls, file_id: str) -> dict:
        headers = cls.get_headers()
        endpoints = [
            (f"{cls.API_V2_BASE}file/resolve", "POST", {"file_id": file_id, "id": file_id}),
            (f"{cls.API_V2_BASE}file/details", "POST", {"id": file_id}),
            (f"{cls.API_V2_BASE}stream/get", "POST", {"file_id": file_id}),
            (f"{cls.API_V1_BASE}file/get/{file_id}", "GET", None),
        ]

        for url, method, payload in endpoints:
            try:
                if method == "POST":
                    resp = requests.post(url, headers=headers, json=payload, timeout=10)
                else:
                    resp = requests.get(url, headers=headers, timeout=10)

                if resp.status_code == 200:
                    data = resp.json()
                    stream_url = (
                        data.get("stream_url")
                        or data.get("download_url")
                        or data.get("url")
                        or data.get("data", {}).get("stream_url")
                        or data.get("data", {}).get("download_url")
                    )
                    filename = (
                        data.get("filename")
                        or data.get("file_name")
                        or data.get("data", {}).get("filename")
                        or f"{file_id}.mp4"
                    )

                    if stream_url:
                        return {"stream_url": stream_url, "filename": filename}
            except Exception as e:
                logger.warning(f"Error querying {url}: {e}")
                continue
        return {}


# ----------------- TELEGRAM BOT HANDLERS -----------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "👋 **Welcome to Diskwala Video Downloader Bot!**\n\n"
        "Send me any Diskwala video link or File ID, and I will download it directly "
        "from the server and send it back to you."
    )
    await update.message.reply_text(welcome_text, parse_mode="Markdown")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if not text:
        return

    status_msg = await update.message.reply_text("🔍 Resolving video details from Diskwala...")

    file_id = DiskwalaAPI.extract_file_id(text)
    
    # Run network I/O in threadpool to prevent blocking the async event loop
    loop = asyncio.get_event_loop()
    meta = await loop.run_in_executor(None, DiskwalaAPI.resolve_stream, file_id)

    if not meta or not meta.get("stream_url"):
        await status_msg.edit_text(
            "❌ **Failed to resolve stream.**\n"
            "The link might be private, deleted, or require signature authentication."
        )
        return

    stream_url = meta["stream_url"]
    filename = meta["filename"]
    # Sanitize filename
    clean_filename = re.sub(r'[\\/*?:"<>|]', "", filename)
    file_path = os.path.join(DOWNLOAD_DIR, clean_filename)

    await status_msg.edit_text(f"⏳ Downloading: `{clean_filename}`\nPlease wait...", parse_mode="Markdown")

    # Download file stream
    def download_worker():
        headers = DiskwalaAPI.get_headers()
        with requests.get(stream_url, headers=headers, stream=True, timeout=20) as r:
            r.raise_for_status()
            with open(file_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

    try:
        await loop.run_in_executor(None, download_worker)
    except Exception as e:
        logger.error(f"Download failed: {e}")
        await status_msg.edit_text("❌ Download failed while streaming from server.")
        return

    file_size_mb = os.path.getsize(file_path) / (1024 * 1024)

    # Standard Telegram Bots have a 50MB upload limit via Bot API
    if file_size_mb > 50:
        await status_msg.edit_text(
            f"⚠️ **File is too large ({file_size_mb:.2f} MB)**.\n"
            f"Telegram Bot API limits file uploads to 50MB.\n\n"
            f"🔗 **Direct Link:** [Click to Download]({stream_url})",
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
                caption=f"🎬 **{clean_filename}**",
                supports_streaming=True,
                parse_mode="Markdown"
            )
        await status_msg.delete()
    except Exception as e:
        logger.error(f"Upload failed: {e}")
        await status_msg.edit_text("❌ Failed to upload the video file to Telegram.")
    finally:
        # Cleanup file from Render ephemeral disk
        if os.path.exists(file_path):
            os.remove(file_path)


# ----------------- HTTP SERVER FOR RENDER -----------------
async def health_check(request):
    return web.Response(text="Bot is running!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Render HTTP dummy health check server listening on port {PORT}")


# ----------------- MAIN RUNNER -----------------
async def main():
    # 1. Start Render HTTP keep-alive server
    await start_web_server()

    # 2. Build Telegram Bot
    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    # 3. Start Long Polling
    logger.info("Starting Telegram Bot Polling...")
    await application.initialize()
    await application.start()
    await application.updater.start_polling()

    # Keep loop running
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(main())
