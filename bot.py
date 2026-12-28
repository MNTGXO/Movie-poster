import asyncio
import difflib
import html
import logging
import os
import re
import tempfile
import time

from aiohttp import ClientSession, web
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters, idle, raw
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup as Markup
from pyrogram.types import InputMediaPhoto

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("moviebot")

from config import (  # noqa: E402
    API_ID, API_HASH, BOT_TOKEN, MONGO_URI, DB_NAME, TMDB_API_KEY, ADMINS, POST_CHANNEL,
    DEFAULT_QUALITY, PORT, AUTO_CAPTION, BUTTONS, LOG_LEVEL, APPROVE_RATE, APPROVE_MAX_RATE, APPROVE_WORKERS, DESC_WAITING, DESC_LIVE,
)
from config import SOURCE_CHANNELS as ENV_SOURCES  # noqa: E402
from mediainfo import build_caption  # noqa: E402

BUTTON_MARKUP = Markup([[Btn(text, url=url) for text, url in row] for row in BUTTONS])

TMDB = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/w780"

app = Client(
    "moviebot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,  # no session file needed on Koyeb's ephemeral disk
    parse_mode=ParseMode.HTML,
)
db = AsyncIOMotorClient(MONGO_URI)[DB_NAME]
_http: ClientSession | None = None


def http() -> ClientSession:
    global _http
    if _http is None or _http.closed:
        _http = ClientSession()
    return _http


def esc(s) -> str:
    return html.escape(str(s or ""))


# ───────────────────────── TMDB ─────────────────────────
async def tmdb(path: str, **params):
    params["api_key"] = TMDB_API_KEY
    async with http().get(TMDB + path, params=params) as r:
        r.raise_for_status()
        return await r.json()


async def download(url: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    async with http().get(url) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            f.write(await r.read())
    return path


# ───────────────────────── Smart name detection ─────────────────────────
JUNK = {
    "480p", "540p", "576p", "720p", "1080p", "1440p", "2160p", "4k", "uhd", "hdrip", "webrip", "web", "dl",
    "webdl", "bluray", "brrip", "bdrip", "dvdrip", "dvdscr", "hdtc", "hdts", "hdcam", "camrip", "cam", "predvd",
    "pre", "hevc", "x264", "x265", "h264", "h265", "avc", "10bit", "aac", "ac3", "dd", "ddp", "ddp5", "dd5",
    "atmos", "esub", "esubs", "msub", "sub", "subs", "hq", "hdr", "proper", "repack", "amzn", "nf", "zee5", "z5",
    "hotstar", "sonyliv", "jio", "dual", "audio", "multi", "org", "malayalam", "tamil", "telugu", "hindi",
    "kannada", "english", "mal", "tam", "tel", "hin", "mkv", "mp4", "full", "movie", "true", "clean",
}
YEAR = re.compile(r"^(19|20)\d{2}$")
QUALITIES = {
    "hdrip": "HDRip", "webrip": "WEBRip", "web-dl": "WEB-DL", "webdl": "WEB-DL", "bluray": "BluRay",
    "brrip": "BRRip", "dvdrip": "DVDRip", "hdtc": "HDTC", "predvd": "PreDVD", "hdcam": "HDCAM",
    "camrip": "CAMRip", "480p": "480p", "720p": "720p", "1080p": "1080p", "4k": "4K",
}


def parse_name(text: str):
    """'@ch - Bandra.2026.720p.HDRip.mkv' / 'Bandra (2026)' -> ('bandra', 2026)"""
    if not text:
        return "", None
    text = re.sub(r"\.(mkv|mp4|avi|webm|mov|m4v|zip|rar)\s*$", "", text, flags=re.I)
    text = re.sub(r"^\s*(\[[^\]]*\]\s*)+", "", text)          # leading [tags]
    text = re.sub(r"^\s*(https?://)?www\.\S+\s*[-–|:]*\s*", "", text, flags=re.I)  # leading site
    text = re.sub(r"@\w+", " ", text)                           # @handles
    text = text.lower().replace("&", " and ")
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[\[\]\(\)\{\}._\-+,:;|~!]", " ", text)
    tokens = text.split()
    if not tokens:
        return "", None

    year_idx = next((i for i, t in enumerate(tokens) if i > 0 and YEAR.match(t)), None)
    if year_idx is not None:
        title_tokens, year = tokens[:year_idx], int(tokens[year_idx])
    else:
        year = None
        cut = next((i for i, t in enumerate(tokens) if i > 0 and t in JUNK), len(tokens))
        title_tokens = tokens[:cut]
    norm = "".join(re.sub(r"[^a-z0-9]", "", t) for t in title_tokens)
    return norm, year


def title_variants(*titles) -> set:
    """'Ramayana: Rise of a Legend' -> {'ramayanariseofalegend', 'ramayana'}"""
    out = set()
    for t in titles:
        if not t:
            continue
        full = parse_name(t)[0]
        if full:
            out.add(full)
        head = re.split(r"\s*[:–—]\s*|\s+-\s+", t, maxsplit=1)[0]  # text before the subtitle
        h = parse_name(head)[0]
        if len(h) >= 4:
            out.add(h)
    return out


def best_match(movies: list, norm: str, year):
    best, best_score = None, 0.0
    for m in movies:
        if year and m.get("year") and year != m["year"]:
            continue
        keys = set(m.get("keys", [])) | title_variants(m["title"]) | set(m.get("aliases", []))
        for key in keys:
            if not key:
                continue
            score = 1.0 if key == norm else difflib.SequenceMatcher(None, key, norm).ratio()
            need = 0.9 if year else 0.96  # be stricter when the file has no year
            if score >= need and score > best_score:
                best, best_score = m, score
    return best


# ───────────────────────── Filters ─────────────────────────
async def _is_source(_, __, m):
    if not (m.document or m.video):
        return False
    if m.chat.type == ChatType.PRIVATE:
        return bool(m.from_user and m.from_user.id in ADMINS)
    if m.chat.id in ENV_SOURCES:
        return True
    return await db.sources.count_documents({"_id": m.chat.id}, limit=1) > 0


async def _awaiting(_, __, m):
    if not m.from_user or m.document or m.video:
        return False
    if m.text and m.text.startswith("/"):
        return False
    return await db.sessions.count_documents({"_id": m.from_user.id, "state": "await_channel"}, limit=1) > 0


is_source = filters.create(_is_source)
awaiting = filters.create(_awaiting)
admin = filters.user(ADMINS)


# ───────────────────────── Helpers ─────────────────────────
def render(sess):
    i, results = sess["page"], sess["results"]
    r = results[i]
    cap = (
        f"<b>{esc(r['title'])}</b> ({r['year'] or 'N/A'})\n"
        f"⭐ {r['rating']:.1f}  •  {i + 1}/{len(results)}\n\n"
        f"{esc(r['overview'][:350])}"
    )
    nav = []
    if i > 0:
        nav.append(Btn("⬅️ Prev", callback_data=f"mv:pg:{i - 1}"))
    if i < len(results) - 1:
        nav.append(Btn("Next ➡️", callback_data=f"mv:pg:{i + 1}"))
    rows = [nav] if nav else []
    rows.append([Btn("✅ Select", callback_data=f"mv:sel:{i}")])
    rows.append([Btn("❌ Cancel", callback_data="mv:x")])
    return IMG + r["poster"], cap, Markup(rows)


def post_caption(m: dict) -> str:
    return (
        f"🎬 Title : {esc(m['title'])}\n"
        f"📅 Year : {m['year'] or 'N/A'}\n"
        f"🔊 Language : {esc(m['language'])}\n"
        f"🎞 Quality : <b>{esc(m['quality'])}</b>"
    )


def post_markup(m: dict) -> Markup:
    return Markup([[Btn("📥 DOWNLOAD NOW 📥", url=m["invite_link"])]])


async def resolve_chat(c: Client, m, text: str | None = None):
    """Forwarded msg from channel / numeric id / t.me link / @username -> Chat"""
    fc = getattr(m, "forward_from_chat", None) or getattr(getattr(m, "forward_origin", None), "chat", None)
    if fc:
        return await c.get_chat(fc.id)
    t = (text if text is not None else (m.text or "")).strip()
    if not t:
        return None
    if re.fullmatch(r"-?\d+", t):
        ref = int(t) if t.startswith("-") else int("-100" + t)
    elif (mm := re.search(r"t\.me/c/(\d+)", t)):
        ref = int("-100" + mm.group(1))
    elif (mm := re.search(r"t\.me/([A-Za-z0-9_]{4,})", t)) and mm.group(1) not in ("joinchat", "c"):
        ref = "@" + mm.group(1)
    elif t.startswith("@"):
        ref = t
    else:
        return None
    return await c.get_chat(ref)


# ───────────────────────── Commands ─────────────────────────
@app.on_message(filters.command(["start", "help"]) & filters.private)
async def start(_, m):
    if m.from_user.id not in ADMINS:
        log.info("ignored /start from non-admin %s", m.from_user.id)
        if not ADMINS:  # bootstrap: nobody configured yet, so show the ID to whoever is setting up
            await m.reply(f"Your ID: <code>{m.from_user.id}</code>\nSet it as <code>ADMINS</code> and redeploy.")
        return
    await m.reply(
        "<b>Admin commands</b>\n"
        "/link <code>Bandra 2026</code> [quality] – link a movie to a channel\n"
        "/addsource <code>id|link</code> – add a source channel (or reply to a forwarded msg)\n"
        "/delsource <code>id</code> – remove a source channel\n"
        "/sources – list source channels\n"
        "/movies – list linked movies\n"
        "/delmovie <code>tmdb_id</code> – unlink a movie\n"
        "/alias <code>tmdb_id name</code> – extra file name for a movie\n"
        "/approve <code>tmdb_id</code> – approve pending join requests now\n"
        "/skip – set words; files containing them are not sent (e.g. <code>[Fn]</code>)\n"
        "/skips – list skip words, /unskip <code>word|all</code> – remove\n"
        "/allow – words that are never skipped (e.g. <code>mntgx</code>), /allows, /unallow\n"
        "/refreshdesc – re-apply the channel description to all linked channels\n\n"
        "Send files to this chat or post them in a source channel – the bot routes them automatically."
    )


@app.on_message(filters.command("id"))
async def my_id(_, m):
    if m.from_user and (m.from_user.id in ADMINS or not ADMINS):  # regular users get no reply
        await m.reply(f"Your ID: <code>{m.from_user.id}</code>\nChat ID: <code>{m.chat.id}</code>")


ADMIN_CMDS = ["link", "addsource", "delsource", "sources", "movies", "delmovie", "alias", "approve", "skip", "skips", "unskip", "allow", "allows", "unallow", "refreshdesc", "cancel"]


@app.on_message(filters.command(ADMIN_CMDS) & ~admin)
async def not_admin(_, m):
    log.info("ignored admin command from non-admin %s", m.from_user.id if m.from_user else "?")  # silent


@app.on_message(filters.command("link") & admin)
async def link_cmd(c, m):
    args = m.command[1:]
    if not args:
        return await m.reply("Usage: <code>/link Bandra 2026</code>  (optional quality at the end, e.g. <code>HDRip</code>)")
    quality = DEFAULT_QUALITY
    if args[-1].lower() in QUALITIES:
        quality = QUALITIES[args.pop().lower()]
    year = None
    if len(args) > 1 and YEAR.match(args[-1].strip("()")):
        year = args.pop().strip("()")
    query = " ".join(args)

    try:
        data = await tmdb("/search/movie", query=query, **({"year": year} if year else {}))
        if not data["results"] and year:
            data = await tmdb("/search/movie", query=query)
    except Exception as e:
        return await m.reply(f"❌ TMDB error: <code>{esc(e)}</code>")

    results = [
        {
            "id": r["id"],
            "title": r["title"],
            "original_title": r.get("original_title") or r["title"],
            "year": int(r["release_date"][:4]) if r.get("release_date") else None,
            "poster": r["poster_path"],
            "overview": r.get("overview") or "No overview.",
            "rating": r.get("vote_average") or 0,
            "lang": r.get("original_language"),
        }
        for r in data["results"][:20]
        if r.get("poster_path")
    ]
    if not results:
        return await m.reply("❌ No results (with poster) found on TMDB.")

    sess = {"_id": m.from_user.id, "results": results, "page": 0, "quality": quality, "state": "choose"}
    await db.sessions.replace_one({"_id": sess["_id"]}, sess, upsert=True)
    photo, cap, mk = render(sess)
    await m.reply_photo(photo, caption=cap, reply_markup=mk)


@app.on_callback_query(filters.regex(r"^mv:") & admin)
async def cb(c, q):
    parts = q.data.split(":")
    act = parts[1]
    uid = q.from_user.id
    if act == "x":
        await db.sessions.delete_one({"_id": uid})
        await q.message.delete()
        return
    sess = await db.sessions.find_one({"_id": uid})
    if not sess:
        return await q.answer("Session expired – run /link again.", show_alert=True)

    if act == "pg":
        sess["page"] = int(parts[2])
        await db.sessions.update_one({"_id": uid}, {"$set": {"page": sess["page"]}})
        photo, cap, mk = render(sess)
        try:
            await q.message.edit_media(InputMediaPhoto(photo, caption=cap), reply_markup=mk)
        except MessageNotModified:
            pass
        await q.answer()
    elif act == "sel":
        i = int(parts[2])
        await db.sessions.update_one({"_id": uid}, {"$set": {"chosen": i, "state": "await_channel"}})
        r = sess["results"][i]
        await q.message.edit_caption(
            f"✅ Selected: <b>{esc(r['title'])}</b> ({r['year']})\n\n"
            "Now <b>forward any message</b> from the movie channel, or send its <b>link / @username / ID</b>.\n"
            "The bot must be an admin there (change info + invite users).",
            reply_markup=Markup([[Btn("❌ Cancel", callback_data="mv:x")]]),
        )
        await q.answer()


@app.on_message(filters.private & admin & awaiting)
async def channel_input(c, m):
    uid = m.from_user.id
    sess = await db.sessions.find_one({"_id": uid})
    r = sess["results"][sess["chosen"]]

    try:
        chat = await resolve_chat(c, m)
    except Exception as e:
        return await m.reply(f"❌ Can't access that chat: <code>{esc(e)}</code>\nMake sure the bot is added as admin.")
    if chat is None:
        return await m.reply("Send a forwarded channel message, a channel link, @username or numeric ID.")
    if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP):
        return await m.reply("❌ That's not a channel/group.")
    try:
        me = await c.get_chat_member(chat.id, "me")
        if me.status != ChatMemberStatus.ADMINISTRATOR:
            raise ValueError("not admin")
    except Exception:
        return await m.reply("❌ Make the bot an admin in that channel first, then send it again.")

    wait = await m.reply("⏳ Setting up…")
    notes = []

    try:
        details = await tmdb(f"/movie/{r['id']}")
        langs = details.get("spoken_languages") or []
        language = next((l["english_name"] for l in langs if l["iso_639_1"] == r["lang"]), None) \
            or (langs[0]["english_name"] if langs else (r["lang"] or "N/A").upper())
    except Exception:
        language = (r["lang"] or "N/A").upper()

    # channel title
    try:
        await c.set_chat_title(chat.id, f"{r['title']} ({r['year']})" if r["year"] else r["title"])
    except Exception as e:
        notes.append(f"⚠️ Title not changed: {esc(e)}")

    # channel photo
    path = None
    try:
        path = await download(IMG + r["poster"])
        await c.set_chat_photo(chat.id, photo=path)
    except Exception as e:
        notes.append(f"⚠️ Photo not changed: {esc(e)}")
    finally:
        if path and os.path.exists(path):
            os.remove(path)

    # join-request invite link (reuse if this channel already has one)
    old = await db.movies.find_one({"channel_id": chat.id})
    invite = old["invite_link"] if old else None
    if not invite:
        try:
            il = await c.create_chat_invite_link(chat.id, name="Movie Request", creates_join_request=True)
            invite = il.invite_link
        except Exception as e:
            await wait.edit_text(f"❌ Couldn't create invite link: <code>{esc(e)}</code>")
            return

    movie = {
        "_id": r["id"],
        "title": r["title"],
        "year": r["year"],
        "keys": list(title_variants(r["title"], r["original_title"])),
        "channel_id": chat.id,
        "invite_link": invite,
        "poster": IMG + r["poster"],
        "language": language,
        "quality": sess["quality"],
        "live": bool(old and old["_id"] == r["id"] and old.get("live")),
    }
    if old and old["_id"] != r["id"]:
        await db.movies.delete_one({"_id": old["_id"]})  # channel re-linked to a different movie
    await db.movies.replace_one({"_id": r["id"]}, movie, upsert=True)
    if derr := await set_description(c, chat.id, movie["live"]):
        notes.append(f"⚠️ Description not changed: {esc(derr)}")
    await db.sessions.delete_one({"_id": uid})

    try:  # preview for the admin; the public post is sent when the first file arrives
        await c.send_photo(m.chat.id, movie["poster"], caption=post_caption(movie), reply_markup=post_markup(movie))
    except Exception as e:
        notes.append(f"⚠️ Couldn't send preview: {esc(e)}")
    if not movie["live"]:
        notes.append("⏳ Join requests are saved now. When the first matching file is sent, they are all approved, "
                     "new requests are auto-approved, and the post goes to the post channel.")
    await wait.edit_text(
        f"✅ Linked <b>{esc(movie['title'])}</b> → <code>{chat.id}</code>\n" + "\n".join(notes)
    )


# ───────────── Source channel management ─────────────
@app.on_message(filters.command("addsource") & admin)
async def addsource(c, m):
    arg = m.command[1] if len(m.command) > 1 else None
    try:
        chat = await resolve_chat(c, m.reply_to_message, arg) if m.reply_to_message and not arg \
            else await resolve_chat(c, m, arg)
    except Exception as e:
        return await m.reply(f"❌ <code>{esc(e)}</code>")
    if not chat:
        return await m.reply("Usage: <code>/addsource -100123…</code> or reply to a forwarded channel message.")
    await db.sources.replace_one({"_id": chat.id}, {"_id": chat.id, "title": chat.title}, upsert=True)
    await m.reply(f"✅ Source added: <b>{esc(chat.title)}</b> (<code>{chat.id}</code>)")


@app.on_message(filters.command("delsource") & admin)
async def delsource(c, m):
    if len(m.command) < 2:
        return await m.reply("Usage: <code>/delsource -100123…</code>")
    res = await db.sources.delete_one({"_id": int(m.command[1])})
    await m.reply("🗑 Removed." if res.deleted_count else "Not found.")


@app.on_message(filters.command("sources") & admin)
async def sources(c, m):
    docs = await db.sources.find().to_list(None)
    lines = [f"• {esc(d.get('title'))} <code>{d['_id']}</code>" for d in docs]
    lines += [f"• (env) <code>{i}</code>" for i in ENV_SOURCES]
    await m.reply("\n".join(lines) or "No source channels yet.")


@app.on_message(filters.command("movies") & admin)
async def movies_cmd(c, m):
    docs = await db.movies.find().to_list(None)
    lines = [f"• {'🟢' if d.get('live') else '⏳'} <b>{esc(d['title'])}</b> ({d['year']}) → <code>{d['channel_id']}</code>  [id <code>{d['_id']}</code>]" for d in docs]
    await m.reply("\n".join(lines)[:4000] or "No movies linked yet.")


@app.on_message(filters.command("delmovie") & admin)
async def delmovie(c, m):
    if len(m.command) < 2 or not m.command[1].isdigit():
        return await m.reply("Usage: <code>/delmovie tmdb_id</code>")
    doc = await db.movies.find_one({"_id": int(m.command[1])})
    if not doc:
        return await m.reply("Not found.")
    await db.movies.delete_one({"_id": doc["_id"]})
    await db.requests.delete_many({"chat_id": doc["channel_id"]})
    await m.reply("🗑 Unlinked.")


# ───────────────────────── Skip words ─────────────────────────
def split_words(text: str) -> list[str]:
    """One word per line or comma separated; spaces inside a word are kept."""
    return [w.strip().lower() for w in re.split(r"[\n,]+", text or "") if w.strip()]


async def get_skips() -> list[str]:
    doc = await db.settings.find_one({"_id": "skips"})
    return doc.get("words", []) if doc else []


async def add_skips(words: list[str]):
    await db.settings.update_one({"_id": "skips"}, {"$addToSet": {"words": {"$each": words}}}, upsert=True)


async def _awaiting_skip(_, __, m):
    if not m.from_user or not m.text or m.text.startswith("/"):
        return False
    return await db.states.count_documents({"_id": m.from_user.id, "state": {"$in": ["await_skip", "await_allow"]}}, limit=1) > 0


awaiting_skip = filters.create(_awaiting_skip)


@app.on_message(filters.command("skip") & admin)
async def skip_cmd(c, m):
    parts = (m.text or "").split(None, 1)
    if len(parts) > 1:  # /skip [Fn], [XYZ]
        words = split_words(parts[1])
        await add_skips(words)
        return await m.reply("⏭ Skipping files containing:\n" + "\n".join(f"• <code>{esc(w)}</code>" for w in words))
    await db.states.replace_one({"_id": m.from_user.id}, {"_id": m.from_user.id, "state": "await_skip"}, upsert=True)
    await m.reply(
        "Send the words to skip – one per line or separated by commas (case doesn't matter), e.g.\n"
        "<code>[Fn]\n[XYZ]</code>\n\nFiles whose name or caption contains any of them won't be sent. /cancel to abort."
    )


async def get_allows() -> list[str]:
    doc = await db.settings.find_one({"_id": "allows"})
    return doc.get("words", []) if doc else []


async def add_allows(words: list[str]):
    await db.settings.update_one({"_id": "allows"}, {"$addToSet": {"words": {"$each": words}}}, upsert=True)


@app.on_message(filters.private & admin & awaiting_skip)
async def skip_words_input(c, m):
    words = split_words(m.text)
    st = await db.states.find_one_and_delete({"_id": m.from_user.id})
    if not words:
        return await m.reply("❌ No words received.")
    lines = "\n".join(f"• <code>{esc(w)}</code>" for w in words)
    if st and st.get("state") == "await_allow":
        await add_allows(words)
        await m.reply("✅ Files containing these are always sent, even if a skip word matches:\n" + lines)
    else:
        await add_skips(words)
        await m.reply("⏭ Skipping files containing:\n" + lines)


@app.on_message(filters.command("allow") & admin)
async def allow_cmd(c, m):
    parts = (m.text or "").split(None, 1)
    if len(parts) > 1:  # /allow mntgx
        words = split_words(parts[1])
        await add_allows(words)
        return await m.reply("✅ Always sent (even if a skip word matches):\n" + "\n".join(f"• <code>{esc(w)}</code>" for w in words))
    await db.states.replace_one({"_id": m.from_user.id}, {"_id": m.from_user.id, "state": "await_allow"}, upsert=True)
    await m.reply(
        "Send the words that must <b>never</b> be skipped – one per line or comma separated, e.g.\n"
        "<code>mntgx</code>\n\nA file containing any of them is sent even if it also matches a skip word. /cancel to abort."
    )


@app.on_message(filters.command("allows") & admin)
async def allows_cmd(c, m):
    words = await get_allows()
    await m.reply("✅ <b>Allow words</b>\n" + "\n".join(f"• <code>{esc(w)}</code>" for w in words) if words
                  else "No allow words set. Use /allow")


@app.on_message(filters.command("unallow") & admin)
async def unallow_cmd(c, m):
    parts = (m.text or "").split(None, 1)
    if len(parts) < 2:
        return await m.reply("Usage: <code>/unallow mntgx</code> or <code>/unallow all</code>")
    if parts[1].strip().lower() == "all":
        await db.settings.delete_one({"_id": "allows"})
        return await m.reply("🗑 All allow words removed.")
    words = split_words(parts[1])
    await db.settings.update_one({"_id": "allows"}, {"$pull": {"words": {"$in": words}}})
    await m.reply("🗑 Removed: " + ", ".join(f"<code>{esc(w)}</code>" for w in words))


@app.on_message(filters.command("skips") & admin)
async def skips_cmd(c, m):
    words = await get_skips()
    await m.reply("⏭ <b>Skip words</b>\n" + "\n".join(f"• <code>{esc(w)}</code>" for w in words) if words
                  else "No skip words set. Use /skip")


@app.on_message(filters.command("unskip") & admin)
async def unskip_cmd(c, m):
    parts = (m.text or "").split(None, 1)
    if len(parts) < 2:
        return await m.reply("Usage: <code>/unskip [Fn]</code> or <code>/unskip all</code>")
    if parts[1].strip().lower() == "all":
        await db.settings.delete_one({"_id": "skips"})
        return await m.reply("🗑 All skip words removed.")
    words = split_words(parts[1])
    await db.settings.update_one({"_id": "skips"}, {"$pull": {"words": {"$in": words}}})
    await m.reply("🗑 Removed: " + ", ".join(f"<code>{esc(w)}</code>" for w in words))


@app.on_message(filters.command("cancel") & admin)
async def cancel_cmd(c, m):
    await db.states.delete_one({"_id": m.from_user.id})
    await m.reply("Cancelled.")


@app.on_message(filters.command("alias") & admin)
async def alias_cmd(c, m):
    if len(m.command) < 3 or not m.command[1].isdigit():
        return await m.reply("Usage: <code>/alias tmdb_id Ramayana</code> – extra name that files may use")
    key = parse_name(" ".join(m.command[2:]))[0]
    if not key:
        return await m.reply("❌ Invalid name.")
    res = await db.movies.update_one({"_id": int(m.command[1])}, {"$addToSet": {"aliases": key}})
    await m.reply(f"✅ Alias <code>{esc(key)}</code> added." if res.matched_count else "Not found.")


# ───────────────────────── Join requests ─────────────────────────
_tasks: set = set()


async def notify_admins(c: Client, text: str):
    for a in ADMINS:
        try:
            await c.send_message(a, text)
        except Exception:
            pass


def spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def set_description(c: Client, chat_id: int, live: bool):
    """Sets the channel description (waiting / released text). Returns None on success, else an error text."""
    text = DESC_LIVE if live else DESC_WAITING
    for _ in range(3):
        try:
            await c.set_chat_description(chat_id, text)
            return None
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            if "NOT_MODIFIED" in getattr(e, "ID", ""):  # already has this text
                return None
            return str(e)
    return "FloodWait"


class Limiter:
    """Shared adaptive limiter (AIMD). Telegram's flood limits can't be switched off, so instead of a fixed cap
    the rate starts high and keeps climbing while calls succeed; any FloodWait pauses everyone for the wait
    time and halves the rate."""

    def __init__(self, rate: float, max_rate: float):
        self.rate, self.max_rate = rate, max(rate, max_rate)
        self.next = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + 1 / self.rate
        if t > now:
            await asyncio.sleep(t - now)

    def slow_down(self, secs: float):
        self.next = max(self.next, time.monotonic() + secs)
        self.rate = max(2.0, self.rate * 0.5)

    def ok(self):
        self.rate = min(self.max_rate, self.rate + 0.2)  # ramps up ~+10/s every second at full speed


limiter = Limiter(APPROVE_RATE, APPROVE_MAX_RATE)

GONE = {"USER_ALREADY_PARTICIPANT", "HIDE_REQUESTER_MISSING", "USER_CHANNELS_TOO_MUCH",
        "INPUT_USER_DEACTIVATED", "USER_ID_INVALID"}


async def approve_one(c: Client, chat_id: int, user_id: int, access_hash: int | None = None) -> str:
    """Returns 'ok', 'gone' (nothing left to approve) or 'fail' (try again later)."""
    for _ in range(5):
        await limiter.wait()
        try:
            if access_hash:  # saved hash → works even after a restart / empty peer cache
                await c.invoke(raw.functions.messages.HideChatJoinRequest(
                    peer=await c.resolve_peer(chat_id),
                    user_id=raw.types.InputUser(user_id=user_id, access_hash=access_hash),
                    approved=True), sleep_threshold=0)  # raise FloodWait to us so ALL workers pause together
            else:
                await c.approve_chat_join_request(chat_id, user_id)
            limiter.ok()
            return "ok"
        except FloodWait as e:
            limiter.slow_down(e.value + 1)
            log.warning("FloodWait %ss while approving – pausing, rate now %.1f/s", e.value, limiter.rate)
        except Exception as e:
            if getattr(e, "ID", "") in GONE:
                return "gone"
            (log.debug if getattr(e, "ID", "") == "PEER_ID_INVALID" else log.info)(
                "approve %s in %s failed: %s", user_id, chat_id, e)
            return "fail"
    return "fail"


async def approve_botapi(chat_id: int, user_id: int) -> str:
    """Bot API approveChatJoinRequest (plain HTTP). Telegram's Bot API resolves the user by id itself, so it can
    work for requesters this MTProto session never saw (no access hash needed)."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/approveChatJoinRequest"
    for _ in range(5):
        await limiter.wait()
        try:
            async with http().post(url, json={"chat_id": chat_id, "user_id": user_id}) as r:
                data = await r.json()
        except Exception as e:
            log.info("botapi approve %s failed: %s", user_id, e)
            return "fail"
        if data.get("ok"):
            limiter.ok()
            return "ok"
        desc = str(data.get("description", ""))
        if data.get("error_code") == 429:
            limiter.slow_down(float(data.get("parameters", {}).get("retry_after", 1)) + 1)
            log.warning("Bot API 429 – pausing, rate now %.1f/s", limiter.rate)
            continue
        if any(x in desc for x in GONE):
            return "gone"
        log.debug("botapi approve %s in %s failed: %s", user_id, chat_id, desc)
        return "fail"
    return "fail"


async def approve_saved(c: Client, chat_id: int) -> tuple[int, int, int]:
    """Approve all saved requests of a channel with a worker pool (concurrent, rate-limited, batched DB cleanup)."""
    recs = await db.requests.find({"chat_id": chat_id}).to_list(None)
    if not recs:
        return 0, 0, 0
    queue: asyncio.Queue = asyncio.Queue()
    for r in recs:
        queue.put_nowait(r)
    counts = {"ok": 0, "fail": 0, "legacy": 0}
    done: list = []

    async def flush():
        ids = done[:]
        done.clear()
        if ids:
            await db.requests.delete_many({"_id": {"$in": ids}})

    async def worker():
        while True:
            try:
                r = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if r.get("access_hash"):
                res = await approve_one(c, chat_id, r["user_id"], r["access_hash"])
            else:  # saved by an old version without access hash → try the Bot API route
                res = await approve_botapi(chat_id, r["user_id"])
                if res == "fail":
                    res = "legacy"
            if res == "ok":
                counts["ok"] += 1
            elif res == "legacy":
                counts["legacy"] += 1
            elif res == "fail":
                counts["fail"] += 1
            if res != "fail":  # failed ones stay saved so /approve can retry them
                done.append(r["_id"])
                if len(done) >= 50:
                    await flush()

    try:
        await asyncio.gather(*(worker() for _ in range(APPROVE_WORKERS)))
    finally:
        await flush()  # also runs when cancelled on shutdown, so finished approvals are never repeated
    log.info("approved %d/%d saved requests in %s (%d failed, %d legacy)",
             counts["ok"], len(recs), chat_id, counts["fail"], counts["legacy"])
    return counts["ok"], counts["fail"], counts["legacy"]


async def resume_pending(c: Client):
    """After a restart/redeploy: finish saved requests of movies that are already live."""
    async for movie in db.movies.find({"live": True}):
        if await db.requests.count_documents({"chat_id": movie["channel_id"]}, limit=1):
            log.info("resuming pending approvals for %s", movie["title"])
            await approve_saved(c, movie["channel_id"])


async def approve_everything(c: Client, chat_id: int) -> str:
    ok, fail, legacy = await approve_saved(c, chat_id)
    msg = f"✅ Approved {ok} saved requests" + (f" ({fail} failed – kept, retry with /approve)" if fail else "")
    if legacy:
        msg += f"\n⚠️ {legacy} older requests (saved without access info) were rejected by Telegram – approve them via Join requests → Add all"
    return msg + "\nℹ️ Requests the bot never saved: open the channel → Join requests → Add all."


@app.on_chat_join_request()
async def on_join_request(c, req):
    movie = await db.movies.find_one({"channel_id": req.chat.id})
    if not movie:
        return
    uid = req.from_user.id
    if movie.get("live"):
        if await approve_one(c, req.chat.id, uid) != "fail":  # movie already has files → accept instantly
            return
    try:
        access_hash = (await c.resolve_peer(uid)).access_hash  # saved so approval survives restarts
    except Exception:
        access_hash = None
    await db.requests.update_one(
        {"chat_id": req.chat.id, "user_id": uid},
        {"$set": {"date": req.date, "access_hash": access_hash}},
        upsert=True,
    )


async def go_live(c: Client, movie: dict):
    """First matching file delivered: approve every pending request, then publish the post."""
    derr = await set_description(c, movie["channel_id"], True)  # tell visitors the movie is out
    summary = await approve_everything(c, movie["channel_id"])
    if derr:
        summary += f"\n⚠️ Description not changed: {esc(derr)}"
    posted = False
    if POST_CHANNEL:
        try:
            await c.send_photo(POST_CHANNEL, movie["poster"], caption=post_caption(movie),
                               reply_markup=post_markup(movie))
            posted = True
        except Exception as e:
            log.error("post to POST_CHANNEL failed: %s", e)
    log.info("%s is live, posted=%s", movie["title"], posted)
    await notify_admins(
        c,
        f"🟢 <b>{esc(movie['title'])}</b> is live\n{summary}\n"
        f"{'📣 Posted to post channel' if posted else '⚠️ Not posted (POST_CHANNEL unset or failed)'}",
    )


@app.on_message(filters.command("refreshdesc") & admin)
async def refreshdesc_cmd(c, m):
    """Re-apply the description text to every linked channel (waiting ⏳ / live 🟢)."""
    wait = await m.reply("⏳ Updating descriptions…")
    ok = bad = 0
    async for mv in db.movies.find():
        if await set_description(c, mv["channel_id"], bool(mv.get("live"))):
            bad += 1
        else:
            ok += 1
        await asyncio.sleep(1)
    await wait.edit_text(f"✅ Updated {ok} channel descriptions" + (f"\n⚠️ {bad} failed (check admin rights)" if bad else ""))


@app.on_message(filters.command("approve") & admin)
async def approve_cmd(c, m):
    if len(m.command) < 2 or not m.command[1].isdigit():
        return await m.reply("Usage: <code>/approve tmdb_id</code> – approve pending join requests of that movie channel")
    movie = await db.movies.find_one({"_id": int(m.command[1])})
    if not movie:
        return await m.reply("Not found.")
    wait = await m.reply("⏳ Approving…")
    await wait.edit_text(await approve_everything(c, movie["channel_id"]))


# ───────────────────────── File routing ─────────────────────────
@app.on_message(is_source, group=1)
async def on_file(c, m):
    media = m.document or m.video
    caption_line = (m.caption or "").strip().split("\n")[0]

    skips = await get_skips()
    haystack = f"{getattr(media, 'file_name', None) or ''}\n{caption_line}".lower()
    hit = next((w for w in skips if w in haystack), None)
    if hit and any(a in haystack for a in await get_allows()):
        hit = None  # an allow word (e.g. mntgx) exempts the file from skipping
    if hit:
        log.info("skipped (%s): %s", hit, getattr(media, "file_name", ""))
        if m.chat.type == ChatType.PRIVATE:
            await m.reply(f"⏭ Skipped – contains <code>{esc(hit)}</code>", quote=True)
        return

    movies = await db.movies.find().to_list(None)
    if not movies:
        return

    movie = None
    for cand in (getattr(media, "file_name", None), caption_line):
        norm, year = parse_name(cand or "")
        if norm and (movie := best_match(movies, norm, year)):
            break

    if not movie:
        if m.chat.type == ChatType.PRIVATE:
            await m.reply("❓ No linked movie matches this file name.", quote=True)
        return

    if await db.sent.count_documents({"channel": movie["channel_id"], "uid": media.file_unique_id}, limit=1):
        log.info("duplicate skipped: %s", getattr(media, "file_name", ""))
        if m.chat.type == ChatType.PRIVATE:
            await m.reply("⚠️ Already sent to that channel.", quote=True)
        return

    caption = None
    if AUTO_CAPTION:
        try:
            caption = await build_caption(c, m)
        except Exception as e:
            log.warning("auto caption failed: %s", e)

    for _ in range(3):
        try:
            # caption=None keeps the original caption if analysis failed
            await m.copy(movie["channel_id"], caption=caption, reply_markup=BUTTON_MARKUP)
            await db.sent.insert_one({"channel": movie["channel_id"], "uid": media.file_unique_id})
            flipped = await db.movies.update_one({"_id": movie["_id"], "live": {"$ne": True}}, {"$set": {"live": True}})
            if flipped.modified_count:
                spawn(go_live(c, movie))
            log.info("sent %s → %s", getattr(media, "file_name", ""), movie["title"])
            if m.chat.type == ChatType.PRIVATE:
                await m.reply(f"✅ Sent to <b>{esc(movie['title'])}</b> channel.", quote=True)
            break
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            log.error("copy failed: %s", e)
            if m.chat.type == ChatType.PRIVATE:
                await m.reply(f"❌ Failed: <code>{esc(e)}</code>", quote=True)
            else:
                await notify_admins(c, f"❌ Couldn't send a file to <b>{esc(movie['title'])}</b>: <code>{esc(e)}</code>")
            break


# ───────────────────────── Koyeb health server + main ─────────────────────────
async def health(_):
    return web.Response(text="ok")


async def main():
    await db.sent.create_index([("channel", 1), ("uid", 1)], unique=True)
    await db.movies.create_index("channel_id")
    await db.requests.create_index([("chat_id", 1), ("user_id", 1)], unique=True)

    web_app = web.Application()
    web_app.router.add_get("/", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    for name, text in (("DESC_WAITING", DESC_WAITING), ("DESC_LIVE", DESC_LIVE)):
        if len(text.encode("utf-16-le")) // 2 > 255:
            log.warning("%s is longer than Telegram's 255-character limit", name)
    if not ADMINS:
        log.warning("ADMINS is empty – set ADMINS=your_telegram_id or no command will work!")
    else:
        log.info("Admins: %s", ADMINS)
    await app.start()
    log.info("Bot started as @%s", (await app.get_me()).username)
    spawn(resume_pending(app))
    await idle()
    tasks = list(_tasks)  # shutdown (e.g. Koyeb redeploy): stop background jobs cleanly, progress is already saved
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await app.stop()
    if _http:
        await _http.close()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
