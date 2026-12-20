import os
import re
import glob
import uuid
import shutil
import asyncio
import hashlib
import logging

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    filters, ContextTypes,
)
from telegram.request import HTTPXRequest
import yt_dlp

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- настройки
TOKEN = "9179792040:AAEdoAawKpNrl6bNwbtMayvW9HgXvzMDttg"          # токен берём из переменной окружения
DOWNLOAD_DIR = "downloads"
COOKIES_FILE = "cookies.txt"                # если файл лежит рядом — используется автоматически
TG_LIMIT = 49 * 1024 * 1024                 # лимит Bot API ~50 МБ
MAX_PARALLEL = 4                            # сколько загрузок одновременно
SEARCH_RESULTS = 5                          # сколько результатов показывать при поиске музыки

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
semaphore = asyncio.Semaphore(MAX_PARALLEL)

URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)


# ---------------------------------------------------------------- yt-dlp
def base_opts(workdir: str) -> dict:
    opts = {
        "outtmpl": os.path.join(workdir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 8,   # быстрая загрузка DASH/HLS фрагментов
        "http_chunk_size": 10 * 1024 * 1024,  # обход троттлинга YouTube
        "socket_timeout": 20,
        "geo_bypass": True,
        "restrictfilenames": True,
    }
    if os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts


def pick_file(workdir: str, exts=None):
    files = [f for f in glob.glob(os.path.join(workdir, "*")) if not f.endswith((".part", ".ytdl"))]
    if exts:
        files = [f for f in files if f.lower().endswith(exts)]
    return max(files, key=os.path.getsize) if files else None


def download_video(url: str, workdir: str, max_height: int):
    """Качает видео. Сначала ищем готовый mp4 одним файлом (без склейки — быстрее)."""
    h = max_height
    fmt = (
        f"best[height<={h}][ext=mp4]/"
        f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
        f"best[height<={h}]/best"
    )
    opts = base_opts(workdir)
    opts.update({"format": fmt, "merge_output_format": "mp4"})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    path = pick_file(workdir, (".mp4", ".mkv", ".webm", ".mov"))
    return path, info


def download_audio(url: str, workdir: str):
    """Достаёт звук и конвертирует в MP3 (нужен ffmpeg)."""
    opts = base_opts(workdir)
    opts.update({
        "format": "bestaudio/best",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    path = pick_file(workdir, (".mp3",))
    return path, info


def search_music(query: str):
    """Быстрый поиск по YouTube (без загрузки)."""
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        res = ydl.extract_info(f"ytsearch{SEARCH_RESULTS}:{query}", download=False)
    return [e for e in (res.get("entries") or []) if e and e.get("id")]


def fmt_duration(sec):
    if not sec:
        return "?"
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


# ---------------------------------------------------------------- отправка
async def process(chat_id: int, url: str, mode: str, status_msg, context: ContextTypes.DEFAULT_TYPE):
    """mode: 'v' — видео, 'a' — аудио MP3."""
    workdir = os.path.join(DOWNLOAD_DIR, uuid.uuid4().hex)
    os.makedirs(workdir, exist_ok=True)
    try:
        async with semaphore:
            if mode == "a":
                await status_msg.edit_text("🎵 Достаю музыку...")
                path, info = await asyncio.to_thread(download_audio, url, workdir)
                if not path:
                    raise RuntimeError("audio file not found")
                if os.path.getsize(path) > TG_LIMIT:
                    await status_msg.edit_text("⚠️ Аудио больше 50 МБ — Telegram не даст отправить его ботом.")
                    return
                await status_msg.edit_text("📤 Отправляю...")
                with open(path, "rb") as f:
                    await context.bot.send_audio(
                        chat_id=chat_id,
                        audio=f,
                        title=info.get("track") or info.get("title"),
                        performer=info.get("artist") or info.get("uploader"),
                        duration=int(info.get("duration") or 0) or None,
                        read_timeout=300, write_timeout=300,
                    )
            else:
                path, info = None, None
                for height in (720, 480, 360, 240):
                    await status_msg.edit_text(f"⏳ Скачиваю видео ({height}p)...")
                    path, info = await asyncio.to_thread(download_video, url, workdir, height)
                    if path and os.path.getsize(path) <= TG_LIMIT:
                        break
                    if path:
                        os.remove(path)
                        path = None
                if not path:
                    await status_msg.edit_text(
                        "⚠️ Видео слишком большое даже в низком качестве (лимит Telegram — 50 МБ).\n"
                        "Могу прислать только музыку из него — отправь ссылку ещё раз и выбери 🎵."
                    )
                    return
                await status_msg.edit_text("📤 Отправляю...")
                with open(path, "rb") as f:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=f,
                        caption=(info.get("title") or "")[:200],
                        supports_streaming=True,
                        width=info.get("width"),
                        height=info.get("height"),
                        duration=int(info.get("duration") or 0) or None,
                        read_timeout=300, write_timeout=300,
                    )
        try:
            await status_msg.delete()
        except Exception:
            pass
    except yt_dlp.utils.DownloadError as e:
        logger.error(f"DownloadError {url}: {e}")
        msg = str(e).lower()
        if "login" in msg or "cookie" in msg or "private" in msg:
            text = "🔒 Нужна авторизация (приватный/возрастной контент). Добавь cookies.txt рядом с ботом."
        elif "ffmpeg" in msg:
            text = "❌ На сервере не установлен ffmpeg."
        else:
            text = "❌ Не удалось скачать. Проверь ссылку (возможно, это пост только с фото или закрытый аккаунт)."
        await status_msg.edit_text(text)
    except Exception as e:
        logger.exception(f"Ошибка {url}: {e}")
        await status_msg.edit_text("❌ Ошибка. Попробуй ещё раз позже.")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- хендлеры
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Привет! Что я умею:\n\n"
        "🎬 Скачиваю видео по ссылке: YouTube (включая Shorts), Instagram (Reels, /p/, /tv/), "
        "TikTok, Facebook, Twitter/X, VK, Reddit, Pinterest, Twitch и ещё 1000+ сайтов.\n"
        "🎵 Достаю музыку (MP3) из любого видео по ссылке.\n"
        "🔎 Напиши название песни или исполнителя — найду и пришлю MP3.\n\n"
        "Просто отправь ссылку или название!"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    m = URL_RE.search(text)

    if m:
        url = m.group(0)
        key = hashlib.md5(url.encode()).hexdigest()[:12]
        store = context.bot_data.setdefault("urls", {})
        if len(store) > 1000:
            store.clear()
        store[key] = url
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🎬 Видео", callback_data=f"v:{key}"),
            InlineKeyboardButton("🎵 Музыка MP3", callback_data=f"a:{key}"),
        ]])
        await update.message.reply_text("Что скачать?", reply_markup=kb, reply_to_message_id=update.message.message_id)
        return

    # Не ссылка — ищем музыку по названию
    status = await update.message.reply_text("🔎 Ищу...")
    try:
        results = await asyncio.to_thread(search_music, text)
    except Exception as e:
        logger.error(f"Search error: {e}")
        results = []
    if not results:
        await status.edit_text("😕 Ничего не нашёл. Попробуй другое название.")
        return

    buttons = [
        [InlineKeyboardButton(
            f"🎵 {(r.get('title') or '')[:48]} ({fmt_duration(r.get('duration'))})",
            callback_data=f"s:{r['id']}",
        )]
        for r in results
    ]
    await status.edit_text("Выбери трек:", reply_markup=InlineKeyboardMarkup(buttons))


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action, _, value = query.data.partition(":")

    if action in ("v", "a"):
        url = context.bot_data.get("urls", {}).get(value)
        if not url:
            await query.edit_message_text("Ссылка устарела, отправь её заново.")
            return
        mode = action
    elif action == "s":
        url = f"https://www.youtube.com/watch?v={value}"
        mode = "a"
    else:
        return

    await query.edit_message_text("⏳ В очереди...")
    asyncio.create_task(process(query.message.chat_id, url, mode, query.message, context))


def main():
    if not TOKEN:
        raise SystemExit("Задай токен: export BOT_TOKEN='твой_токен' (Windows: set BOT_TOKEN=...)")

    request = HTTPXRequest(
        connection_pool_size=20,
        media_write_timeout=300.0,
        connect_timeout=30.0,
        read_timeout=30.0,
    )
    app = (
        Application.builder()
        .token(TOKEN)
        .request(request)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Бот запущен...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
