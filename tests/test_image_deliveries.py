from pathlib import Path
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from galapix_py.image import Image
from galapix_py.models import FileEntry, TileRecord, ViewerOptions
from galapix_py.viewer import Viewer
from galapix_py.workspace import Workspace


class ImageDeliveryTests(unittest.TestCase):
    def viewer(self, images=()):
        return Viewer(ViewerOptions(database=Path("/tmp/unused-idle-test")), Workspace(list(images)), None)


    def test_idle_updates_do_not_visit_image_queues_or_request_redraw(self):
        viewer = self.viewer(Image(f"/tmp/{i}.jpg") for i in range(1000))
        viewer.needs_redraw = False
        with patch.object(Image, "process_queues", side_effect=AssertionError("idle image queue polled")):
            for _ in range(100):
                viewer.update(0.01)
        self.assertFalse(viewer.needs_redraw)


    def test_deliveries_before_registration_are_processed_for_hidden_images(self):
        image = Image("/tmp/hidden.jpg")
        provider = Mock()
        entry = FileEntry(1, image.url, 1, 1, 64, 64, "jpeg")
        tile = TileRecord(1, 0, 0, 0, 64, 64, b"jpeg")
        image.receive_file_entry(entry, provider)
        image.receive_tile(tile)
        viewer = self.viewer([image])
        viewer.workspace.set_search_query("no-match")
        viewer.needs_redraw = False
        viewer.update(0.01)
        self.assertIs(image.provider, provider)
        self.assertIs(image.cache.tiles[(0, 0, 0)], tile)
        self.assertFalse(viewer.workspace.has_pending_deliveries())
        self.assertTrue(viewer.needs_redraw)


    def test_cache_deliveries_coalesce_and_survive_provider_replacement(self):
        image = Image("/tmp/a.jpg")
        image.set_provider(Mock())
        workspace = Workspace([image])
        workspace.wakeup = Mock()
        for i in range(100):
            image.cache.receive_tile(TileRecord(1, 0, i, 0, 64, 64, b"jpeg"))
        workspace.wakeup.assert_called_once_with()
        self.assertTrue(workspace.process_deliveries())
        self.assertEqual(len(image.cache.tiles), 100)
        image.set_provider(Mock())
        tile = TileRecord(1, 0, 0, 0, 64, 64, b"new")
        image.cache.receive_tile(tile)
        workspace.process_deliveries()
        self.assertIs(image.cache.tiles[(0, 0, 0)], tile)


    def test_arrival_during_drain_is_not_lost(self):
        image = Image("/tmp/a.jpg")
        image.set_provider(Mock())
        workspace = Workspace([image])
        image.cache.receive_tile(TileRecord(1, 0, 0, 0, 64, 64, b"first"))
        drained = Event()
        delivered = Event()
        original = Image.process_queues
        passes = []
        def drain(target):
            original(target)
            passes.append(1)
            if len(passes) == 1:
                drained.set()
                self.assertTrue(delivered.wait(2))
        def producer():
            if drained.wait(2):
                image.cache.receive_tile(TileRecord(1, 0, 1, 0, 64, 64, b"second"))
                delivered.set()
        worker = Thread(target=producer)
        worker.start()
        try:
            with patch.object(Image, "process_queues", new=drain):
                workspace.process_deliveries()
        finally:
            worker.join(3)
        self.assertEqual(len(passes), 2)
        self.assertEqual(image.cache.tiles[(0, 1, 0)].jpeg_bytes, b"second")
        self.assertFalse(workspace.has_pending_deliveries())


    def test_late_delivery_for_removed_image_is_ignored(self):
        image = Image("/tmp/removed.jpg")
        workspace = Workspace([image])
        workspace.clear()
        image.receive_tile(TileRecord(1, 0, 0, 0, 64, 64, b"old"))
        with patch.object(Image, "process_queues", side_effect=AssertionError("removed image processed")):
            self.assertFalse(workspace.process_deliveries())
        self.assertFalse(workspace.has_pending_deliveries())
