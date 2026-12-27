"""Local, low-resource Reel generation helpers using Pillow and FFmpeg."""

from __future__ import annotations

import base64
import html
import math
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import textwrap
import wave
import platform
import random
import tempfile
import time
import requests
import threading
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
if __package__:
    from .imagegen import create_post_image
else:  # Support imports when launched from the backend directory.
    from imagegen import create_post_image


DEFAULT_REEL_SECONDS = 8.0
REEL_WIDTH = 1080
REEL_HEIGHT = 1920
FPS = 24
MIN_REEL_SCENES = 3
MAX_REEL_SCENES = 4
DEFAULT_TTS_VOICE = "en-US-AndrewMultilingualNeural"
FALLBACK_TTS_VOICES = ("en-US-AndrewNeural", "en-US-BrianMultilingualNeural", "en-US-BrianNeural")
DEFAULT_TTS_RATE = "-4%"
DEFAULT_TTS_PITCH = "-2Hz"
DEFAULT_REEL_CRF = 23
DEFAULT_REEL_PRESET = "veryfast"
DEFAULT_PROCESS_PRESET = "veryfast"
DEFAULT_REEL_AUDIO_BITRATE = "128k"
_ffmpeg_render_lock = threading.Lock()
try:
    FFMPEG_RENDER_TIMEOUT = max(60, int(os.getenv("REEL_FFMPEG_RENDER_TIMEOUT", "600")))
except ValueError:
    FFMPEG_RENDER_TIMEOUT = 600
logger = logging.getLogger(__name__)


_hardware_report_lock = threading.Lock()
_hardware_report_cache = {}
_HARDWARE_REPORT_CACHE_TTL = 120


def _collect_hardware_report(output_dir=None) -> dict:
    total_ram = available_ram = None
    try:
        import ctypes
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                        ("total", ctypes.c_ulonglong), ("available", ctypes.c_ulonglong),
                        ("page_total", ctypes.c_ulonglong), ("page_available", ctypes.c_ulonglong),
                        ("virtual_total", ctypes.c_ulonglong), ("virtual_available", ctypes.c_ulonglong),
                        ("extended", ctypes.c_ulonglong)]
        status = Status(); status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            total_ram, available_ram = status.total, status.available
    except (AttributeError, OSError):
        pass
    try:
        disk_path = Path(output_dir or Path.cwd())
        while not disk_path.exists() and disk_path != disk_path.parent:
            disk_path = disk_path.parent
        disk_free = shutil.disk_usage(disk_path).free
    except OSError:
        disk_free = None
    gpu = "Not detected"
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell:
        try:
            result = subprocess.run([powershell, "-NoProfile", "-Command",
                                     "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join '; '"],
                                    capture_output=True, text=True, timeout=8, check=False)
            if result.returncode == 0 and result.stdout.strip():
                gpu = result.stdout.strip()[:300]
        except (OSError, subprocess.SubprocessError):
            pass
    nvidia_smi = shutil.which("nvidia-smi")
    vram = None
    cuda = False
    if nvidia_smi:
        try:
            result = subprocess.run([nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                                    capture_output=True, text=True, timeout=8, check=False)
            if result.returncode == 0 and result.stdout.strip():
                gpu = result.stdout.strip()[:300]
                cuda = True
                first = result.stdout.splitlines()[0].split(",")
                if len(first) > 1:
                    vram = int(first[1].strip()) * 1024 * 1024
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {"platform": platform.platform(), "ram_total_bytes": total_ram,
            "ram_available_bytes": available_ram, "gpu": gpu, "vram_bytes": vram,
            "cuda_available": cuda,
            "disk_free_bytes": disk_free,
            "candidate_model": "CogVideoX-2B (FP16, Apache-2.0)",
            "model_memory_estimate_bytes": 4_000_000_000,
            "model_memory_estimate_note": "Approximate 2B FP16 weights only; runtime needs additional RAM/VRAM and is not estimated here.",
            "model_load_allowed": False,
            "local_video_model": "disabled: Wan2.1 is run only in the interactive Colab notebook"}


def hardware_report(output_dir=None) -> dict:
    """Return a short-lived capacity snapshot without repeating system probes."""
    try:
        cache_key = str(Path(output_dir or Path.cwd()).resolve())
    except OSError:
        cache_key = str(output_dir or Path.cwd())
    now = time.monotonic()
    with _hardware_report_lock:
        entry = _hardware_report_cache.get(cache_key)
        if entry and now < entry[0]:
            return dict(entry[1])
        report = _collect_hardware_report(output_dir)
        _hardware_report_cache[cache_key] = (now + _HARDWARE_REPORT_CACHE_TTL, report)
        if len(_hardware_report_cache) > 16:
            expired = [key for key, value in _hardware_report_cache.items() if now >= value[0]]
            for key in expired:
                _hardware_report_cache.pop(key, None)
        return dict(report)


def select_video_provider(report=None) -> str:
    """Identify the real pipeline: FLUX stills animated and rendered by FFmpeg."""
    return "local_flux_ffmpeg_motion"


def generate_reel_assets(topic: str, source: str = "") -> dict:
    """Generate a sourced, explanatory Reel script and matching scene plan."""
    topic = re.sub(r"\s+", " ", str(topic or "")).strip(" .\t\r\n")
    if not topic:
        raise ValueError("A trending topic is required to generate a Reel.")
    api_key = (os.getenv("AI_API_KEY") or os.getenv("GOOGLE_API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("Configure AI_API_KEY (or GOOGLE_API_KEY/OPENAI_API_KEY) to generate factual Reel narration.")
    base = os.getenv("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    model = os.getenv("AI_MODEL", "gpt-4.1-mini").strip()
    prompt = f"""Create an informative Instagram Reel about the actual story below.
Topic/headline: {topic}
Article summary or source context: {source or 'No article summary supplied. Explain only established background and do not invent announcement details.'}
Return JSON only with keys narration, scenes, caption, hashtags. narration must be 110-170 spoken words, structured as a direct explanatory introduction, specific details and practical example, and meaningful conclusion. Explain what the topic is, how it works or what changed, who it affects, and a concrete real-world implication. Use only facts supported by the supplied context or well-established background. Distinguish unknown details; never invent figures, dates, product capabilities, or outcomes. Do not repeat the headline as the script. Never ask questions or use rhetorical hooks, including questions ending in '?'. Use direct explanatory statements only.
    scenes must be an array of exactly four objects with keys description, image_prompt, on_screen_text. Each scene should illustrate a different part of the complete narration in sequence, with specific relevant visual subjects; no generic laptop filler, text, logos, or unrelated imagery. on_screen_text is a concise factual subtitle-like phrase, not a question. caption must summarize this story accurately and hashtags must be an array of 4-8 relevant strings without #. Return valid JSON only."""
    try:
        request_data = {"model": model, "temperature": 0.35, "response_format": {"type": "json_object"},
                        "messages": [{"role": "system", "content": "You are a careful technology explainer. Follow the supplied evidence and never fabricate facts."},
                                     {"role": "user", "content": prompt}]}
        response = None
        for attempt in range(3):
            try:
                response = requests.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=request_data, timeout=(10, 60),
                )
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(min(4.0, 2 ** attempt) + random.uniform(0, 0.25))
                continue
            if response.status_code not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                break
            logger.warning("reel_ai_retry status=%s attempt=%s topic=%r", response.status_code, attempt + 1, topic[:120])
            retry_after = response.headers.get("Retry-After", "")
            try:
                delay = min(8.0, max(0.0, float(retry_after)))
            except (TypeError, ValueError):
                delay = min(4.0, 2 ** attempt) + random.uniform(0, 0.25)
            time.sleep(delay)
        response.raise_for_status()
        data = json.loads(response.json()["choices"][0]["message"]["content"])
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
        raise RuntimeError(f"AI could not generate a sourced Reel explanation: {exc}") from exc
    narration = re.sub(r"\s+", " ", str(data.get("narration", ""))).strip()
    if "?" in narration or len(re.findall(r"\b[\w'-]+\b", narration)) < 80:
        raise RuntimeError("AI returned narration that is too short or contains a question; Reel generation was stopped.")
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or not MIN_REEL_SCENES <= len(scenes) <= MAX_REEL_SCENES or any(not isinstance(scene, dict) or not scene.get("image_prompt") or not scene.get("description") for scene in scenes):
        raise RuntimeError("AI must return three or four complete Reel scenes; generation will retry.")
    if re.search(r"\?", " ".join(str(scene.get("on_screen_text", "")) for scene in scenes)):
        raise RuntimeError("AI returned a question in scene text; Reel generation was stopped.")
    words = re.findall(r"[\w]+", topic, flags=re.UNICODE)
    stopwords = {"the", "and", "for", "with", "from", "into", "after", "before", "about",
                 "new", "says", "said", "will", "has", "have", "its", "their", "this", "that"}
    hashtags = list(dict.fromkeys(
        re.sub(r"[^A-Za-z0-9_]", "", word).title()
        for word in words if len(word) > 2 and word.casefold() not in stopwords
    ))[:5]
    if not hashtags:
        hashtags = ["Trending"]
    for scene in scenes:
        scene["description"] = str(scene["description"]).strip()
        scene["image_prompt"] = str(scene["image_prompt"]).strip()
    return {
        "title": topic[:100],
        "hook": topic[:70],
        "narration": narration,
        "scenes": scenes,
        "video_prompt": f"{len(scenes)} original FLUX editorial images and local animated composition about: {topic}",
        "caption": str(data.get("caption") or topic).strip(),
        "hashtags": [str(tag).lstrip("#").strip() for tag in data.get("hashtags", hashtags) if str(tag).strip()],
    }


def ffmpeg_tools() -> tuple[str, str]:
    configured = os.getenv("FFMPEG_PATH", "").strip()
    ffmpeg = configured or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg is not installed. Install the free FFmpeg build and add its bin folder to PATH, "
            "or set FFMPEG_PATH in .env before importing Reels."
        )
    ffmpeg_path = Path(ffmpeg)
    ffprobe = shutil.which("ffprobe")
    sibling = ffmpeg_path.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    ffprobe = ffprobe or (str(sibling) if sibling.is_file() else "")
    if not ffprobe:
        raise RuntimeError("FFprobe was not found beside FFmpeg; install the complete FFmpeg build.")
    return str(ffmpeg), ffprobe


def probe_video_duration(path: str | Path) -> float:
    """Read container duration without decoding the video."""
    _, ffprobe = ffmpeg_tools()
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise ValueError("FFprobe could not read the video duration.")
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise ValueError("Video duration is missing or invalid.") from exc
    if duration <= 0:
        raise ValueError("Video has no playable duration.")
    return duration


def _neural_tts_available() -> bool:
    """Return True when the edge-tts neural voice package is importable."""
    try:
        import edge_tts  # noqa: F401
        return True
    except ImportError:
        return False


def offline_voiceover_available() -> bool:
    """Check that the configured TTS provider (neural edge-tts by default, or explicit offline fallback) is available."""
    provider = (os.getenv("REEL_TTS_PROVIDER") or "neural").strip().lower()
    if provider not in ("offline", "sapi", "flite"):
        return _neural_tts_available()
    if os.name == "nt" and (shutil.which("powershell.exe") or shutil.which("powershell")):
        return True
    try:
        ffmpeg, _ = ffmpeg_tools()
        result = subprocess.run([ffmpeg, "-hide_banner", "-filters"],
                                capture_output=True, text=True, timeout=15, check=False)
        return result.returncode == 0 and " flite " in result.stdout
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def validate_video(path: str | Path, require_audio: bool = False) -> dict:
    """Validate a decodable vertical Reel of any positive duration."""
    video = Path(path)
    if video.suffix.casefold() != ".mp4" or not video.is_file() or video.stat().st_size < 128:
        raise ValueError("Generated MP4 is missing or invalid.")
    with video.open("rb") as stream:
        header = stream.read(12)
    if len(header) < 12 or header[4:8] != b"ftyp":
        raise ValueError("The generated file is not a valid MP4 container.")
    ffmpeg, ffprobe = ffmpeg_tools()
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height,duration",
         "-of", "json", str(video)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise ValueError("FFprobe could not read this MP4 file.")
    try:
        data = json.loads(result.stdout)
        stream = next(row for row in data.get("streams", []) if row.get("codec_type") == "video")
        has_audio = any(row.get("codec_type") == "audio" for row in data.get("streams", []))
        audio_stream = next((row for row in data.get("streams", []) if row.get("codec_type") == "audio"), None)
        audio_duration = float(audio_stream["duration"]) if audio_stream and audio_stream.get("duration") else None
        duration = float(data["format"]["duration"])
        width, height = int(stream["width"]), int(stream["height"])
    except (ValueError, TypeError, KeyError, StopIteration) as exc:
        raise ValueError("MP4 video metadata is missing or invalid.") from exc
    if (width, height) != (REEL_WIDTH, REEL_HEIGHT):
        raise ValueError("Generated video is not 1080 × 1920 (9:16).")
    if require_audio and not has_audio:
        raise ValueError("The final Reel has no voiceover and background music audio stream.")
    if require_audio and audio_duration is not None and audio_duration + 0.1 < duration:
        raise ValueError("Reel audio ends before the video and may cut off narration.")
    if duration <= 0:
        raise ValueError("Generated video has no playable duration.")
    # The frame-hash pass decodes the entire file through its final frame. It
    # therefore checks container decode errors and motion in one pass.
    last_frame = max(1, int(duration * FPS) - 1)
    middle_frame = max(1, last_frame // 2)
    selected_frames = sorted({0, middle_frame, last_frame})
    frame_selector = "+".join(f"eq(n\\,{frame})" for frame in selected_frames)
    moving = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(video),
         "-vf", f"select={frame_selector}", "-fps_mode", "passthrough", "-f", "framemd5", "-"],
        capture_output=True, text=True, timeout=90, check=False,
    )
    frame_hashes = [line.rsplit(",", 1)[-1].strip() for line in moving.stdout.splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
    if moving.returncode or len(frame_hashes) < 2 or len(set(frame_hashes)) < 2:
        raise ValueError("The MP4 does not contain verified moving video frames.")
    return {"duration": duration, "audio_duration": audio_duration, "width": width, "height": height, "audio": has_audio}


def create_thumbnail(video_path: str | Path, output_path: str | Path) -> Path:
    """Extract a real frame from a validated Reel for the review card."""
    ffmpeg, _ = ffmpeg_tools()
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [ffmpeg, "-y", "-ss", "1", "-i", str(video_path), "-frames:v", "1",
         "-vf", "scale=540:-2", "-q:v", "3", str(output)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode or not output.is_file() or output.stat().st_size < 128:
        raise RuntimeError("FFmpeg could not extract a Reel thumbnail. " + (result.stderr or "")[-500:])
    return output



def _normalize_narration_for_speech(text: str) -> str:
    """Clean narration text so neural TTS reads complete sentences and tech terms smoothly."""
    cleaned = str(text or "")
    cleaned = cleaned.replace("\u2018", "'").replace("\u2019", "'")
    cleaned = cleaned.replace("\u201c", '"').replace("\u201d", '"')
    cleaned = cleaned.replace("\u2014", ", ").replace("\u2013", ", ").replace("...", ".")
    cleaned = re.sub(r"[*_`#]+", "", cleaned)
    # Normalize abbreviations and tech shorthand that some TTS models read awkwardly.
    pronunciation_map = (
        (r"\bCI/CD\b", "C I, C D"),
        (r"\be\.g\.\s*", "for example, "),
        (r"\bi\.e\.\s*", "that is, "),
        (r"\bvs\.\s*", "versus "),
        (r"\betc\.", "et cetera"),
        (r"\bK8s\b", "Kubernetes"),
        (r"\bA\.I\.(?=\s|$|[,;:])", "AI"),
    )
    for pattern, replacement in pronunciation_map:
        cleaned = re.sub(pattern, replacement, cleaned)
    cleaned = re.sub(r"\s*([,;:.!?])\s*", r"\1 ", cleaned)
    cleaned = re.sub(r"([.!?])\s*[.!?]+", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _edge_tts_config() -> tuple[str, str, str]:
    voice = (os.getenv("REEL_TTS_VOICE") or DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE
    rate = (os.getenv("REEL_TTS_RATE") or DEFAULT_TTS_RATE).strip() or DEFAULT_TTS_RATE
    pitch = (os.getenv("REEL_TTS_PITCH") or DEFAULT_TTS_PITCH).strip() or DEFAULT_TTS_PITCH
    return voice, rate, pitch


def _run_edge_tts_stream(text: str, mp3_path: Path, voice: str, rate: str, pitch: str) -> list[dict]:
    import asyncio
    import edge_tts

    async def _synthesize(boundary: str) -> list[dict]:
        comm = edge_tts.Communicate(
            text,
            voice=voice,
            rate=rate,
            pitch=pitch,
            boundary=boundary,
        )
        timings: list[dict] = []
        audio_chunks = 0
        with mp3_path.open("wb") as stream:
            async for chunk in comm.stream():
                kind = chunk.get("type")
                if kind == "audio":
                    data = chunk.get("data") or b""
                    if data:
                        stream.write(data)
                        audio_chunks += len(data)
                elif kind in ("WordBoundary", "SentenceBoundary"):
                    chunk_text = str(chunk.get("text") or "").strip()
                    if not chunk_text:
                        continue
                    offset_s = float(chunk.get("offset") or 0) / 10_000_000.0
                    duration_s = float(chunk.get("duration") or 0) / 10_000_000.0
                    timings.append({
                        "type": kind,
                        "start": max(0.0, offset_s),
                        "end": max(0.0, offset_s + max(0.0, duration_s)),
                        "text": chunk_text,
                    })
        if audio_chunks < 256:
            raise RuntimeError("Neural TTS returned empty or truncated audio.")
        return timings

    async def _run_with_fallback() -> list[dict]:
        try:
            timings = await _synthesize("WordBoundary")
            if timings:
                return timings
            # Some multilingual voices emit SentenceBoundary reliably; retry if no timings arrived.
            return await _synthesize("SentenceBoundary")
        except TypeError:
            # Older edge-tts builds may not accept boundary= keyword.
            comm = edge_tts.Communicate(text, voice=voice, rate=rate, pitch=pitch)
            timings: list[dict] = []
            with mp3_path.open("wb") as stream:
                async for chunk in comm.stream():
                    if chunk.get("type") == "audio":
                        stream.write(chunk.get("data") or b"")
                    elif chunk.get("type") in ("WordBoundary", "SentenceBoundary"):
                        offset_s = float(chunk.get("offset") or 0) / 10_000_000.0
                        duration_s = float(chunk.get("duration") or 0) / 10_000_000.0
                        timings.append({
                            "type": chunk["type"],
                            "start": max(0.0, offset_s),
                            "end": max(0.0, offset_s + max(0.0, duration_s)),
                            "text": str(chunk.get("text") or "").strip(),
                        })
            return timings

    try:
        asyncio.get_running_loop()
        loop_running = True
    except RuntimeError:
        loop_running = False

    if not loop_running:
        return asyncio.run(_run_with_fallback())

    result_box: dict = {}
    error_box: dict = {}

    def _runner():
        try:
            result_box["timings"] = asyncio.run(_run_with_fallback())
        except Exception as exc:  # pragma: no cover - defensive cross-thread propagation
            error_box["error"] = exc

    worker = threading.Thread(target=_runner, daemon=True)
    worker.start()
    worker.join(timeout=90)
    if worker.is_alive():
        raise TimeoutError("Neural TTS synthesis timed out.")
    if "error" in error_box:
        raise error_box["error"]
    return result_box.get("timings", [])


def _synthesize_neural_voiceover(text: str, output: Path) -> bool:
    """Synthesize smooth American male neural narration via edge-tts and convert to 44.1 kHz WAV."""
    if not _neural_tts_available():
        return False
    voice, rate, pitch = _edge_tts_config()
    ffmpeg, _ = ffmpeg_tools()
    logger.info("reel_neural_tts_start provider=edge-tts voice=%s rate=%s pitch=%s", voice, rate, pitch)
    with tempfile.TemporaryDirectory(prefix="trendpilot_tts_") as tmpdir:
        mp3_path = Path(tmpdir) / "voiceover.mp3"
        timings: list[dict] = []
        last_error: Exception | None = None
        candidates = list(dict.fromkeys([voice, *FALLBACK_TTS_VOICES]))
        selected_voice = voice
        for candidate_index, candidate in enumerate(candidates):
            max_attempts = 3 if candidate_index == 0 else 2
            for attempt in range(max_attempts):
                try:
                    timings = _run_edge_tts_stream(text, mp3_path, candidate, rate, pitch)
                    if mp3_path.is_file() and mp3_path.stat().st_size >= 256:
                        selected_voice = candidate
                        last_error = None
                        break
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "reel_neural_tts_retry attempt=%s voice=%s error=%s",
                        attempt + 1, candidate, str(exc)[:240],
                    )
                    mp3_path.unlink(missing_ok=True)
                    time.sleep(0.6 * (attempt + 1))
            if last_error is None and mp3_path.is_file() and mp3_path.stat().st_size >= 256:
                break
        if last_error is not None or not mp3_path.is_file() or mp3_path.stat().st_size < 256:
            logger.warning("reel_neural_tts_fallback voice=%s error=%s", voice, str(last_error)[:240])
            return False
        voice = selected_voice

        # Convert MP3 cleanly to uncompressed 44.1 kHz stereo PCM WAV with gentle warmth shaping
        # and no harsh chopping or unnatural silence trimming.
        result = subprocess.run(
            [
                ffmpeg, "-y", "-i", str(mp3_path),
                "-af", "aresample=44100,highpass=f=65,lowpass=f=14000",
                "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le",
                str(output),
            ],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if result.returncode or not output.is_file() or output.stat().st_size < 512:
            logger.warning("reel_neural_tts_convert_failed stderr=%s", (result.stderr or "")[-400:])
            output.unlink(missing_ok=True)
            return False

        timings_path = output.with_suffix(".timings.json")
        if timings:
            try:
                timings_path.write_text(json.dumps({
                    "voice": voice,
                    "rate": rate,
                    "pitch": pitch,
                    "boundaries": timings,
                }, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        else:
            timings_path.unlink(missing_ok=True)
        logger.info("reel_neural_tts_ok voice=%s rate=%s pitch=%s bytes=%s timings=%s",
                    voice, rate, pitch, output.stat().st_size, len(timings))
        return True


def generate_voiceover(text: str, output_path: str | Path) -> Path:
    """Synthesize natural conversational American male narration, falling back offline if needed."""
    text = _normalize_narration_for_speech(text)
    if not text:
        raise ValueError("Voiceover narration cannot be empty.")
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    provider = (os.getenv("REEL_TTS_PROVIDER") or "neural").strip().lower()
    if provider not in ("offline", "sapi", "flite"):
        if not _neural_tts_available():
            raise RuntimeError(
                "Configured neural TTS provider 'edge-tts' is not installed. "
                "Install edge-tts>=7.0 or explicitly set REEL_TTS_PROVIDER=offline."
            )
        voice, rate, pitch = _edge_tts_config()
        if _synthesize_neural_voiceover(text, output):
            return output
        raise RuntimeError(
            f"Configured neural voice synthesis failed (provider=edge-tts, voice={voice}, rate={rate}, pitch={pitch}). "
            "No fallback voice was used; the job will retry."
        )


    # Clear any stale timing sidecar when using offline fallback TTS.
    output.with_suffix(".timings.json").unlink(missing_ok=True)

    sentences = re.split(r"(?<=[.!?])\s+", text)
    ssml = (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="en-US">'
        '<prosody rate="0%">'
        +
        '<break time="180ms"/>'.join(html.escape(sentence) for sentence in sentences)
        +
        '</prosody></speak>'
    )
    encoded = base64.b64encode(ssml.encode("utf-8")).decode("ascii")
    escaped_path = str(output).replace("'", "''")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell") if os.name == "nt" else None
    if powershell:
        script = (
            "$v = New-Object -ComObject SAPI.SpVoice; "
            "$male = $v.GetVoices('Language=409;Gender=Male'); "
            "if($male.Count -gt 0){$v.Voice=$male.Item(0)} "
            "else { $en = $v.GetVoices('Language=409'); if($en.Count -gt 0){$v.Voice=$en.Item(0)} }; "
            "$v.Rate = 0; $v.Volume = 100; "
            "$f = New-Object -ComObject SAPI.SpFileStream; "
            f"$f.Open('{escaped_path}',3,$false); $v.AudioOutputStream=$f; "
            f"$ssml = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')); "
            "$null = $v.Speak($ssml, 8); $f.Close(); $v.AudioOutputStream=$null; "
            "$f=$null; $v=$null"
        )
        try:
            result = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=45, check=False,
            )
            if not result.returncode and output.is_file() and output.stat().st_size >= 128:
                return output

        except (OSError, subprocess.SubprocessError):
            pass
        output.unlink(missing_ok=True)

    # FFmpeg's bundled Flite voice is an offline fallback when SAPI is absent or blocked.
    ffmpeg, _ = ffmpeg_tools()
    text_file = output.with_suffix(".txt")
    text_file.write_text(text, encoding="utf-8")
    filter_path = str(text_file.resolve()).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
    result = subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", f"flite=textfile='{filter_path}':voice=kal",
         "-af", "atempo=0.88",
         "-c:a", "pcm_s16le", str(output)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode or not output.is_file() or output.stat().st_size < 128:
        raise RuntimeError("English voice synthesis failed. " + (result.stderr or "").strip()[-500:])
    return output



def wav_duration(path: str | Path) -> float:
    with wave.open(str(path), "rb") as audio:
        return audio.getnframes() / float(audio.getframerate())


def _load_tts_timings(path: str | Path | None) -> list[dict]:
    if not path:
        return []
    timings_file = Path(path)
    if not timings_file.is_file():
        return []
    try:
        payload = json.loads(timings_file.read_text(encoding="utf-8"))
        rows = payload.get("boundaries") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return []
        cleaned = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            token = str(row.get("text") or "").strip()
            if not token:
                continue
            start = max(0.0, float(row.get("start") or 0.0))
            end = max(start, float(row.get("end") or start))
            cleaned.append({"type": str(row.get("type") or ""), "start": start, "end": end, "text": token})
        return cleaned
    except (OSError, ValueError, TypeError):
        return []


def _restore_caption_punctuation(tokens: list[dict], source_text: str) -> list[dict]:
    """Re-attach trailing punctuation from the original narration to WordBoundary tokens."""
    if not source_text:
        return tokens
    src_words = source_text.split()
    src_idx = 0
    restored = []
    for item in tokens:
        token = item["text"].strip()
        if not token:
            continue
        bare = re.sub(r"[^A-Za-z0-9]", "", token).casefold()
        if not token.endswith((".", "!", "?", ",", ";", ":")) and bare:
            # Look ahead slightly to stay resilient to minor TTS tokenization differences.
            for probe in range(src_idx, min(len(src_words), src_idx + 4)):
                cand = src_words[probe]
                if re.sub(r"[^A-Za-z0-9]", "", cand).casefold() == bare:
                    match = re.search(r"([.!? ,;:]+)$", cand)
                    if match:
                        token = token + match.group(1).strip()
                    src_idx = probe + 1
                    break
        restored.append({**item, "text": token})
    return restored


def _subtitles_from_timings(boundaries: list[dict], duration: float, source_text: str = "") -> list[str]:
    groups: list[tuple[float, float, str]] = []
    # Split SentenceBoundary chunks into compact readable cues weighted by spoken syllables.
    expanded: list[dict] = []
    for item in boundaries:
        words = item["text"].split()
        if item["type"] == "SentenceBoundary" and len(words) > 4:
            span = max(0.2, item["end"] - item["start"])
            weights = [max(1, len(re.findall(r"[aeiouy]+", re.sub(r"[^A-Za-z]", "", w).casefold()))) for w in words]
            total = sum(weights) or 1.0
            cursor = item["start"]
            for word, weight in zip(words, weights):
                w_end = cursor + span * (weight / total)
                expanded.append({"start": cursor, "end": w_end, "text": word})
                cursor = w_end
        else:
            expanded.append(item)

    if not expanded:
        return []

    expanded = _restore_caption_punctuation(expanded, source_text)

    max_end = max(item["end"] for item in expanded) or duration
    scale = (duration / max_end) if duration > 0 and max_end > duration * 1.02 else 1.0

    current_words: list[str] = []
    cue_start = 0.0
    cue_end = 0.0
    for item in expanded:
        token = item["text"].strip()
        if not token:
            continue
        start = max(0.0, min(duration, item["start"] * scale))
        end = max(start, min(duration, item["end"] * scale))
        candidate = " ".join((*current_words, token))
        if current_words and (len(current_words) >= 4 or len(candidate) > 32):
            groups.append((cue_start, max(cue_start + 0.12, cue_end), " ".join(current_words)))
            current_words = [token]
            cue_start = start
            cue_end = end
        else:
            if not current_words:
                cue_start = start
            current_words.append(token)
            cue_end = end
        if token.endswith((".", "!", "?", ",", ";", ":")):
            groups.append((cue_start, max(cue_start + 0.12, cue_end), " ".join(current_words)))
            current_words = []
    if current_words:
        groups.append((cue_start, min(duration, max(cue_start + 0.12, cue_end)), " ".join(current_words)))

    rows = []
    for index, (start, end, group_text) in enumerate(groups, start=1):
        end = min(duration, max(start + 0.05, end))
        rows.append(f"{index}\n{_srt_time(start)} --> {_srt_time(end)}\n{textwrap.fill(group_text, width=32)}")
    return rows


def write_subtitles(text: str, output_path: str | Path, duration: float = DEFAULT_REEL_SECONDS,
                    timings_path: str | Path | None = None) -> Path:
    """Time compact subtitle cues to real neural TTS word timings, or estimated spoken syllables."""
    words = text.split()
    if not words:
        raise ValueError("Narration is empty; subtitles cannot be generated.")
    path = Path(output_path)
    candidate_timings = timings_path or path.with_suffix(".timings.json")
    boundaries = _load_tts_timings(candidate_timings)
    if boundaries:
        rows = _subtitles_from_timings(boundaries, duration, source_text=text)
        if rows:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n\n".join(rows) + "\n", encoding="utf-8-sig")
            return path
    groups = []
    line = []
    for word in words:
        candidate = " ".join((*line, word))
        if line and (len(line) >= 4 or len(candidate) > 32):
            groups.append(" ".join(line))
            line = [word]
        else:
            line.append(word)
        if word.endswith((".", "!", "?", ",", ";", ":")):
            groups.append(" ".join(line))
            line = []
    if line:
        groups.append(" ".join(line))
    def speech_weight(group):
        weight = 0.0
        for token in group.split():
            word = re.sub(r"[^A-Za-z]", "", token).casefold()
            weight += max(1, len(re.findall(r"[aeiouy]+", word)))
            if token.endswith((".", "!", "?")):
                weight += 0.7
            elif token.endswith((",", ";", ":")):
                weight += 0.35
        return weight

    weights = [speech_weight(group) for group in groups]
    total_weight = sum(weights) or 1.0
    cursor = 0.0
    rows = []
    for index, (group, weight) in enumerate(zip(groups, weights), start=1):
        start = cursor
        cursor += duration * weight / total_weight
        end = min(duration, cursor)
        rows.append(f"{index}\n{_srt_time(start)} --> {_srt_time(end)}\n{textwrap.fill(group, width=32)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n\n".join(rows) + "\n", encoding="utf-8-sig")
    return path


def _srt_time(value: float) -> str:
    millis = max(0, int(round(value * 1000)))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    seconds, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _font(size: int):
    for name in ("C:/Windows/Fonts/arial.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def render_scene_card(topic: str, scene: dict, index: int, output_path: str | Path) -> Path:
    """Draw an original technology scene plate locally; no stock or model assets."""
    image = Image.new("RGB", (REEL_WIDTH, REEL_HEIGHT), "#0b1020")
    draw = ImageDraw.Draw(image)
    for y in range(REEL_HEIGHT):
        ratio = y / REEL_HEIGHT
        draw.line((0, y, REEL_WIDTH, y), fill=(10, int(18 + 14*ratio), int(36 + 30*ratio)))
    accent = (75, 229, 205)
    draw.ellipse((485, -80, 850, 285), outline=(30, 91, 119), width=4)
    draw.ellipse((525, -40, 810, 245), outline=(24, 67, 96), width=2)
    for x in range(45, REEL_WIDTH, 45):
        draw.line((x, 245, x, 1060), fill=(19, 39, 61), width=1)
    draw.rounded_rectangle((54, 100, 242, 151), radius=18, fill=(17, 42, 58))
    draw.text((73, 116), f"TECH BRIEF  /  0{index+1}", font=_font(17), fill=accent)
    headline = str(scene.get("on_screen_text") or topic)[:100]
    y = 390
    for line in textwrap.wrap(headline, width=22)[:4]:
        draw.text((56, y), line, font=_font(46), fill=(245, 249, 255), stroke_width=1, stroke_fill=(10, 18, 36))
        y += 65
    for line in textwrap.wrap(str(scene.get("description") or topic), width=40)[:3]:
        draw.text((58, y + 24), line, font=_font(22), fill=(170, 190, 211))
        y += 34
    seed = sum(ord(char) for char in f"{topic}-{index}")
    points = [(70 + (seed * (n + 3) % 570), 950 + n * 32) for n in range(5)]
    for a, b in zip(points, points[1:]):
        draw.line((a, b), fill=(39, 145, 178), width=5)
    for x, yy in points:
        draw.ellipse((x-10, yy-10, x+10, yy+10), fill=accent)
    draw.text((56, 1185), "TRENDPILOT  /  TECHNOLOGY, EXPLAINED", font=_font(16), fill=(137, 165, 189))
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "PNG", optimize=True)
    return path


def create_motion_video(topic: str, scenes: list[dict], output_path: str | Path,
                        duration: float = DEFAULT_REEL_SECONDS) -> Path:
    """Render four FLUX images at final resolution with bounded filter threads."""
    ffmpeg, _ = ffmpeg_tools()
    if not MIN_REEL_SCENES <= len(scenes) <= MAX_REEL_SCENES:
        raise ValueError("A Reel needs three or four topic-specific image scenes.")
    duration = max(0.1, float(duration))
    images = [Path(scene.get("image_path") or "") for scene in scenes]
    invalid = []
    for path in images:
        try:
            if not path.is_file() or path.stat().st_size < 128:
                invalid.append(str(path))
                continue
            with Image.open(path) as image:
                image.verify()
        except (OSError, ValueError):
            invalid.append(str(path))
    if invalid:
        raise ValueError(f"Reel input image validation failed; missing or invalid image(s): {invalid}")
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    filters, inputs = [], []
    transition_seconds = 0.2
    scene_frames = math.ceil(
        ((duration + (len(scenes) - 1) * transition_seconds) / len(scenes)) * FPS
    )
    scene_seconds = scene_frames / FPS
    scene_step = scene_seconds - transition_seconds
    for index, image_path in enumerate(images):
        inputs.extend(["-i", str(image_path)])
        filters.append(
            f"[{index}:v]scale={REEL_WIDTH}:{REEL_HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={REEL_WIDTH}:{REEL_HEIGHT},"
            f"zoompan=z='min(zoom+0.00045,1.07)':x='iw/2-(iw/zoom/2)':"
            f"y='ih/2-(ih/zoom/2)':d={scene_frames}:s={REEL_WIDTH}x{REEL_HEIGHT}:fps={FPS},"
            "setsar=1,format=yuv420p,settb=AVTB[v{}]".format(index)
        )
    last = "v0"
    for index in range(1, len(scenes)):
        label = f"xf{index}"
        offset = index * scene_step
        filters.append(f"[{last}][v{index}]xfade=transition=fade:duration={transition_seconds}:offset={offset:.6f}[{label}]")
        last = label
    filters.append(f"[{last}]trim=duration={duration:.6f},setpts=PTS-STARTPTS[outv]")
    command = [ffmpeg, "-y", "-filter_complex_threads", "1", *inputs, "-filter_complex", ";".join(filters),
         "-map", "[outv]", "-an", "-t", f"{duration:.6f}", "-c:v", "libx264",
         "-crf", "21", "-preset", "ultrafast", "-threads", "1",
         "-x264-params", "rc-lookahead=10:ref=1:bframes=0",
         "-pix_fmt", "yuv420p", "-r", str(FPS), "-movflags", "+faststart", str(output)]
    logger.info("reel_ffmpeg_stage_start stage=source scenes=%s duration=%.2f preset=ultrafast crf=21 threads=1",
                len(scenes), duration)
    stage_started = time.monotonic()
    with _ffmpeg_render_lock:
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=FFMPEG_RENDER_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            output.unlink(missing_ok=True)
            logger.error("reel_ffmpeg_timeout stage=source timeout_seconds=%s elapsed=%.1f",
                         FFMPEG_RENDER_TIMEOUT, time.monotonic() - stage_started)
            raise RuntimeError(f"FFmpeg source render exceeded {FFMPEG_RENDER_TIMEOUT} seconds; partial output removed for safe retry.") from exc
    elapsed = time.monotonic() - stage_started
    if result.returncode or not output.is_file() or output.stat().st_size < 1024:
        output_state = f"exists={output.is_file()}, size={output.stat().st_size if output.is_file() else 0}"
        output.unlink(missing_ok=True)
        logger.error("reel_ffmpeg_stage_failed stage=source exit_code=%s elapsed=%.1f stderr=%s",
                     result.returncode, elapsed, (result.stderr or "<empty>")[-600:])
        raise RuntimeError(
            f"FFmpeg animated Reel command failed: exit_code={result.returncode}; "
            f"output=({output_state}); inputs={[str(path) for path in images]}; "
            f"complete_stderr={result.stderr or '<empty>'}"
        )
    logger.info("reel_ffmpeg_stage_ok stage=source exit_code=0 elapsed=%.1f bytes=%s",
                elapsed, output.stat().st_size)
    validate_video(output)
    return output



def generate_background_music(output_path: str | Path, duration: float = DEFAULT_REEL_SECONDS) -> Path:
    """Create an original royalty-free ambient music bed locally as PCM WAV."""
    sample_rate = 22050
    frequencies = (130.81, 164.81, 196.00, 261.63)
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output), "wb") as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        chunk = bytearray()
        for frame in range(int(sample_rate * duration)):
            seconds = frame / sample_rate
            fade = min(1.0, seconds / 0.7, max(0.0, (duration - seconds) / 0.9))
            pulse = 0.78 + 0.22 * math.sin(2 * math.pi * 0.25 * seconds)
            sample = sum(math.sin(2 * math.pi * freq * seconds) for freq in frequencies)
            sample = int(max(-1.0, min(1.0, sample * fade * pulse * 0.035)) * 32767)
            chunk.extend(struct.pack("<hh", sample, sample))
            if len(chunk) >= 64 * 1024:
                audio.writeframesraw(chunk)
                chunk.clear()
        if chunk:
            audio.writeframesraw(chunk)
    return output



def process_video(video_path: str | Path, voice_path: str | Path, subtitle_path: str | Path,
                  output_path: str | Path, background_music_path: str | Path | None = None) -> Path:
    ffmpeg, _ = ffmpeg_tools()
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    duration = wav_duration(voice_path)
    if duration <= 0:
        raise ValueError("Voiceover must have a positive duration.")
    if background_music_path is None:
        background_music_path = generate_background_music(output.parent / "background-music.wav", duration)
    duration_text = f"{duration:.6f}"
    required_inputs = [Path(video_path), Path(voice_path), Path(subtitle_path), Path(background_music_path)]
    invalid_inputs = [f"{path} (missing/empty)" for path in required_inputs
                      if not path.is_file() or path.stat().st_size == 0]
    if invalid_inputs:
        raise ValueError(f"FFmpeg input validation failed: {invalid_inputs}")
    srt = str(Path(subtitle_path).resolve()).replace("\\", "/").replace(":", r"\:")
    subtitle_filter = (
        f"subtitles='{srt}':force_style='FontName=Arial,FontSize=8,"
        "PrimaryColour=&H00FFFFFF,BackColour=&H80000000,BorderStyle=3,"
        "Outline=0,Shadow=0,Alignment=2,MarginV=24,MarginL=24,MarginR=24'"
    )
    resolved_crf, resolved_preset, resolved_audio_bitrate = _compression_config(
        preset=os.getenv("REEL_PROCESS_PRESET") or DEFAULT_PROCESS_PRESET
    )
    command = [ffmpeg, "-y", "-filter_complex_threads", "1", "-i", str(video_path), "-i", str(voice_path), "-i", str(background_music_path),
         "-filter_complex", f"[0:v]tpad=stop_mode=clone:stop_duration={duration_text},trim=duration={duration_text},{subtitle_filter}[video];"
         f"[1:a]aresample=44100,loudnorm=I=-16:TP=-1.5:LRA=9,apad,atrim=0:{duration_text}[voice];"
         f"[2:a]aresample=44100,lowpass=f=1800,volume=0.06,apad,atrim=0:{duration_text}[music];"
         "[voice][music]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
         "alimiter=limit=0.95[audio]",
         "-map", "[video]", "-map", "[audio]", "-t", duration_text,
         "-c:v", "libx264", "-crf", str(resolved_crf), "-preset", resolved_preset,
         "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
         "-x264-params", "rc-lookahead=10:ref=1:bframes=0:me=dia:subme=1",
         "-maxrate", "3M", "-bufsize", "2M",
         "-max_muxing_queue_size", "1024",
         "-threads", "1", "-r", str(FPS),
         "-c:a", "aac", "-b:a", resolved_audio_bitrate,
         "-ar", "44100", "-ac", "2",
         "-movflags", "+faststart", str(output)]
    logger.info("reel_ffmpeg_stage_start stage=final duration=%.2f preset=%s crf=%s audio=%s threads=1",
                duration, resolved_preset, resolved_crf, resolved_audio_bitrate)
    stage_started = time.monotonic()
    with _ffmpeg_render_lock:
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=FFMPEG_RENDER_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            output.unlink(missing_ok=True)
            logger.error("reel_ffmpeg_timeout stage=final timeout_seconds=%s elapsed=%.1f",
                         FFMPEG_RENDER_TIMEOUT, time.monotonic() - stage_started)
            raise RuntimeError(f"FFmpeg final render exceeded {FFMPEG_RENDER_TIMEOUT} seconds; partial output removed for safe retry.") from exc
    elapsed = time.monotonic() - stage_started
    if result.returncode or not output.is_file() or output.stat().st_size < 1024:
        output_state = f"exists={output.is_file()}, size={output.stat().st_size if output.is_file() else 0}"
        output.unlink(missing_ok=True)
        logger.error("reel_ffmpeg_stage_failed stage=final exit_code=%s elapsed=%.1f stderr=%s",
                     result.returncode, elapsed, (result.stderr or "<empty>")[-600:])
        raise RuntimeError(
            f"FFmpeg final Reel command failed: exit_code={result.returncode}; "
            f"output=({output_state}); inputs={[str(path) for path in required_inputs]}; "
            f"complete_stderr={result.stderr or '<empty>'}"
        )
    logger.info("reel_ffmpeg_stage_ok stage=final exit_code=0 elapsed=%.1f bytes=%s",
                elapsed, output.stat().st_size)
    try:
        validate_video(output, require_audio=True)
    except (OSError, RuntimeError, ValueError) as exc:
        output.unlink(missing_ok=True)
        logger.error("reel_ffmpeg_validation_failed stage=final error=%s", str(exc)[:400])
        raise RuntimeError(
            f"Final Reel validation failed; partial output removed for safe retry: {exc}"
        ) from exc
    return output

def _compression_config(crf: int | None = None, preset: str | None = None,
                        audio_bitrate: str | None = None) -> tuple[int, str, str]:
    raw_crf = crf if crf is not None else os.getenv("REEL_COMPRESS_CRF", str(DEFAULT_REEL_CRF))
    try:
        resolved_crf = max(18, min(28, int(raw_crf)))
    except (TypeError, ValueError):
        resolved_crf = DEFAULT_REEL_CRF
    resolved_preset = (preset or os.getenv("REEL_COMPRESS_PRESET") or DEFAULT_REEL_PRESET).strip().lower()
    if resolved_preset not in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"):
        resolved_preset = DEFAULT_REEL_PRESET
    resolved_audio_bitrate = (audio_bitrate or os.getenv("REEL_COMPRESS_AUDIO_BITRATE") or DEFAULT_REEL_AUDIO_BITRATE).strip()
    if not re.fullmatch(r"\d{2,3}k", resolved_audio_bitrate):
        resolved_audio_bitrate = DEFAULT_REEL_AUDIO_BITRATE
    return resolved_crf, resolved_preset, resolved_audio_bitrate


def compress_video(input_path: str | Path, output_path: str | Path | None = None,
                   crf: int | None = None, preset: str | None = None,
                   audio_bitrate: str | None = None) -> Path:
    """Compress a rendered 1080x1920 H.264/AAC MP4; retain the original if compression fails or grows."""
    source = Path(input_path)
    target = Path(output_path) if output_path is not None else source
    if not source.is_file() or source.stat().st_size < 1024:
        raise ValueError("Cannot compress a missing or invalid MP4 file.")
    enabled = (os.getenv("REEL_COMPRESS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off"))
    if not enabled:
        if target != source:
            shutil.copy2(source, target)
        return target

    ffmpeg, _ = ffmpeg_tools()
    resolved_crf, resolved_preset, resolved_audio_bitrate = _compression_config(crf, preset, audio_bitrate)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = target.with_name(f".{target.stem}.compress-{os.getpid()}-{int(time.monotonic() * 1000)}.mp4")
    original_size = source.stat().st_size

    command = [
        ffmpeg, "-y", "-i", str(source),
        "-c:v", "libx264", "-preset", resolved_preset, "-crf", str(resolved_crf),
        "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
        "-vf", f"scale={REEL_WIDTH}:{REEL_HEIGHT}:flags=lanczos,setsar=1",
        "-r", str(FPS),
        "-c:a", "aac", "-b:a", resolved_audio_bitrate, "-ar", "44100", "-ac", "2",
        "-threads", "2", "-movflags", "+faststart",
        str(tmp_output),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=FFMPEG_RENDER_TIMEOUT, check=False)
        if result.returncode or not tmp_output.is_file() or tmp_output.stat().st_size < 1024:
            logger.warning(
                "reel_compress_failed exit=%s crf=%s preset=%s stderr=%s; retaining original",
                result.returncode, resolved_crf, resolved_preset, (result.stderr or "")[-400:],
            )
            tmp_output.unlink(missing_ok=True)
            if target != source:
                shutil.copy2(source, target)
            return target
        validate_video(tmp_output, require_audio=True)
        compressed_size = tmp_output.stat().st_size
        if compressed_size >= original_size:
            logger.info(
                "reel_compress_skipped original_bytes=%s compressed_bytes=%s crf=%s preset=%s",
                original_size, compressed_size, resolved_crf, resolved_preset,
            )
            tmp_output.unlink(missing_ok=True)
            if target != source:
                shutil.copy2(source, target)
            return target
        os.replace(tmp_output, target)
        reduction_pct = (1.0 - compressed_size / original_size) * 100.0
        logger.info(
            "reel_compress_ok original_bytes=%s compressed_bytes=%s reduction_pct=%.1f crf=%s preset=%s audio=%s",
            original_size, compressed_size, reduction_pct, resolved_crf, resolved_preset, resolved_audio_bitrate,
        )
        return target
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        tmp_output.unlink(missing_ok=True)
        logger.warning("reel_compress_error crf=%s preset=%s error=%s; retaining original",
                       resolved_crf, resolved_preset, str(exc)[:300])
        if target != source:
            shutil.copy2(source, target)
        return target
