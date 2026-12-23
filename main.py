import os
import re
import sys
import html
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

# In-memory storage for per-user authentication tokens
USER_TOKENS = {}


# ----------------- DISKWALA CLIENT -----------------
class DiskwalaEngine:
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
            {"code": file_id},
            {"file_id": file_id},
        ]

        # Prioritized endpoints to reduce round-trip latency
        v2_endpoints = [
            "file/details",
            "file/download",
            "file/resolve",
            "link/resolve",
        ]

        server_diagnostics = []

        # 1. Query V2 Android API
        for endpoint in v2_endpoints:
            url = f"{cls.API_V2_ANDROID}{endpoint}"
            for payload in payloads:
                try:
                    resp = session.post(url, json=payload, timeout=8)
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

        # 2. Fallback: Query V1 API
        v1_endpoints = [
            f"file/details?id={file_id}",
            f"file/get/{file_id}",
        ]
        for ep in v1_endpoints:
            url = f"{cls.API_V1}{ep}"
            try:
                resp = session.get(url, timeout=8)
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
        if not isinstance(data, dict):
            return None

        candidates = [
            data.get("stream_url"),
            data.get("download_url"),
            data.get("direct_link"),
            data.get("url"),
            data.get("data", {}).get("stream_url") if isinstance(data.get("data"), dict) else None,
            data.get("data", {}).get("download_url") if isinstance(data.get("data"), dict) else None,
            data.get("file", {}).get("download_url") if isinstance(data.get("file"), dict) else None,
        ]

        raw_filename = (
            data.get("filename")
            or data.get("file_name")
            or (data.get("data", {}).get("filename") if isinstance(data.get("data"), dict) else None)
            or f"{default_id}.mp4"
        )

        for stream_url in candidates:
            if stream_url and isinstance(stream_url, str) and stream_url.startswith("http"):
                return {"stream_url": stream_url, "filename": raw_filename}

        return None


# ----------------- TELEGRAM BOT HANDLERS -----------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    token_status = "✅ Authenticated" if (user_id in USER_TOKENS or DEFAULT_AUTH_TOKEN) else "❌ No Token Set"

    msg = (
        "🎬 <b>Diskwala Video Downloader Bot</b>\n\n"
        f"<b>Account Status:</b> {token_status}\n\n"
        "<b>Commands:</b>\n"
        "• Send any Diskwala link or File ID to process.\n"
        "• <code>/token &lt;YOUR_TOKEN&gt;</code> - Link your account token.\n"
        "• <code>/cleartoken</code> - Clear your stored token."
    )
    await update.message.reply_text(msg, parse_mode="HTML")


async def set_token_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not context.args:
        await update.message.reply_text(
            "⚠️ <b>Usage:</b> <code>/token &lt;YOUR_BEARER_TOKEN&gt;</code>\n\n"
            "Paste the authorization token from your session.",
            parse_mode="HTML"
        )
        return

    raw_token = context.args[0].replace("Bearer", "").strip()
    USER_TOKENS[user_id] = raw_token

    await update.message.reply_text(
        
