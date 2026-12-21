import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import gopro_core as core
import gopro_gui as gui


class _FakeVar:
    def __init__(self, value):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


class _FakeRoot:
    def __init__(self):
        self._seq = 0
        self.scheduled: dict[str, tuple[int, callable]] = {}
        self.cancelled: list[str] = []
        self.destroyed = False

    def after(self, delay_ms, fn):
        self._seq += 1
        token = f"after-{self._seq}"
        self.scheduled[token] = (delay_ms, fn)
        return token

    def after_cancel(self, token):
        self.cancelled.append(token)
        self.scheduled.pop(token, None)

    def destroy(self):
        self.destroyed = True


def _make_bare_app() -> gui.GoProApp:
    """Create a GoProApp instance without requiring an X11 display."""
    app = gui.GoProApp.__new__(gui.GoProApp)
    app.root = _FakeRoot()
    app._ui_queue = queue.Queue()
    app._cancel = threading.Event()
    app._closing = threading.Event()
    app._thumbs_allowed = threading.Event()
    app._thumbs_allowed.set()
    app._grid_generation = 1
    app._detail_generation = 1
    app._save_settings_after_id = None
    app._status_revert_after_id = None
    app._busy = False
    app._keepalive = mock.MagicMock()
    app._preview_procs = []
    app._thumb_pool = mock.MagicMock()
    app.files = []
    app.cards = []
    app._conn_label = "Connected"
    app.output_dir = _FakeVar("")
    app.opt_transcode = _FakeVar(False)
    app.opt_delete = _FakeVar(False)
    app.opt_keep_raw = _FakeVar(False)
    app.opt_skip_existing = _FakeVar(True)
    app.opt_auto_join = _FakeVar(False)
    app.status_text = _FakeVar("Connected")
    app.progress_text = _FakeVar("")
    return app


def _drain_ui_queue(app: gui.GoProApp) -> list[tuple]:
    items = []
    while True:
        try:
            items.append(app._ui_queue.get_nowait())
        except queue.Empty:
            return items


class GuiReliabilityTests(unittest.TestCase):
    def test_stale_thumbnail_job_skips_http_call(self):
        app = _make_bare_app()
        app._grid_generation = 2
        card = mock.MagicMock()
        file_info = {"name": "GX010001.MP4", "path": "100GOPRO/GX010001.MP4"}

        with mock.patch.object(core, "get_thumbnail") as get_thumb:
            # Submitted under generation 1, but grid is now on generation 2.
            app._fetch_thumb(card, file_info, grid_gen=1)

        get_thumb.assert_not_called()
        self.assertEqual(_drain_ui_queue(app), [])

    def test_thumbnail_pauses_while_transfer_active_and_resumes_after(self):
        app = _make_bare_app()
        app._thumbs_allowed.clear()
        card = mock.MagicMock()
        file_info = {"name": "GX010001.MP4", "path": "100GOPRO/GX010001.MP4"}
        fetched = threading.Event()

        def fake_thumb(info):
            fetched.set()
            return b"\xff\xd8thumb"

        with mock.patch.object(core, "get_thumbnail", side_effect=fake_thumb):
            t = threading.Thread(
                target=app._fetch_thumb, args=(card, file_info, 1), daemon=True
            )
            t.start()
            time.sleep(0.15)
            # Must stay paused while transfer holds the slot.
            self.assertFalse(fetched.is_set())

            app._thumbs_allowed.set()
            self.assertTrue(fetched.wait(timeout=1.0))
            t.join(timeout=1.0)

        posted = _drain_ui_queue(app)
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0][0], app._apply_thumb)

    def test_paused_stale_thumbnail_exits_without_waiting_for_transfer(self):
        app = _make_bare_app()
        app._thumbs_allowed.clear()
        result = []

        def worker():
            result.append(app._wait_for_thumb_slot(grid_gen=1))

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        time.sleep(0.05)
        app._grid_generation = 2
        t.join(timeout=1.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [False])

    def test_preview_runs_off_main_thread(self):
        app = _make_bare_app()
        caller_thread = threading.current_thread().ident
        worker_threads = []
        done = threading.Event()

        def fake_reachable():
            worker_threads.append(threading.current_thread().ident)
            return True

        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None

        def fake_launch(url, title):
            done.set()
            return fake_proc

        clip = {
            "name": "GX010001.MP4",
            "kind": "video",
            "url": "http://10.5.5.9:8080/videos/DCIM/100GOPRO/GX010001.MP4",
            "proxy_url": "http://10.5.5.9:8080/videos/DCIM/100GOPRO/GL010001.LRV",
        }
        with (
            mock.patch.object(core, "is_reachable", side_effect=fake_reachable),
            mock.patch.object(core, "launch_preview", side_effect=fake_launch),
        ):
            app.preview(clip)
            self.assertTrue(done.wait(timeout=1.0))

        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], caller_thread)
        # Apply queued _register_preview_proc callback.
        for fn, args in _drain_ui_queue(app):
            fn(*args)
        self.assertEqual(app._preview_procs, [fake_proc])

    def test_settings_save_is_debounced_and_flushed_on_save(self):
        app = _make_bare_app()
        with mock.patch.object(gui.gopro_settings, "save") as save_mock:
            app._schedule_save_settings(delay_ms=400)
            app._schedule_save_settings(delay_ms=400)
            app._schedule_save_settings(delay_ms=400)

            save_mock.assert_not_called()
            self.assertEqual(len(app.root.scheduled), 1)
            self.assertEqual(len(app.root.cancelled), 2)

            # Explicit save_settings flushes immediately and cancels pending timer.
            app.save_settings()
            self.assertEqual(save_mock.call_count, 1)
            self.assertEqual(len(app.root.scheduled), 0)

    def test_transfer_worker_never_deletes_failed_download_and_refreshes_before_unblocking(self):
        app = _make_bare_app()
        app._thumbs_allowed.clear()
        clip_ok = {
            "name": "GX010001.MP4",
            "directory": "100GOPRO",
            "size": 100,
            "kind": "video",
            "url": "http://example/1",
        }
        clip_bad = {
            "name": "GX010002.MP4",
            "directory": "100GOPRO",
            "size": 100,
            "kind": "video",
            "url": "http://example/2",
        }
        sibling = {
            "name": "GL010001.LRV",
            "directory": "100GOPRO",
            "size": 10,
            "kind": "proxy",
            "url": "http://example/1lrv",
        }
        all_files = [clip_ok, clip_bad, sibling]
        deleted = []
        load_called_while_paused = []

        def fake_download(f, dest, progress_cb=None, cancel_event=None, overwrite=False):
            return "downloaded" if f is clip_ok else "error"

        def fake_delete(f):
            deleted.append(f["name"])
            return True

        def fake_load_media():
            load_called_while_paused.append(not app._thumbs_allowed.is_set())
            app._post(app._set_busy, False)

        app._load_media = fake_load_media

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(core, "download_file", side_effect=fake_download),
                mock.patch.object(core, "delete_file", side_effect=fake_delete),
            ):
                app._transfer_worker(
                    [clip_ok, clip_bad],
                    all_files,
                    Path(tmp),
                    {"transcode": False, "delete": True, "keep_raw": False, "skip_existing": True},
                )

        # Only clip_ok and its sibling were deleted; clip_bad was untouched.
        self.assertEqual(deleted, ["GX010001.MP4", "GL010001.LRV"])
        # _load_media ran while thumbnails were still paused.
        self.assertEqual(load_called_while_paused, [True])
        # After draining queued UI callbacks, _thumbs_allowed is re-enabled.
        posted = _drain_ui_queue(app)
        self.assertFalse(app._thumbs_allowed.is_set())
        for fn, args in posted:
            if fn == app._thumbs_allowed.set:
                fn(*args)
        self.assertTrue(app._thumbs_allowed.is_set())

    def test_start_transfer_aborts_when_user_declines_low_disk_warning(self):
        app = _make_bare_app()
        with tempfile.TemporaryDirectory() as tmp:
            app.output_dir = _FakeVar(tmp)
            app.selected_files = lambda: [{"name": "GX010001.MP4", "size": 5_000_000_000, "kind": "video"}]
            with (
                mock.patch.object(core, "get_free_disk_bytes", return_value=1_000_000),
                mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask,
                mock.patch.object(app, "_run_worker") as run_worker,
            ):
                app.start_transfer()

        ask.assert_called_once()
        self.assertIn("Low disk space", ask.call_args[0][0])
        run_worker.assert_not_called()
        self.assertFalse(app._busy)

    def test_on_close_stops_keepalive_without_blocking(self):
        app = _make_bare_app()
        with mock.patch.object(gui.gopro_settings, "save"):
            app.on_close()
        app._keepalive.stop.assert_called_once_with(wait=False)
        app._thumb_pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
        self.assertTrue(app._closing.is_set())
        self.assertTrue(app._cancel.is_set())
        self.assertTrue(app._thumbs_allowed.is_set())
        self.assertTrue(app.root.destroyed)

    def test_format_delete_confirmation_single_and_many(self):
        one = gui.format_delete_confirmation([{"name": "GX010001.MP4", "size": 2 * 1024 * 1024}])
        self.assertIn("GX010001.MP4", one)
        self.assertIn("2.0 MB", one)
        self.assertIn("WITHOUT copying", one)

        many = gui.format_delete_confirmation(
            [{"name": f"GX0100{i:02d}.MP4", "size": 1024} for i in range(10)],
            max_listed=3,
        )
        self.assertIn("10 file(s)", many)
        self.assertIn("GX010000.MP4", many)
        self.assertIn("... and 7 more", many)

    def test_delete_from_camera_aborts_when_confirmation_declined(self):
        app = _make_bare_app()
        clip = {"name": "GX010001.MP4", "directory": "100GOPRO", "size": 100, "kind": "video"}
        with (
            mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask,
            mock.patch.object(app, "_run_worker") as run_worker,
        ):
            app.delete_from_camera([clip])

        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs.get("default"), "no")
        self.assertEqual(ask.call_args.kwargs.get("icon"), "warning")
        run_worker.assert_not_called()
        self.assertFalse(app._busy)

    def test_delete_worker_deletes_with_siblings_without_downloading_and_refreshes(self):
        app = _make_bare_app()
        app._thumbs_allowed.clear()
        clip1 = {"name": "GX010001.MP4", "directory": "100GOPRO", "size": 100, "kind": "video"}
        lrv1 = {"name": "GL010001.LRV", "directory": "100GOPRO", "size": 10, "kind": "proxy"}
        clip2 = {"name": "GX010002.MP4", "directory": "100GOPRO", "size": 100, "kind": "video"}
        all_files = [clip1, lrv1, clip2]
        deleted = []
        load_called_while_paused = []

        def fake_delete(f):
            deleted.append(f["name"])
            return f["name"] != "GX010002.MP4"

        def fake_load_media():
            load_called_while_paused.append(not app._thumbs_allowed.is_set())
            app._post(app._set_busy, False)

        app._load_media = fake_load_media

        with (
            mock.patch.object(core, "download_file") as dl_mock,
            mock.patch.object(core, "delete_file", side_effect=fake_delete),
        ):
            app._delete_worker([clip1, clip2], all_files)

        dl_mock.assert_not_called()
        self.assertEqual(deleted, ["GX010001.MP4", "GL010001.LRV", "GX010002.MP4"])
        self.assertEqual(load_called_while_paused, [True])

        posted = _drain_ui_queue(app)
        self.assertFalse(app._thumbs_allowed.is_set())
        for fn, args in posted:
            if fn == app._thumbs_allowed.set:
                fn(*args)
        self.assertTrue(app._thumbs_allowed.is_set())

    def test_delete_worker_honors_cancel_and_skips_refresh_when_nothing_deleted(self):
        app = _make_bare_app()
        app._thumbs_allowed.clear()
        app._cancel.set()
        clip = {"name": "GX010001.MP4", "directory": "100GOPRO", "size": 100, "kind": "video"}
        app._load_media = mock.MagicMock()

        with mock.patch.object(core, "delete_file") as del_mock:
            app._delete_worker([clip], [clip])

        del_mock.assert_not_called()
        app._load_media.assert_not_called()
        self.assertTrue(app._thumbs_allowed.is_set())

    def test_delete_current_delegates_current_file(self):
        app = _make_bare_app()
        clip = {"name": "GX010009.MP4", "directory": "100GOPRO", "size": 500, "kind": "video"}
        app.current = clip
        with mock.patch.object(app, "delete_from_camera") as delete_fn:
            app.delete_current()
        delete_fn.assert_called_once_with([clip])


if __name__ == "__main__":
    unittest.main()

