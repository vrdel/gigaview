"""Cache replacement races and images returning to the viewport."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image as PILImage

from gigaview.database import Database
from gigaview.database_thread import DatabaseThread, RequestCachedFiles, RequestFile
from gigaview.image import Image
from gigaview.jobs import JobHandle
from gigaview.models import FileEntry, TileRecord, ViewerOptions
from gigaview.providers import DatabaseTileProvider
from gigaview.tiling import probe_file_entry
from gigaview.viewer import Viewer
from gigaview.workspace import Workspace


class CacheRefreshTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock(initial_cache_version=1)
        self.db.poll_deliveries.return_value = 0
        self.entries = [FileEntry(i, f"/tmp/{i}.jpg", 100, 10, 64, 64, "jpeg") for i in (1, 2)]
        self.images = [Image(entry.url) for entry in self.entries]
        for image, entry in zip(self.images, self.entries):
            image.set_provider(DatabaseTileProvider(self.db, entry))
            image.visible = True
        self.viewer = Viewer(ViewerOptions(database=Path("/tmp/unused-cache-test")), Workspace(self.images), self.db)

    def poll(self, version):
        self.viewer.update(Viewer.CACHE_REFRESH_INTERVAL)
        self.db.request_cache_version.call_args.args[0](version)

    def snapshot(self, signatures, version):
        self.db.request_cached_files.call_args.args[1](
            {entry.url: entry for entry in self.entries},
            {image.url: signature for image, signature in zip(self.images, signatures)},
            version,
        )

    def test_viewer_reads_prepared_tiles_and_does_not_generate_missing_levels(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            self.addCleanup(database.close)
            jobs = Mock()
            jobs.submit.side_effect = lambda task: task()
            thread = DatabaseThread(database, jobs)
            source = FileEntry(None, "/tmp/viewer-cache-miss.jpg", 100, 10, 512, 512, "jpeg")
            metadata = Mock()
            preload = Mock()
            with patch("gigaview.database_thread.probe_file_entry", return_value=source):
                thread._handle_request_file(RequestFile(source.url, metadata, preload))
            thread.poll_deliveries()
            entry = metadata.call_args.args[0]
            preload.assert_not_called()
            self.assertEqual(database.count_tiles_for_file(entry.file_id), 0)

            parent = TileRecord(entry.file_id, 1, 0, 0, 256, 256, b"prepared")
            database.store_tiles(entry.file_id, [parent])
            jobs.submit.reset_mock()
            image = Image(entry.url)
            image.set_provider(DatabaseTileProvider(thread, entry))
            cache = image.cache
            cache.request_tile(0, 0, 0)
            cache.request_parent_tiles(0, 0, 0)
            for _ in range(2):
                thread._handle_request_tile(thread.requests.get_nowait())
            thread.poll_deliveries()
            cache.process_queue()

            self.assertIsNone(cache.request_tile(0, 0, 0))
            self.assertEqual(cache.find_parent_tile(0, 0, 0), (parent, 2))
            self.assertEqual(cache.handles, {})
            self.assertTrue(thread.requests.empty())
            self.assertEqual(database.count_tiles_for_file(entry.file_id), 1)
            jobs.submit.assert_not_called()

    def test_viewer_can_generate_a_missing_level_once_when_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.png"
            PILImage.new("RGB", (512, 512), "red").save(path)
            database = Database(Path(directory) / "db")
            self.addCleanup(database.close)
            entry = database.store_file_entry(probe_file_entry(path))
            jobs = Mock()
            thread = DatabaseThread(database, jobs, generate_missing_tiles=True)
            first, second = Mock(), Mock()
            thread.request_tile(entry, 0, 0, 0, first)
            thread.request_tile(entry, 0, 1, 0, second)
            for _ in range(2):
                thread._handle_request_tile(thread.requests.get_nowait())
            jobs.submit.assert_called_once()
            self.assertEqual(database.count_tiles_for_file(entry.file_id), 0)
            jobs.submit.call_args.args[0]()
            thread._handle_generated_level(thread.requests.get_nowait())
            self.assertEqual(thread.poll_deliveries(), 2)
            first.assert_called_once_with(database.get_tile(entry.file_id, 0, 0, 0))
            second.assert_called_once_with(database.get_tile(entry.file_id, 0, 1, 0))
            self.assertEqual(database.count_tiles_for_file(entry.file_id), 4)

    def test_hidden_image_is_checked_after_other_images_consumed_change(self):
        self.poll(1)
        self.snapshot([b"old", b"old"], 1)
        original = self.images[1].cache
        self.images[1].visible = False
        self.poll(2)
        self.poll(2)
        self.snapshot([b"old", b"new"], 2)
        self.assertIs(self.images[1].cache, original)
        self.images[1].visible = True
        self.poll(2)
        self.snapshot([b"old", b"new"], 2)
        self.assertIsNot(self.images[1].cache, original)

    def test_change_before_first_snapshot_reloads_without_baseline(self):
        original = self.images[0].cache
        self.poll(2)
        self.poll(2)
        self.snapshot([b"new", b"old"], 2)
        self.assertIsNot(self.images[0].cache, original)

    def test_unstable_snapshot_is_retried_after_debounce(self):
        original = self.images[0].cache
        self.poll(1)
        self.snapshot([b"partial", b"old"], None)
        self.assertIs(self.images[0].cache, original)
        self.poll(2)
        self.poll(2)
        self.snapshot([b"complete", b"old"], 2)
        self.assertIsNot(self.images[0].cache, original)

    def test_late_snapshot_does_not_replace_refreshed_provider(self):
        self.poll(1)
        self.images[0].set_provider(DatabaseTileProvider(self.db, self.entries[0]))
        provider = self.images[0].provider
        self.snapshot([b"old", b"old"], 1)
        self.assertIs(self.images[0].provider, provider)
        self.poll(1)
        self.assertEqual(self.db.request_cached_files.call_count, 2)

    def test_replacement_aborts_old_requests_and_flushes_before_release(self):
        self.poll(1)
        self.snapshot([b"old", b"old"], 1)
        cache = self.images[0].cache
        handle = JobHandle()
        cache.handles[(0, 0, 0)] = handle
        # A queued delivery belongs to the old cache even if it arrives late.
        events = []
        self.viewer.renderer = Mock()
        self.viewer.renderer.flush.side_effect = lambda: events.append("flush")
        self.poll(2)
        self.poll(2)
        cache.receive_tile(TileRecord(1, 0, 0, 0, 64, 64, b"old"))
        with patch("gigaview.viewer.TextureCache.remove_image", side_effect=lambda image: events.append("release")):
            self.snapshot([b"new", b"old"], 2)
        self.assertTrue(handle.is_aborted())
        self.assertEqual(events, ["flush", "release"])
        self.assertFalse(self.images[0].cache.tiles)

    def test_worker_snapshot_delivers_on_poll_and_marks_racing_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            self.addCleanup(database.close)
            entry = database.store_file_entry(self.entries[0])
            thread = DatabaseThread(database, Mock())
            callback = Mock()
            request = RequestCachedFiles((entry.url,), callback)
            with patch.object(database, "data_version", side_effect=[1, 2]):
                thread._handle_request_cached_files(request)
            callback.assert_not_called()
            self.assertEqual(thread.poll_deliveries(), 0)
            entries, signatures, version = callback.call_args.args
            self.assertEqual(entries[entry.url], entry)
            self.assertEqual(signatures[entry.url], database.tile_signature(entry.file_id))
            self.assertIsNone(version)

    def test_manual_refresh_evicts_gpu_tiles_and_aborts_pending_requests(self):
        image = self.images[0]
        image.selected = True
        handle = JobHandle()
        image.cache.handles[(0, 0, 0)] = handle
        key = (image.url, 0, 0, 0)
        self.viewer.texture_cache.arrays = None
        self.viewer.texture_cache.textures[key] = 41
        self.viewer.needs_redraw = False
        with patch("gigaview.viewer.glDeleteTextures") as delete:
            self.viewer.refresh_selection()
        delete.assert_called_once_with([41])
        self.assertTrue(handle.is_aborted())
        self.assertNotIn(key, self.viewer.texture_cache.textures)
        self.assertIsNone(image.provider)
        self.assertTrue(self.viewer.needs_redraw)

    def test_full_layout_reflects_updates_received_during_search(self):
        for sort in ("mtime", "mtime-reverse"):
            for query in (r"1\.jpg$", r"2\.jpg$", "no-matches"):
                with self.subTest(sort=sort, query=query), tempfile.TemporaryDirectory() as directory:
                    self.entries = []
                    self.images = []
                    for index in (1, 2):
                        path = Path(directory) / f"{index}.jpg"
                        path.write_bytes(b"cached image source")
                        mtime = index * 1_000_000_000
                        os.utime(path, ns=(mtime, mtime))
                        entry = FileEntry(index, str(path), mtime, path.stat().st_size, 64, 64, "jpeg")
                        image = Image(entry.url)
                        image.set_provider(DatabaseTileProvider(self.db, entry))
                        image.visible = True
                        self.entries.append(entry)
                        self.images.append(image)
                    workspace = Workspace(list(self.images))
                    options = ViewerOptions(
                        database=Path(directory), sort=sort, resort_on_change=True,
                        spacing=3, images_per_row=2,
                    )
                    self.viewer = Viewer(options, workspace, self.db)
                    workspace.sort_by_mtime(reverse=sort == "mtime-reverse")
                    workspace.layout_row(spacing=120.0, max_per_row=2)
                    workspace.update(1.0)
                    changed = self.images[0]
                    changed.selected = True
                    old_x = changed.placement.x
                    self.poll(1)
                    self.snapshot([b"old", b"old"], 1)
                    self.viewer.set_search_query(query)
                    workspace.update(1.0)

                    # A preparation process updates both the source timestamp
                    # and its cached metadata, even if this image is filtered out.
                    mtime = 3_000_000_000
                    os.utime(changed.url, ns=(mtime, mtime))
                    self.entries[0] = replace(self.entries[0], mtime_ns=mtime)
                    self.poll(2)
                    self.poll(2)
                    self.snapshot([b"new", b"old"], 2)
                    self.assertEqual(changed.provider.entry.mtime_ns, mtime)

                    # Switching filters must not replace the pending full layout.
                    self.viewer.set_search_query("another-no-match")
                    self.viewer.close_search(clear=True)
                    expected = self.images if sort == "mtime-reverse" else list(reversed(self.images))
                    self.assertEqual(workspace.images, expected)
                    self.assertNotEqual(changed.placement.x, old_x)
                    self.assertLess(expected[0].placement.x, expected[1].placement.x)
                    self.assertEqual(expected[1].rect()[0] - expected[0].rect()[2], 120.0)
                    self.assertEqual(workspace.selected_images(), [changed])
                    self.assertEqual(workspace.animation_progress, 1.0)

                    # A later search without an update restores the new layout.
                    positions = [(image.placement.x, image.placement.y) for image in self.images]
                    self.viewer.set_search_query(r"2\.jpg$")
                    self.viewer.close_search(clear=True)
                    self.assertEqual([(image.placement.x, image.placement.y) for image in self.images], positions)

    def test_search_without_resort_restores_saved_positions(self):
        self.viewer.options.resort_on_change = True
        self.viewer.current_sort = "mtime-reverse"
        for index, image in enumerate(self.images):
            image.set_absolute(123.0 + index * 300.0, 456.0, 0.75)
        positions = [(image.placement.x, image.placement.y, image.placement.scale) for image in self.images]
        self.viewer.set_search_query(r"1\.jpg$")
        self.viewer.workspace.update(1.0)
        self.viewer.close_search(clear=True)
        self.assertEqual(
            [(image.placement.x, image.placement.y, image.placement.scale) for image in self.images], positions,
        )
