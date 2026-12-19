import base64
import http.cookiejar
import json
import logging
import shutil
import subprocess
import textwrap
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
        # Prefer the best video (with audio when already combined) plus audio;
        # fall back to a single combined stream when separate streams are absent.
        "format": "bestvideo*+bestaudio/best",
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

        # Log cookie-file diagnostics without ever exposing cookie values.
        try:
            jar = http.cookiejar.MozillaCookieJar(str(cookies_file))
            jar.load(ignore_discard=True, ignore_expires=True)
            youtube_cookies = [
                cookie for cookie in jar
                if cookie.domain.lstrip(".").lower() in ("youtube.com", "google.com")
                or cookie.domain.lstrip(".").lower().endswith(".youtube.com")
            ]
            active_youtube_cookies = [
                cookie for cookie in youtube_cookies
                if not cookie.is_expired()
            ]
            auth_names = {"SID", "SAPISID", "__Secure-1PSID", "LOGIN_INFO"}
            found_auth_names = sorted({
                cookie.name for cookie in active_youtube_cookies
                if cookie.name in auth_names
            })
            logging.getLogger(__name__).info(
                "YouTube cookies loaded: total=%d, active=%d, auth_cookie_names=%s",
                len(youtube_cookies),
                len(active_youtube_cookies),
                ",".join(found_auth_names) or "none"
            )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Could not inspect YouTube cookie file (%s). Cookie values are not logged.",
                type(exc).__name__
            )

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
    all_segments = []

    for index, chunk in enumerate(chunks):
        start_time = index * 300

        with chunk.open("rb") as audio_file:
            result = client.audio.transcriptions.create(
                model="whisper-1",
                response_format="verbose_json",
                timestamp_granularities=["segment"],
                file=audio_file
            )

        transcript_parts.append(
            f"\n[Фрагмент примерно с {start_time} секунды]\n"
            f"{result.text}"
        )

        for segment in (getattr(result, "segments", None) or []):
            if isinstance(segment, dict):
                segment_start = segment.get("start", 0)
                segment_end = segment.get("end", 0)
                segment_text = segment.get("text", "")
            else:
                segment_start = getattr(segment, "start", 0)
                segment_end = getattr(segment, "end", 0)
                segment_text = getattr(segment, "text", "")

            all_segments.append({
                "start": float(segment_start) + start_time,
                "end": float(segment_end) + start_time,
                "text": str(segment_text).strip()
            })

    return {
        "text": "\n".join(transcript_parts),
        "segments": all_segments
    }


def ass_timestamp(seconds):
    centiseconds = max(0, int(round(seconds * 100)))
    hours, remainder = divmod(centiseconds, 360000)
    minutes, remainder = divmod(remainder, 6000)
    whole_seconds, fraction = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{fraction:02d}"


def create_ass_subtitles(segments, selection, output):
    clip_start = selection["start_seconds"]
    clip_end = selection["end_seconds"]

    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TikTok,Arial,54,&H00FFFFFF,&H0000FFFF,&H00101010,&H90000000,1,0,0,0,100,100,0,0,1,4,1,2,90,90,190,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    for segment in segments:
        start = max(float(segment["start"]), clip_start)
        end = min(float(segment["end"]), clip_end)
        caption = str(segment.get("text", "")).strip()

        if not caption or end <= start:
            continue

        caption = caption.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")
        lines = textwrap.wrap(caption, width=34) or [caption]
        caption = r"\N".join(lines[:2])

        events.append(
            f"Dialogue: 0,{ass_timestamp(start - clip_start)},"
            f"{ass_timestamp(end - clip_start)},TikTok,,0,0,0,,{caption}"
        )

    output.write_text(header + "\n".join(events) + "\n", encoding="utf-8")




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


def render_vertical(video, selection, output, segments):
    start = selection["start_seconds"]
    duration = selection["end_seconds"] - start
    subtitles_file = output.with_suffix(".ass")
    create_ass_subtitles(segments, selection, subtitles_file)

    subtitle_path = (
        str(subtitles_file)
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
    )

    video_filter = (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=24:12,eq=brightness=-0.22[background];"
        "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[foreground];"
        f"[background][foreground]overlay=(W-w)/2:(H-h)/2,"
        f"ass='{subtitle_path}'[v]"
    )

    run_ffmpeg([
        "ffmpeg",
        "-y",
        "-ss", str(start),
        "-i", str(video),
        "-t", str(duration),
        "-filter_complex", video_filter,
        "-map", "[v]",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "21",
        "-c:a", "aac",
        "-b:a", "160k",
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

    transcript_data = transcribe_video(
        video,
        job_dir,
        client
    )

    selection = select_highlight(
        transcript_data["text"],
        brief,
        client,
        campaign_text
    )

    output = job_dir / "final_short.mp4"

    render_vertical(
        video,
        selection,
        output,
        transcript_data["segments"]
    )

    return output, selection
