import subprocess
from pathlib import Path

import gdown


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
MAX_CAMPAIGN_VIDEO_BYTES = 250 * 1024 * 1024


def download_campaign_video(folder_url, job_dir):
    """Download the public Google Drive folder and select its campaign video."""
    job_dir = Path(job_dir)
    folder = job_dir / "campaign_materials"
    folder.mkdir(parents=True, exist_ok=True)

    try:
        downloaded = gdown.download_folder(
            url=str(folder_url).strip(),
            output=str(folder),
            quiet=True,
            use_cookies=False,
            remaining_ok=True,
        )
    except Exception as exc:
        raise RuntimeError(
            "Не удалось открыть папку Google Drive. Проверь доступ «Все, у кого есть ссылка — Читатель»."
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


def insert_campaign_video(main_video, ad_video):
    """Pause the CS clip at its midpoint and play the complete campaign video."""
    main_video = Path(main_video)
    ad_video = Path(ad_video)
    main_duration = _duration(main_video)
    ad_duration = _duration(ad_video)
    insert_at = main_duration / 2.0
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
        f"[1:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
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
