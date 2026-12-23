import os
import re
import sys
import json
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

# ----------------- LOGGING CONFIG -----------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# ----------------- ENVIRONMENT VARIABLES -----------------
TELEGRAM_BOT_TOKEN = os.getenv("BOT_TOKEN")
DEFAULT_AUTH_TOKEN = os.getenv("DISKWALA_AUTH_TOKEN", "").strip()
PORT = int(os.getenv("PORT", 10000))

if not TELEGRAM_BOT_TOKEN:
    logger.error("BOT_TOKEN environment variable not set!")
    sys.exit(1)

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# In-memory storage for per-user tokens
USER_TOKENS = {}


# ----------------- REVERSE-ENGINEERED DISKWALA CLIENT -----------------
class DiskwalaEngine:
    """
    Direct replication of:
      - com.diskwalaapp.data.remote.ApiClient (t5.C0528g / t5.C0526e)
      - com.diskwalaapp.download.DownloadManager (com.diskwalaapp.download.a)
    """
    API_V2_ANDROID = "https://api.diskwala.com/api/v2/android/"
    API_V1 = "https://api.diskwala.com/api/v1/"
    APP_VERSION = "28.0"

    @classmethod
    def get_headers(cls, auth_token: str = None) -> dict:
        headers = {
            "X-App-Version": cls.APP_VERSION,
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": f"DiskWala-Android/{cls.APP_VERSION} (Linux; U; Android 13; Build/TP1A.220905.001)",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "Referer": "https://diskwala.com/",
        }
        token = auth_token or DEFAULT_AUTH_TOKEN
        if token:
            clean_token = token.replace("Bearer", "").strip()
            headers["Authorization"] = f"Bearer {clean_token}"
        return headers

    @staticmethod
    def extract_id(url_or_id: str) -> str:
        url_or_id = url_or_id.strip()
        # Extracts ID from formats: /file/<id>, /d/<id>, /share/<id>, /link/<id>, etc.
        match = re.search(r"(?:file|d|share|play|link|e)/([a-zA-Z0-9_\-]+)", url_or_id)
        if match:
            return match.group(1)
        return url_or_id.rstrip("/").split("/")[-1]

    @classmethod
    def resolve_private_stream(cls, raw_input: str, auth_token: str = None) -> dict:
        file_id = cls.extract_id(raw_input)
        headers = cls.get_headers(auth_token)
        has_auth = "Authorization" in headers

        logger.info(f"Resolving Diskwala ID: {file_id} (Authenticated: {has_auth})")

        session = requests.Session()
        session.headers.update(headers)

        payloads = [
            {"id": file_id, "file_id": file_id},
            {"code": file_id, "id": file_id},
            {"slug": file_id, "url": raw_input},
            {"file_id": file_id},
        ]

        v2_endpoints = [
            "file/download",
            "file/details",
            "file/resolve",
            "link/resolve",
            "link/details",
            "stream/get",
        ]

        server_diagnostics = []

        # 1. Try V2 Android Endpoints (Replicating C0526e / perform)
        for endpoint in v2_endpoints:
            url = f"{cls.API_V2_ANDROID}{endpoint}"
            for payload in payloads:
                try:
                    resp = session.post(url, json=payload, timeout=10)
                    if resp.status_code == 200:
                        data = resp.json()
                        stream_info = cls._parse_response(data, file_id)
                        if stream_info:
                            return stream_info

                    diag_text = f"{endpoint} -> HTTP {resp.status_code}"
                    try:
                        err_body = resp.json()
                        detail = err_body.get("detail") or err_body.get("message")
                        if detail:
                            diag_text += f" ({detail})"
                    except Exception:
                        pass
                    server_diagnostics.append(diag_text)

                except requests.RequestException as e:
                    server_diagnostics.append(f"{endpoint} error: {str(e)}")

        # 2. Try V1 Endpoints (Replicating C0525d / getV1)
        v1_endpoints = [
            f"file/details?id={file_id}",
            f"file/get/{file_id}",
            f"file/download?id={file_id}",
        ]
        for ep in v1_endpoints:
            url = f"{cls.API_V1}{ep}"
            try:
                resp = session.get(url, timeout=10)
                if resp.status_code == 200:
                    data = resp.json()
                    stream_info = cls._parse_response(data, file_id)
                    if stream_info:
                        return stream_info
                server_diagnostics.append(f"V1 {ep} -> HTTP {resp.status_code}")
            except requests.RequestException:
                continue

        return {"error": True, "diagnostics": server_diagnostics[:4], "has_token": has_auth}

    @staticmethod
    def _parse_response(data: dict, default_id: str) -> dict:
        """Deep searches response JSON for stream/download URLs."""
        if not isinstance(data, dict):
            return None

        # Check top-level and common sub-keys
        candidates = [
            data.get("stream_url"),
            data.get("download_url"),
            data.get("direct_link"),
            data.get("url"),
            data.get("data", {}).get("stream_url") if isinstance(data.get("data"), dict) else None,
            data.get("data", {}).get("download_url") if isinstance(data.get("data"), dict) else None,
            data.get("file", {}).get("download_url") if isinstance(data.get("file"), dict) else None,
        ]

        filename = (
            data.get("filename")
            or data.get("file_name")
            or data.get("data", {}).get("filename") if isinstance(data.get("data"), dict) else None
            or f"{default_id}.mp4"
        )

        for stream_url in candidates:
            if stream_url and isinstance(stream_url, str) and stream_url.startswith("http"):
                return {"stream_url": stream_url, "filename": filename}

        return None


# ----------------- TELEGRAM BOT HANDLERS -----------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    token_status = "✅ Authenticated" if (user_id in USER_TOKENS or DEFAULT_AUTH_TOKEN) else "❌ No Token Set"

    msg = (
        "🎬 **Diskwala Video Downloader Bot**\n\n"
        f"**Your Status:** {token_status}\n\n"
        "**Commands:**\n"
        "• Send any Diskwala Link or File ID to download.\n"
        "• `/token <YOUR_BEARER_TOKEN>` - Link your Diskwala account for private videos.\n"
        "• `/cleartoken` - Remove your saved token."
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def set_token_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not context.args:
        await update.message.reply_text(
            "⚠️ **Usage:** `/token <YOUR_APP_TOKEN>`\n\n"
            "Paste the Bearer token captured from your Diskwala App or Web session."
        )
        return

    raw_token = context.args[0].replace("Bearer", "").strip()
    USER_TOKENS[user_id] = raw_token

    await update.message.reply_text(
        "✅ **Token Saved Successfully!**\n"
        "The bot will now use this authentication token to resolve your private videos."
    )


async def clear_token_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id in USER_TOKENS:
        del USER_TOKENS[user_id]
        await update.message.reply_text("🗑️ Your account token has been removed.")
    else:
        await update.message.reply_text("ℹ️ No active token was stored.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    user_id = update.effective_user.id
    user_token = USER_TOKENS.get(user_id, DEFAULT_AUTH_TOKEN)

    if not text:
        return

    status_msg = await update.message.reply_text("🔒 Querying Diskwala Android API server...")

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, DiskwalaEngine.resolve_private_stream, text, user_token)

    if not result or result.get("error"):
        diagnostics = result.get("diagnostics", []) if result else []
        has_token = result.get("has_token", False) if result else False

        error_details = "\n".join([f"• `{d}`" for d in diagnostics]) if diagnostics else "• `Endpoint rejected request`"
        auth_note = (
            "💡 **This file is private.** You must provide your account token:\n"
            "👉 Use `/token <YOUR_TOKEN>` and try again."
            if not has_token
            else "⚠️ **Server rejected your token.** The token may be expired or invalid."
        )

        await status_msg.edit_text(
            f"❌ **Failed to resolve Diskwala server stream.**\n\n"
            f"**Server Response:**\n{error_details}\n\n{auth_note}",
            parse_mode="Markdown"
        )
        return

    stream_url = result["stream_url"]
    filename = result["filename"]
    clean_filename = re.sub(r'[\\/*?:"<>|]', "", filename)
    if not clean_filename.endswith(".mp4"):
        clean_filename += ".mp4"

    part_path = os.path.join(DOWNLOAD_DIR, f"{clean_filename}.part")
    final_path = os.path.join(DOWNLOAD_DIR, clean_filename)

    await status_msg.edit_text(f"⏳ Downloading from server: `{clean_filename}`\nPlease wait...", parse_mode="Markdown")

    # Replicating DownloadManager.kt (.part chunked streaming)
    def download_worker():
        headers = DiskwalaEngine.get_headers(user_token)
        with requests.get(stream_url, headers=headers, stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(part_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
        if os.path.exists(final_path):
            os.remove(final_path)
        os.rename(part_path, final_path)

    try:
        await loop.run_in_executor(None, download_worker)
    except Exception as e:
        logger.error(f"Download error: {e}")
        await status_msg.edit_text(
            f"❌ Download failed while streaming from Diskwala server.\n\n"
            f"🔗 **Direct Link:** [Click to Download]({stream_url})",
            parse_mode="Markdown"
        )
        if os.path.exists(part_path):
            os.remove(part_path)
        return

    file_size_mb = os.path.getsize(final_path) / (1024 * 1024)

    # Standard Telegram Bots have a 50MB file upload limit
    if file_size_mb > 50:
        await status_msg.edit_text(
            f"⚠️ **File is ready but too large for Telegram upload ({file_size_mb:.2f} MB)**.\n"
            f"Telegram Bot API limits uploads to 50MB.\n\n"
            f"🔗 **Direct High-Speed Link:** [Download Video Directly]({stream_url})",
            parse_mode="Markdown"
        )
        if os.path.exists(final_path):
            os.remove(final_path)
        return

    await status_msg.edit_text("📤 Uploading video to Telegram...")

    try:
        with open(final_path, "rb") as video_file:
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
            f"❌ Upload failed.\n\n🔗 **Direct Link:** [Download Video]({stream_url})",
            parse_mode="Markdown"
        )
    finally:
        if os.path.exists(final_path):
            os.remove(final_path)


# ----------------- HTTP SERVER FOR RENDER HEALTH CHECK -----------------
async def health_check(request):
    return web.Response(text="Diskwala API Bot is running!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Render health check server active on port {PORT}")


# ----------------- MAIN RUNNER -----------------
async def main():
    await start_web_server()

    bot_app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", start_command))
    bot_app.add_handler(CommandHandler("token", set_token_command))
    bot_app.add_handler(CommandHandler("cleartoken", clear_token_command))
    bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    async with bot_app:
        await bot_app.start()
        await bot_app.updater.start_polling()
        logger.info("Telegram Bot Polling started.")
        await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())
