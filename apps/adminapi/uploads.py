"""
Files uploaded in the admin gallery.

The original is kept under MEDIA_ROOT/uploads/<year>/<month>/<id>.<ext>.
Photos (jpg, png, webp, bmp, tiff) also get the site's WebP versions at
/img/u/<id> right away (images.build), like the old panel converted uploads
to WebP; gif, svg, ico are served as uploaded from /media/.
Videos (mov, mp4, etc.) are automatically transcoded to web-optimized MP4
with H.264 codec and FastStart (moov atom at byte 0) for zero-latency streaming.
FileMedia keeps a relative path (/media/uploads/..., /img/u/<id>); the API adds
the current PUBLIC_MEDIA_BASE_URL when answering, so a new domain or a CDN
needs no change in the data.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from apps.website import images
from apps.website.models import Banner, FileFormat, FileMedia, MediaAttachment

logger = logging.getLogger(__name__)

CONVERT_IMAGES = {"jpg", "jpeg", "png", "webp", "bmp", "tiff", "tif"}
CONVERT_VIDEOS = {"mov", "mp4", "m4v", "mkv", "avi", "webm", "flv", "wmv"}


class UploadError(ValueError):
    pass


def get_ffmpeg_binary() -> str | None:
    """Find system ffmpeg or fallback to imageio-ffmpeg bundled binary."""
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _probe_video(ffmpeg_bin: str, video: Path) -> tuple[str, str]:
    """Parse (codec, pix_fmt) from `ffmpeg -i` stderr (no ffprobe binary required)."""
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-i", str(video)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, timeout=15,
        )
        text = proc.stderr or ""
    except Exception:
        return "", ""
    match = re.search(r"Stream #.*Video:\s*([a-zA-Z0-9_]+)(?:[^,\n]*),\s*([a-zA-Z0-9_]+)", text)
    if not match:
        return "", ""
    return match.group(1).lower(), match.group(2).lower()


def _is_web_ready_h264(codec: str, pix_fmt: str) -> bool:
    return codec == "h264" and pix_fmt in {"yuv420p", "yuvj420p"}


MAX_DESKTOP_VIDEO_WIDTH = 1280
_VIDEO_JOB_LOCK = threading.Lock()


def optimize_video(target_path: Path, *, build_mobile: bool = False) -> tuple[Path, bool]:
    """
    Prepare uploaded video for web streaming:
    - If already H.264 + yuv420p: stream-copy remux with +faststart (~0.2s, zero CPU spike!).
    - Otherwise (HEVC/ProRes/.mov/etc.): downscale to max 1280px wide and transcode with
      libx264 -preset superfast -threads 1 so limited containers finish quickly.
    Returns (output_path, ok).
    """
    ffmpeg_bin = get_ffmpeg_binary()
    if not ffmpeg_bin:
        logger.warning("ffmpeg binary not found; keeping original video: %s", target_path)
        return target_path, False

    codec, pix_fmt = _probe_video(ffmpeg_bin, target_path)
    output_path = target_path.with_suffix(".mp4")
    temp_output = target_path.parent / f"tmp_{output_path.name}"

    if _is_web_ready_h264(codec, pix_fmt):
        logger.info("video probe: path=%s codec=%s pix_fmt=%s -> faststart remux", target_path, codec, pix_fmt)
        cmd = [
            ffmpeg_bin, "-y",
            "-i", str(target_path),
            "-map", "0:v:0", "-map", "0:a?",
            "-c", "copy",
            "-movflags", "+faststart",
            str(temp_output),
        ]
        timeout = 60
    else:
        logger.info("video probe: path=%s codec=%s pix_fmt=%s -> transcode", target_path, codec or "unknown", pix_fmt or "unknown")
        cmd = [
            ffmpeg_bin, "-y",
            "-threads", "1",
            "-i", str(target_path),
            "-map", "0:v:0", "-map", "0:a?",
            "-vf", f"scale='min({MAX_DESKTOP_VIDEO_WIDTH},iw)':-2",
            "-c:v", "libx264",
            "-crf", "24",
            "-preset", "superfast",
            "-threads", "1",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            "-c:a", "aac",
            "-b:a", "96k",
            str(temp_output),
        ]
        timeout = 600

    try:
        subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        temp_output.replace(output_path)
        if target_path != output_path and target_path.exists():
            target_path.unlink(missing_ok=True)

        make_video_variants(output_path, ffmpeg_bin, include_mobile=build_mobile)
        return output_path, True
    except Exception as exc:
        temp_output.unlink(missing_ok=True)
        logger.exception("Failed to optimize video %s, keeping original: %s", target_path, exc)
        # Still try to extract a poster from the original file so previews aren't blank.
        make_video_variants(target_path, ffmpeg_bin, include_mobile=False)
        return target_path, False


# Phone screens are ~412 CSS px wide at 1.75-3x density, so the phone poster and
# video need ~1000 px to look sharp; 640 px was visibly soft.
POSTER_WIDTH, POSTER_MOBILE_WIDTH, POSTER_QUALITY = 1280, 1080, 80
MOBILE_VIDEO_WIDTH, MOBILE_VIDEO_CRF = 960, 25


def make_mobile_video(video: Path, ffmpeg_bin: str | None = None) -> None:
    """Builds <stem>_mobile.mp4 (smaller, muted, faststart) for mobile playback."""
    ffmpeg_bin = ffmpeg_bin or get_ffmpeg_binary()
    if not ffmpeg_bin or not video.exists():
        return
    output = video.with_name(f"{video.stem}_mobile.mp4")
    temp = video.with_name(f"tmp_{output.name}")
    try:
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-threads", "1", "-i", str(video),
                "-vf", f"scale='min({MOBILE_VIDEO_WIDTH},iw)':-2",
                "-c:v", "libx264", "-crf", str(MOBILE_VIDEO_CRF),
                "-preset", "superfast", "-threads", "1", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", "-an",
                str(temp),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=600, check=True,
        )
        temp.replace(output)
    except Exception as exc:
        temp.unlink(missing_ok=True)
        logger.warning("Could not generate mobile video for %s: %s", video, exc)


def _status_path(file_media_id: int) -> Path:
    return Path(settings.MEDIA_ROOT) / "uploads" / ".status" / f"{int(file_media_id)}.json"


def write_video_status(
    file_media_id: int,
    state: str,
    *,
    url: str = "",
    poster_url: str = "",
    error: str = "",
) -> None:
    try:
        path = _status_path(file_media_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "state": state,
                    "url": url,
                    "posterUrl": poster_url,
                    "error": error,
                    "updatedAt": timezone.now().isoformat(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:
        logger.warning("Could not write video status for file_media_id=%s", file_media_id)


def read_video_status(file_media_id: int) -> dict | None:
    try:
        path = _status_path(file_media_id)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _extract_poster(ffmpeg_bin: str, video: Path, out: Path, width: int) -> bool:
    """Try 0.5s first to avoid pure-black fade-in frames, falling back to 0s for very short clips."""
    for timestamp in ("00:00:00.500", "00:00:00.000"):
        try:
            subprocess.run(
                [
                    ffmpeg_bin, "-y", "-threads", "1",
                    "-ss", timestamp, "-i", str(video),
                    "-vframes", "1",
                    "-vf", f"scale='min({width},iw)':-1",
                    "-q:v", str(POSTER_QUALITY),
                    str(out),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=30, check=True,
            )
            if out.is_file() and out.stat().st_size > 0:
                return True
        except Exception:
            continue
    return False


def make_video_variants(video: Path, ffmpeg_bin: str | None = None, *, include_mobile: bool = True) -> None:
    """The files the site shows next to a video: <stem>_poster.webp (desktop),
    <stem>_poster_mobile.webp and optionally <stem>_mobile.mp4 (phones, no sound)."""
    ffmpeg_bin = ffmpeg_bin or get_ffmpeg_binary()
    if not ffmpeg_bin:
        return

    for width, suffix in ((POSTER_WIDTH, "_poster"), (POSTER_MOBILE_WIDTH, "_poster_mobile")):
        out = video.with_name(f"{video.stem}{suffix}.webp")
        if not _extract_poster(ffmpeg_bin, video, out, width):
            logger.warning("Could not generate poster %s for %s", suffix, video)
    if include_mobile:
        make_mobile_video(video, ffmpeg_bin)


def _process_video_job(file_media_id: int | None, target: Path, old_url: str) -> None:
    """Runs transcode, posters and mobile variant outside the HTTP request."""
    started = time.monotonic()
    logger.info("video job started: file_media_id=%s path=%s", file_media_id, target)
    try:
        close_old_connections()
        ffmpeg_bin = get_ffmpeg_binary()
        if not ffmpeg_bin:
            if file_media_id is not None:
                write_video_status(
                    file_media_id, "failed", url=old_url,
                    error="ابزار ffmpeg روی سرور در دسترس نیست؛ فایل اصلی بدون تبدیل ذخیره شد.",
                )
            return

        with _VIDEO_JOB_LOCK:
            optimized, ok = optimize_video(target, build_mobile=True)
        relative = optimized.relative_to(settings.MEDIA_ROOT)
        new_url = f"{settings.MEDIA_URL}{relative.as_posix()}"
        poster_path = optimized.with_name(f"{optimized.stem}_poster.webp")
        poster_url = (
            f"{settings.MEDIA_URL}{poster_path.relative_to(settings.MEDIA_ROOT).as_posix()}"
            if poster_path.is_file() else ""
        )
        new_size = optimized.stat().st_size if optimized.exists() else None
        if file_media_id is not None:
            with transaction.atomic():
                updates = {}
                if new_size is not None:
                    updates["size"] = new_size
                if new_url != old_url:
                    updates["url"] = new_url
                    mp4_fmt = FileFormat.objects.filter(extension="mp4", is_deleted=False).first()
                    if mp4_fmt:
                        updates["format_id"] = mp4_fmt.id
                if updates:
                    FileMedia.objects.filter(pk=file_media_id).update(**updates)
                if new_url != old_url:
                    Banner.objects.filter(media_url=old_url).update(media_url=new_url)
                    MediaAttachment.objects.filter(media_url=old_url).update(media_url=new_url)
            write_video_status(
                file_media_id,
                "done" if ok else "failed",
                url=new_url,
                poster_url=poster_url,
                error="" if ok else "بهینه‌سازی ویدیو کامل نشد؛ فایل اصلی بدون تغییر ذخیره شده است.",
            )
        logger.info(
            "video job completed: file_media_id=%s final_url=%s poster=%s size=%s elapsed=%.1fs",
            file_media_id, new_url, bool(poster_url), new_size, time.monotonic() - started,
        )
    except Exception:
        logger.exception("video job failed: file_media_id=%s path=%s", file_media_id, target)
        if file_media_id is not None:
            write_video_status(
                file_media_id, "failed", url=old_url,
                error="تبدیل ویدیو با خطا مواجه شد؛ فایل اصلی ذخیره شده است.",
            )
    finally:
        close_old_connections()


def queue_video_processing(file_media_id: int | None, target: Path, old_url: str) -> None:
    if file_media_id is not None:
        write_video_status(file_media_id, "processing", url=old_url)
    threading.Thread(
        target=_process_video_job,
        args=(file_media_id, target, old_url),
        daemon=True,
    ).start()


def save(uploaded, *, process_video_async: bool = False) -> dict:
    """Store an UploadedFile. -> {url (a relative path), format_id, width, height, size, local_path, is_video, abs_path}"""
    started = time.monotonic()
    ext = Path(uploaded.name or "").suffix.lower().lstrip(".")
    fmt = FileFormat.objects.filter(extension=ext, is_deleted=False).first()
    if fmt is None:
        raise UploadError("فرمت فایل مورد نظر معتبر نیست")
    logger.info("upload started: name=%s ext=%s size=%s", uploaded.name, ext, getattr(uploaded, "size", None))
    file_id = uuid.uuid4().hex
    now = timezone.localtime()
    relative = Path("uploads") / f"{now:%Y}" / f"{now:%m}" / f"{file_id}.{ext}"
    target = Path(settings.MEDIA_ROOT) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as out:
        for chunk in uploaded.chunks():
            out.write(chunk)

    width = height = None
    url = f"{settings.MEDIA_URL}{relative.as_posix()}"
    is_video = ext in CONVERT_VIDEOS

    if ext in CONVERT_IMAGES:
        from PIL import Image

        data = target.read_bytes()
        try:
            import io

            with Image.open(io.BytesIO(data)) as im:
                width, height = im.size
        except Exception as exc:
            target.unlink(missing_ok=True)
            raise UploadError("فایل تصویر معتبر نیست") from exc
        key = f"u/{file_id}"
        images.build(key, data)
        url = images.relative_url(key)
        fmt = FileFormat.objects.filter(extension="webp").first() or fmt

    elif is_video and not process_video_async:
        optimized_target, _ = optimize_video(target, build_mobile=False)
        if optimized_target != target or ext != "mp4":
            target = optimized_target
            ext = "mp4"
            relative = target.relative_to(settings.MEDIA_ROOT)
            url = f"{settings.MEDIA_URL}{relative.as_posix()}"
            fmt = FileFormat.objects.filter(extension="mp4").first() or fmt
        threading.Thread(target=make_mobile_video, args=(target,), daemon=True).start()

    file_size = target.stat().st_size if target.exists() else 0
    logger.info("upload saved: path=%s size=%s is_video=%s async=%s elapsed=%.2fs",
                relative, file_size, is_video, process_video_async, time.monotonic() - started)
    return {
        "url": url,
        "format_id": fmt.id,
        "width": width,
        "height": height,
        "size": file_size,
        "local_path": str(relative),
        "is_video": is_video,
        "abs_path": target,
    }


def save_media(uploaded, domain: str, alternative: str = "") -> FileMedia:
    """Store an UploadedFile and add it to the gallery. Videos transcode in the background."""
    saved = save(uploaded, process_video_async=True)
    now = timezone.now()
    media = FileMedia.objects.create(
        file_name=uploaded.name, url=saved["url"], format_id=saved["format_id"], upload_time=now,
        size=saved["size"], width=saved["width"], height=saved["height"], domain=domain,
        alternative=alternative, created=now,
    )
    if saved["is_video"]:
        queue_video_processing(media.pk, saved["abs_path"], saved["url"])
    return media
