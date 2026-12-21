import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen


MAX_BANNER_BYTES = 10 * 1024 * 1024


def download_banner(url, job_dir):
    """Download a public image URL safely and identify its actual image format."""
    parsed = urlparse(str(url).strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Ссылка на баннер должна начинаться с https:// или http://.")

    request = Request(
        str(url).strip(),
        headers={"User-Agent": "Mozilla/5.0 TohaPlay AI Clipper", "Accept": "image/*"},
    )
    try:
        with urlopen(request, timeout=25) as response:
            final_url = urlparse(response.geturl())
            if final_url.scheme not in ("http", "https") or not final_url.hostname:
                raise ValueError("Ссылка перенаправляет на недопустимый адрес.")
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].lower()
            data = response.read(MAX_BANNER_BYTES + 1)
    except Exception as exc:
        raise RuntimeError("Не удалось скачать баннер по этой ссылке. Проверь, что ссылка открывает изображение.") from exc

    if len(data) > MAX_BANNER_BYTES:
        raise ValueError("Файл баннера больше 10 МБ. Используй изображение меньшего размера.")

    if data.startswith(b"\\x89PNG\\r\\n\\x1a\\n"):
        suffix = ".png"
    elif data.startswith(b"\\xff\\xd8\\xff"):
        suffix = ".jpg"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        suffix = ".gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        suffix = ".webp"
    else:
        raise ValueError(
            "По ссылке не найдено изображение PNG, JPG, GIF или WEBP. "
            "Отправь прямую ссылку на файл баннера."
        )

    if not content_type.startswith("image/") and content_type not in ("application/octet-stream", "binary/octet-stream"):
        raise ValueError("Ссылка ведёт не на изображение. Нужна прямая ссылка на файл баннера.")

    job_dir = Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    output = job_dir / ("campaign_banner" + suffix)
    output.write_bytes(data)
    return output


def banner_display_settings(campaign_text, clip_duration):
    """Use explicit Prime Oracles placement/timing instructions when present."""
    text = str(campaign_text or "").lower()
    position = "top-right"
    patterns = (
        ("top-left", r"top[ -]?left|верхн\w*\s+лев\w*|сверху\s+слева"),
        ("top-right", r"top[ -]?right|верхн\w*\s+прав\w*|сверху\s+справа"),
        ("bottom-left", r"bottom[ -]?left|нижн\w*\s+лев\w*|снизу\s+слева"),
        ("bottom-right", r"bottom[ -]?right|нижн\w*\s+прав\w*|снизу\s+справа"),
        ("center", r"\bcenter\b|по центру|в центре"),
    )
    for candidate, pattern in patterns:
        if re.search(pattern, text):
            position = candidate
            break

    start = 0.0
    end = float(clip_duration)
    first_match = re.search(r"(?:first|первые?)\s+(\d{1,3})\s*(?:seconds?|секунд\w*)", text)
    last_match = re.search(r"(?:last|последние?)\s+(\d{1,3})\s*(?:seconds?|секунд\w*)", text)
    if first_match:
        end = min(end, float(first_match.group(1)))
    elif last_match:
        start = max(0.0, end - float(last_match.group(1)))

    return position, start, max(start, end)


def apply_banner_overlay(video_path, banner_path, campaign_text=""):
    """Burn the campaign banner into the rendered vertical clip."""
    video_path = Path(video_path)
    banner_path = Path(banner_path)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
        capture_output=True, text=True,
    )
    try:
        duration = float(probe.stdout.strip())
    except (TypeError, ValueError):
        raise RuntimeError("Не удалось определить длительность ролика для вставки баннера.")

    position, start, end = banner_display_settings(campaign_text, duration)
    coords = {
        "top-left": ("30", "30"),
        "top-right": ("W-w-30", "30"),
        "bottom-left": ("30", "H-h-30"),
        "bottom-right": ("W-w-30", "H-h-30"),
        "center": ("(W-w)/2", "(H-h)/2"),
    }
    x, y = coords[position]
    temp_path = video_path.with_name(video_path.stem + "_with_banner.mp4")
    enable = f"between(t,{start:.3f},{end:.3f})"
    filter_graph = (
        "[1:v]scale=280:360:force_original_aspect_ratio=decrease,"
        "format=rgba[banner];"
        f"[0:v][banner]overlay=x={x}:y={y}:enable='{enable}'[v]"
    )
    command = [
        "ffmpeg", "-y", "-i", str(video_path),
        "-loop", "1", "-framerate", "30", "-i", str(banner_path),
        "-filter_complex", filter_graph,
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-pix_fmt", "yuv420p", "-c:a", "copy",
        "-shortest", "-movflags", "+faststart", str(temp_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not temp_path.exists() or temp_path.stat().st_size == 0:
        temp_path.unlink(missing_ok=True)
        details = (result.stderr or "FFmpeg не вернул подробности")[-1800:]
        raise RuntimeError("Не удалось вставить баннер в видео: " + details)
    temp_path.replace(video_path)
