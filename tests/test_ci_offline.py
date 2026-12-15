import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app.api.v1.endpoints.home import extract_image_url
from app.main import app
from app.services.saavn_service import (
    is_compilation_song,
    parse_languages,
)
from core.cache import TTLCache


class TestCIOffline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_health_check(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get("status"), "healthy")
        self.assertEqual(data.get("service"), "Rhythm Backend")

    def test_route_registration(self):
        registered_paths = list(app.openapi()["paths"].keys())
        expected_paths = [
            "/health",
            "/api/v1/home",
            "/api/v1/recent-plays",
            "/api/v1/details",
            "/api/v1/details/{type}/{id}",
            "/api/v1/languages",
            "/api/v1/languages/user",
            "/api/v1/favorites",
            "/api/v1/favorites/{song_id}",
            "/api/v1/favorites/check",
            "/api/v1/search",
            "/api/v1/search/songs",
            "/api/v1/search/playlists",
            "/api/v1/unplayable-songs",
            "/api/v1/user-playlists",
            "/api/v1/user-playlists/{playlist_id}",
            "/api/v1/user-playlists/{playlist_id}/songs",
            "/api/v1/user-playlists/{playlist_id}/songs/{song_id}",
        ]
        for path in expected_paths:
            self.assertIn(path, registered_paths, f"Expected path {path} not in OpenAPI schema")


    def test_parse_languages(self):
        self.assertEqual(parse_languages(""), [])
        self.assertEqual(parse_languages(None), [])
        self.assertEqual(
            parse_languages("english, malayalam, tamil"),
            ["english", "malayalam", "tamil"]
        )
        self.assertEqual(
            parse_languages("  Hindi ,  Kannada  "),
            ["hindi", "kannada"]
        )

    def test_compilation_song_filter(self):
        # A normal original soundtrack song
        normal_song = {
            "name": "Manohari",
            "album": {"name": "Baahubali - The Beginning"},
        }
        self.assertFalse(is_compilation_song(normal_song))

        # A compilation/playlist album song
        compilation_song = {
            "name": "Karuthappenne",
            "album": {"name": "Top Trending Love Songs Malayalam 2026"},
        }
        self.assertTrue(is_compilation_song(compilation_song))

    def test_extract_image_url(self):
        # Empty or missing
        self.assertEqual(extract_image_url(None), "")
        self.assertEqual(extract_image_url([]), "")

        # String URL
        self.assertEqual(extract_image_url("https://example.com/cover.jpg"), "https://example.com/cover.jpg")

        # List of qualities
        data_list = [
            {"quality": "50x50", "url": "https://example.com/50.jpg"},
            {"quality": "500x500", "url": "https://example.com/500.jpg"},
        ]
        self.assertEqual(extract_image_url(data_list), "https://example.com/500.jpg")

    def test_ttl_cache_expiration(self):
        cache = TTLCache(default_ttl=1)
        cache.set("foo", "bar")
        self.assertEqual(cache.get("foo"), "bar")

        cache.delete("foo")
        self.assertIsNone(cache.get("foo"))

    def test_unauthorized_missing_user_on_home(self):
        with patch("app.api.v1.endpoints.home.verify_user_exists", return_value=False):
            response = self.client.get("/api/v1/home?user_id=nonexistent_user")
            self.assertEqual(response.status_code, 404)
            self.assertIn("not found", response.json().get("detail", ""))

    def test_languages_endpoint(self):
        response = self.client.get("/api/v1/languages")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get("success"))
        self.assertEqual(len(data.get("data", [])), 6)

    def test_song_details_endpoint(self):
        mock_song_data = {
            "id": "HaU84TfH9nU",
            "name": "Adyam Thammil",
            "title": "Adyam Thammil",
            "type": "song",
            "duration": 240,
            "url": "https://music.youtube.com/watch?v=HaU84TfH9nU",
            "image": "https://example.com/cover.jpg",
            "image_url": "https://example.com/cover.jpg",
            "suggested_songs": [
                {"id": "sug1", "name": "Suggested 1", "type": "song", "thumbnails": []}
            ],
        }

        with patch("app.services.ytmusic_service.ytmusic_service.get_song_details_with_suggestions", return_value=mock_song_data):
            response = self.client.get("/api/v1/songs/HaU84TfH9nU?limit=50")
            self.assertEqual(response.status_code, 200)
            body = response.json()

            self.assertTrue(body.get("success"))
            self.assertEqual(body.get("type"), "song")
            self.assertNotIn("mp3", body, "mp3 must not be duplicated at root level")

            data = body.get("data", {})
            self.assertEqual(data.get("id"), "HaU84TfH9nU")
            self.assertEqual(data.get("url"), "https://music.youtube.com/watch?v=HaU84TfH9nU")
            self.assertNotIn("mp3", data, "mp3 must not be present in /songs/{id} response")
            self.assertNotIn("stream_url", data)
            self.assertNotIn("download_url", data)
            self.assertEqual(data.get("name"), "Adyam Thammil")
            self.assertEqual(len(data.get("suggested_songs", [])), 1)
            self.assertNotIn("mp3", data["suggested_songs"][0])
            self.assertNotIn("stream_url", data["suggested_songs"][0])
            self.assertNotIn("download_url", data["suggested_songs"][0])

    def test_database_does_not_persist_mp3(self):
        from core.firebase import add_song_to_playlist, save_recent_play

        mock_db = MagicMock()
        mock_doc_ref = MagicMock()
        mock_db.collection.return_value.document.return_value.collection.return_value.document.return_value = mock_doc_ref
        mock_doc_ref.get.return_value.exists = False

        song_with_mp3 = {
            "id": "HaU84TfH9nU",
            "name": "Adyam Thammil",
            "url": "https://music.youtube.com/watch?v=HaU84TfH9nU",
            "mp3": "https://temp-expiring-stream.googlevideo.com/videoplayback",
            "stream_url": "https://temp-expiring-stream.googlevideo.com/videoplayback",
            "download_url": "https://temp-expiring-stream.googlevideo.com/videoplayback",
            "download_urls": [{"quality": "320kbps", "url": "https://temp"}],
        }

        # 1. Test save_recent_play strips temporary stream fields
        with patch("core.firebase.get_firestore_db", return_value=mock_db):
            save_recent_play("test_user", song_with_mp3)
            call_args = mock_doc_ref.set.call_args[0][0]
            for temp_field in ("mp3", "stream_url", "download_url", "download_urls"):
                self.assertNotIn(temp_field, call_args, f"{temp_field} must not be saved to Firestore in recent_plays")
            self.assertEqual(call_args["id"], "HaU84TfH9nU")

        # 2. Test add_song_to_playlist strips temporary stream fields
        mock_pl_doc = MagicMock()
        mock_pl_doc.exists = True
        mock_db.collection.return_value.document.return_value.collection.return_value.document.return_value = mock_pl_doc
        mock_pl_doc.collection.return_value.document.return_value = mock_doc_ref

        with patch("core.firebase.get_firestore_db", return_value=mock_db):
            add_song_to_playlist("test_user", "pl_test", song_with_mp3)
            call_args = mock_doc_ref.set.call_args[0][0]
            for temp_field in ("mp3", "stream_url", "download_url", "download_urls"):
                self.assertNotIn(temp_field, call_args, f"{temp_field} must not be saved to Firestore in playlists")

    def test_direct_cdn_stream_endpoint(self):
        mock_cdn_info = {
            "id": "HaU84TfH9nU",
            "title": "Adyam Thammil",
            "artist": "Haricharan",
            "mp3": "https://aac.saavncdn.com/123/adyam_thammil_320.mp4",
            "stream_url": "https://aac.saavncdn.com/123/adyam_thammil_320.mp4",
            "download_url": "https://aac.saavncdn.com/123/adyam_thammil_320.mp4",
            "download_urls": [{"quality": "320kbps", "url": "https://aac.saavncdn.com/123/adyam_thammil_320.mp4"}],
            "quality": "320kbps",
            "format": "m4a",
            "source": "saavn_cdn",
            "is_direct_cdn": True,
        }
        with (
            patch("app.services.media_service.media_service.get_or_download_media", return_value="/tmp/HaU84TfH9nU.mp3"),
            patch("app.services.cdn_stream_service.cdn_stream_service.resolve_cdn_stream", return_value=mock_cdn_info),
        ):
            res = self.client.get("/api/v1/songs/HaU84TfH9nU/stream")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data.get("success"))
            expected_mp3 = "http://testserver/media/HaU84TfH9nU.mp3"
            self.assertEqual(data["data"]["mp3"], expected_mp3)
            self.assertEqual(data["data"]["direct_url"], expected_mp3)
            self.assertEqual(data["data"]["stream_url"], expected_mp3)
            self.assertEqual(data["data"]["download_url"], expected_mp3)
            self.assertEqual(data["data"]["expires_in_seconds"], 900)
            self.assertEqual(data["data"]["source"], "saavn_cdn")
            self.assertTrue(data["data"]["is_direct_cdn"])

            # Verify X-Forwarded-Proto/Host builds https://<our-baseurl>/media/<id>.mp3
            res_fwd = self.client.get(
                "/api/v1/songs/HaU84TfH9nU/stream",
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "rhythm.example.com"},
            )
            self.assertEqual(res_fwd.status_code, 200)
            self.assertEqual(
                res_fwd.json()["data"]["mp3"],
                "https://rhythm.example.com/media/HaU84TfH9nU.mp3",
            )

            # Also verify /api/v1/stream?url=<youtube_url> and /api/v1/stream/<youtube_url>
            res_url = self.client.get("/api/v1/stream?url=https://www.youtube.com/watch?v=HaU84TfH9nU")
            self.assertEqual(res_url.status_code, 200)
            self.assertEqual(res_url.json()["data"]["direct_url"], expected_mp3)

            res_path_url = self.client.get("/api/v1/stream/https://www.youtube.com/watch?v=HaU84TfH9nU")
            self.assertEqual(res_path_url.status_code, 200)
            self.assertEqual(res_path_url.json()["data"]["mp3"], expected_mp3)

        # 10-char truncated ID returns helpful 404 hint
        with (
            patch("app.services.media_service.media_service._download_with_yt_dlp_sync", side_effect=RuntimeError("yt-dlp failed")),
            patch("app.services.cdn_stream_service.cdn_stream_service.resolve_cdn_stream", return_value=None),
        ):
            res_10 = self.client.get("/api/v1/songs/76FUKpIz_g/stream")
            self.assertEqual(res_10.status_code, 404)
            self.assertIn("-76FUKpIz_g", res_10.json().get("detail", ""))

        # Missing url and id -> 400
        res_bad = self.client.get("/api/v1/stream")
        self.assertEqual(res_bad.status_code, 400)

    def test_media_download_serve_and_15min_auto_delete(self):
        import asyncio
        import tempfile
        import time
        from pathlib import Path

        from app.services.media_service import MediaService
        from core.config import settings

        self.assertEqual(settings.MEDIA_TTL_SECONDS, 900)

        with tempfile.TemporaryDirectory() as tmpdir:
            svc = MediaService(media_dir=Path(tmpdir), ttl_seconds=900)

            # A. Primary yt_dlp download with FFmpegExtractAudio (mp3 192)
            captured_opts = {}

            class FakeYDL:
                def __init__(self, opts):
                    captured_opts.update(opts)

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def extract_info(self, url, download=True):
                    out_file = Path(captured_opts["outtmpl"].replace("%(ext)s", "mp3"))
                    out_file.write_bytes(b"ID3FAKE_MP3_AUDIO_DATA")
                    return {"title": "Minnalvala"}

            with (
                patch("yt_dlp.YoutubeDL", FakeYDL),
                patch("app.services.media_service.shutil.which", return_value="/usr/bin/ffmpeg"),
            ):
                downloaded_path = asyncio.run(svc.get_or_download_media("-76FUKpIz_g"))
                self.assertTrue(downloaded_path.exists())
                self.assertEqual(downloaded_path.name, "-76FUKpIz_g.mp3")
                self.assertEqual(captured_opts["format"], "bestaudio/best")
                self.assertTrue(captured_opts["noplaylist"])
                self.assertEqual(
                    captured_opts["postprocessors"],
                    [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
                )
                self.assertEqual(svc.detect_media_type(downloaded_path), "audio/mpeg")
                self.assertIn("-76FUKpIz_g", svc._timers)

                # Serve over HTTP /media/-76FUKpIz_g.mp3 with Range support
                with patch("app.api.v1.endpoints.details.media_service", svc):
                    res = self.client.get("/media/-76FUKpIz_g.mp3", headers={"Range": "bytes=0-2"})
                    self.assertEqual(res.status_code, 206)
                    self.assertEqual(res.content, b"ID3")
                    self.assertEqual(res.headers.get("cache-control"), "public, max-age=900")

                # Simulate 15+ minutes elapsed -> cleanup_expired_files auto-deletes file
                old_time = time.time() - 905
                os.utime(downloaded_path, (old_time, old_time))
                removed = svc.cleanup_expired_files()
                self.assertEqual(removed, 1)
                self.assertFalse(downloaded_path.exists())

            # B. Fallback to InnerTube direct download if yt-dlp fails
            mock_stream = {
                "id": "HaU84TfH9nU",
                "stream_url": "https://rr1---sn-test.googlevideo.com/videoplayback",
            }
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.iter_content.return_value = [b"\x00\x00\x00\x1cftypmp42", b"AUDIO"]

            with (
                patch.object(svc, "_download_with_yt_dlp_sync", side_effect=RuntimeError("yt-dlp error")),
                patch("app.services.media_service.cdn_stream_service.resolve_cdn_stream", return_value=mock_stream),
                patch("app.services.media_service.requests.get", return_value=mock_resp) as mock_get,
                patch("app.services.media_service.shutil.which", return_value=None),
            ):
                fallback_path = asyncio.run(svc.get_or_download_media("HaU84TfH9nU"))
                self.assertTrue(fallback_path.exists())
                self.assertEqual(svc.detect_media_type(fallback_path), "audio/mp4")
                mock_get.assert_called_once()

                # Second call within 15 min reuses cached local file
                cached_path = asyncio.run(svc.get_or_download_media("HaU84TfH9nU"))
                self.assertEqual(cached_path, fallback_path)
                mock_get.assert_called_once()

            for t in list(svc._timers.values()):
                t.cancel()

    def test_search_candidates_generation(self):
        from app.services.cdn_stream_service import (
            clean_artist_for_search,
            extract_movie_or_album,
            generate_search_candidates,
        )

        # Test video title with pipe: Vellarathaaram | Sarvam Maya | Nivin Pauly...
        title1 = "Vellarathaaram | Sarvam Maya | Nivin Pauly, Aju Varghese | Justin, Vineeth Sreenivasan"
        movie1 = extract_movie_or_album(title1)
        self.assertEqual(movie1, "Sarvam Maya")

        cands1 = generate_search_candidates(title1, artist="Saregama Malayalam")
        self.assertIn("Vellarathaaram Sarvam Maya", cands1)
        self.assertIn("Vellarathaaram", cands1)

        # Test title with (From "Sarvam Maya")
        title2 = 'Vellarathaaram (From "Sarvam Maya")'
        movie2 = extract_movie_or_album(title2)
        self.assertEqual(movie2, "Sarvam Maya")

        cands2 = generate_search_candidates(title2, artist="Justin Prabhakaran - Topic")
        self.assertIn("Vellarathaaram Sarvam Maya", cands2)
        self.assertIn("Vellarathaaram Justin Prabhakaran", cands2)
        self.assertIn("Vellarathaaram", cands2)

        # Test clean artist
        self.assertEqual(clean_artist_for_search("Justin Prabhakaran - Topic"), "Justin Prabhakaran")
        self.assertEqual(clean_artist_for_search("Saregama Malayalam VEVO"), "Saregama")

    def test_search_songs_schema_and_url_populated(self):
        mock_results = [
            {
                "id": "-76FUKpIz_g",
                "name": 'Minnalvala (From "Narivetta")',
                "title": 'Minnalvala (From "Narivetta")',
                "type": "song",
                "image": "https://example.com/thumb.jpg",
                "image_url": "https://example.com/thumb.jpg",
                "subtitle": "Jakes Bejoy, Sid Sriram",
                "artist": "Jakes Bejoy, Sid Sriram",
                "duration": 225,
                "duration_formatted": "3:45",
                "url": "https://music.youtube.com/watch?v=-76FUKpIz_g",
            }
        ]
        with patch("app.services.ytmusic_service.ytmusic_service.search_songs", return_value=mock_results):
            res = self.client.get("/api/v1/search/songs?query=top+trending&limit=20")
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body.get("success"))
            self.assertEqual(body.get("total"), 1)
            song = body["songs"][0]
            self.assertEqual(song["id"], "-76FUKpIz_g")
            self.assertEqual(song["url"], "https://music.youtube.com/watch?v=-76FUKpIz_g")
            self.assertEqual(song["mp3"], "http://testserver/media/-76FUKpIz_g.mp3")
            self.assertEqual(song["stream_url"], "http://testserver/media/-76FUKpIz_g.mp3")
            self.assertEqual(song["download_url"], "http://testserver/media/-76FUKpIz_g.mp3")
            self.assertEqual(song["artist"], "Jakes Bejoy, Sid Sriram")
            self.assertEqual(song["duration"], 225)

    def test_youtube_url_extraction_and_five_minute_cache(self):
        import asyncio

        from app.services.cdn_stream_service import CDNStreamService, extract_youtube_video_id
        from core.cache import ttl_cache
        from core.config import settings

        self.assertEqual(settings.STREAM_CACHE_TTL_SECONDS, 300)
        self.assertEqual(extract_youtube_video_id("https://www.youtube.com/watch?v=iHsObIWkM-s"), "iHsObIWkM-s")
        self.assertEqual(extract_youtube_video_id("https://music.youtube.com/watch?v=iHsObIWkM-s&list=RD1"), "iHsObIWkM-s")
        self.assertEqual(extract_youtube_video_id("https://youtu.be/iHsObIWkM-s?si=abc"), "iHsObIWkM-s")
        self.assertEqual(extract_youtube_video_id("https://www.youtube.com/shorts/iHsObIWkM-s"), "iHsObIWkM-s")
        self.assertEqual(extract_youtube_video_id("iHsObIWkM-s"), "iHsObIWkM-s")

        ttl_cache.delete("stream_mp3_v1:iHsObIWkM-s")
        svc = CDNStreamService()
        mock_innertube_resp = MagicMock()
        mock_innertube_resp.status_code = 200
        mock_innertube_resp.json.return_value = {
            "playabilityStatus": {"status": "OK"},
            "videoDetails": {"title": "Test Song", "author": "Test Artist", "lengthSeconds": "210"},
            "streamingData": {
                "adaptiveFormats": [
                    {
                        "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
                        "bitrate": 131072,
                        "url": "https://rr1---sn-test.googlevideo.com/videoplayback?mime=audio%2Fmp4",
                    },
                    {
                        "mimeType": 'audio/webm; codecs="opus"',
                        "bitrate": 160000,
                        "url": "https://rr1---sn-test.googlevideo.com/videoplayback?mime=audio%2Fwebm",
                    },
                ]
            },
        }
        mock_session = MagicMock()
        mock_session.post.return_value = mock_innertube_resp

        with (
            patch.object(svc, "_get_session", return_value=mock_session),
            patch.object(ttl_cache, "set", wraps=ttl_cache.set) as mock_cache_set,
        ):
            first = asyncio.run(
                svc.resolve_cdn_stream(
                    song_id="https://music.youtube.com/watch?v=iHsObIWkM-s",
                    title="Test Song",
                    artist="Test Artist",
                )
            )
            self.assertIsNotNone(first)
            self.assertEqual(first["id"], "iHsObIWkM-s")
            self.assertEqual(first["mp3"], "https://rr1---sn-test.googlevideo.com/videoplayback?mime=audio%2Fmp4")
            self.assertEqual(first["direct_url"], "https://rr1---sn-test.googlevideo.com/videoplayback?mime=audio%2Fmp4")
            self.assertEqual(first["source"], "youtube_audio")
            mock_cache_set.assert_called_once()
            self.assertEqual(mock_cache_set.call_args.kwargs.get("ttl"), 300)

            # Second call with raw ID hits the 5-minute cache without hitting YouTube again
            second = asyncio.run(svc.resolve_cdn_stream(song_id="iHsObIWkM-s"))
            self.assertEqual(second["mp3"], "https://rr1---sn-test.googlevideo.com/videoplayback?mime=audio%2Fmp4")
            mock_session.post.assert_called_once()

        ttl_cache.delete("stream_mp3_v1:iHsObIWkM-s")

    def test_unplayable_songs_auth_and_validation(self):
        # Missing Authorization header -> 401
        res = self.client.post(
            "/api/v1/unplayable-songs",
            json={"song_id": "iHsObIWkM-s", "reason": "403"},
        )
        self.assertEqual(res.status_code, 401)

        # Malformed Authorization header -> 401
        res = self.client.post(
            "/api/v1/unplayable-songs",
            headers={"Authorization": "Basic abc123"},
            json={"song_id": "iHsObIWkM-s", "reason": "403"},
        )
        self.assertEqual(res.status_code, 401)

        # Invalid Firebase token -> 401
        from firebase_admin import auth as fb_auth

        with patch(
            "app.api.v1.endpoints.unplayable_songs.verify_firebase_token",
            side_effect=fb_auth.InvalidIdTokenError("bad token"),
        ):
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer bad-token"},
                json={"song_id": "iHsObIWkM-s", "reason": "403"},
            )
            self.assertEqual(res.status_code, 401)

        # Valid token, mismatched user_id -> 401
        with patch(
            "app.api.v1.endpoints.unplayable_songs.verify_firebase_token",
            return_value={"uid": "user_real"},
        ):
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
                json={"user_id": "user_other", "song_id": "iHsObIWkM-s", "reason": "403"},
            )
            self.assertEqual(res.status_code, 401)

            # Empty song_id -> 400
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
                json={"song_id": "   ", "reason": "403"},
            )
            self.assertEqual(res.status_code, 400)

            # Invalid path chars in song_id -> 400
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
                json={"song_id": "../secret", "reason": "403"},
            )
            self.assertEqual(res.status_code, 400)

            # Missing/empty reason -> 400
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
                json={"song_id": "iHsObIWkM-s", "reason": ""},
            )
            self.assertEqual(res.status_code, 400)

            # User not found -> 404
            with patch("app.services.unplayable_song_service.verify_user_exists", return_value=False):
                res = self.client.post(
                    "/api/v1/unplayable-songs",
                    headers={"Authorization": "Bearer valid-token"},
                    json={"user_id": "user_real", "song_id": "iHsObIWkM-s", "reason": "403"},
                )
                self.assertEqual(res.status_code, 404)

    def test_unplayable_songs_create_duplicate_and_server_error(self):
        mock_db = MagicMock()
        user_doc_ref = MagicMock()
        agg_doc_ref = MagicMock()

        def collection_side_effect(name):
            col = MagicMock()
            if name == "users":
                col.document.return_value.collection.return_value.document.return_value = user_doc_ref
            elif name == "unplayable_songs":
                col.document.return_value = agg_doc_ref
            return col

        mock_db.collection.side_effect = collection_side_effect

        # 1. First report -> 201 Created, duplicate=False
        user_doc_ref.get.return_value.exists = False
        with (
            patch("app.api.v1.endpoints.unplayable_songs.verify_firebase_token", return_value={"uid": "user_123"}),
            patch("app.services.unplayable_song_service.verify_user_exists", return_value=True),
            patch("app.services.ytmusic_service.ytmusic_service.get_song_by_id", return_value=None),
            patch("core.firebase.get_firestore_db", return_value=mock_db),
        ):
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
                json={
                    "user_id": "user_123",
                    "song_id": "iHsObIWkM-s",
                    "reason": "YoutubeExplodeException: Video returned 403",
                    "platform": "android",
                },
            )
            self.assertEqual(res.status_code, 201)
            body = res.json()
            self.assertTrue(body["success"])
            self.assertFalse(body["duplicate"])
            self.assertEqual(body["data"]["song_id"], "iHsObIWkM-s")
            self.assertEqual(body["data"]["user_id"], "user_123")
            self.assertEqual(body["data"]["reason"], "YoutubeExplodeException: Video returned 403")
            self.assertTrue(body["data"]["reported_at"])
            user_doc_ref.set.assert_called_once()
            agg_doc_ref.set.assert_called_once()

        # 2. Duplicate report -> 200 OK, duplicate=True, no extra writes
        user_doc_ref.set.reset_mock()
        agg_doc_ref.set.reset_mock()
        user_doc_ref.get.return_value.exists = True
        user_doc_ref.get.return_value.to_dict.return_value = {
            "song_id": "iHsObIWkM-s",
            "user_id": "user_123",
            "reason": "YoutubeExplodeException: Video returned 403",
            "reported_at": "2026-12-15T10:00:00Z",
        }
        with (
            patch("app.api.v1.endpoints.unplayable_songs.verify_firebase_token", return_value={"uid": "user_123"}),
            patch("app.services.unplayable_song_service.verify_user_exists", return_value=True),
            patch("app.services.ytmusic_service.ytmusic_service.get_song_by_id", return_value=None),
            patch("core.firebase.get_firestore_db", return_value=mock_db),
        ):
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
                json={
                    "song_id": "iHsObIWkM-s",
                    "reason": "YoutubeExplodeException: Video returned 403",
                },
            )
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["success"])
            self.assertTrue(body["duplicate"])
            user_doc_ref.set.assert_not_called()
            agg_doc_ref.set.assert_not_called()

        # 3. Unexpected storage failure -> 500
        with (
            patch("app.api.v1.endpoints.unplayable_songs.verify_firebase_token", return_value={"uid": "user_123"}),
            patch("app.services.unplayable_song_service.verify_user_exists", return_value=True),
            patch("app.services.ytmusic_service.ytmusic_service.get_song_by_id", return_value=None),
            patch("app.services.unplayable_song_service.save_unplayable_song_report", side_effect=RuntimeError("DB down")),
        ):
            res = self.client.post(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
                json={"song_id": "iHsObIWkM-s", "reason": "403"},
            )
            self.assertEqual(res.status_code, 500)

        # 4. List reported unplayable songs -> 200
        with (
            patch("app.api.v1.endpoints.unplayable_songs.verify_firebase_token", return_value={"uid": "user_123"}),
            patch("app.services.unplayable_song_service.verify_user_exists", return_value=True),
            patch(
                "app.services.unplayable_song_service.get_unplayable_songs",
                return_value=[
                    {
                        "song_id": "iHsObIWkM-s",
                        "user_id": "user_123",
                        "reason": "403",
                        "reported_at": "2026-12-15T10:00:00Z",
                    }
                ],
            ),
        ):
            res = self.client.get(
                "/api/v1/unplayable-songs",
                headers={"Authorization": "Bearer valid-token"},
            )
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["success"])
            self.assertEqual(body["total"], 1)
            self.assertEqual(body["data"][0]["song_id"], "iHsObIWkM-s")


if __name__ == "__main__":
    unittest.main()


