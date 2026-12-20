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
from .storage import (
    claim_source,
    init_storage,
    mark_source_completed,
    mark_source_failed,
)
from .prime_oracles import fetch_campaign, is_prime_oracles_campaign_url
from .youtube_uploader import (
    create_authorization_url,
    is_youtube_connected,
    start_oauth_callback_server,
    upload_youtube_short,
)

logging.basicConfig(level=logging.INFO)
# httpx logs full Telegram Bot API URLs, which contain the bot token.
# Keep these request URLs out of Railway logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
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
        label = "Бот №3 — YouTube Shorts" if worker_id == 3 else f"Бот №{worker_id} — TikTok"
        rows.append([InlineKeyboardButton(
            f"{label} — {status}", callback_data=f"worker:{worker_id}"
        )])
    rows.append([InlineKeyboardButton("🔄 Обновить статусы", callback_data="workers:refresh")])
    return InlineKeyboardMarkup(rows)






STYLE_LABELS = {
    "dynamic": "⚡ Динамичный",
    "effects": "✨ С эффектами",
    "cinematic": "🎬 Кинематографичный",
    "clean": "🧼 Чистый минимализм",
}


def editing_preferences_menu(state):
    selected_style = state.get("editing_style", "dynamic")
    subtitles = bool(state.get("subtitles", True))

    style_buttons = []
    for key in ("dynamic", "effects", "cinematic", "clean"):
        label = STYLE_LABELS[key]
        if key == selected_style:
            label = "✅ " + label
        style_buttons.append(
            InlineKeyboardButton(label, callback_data=f"edit:style:{key}")
        )

    return InlineKeyboardMarkup([
        style_buttons[:2],
        style_buttons[2:],
        [InlineKeyboardButton(
            "Субтитры: ✅ Включены" if subtitles else "Субтитры: ❌ Выключены",
            callback_data="edit:subtitles"
        )],
        [InlineKeyboardButton("✍️ Свои пожелания", callback_data="edit:custom")],
        [InlineKeyboardButton("✅ Продолжить", callback_data="edit:continue")],
    ])


async def show_editing_preferences(query, state):
    style = STYLE_LABELS.get(state.get("editing_style", "dynamic"), STYLE_LABELS["dynamic"])
    subtitles = "включены" if state.get("subtitles", True) else "выключены"
    custom = state.get("custom_brief", "")
    custom_line = f"\nСвои пожелания: {custom[:250]}" if custom else ""
    await query.edit_message_text(
        "🎨 Настрой монтаж перед отправкой ссылки.\n\n"
        f"Стиль: {style}\n"
        f"Субтитры: {subtitles}"
        f"{custom_line}\n\n"
        "Выбери стиль, включи или выключи субтитры. "
        "Кнопка «Свои пожелания» позволит написать задачу обычными словами.",
        reply_markup=editing_preferences_menu(state),
    )


async def continue_after_preferences(query, user_id, state):
    worker_id = int(state["worker_id"])
    if worker_id == 3:
        state["step"] = "youtube_source"
        await query.edit_message_text(
            "✅ Настройки монтажа сохранены.\n\n"
            "Отправь ссылку на YouTube-видео, на использование которого у тебя есть разрешение. "
            "Я подготовлю Shorts с выбранным стилем и настройкой субтитров."
        )
    else:
        state["step"] = "campaign"
        await query.edit_message_text(
            f"✅ Настройки монтажа сохранены для Бота №{worker_id}.\n\n"
            "Теперь отправь ссылку на кампанию Prime Oracles."
        )


async def edit_preferences_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    state = USER_STATE.get(user_id)

    if not state or state.get("step") not in ("edit_preferences", "custom_edit"):
        await query.edit_message_text("Сессия настроек устарела. Напиши /start и выбери обработчик заново.")
        return

    action = query.data or ""
    if action.startswith("edit:style:"):
        style = action.split(":")[-1]
        if style not in STYLE_LABELS:
            return
        state["editing_style"] = style
        state["step"] = "edit_preferences"
        await show_editing_preferences(query, state)
        return

    if action == "edit:subtitles":
        state["subtitles"] = not bool(state.get("subtitles", True))
        await show_editing_preferences(query, state)
        return

    if action == "edit:custom":
        state["step"] = "custom_edit"
        await query.edit_message_text(
            "✍️ Напиши своими словами, каким должен быть ролик.\n\n"
            "Например: «Начни с самого смешного момента, делай быстрые склейки, "
            "добавь крупные русские субтитры и не используй лишние эффекты».\n\n"
            "Отправь одно сообщение с пожеланиями."
        )
        return

    if action == "edit:continue":
        await continue_after_preferences(query, user_id, state)
        return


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

    if not data.startswith("worker:"):
        return

    worker_id = int(data.split(":", 1)[1])
    if worker_id not in WORKER_SEMAPHORES:
        return

    if worker_id == 3:
        connected = await asyncio.to_thread(is_youtube_connected)
        if not connected:
            await query.edit_message_text(
                "📺 Для Бота №3 сначала подключи свой YouTube-канал.\n\n"
                "Введи команду /youtube_connect, пройди авторизацию Google, "
                "а затем снова выбери Бота №3."
            )
            return

    USER_STATE[user_id] = {
        "step": "edit_preferences",
        "worker_id": worker_id,
        "editing_style": "dynamic",
        "subtitles": True,
        "custom_brief": "",
    }
    await show_editing_preferences(query, USER_STATE[user_id])


async def create_and_send(update, user_id, state):
    # Reserve the source in PostgreSQL before queueing it. The unique source ID
    # prevents duplicate jobs even across workers and Railway restarts.
    job_state = state
    worker_id = int(job_state.get("worker_id", 1))
    try:
        source_id = await asyncio.to_thread(
            claim_source, job_state["source_url"], user_id, worker_id
        )
    except Exception:
        logger.exception("Could not reserve source in persistent history")
        await update.message.reply_text(
            "❌ Не удалось проверить историю обработанных видео. "
            "Подключи PostgreSQL к Railway через переменную DATABASE_URL, "
            "после этого повтори задание."
        )
        return

    if source_id is None:
        if USER_STATE.get(user_id) is job_state:
            USER_STATE.pop(user_id, None)
        await update.message.reply_text(
            "⛔ Это исходное видео уже обработано или сейчас обрабатывается. "
            "Повторно создавать такой же ролик не буду. Отправь другое видео."
        )
        return

    WORKER_QUEUED[worker_id] += 1
    await update.message.reply_text(
        f"📥 Задание принято в очередь Бота №{worker_id}. "
        "Его результат придёт в этот чат."
    )
    asyncio.create_task(
        _process_and_send(update, user_id, job_state, worker_id, source_id)
    )


async def _process_and_send(update, user_id, state, worker_id, source_id):
    source_url = state["source_url"]
    campaign_text = state.get("campaign_text", "")
    is_youtube_worker = worker_id == 3

    if is_youtube_worker:
        brief = (
            "Создай динамичный YouTube Short по исходному видео об игрушках. "
            "Выбери один законченный, понятный и интересный фрагмент. "
            "Не выдумывай события. Название и объяснение пиши на русском."
        )
        platform = "YouTube Shorts"
        subtitle_language = "ru"
    else:
        brief = (
            "Самостоятельно выполни требования кампании Prime Oracles. "
            "Не запрашивай у пользователя дополнительное описание. "
            "Выбери наиболее подходящий фрагмент исходника и подготовь вертикальный ролик."
        )
        platform = "TikTok" if "tiktok" in campaign_text.lower() else "YouTube Shorts"
        subtitle_language = "original"

    style = state.get("editing_style", "dynamic")
    subtitles_enabled = bool(state.get("subtitles", True))
    custom_brief = str(state.get("custom_brief", "")).strip()[:1800]

    style_instructions = {
        "dynamic": "Динамичный монтаж: сильный хук с первых секунд, быстрый темп, короткие смысловые планы и энергичная подача.",
        "effects": "Монтаж с эффектами: выразительные переходы по смыслу, усиление контраста и цвета, подчёркнутые ключевые моменты; не закрывай объект эффектами.",
        "cinematic": "Кинематографичный монтаж: плавная подача, аккуратный цвет, выразительный цельный фрагмент без резких лишних эффектов.",
        "clean": "Чистый минималистичный монтаж: естественные цвета, простой кадр, без декоративных эффектов и лишних визуальных украшений.",
    }
    brief += "\n\nСтиль монтажа: " + style_instructions.get(style, style_instructions["dynamic"])
    if custom_brief:
        brief += "\n\nДополнительные пожелания пользователя: " + custom_brief

    if not subtitles_enabled:
        subtitle_language = "none"

    job_id = f"{user_id}_{uuid.uuid4().hex[:8]}"
    source_completed = False

    try:
        async with WORKER_SEMAPHORES[worker_id]:
            WORKER_QUEUED[worker_id] = max(0, WORKER_QUEUED[worker_id] - 1)
            WORKER_ACTIVE[worker_id] = True
            await update.message.reply_text(
                f"🤖 Бот №{worker_id} начал обработку твоего задания."
            )

            await update.message.reply_text(
                f"🎨 Стиль: {STYLE_LABELS.get(style, STYLE_LABELS['dynamic'])}; "
                f"субтитры: {'включены' if subtitles_enabled else 'выключены'}."
            )

            if is_youtube_worker:
                await update.message.reply_text(
                    "🎬 Бот №3 выполняет задачу:\n"
                    "1. Скачивает разрешённое исходное видео.\n"
                    "2. Ищет интересный фрагмент.\n"
                    "3. Создаёт вертикальный Shorts с выбранными настройками монтажа.\n"
                    "4. Загружает его на твой YouTube-канал."
                )
            else:
                await update.message.reply_text(
                    "🎬 Начинаю обработку по заданию Prime Oracles:\n"
                    "1. Скачиваю YouTube-видео.\n"
                    "2. Коротко проверяю видео и ищу перспективный момент.\n"
                    "3. Подробно распознаю только выбранный участок.\n"
                    "4. Создаю вертикальный ролик."
                )

            output, selection = await asyncio.to_thread(
                create_clip,
                source_url,
                brief,
                job_id,
                campaign_text,
                subtitle_language,
                style,
                subtitles_enabled,
            )

            if is_youtube_worker:
                await update.message.reply_text(
                    "📤 Ролик готов. Загружаю его на YouTube Shorts..."
                )
                description = (
                    f"{selection['reason']}\n\n"
                    "Короткий ролик об игрушках.\n"
                    "#Shorts #игрушки"
                )
                published_url = await asyncio.to_thread(
                    upload_youtube_short,
                    output,
                    selection["title"],
                    description,
                )
                await asyncio.to_thread(mark_source_completed, source_id)
                source_completed = True
                await update.message.reply_text(
                    "✅ YouTube Shorts опубликован!\n"
                    f"Название: {selection['title']}\n"
                    f"Ссылка: {published_url}"
                )
            else:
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
                        video=video_file,
                        caption=caption[:1000],
                        supports_streaming=True,
                    )
                await asyncio.to_thread(mark_source_completed, source_id)
                source_completed = True
                await update.message.reply_text(
                    f"Готово для {platform}. Перед публикацией проверь остальные условия "
                    "кампании: описание, отметки, ссылку в профиле, сроки и требования к аккаунту."
                )
    except Exception as error:
        logger.exception("Video processing failed")
        if not source_completed:
            try:
                await asyncio.to_thread(mark_source_failed, source_id)
            except Exception:
                logger.exception("Could not mark source as failed in persistent history")
        if is_youtube_worker and "youtube" in str(error).lower():
            user_message = (
                "Проверь подключение YouTube командой /youtube_status и настройки "
                "YouTube OAuth в Railway."
            )
        else:
            user_message = str(error)[:1000]
        await update.message.reply_text(
            f"❌ Бот №{worker_id}: не удалось создать или опубликовать ролик.\n{user_message}"
        )
    finally:
        WORKER_ACTIVE[worker_id] = False
        for suffix in ("_telegram.mp4", "_telegram_small.mp4"):
            try:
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

    if state["step"] == "custom_edit":
        if not message_text:
            await update.message.reply_text("Напиши пожелания обычным текстом.")
            return
        state["custom_brief"] = message_text[:1800]
        state["step"] = "edit_preferences"
        await update.message.reply_text(
            "✅ Пожелания сохранены. Можешь изменить настройки или продолжить.",
            reply_markup=editing_preferences_menu(state),
        )
        return

    if state["step"] == "youtube_source":
        if not is_valid_url(message_text) or not is_youtube_url(message_text):
            await update.message.reply_text("Пришли действующую ссылку именно на YouTube-видео.")
            return
        state["source_url"] = message_text
        state["campaign_text"] = ""
        await update.message.reply_text(
            "✅ Ссылка принята. Запускаю поиск фрагмента и подготовку Shorts."
        )
        await create_and_send(update, user_id, state)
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


async def youtube_connect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        authorization_url = await asyncio.to_thread(create_authorization_url)
    except Exception as error:
        await update.message.reply_text(
            "❌ Подключение YouTube пока не настроено.\n"
            f"{str(error)[:700]}\n\n"
            "Сначала добавь OAuth-переменные в Railway и настрой Google Cloud."
        )
        return

    await update.message.reply_text(
        "🔐 Для подключения YouTube открой ссылку ниже, войди в свой Google-аккаунт "
        "и разреши TohaPlay загружать видео на твой канал.\n\n"
        f"{authorization_url}\n\n"
        "Пароль Google не отправляй в Telegram и никому не сообщай."
    )


async def youtube_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    connected = await asyncio.to_thread(is_youtube_connected)
    if connected:
        await update.message.reply_text(
            "✅ YouTube-канал подключён. Можно выбирать обработчик №3."
        )
    else:
        await update.message.reply_text(
            "📺 YouTube-канал пока не подключён. Выполни /youtube_connect."
        )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user:
        USER_STATE.pop(update.effective_user.id, None)
    await update.message.reply_text("Задание отменено. Напиши /start, чтобы начать заново.")


def main():
    if not settings.telegram_token:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в Railway Variables.")
    init_storage()
    application = Application.builder().token(settings.telegram_token).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("bots", show_workers))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CommandHandler("youtube_connect", youtube_connect))
    application.add_handler(CommandHandler("youtube_status", youtube_status))
    application.add_handler(CallbackQueryHandler(choose_worker, pattern=r"^(worker:[123]|workers:refresh)$"))
    application.add_handler(CallbackQueryHandler(edit_preferences_callback, pattern=r"^edit:(style:(dynamic|effects|cinematic|clean)|subtitles|custom|continue)$"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    start_oauth_callback_server()
    logger.info("TohaPlay AI Clipper PRO started")
    application.run_polling()


if __name__ == "__main__":
    main()
