"""Fixed-argument OCR and media adapters for the rootless worker sandbox.

This module is copied into the worker image and is never imported by the API while
authorizing a tool call.  The broker passes one bounded JSON request; this runner
constructs every Tesseract/FFprobe/FFmpeg argument itself.  It deliberately exposes
no raw command, environment, codec, filter, or protocol argument.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, BinaryIO, cast

RESULT_PREFIX = "PUNTY_MEDIA_RESULT="
MAX_REQUEST_BYTES = 100_000
MAX_INPUT_BYTES = 2_000_000_000
MAX_OUTPUT_BYTES = 500_000_000
MAX_PROCESS_OUTPUT_BYTES = 4_000_000
MAX_OCR_CHARS = 1_000_000
MAX_STREAMS = 64
_LANGUAGE = re.compile(r"^eng$")
_RASTER_SUFFIXES = {
    ".bmp",
    ".jpeg",
    ".jpg",
    ".pbm",
    ".pgm",
    ".png",
    ".pnm",
    ".ppm",
    ".tif",
    ".tiff",
    ".webp",
}
_MEDIA_SUFFIXES = {
    ".aac",
    ".aif",
    ".aiff",
    ".avi",
    ".bmp",
    ".flac",
    ".gif",
    ".jpeg",
    ".jpg",
    ".m4a",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".ogg",
    ".opus",
    ".png",
    ".tif",
    ".tiff",
    ".wav",
    ".webm",
    ".webp",
}


def _relative(value: object, *, label: str) -> Path:
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        raise ValueError(f"{label} must be a non-empty bounded path")
    path = Path(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"{label} must be a simple relative workspace path")
    return path


def _walk_without_symlinks(root: Path, relative: Path, *, include_leaf: bool) -> Path:
    current = root
    parts = relative.parts if include_leaf else relative.parts[:-1]
    for part in parts:
        current /= part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            if include_leaf:
                raise
            current.mkdir()
            metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError("workspace media paths may not traverse symbolic links")
        if current != root / relative and not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("a parent media path is not a directory")
    return root / relative


def _input(root: Path, value: object, *, suffixes: set[str]) -> tuple[Path, str]:
    relative = _relative(value, label="path")
    candidate = _walk_without_symlinks(root, relative, include_leaf=True)
    metadata = candidate.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("path must name one regular workspace file")
    if metadata.st_size > MAX_INPUT_BYTES:
        raise ValueError("media input exceeds the 2 GB sandbox limit")
    if candidate.suffix.lower() not in suffixes:
        raise ValueError(f"unsupported media input suffix: {candidate.suffix or '(none)'}")
    return candidate, relative.as_posix()


def _target(
    root: Path,
    value: object,
    *,
    suffixes: set[str],
    overwrite: bool,
) -> tuple[Path, str]:
    relative = _relative(value, label="target_path")
    if relative.suffix.lower() not in suffixes:
        raise ValueError(f"unsupported media output suffix: {relative.suffix or '(none)'}")
    candidate = _walk_without_symlinks(root, relative, include_leaf=False)
    if candidate.exists():
        metadata = candidate.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise ValueError("target_path must name one regular file")
        if not overwrite:
            raise FileExistsError(f"target already exists: {relative.as_posix()}")
    return candidate, relative.as_posix()


def _number(
    request: dict[str, Any],
    name: str,
    *,
    default: float | None = None,
    minimum: float = 0,
    maximum: float = 86_400,
) -> float | None:
    raw = request.get(name, default)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{name} must be numeric")
    value = float(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} is outside its allowed range")
    return value


def _dimension(request: dict[str, Any], name: str, default: int) -> int:
    raw = request.get(name, default)
    if isinstance(raw, bool) or not isinstance(raw, int) or not 16 <= raw <= 7680:
        raise ValueError(f"{name} is outside its allowed range")
    return int(raw)


def _run(argv: list[str], *, timeout: int) -> tuple[bytes, bytes]:
    """Run one fixed argv with aggregate, time, and memory-safe output ceilings."""

    process = subprocess.Popen(  # noqa: S603 - argv is constructed exclusively above
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        env={"HOME": "/tmp", "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
    )
    assert process.stdout is not None and process.stderr is not None
    selector = selectors.DefaultSelector()
    for stream in (process.stdout, process.stderr):
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ)
    buffers = {process.stdout: bytearray(), process.stderr: bytearray()}
    deadline = time.monotonic() + timeout
    try:
        while selector.get_map():
            if time.monotonic() >= deadline:
                process.kill()
                raise TimeoutError(f"sandbox media adapter exceeded {timeout} seconds")
            for key, _ in selector.select(timeout=min(0.25, deadline - time.monotonic())):
                stream = cast(BinaryIO, key.fileobj)
                chunk = os.read(stream.fileno(), 65_536)
                if not chunk:
                    selector.unregister(stream)
                    continue
                buffers[stream].extend(chunk)
                if sum(len(value) for value in buffers.values()) > MAX_PROCESS_OUTPUT_BYTES:
                    process.kill()
                    raise ValueError("media adapter output exceeded the 4 MB transport limit")
        return_code = process.wait(timeout=2)
    finally:
        selector.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)
    stdout = bytes(buffers[process.stdout])
    stderr = bytes(buffers[process.stderr])
    if return_code != 0:
        detail = stderr.decode("utf-8", "replace")[-20_000:].strip()
        raise RuntimeError(f"sandbox media adapter failed ({return_code}): {detail}")
    return stdout, stderr


def _ffmpeg_prefix(source: Path, request: dict[str, Any]) -> list[str]:
    argv = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,pipe",
    ]
    start = _number(request, "start_seconds")
    if start is not None:
        argv.extend(["-ss", f"{start:.6f}"])
    argv.extend(["-i", str(source)])
    return argv


def _ocr(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    source, relative = _input(root, request.get("path"), suffixes=_RASTER_SUFFIXES)
    language = request.get("language", "eng")
    if not isinstance(language, str) or _LANGUAGE.fullmatch(language) is None:
        raise ValueError("language must be eng in this worker image")
    stdout, _ = _run(
        ["tesseract", str(source), "stdout", "-l", language],
        timeout=120,
    )
    text = stdout.decode("utf-8", "replace")
    truncated = len(text) > MAX_OCR_CHARS
    text = text[:MAX_OCR_CHARS]
    return {
        "path": relative,
        "language": language,
        "text": text,
        "characters": len(text),
        "truncated": truncated,
        "engine": "tesseract-sandbox",
    }


def _inspect(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    source, relative = _input(root, request.get("path"), suffixes=_MEDIA_SUFFIXES)
    stdout, _ = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-print_format",
            "json",
            str(source),
        ],
        timeout=60,
    )
    raw = json.loads(stdout)
    if not isinstance(raw, dict):
        raise ValueError("FFprobe returned an invalid result")
    streams: list[dict[str, Any]] = []
    allowed_stream = {
        "index",
        "codec_name",
        "codec_long_name",
        "profile",
        "codec_type",
        "codec_tag_string",
        "width",
        "height",
        "pix_fmt",
        "sample_rate",
        "channels",
        "channel_layout",
        "duration",
        "bit_rate",
        "avg_frame_rate",
        "r_frame_rate",
        "sample_aspect_ratio",
        "display_aspect_ratio",
    }
    for item in raw.get("streams", [])[:MAX_STREAMS]:
        if isinstance(item, dict):
            streams.append({key: item[key] for key in allowed_stream if key in item})
    raw_format = raw.get("format", {})
    allowed_format = {
        "format_name",
        "format_long_name",
        "start_time",
        "duration",
        "size",
        "bit_rate",
        "probe_score",
    }
    media_format = (
        {key: raw_format[key] for key in allowed_format if key in raw_format}
        if isinstance(raw_format, dict)
        else {}
    )
    return {
        "path": relative,
        "format": media_format,
        "streams": streams,
        "stream_count": len(streams),
    }


def _transform(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    source, relative = _input(root, request.get("path"), suffixes=_MEDIA_SUFFIXES)
    operation = request.get("operation")
    if operation not in {"transcode", "audio", "thumbnail", "trim"}:
        raise ValueError("unsupported media transform operation")
    overwrite = request.get("overwrite")
    if not isinstance(overwrite, bool):
        raise ValueError("overwrite must be boolean")
    suffixes = {
        "transcode": {".mp4", ".webm"},
        "audio": {".wav"},
        "thumbnail": {".jpeg", ".jpg", ".png"},
        "trim": _MEDIA_SUFFIXES - _RASTER_SUFFIXES,
    }[operation]
    target, target_relative = _target(
        root, request.get("target_path"), suffixes=suffixes, overwrite=overwrite
    )
    argv = _ffmpeg_prefix(source, request)
    duration = _number(request, "duration_seconds", minimum=0.001)
    if duration is not None:
        argv.extend(["-t", f"{duration:.6f}"])
    if operation == "audio":
        argv.extend(["-vn", "-c:a", "pcm_s16le"])
    elif operation == "thumbnail":
        width = _dimension(request, "width", 1280)
        height = _dimension(request, "height", 720)
        argv.extend(
            [
                "-frames:v",
                "1",
                "-an",
                "-vf",
                f"scale={width}:{height}:force_original_aspect_ratio=decrease",
            ]
        )
    elif operation == "trim":
        if duration is None:
            raise ValueError("trim requires duration_seconds")
        argv.extend(["-map", "0", "-c", "copy"])
    elif target.suffix.lower() == ".webm":
        argv.extend(
            ["-sn", "-dn", "-c:v", "libvpx-vp9", "-crf", "35", "-b:v", "0", "-c:a", "libopus"]
        )
    else:
        argv.extend(["-sn", "-dn", "-c:v", "mpeg4", "-q:v", "5", "-c:a", "aac", "-b:a", "192k"])
    argv.extend(["-y" if overwrite else "-n", str(target)])
    try:
        _run(argv, timeout=290)
        size = target.stat().st_size
        if size > MAX_OUTPUT_BYTES:
            target.unlink(missing_ok=True)
            raise ValueError("media output exceeded the 500 MB limit")
    except BaseException:
        if not target.exists() or target.stat().st_size == 0:
            target.unlink(missing_ok=True)
        raise
    return {
        "path": relative,
        "target_path": target_relative,
        "operation": operation,
        "size_bytes": size,
        "overwrite": overwrite,
    }


def _frames(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    source, relative = _input(
        root, request.get("path"), suffixes=_MEDIA_SUFFIXES - _RASTER_SUFFIXES
    )
    target_relative = _relative(request.get("target_dir"), label="target_dir")
    target = _walk_without_symlinks(root, target_relative / ".sentinel", include_leaf=False).parent
    if target.exists() and (target.is_symlink() or not target.is_dir()):
        raise ValueError("target_dir must name a directory")
    target.mkdir(parents=True, exist_ok=True)
    overwrite = request.get("overwrite")
    if not isinstance(overwrite, bool):
        raise ValueError("overwrite must be boolean")
    existing = list(target.glob("frame-[0-9][0-9][0-9][0-9].jpg"))
    if existing and not overwrite:
        raise FileExistsError("target_dir already contains generated frames")
    max_frames = request.get("max_frames", 12)
    if (
        isinstance(max_frames, bool)
        or not isinstance(max_frames, int)
        or not 1 <= max_frames <= 100
    ):
        raise ValueError("max_frames must be between 1 and 100")
    interval = _number(request, "interval_seconds", default=1, minimum=0.1, maximum=3600)
    assert interval is not None
    width = _dimension(request, "width", 1280)
    height = _dimension(request, "height", 720)
    output_pattern = target / "frame-%04d.jpg"
    argv = _ffmpeg_prefix(source, request)
    argv.extend(
        [
            "-an",
            "-vf",
            f"fps=1/{interval:.6f},scale={width}:{height}:force_original_aspect_ratio=decrease",
            "-frames:v",
            str(max_frames),
            "-y" if overwrite else "-n",
            str(output_pattern),
        ]
    )
    _run(argv, timeout=290)
    files: list[dict[str, Any]] = []
    total = 0
    for path in sorted(target.glob("frame-[0-9][0-9][0-9][0-9].jpg"))[:max_frames]:
        size = path.stat().st_size
        total += size
        if total > MAX_OUTPUT_BYTES:
            raise ValueError("frame output exceeded the 500 MB limit")
        files.append({"path": path.relative_to(root).as_posix(), "size_bytes": size})
    return {
        "path": relative,
        "target_dir": target_relative.as_posix(),
        "frames": files,
        "frame_count": len(files),
        "interval_seconds": interval,
    }


def execute(request: dict[str, Any], root: Path) -> dict[str, Any]:
    root = root.resolve()
    if not root.is_dir():
        raise ValueError("sandbox workspace is unavailable")
    action = request.get("action")
    if action == "ocr":
        return _ocr(root, request)
    if action == "inspect":
        return _inspect(root, request)
    if action == "transform":
        return _transform(root, request)
    if action == "frames":
        return _frames(root, request)
    raise ValueError("unknown sandbox media action")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--request-json", required=True)
    options = parser.parse_args(argv)
    if len(options.request_json.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise ValueError("media request exceeds the 100 KB transport limit")
    request = json.loads(options.request_json)
    if not isinstance(request, dict):
        raise ValueError("media request must be an object")
    result = execute(request, Path.cwd())
    print(RESULT_PREFIX + json.dumps({"result": result}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through Podman
    raise SystemExit(main())
