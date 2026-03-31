import os
import asyncio
import tempfile
import re
from pathlib import Path

from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes
import yt_dlp
import httpx
from groq import Groq

# ─── НАСТРОЙКИ ───────────────────────────────────────────────
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GROQ_API_KEY   = os.environ["GROQ_API_KEY"]

groq_client = Groq(api_key=GROQ_API_KEY)

INSTAGRAM_PATTERN = re.compile(
    r"https?://(www\.)?(instagram\.com|instagr\.am)/(p|reel|reels|tv)/[\w-]+"
)

# ─── GROQ: РАСШИФРОВКА ───────────────────────────────────────
def transcribe(audio_path: str) -> str:
    with open(audio_path, "rb") as f:
        result = groq_client.audio.transcriptions.create(
            file=(Path(audio_path).name, f),
            model="whisper-large-v3",
            language="ru",
            response_format="text",
        )
    return result if isinstance(result, str) else result.text


# ─── GROQ: ИСПРАВЛЕНИЕ ТЕКСТА ────────────────────────────────
def fix_transcription(raw_text: str) -> str:
    response = groq_client.chat.completions.create(
        model="llama-3.3-70b-versatile",
        messages=[
            {
                "role": "system",
                "content": (
                    "Ты редактор. Тебе дают сырую автоматическую расшифровку речи. "
                    "Исправь грамматические ошибки, расставь пунктуацию, убери слова-паразиты "
                    "(«э», «ну», «вот», «типа», «как бы» и т.д.), "
                    "сохрани смысл и разговорный стиль. "
                    "Верни только исправленный текст, без комментариев."
                ),
            },
            {"role": "user", "content": raw_text},
        ],
    )
    return response.choices[0].message.content.strip()


# ─── СКАЧАТЬ АУДИО ИЗ INSTAGRAM ──────────────────────────────
def download_instagram_audio(url: str, out_dir: str) -> str:
    """Скачивает только аудио из Instagram-ролика, возвращает путь к файлу."""
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(out_dir, "audio.%(ext)s"),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }
        ],
        "quiet": True,
        "no_warnings": True,
        # обход блокировок
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
            )
        },
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])

    # ищем скачанный файл
    for f in Path(out_dir).iterdir():
        if f.suffix in (".mp3", ".m4a", ".ogg", ".wav", ".webm"):
            return str(f)
    raise FileNotFoundError("Аудио-файл не найден после скачивания")


# ─── СКАЧАТЬ ГОЛОСОВОЕ / АУДИО ИЗ TELEGRAM ──────────────────
async def download_tg_audio(file_id: str, context: ContextTypes.DEFAULT_TYPE, out_dir: str) -> str:
    tg_file = await context.bot.get_file(file_id)
    ext = Path(tg_file.file_path).suffix or ".ogg"
    out_path = os.path.join(out_dir, f"voice{ext}")
    await tg_file.download_to_drive(out_path)
    return out_path


# ─── СЦЕНАРИЙ 1: Instagram ссылка ────────────────────────────
async def handle_instagram(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()
    msg = await update.message.reply_text("⏳ Скачиваю аудио из ролика...")

    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            audio_path = await asyncio.to_thread(download_instagram_audio, url, tmpdir)
        except Exception as e:
            await msg.edit_text(f"❌ Не удалось скачать ролик:\n{e}")
            return

        # отправить аудио в чат
        await msg.edit_text("🎵 Отправляю аудио-дорожку...")
        with open(audio_path, "rb") as af:
            await update.message.reply_audio(audio=af, title="audio_track")

        # расшифровка
        await msg.edit_text("🎙 Расшифровываю...")
        try:
            raw = await asyncio.to_thread(transcribe, audio_path)
        except Exception as e:
            await msg.edit_text(f"❌ Ошибка расшифровки:\n{e}")
            return

        # исправление
        await msg.edit_text("✍️ Исправляю текст...")
        try:
            fixed = await asyncio.to_thread(fix_transcription, raw)
        except Exception as e:
            fixed = raw  # если ИИ недоступен — отдаём сырой текст

        await msg.delete()
        await update.message.reply_text(
            f"📝 *Расшифровка:*\n\n{fixed}",
            parse_mode="Markdown",
        )


# ─── СЦЕНАРИЙ 2: Голосовое / аудио-файл ─────────────────────
async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🎙 Расшифровываю...")

    # определяем тип вложения
    attachment = (
        update.message.voice
        or update.message.audio
        or update.message.document  # на случай если файл прислан как документ
    )
    if not attachment:
        await msg.edit_text("❌ Не нашёл аудио в сообщении.")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            audio_path = await download_tg_audio(attachment.file_id, context, tmpdir)
        except Exception as e:
            await msg.edit_text(f"❌ Не удалось скачать файл:\n{e}")
            return

        try:
            raw = await asyncio.to_thread(transcribe, audio_path)
        except Exception as e:
            await msg.edit_text(f"❌ Ошибка расшифровки:\n{e}")
            return

        await msg.edit_text("✍️ Исправляю текст...")
        try:
            fixed = await asyncio.to_thread(fix_transcription, raw)
        except Exception as e:
            fixed = raw

        await msg.delete()
        await update.message.reply_text(
            f"📝 *Расшифровка:*\n\n{fixed}",
            parse_mode="Markdown",
        )


# ─── РОУТЕР ТЕКСТОВЫХ СООБЩЕНИЙ ──────────────────────────────
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if INSTAGRAM_PATTERN.search(text):
        await handle_instagram(update, context)
    else:
        await update.message.reply_text(
            "Привет! Отправь мне:\n"
            "• Ссылку на Instagram Reel — скачаю аудио и расшифрую\n"
            "• Голосовое сообщение или аудио-файл — расшифрую"
        )


# ─── ЗАПУСК ──────────────────────────────────────────────────
def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO | filters.Document.AUDIO, handle_audio))

    print("Бот запущен...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
