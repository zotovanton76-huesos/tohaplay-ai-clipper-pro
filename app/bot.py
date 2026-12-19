import asyncio
import logging
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlparse

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters,
)

from .config import settings
from .pipeline import create_clip
from .prime_oracles import fetch_campaign, is_prime_oracles_campaign_url

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
USER_STATE = {}
WORKER_SEMAPHORES = {1: asyncio.Semaphore(1), 2: asyncio.Semaphore(1), 3: asyncio.Semaphore(1)}
WORKER_QUEUED = {1: 0, 2: 0, 3: 0}
WORKER_ACTIVE = {1: False, 2: False, 3: False}


def worker_menu():
    rows = []
    for worker_id in (1, 2, 3):
        if WORKER_ACTIVE[worker_id]:
            status = "🔴 Работает"
        elif WORKER_QUEUED[worker_id]:
            status = f"🟡 В очереди: {WORKER_QUEUED[worker_id]}"
        else:
            status = "🟢 Свободен"
        rows.append([InlineKeyboardButton(
            f"Бот №{worker_id} — {status}", callback_data=f"worker:{worker_id}"
        )])
    rows.append([InlineKeyboardButton("🔄 Обновить статусы", callback_data="workers:refresh")])
    return InlineKeyboardMarkup(rows)




def compress_video_for_telegram(video_path: Path) -> Path:
    """Re-encode oversized clips to stay below Telegram's cloud Bot API upload limit."""
    limit_bytes = 49 * 1024 * 1024
    compressed = video_path.with_name(video_path.stem + "_telegram.mp4")
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
            str(compressed),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    if compressed.stat().st_size <= limit_bytes:
        return compressed

    smaller = video_path.with_name(video_path.stem + "_telegram_small.mp4")
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path),
            "-vf", "scale=720:1280:force_original_aspect_ratio=decrease",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
            "-c:a", "aac", "-b:a", "80k", "-movflags", "+faststart",
            str(smaller),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    if smaller.stat().st_size <= limit_bytes:
        compressed.unlink(missing_ok=True)
        return smaller

    compressed.unlink(missing_ok=True)
    smaller.unlink(missing_ok=True)
    raise RuntimeError(
        "Готовый ролик не удалось уменьшить до лимита Telegram. "
        "Попробуй ещё раз или сократи длительность ролика."
    )

def is_valid_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def is_youtube_url(value: str) -> bool:
    host = (urlparse(value.strip()).hostname or "").lower()
    return host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    USER_STATE.pop(update.effective_user.id, None)
    await update.message.reply_text(
        "🔥 TohaPlay AI Clipper PRO\n\nВыбери обработчик для нового задания:",
        reply_markup=worker_menu(),
    )


async def show_workers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📊 Статус трёх обработчиков:",
        reply_markup=worker_menu(),
    )


async def choose_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data or ""
    if data == "workers:refresh":
        await query.edit_message_text(
            "📊 Статус трёх обработчиков:",
            reply_markup=worker_menu(),
        )
        return
    if data.startswith("worker:"):
        worker_id = int(data.split(":", 1)[1])
        if worker_id not in WORKER_SEMAPHORES:
            return
        USER_STATE[user_id] = {"step": "campaign", "worker_id": worker_id}
        await query.edit_message_text(
            f"✅ Выбран Бот №{worker_id}.\n\n"
            "Теперь отправь ссылку на кампанию Prime Oracles. "
            "Этот ролик будет закреплён за выбранным обработчиком."
        )


async def create_and_send(update, user_id, state):
    # Keep this exact state object so an older job cannot clear a newer session.
    job_state = state
    worker_id = int(job_state.get("worker_id", 1))
    WORKER_QUEUED[worker_id] += 1
    await update.message.reply_text(
        f"📥 Задание принято в очередь Бота №{worker_id}. "
        "Его результат придёт в этот чат."
    )
    asyncio.create_task(_process_and_send(update, user_id, job_state, worker_id))


async def _process_and_send(update, user_id, state, worker_id):
    source_url = state["source_url"]
    campaign_text = state.get("campaign_text", "")
    brief = "Самостоятельно выполни требования кампании Prime Oracles. Не запрашивай у пользователя дополнительное описание. Выбери наиболее подходящий фрагмент исходника и подготовь вертикальный ролик."
    platform = "TikTok" if "tiktok" in campaign_text.lower() else "YouTube Shorts"
    job_id = f"{user_id}_{uuid.uuid4().hex[:8]}"

    try:
        async with WORKER_SEMAPHORES[worker_id]:
            WORKER_QUEUED[worker_id] = max(0, WORKER_QUEUED[worker_id] - 1)
            WORKER_ACTIVE[worker_id] = True
            await update.message.reply_text(
                f"🤖 Бот №{worker_id} начал обработку твоего задания."
            )
            await update.message.reply_text(
                "🎬 Начинаю обработку по заданию Prime Oracles:\n"
                "1. Скачиваю YouTube-видео.\n"
                "2. Коротко проверяю видео и ищу перспективный момент.\n"
                "3. Подробно распознаю только выбранный участок.\n"
                "4. Создаю вертикальный ролик."
            )
            output, selection = await asyncio.to_thread(
                create_clip, source_url, brief, job_id, campaign_text
            )
            caption = (
                f"🤖 Обработчик: Бот №{worker_id}\n"
                "🎉 Ролик готов!\n"
                f"Название: {selection['title']}\n"
                f"Фрагмент: {selection['start_seconds']}–{selection['end_seconds']} сек.\n"
                f"Почему выбран: {selection['reason']}"
            )
            telegram_video = output
            if output.stat().st_size > 49 * 1024 * 1024:
                await update.message.reply_text(
                    "📦 Ролик готов, но файл большой. Уменьшаю размер для отправки в Telegram..."
                )
                telegram_video = await asyncio.to_thread(
                    compress_video_for_telegram, output
                )
            with telegram_video.open("rb") as video_file:
                await update.message.reply_video(
                    video=video_file, caption=caption[:1000], supports_streaming=True
                )
            await update.message.reply_text(
                f"Готово для {platform}. Перед публикацией проверь остальные условия "
                "кампании: описание, отметки, ссылку в профиле, сроки и требования к аккаунту."
            )
    except Exception as error:
        logger.exception("Video processing failed")
        await update.message.reply_text(
            f"❌ Бот №{worker_id}: не удалось создать ролик: {str(error)[:1200]}"
        )
    finally:
        WORKER_ACTIVE[worker_id] = False
        for suffix in ("_telegram.mp4", "_telegram_small.mp4"):
            try:
                (Path(settings.work_dir) / job_id).glob(f"*{suffix}")
                for candidate in (Path(settings.work_dir) / job_id).glob(f"*{suffix}"):
                    candidate.unlink(missing_ok=True)
            except Exception:
                logger.warning("Could not remove temporary compressed video", exc_info=True)
        shutil.rmtree(Path(settings.work_dir) / job_id, ignore_errors=True)
        if USER_STATE.get(user_id) is state:
            USER_STATE.pop(user_id, None)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    user_id = update.effective_user.id
    message_text = (update.message.text or "").strip()
    state = USER_STATE.get(user_id)

    if not state:
        await update.message.reply_text("Напиши /start и отправь ссылку на Prime Oracles.")
        return

    if state["step"] == "campaign":
        if not is_prime_oracles_campaign_url(message_text):
            await update.message.reply_text(
                "Нужна ссылка на карточку Prime Oracles вида https://www.primeoracles.com/rewards/..."
            )
            return
        status = await update.message.reply_text("🔎 Читаю кампанию Prime Oracles...")
        try:
            campaign = await asyncio.to_thread(fetch_campaign, message_text)
        except Exception as error:
            await status.edit_text(
                f"❌ Не получилось прочитать требования полностью: {str(error)[:900]}\n"
                "Монтаж не запускаю по неполным данным."
            )
            return

        state["campaign_url"] = campaign["url"]
        state["campaign_text"] = campaign["text"]
        youtube_urls = campaign.get("youtube_urls", [])
        if len(youtube_urls) == 1:
            state["source_url"] = youtube_urls[0]
            await status.edit_text(
                "✅ Условия прочитаны, YouTube-ссылка найдена. Запускаю монтаж автоматически."
            )
            await create_and_send(update, user_id, state)
            return

        state["step"] = "source"
        if len(youtube_urls) > 1:
            await status.edit_text(
                "✅ Условия кампании прочитаны, но в карточке несколько YouTube-ссылок. "
                "Отправь ссылку именно на видео, которое нужно нарезать."
            )
        else:
            await status.edit_text(
                "✅ Условия кампании прочитаны. В доступном тексте карточки YouTube-ссылка "
                "не найдена. Отправь ссылку на исходное YouTube-видео."
            )
        return

    if state["step"] == "source":
        if not is_valid_url(message_text) or not is_youtube_url(message_text):
            await update.message.reply_text("Пришли действующую ссылку именно на YouTube-видео.")
            return
        state["source_url"] = message_text
        await update.message.reply_text("✅ Ссылка принята. Описание не нужно — использую требования кампании.")
        await create_and_send(update, user_id, state)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user:
        USER_STATE.pop(update.effective_user.id, None)
    await update.message.reply_text("Задание отменено. Напиши /start, чтобы начать заново.")


def main():
    if not settings.telegram_token:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в Railway Variables.")
    application = Application.builder().token(settings.telegram_token).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("bots", show_workers))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(choose_worker, pattern=r"^(worker:[123]|workers:refresh)$"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    logger.info("TohaPlay AI Clipper PRO started")
    application.run_polling()


if __name__ == "__main__":
    main()
