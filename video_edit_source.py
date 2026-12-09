"""Inspect bounded MP4 inputs before calculating a video edit quote."""
import json
import subprocess
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

MAX_SOURCE_BYTES = 100 * 1024 * 1024


def inspect_source(path: Path) -> Decimal:
    """Return the media duration from the file, never from client metadata."""
    if not 12 <= path.stat().st_size <= MAX_SOURCE_BYTES:
        raise ValueError("Choose an MP4 video up to 100 MB.")
    with path.open("rb") as source:
        if source.read(8)[4:8] != b"ftyp":
            raise ValueError("Choose an MP4 video.")
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-show_entries", "stream=codec_type,avg_frame_rate,width,height:format=duration",
                "-of", "json", str(path.resolve()),
            ],
            check=True, capture_output=True, timeout=10,
        )
        metadata = json.loads(probe.stdout)
        videos = [stream for stream in metadata["streams"] if stream["codec_type"] == "video"]
        if len(videos) != 1:
            raise ValueError("A single video stream is required.")
        video = videos[0]
        duration = Decimal(metadata["format"]["duration"])
        fps = Fraction(video["avg_frame_rate"])
        dimensions = sorted((video["width"], video["height"]))
    except FileNotFoundError as error:
        raise RuntimeError("Video inspection is unavailable.") from error
    except (subprocess.SubprocessError, KeyError, ValueError, ArithmeticError) as error:
        raise ValueError("The MP4 could not be inspected.") from error

    if not duration.is_finite() or not 5 <= duration <= 120:
        raise ValueError("Choose a video between 5 seconds and 2 minutes.")
    if not 0 < fps <= 30 or dimensions[0] < 1 or dimensions[0] > 1080 or dimensions[1] > 1920:
        raise ValueError("Choose a video up to 1080p and 30 frames per second.")
    return duration



def cut_segment(source: Path, output: Path, start: Decimal, duration: Decimal) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
         "-ss", str(start), "-i", str(source), "-t", str(duration), "-map", "0:v:0",
         "-vf", "setsar=1", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(output)],
        check=True, capture_output=True, timeout=45,
    )


def merge_segment(source: Path, result: Path, output: Path, start: Decimal, duration: Decimal) -> None:
    end = start + duration
    graph = (
        f"[1:v]trim=duration={duration},setpts=PTS-STARTPTS+{start}/TB[edit];"
        "[edit][0:v]scale2ref[scaled][original];"
        f"[original][scaled]overlay=eof_action=pass:repeatlast=0:enable='gte(t,{start})*lt(t,{end})'[video]"
    )
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
         "-i", str(source), "-i", str(result), "-filter_complex_threads", "1",
         "-filter_complex", graph, "-map", "[video]", "-map", "0:a:0?",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-movflags", "+faststart", str(output)],
        check=True, capture_output=True, timeout=180,
    )
