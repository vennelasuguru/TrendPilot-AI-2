import os
import sys
import tempfile
import unittest
import pytest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import reels
import imagegen


def _assets(scene_count):
    scenes = [
        {"description": f"Scene {index}", "image_prompt": f"Visual {index}",
         "on_screen_text": f"Detail {index}"}
        for index in range(scene_count)
    ]
    return {"narration": " ".join(["A supported factual detail"] * 85),
            "scenes": scenes, "caption": "Story summary", "hashtags": ["Technology"]}


@pytest.mark.no_postgres_fixture
class ReelSceneContractTests(unittest.TestCase):
    def _response(self, scene_count):
        return SimpleNamespace(
            status_code=200,
            headers={},
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"message": {"content": __import__("json").dumps(_assets(scene_count))}}]},
        )

    def test_script_accepts_three_scenes(self):
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}), \
             patch.object(reels.requests, "post", return_value=self._response(3)):
            self.assertEqual(len(reels.generate_reel_assets("A technology story")["scenes"]), 3)

    def test_script_keeps_all_four_scenes(self):
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}), \
             patch.object(reels.requests, "post", return_value=self._response(4)):
            self.assertEqual(len(reels.generate_reel_assets("A technology story")["scenes"]), 4)

    def test_script_rejects_fewer_than_four_for_worker_retry(self):
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}), \
             patch.object(reels.requests, "post", return_value=self._response(2)):
            with self.assertRaisesRegex(RuntimeError, "three or four"):
                reels.generate_reel_assets("A technology story")

    def test_script_retries_transient_503(self):
        failure = SimpleNamespace(status_code=503, headers={}, raise_for_status=lambda: (_ for _ in ()).throw(reels.requests.HTTPError("503")))
        success = self._response(4)
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}), \
             patch.object(reels.requests, "post", side_effect=[failure, success]) as post, \
             patch.object(reels.time, "sleep"):
            result = reels.generate_reel_assets("A technology story")
        self.assertEqual(len(result["scenes"]), 4)
        self.assertEqual(post.call_count, 2)

    def test_script_retries_transient_connection_failure(self):
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}), \
             patch.object(reels.requests, "post", side_effect=[reels.requests.ConnectionError("temporary"), self._response(4)]) as post, \
             patch.object(reels.time, "sleep"):
            result = reels.generate_reel_assets("A technology story")
        self.assertEqual(len(result["scenes"]), 4)
        self.assertEqual(post.call_count, 2)

    def test_renderer_passes_exactly_four_images_to_ffmpeg(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scenes = []
            for index in range(4):
                path = root / f"{index}.png"
                Image.new("RGB", (320, 400), (index * 30, 80, 120)).save(path)
                scenes.append({"image_path": str(path)})
            output = root / "output.mp4"
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                 patch.object(reels.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")) as run, \
                 patch.object(reels, "validate_video"):
                output.write_bytes(b"x" * 2048)
                reels.create_motion_video("Topic", scenes, output)
            command = run.call_args.args[0]
            self.assertEqual(command.count("-i"), 4)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 600)
            self.assertIn("scale=1080:1920", command[command.index("-filter_complex") + 1])
            self.assertIn("-filter_complex_threads", command)

    def test_ffmpeg_generates_valid_video_from_four_images(self):
        try:
            reels.ffmpeg_tools()
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scenes = []
            for index in range(4):
                path = root / f"actual-{index}.jpg"
                Image.new("RGB", (360, 480), (index * 45, 90, 140)).save(path)
                scenes.append({"image_path": str(path)})
            output = reels.create_motion_video(
                "Integration test", scenes, root / "actual.mp4", duration=reels.DEFAULT_REEL_SECONDS,
            )
            self.assertGreater(output.stat().st_size, 1024)
            self.assertAlmostEqual(reels.probe_video_duration(output), reels.DEFAULT_REEL_SECONDS, delta=0.15)
            self.assertEqual(reels.validate_video(output)["width"], 1080)

            # Exercise the local subtitle, narration-audio, and background-audio
            # mux path using silence fixtures; no remote or paid service is used.
            voice = root / "voice.wav"
            background = root / "background.wav"
            for audio_path in (voice, background):
                with wave.open(str(audio_path), "wb") as audio:
                    audio.setnchannels(1)
                    audio.setsampwidth(2)
                    audio.setframerate(22050)
                    audio.writeframes(b"\0\0" * int(22050 * reels.DEFAULT_REEL_SECONDS))
            subtitles = reels.write_subtitles("A local test caption.", root / "subtitles.srt", reels.DEFAULT_REEL_SECONDS)
            final = reels.process_video(output, voice, subtitles, root / "final.mp4", background)
            final_report = reels.validate_video(final, require_audio=True)
            self.assertEqual(final_report["width"], 1080)
            self.assertTrue(final_report["audio"])

    def test_renderer_rejects_non_four_image_inputs(self):
        with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")):
            with self.assertRaisesRegex(ValueError, "three or four"):
                reels.create_motion_video("Topic", [{"image_path": "one.png"}, {"image_path": "two.png"}], "out.mp4")
            with self.assertRaisesRegex(ValueError, "three or four"):
                reels.create_motion_video("Topic", [{"image_path": f"{i}.png"} for i in range(5)], "out.mp4")

    def test_renderer_rejects_corrupt_image_among_four_inputs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scenes = []
            for index in range(4):
                path = root / f"{index}.png"
                path.write_bytes(b"invalid image data" * 20) if index == 2 else Image.new("RGB", (320, 400)).save(path)
                scenes.append({"image_path": str(path)})
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                 patch.object(reels.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "missing or invalid"):
                    reels.create_motion_video("Topic", scenes, root / "out.mp4")
            run.assert_not_called()

    def test_cloudflare_account_limited_429_codes_retry_without_quota_assumption(self):
        for code in (3036, 4006):
            failure = SimpleNamespace(
                status_code=429, headers={},
                json=lambda code=code: {"errors": [{"code": code, "message": "Daily free allocation exhausted"}]},
            )
            with self.subTest(code=code), \
                 patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "local-test", "CLOUDFLARE_API_TOKEN": "local-test-token"}), \
                 patch.object(imagegen.requests, "post", return_value=failure) as post, \
                 patch.object(imagegen.time, "sleep") as sleep:
                with self.assertRaises(imagegen.CloudflareImageGenerationError) as raised:
                    imagegen.cloudflare_flux_image("scene", "topic")
                self.assertEqual(raised.exception.status_code, 429)
                self.assertEqual(raised.exception.provider_code, code)
                self.assertFalse(raised.exception.quota_exhausted)
                self.assertEqual(post.call_count, 1)
                sleep.assert_not_called()

    def test_unknown_explicit_quota_message_is_deferred_without_retry(self):
        response = SimpleNamespace(
            status_code=429, headers={},
            json=lambda: {"errors": [{"code": 9999, "message": "Daily quota exhausted"}]},
        )
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "local-test", "CLOUDFLARE_API_TOKEN": "local-test-token"}), \
             patch.object(imagegen.requests, "post", return_value=response) as post:
            with self.assertRaises(imagegen.CloudflareImageGenerationError) as raised:
                imagegen.cloudflare_flux_image("scene", "topic")
        self.assertTrue(raised.exception.quota_exhausted)
        self.assertEqual(post.call_count, 1)

    def test_payment_required_is_classified_as_quota_exhaustion(self):
        response = SimpleNamespace(
            status_code=402, headers={}, ok=False,
            json=lambda: {"errors": [{"code": 9999, "message": "Payment required"}]},
        )
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "local-test", "CLOUDFLARE_API_TOKEN": "local-test-token"}), \
             patch.object(imagegen.requests, "post", return_value=response) as post:
            with self.assertRaises(imagegen.CloudflareImageGenerationError) as raised:
                imagegen.cloudflare_flux_image("scene", "topic")
        self.assertTrue(raised.exception.permanent)
        self.assertTrue(raised.exception.quota_exhausted)
        self.assertEqual(post.call_count, 1)

    def test_cloudflare_retries_transient_server_failures(self):
        response = SimpleNamespace(
            status_code=503, headers={}, ok=False,
            json=lambda: {"errors": [{"code": 5000, "message": "temporarily unavailable"}]},
        )
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "local-test", "CLOUDFLARE_API_TOKEN": "local-test-token"}), \
             patch.object(imagegen.requests, "post", return_value=response) as post, \
             patch.object(imagegen.time, "sleep"):
            with self.assertRaises(imagegen.CloudflareImageGenerationError):
                imagegen.cloudflare_flux_image("scene", "topic")
        self.assertEqual(post.call_count, 3)

    def test_neural_voice_never_silently_falls_back_when_missing_or_failed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "voiceover.wav"
            with patch.dict(os.environ, {"REEL_TTS_PROVIDER": "neural"}), \
                 patch.object(reels, "_neural_tts_available", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "edge-tts"):
                    reels.generate_voiceover("Hello technology world.", output)
            with patch.dict(os.environ, {"REEL_TTS_PROVIDER": "neural"}), \
                 patch.object(reels, "_neural_tts_available", return_value=True), \
                 patch.object(reels, "_synthesize_neural_voiceover", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "No fallback voice was used"):
                    reels.generate_voiceover("Hello technology world.", output)

    def test_preserves_new_andrew_multilingual_voice_defaults(self):
        self.assertEqual(reels.DEFAULT_TTS_VOICE, "en-US-AndrewMultilingualNeural")
        self.assertEqual(reels.DEFAULT_TTS_RATE, "-4%")
        self.assertEqual(reels.DEFAULT_TTS_PITCH, "-2Hz")
        self.assertIn("en-US-AndrewNeural", reels.FALLBACK_TTS_VOICES)

    def test_process_video_uses_single_pass_high_profile_fast_preset(self):
        self.assertEqual(reels.DEFAULT_PROCESS_PRESET, "veryfast")
        self.assertEqual(reels.DEFAULT_REEL_PRESET, "veryfast")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video = root / "source.mp4"
            voice = root / "voice.wav"
            srt = root / "subtitles.srt"
            bg = root / "background.wav"
            out = root / "final.mp4"
            video.write_bytes(b"v" * 2048)
            srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
            bg.write_bytes(b"b" * 2048)
            with wave.open(str(voice), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(22050)
                audio.writeframes(b"\0\0" * 22050)

            def fake_run(cmd, **kwargs):
                out.write_bytes(b"f" * 2048)
                return SimpleNamespace(returncode=0, stderr="")

            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                 patch.object(reels.subprocess, "run", side_effect=fake_run) as run, \
                 patch.object(reels, "validate_video") as validate:
                reels.process_video(video, voice, srt, out, bg)
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("-preset") + 1], "veryfast")
            self.assertEqual(command[command.index("-profile:v") + 1], "high")
            self.assertEqual(command[command.index("-threads") + 1], "1")
            self.assertIn("-x264-params", command)
            self.assertIn("+faststart", command)
            validate.assert_called_once_with(out, require_audio=True)

            # Invalid final output must be removed and raise RuntimeError for safe retry.
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                 patch.object(reels.subprocess, "run", side_effect=fake_run), \
                 patch.object(reels, "validate_video", side_effect=ValueError("no audio stream")):
                with self.assertRaisesRegex(RuntimeError, "Final Reel validation failed; partial output removed"):
                    reels.process_video(video, voice, srt, out, bg)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
