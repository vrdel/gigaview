import ctypes
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
import unittest
import time
from unittest.mock import Mock, patch

import sdl2

from galapix_py.database_thread import DatabaseThread
from galapix_py.image import Image
from galapix_py.models import TileRecord, ViewerOptions
from galapix_py.notifications import DeliveryQueue
from galapix_py.sdl_viewer import SDLViewer
from galapix_py.viewer import Viewer
from galapix_py.workspace import Workspace


class IdleWorkTests(unittest.TestCase):
    def viewer(self, images=()):
        return Viewer(ViewerOptions(database=Path("/tmp/unused-idle-test")), Workspace(list(images)), None)


    def test_delivery_queue_wakes_after_item_is_published(self):
        queue = DeliveryQueue()
        delivered = []
        queue.wakeup = lambda: delivered.append(queue.get_nowait())
        queue.put("ready")
        self.assertEqual(delivered, ["ready"])


    def test_idle_wait_keeps_cache_deadline_and_active_navigation_is_fast(self):
        viewer = self.viewer()
        backend = SDLViewer(viewer)
        backend._wake_event_type = sdl2.SDL_USEREVENT
        viewer.needs_redraw = False
        self.assertEqual(backend._wait_timeout(100.0), 500)
        viewer._cache_refresh_elapsed = 0.3
        self.assertEqual(backend._wait_timeout(100.0), 200)
        backend._navigation_active = True
        self.assertEqual(backend._wait_timeout(100.0), 10)
        backend._navigation_active = False
        viewer.state.zoom(1.1, 100, 100)
        self.assertEqual(backend._wait_timeout(100.0), 10)
        viewer.state.snap_to_target()
        backend._focus_warmup_until = 101.0
        self.assertEqual(backend._wait_timeout(100.0), 1)


    def test_queued_delivery_does_not_wait_for_another_wakeup(self):
        viewer = self.viewer()
        backend = SDLViewer(viewer)
        backend._wake_event_type = sdl2.SDL_USEREVENT
        viewer.needs_redraw = False
        image = Image("/tmp/new.jpg")
        viewer.workspace.add_image(image)
        image.receive_tile(TileRecord(1, 0, 0, 0, 64, 64, b"tile"))
        self.assertEqual(backend._wait_timeout(100.0), 0)


    def test_sdl_wakeups_coalesce_and_are_not_user_actions(self):
        viewer = self.viewer()
        viewer.needs_redraw = False
        backend = SDLViewer(viewer)
        backend.running = True
        backend._wake_event_type = sdl2.SDL_USEREVENT
        with patch("galapix_py.sdl_viewer.sdl2.SDL_PushEvent", return_value=1) as push:
            backend._wake()
            backend._wake()
            push.assert_called_once()
            backend._process_event(SimpleNamespace(type=sdl2.SDL_USEREVENT))
            self.assertFalse(backend._wake_pending.is_set())
            self.assertFalse(viewer.needs_redraw)
            backend._wake()
            self.assertEqual(push.call_count, 2)


    def test_database_worker_can_stop_while_blocked_waiting_for_requests(self):
        thread = DatabaseThread(Mock(), Mock())
        thread.start()
        thread.stop()
        self.assertFalse(thread.thread.is_alive())


    def test_worker_delivery_interrupts_real_sdl_wait(self):
        self.assertEqual(sdl2.SDL_Init(sdl2.SDL_INIT_EVENTS), 0)
        self.addCleanup(sdl2.SDL_QuitSubSystem, sdl2.SDL_INIT_EVENTS)
        viewer = self.viewer()
        viewer.needs_redraw = False
        backend = SDLViewer(viewer)
        backend.running = True
        backend._wake_event_type = int(sdl2.SDL_RegisterEvents(1))
        self.assertNotEqual(backend._wake_event_type, 0xFFFFFFFF)
        sdl2.SDL_FlushEvents(sdl2.SDL_FIRSTEVENT, sdl2.SDL_LASTEVENT)
        def deliver():
            time.sleep(0.05)
            backend._wake()
        worker = Thread(target=deliver)
        worker.start()
        event = sdl2.SDL_Event()
        started = time.monotonic()
        try:
            self.assertEqual(sdl2.SDL_WaitEventTimeout(ctypes.byref(event), 2000), 1)
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertEqual(event.type, backend._wake_event_type)
            backend._process_event(event)
            self.assertFalse(viewer.needs_redraw)
        finally:
            worker.join(3)
            backend.running = False
