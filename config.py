import os


def _ids(raw: str) -> list[int]:
    return [int(x) for x in raw.replace(" ", "").split(",") if x]


# ── Telegram ──
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMINS = _ids(os.environ.get("ADMINS") or os.environ.get("ADMIN_ID", ""))
SOURCE_CHANNELS = _ids(os.environ.get("SOURCE_CHANNELS", ""))
POST_CHANNEL = int(os.environ["POST_CHANNEL"]) if os.environ.get("POST_CHANNEL") else None

# ── Database / TMDB ──
MONGO_URI = os.environ["MONGO_URI"]
DB_NAME = os.environ.get("DB_NAME", "moviebot")
TMDB_API_KEY = os.environ["TMDB_API_KEY"]  # v3 key

# ── Misc ──
DEFAULT_QUALITY = os.environ.get("DEFAULT_QUALITY", "HDRip")
PORT = int(os.environ.get("PORT", 8000))
# join-request approvals: start rate/s, max rate/s (adapts: climbs while OK, halves on FloodWait), parallel workers
APPROVE_RATE = float(os.environ.get("APPROVE_RATE", 50))
APPROVE_MAX_RATE = float(os.environ.get("APPROVE_MAX_RATE", 200))
APPROVE_WORKERS = int(os.environ.get("APPROVE_WORKERS", 50))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# ── Auto caption (MediaInfo) ──
AUTO_CAPTION = os.environ.get("AUTO_CAPTION", "true").lower() == "true"
FULL_DOWNLOAD_LIMIT_MB = int(os.environ.get("FULL_DOWNLOAD_LIMIT_MB", 1024))  # fallback if header scan fails
FULL_DOWNLOAD_TIMEOUT = int(os.environ.get("FULL_DOWNLOAD_TIMEOUT", 300))

CAPTION_TEMPLATE = os.environ.get(
    "CAPTION_TEMPLATE",
    "<b>{title}</b>\n\n"
    "🎬 <b>{video_line}</b> | ⏳ <b>{duration}</b>\n"
    "🔊 <b>{audio}</b>\n"
    "💬 <b>{subtitle}</b>",
)

# ── Inline buttons added to every file sent to a movie channel ──
BUTTONS = [
    [("🎬 Movie Group", "https://t.me/+oPHDpmdBehk0OGM9"),
     ("📢 OTT Release", "https://t.me/Mn_OTT_Updates/10")],
    [("📺 Our All Channels", "https://t.me/MnMoviesLinks/4")],
]

# ── Channel description (about) – Telegram limit is 255 characters ──
_FOOT = "\n\n⬇️ 𝐂𝐋𝐈𝐂𝐊 𝐑𝐄𝐐𝐔𝐄𝐒𝐓 𝐉𝐎𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 ⬇️"
# before the first file is uploaded
DESC_WAITING = os.environ.get("DESC_WAITING") or (
    "മൂവി കിട്ടാൻ താഴെ 𝑹𝑬𝑸𝑼𝑬𝑺𝑻 𝑻𝑶 𝑱𝑶𝑰𝑵 𝑪𝑯𝑨𝑵𝑵𝑬𝑳 ബട്ടൺ ക്ലിക്ക് ചെയ്യുക. "
    "മൂവി ഇറങ്ങിയാൽ മാത്രമേ റിക്വസ്റ്റ് അക്‌സെപ്റ്റ് ആകൂ. ആയില്ലെങ്കിൽ മൂവി ഇറങ്ങിയിട്ടില്ല എന്നർഥം..!!!" + _FOOT
)
# after the movie is uploaded
DESC_LIVE = os.environ.get("DESC_LIVE") or (
    "മൂവി കിട്ടാൻ താഴെ കാണുന്ന 𝑹𝑬𝑸𝑼𝑬𝑺𝑻 𝑻𝑶 𝑱𝑶𝑰𝑵 𝑪𝑯𝑨𝑵𝑵𝑬𝑳 എന്ന ബട്ടണിൽ ക്ലിക്ക് ചെയ്യുക. "
    "മൂവി ഇപ്പോൾ അപ്‌ലോഡ് ചെയ്തിട്ടുണ്ട്..!!!" + _FOOT
)
