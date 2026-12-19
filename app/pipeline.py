import base64
import json
import shutil
import subprocess
from pathlib import Path

import yt_dlp
from openai import OpenAI

from .config import settings


def run_ffmpeg(command):
    result = subprocess.run(
        command,
        capture_output=True,
        text=True
    )

    if result.returncode != 0:
        raise RuntimeError(
            "Ошибка FFmpeg: " + (result.stderr or "")[-2000:]
        )


def download_source(url, job_dir):
    job_dir.mkdir(parents=True, exist_ok=True)

    options = {
        "outtmpl": str(job_dir / "source.%(ext)s"),
        # Prefer a single combined stream: some YouTube videos do not expose
        # separate video/audio formats to yt-dlp. Fall back to the best
        # available format instead of failing on a strict format selector.
        "format": "best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
    }

    # Optional YouTube login cookies are supplied as a base64-encoded
    # Railway variable; never commit the cookie file to the repository.
    if settings.youtube_cookies_base64:
        cookies_file = job_dir / "youtube_cookies.txt"
        try:
            cookies_file.write_bytes(
                base64.b64decode(settings.youtube_cookies_base64, validate=True)
            )
            cookies_file.chmod(0o600)
        except Exception as exc:
            raise RuntimeError(
                "Переменная YOUTUBE_COOKIES_BASE64 содержит некорректные данные."
            ) from exc
        options["cookiefile"] = str(cookies_file)

    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=False)

        duration = int(info.get("duration") or 0)

        if duration > settings.max_source_minutes * 60:
            raise ValueError(
                f"Видео длиннее разрешённого лимита "
                f"{settings.max_source_minutes} минут."
            )

        downloader.download([url])

    videos = [
        file for file in job_dir.glob("source.*")
        if file.suffix.lower() in (
            ".mp4", ".mkv", ".webm", ".mov"
        )
    ]

    if not videos:
        raise RuntimeError("Не удалось найти скачанное видео.")

    return videos[0]


def extract_audio(video, job_dir):
    audio = job_dir / "audio.wav"

    run_ffmpeg([
        "ffmpeg",
        "-y",
        "-i", str(video),
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-c:a", "pcm_s16le",
        str(audio)
    ])

    return audio


def split_audio(audio, job_dir):
    chunks_dir = job_dir / "audio_chunks"
    chunks_dir.mkdir(exist_ok=True)

    run_ffmpeg([
        "ffmpeg",
        "-y",
        "-i", str(audio),
        "-f", "segment",
        "-segment_time", "300",
        "-c", "copy",
        str(chunks_dir / "chunk_%03d.wav")
    ])

    return sorted(chunks_dir.glob("chunk_*.wav"))


def transcribe_video(video, job_dir, client):
    audio = extract_audio(video, job_dir)
    chunks = split_audio(audio, job_dir)

    transcript_parts = []

    for index, chunk in enumerate(chunks):
        start_time = index * 300

        with chunk.open("rb") as audio_file:
            result = client.audio.transcriptions.create(
                model="gpt-4o-mini-transcribe",
                file=audio_file
            )

        transcript_parts.append(
            f"\n[Фрагмент примерно с {start_time} секунды]\n"
            f"{result.text}"
        )

    return "\n".join(transcript_parts)


def select_highlight(transcript, brief, client, campaign_text=""):
    prompt = f"""
Ты профессиональный монтажёр коротких вертикальных видео.

Твоя задача — найти самый интересный фрагмент исходного видео.

Учитывай:
- пожелания пользователя;
- эмоциональные моменты;
- интересные истории;
- неожиданные высказывания;
- юмор и сильные реакции;
- возможность заинтересовать зрителя с первых секунд.

Не выдумывай события и не добавляй информацию,
которой нет в расшифровке.

В расшифровке указаны приблизительные временные отметки
начала пятиминутных фрагментов.

Верни только JSON:

{{
  "start_seconds": 0,
  "end_seconds": 40,
  "title": "Название ролика",
  "reason": "Почему выбран этот момент"
}}

Длительность ролика должна быть от 20 до 60 секунд.
Время указывай в секундах от начала исходного видео.

Условия кампании Prime Oracles (соблюдай их при выборе фрагмента; не выдумывай требования):
{campaign_text[:12000]}

Пожелания пользователя:
{brief}

Расшифровка:
{transcript[:60000]}
"""

    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {"role": "user", "content": prompt}
        ],
        response_format={"type": "json_object"},
        temperature=0.3
    )

    data = json.loads(
        response.choices[0].message.content
    )

    start = max(
        0,
        int(float(data.get("start_seconds", 0)))
    )

    end = int(float(data.get("end_seconds", start + 40)))

    if end <= start:
        end = start + 40

    if end - start > settings.max_clip_seconds:
        end = start + settings.max_clip_seconds

    return {
        "start_seconds": start,
        "end_seconds": end,
        "title": str(data.get("title", "Short"))[:100],
        "reason": str(data.get("reason", ""))[:500]
    }


def render_vertical(video, selection, output):
    start = selection["start_seconds"]
    duration = selection["end_seconds"] - start

    run_ffmpeg([
        "ffmpeg",
        "-y",
        "-ss", str(start),
        "-i", str(video),
        "-t", str(duration),
        "-vf",
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        str(output)
    ])


def create_clip(source_url, brief, job_id, campaign_text=""):
    if not settings.openai_api_key:
        raise RuntimeError("Не задан OPENAI_API_KEY.")

    client = OpenAI(
        api_key=settings.openai_api_key
    )

    job_dir = Path(settings.work_dir) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    video = download_source(source_url, job_dir)

    transcript = transcribe_video(
        video,
        job_dir,
        client
    )

    selection = select_highlight(
        transcript,
        brief,
        client,
        campaign_text
    )

    output = job_dir / "final_short.mp4"

    render_vertical(
        video,
        selection,
        output
    )

    return output, selection
