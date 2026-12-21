import subprocess
from pathlib import Path
from urllib.parse import urlparse

import gdown
import yt_dlp


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
MAX_CAMPAIGN_VIDEO_BYTES = 250 * 1024 * 1024


def download_campaign_video(asset_url, job_dir, campaign_text=""):
    """Download a campaign asset from a public Drive folder/file or a YouTube URL."""
    job_dir = Path(job_dir)
    folder = job_dir / "campaign_materials"
    folder.mkdir(parents=True, exist_ok=True)
    url = str(asset_url).strip()
    host = (urlparse(url).hostname or "").lower()
    candidates = []

    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"):
        options = {
            "outtmpl": str(folder / "campaign_ad.%(ext)s"),
            "format": "best[ext=mp4]/best",
            "merge_output_format": "mp4",
            "noplaylist": True, "quiet": True, "no_warnings": True,
            "max_filesize": MAX_CAMPAIGN_VIDEO_BYTES,
        }
        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                downloader.download([url])
        except Exception as exc:
            raise RuntimeError("Не удалось скачать рекламное видео с YouTube. Проверь доступность ссылки.") from exc
    else:
        try:
            # Public Drive folders are downloaded as a batch; direct file URLs
            # are also supported by gdown.
            if "drive.google.com/drive/folders/" in url or "drive.google.com/drive/u/" in url:
                gdown.download_folder(
                    url=url, output=str(folder), quiet=True,
                    use_cookies=False, remaining_ok=True,
                )
            elif "drive.google.com" in host:
                target = folder / "campaign_ad"
                gdown.download(url=url, output=str(target), quiet=True, fuzzy=True)
            else:
                raise RuntimeError("Поддерживаются публичные ссылки Google Drive и YouTube.")
        except Exception as exc:
            raise RuntimeError(
                "Не удалось скачать рекламный материал. Для Google Drive включи доступ «Все, у кого есть ссылка — Читатель»."
            ) from exc

    candidates = []
    for path in folder.rglob("*"):
        if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
            if path.stat().st_size > MAX_CAMPAIGN_VIDEO_BYTES:
                continue
            candidates.append(path)

    if not candidates:
        raise RuntimeError(
            "В открытой папке Google Drive не найдено видео MP4, MOV, MKV или WEBM "
            "до 250 МБ. Проверь, что рекламный ролик лежит непосредственно в папке."
        )

    # Prefer the most recently modified video; stable name ordering breaks ties.
    candidates.sort(key=lambda item: (item.stat().st_mtime, item.name.lower()), reverse=True)
    return candidates[0]


def _has_audio(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _duration(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True,
    )
    try:
        value = float(result.stdout.strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Не удалось определить длительность рекламного видео.") from exc
    if value <= 0:
        raise RuntimeError("Рекламное видео имеет некорректную длительность.")
    return value


def insert_campaign_video(main_video, ad_video, campaign_text=""):
    """Insert the complete campaign video at the campaign-required mid-roll point."""
    main_video = Path(main_video)
    ad_video = Path(ad_video)
    main_duration = _duration(main_video)
    ad_duration = _duration(ad_video)
    # Default to a mid-roll for the short-form campaign clips. The source video\n    # is split around the full creative, so its picture and sound pause during it.\n    insert_at = main_duration / 2.0
    temp = main_video.with_name(main_video.stem + "_with_campaign_ad.mp4")

    main_has_audio = _has_audio(main_video)
    ad_has_audio = _has_audio(ad_video)
    command = ["ffmpeg", "-y", "-threads", "2", "-i", str(main_video), "-i", str(ad_video)]
    if not ad_has_audio:
        command += ["-f", "lavfi", "-t", f"{ad_duration:.3f}",
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    if not main_has_audio:
        command += ["-f", "lavfi", "-t", f"{main_duration:.3f}",
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]

    ad_audio_input = 2 if ad_has_audio else 2
    main_silence_input = (3 if not ad_has_audio else 2) if not main_has_audio else None
    if main_has_audio:
        main_audio_before = (
            f"[0:a]atrim=start=0:end={insert_at:.3f},asetpts=PTS-STARTPTS,"
            "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[ab];"
        )
        main_audio_after = (
            f"[0:a]atrim=start={insert_at:.3f},asetpts=PTS-STARTPTS,"
            "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[ac];"
        )
    else:
        main_audio_before = (
            f"[{main_silence_input}:a]atrim=start=0:end={insert_at:.3f},"
            "asetpts=PTS-STARTPTS[ab];"
        )
        main_audio_after = (
            f"[{main_silence_input}:a]atrim=start={insert_at:.3f},"
            "asetpts=PTS-STARTPTS[ac];"
        )

    if ad_has_audio:
        ad_audio = (
            "[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            "atrim=duration=" + f"{ad_duration:.3f}" + ",asetpts=PTS-STARTPTS[aa];"
        )
    else:
        ad_audio = (
            f"[{ad_audio_input}:a]atrim=duration={ad_duration:.3f},"
            "asetpts=PTS-STARTPTS[aa];"
        )

    graph = (
        f"[0:v]trim=start=0:end={insert_at:.3f},setpts=PTS-STARTPTS[vb];"
        f"[1:v]scale=900:1500:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps=30,"
        "format=yuv420p,setpts=PTS-STARTPTS[va];"
        f"[0:v]trim=start={insert_at:.3f},setpts=PTS-STARTPTS[vc];"
        "[vb][va][vc]concat=n=3:v=1:a=0[v];"
        + main_audio_before + ad_audio + main_audio_after
        + "[ab][aa][ac]concat=n=3:v=0:a=1[a]"
    )

    command += [
        "-filter_complex_threads", "1", "-filter_complex", graph,
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-pix_fmt", "yuv420p", "-r", "30",
        "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart", str(temp),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not temp.exists() or temp.stat().st_size == 0:
        temp.unlink(missing_ok=True)
        raise RuntimeError(
            "Не удалось вставить рекламное видео целиком: "
            + (result.stderr or "ошибка FFmpeg")[-2200:]
        )
    temp.replace(main_video)
    return ad_duration
