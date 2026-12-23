import os
import sys
import tempfile
import unittest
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

    def test_script_rejects_fewer_than_three_for_worker_retry(self):
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}), \
             patch.object(reels.requests, "post", return_value=self._response(2)):
            with self.assertRaisesRegex(RuntimeError, "fewer than three"):
                reels.generate_reel_assets("A technology story")

    def test_script_retries_transient_503(self):
        failure = SimpleNamespace(status_code=503, headers={}, raise_for_status=lambda: (_ for _ in ()).throw(reels.requests.HTTPError("503")))
        success = self._response(3)
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}), \
             patch.object(reels.requests, "post", side_effect=[failure, success]) as post, \
             patch.object(reels.time, "sleep"):
            result = reels.generate_reel_assets("A technology story")
        self.assertEqual(len(result["scenes"]), 3)
        self.assertEqual(post.call_count, 2)

    def test_renderer_passes_three_and_four_images_to_ffmpeg(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for count in (3, 4):
                scenes = []
                for index in range(count):
                    path = root / f"{count}-{index}.png"
                    Image.new("RGB", (320, 400), (index * 30, 80, 120)).save(path)
                    scenes.append({"image_path": str(path)})
                output = root / f"output-{count}.mp4"
                with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                     patch.object(reels.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")) as run, \
                     patch.object(reels, "validate_video"):
                    output.write_bytes(b"x" * 2048)
                    reels.create_motion_video("Topic", scenes, output)
                command = run.call_args.args[0]
                self.assertEqual(command.count("-i"), count)

    def test_ffmpeg_generates_valid_video_from_three_and_four_images(self):
        try:
            reels.ffmpeg_tools()
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for count in (3, 4):
                scenes = []
                for index in range(count):
                    path = root / f"actual-{count}-{index}.jpg"
                    Image.new("RGB", (360, 480), (index * 45, 90, 140)).save(path)
                    scenes.append({"image_path": str(path)})
                output = reels.create_motion_video(
                    "Integration test", scenes, root / f"actual-{count}.mp4", duration=1.25,
                )
                self.assertGreater(output.stat().st_size, 1024)
                self.assertAlmostEqual(reels.probe_video_duration(output), 1.25, delta=0.15)

    def test_renderer_rejects_fewer_than_three_images(self):
        with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")):
            with self.assertRaisesRegex(ValueError, "three or four"):
                reels.create_motion_video("Topic", [{"image_path": "one.png"}, {"image_path": "two.png"}], "out.mp4")

    def test_cloudflare_quota_codes_are_classified_without_retry(self):
        for code in (3036, 4006):
            response = SimpleNamespace(
                status_code=429, headers={},
                json=lambda code=code: {"errors": [{"code": code, "message": "quota exhausted"}]},
            )
            with self.subTest(code=code), \
                 patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "local-test", "CLOUDFLARE_API_TOKEN": "local-test-token"}), \
                 patch.object(imagegen.requests, "post", return_value=response) as post, \
                 patch.object(imagegen.time, "sleep"):
                with self.assertRaises(imagegen.CloudflareImageGenerationError) as raised:
                    imagegen.cloudflare_flux_image("scene", "topic")
                self.assertTrue(raised.exception.permanent)
                self.assertEqual(str(raised.exception.provider_code), str(code))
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


if __name__ == "__main__":
    unittest.main()
