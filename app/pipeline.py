import base64
import http.cookiejar
import json
import logging
import shutil
import subprocess
import textwrap
import wave
from pathlib import Path

import yt_dlp
from openai import OpenAI

from .config import settings
from .campaign_video import download_campaign_video, insert_campaign_video


def run_ffmpeg(command):
    result = subprocess.run(
        command,
        capture_output=True,
        text=True
    )

    if result.returncode != 0:
        stderr = result.stderr or "(FFmpeg не вернул текст ошибки)"
        logger = logging.getLogger(__name__)
        logger.error("FFmpeg command failed (exit=%s): %s", result.returncode, command)
        logger.error("Full FFmpeg stderr (last 8000 chars):\n%s", stderr[-8000:])

        # Preserve the actual final diagnostic lines instead of filtering only
        # on English words; FFmpeg may emit localized or context-specific errors.
        tail = "\n".join(stderr.splitlines()[-28:])
        raise RuntimeError(
            f"Ошибка FFmpeg (код {result.returncode}). Последние строки:\n{tail[-3500:]}"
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


def format_clock(seconds):
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, whole_seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}"
    return f"{minutes:02d}:{whole_seconds:02d}"


def transcribe_audio_file(audio_path, client, offset_seconds=0):
    with Path(audio_path).open("rb") as audio_file:
        result = client.audio.transcriptions.create(
            model="whisper-1",
            response_format="verbose_json",
            timestamp_granularities=["segment"],
            file=audio_file
        )

    segments = []
    for segment in (getattr(result, "segments", None) or []):
        if isinstance(segment, dict):
            segment_start = segment.get("start", 0)
            segment_end = segment.get("end", 0)
            segment_text = segment.get("text", "")
        else:
            segment_start = getattr(segment, "start", 0)
            segment_end = getattr(segment, "end", 0)
            segment_text = getattr(segment, "text", "")

        segment_text = str(segment_text).strip()
        if not segment_text:
            continue
        segments.append({
            "start": float(segment_start) + offset_seconds,
            "end": float(segment_end) + offset_seconds,
            "text": segment_text
        })

    segments.sort(key=lambda item: item["start"])
    transcript = "\n".join(
        f"[{format_clock(item['start'])}] {item['text']}"
        for item in segments
    )
    if not transcript:
        transcript = str(getattr(result, "text", "") or "")
    return {"text": transcript, "segments": segments}


def transcribe_video(video, job_dir, client):
    audio = extract_audio(video, job_dir)
    chunks = split_audio(audio, job_dir)

    transcript_parts = []
    all_segments = []

    for index, chunk in enumerate(chunks):
        chunk_data = transcribe_audio_file(chunk, client, index * 300)
        if chunk_data["text"]:
            transcript_parts.append(chunk_data["text"])
        all_segments.extend(chunk_data["segments"])

    all_segments.sort(key=lambda item: item["start"])
    return {
        "text": "\n".join(transcript_parts),
        "segments": all_segments
    }


def create_scout_audio_chunks(audio, job_dir, sample_interval=120, sample_duration=12):
    """Build small WAV batches from short, evenly spaced samples of a long video."""
    scout_dir = job_dir / "scout_audio"
    scout_dir.mkdir(parents=True, exist_ok=True)

    chunks = []
    group = []
    group_number = 0

    with wave.open(str(audio), "rb") as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        total_frames = source.getnframes()
        total_duration = total_frames / float(sample_rate)
        frame_size = channels * sample_width
        silence_frames = int(sample_rate * 0.5)

        for start_second in range(0, int(total_duration) + 1, sample_interval):
            start_frame = int(start_second * sample_rate)
            if start_frame >= total_frames:
                break

            source.setpos(start_frame)
            requested_frames = min(
                int(sample_duration * sample_rate),
                total_frames - start_frame
            )
            audio_data = source.readframes(requested_frames)
            actual_frames = len(audio_data) // frame_size
            if actual_frames <= 0:
                continue

            group.append({
                "data": audio_data,
                "frames": actual_frames,
                "source_start": start_frame / float(sample_rate)
            })

            # Each upload stays comfortably below the transcription API's 25 MB limit.
            if len(group) >= 35:
                chunks.append(_write_scout_group(
                    group, scout_dir, group_number, channels,
                    sample_width, sample_rate, silence_frames
                ))
                group_number += 1
                group = []

        if group:
            chunks.append(_write_scout_group(
                group, scout_dir, group_number, channels,
                sample_width, sample_rate, silence_frames
            ))

    sampled_seconds = sum(
        sample["audio_end"] - sample["audio_start"]
        for chunk in chunks for sample in chunk["samples"]
    )
    return chunks, total_duration, sampled_seconds


def _write_scout_group(group, scout_dir, group_number, channels,
                       sample_width, sample_rate, silence_frames):
    output = scout_dir / f"scout_{group_number:03d}.wav"
    frame_size = channels * sample_width
    audio_cursor_frames = 0
    sample_metadata = []
    silence = b"\x00" * (silence_frames * frame_size)

    with wave.open(str(output), "wb") as destination:
        destination.setnchannels(channels)
        destination.setsampwidth(sample_width)
        destination.setframerate(sample_rate)

        for index, sample in enumerate(group):
            sample_start = audio_cursor_frames / float(sample_rate)
            destination.writeframes(sample["data"])
            audio_cursor_frames += sample["frames"]
            sample_end = audio_cursor_frames / float(sample_rate)

            sample_metadata.append({
                "audio_start": sample_start,
                "audio_end": sample_end,
                "source_start": sample["source_start"]
            })

            if index < len(group) - 1:
                destination.writeframes(silence)
                audio_cursor_frames += silence_frames

    return {"path": output, "samples": sample_metadata}


def transcribe_scout_video(video, job_dir, client):
    """Transcribe brief samples across a long source, keeping original timestamps."""
    audio = extract_audio(video, job_dir)
    try:
        chunks, duration, sampled_seconds = create_scout_audio_chunks(audio, job_dir)
    finally:
        audio.unlink(missing_ok=True)

    all_segments = []
    for chunk in chunks:
        data = transcribe_audio_file(chunk["path"], client)
        for segment in data["segments"]:
            segment_start = segment["start"]
            segment_end = segment["end"]

            matching_sample = next(
                (
                    sample for sample in chunk["samples"]
                    if segment_start < sample["audio_end"]
                    and segment_end > sample["audio_start"]
                ),
                None
            )
            if matching_sample is None:
                continue

            clipped_start = max(segment_start, matching_sample["audio_start"])
            clipped_end = min(segment_end, matching_sample["audio_end"])
            if clipped_end <= clipped_start:
                continue

            source_start = (
                matching_sample["source_start"]
                + clipped_start - matching_sample["audio_start"]
            )
            source_end = (
                matching_sample["source_start"]
                + clipped_end - matching_sample["audio_start"]
            )
            all_segments.append({
                "start": source_start,
                "end": source_end,
                "text": segment["text"]
            })

    all_segments.sort(key=lambda item: item["start"])
    transcript = "\n".join(
        f"[{format_clock(item['start'])}] {item['text']}"
        for item in all_segments
    )

    return {
        "text": transcript,
        "segments": all_segments,
        "duration_seconds": duration,
        "sampled_seconds": sampled_seconds
    }


def transcribe_video_range(video, job_dir, client, start_seconds, end_seconds):
    """Transcribe only the selected neighborhood of the source video."""
    audio = job_dir / "selected_range.wav"
    run_ffmpeg([
        "ffmpeg", "-y",
        "-ss", f"{start_seconds:.3f}",
        "-i", str(video),
        "-t", f"{max(1, end_seconds - start_seconds):.3f}",
        "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "pcm_s16le",
        str(audio)
    ])
    try:
        return transcribe_audio_file(audio, client, start_seconds)
    finally:
        audio.unlink(missing_ok=True)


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
Style: TikTok,DejaVu Sans,58,&H00FFFFFF,&H0000FFFF,&H00101010,&HB0000000,1,0,0,0,100,100,0,0,1,4,2,2,100,100,230,1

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




def select_highlight(transcript, brief, client, campaign_text="",
                     allowed_range=None, sparse_samples=False, excluded_ranges=None):
    range_instruction = ""
    if allowed_range is not None:
        range_instruction = (
            f"\nВыбирай фрагмент строго внутри временного диапазона "
            f"{int(allowed_range[0])}–{int(allowed_range[1])} секунд."
        )

    sampling_instruction = ""
    if sparse_samples:
        sampling_instruction = """
Это предварительное сканирование длинного видео: в расшифровке есть только
короткие образцы, равномерно взятые из исходника. Найди самый перспективный
момент по содержанию образцов. Выбери область вокруг найденного момента;
следом эта область будет распознана полностью и выбор будет уточнён.
"""

    excluded_ranges = excluded_ranges or []
    exclusion_instruction = ""
    if excluded_ranges:
        ranges_text = ", ".join(
            f"{int(item['start_seconds'])}–{int(item['end_seconds'])} сек."
            for item in excluded_ranges
        )
        exclusion_instruction = (
            "\nОБЯЗАТЕЛЬНО: не выбирай фрагменты, пересекающиеся с уже использованными "
            f"диапазонами: {ranges_text}. Найди другой самостоятельный момент."
        )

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
Название и объяснение выбранного момента пиши на русском языке.

Временные метки возле фраз указывают время в исходном видео.
{sampling_instruction}
{range_instruction}
{exclusion_instruction}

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

    data = json.loads(response.choices[0].message.content)

    start = max(0, int(float(data.get("start_seconds", 0))))
    end = int(float(data.get("end_seconds", start + 40)))

    if end <= start:
        end = start + 40

    if allowed_range is not None:
        lower = max(0, int(allowed_range[0]))
        upper = max(lower + 20, int(allowed_range[1]))
        start = max(lower, min(start, upper - 20))
        end = max(start + 20, min(end, upper))

    if end - start > settings.max_clip_seconds:
        end = start + settings.max_clip_seconds

    if allowed_range is not None:
        end = min(end, int(allowed_range[1]))

    return {
        "start_seconds": start,
        "end_seconds": end,
        "title": str(data.get("title", "Short"))[:100],
        "reason": str(data.get("reason", ""))[:500]
    }


def translate_segments_to_russian(segments, client):
    """Translate only the selected clip subtitles into natural Russian."""
    if not segments:
        return segments

    translated_segments = []
    batch_size = 35

    for offset in range(0, len(segments), batch_size):
        batch = segments[offset:offset + batch_size]
        source_texts = [str(segment.get("text", "")) for segment in batch]

        response = client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Ты профессиональный переводчик субтитров. "
                        "Переводи реплики на естественный русский язык. "
                        "Если фраза уже на русском, сохрани её смысл и формулировку. "
                        "Сохраняй имена, названия игрушек и брендов. "
                        "Не добавляй факты, пояснения или английский перевод. "
                        "Верни JSON-объект с массивом translations той же длины и порядка."
                    )
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {"texts": source_texts},
                        ensure_ascii=False
                    )
                }
            ],
            response_format={"type": "json_object"},
            temperature=0.2
        )

        try:
            data = json.loads(response.choices[0].message.content)
            translations = data.get("translations")
        except (TypeError, ValueError, AttributeError) as exc:
            raise RuntimeError(
                "Не удалось подготовить русские субтитры для YouTube Shorts."
            ) from exc

        if not isinstance(translations, list) or len(translations) != len(batch):
            raise RuntimeError(
                "Переводчик вернул неполный список субтитров. "
                "Повтори обработку ролика."
            )

        for segment, translated in zip(batch, translations):
            text = str(translated).strip()
            if not text:
                text = str(segment.get("text", "")).strip()
            translated_segments.append({
                **segment,
                "text": text
            })

    return translated_segments


def render_vertical(video, selection, output, segments,
                    editing_style="dynamic", burn_subtitles=True):
    start = selection["start_seconds"]
    duration = selection["end_seconds"] - start
    subtitles_file = output.with_suffix(".ass")

    subtitle_filter = ""
    if burn_subtitles:
        create_ass_subtitles(segments, selection, subtitles_file)
        subtitle_path = (
            str(subtitles_file)
            .replace("\\", "\\\\")
            .replace(":", "\\:")
            .replace("'", "\\'")
        )
        subtitle_filter = f",ass='{subtitle_path}'"

    style_filters = {
        "dynamic": "eq=contrast=1.10:saturation=1.16,unsharp=5:5:0.40",
        "effects": "eq=contrast=1.16:saturation=1.28,unsharp=7:7:0.65,vignette=PI/5",
        "cinematic": "eq=contrast=1.08:saturation=0.94:brightness=-0.01,vignette=PI/6",
        "clean": "eq=contrast=1.02:saturation=1.02",
    }
    visual_filter = style_filters.get(editing_style, style_filters["dynamic"])

    # Keep FFmpeg's thread count small: Railway containers may report far more
    # host CPUs than their actual memory/CPU allocation.
    common = [
        "ffmpeg",
        "-y",
        "-threads", "2",
        "-filter_threads", "1",
        "-ss", str(start),
        "-i", str(video),
        "-t", str(duration),
        "-map", "0:a?",
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000",
        "-c:v", "libx264",
        "-threads:v", "2",
        "-preset", "veryfast",
        "-crf", "22",
        "-pix_fmt", "yuv420p",
        "-r", "30",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
    ]

    # First attempt: blurred vertical background and a fitted foreground frame.
    video_filter = (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase:force_divisible_by=2,"
        "crop=1080:1920,boxblur=18:9,eq=brightness=-0.18,"
        "setsar=1,fps=30,format=yuv420p[background];"
        "[fg]scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "setsar=1,fps=30,format=yuv420p[foreground];"
        "[background][foreground]overlay=(W-w)/2:(H-h)/2:shortest=1,"
        "setsar=1,format=yuv420p,"
        + visual_filter
        + subtitle_filter
        + ",fps=30[v]"
    )

    primary_command = (
        common[:]
        + ["-filter_complex_threads", "1", "-filter_complex", video_filter,
           "-map", "[v]", str(output)]
    )

    try:
        run_ffmpeg(primary_command)
        return
    except RuntimeError as primary_error:
        logging.getLogger(__name__).warning(
            "Complex vertical render failed; trying low-memory fallback. %s",
            str(primary_error)[-1200:]
        )
        output.unlink(missing_ok=True)

    # Fallback: one low-memory filter chain. It retains the selected visual style
    # and optionally burns in subtitles, but avoids split/blur/overlay.
    fallback_filter = (
        "scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
        "setsar=1,fps=30,"
        + visual_filter
        + subtitle_filter
        + ",format=yuv420p"
    )
    fallback_command = common[:] + ["-vf", fallback_filter, str(output)]

    try:
        run_ffmpeg(fallback_command)
    except RuntimeError as fallback_error:
        output.unlink(missing_ok=True)
        raise RuntimeError(
            "Не удалось собрать видео даже в упрощённом режиме FFmpeg. "
            "Основная причина: "
            + str(fallback_error)[-2800:]
        ) from fallback_error


def get_video_duration(video):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video)
        ],
        capture_output=True,
        text=True
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Не удалось определить длительность видео: " + (result.stderr or "")[-500:]
        )
    try:
        duration = float(result.stdout.strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Не удалось определить длительность исходного видео.") from exc
    if duration <= 0:
        raise RuntimeError("Исходное видео имеет некорректную длительность.")
    return duration


def _selection_overlaps(selection, ranges):
    start = int(selection["start_seconds"])
    end = int(selection["end_seconds"])
    for item in ranges:
        old_start = int(item["start_seconds"])
        old_end = int(item["end_seconds"])
        overlap = max(0, min(end, old_end) - max(start, old_start))
        shorter = max(1, min(end - start, old_end - old_start))
        if overlap / shorter >= 0.25:
            return True
    return False


def _choose_distinct(transcript, brief, client, campaign_text, excluded_ranges,
                     allowed_range=None, sparse_samples=False):
    for _ in range(4):
        selection = select_highlight(
            transcript, brief, client, campaign_text,
            allowed_range=allowed_range, sparse_samples=sparse_samples,
            excluded_ranges=excluded_ranges,
        )
        if not _selection_overlaps(selection, excluded_ranges):
            return selection
    raise RuntimeError(
        "В исходном видео не удалось найти достаточно разных фрагментов без повторов. "
        "Уменьши количество роликов или выбери более длинное видео."
    )


def create_clips(source_url, brief, job_id, campaign_text="", subtitle_language="original",
                 editing_style="dynamic", subtitles_enabled=True, clip_count=1,
                 excluded_ranges=None, banner_url=None):
    if not settings.openai_api_key:
        raise RuntimeError("Не задан OPENAI_API_KEY.")

    clip_count = max(1, min(10, int(clip_count)))
    excluded_ranges = list(excluded_ranges or [])
    client = OpenAI(api_key=settings.openai_api_key)
    job_dir = Path(settings.work_dir) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    video = download_source(source_url, job_dir)
    campaign_video_path = download_campaign_video(banner_url, job_dir, campaign_text) if banner_url else None
    logger = logging.getLogger(__name__)
    duration = get_video_duration(video)
    source_minutes = duration / 60.0
    selections = []

    if source_minutes <= 15:
        transcript_data = transcribe_video(video, job_dir, client)
        for _ in range(clip_count):
            selection = _choose_distinct(
                transcript_data["text"], brief, client, campaign_text, excluded_ranges,
                allowed_range=(0, int(duration))
            )
            selections.append((selection, transcript_data))
            excluded_ranges.append({"start_seconds": selection["start_seconds"], "end_seconds": selection["end_seconds"]})
    else:
        scout_data = transcribe_scout_video(video, job_dir, client)
        if not scout_data["text"].strip():
            transcript_data = transcribe_video(video, job_dir, client)
            for _ in range(clip_count):
                selection = _choose_distinct(
                    transcript_data["text"], brief, client, campaign_text, excluded_ranges,
                    allowed_range=(0, int(duration))
                )
                selections.append((selection, transcript_data))
                excluded_ranges.append({"start_seconds": selection["start_seconds"], "end_seconds": selection["end_seconds"]})
        else:
            for _ in range(clip_count):
                candidate = _choose_distinct(
                    scout_data["text"], brief, client, campaign_text, excluded_ranges,
                    allowed_range=(0, int(duration)), sparse_samples=True
                )
                detail_padding = 90
                detail_start = max(0, candidate["start_seconds"] - detail_padding)
                detail_end = min(int(duration), candidate["end_seconds"] + detail_padding)
                detail_data = transcribe_video_range(video, job_dir, client, detail_start, detail_end)
                if not detail_data["text"].strip():
                    excluded_ranges.append({"start_seconds": candidate["start_seconds"], "end_seconds": candidate["end_seconds"]})
                    continue
                selection = _choose_distinct(
                    detail_data["text"], brief, client, campaign_text, excluded_ranges,
                    allowed_range=(detail_start, detail_end)
                )
                selections.append((selection, detail_data))
                excluded_ranges.append({"start_seconds": selection["start_seconds"], "end_seconds": selection["end_seconds"]})

    outputs = []
    for index, (selection, clip_transcript_data) in enumerate(selections, start=1):
        render_segments = [
            segment for segment in clip_transcript_data["segments"]
            if float(segment.get("start", 0)) < selection["end_seconds"]
            and float(segment.get("end", 0)) > selection["start_seconds"]
        ]
        if not subtitles_enabled or subtitle_language == "none":
            render_segments = []
        elif subtitle_language == "ru":
            render_segments = translate_segments_to_russian(render_segments, client)
        output = job_dir / f"final_short_{index:02d}.mp4"
        render_vertical(video, selection, output, render_segments,
                        editing_style=editing_style, burn_subtitles=subtitles_enabled)
        if campaign_video_path:
            insert_campaign_video(output, campaign_video_path)
        outputs.append((output, selection))

    if not outputs:
        raise RuntimeError("Не удалось найти новые уникальные фрагменты. Попробуй другое видео.")
    if len(outputs) < clip_count:
        logger.warning("Only %d of %d requested distinct clips were found.", len(outputs), clip_count)
    return outputs
