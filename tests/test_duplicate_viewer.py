from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

import sdl2

from gigaview.app import GigaviewApp
from gigaview.cli_view import main
from gigaview.database import Database
from gigaview.image import Image
from gigaview.models import FileEntry, ViewerOptions
from gigaview.sdl_viewer import SDLViewer
from gigaview.viewer import Viewer
from gigaview.workspace import Workspace


class DuplicateViewerTests(unittest.TestCase):
    def setUp(self):
        self.images = [Image(f"/tmp/{name}.jpg") for name in ("cat one", "dog", "cat two")]
        self.images[0].selected = True
        options = ViewerOptions(
            database=Path("/tmp/duplicate-cache"), title="my workspace", sort="mtime-reverse",
            resort_on_change=True, show_filenames=True, spacing=3, quit_key="Q",
        )
        self.viewer = Viewer(options, Workspace(self.images), None)
        self.viewer.workspace.set_search_query("cat")
        self.viewer.viewport_width = 900
        self.viewer.viewport_height = 650
        self.backend = SDLViewer(self.viewer)

    def key(self, modifiers, repeat=0):
        self.backend._process_event(SimpleNamespace(
            type=sdl2.SDL_KEYDOWN,
            key=SimpleNamespace(keysym=SimpleNamespace(sym=sdl2.SDLK_d, mod=modifiers), repeat=repeat),
        ))

    def test_shift_d_duplicates_full_set_even_in_selection_mode(self):
        for selection_mode in (False, True):
            with self.subTest(selection_mode=selection_mode), patch("gigaview.sdl_viewer.subprocess.Popen") as popen:
                self.viewer.keyboard_selection_active = selection_mode
                self.key(0)
                popen.assert_not_called()
                self.assertTrue(self.viewer.image_details_active)
                self.key(0)  # Close details before using the duplicate shortcut.
                self.assertFalse(self.viewer.image_details_active)
                self.key(sdl2.KMOD_SHIFT)
                self.key(sdl2.KMOD_SHIFT, repeat=1)
                popen.assert_called_once()
                command = popen.call_args.args[0]
                self.assertEqual(command[command.index("--") + 1:], [image.url for image in self.images])
                self.assertEqual(command[command.index("-r") + 1], "my workspace (duplicate)")
                self.assertEqual(command[command.index("-g") + 1], "900x650")
                self.assertEqual(command[command.index("-d") + 1], str(self.viewer.options.database))
                self.assertIn("--exact-images", command)
                self.assertNotIn("--temp-cache", command)
                for flag in ("--resort-on-change", "--show-filenames", "--background-color", "--selection-border-color"):
                    self.assertIn(flag, command)
                self.assertTrue(popen.call_args.kwargs["start_new_session"])
                self.assertEqual(self.viewer.workspace.selected_images(), self.images[:1])
                self.assertEqual(self.viewer.workspace.search_query, "cat")
                self.assertEqual(self.viewer.keyboard_selection_active, selection_mode)

    def test_search_and_help_do_not_launch_duplicate(self):
        with patch("gigaview.sdl_viewer.subprocess.Popen") as popen:
            self.viewer.search_active = True
            self.key(sdl2.KMOD_SHIFT)
            self.viewer.search_active = False
            self.viewer.help_active = True
            self.key(sdl2.KMOD_SHIFT)
            popen.assert_not_called()

    def test_child_previews_inherit_prepare_interval(self):
        self.viewer.options.temp_cache = True
        self.viewer.options.prepare_interval = 0.75
        self.viewer.options.generate_missing_tiles = True
        for launch in (self.backend._open_selected_image_window, self.backend._duplicate_window):
            with self.subTest(launch=launch.__name__), patch("gigaview.sdl_viewer.subprocess.Popen") as popen:
                launch()
                command = popen.call_args.args[0]
                self.assertIn("--temp-cache", command)
                self.assertIn("--generate-missing-tiles", command)
                self.assertEqual(command[command.index("--prepare-interval") + 1], "0.75")

    def test_frozen_duplicate_starts_an_independent_bundle_with_raw_view_options(self):
        with (
            patch.object(sys, "frozen", True, create=True),
            patch("gigaview.sdl_viewer.subprocess.Popen") as popen,
        ):
            self.backend._duplicate_window()
        command = popen.call_args.args[0]
        self.assertEqual(command[:2], [sys.executable, "gigaview-view"])
        self.assertIn("--exact-images", command)
        self.assertEqual(popen.call_args.kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")

    def test_exact_image_startup_reuses_cache_and_excludes_unlisted_images(self):
        with tempfile.TemporaryDirectory() as directory:
            database_root = Path(directory) / "db"
            database = Database(database_root)
            # These sources deliberately do not exist: duplication reuses the
            # cached entries rather than probing or regenerating source images.
            for image in self.images:
                database.store_file_entry(FileEntry(None, image.url, 100, 123, 64, 64, "jpeg"))
            database.close()
            self.viewer.options.database = database_root
            self.viewer.workspace.images = [self.images[2], self.images[0], self.images[2]]
            self.backend._current_sort = None
            with patch("gigaview.sdl_viewer.subprocess.Popen") as popen:
                self.backend._duplicate_window()
            command = popen.call_args.args[0]
            captured = []
            with (
                patch.object(sys, "argv", ["gigaview-view", *command[3:]]),
                patch.object(SDLViewer, "run", lambda backend: captured.append(backend.viewer)),
                patch.object(GigaviewApp, "_prepare_database_with_rust", side_effect=AssertionError("unexpected regeneration")),
            ):
                self.assertEqual(main(), 0)
            duplicate = captured[0]
            self.assertEqual([image.url for image in duplicate.workspace.images], [image.url for image in self.viewer.workspace.images])
            self.assertEqual(duplicate.options.title, "my workspace (duplicate)")
            self.assertTrue(all(image.provider is not None for image in duplicate.workspace.images))

    def test_empty_duplicate_does_not_load_database_images(self):
        self.viewer.workspace.images.clear()
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            database.store_file_entry(FileEntry(None, "/tmp/unwanted.jpg", 100, 1, 64, 64, "jpeg"))
            database.close()
            captured = []
            options = ViewerOptions(database=Path(directory), exact_images=True)
            with patch.object(SDLViewer, "run", lambda backend: captured.append(backend.viewer)):
                GigaviewApp(options).view([])
            self.assertEqual(captured[0].workspace.images, [])
