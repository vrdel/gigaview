from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image as PILImage

from galapix_py.app import GalapixApp
from galapix_py.database import Database
from galapix_py.database_thread import DatabaseThread, RequestCachedFiles
from galapix_py.image import Image
from galapix_py.models import FileEntry, TileRecord, ViewerOptions
from galapix_py.providers import DatabaseTileProvider
from galapix_py.viewer import Viewer
from galapix_py.workspace import Workspace


class CacheDiscoveryTests(unittest.TestCase):
    def viewer(self, images=(), **kwargs):
        database = Mock(initial_cache_version=1)
        database.poll_deliveries.return_value = 0
        viewer = Viewer(
            ViewerOptions(database=Path("/tmp/unused-discovery-test")), Workspace(list(images)), database,
            discover_cache_images=True, **kwargs,
        )
        return viewer

    def poll(self, viewer, version):
        viewer.update(0.5)
        viewer.db_thread.request_cache_version.call_args.args[0](version)

    def snapshot(self, viewer, entries, version):
        callback = viewer.db_thread.request_cached_files.call_args.args[1]
        callback({entry.url: entry for entry in entries}, {entry.url: b"signature" for entry in entries}, version)

    def entry(self, name):
        return FileEntry(1, f"/tmp/{name}.jpg", 100, 10, 64, 64, "jpeg")

    def test_worker_discovers_only_prepared_matching_unknown_images(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            self.addCleanup(database.close)
            entries = [database.store_file_entry(self.entry(name)) for name in ("old", "new", "excluded", "new-pending")]
            for entry in entries[:3]:
                database.store_tiles(entry.file_id, [TileRecord(entry.file_id, 0, 0, 0, 64, 64, b"jpeg")])
            worker = DatabaseThread(database, Mock())
            callback = Mock()
            request = RequestCachedFiles(
                (entries[0].url,), callback, known_urls=frozenset([entries[0].url]),
                patterns=(re.compile("NEW", re.IGNORECASE),),
            )
            with patch.object(database, "tile_signature", wraps=database.tile_signature) as signature:
                worker._handle_request_cached_files(request)
                self.assertEqual({call.args[0] for call in signature.call_args_list}, {entry.file_id for entry in entries[:2]})
            worker.poll_deliveries()
            self.assertEqual(set(callback.call_args.args[0]), {entry.url for entry in entries[:2]})

    def test_empty_workspace_picks_up_first_prepared_image_and_fits_it(self):
        viewer = self.viewer()
        self.poll(viewer, 1)
        self.snapshot(viewer, [], 1)
        self.poll(viewer, 2)
        self.poll(viewer, 2)
        self.snapshot(viewer, [self.entry("new")], 2)
        self.assertEqual([image.url for image in viewer.workspace.images], ["/tmp/new.jpg"])
        image = viewer.workspace.images[0]
        self.assertIsInstance(image.provider, DatabaseTileProvider)
        self.assertEqual(viewer.world_to_screen(image.placement.x, image.placement.y), (viewer.viewport_width / 2, viewer.viewport_height / 2))
        self.assertTrue(viewer.needs_redraw)

    def test_discovery_waits_for_thumbnail_without_reading_tile_payloads(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            self.addCleanup(database.close)
            entry = database.store_file_entry(FileEntry(None, "/tmp/large.jpg", 1, 1, 512, 512, "jpeg"))
            database.store_tiles(entry.file_id, [TileRecord(entry.file_id, 0, 0, 0, 256, 256, b"first full-size tile")])
            worker = DatabaseThread(database, Mock())
            callback = Mock()
            request = RequestCachedFiles((), callback, known_urls=frozenset())
            with patch.object(database, "get_tile", side_effect=AssertionError("thumbnail payload read")):
                worker._handle_request_cached_files(request)
                worker.poll_deliveries()
                self.assertEqual(callback.call_args.args[0], {})
                database.store_tiles(entry.file_id, [TileRecord(entry.file_id, 1, 0, 0, 256, 256, b"thumbnail")])
                worker._handle_request_cached_files(request)
                worker.poll_deliveries()
                self.assertEqual(set(callback.call_args.args[0]), {entry.url})

    def test_unchanged_cache_does_not_repeat_discovery(self):
        viewer = self.viewer()
        self.poll(viewer, 1)
        self.snapshot(viewer, [], 1)
        for _ in range(20):
            self.poll(viewer, 1)
        self.assertEqual(viewer.db_thread.request_cached_files.call_count, 1)
        self.poll(viewer, 2)
        self.poll(viewer, 2)
        self.assertEqual(viewer.db_thread.request_cached_files.call_count, 2)

    def test_manually_removed_images_are_not_rediscovered(self):
        entry = self.entry("removed")
        image = Image(entry.url)
        viewer = self.viewer([image])
        viewer.workspace.clear()
        self.poll(viewer, 2)
        self.poll(viewer, 2)
        request = viewer.db_thread.request_cached_files.call_args
        self.assertIn(entry.url, request.kwargs["known_urls"])
        self.snapshot(viewer, [entry], 2)
        self.assertEqual(viewer.workspace.images, [])

    def test_existing_unloaded_placeholder_recovers_without_duplicate(self):
        entry = self.entry("pending")
        image = Image(entry.url, file_entry_requested=True, selected=True)
        viewer = self.viewer([image])
        self.poll(viewer, 2)
        self.poll(viewer, 2)
        self.assertEqual(viewer.db_thread.request_cached_files.call_args.args[0], (entry.url,))
        self.snapshot(viewer, [entry], 2)
        self.assertEqual(len(viewer.workspace.images), 1)
        self.assertIs(viewer.workspace.images[0], image)
        self.assertEqual(image.provider.entry, entry)
        self.assertTrue(image.selected)

    def test_new_hidden_image_gets_sorted_full_layout_after_search(self):
        entry = self.entry("z")
        image = Image(entry.url, selected=True, visible=True)
        viewer = self.viewer([image])
        image.set_provider(DatabaseTileProvider(viewer.db_thread, entry))
        viewer.current_sort = "name"
        viewer.workspace.layout_row()
        viewer.workspace.update(1.0)
        self.poll(viewer, 1)
        self.snapshot(viewer, [entry], 1)
        viewer.set_search_query("z")
        self.poll(viewer, 2)
        self.poll(viewer, 2)
        self.snapshot(viewer, [entry, self.entry("a")], 2)
        self.assertEqual(viewer.workspace.filtered_images(), [image])
        viewer.close_search(clear=True)
        self.assertEqual([item.url for item in viewer.workspace.images], ["/tmp/a.jpg", "/tmp/z.jpg"])
        self.assertLess(viewer.workspace.images[0].placement.x, image.placement.x)
        self.assertTrue(image.selected)

    def test_unstable_discovery_snapshot_is_retried(self):
        viewer = self.viewer()
        self.poll(viewer, 1)
        self.snapshot(viewer, [self.entry("new")], None)
        self.assertEqual(viewer.workspace.images, [])
        self.poll(viewer, 1)
        self.assertEqual(viewer.db_thread.request_cached_files.call_count, 2)
        self.snapshot(viewer, [self.entry("new")], 1)
        self.assertEqual(len(viewer.workspace.images), 1)

    def test_cache_discovery_is_disabled_for_exact_and_preview_views(self):
        for exact, preview in ((True, False), (False, True)):
            with self.subTest(exact=exact, preview=preview), tempfile.TemporaryDirectory() as directory:
                captured = []
                options = ViewerOptions(database=Path(directory), exact_images=exact, temp_cache=preview, prepare_interval=0)
                with (
                    patch.object(GalapixApp, "_prepare_database_with_rust", return_value=False),
                    patch("galapix_py.sdl_viewer.SDLViewer.run", lambda backend: captured.append(backend.viewer)),
                ):
                    GalapixApp(options).view([])
                self.assertFalse(captured[0]._discover_cache_images)

    def test_open_viewer_discovers_image_after_external_prepare(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            initial = base / "kept-initial.png"
            new = base / "kept-new.png"
            excluded = base / "other.png"
            for path in (initial, new, excluded):
                PILImage.new("RGB", (64, 64), (30, 80, 120)).save(path)
            options = ViewerOptions(database=base / "db", sort="name", ignore_pattern_case=True)
            app = GalapixApp(options)
            app.prepare([str(initial)])
            def show(backend):
                viewer = backend.viewer
                first = viewer.workspace.images[0]
                first.visible = True
                first.selected = True
                # Metadata can be committed before preparation produces tiles.
                writer = Database(options.database)
                try:
                    writer.store_file_entry(FileEntry(None, str(new), 0, 0, 64, 64, "png"))
                finally:
                    writer.close()
                def settle(predicate):
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        viewer.update(0.1)
                        if predicate():
                            return
                        time.sleep(0.02)
                    self.fail("cache discovery did not settle")
                settle(lambda: viewer._discovery_version == viewer._cache_version and viewer._cache_version != viewer.db_thread.initial_cache_version)
                self.assertEqual(len(viewer.workspace.images), 1)
                app.prepare([str(new), str(excluded)])
                settle(lambda: len(viewer.workspace.images) == 2)
                self.assertEqual([image.url for image in viewer.workspace.images], [str(initial), str(new)])
                self.assertTrue(first.selected)
                discovered = viewer.workspace.images[1]
                self.assertIsInstance(discovered.provider, DatabaseTileProvider)
                observer = Database(options.database)
                try:
                    self.assertGreater(observer.count_tiles_for_file(discovered.provider.entry.file_id), 0)
                finally:
                    observer.close()
            with patch("galapix_py.sdl_viewer.SDLViewer.run", new=show):
                app.view([], patterns=["KEPT"])
