from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase

from ytdl.views import (
    extract_video_id,
    extract_with_pytubefix,
    get_ffmpeg_location,
    get_js_runtime_config,
    is_valid_youtube_url,
)


class URLValidationTests(TestCase):
    def test_extract_video_id_formats(self):
        self.assertEqual(extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(extract_video_id("https://youtu.be/RE-r6MyOcZU?si=abc123"), "RE-r6MyOcZU")
        self.assertEqual(extract_video_id("https://www.youtube.com/shorts/aqz-KE-bpKQ"), "aqz-KE-bpKQ")
        self.assertEqual(extract_video_id("https://www.youtube.com/live/dQw4w9WgXcQ?feature=share"), "dQw4w9WgXcQ")
        self.assertEqual(extract_video_id("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertIsNone(extract_video_id("https://www.youtube.com/@SomeChannel"))
        self.assertFalse(is_valid_youtube_url("https://example.com/watch?v=dQw4w9WgXcQ"))

    def test_is_valid_youtube_url(self):
        self.assertTrue(is_valid_youtube_url("https://www.youtube.com/watch?v=RE-r6MyOcZU"))
        self.assertTrue(is_valid_youtube_url("https://youtube.com/shorts/aqz-KE-bpKQ"))
        self.assertTrue(is_valid_youtube_url("youtu.be/dQw4w9WgXcQ"))
        self.assertFalse(is_valid_youtube_url("https://www.youtube.com/"))
        self.assertFalse(is_valid_youtube_url("https://evil.com/watch?v=dQw4w9WgXcQ"))
        self.assertFalse(is_valid_youtube_url("not a url"))


class EnvironmentIntegrationTests(TestCase):
    def test_js_runtime_and_ffmpeg_detected(self):
        js_dict, js_cli = get_js_runtime_config()
        self.assertIsNotNone(js_dict)
        self.assertIsNotNone(js_cli)
        ffmpeg_path = get_ffmpeg_location()
        self.assertIsNotNone(ffmpeg_path)


class WebRoutesAndValidationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()

    def test_static_and_info_routes(self):
        for route in ["/", "/br/", "/fr/", "/id/", "/privacy-policy/", "/terms-and-conditions/", "/sitemap.xml", "/robots.txt", "/health/"]:
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200, f"Route {route} returned {resp.status_code}")

    def test_invalid_url_submission_returns_400(self):
        resp = self.client.post("/", {"url": "https://example.com/not-youtube"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn(b"Enter correct YouTube URL.", resp.content)

    def test_download_endpoint_rejects_invalid_params(self):
        self.assertEqual(self.client.get("/download-stream/?v=../bad").status_code, 400)
        self.assertEqual(self.client.get("/download-stream/?v=dQw4w9WgXcQ&fid=bad;cmd").status_code, 400)
        self.assertEqual(self.client.get("/convert-mp3/?v=bad").status_code, 400)
        self.assertEqual(self.client.get("/convert-mp3/?v=dQw4w9WgXcQ&abr=999k").status_code, 400)

    def test_home_post_renders_video_results(self):
        mock_data = {
            "id": "dQw4w9WgXcQ",
            "title": "Sample Video Title",
            "author": "Sample Channel",
            "streams": [
                {
                    "format_id": "137",
                    "resolution": "1080p",
                    "height": 1080,
                    "is_progressive": 0,
                    "extension": "mp4",
                    "file_size": "25.0 MB",
                    "video_url": "https://example.com/v.mp4",
                }
            ],
            "stream_audio": [
                {
                    "format_id": "mp3-320",
                    "resolution": "320 kbps (High Quality)",
                    "extension": "mp3",
                    "file_size": "MP3 Audio",
                    "is_mp3": True,
                    "abr": "320k",
                    "video_url": "https://example.com/a.m4a",
                }
            ],
            "description": "Sample description",
            "likes": 100,
            "dislikes": 0,
            "thumb": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
            "duration": 3.5,
            "views": "1,000,000",
        }
        with patch("ytdl.views.get_video_data", return_value=mock_data):
            resp = self.client.post("/", {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Sample Video Title")
            self.assertContains(resp, "Sample Channel")
            self.assertContains(resp, "1080p")
            self.assertContains(resp, "/convert-mp3/?v=dQw4w9WgXcQ")

    def test_pytubefix_fallback_structure(self):
        class FakeStream:
            subtype = "mp4"
            itag = 18
            filesize = 10485760
            resolution = "360p"
            is_progressive = True
            url = "https://example.com/video.mp4"

        class FakeAudioStream:
            subtype = "m4a"
            itag = 140
            filesize = 3145728
            resolution = None
            abr = "128kbps"
            url = "https://example.com/audio.m4a"

        class FakeYouTube:
            video_id = "dQw4w9WgXcQ"
            title = "Fallback Video"
            author = "Fallback Channel"
            description = "Fallback Desc"
            thumbnail_url = "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"
            length = 212
            views = 5000
            streams = [FakeStream(), FakeAudioStream()]

            def __init__(self, *args, **kwargs):
                pass

        with patch("ytdl.views.YouTube", FakeYouTube):
            data = extract_with_pytubefix("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            self.assertEqual(data["title"], "Fallback Video")
            self.assertEqual(data["author"], "Fallback Channel")
            self.assertEqual(data["description"], "Fallback Desc")
            self.assertEqual(data["streams"][0]["format_id"], "18")
            self.assertTrue(any(a.get("is_mp3") for a in data["stream_audio"]))
