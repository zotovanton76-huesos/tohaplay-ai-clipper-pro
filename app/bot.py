import asyncio
import logging
import shutil
import uuid
from pathlib import Path
from urllib.parse import urlparse

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from .config import settings
from .pipeline import create_clip
from .prime_oracles import fetch_campaign, is_prime_oracles_campaign_url


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Temporary per-user conversation state.
USER_STATE = {}


def is_valid_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[
        InlineKeyboardButton("TikTok", callback_data="platform:tiktok"),
        InlineKeyboardButton("YouTube Shorts", callback_data="platform:youtube"),
    ]]
    await update.message.reply_text(
        "🔥 Привет! Это TohaPlay AI Clipper PRO.\n\n"
        "Я помогу создавать короткие вертикальные видео.\n\n"
        "Сначала выбери платформу:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def choose_platform(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    platform = query.data.split(":", 1)[1]
    USER_STATE[query.from_user.id] = {
        "platform": platform,
        "step": "campaign",
    }

    platform_name = "TikTok" if platform == "tiktok" else "YouTube Shorts"
    await query.edit_message_text(
        f"Выбрана платформа: {platform_name}.\n\n"
        "Сначала отправь ссылку на кампанию Prime Oracles "
        "(страница /rewards/...). Я попробую прочитать требования автоматически."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    message_text = (update.message.text or "").strip()
    state = USER_STATE.get(user_id)

    if not state:
        await update.message.reply_text("Сначала нажми /start и выбери платформу.")
        return

    if state["step"] == "campaign":
        if not is_prime_oracles_campaign_url(message_text):
            await update.message.reply_text(
                "Пришли ссылку именно на карточку Prime Oracles вида "
                "https://www.primeoracles.com/rewards/..."
            )
            return

        status = await update.message.reply_text(
            "🔎 Читаю условия кампании Prime Oracles..."
        )
        try:
            campaign = await asyncio.to_thread(fetch_campaign, message_text)
        except Exception as error:
            await status.edit_text(
                "❌ Не получилось надёжно прочитать карточку.\n\n"
                f"{str(error)[:900]}\n\n"
                "Монтаж не запускаю, чтобы не нарушить требования кампании."
            )
            return

        state["campaign_url"] = campaign["url"]
        state["campaign_text"] = campaign["text"]
        state["step"] = "source"
        await status.edit_text(
            "✅ Условия кампании получены.\n"
            f"Карточка: {campaign['title']}\n\n"
            "Теперь отправь ссылку на исходное видео."
        )
        return

    if state["step"] == "source":
        if not is_valid_url(message_text):
            await update.message.reply_text(
                "Это не похоже на ссылку. Пришли полную ссылку, начинающуюся с https://"
            )
            return

        state["source_url"] = message_text
        state["step"] = "brief"
        await update.message.reply_text(
            "✅ Ссылка на исходник принята!\n\n"
            "Теперь опиши, каким должен быть ролик. Я также учту требования кампании.\n\n"
            "Например: «Найди самый напряжённый момент, сделай динамичный ролик на 30 секунд»."
        )
        return

    if state["step"] == "brief":
        brief = message_text
        platform = state["platform"]
        source_url = state["source_url"]
        campaign_text = state.get("campaign_text", "")
        job_id = f"{user_id}_{uuid.uuid4().hex[:8]}"

        await update.message.reply_text(
            "🎬 Задание принято!\n\n"
            "Начинаю обработку:\n"
            "1. Скачиваю исходник.\n"
            "2. Распознаю речь.\n"
            "3. Ищу интересный момент с учётом кампании.\n"
            "4. Создаю вертикальный ролик.\n\n"
            "Обработка может занять некоторое время."
        )

        try:
            output, selection = await asyncio.to_thread(
                create_clip, source_url, brief, job_id, campaign_text
            )

            caption = (
                "🎉 Твой ролик готов!\n\n"
                f"Название: {selection['title']}\n"
                f"Фрагмент: {selection['start_seconds']}–"
                f"{selection['end_seconds']} сек.\n\n"
                f"Почему выбран: {selection['reason']}"
            )

            with output.open("rb") as video_file:
                await update.message.reply_video(
                    video=video_file,
                    caption=caption[:1000],
                    supports_streaming=True,
                )

            await update.message.reply_text(
                "⚠️ Текст кампании учтён при выборе фрагмента. Но бот пока не "
                "может проверить публикацию, ссылку в профиле, срок отправки "
                "заявки или статистику аккаунта. Проверь эти пункты перед публикацией."
            )

            if platform == "tiktok":
                await update.message.reply_text(
                    "📱 Скачай готовый MP4 и опубликуй его самостоятельно в TikTok."
                )
            else:
                await update.message.reply_text(
                    "▶️ Видео готово для YouTube Shorts.\n\n"
                    "Автоматическую публикацию через твой YouTube-канал "
                    "подключим следующим этапом."
                )

        except Exception as error:
            logger.exception("Video processing failed")
            await update.message.reply_text(
                "❌ Не удалось создать ролик.\n\n"
                f"Ошибка: {str(error)[:1200]}\n\n"
                "Попробуй другую ссылку или проверь настройки сервера."
            )
        finally:
            job_dir = Path(settings.work_dir) / job_id
            shutil.rmtree(job_dir, ignore_errors=True)
            USER_STATE.pop(user_id, None)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user:
        USER_STATE.pop(update.effective_user.id, None)
    if update.message:
        await update.message.reply_text(
            "Задание отменено. Чтобы начать снова, напиши /start."
        )


def main():
    if not settings.telegram_token:
        raise RuntimeError(
            "Не задан TELEGRAM_BOT_TOKEN в Railway Variables."
        )

    application = Application.builder().token(settings.telegram_token).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(
        CallbackQueryHandler(choose_platform, pattern="^platform:")
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    logger.info("TohaPlay AI Clipper PRO started")
    application.run_polling()


if __name__ == "__main__":
    main()
