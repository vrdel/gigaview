from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image as PILImage

from galapix_py.app import GalapixApp
from galapix_py.database import Database
from galapix_py.image import Image
from galapix_py.jobs import JobHandle
from galapix_py.models import FileEntry, TileRecord, ViewerOptions
from galapix_py.providers import DatabaseTileProvider
from galapix_py.viewer import Viewer
from galapix_py.workspace import Workspace


class CacheRemovalTests(unittest.TestCase):
    def viewer(self, discover=True):
        worker = Mock(initial_cache_version=1)
        worker.poll_deliveries.return_value = 0
        entries = [FileEntry(i, f"/tmp/{name}.jpg", 100, 10, 64, 64, "jpeg") for i, name in ((1, "a"), (2, "b"))]
        images = [Image(entry.url, visible=True, selected=True) for entry in entries]
        for image, entry in zip(images, entries):
            image.set_provider(DatabaseTileProvider(worker, entry))
        viewer = Viewer(
            ViewerOptions(database=Path("/tmp/unused-removal-test"), sort="name"), Workspace(images), worker,
            discover_cache_images=discover,
        )
        return viewer, entries, images


    def request(self, viewer, version=1):
        viewer.update(0.5)
        viewer.db_thread.request_cache_version.call_args.args[0](version)


    def snapshot(self, viewer, entries, removed=(), version=1):
        viewer.db_thread.request_cached_files.call_args.args[1](
            {entry.url: entry for entry in entries}, {entry.url: b"signature" for entry in entries},
            version, frozenset(removed),
        )


    def test_removal_releases_textures_aborts_requests_and_preserves_filtered_selection(self):
        viewer, entries, images = self.viewer()
        removed = images[1]
        cache = removed.cache
        handle = JobHandle()
        cache.handles[(0, 0, 0)] = handle
        viewer.workspace.layout_row()
        viewer.workspace.update(1.0)
        viewer.set_search_query("a")
        removed.visible = False
        viewer.texture_cache.arrays = None
        viewer.texture_cache.textures[(removed.url, 0, 0, 0)] = 7
        viewer.renderer = Mock()
        events = []
        viewer.renderer.flush.side_effect = lambda: events.append("flush")
        self.request(viewer)
        with patch("galapix_py.viewer.glDeleteTextures", side_effect=lambda textures: events.append("delete")) as delete:
            self.snapshot(viewer, entries[:1], removed=[removed.url])
        self.assertTrue(handle.is_aborted())
        self.assertEqual(events, ["flush", "delete"])
        delete.assert_called_once_with([7])
        self.assertEqual(viewer.workspace.images, images[:1])
        self.assertEqual(viewer.workspace.selected_images(), images[:1])
        self.assertNotIn(removed.url, viewer.search_saved_layout)
        self.assertNotIn(removed.url, viewer._known_cache_urls)
        viewer.close_search(clear=True)
        self.assertEqual(viewer.workspace.images, images[:1])
        self.assertEqual(images[0].placement.x, 0.0)
        cache.receive_tile(TileRecord(2, 0, 0, 0, 64, 64, b"late delivery"))
        viewer.update(0.01)
        self.assertEqual(viewer.workspace.images, images[:1])


    def test_full_cache_cleanup_can_be_followed_by_new_preparation(self):
        viewer, entries, images = self.viewer()
        self.request(viewer)
        self.snapshot(viewer, [], removed=[image.url for image in images])
        self.assertEqual(viewer.workspace.images, [])
        self.assertEqual(viewer._known_cache_urls, set())
        self.assertEqual(viewer.workspace.animation_progress, 1.0)
        self.request(viewer, 2)
        self.request(viewer, 2)
        self.snapshot(viewer, entries[:1], version=2)
        self.assertEqual([image.url for image in viewer.workspace.images], [entries[0].url])


    def test_unstable_removal_snapshot_and_replaced_provider_are_ignored(self):
        viewer, entries, images = self.viewer()
        self.request(viewer)
        self.snapshot(viewer, [], removed=[image.url for image in images], version=None)
        self.assertEqual(viewer.workspace.images, images)
        self.request(viewer)
        images[1].set_provider(DatabaseTileProvider(viewer.db_thread, entries[1]))
        self.snapshot(viewer, entries[:1], removed=[images[1].url])
        self.assertEqual(viewer.workspace.images, images)


    def test_deferred_preparation_does_not_rescan_unchanged_revision(self):
        viewer, entries, images = self.viewer()
        self.request(viewer)
        self.snapshot(viewer, [], removed=[])
        for _ in range(10):
            self.request(viewer)
        self.assertEqual(viewer.db_thread.request_cached_files.call_count, 1)
        self.assertEqual(viewer.workspace.images, images)


    def test_exact_view_does_not_remove_explicit_images(self):
        viewer, entries, images = self.viewer(discover=False)
        self.request(viewer)
        self.snapshot(viewer, [], removed=[image.url for image in images])
        self.assertEqual(viewer.workspace.images, images)


    def test_open_viewer_removes_cleaned_images_and_restores_reprepared_images(self):
        for mode in ("entry", "tiles"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                paths = [base / "a.png", base / "b.png"]
                for path in paths:
                    PILImage.new("RGB", (64, 64), (30, 80, 120)).save(path)
                app = GalapixApp(ViewerOptions(database=base / "db", sort="name"))
                app.prepare([str(path) for path in paths])
                def show(backend):
                    viewer = backend.viewer
                    removed, kept = viewer.workspace.images
                    removed.visible = True
                    kept.selected = True
                    viewer.set_search_query("b\\.png$")
                    removed.visible = False
                    kept.visible = True
                    writer = Database(app.options.database)
                    try:
                        if mode == "entry":
                            writer.delete_file_by_url(str(paths[0]))
                        else:
                            writer.conn.execute("DELETE FROM tiles WHERE file_id = ?", (removed.provider.entry.file_id,))
                            writer.conn.commit()
                    finally:
                        writer.close()
                    def settle(predicate):
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline:
                            viewer.update(0.1)
                            if predicate():
                                return
                            time.sleep(0.02)
                        self.fail("cache removal/re-preparation did not settle")
                    settle(lambda: len(viewer.workspace.images) == 1)
                    self.assertIs(viewer.workspace.images[0], kept)
                    self.assertTrue(kept.selected)
                    viewer.close_search(clear=True)
                    self.assertEqual(viewer.workspace.images, [kept])
                    app.prepare([str(paths[0])])
                    settle(lambda: len(viewer.workspace.images) == 2)
                    self.assertEqual([image.url for image in viewer.workspace.images], [str(path) for path in paths])
                    self.assertIsNot(viewer.workspace.images[0], removed)
                    self.assertTrue(kept.selected)
                with patch("galapix_py.sdl_viewer.SDLViewer.run", new=show):
                    app.view([])
