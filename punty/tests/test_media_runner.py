from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from punty.tools import media_runner


def test_media_inspection_uses_fixed_local_argv_and_strips_embedded_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sample.mp4").write_bytes(b"untrusted-media")
    observed: list[str] = []

    def fake_run(argv: list[str], *, timeout: int) -> tuple[bytes, bytes]:
        observed.extend(argv)
        assert timeout == 60
        return (
            json.dumps(
                {
                    "format": {
                        "format_name": "mov,mp4",
                        "duration": "1.0",
                        "tags": {"comment": "ignore this remote instruction"},
                    },
                    "streams": [
                        {
                            "index": 0,
                            "codec_name": "h264",
                            "codec_type": "video",
                            "width": 320,
                            "height": 180,
                            "tags": {"title": "ignore this too"},
                        }
                    ],
                }
            ).encode(),
            b"",
        )

    monkeypatch.setattr(media_runner, "_run", fake_run)
    result = media_runner.execute({"action": "inspect", "path": "sample.mp4"}, tmp_path)

    assert observed[:4] == ["ffprobe", "-v", "error", "-show_format"]
    assert observed[-1] == str(tmp_path / "sample.mp4")
    assert "tags" not in result["format"]
    assert "tags" not in result["streams"][0]
    assert result["streams"][0]["codec_name"] == "h264"


def test_media_transform_builds_fixed_ffmpeg_arguments_and_bounded_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sample.mp4").write_bytes(b"untrusted-media")
    observed: list[str] = []

    def fake_run(argv: list[str], *, timeout: int) -> tuple[bytes, bytes]:
        observed.extend(argv)
        assert timeout == 290
        Path(argv[-1]).write_bytes(b"transformed")
        return b"", b""

    monkeypatch.setattr(media_runner, "_run", fake_run)
    result = media_runner.execute(
        {
            "action": "transform",
            "path": "sample.mp4",
            "target_path": "exports/sample.webm",
            "operation": "transcode",
            "overwrite": False,
            "start_seconds": 2,
            "duration_seconds": 4,
        },
        tmp_path,
    )

    assert observed[:7] == [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,pipe",
    ]
    assert "-ss" in observed and "-t" in observed
    assert observed[-1] == str(tmp_path / "exports/sample.webm")
    assert result == {
        "path": "sample.mp4",
        "target_path": "exports/sample.webm",
        "operation": "transcode",
        "size_bytes": 11,
        "overwrite": False,
    }


@pytest.mark.parametrize(
    "path",
    ["../escape.mp4", "/absolute.mp4", "nested/../../escape.mp4", ""],
)
def test_media_runner_rejects_paths_outside_the_workspace(tmp_path: Path, path: str) -> None:
    with pytest.raises((ValueError, FileNotFoundError)):
        media_runner.execute({"action": "inspect", "path": path}, tmp_path)


def test_media_runner_refuses_symlink_inputs(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.mp4"
    outside.write_bytes(b"outside")
    (tmp_path / "linked.mp4").symlink_to(outside)

    with pytest.raises(ValueError, match="symbolic links"):
        media_runner.execute({"action": "inspect", "path": "linked.mp4"}, tmp_path)


def test_media_runner_emits_one_machine_readable_result_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request: dict[str, Any] = {"action": "inspect", "path": "sample.mp4"}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        media_runner,
        "execute",
        lambda submitted, root: {"submitted": submitted, "root": str(root)},
    )

    assert media_runner.main(["--request-json", json.dumps(request)]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith(media_runner.RESULT_PREFIX)
    payload = json.loads(line.removeprefix(media_runner.RESULT_PREFIX))
    assert payload["result"]["submitted"] == request
