import asyncio
import logging
import re
import shutil
import uuid
from pathlib import Path
from urllib.parse import urlparse

from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters,
)

from .config import settings
from .pipeline import create_clip
from .prime_oracles import fetch_campaign, is_prime_oracles_campaign_url

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
USER_STATE = {}
PROCESSING_SEMAPHORE = asyncio.Semaphore(3)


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
    USER_STATE[update.effective_user.id] = {"step": "campaign"}
    await update.message.reply_text(
        "🔥 TohaPlay AI Clipper PRO\n\n"
        "Отправь одну ссылку на кампанию Prime Oracles. "
        "Я прочитаю задание, найду YouTube-исходник в карточке, "
        "если он там указан, и сам подготовлю ролик без отдельного описания."
    )


async def create_and_send(update, user_id, state):
    # Keep this exact state object so an older job cannot clear a newer session.
    job_state = state
    await update.message.reply_text(
        "📥 Задание принято в очередь. Одновременно бот обрабатывает до 3 видео.\n"
        "Если все три места заняты, твоё видео начнёт обрабатываться автоматически, "
        "когда освободится место."
    )
    asyncio.create_task(_process_and_send(update, user_id, job_state))


async def _process_and_send(update, user_id, state):
    source_url = state["source_url"]
    campaign_text = state.get("campaign_text", "")
    brief = "Самостоятельно выполни требования кампании Prime Oracles. Не запрашивай у пользователя дополнительное описание. Выбери наиболее подходящий фрагмент исходника и подготовь вертикальный ролик."
    platform = "TikTok" if "tiktok" in campaign_text.lower() else "YouTube Shorts"
    job_id = f"{user_id}_{uuid.uuid4().hex[:8]}"

    try:
        async with PROCESSING_SEMAPHORE:
            await update.message.reply_text(
                "🎬 Начинаю обработку по заданию Prime Oracles:\n"
                "1. Скачиваю YouTube-видео.\n"
                "2. Распознаю речь.\n"
                "3. Выбираю фрагмент по требованиям кампании.\n"
                "4. Создаю вертикальный ролик."
            )
            output, selection = await asyncio.to_thread(
                create_clip, source_url, brief, job_id, campaign_text
            )
            caption = (
                "🎉 Ролик готов!\n"
                f"Название: {selection['title']}\n"
                f"Фрагмент: {selection['start_seconds']}–{selection['end_seconds']} сек.\n"
                f"Почему выбран: {selection['reason']}"
            )
            with output.open("rb") as video_file:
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
            f"❌ Не удалось создать ролик: {str(error)[:1200]}"
        )
    finally:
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
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    logger.info("TohaPlay AI Clipper PRO started")
    application.run_polling()


if __name__ == "__main__":
    main()
