"""
Configuration — loads secrets from environment variables (set in Render dashboard).
"""
import os
import json

# ── Telegram ──
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

# ── Groq LLM ──
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
LLM_MODEL = "llama-3.3-70b-versatile"

# ── Google Sheets ──
SHEET_URL = os.environ.get(
    "SHEET_URL",
    "https://docs.google.com/spreadsheets/d/1LsKYtOMJ-iU7z1wY8CKNktax1--mD7386nHmbp8HPjs/edit",
)

# Service-account credentials stored as a JSON string in the env var
_creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON", "")
GOOGLE_CREDENTIALS_INFO: dict = json.loads(_creds_json) if _creds_json else {}

# ── Webhook ──
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "")  # Render sets this automatically
WEBHOOK_PATH = "/webhook"
PORT = int(os.environ.get("PORT", 10000))
