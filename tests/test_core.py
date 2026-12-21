import asyncio
import http.server
import io
import json
import logging
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import gopro_core as core


class _MockGoProHandler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
    recorded_paths: list[str] = []
    truncate_after: dict[str, int] = {}
    chunk_delay: float = 0.0

    def log_message(self, format, *args):
        return  # keep test output quiet

    def do_GET(self):
        self.recorded_paths.append(self.path)
        if self.path not in self.routes:
            self.send_response(404)
            self.end_headers()
            return
        status, headers, body = self.routes[self.path]
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()

        limit = self.truncate_after.get(self.path)
        to_send = body[:limit] if limit is not None else body
        if self.chunk_delay > 0:
            step = max(1, len(to_send) // 5)
            for i in range(0, len(to_send), step):
                try:
                    self.wfile.write(to_send[i : i + step])
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(self.chunk_delay)
        else:
            try:
                self.wfile.write(to_send)
            except OSError:
                return


class DownloadTests(unittest.TestCase):
    def setUp(self):
        _MockGoProHandler.routes = {}
        _MockGoProHandler.recorded_paths = []
        _MockGoProHandler.truncate_after = {}
        _MockGoProHandler.chunk_delay = 0.0
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockGoProHandler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def test_download_success_is_atomic_and_cleans_part(self):
        payload = b"0123456789" * 1024
        _MockGoProHandler.routes["/videos/DCIM/100GOPRO/GX010001.MP4"] = (
            200,
            {"Content-Length": str(len(payload))},
            payload,
        )
        file_info = {
            "name": "GX010001.MP4",
            "size": len(payload),
            "url": f"{self.base}/videos/DCIM/100GOPRO/GX010001.MP4",
        }
        dest = self.root / "raw" / "GX010001.MP4"
        seen_progress = []

        result = core.download_file(
            file_info, dest, progress_cb=lambda d, t: seen_progress.append((d, t))
        )

        self.assertEqual(result, "downloaded")
        self.assertEqual(dest.read_bytes(), payload)
        self.assertFalse((dest.parent / (dest.name + ".part")).exists())
        self.assertEqual(seen_progress[-1], (len(payload), len(payload)))

    def test_truncated_download_returns_error_and_leaves_no_partial_file(self):
        payload = b"A" * 20000
        _MockGoProHandler.routes["/videos/DCIM/100GOPRO/GX010002.MP4"] = (
            200,
            {"Content-Length": str(len(payload))},
            payload,
        )
        _MockGoProHandler.truncate_after["/videos/DCIM/100GOPRO/GX010002.MP4"] = 5000
        file_info = {
            "name": "GX010002.MP4",
            "size": len(payload),
            "url": f"{self.base}/videos/DCIM/100GOPRO/GX010002.MP4",
        }
        dest = self.root / "raw" / "GX010002.MP4"

        result = core.download_file(file_info, dest)

        self.assertEqual(result, "error")
        self.assertFalse(dest.exists())
        self.assertFalse((dest.parent / (dest.name + ".part")).exists())

    def test_size_mismatch_against_expected_size_fails_even_without_content_length(self):
        short_body = b"B" * 100
        _MockGoProHandler.routes["/videos/DCIM/100GOPRO/GX010003.MP4"] = (
            200,
            {},
            short_body,
        )
        file_info = {
            "name": "GX010003.MP4",
            "size": 500,
            "url": f"{self.base}/videos/DCIM/100GOPRO/GX010003.MP4",
        }
        dest = self.root / "raw" / "GX010003.MP4"

        result = core.download_file(file_info, dest)

        self.assertEqual(result, "error")
        self.assertFalse(dest.exists())
        self.assertFalse((dest.parent / (dest.name + ".part")).exists())

    def test_overwrite_preserves_existing_file_on_failure_and_replaces_on_success(self):
        old_data = b"OLD_DATA!!"
        new_data = b"NEW_DATA!!"
        dest = self.root / "raw" / "GX010004.MP4"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(old_data)

        file_info = {
            "name": "GX010004.MP4",
            "size": len(new_data),
            "url": f"{self.base}/videos/DCIM/100GOPRO/GX010004.MP4",
        }

        # With overwrite=False, matching size is skipped without touching disk.
        self.assertEqual(core.download_file(file_info, dest, overwrite=False), "skipped")
        self.assertEqual(dest.read_bytes(), old_data)

        # Failed re-download with overwrite=True keeps the original file intact.
        _MockGoProHandler.routes["/videos/DCIM/100GOPRO/GX010004.MP4"] = (
            200,
            {"Content-Length": str(len(new_data))},
            new_data,
        )
        _MockGoProHandler.truncate_after["/videos/DCIM/100GOPRO/GX010004.MP4"] = 3
        self.assertEqual(core.download_file(file_info, dest, overwrite=True), "error")
        self.assertEqual(dest.read_bytes(), old_data)
        self.assertFalse((dest.parent / (dest.name + ".part")).exists())

        # Successful re-download with overwrite=True atomically replaces it.
        _MockGoProHandler.truncate_after.clear()
        self.assertEqual(core.download_file(file_info, dest, overwrite=True), "downloaded")
        self.assertEqual(dest.read_bytes(), new_data)

    def test_download_cancellation_cleans_part_and_raises(self):
        payload = b"X" * 50000
        _MockGoProHandler.routes["/videos/DCIM/100GOPRO/GX010005.MP4"] = (
            200,
            {"Content-Length": str(len(payload))},
            payload,
        )
        _MockGoProHandler.chunk_delay = 0.05
        cancel = threading.Event()
        dest = self.root / "raw" / "GX010005.MP4"
        file_info = {
            "name": "GX010005.MP4",
            "size": len(payload),
            "url": f"{self.base}/videos/DCIM/100GOPRO/GX010005.MP4",
        }

        def cancel_soon():
            time.sleep(0.06)
            cancel.set()

        threading.Thread(target=cancel_soon, daemon=True).start()
        with self.assertRaises(core.Cancelled):
            core.download_file(file_info, dest, cancel_event=cancel)

        self.assertFalse(dest.exists())
        self.assertFalse((dest.parent / (dest.name + ".part")).exists())

    def test_delete_file_preserves_literal_slash(self):
        _MockGoProHandler.routes["/gopro/media/delete/file?path=100GOPRO/GX010001.MP4"] = (
            200,
            {},
            b"{}",
        )
        with mock.patch.object(core, "MEDIA_DELETE_URL", f"{self.base}/gopro/media/delete/file"):
            ok = core.delete_file({"directory": "100GOPRO", "name": "GX010001.MP4"})
        self.assertTrue(ok)
        self.assertIn(
            "/gopro/media/delete/file?path=100GOPRO/GX010001.MP4",
            _MockGoProHandler.recorded_paths,
        )

    def test_media_list_and_siblings_and_thumbnail_fallback(self):
        media_json = json.dumps({
            "media": [{
                "d": "100GOPRO",
                "fs": [
                    {"n": "GX010042.MP4", "s": "1000", "dur": "30"},
                    {"n": "GL010042.LRV", "s": "100"},
                    {"n": "GX010042.THM", "s": "50"},
                    {"n": "GOPR0043.JPG", "s": "200"},
                ],
            }]
        }).encode()
        jpeg_bytes = b"\xff\xd8\xff\xe0FAKEJPEG"
        _MockGoProHandler.routes["/gopro/media/list"] = (200, {}, media_json)
        _MockGoProHandler.routes["/videos/DCIM/100GOPRO/GX010042.THM"] = (200, {}, jpeg_bytes)

        with (
            mock.patch.object(core, "MEDIA_LIST_URL", f"{self.base}/gopro/media/list"),
            mock.patch.object(core, "MEDIA_BASE_URL", f"{self.base}/videos/DCIM"),
            mock.patch.object(core, "MEDIA_THUMBNAIL_URL", f"{self.base}/gopro/media/thumbnail"),
            mock.patch.object(core, "MEDIA_SCREENNAIL_URL", f"{self.base}/gopro/media/screennail"),
        ):
            core.reset_thumbnail_strategy()
            files = core.get_media_list(include_proxies=True)
            videos = [f for f in files if f["kind"] == "video"]
            self.assertEqual(len(videos), 1)
            clip = videos[0]
            self.assertEqual(clip["proxy_url"], f"{self.base}/videos/DCIM/100GOPRO/GL010042.LRV")
            self.assertEqual(clip["thumb_url"], f"{self.base}/videos/DCIM/100GOPRO/GX010042.THM")

            sibs = core.sibling_files(clip, files)
            self.assertEqual({s["name"] for s in sibs}, {"GL010042.LRV", "GX010042.THM"})

            # Thumbnail endpoints 404 -> falls back cleanly to .THM sidecar.
            with mock.patch("gopro_core.time.sleep"):
                thumb = core.get_thumbnail(clip)
            self.assertEqual(thumb, jpeg_bytes)

    def test_delete_file_with_siblings_skips_sidecars_on_primary_failure_and_scopes_dir(self):
        clip = {"directory": "100GOPRO", "name": "GX010010.MP4", "kind": "video"}
        lrv = {"directory": "100GOPRO", "name": "GL010010.LRV", "kind": "proxy"}
        thm = {"directory": "100GOPRO", "name": "GX010010.THM", "kind": "thumb"}
        other_dir_lrv = {"directory": "101GOPRO", "name": "GL010010.LRV", "kind": "proxy"}
        all_files = [clip, lrv, thm, other_dir_lrv]

        # Primary failure -> siblings must not be deleted.
        calls = []
        with mock.patch.object(core, "delete_file", side_effect=lambda f: calls.append(f["name"]) or False):
            primary_ok, full_ok = core.delete_file_with_siblings(clip, all_files)
        self.assertEqual((primary_ok, full_ok), (False, False))
        self.assertEqual(calls, ["GX010010.MP4"])

        # Primary succeeds, one sibling fails -> still attempts remaining sibling in same dir only.
        calls.clear()

        def partial_delete(f):
            calls.append((f["directory"], f["name"]))
            return f["name"] != "GL010010.LRV"

        with mock.patch.object(core, "delete_file", side_effect=partial_delete):
            primary_ok, full_ok = core.delete_file_with_siblings(clip, all_files)
        self.assertEqual((primary_ok, full_ok), (True, False))
        self.assertEqual(
            calls,
            [
                ("100GOPRO", "GX010010.MP4"),
                ("100GOPRO", "GL010010.LRV"),
                ("100GOPRO", "GX010010.THM"),
            ],
        )


class TranscodeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.src = self.root / "raw" / "GX010001.MP4"
        self.src.parent.mkdir(parents=True, exist_ok=True)
        self.src.write_bytes(b"fake-video")
        self.dest = self.root / "transcoded" / "GX010001.MP4"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_transcode_writes_via_temp_file_and_renames(self):
        created_tmp = []

        class FakeProc:
            def __init__(self, cmd, **kwargs):
                out_path = Path(cmd[-1])
                created_tmp.append(out_path)
                out_path.write_bytes(b"encoded-1080p-bytes")
                self.stdout = io.StringIO("out_time_ms=1000000\nout_time_ms=2000000\n")
                self.stderr = io.StringIO("")
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode

        progress = []
        with (
            mock.patch.object(core, "get_video_height", return_value=2160),
            mock.patch.object(core, "get_video_duration", return_value=4.0),
            mock.patch.object(core.subprocess, "Popen", side_effect=FakeProc),
        ):
            res = core.transcode_to_1080p(
                self.src, self.dest, progress_cb=lambda s, d: progress.append((s, d))
            )

        self.assertEqual(res, "transcoded")
        self.assertNotEqual(created_tmp[0], self.dest)
        self.assertEqual(created_tmp[0].suffix, ".MP4")
        self.assertFalse(created_tmp[0].exists())
        self.assertEqual(self.dest.read_bytes(), b"encoded-1080p-bytes")
        self.assertEqual(progress, [(1.0, 4.0), (2.0, 4.0)])

    def test_transcode_failure_logs_stderr_and_cleans_temp_file(self):
        created_tmp = []

        class FailingProc:
            def __init__(self, cmd, **kwargs):
                out_path = Path(cmd[-1])
                created_tmp.append(out_path)
                out_path.write_bytes(b"partial")
                self.stdout = io.StringIO("")
                self.stderr = io.StringIO("some warning\nNo space left on device\n")
                self.returncode = 1

            def wait(self, timeout=None):
                return self.returncode

        with (
            mock.patch.object(core, "get_video_height", return_value=2160),
            mock.patch.object(core, "get_video_duration", return_value=10.0),
            mock.patch.object(core.subprocess, "Popen", side_effect=FailingProc),
            self.assertLogs("gopro", level=logging.ERROR) as logs,
        ):
            res = core.transcode_to_1080p(self.src, self.dest)

        self.assertEqual(res, "error")
        self.assertFalse(self.dest.exists())
        self.assertFalse(created_tmp[0].exists())
        self.assertTrue(any("No space left on device" in m for m in logs.output))

    def test_transcode_cancel_terminates_kills_on_timeout_and_cleans_temp(self):
        created_tmp = []
        killed = []

        class StubbornProc:
            def __init__(self, cmd, **kwargs):
                out_path = Path(cmd[-1])
                created_tmp.append(out_path)
                out_path.write_bytes(b"partial")
                self.stdout = io.StringIO("out_time_ms=500000\nout_time_ms=1000000\n")
                self.stderr = io.StringIO("")
                self.returncode = -9
                self._waits = 0

            def terminate(self):
                pass

            def kill(self):
                killed.append(True)

            def wait(self, timeout=None):
                self._waits += 1
                if self._waits == 1:
                    raise subprocess.TimeoutExpired("ffmpeg", timeout or 5)
                return self.returncode

        cancel = threading.Event()

        def on_progress(s, d):
            cancel.set()

        with (
            mock.patch.object(core, "get_video_height", return_value=2160),
            mock.patch.object(core, "get_video_duration", return_value=10.0),
            mock.patch.object(core.subprocess, "Popen", side_effect=StubbornProc),
        ):
            with self.assertRaises(core.Cancelled):
                core.transcode_to_1080p(
                    self.src, self.dest, progress_cb=on_progress, cancel_event=cancel
                )

        self.assertEqual(killed, [True])
        self.assertFalse(self.dest.exists())
        self.assertFalse(created_tmp[0].exists())


class BleAndLifecycleTests(unittest.TestCase):
    def test_ble_scan_cancels_promptly(self):
        fake_bleak = types.ModuleType("bleak")

        class FakeScanner:
            @staticmethod
            async def discover(timeout=8):
                await asyncio.sleep(timeout)
                return []

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

        fake_bleak.BleakScanner = FakeScanner
        fake_bleak.BleakClient = FakeClient

        cancel = threading.Event()

        def trigger_cancel():
            time.sleep(0.1)
            cancel.set()

        threading.Thread(target=trigger_cancel, daemon=True).start()
        start = time.monotonic()
        with mock.patch.dict(sys.modules, {"bleak": fake_bleak}):
            with self.assertRaises(core.Cancelled):
                asyncio.run(core.ble_enable_wifi(cancel_event=cancel))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.5)

    def test_keepalive_stop_nonblocking_and_fresh_event_on_restart(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_get(*args, **kwargs):
            entered.set()
            release.wait(timeout=3)
            raise RuntimeError("offline")

        ka = core.KeepAlive()
        with mock.patch.object(core.requests, "get", side_effect=slow_get):
            ka.start()
            self.assertTrue(entered.wait(timeout=1.0))
            t0 = time.monotonic()
            ka.stop(wait=False)
            self.assertLess(time.monotonic() - t0, 0.3)
            old_stop = ka._stop
            self.assertTrue(old_stop.is_set())

            # Starting again must allocate a brand-new stop event so the old
            # thread cannot be un-stopped.
            ka.start()
            self.assertIsNot(ka._stop, old_stop)
            self.assertTrue(old_stop.is_set())
            ka.stop(wait=False)
            release.set()

    def test_estimate_required_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            raw_dir.mkdir()
            (raw_dir / "already.MP4").write_bytes(b"x" * 1000)

            files = [
                {"name": "already.MP4", "size": 1000, "kind": "video"},
                {"name": "clip1.MP4", "size": 2000, "kind": "video"},
                {"name": "clip2.MP4", "size": 5000, "kind": "video"},
                {"name": "photo.JPG", "size": 300, "kind": "photo"},
            ]

            # Download only, skipping existing: 2000 + 5000 + 300 = 7300
            self.assertEqual(
                core.estimate_required_bytes(
                    files, raw_dir, skip_existing=True, transcode=False, keep_raw=False
                ),
                7300,
            )
            # Transcode without keeping raw: 7300 + max_video (5000) = 12300
            self.assertEqual(
                core.estimate_required_bytes(
                    files, raw_dir, skip_existing=True, transcode=True, keep_raw=False
                ),
                12300,
            )
            # Transcode keeping raw: 7300 + all downloaded videos (7000) = 14300
            self.assertEqual(
                core.estimate_required_bytes(
                    files, raw_dir, skip_existing=True, transcode=True, keep_raw=True
                ),
                14300,
            )
            # Re-download all (skip_existing=False), no transcode: 8300
            self.assertEqual(
                core.estimate_required_bytes(
                    files, raw_dir, skip_existing=False, transcode=False, keep_raw=False
                ),
                8300,
            )


if __name__ == "__main__":
    unittest.main()
