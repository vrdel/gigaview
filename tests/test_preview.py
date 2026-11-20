from contextlib import redirect_stderr
import io
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from PIL import Image as PILImage

from galapix_py.app import GalapixApp
from galapix_py.cli import main as cli_main
from galapix_py.cli_view import main as view_main
from galapix_py.database import Database
from galapix_py.models import ViewerOptions
from galapix_py.preview import PeriodicPreparer, run_prepare_process


class PreviewTests(unittest.TestCase):
    def test_cli_preview_interval_and_disable_on_both_entry_points(self):
        for main, prefix in ((view_main, ["galapix-view"]), (cli_main, ["galapix-py", "view"])):
            for value in ("0", "0.5", "3"):
                with (
                    self.subTest(main=main.__module__, interval=value),
                    patch.object(sys, "argv", [*prefix, "--preview", "--prepare-interval", value, "a.jpg", "b.jpg"]),
                    patch.object(GalapixApp, "view", autospec=True) as view,
                ):
                    self.assertEqual(main(), 0)
                    self.assertTrue(view.call_args.args[0].options.temp_cache)
                    self.assertEqual(view.call_args.args[0].options.prepare_interval, float(value))
                    self.assertEqual(view.call_args.args[1], ["a.jpg", "b.jpg"])

    def test_cli_rejects_invalid_intervals(self):
        for main, prefix in ((view_main, ["galapix-view"]), (cli_main, ["galapix-py", "view"])):
            for value in ("-1", "nan", "inf", "text"):
                with (
                    self.subTest(main=main.__module__, interval=value),
                    patch.object(sys, "argv", [*prefix, "--preview", "--prepare-interval", value]),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as error,
                ):
                    main()
                self.assertEqual(error.exception.code, 2)

    def test_periodic_runs_do_not_overlap_and_stop_interrupts_waiting_work(self):
        entered = Event()
        calls = []
        def prepare(stop):
            calls.append(1)
            entered.set()
            stop.wait()
        runner = PeriodicPreparer(0.01, prepare)
        runner.start()
        self.addCleanup(runner.stop)
        self.assertTrue(entered.wait(2))
        self.assertEqual(calls, [1])
        runner.stop()
        self.assertFalse(runner.thread.is_alive())

    def test_failed_preparation_is_retried(self):
        completed = Event()
        calls = []
        def prepare(stop):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("image is being replaced")
            completed.set()
            stop.set()
        runner = PeriodicPreparer(0.01, prepare)
        with self.assertLogs("galapix_py.preview", level="WARNING"):
            runner.start()
            try:
                self.assertTrue(completed.wait(2))
            finally:
                runner.stop()
        self.assertEqual(len(calls), 2)

    def test_running_prepare_subprocess_is_terminated_on_close(self):
        stop = Event()
        started = Event()
        processes = []
        results = []
        real_popen = subprocess.Popen
        def start(command, **kwargs):
            process = real_popen(command, **kwargs)
            processes.append(process)
            started.set()
            return process
        thread = Thread(target=lambda: results.append(run_prepare_process(
            [sys.executable, "-c", "import time; time.sleep(30)"], stop,
        )))
        with patch("galapix_py.preview.subprocess.Popen", side_effect=start):
            thread.start()
            try:
                self.assertTrue(started.wait(2))
            finally:
                stop.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(processes[0].poll())
        self.assertEqual(results, [None])

    def test_live_preview_regenerates_tiles_and_refreshes_multiple_images(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            paths = [base / "first image.png", base / "second.png"]
            for path in paths:
                PILImage.new("RGB", (64, 64), (20, 30, 40)).save(path)
            persistent_root = base / "persistent-cache"
            app = GalapixApp(ViewerOptions(database=persistent_root, temp_cache=True, prepare_interval=0.05))
            captured = {}
            def preview(backend):
                viewer = backend.viewer
                images = {image.url: image for image in viewer.workspace.images}
                self.assertEqual(set(images), {str(path) for path in paths})
                for image in images.values():
                    image.visible = True
                images[str(paths[0])].selected = True
                root = viewer.db_thread.database.root
                captured["root"] = root
                observer = Database(root)
                try:
                    old_signatures = {
                        str(path): observer.tile_signature(observer.get_file_entry(str(path)).file_id)
                        for path in paths
                    }
                    PILImage.new("RGB", (320, 160), (200, 10, 20)).save(paths[0])
                    PILImage.new("RGB", (128, 256), (10, 200, 20)).save(paths[1])
                    expected = {str(paths[0]): (320, 160), str(paths[1]): (128, 256)}
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        viewer.update(0.1)
                        if all(images[url].size() == size for url, size in expected.items()):
                            break
                        time.sleep(0.02)
                    self.assertEqual({url: image.size() for url, image in images.items()}, expected)
                    for path in paths:
                        entry = observer.get_file_entry(str(path))
                        self.assertNotEqual(observer.tile_signature(entry.file_id), old_signatures[str(path)])
                        self.assertEqual(observer.get_min_max_scale(entry.file_id), (0, entry.thumbnail_scale))
                    self.assertTrue(images[str(paths[0])].selected)
                finally:
                    observer.close()
            with patch("galapix_py.sdl_viewer.SDLViewer.run", new=preview):
                app.view((str(path) for path in paths))
            self.assertFalse(captured["root"].parent.exists())
            self.assertFalse(persistent_root.exists())

    def test_zero_interval_keeps_one_time_preview_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            options = ViewerOptions(database=Path(directory) / "persistent", temp_cache=True, prepare_interval=0)
            with (
                patch.object(GalapixApp, "_prepare_database_with_rust", return_value=False) as prepare,
                patch("galapix_py.preview.PeriodicPreparer") as periodic,
                patch("galapix_py.sdl_viewer.SDLViewer.run"),
            ):
                GalapixApp(options).view([])
            prepare.assert_called_once()
            periodic.assert_not_called()

    def test_initial_prepare_failure_cleans_up_temporary_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            roots = []
            def fail(app, root, *args, **kwargs):
                roots.append(root)
                raise RuntimeError("initial prepare failed")
            options = ViewerOptions(database=Path(directory), temp_cache=True)
            with patch.object(GalapixApp, "_prepare_database_with_rust", new=fail), self.assertRaises(RuntimeError):
                GalapixApp(options).view(["/tmp/image.png"])
            self.assertFalse(roots[0].parent.exists())
