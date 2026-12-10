import gc
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from gigaview import cli, cli_view
from gigaview.image import Image, ImageTileCache, TileMemoryBudget
from gigaview.models import TileRecord, ViewerOptions
from gigaview.sdl_viewer import SDLViewer
from gigaview.viewer import Viewer
from gigaview.workspace import Workspace


def tile(x=0, size=3, scale=0):
    return TileRecord(None, scale, x, 0, 256, 256, b'x' * size)


def deliver(cache, value):
    cache.receive_tile(value)
    cache.process_queue()


class CacheBudgetTests(unittest.TestCase):
    def test_cpu_budget_evicts_least_recently_used_across_images(self):
        budget = TileMemoryBudget(6)
        first = ImageTileCache(Mock(), memory_budget=budget)
        second = ImageTileCache(Mock(), memory_budget=budget)
        deliver(first, tile(0))
        deliver(second, tile(0))
        first.request_tile(0, 0, 0)  # Keep the first image's tile hot.
        deliver(second, tile(1))
        self.assertIn((0, 0, 0), first.tiles)
        self.assertNotIn((0, 0, 0), second.tiles)
        self.assertIn((0, 1, 0), second.tiles)
        self.assertEqual(budget.bytes_used, 6)
        second.get_cached_tile(0, 1, 0)
        deliver(first, tile(1))
        self.assertNotIn((0, 0, 0), first.tiles)
        self.assertEqual(budget.bytes_used, 6)

    def test_cpu_budget_replaces_count_limit_and_keeps_other_zoom_levels(self):
        budget = TileMemoryBudget(2048)
        cache = ImageTileCache(Mock(), memory_budget=budget)
        for x in range(250):
            deliver(cache, tile(x, size=1))
        cache.set_focus_scale(10)
        self.assertEqual(len(cache.tiles), 250)
        self.assertEqual(budget.bytes_used, 250)
        classic = ImageTileCache(Mock())
        for x in range(250):
            deliver(classic, tile(x, size=1))
        self.assertEqual(len(classic.tiles), 192)
        classic.set_focus_scale(10)
        self.assertEqual(classic.tiles, {})

    def test_cpu_accounting_handles_replacements_clear_and_collection(self):
        budget = TileMemoryBudget(10)
        cache = ImageTileCache(Mock(), memory_budget=budget)
        deliver(cache, tile(size=3))
        deliver(cache, tile(size=8))
        self.assertEqual(budget.bytes_used, 8)
        deliver(cache, tile(1, size=11))
        self.assertEqual(cache.tiles, {})
        self.assertEqual(budget.bytes_used, 0)
        deliver(cache, tile())
        cache.clear()
        self.assertEqual(budget.bytes_used, 0)
        deliver(cache, tile())
        del cache
        gc.collect()
        self.assertEqual(budget.bytes_used, 0)
        self.assertEqual(budget.caches, {})

    def test_existing_and_replaced_image_caches_share_viewer_budget(self):
        image = Image('/tmp/cache-budget.jpg')
        provider = Mock()
        image.set_provider(provider)
        deliver(image.cache, tile())
        viewer = Viewer(ViewerOptions(database=Path('/tmp/unused-budget'), cpu_cache_mib=1), Workspace([image]), None)
        budget = viewer.cpu_cache_budget
        self.assertEqual(budget.max_bytes, 1024 * 1024)
        self.assertEqual(budget.bytes_used, 3)
        image.set_provider(provider)
        gc.collect()
        self.assertIs(image.cache.memory_budget, budget)
        self.assertEqual(budget.bytes_used, 0)
        deliver(image.cache, tile())
        viewer.clear_all_caches()
        self.assertEqual(budget.bytes_used, 0)

    def test_both_entrypoints_forward_budgets_and_preserve_defaults(self):
        for module, prefix in ((cli, ['view']), (cli_view, [])):
            for values in ([], ['--cpu-cache-mib', '512', '--gpu-cache-mib', '1024']):
                with self.subTest(module=module.__name__, values=values), \
                        patch.object(sys, 'argv', ['gigaview', *prefix, *values]), \
                        patch('gigaview.app.GigaviewApp') as app:
                    self.assertEqual(module.main(), 0)
                    options = app.call_args.args[0]
                    self.assertEqual(options.cpu_cache_mib, 512 if values else None)
                    self.assertEqual(options.gpu_cache_mib, 1024 if values else None)
        viewer = Viewer(ViewerOptions(database=Path('/tmp/unused-budget')), Workspace(), None)
        self.assertIsNone(viewer.cpu_cache_budget)
        self.assertIsNone(viewer.texture_cache.max_bytes)
        self.assertEqual(viewer.texture_cache.max_idle_frames, 120)

    def test_both_entrypoints_reject_invalid_budgets(self):
        for module, prefix in ((cli, ['view']), (cli_view, [])):
            for option in ('--cpu-cache-mib', '--gpu-cache-mib'):
                for value in ('0', '-1', '1.5', 'nan', 'abc'):
                    with self.subTest(module=module.__name__, option=option, value=value), \
                            patch.object(sys, 'argv', ['gigaview', *prefix, option, value]), \
                            patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
                        module.main()
                    self.assertEqual(error.exception.code, 2)

    def test_child_viewers_inherit_explicit_budgets_only(self):
        for configured in (False, True):
            options = ViewerOptions(database=Path('/tmp/unused-budget'),
                                    cpu_cache_mib=512 if configured else None,
                                    gpu_cache_mib=1024 if configured else None)
            viewer = Viewer(options, Workspace([Image('/tmp/cache-budget.jpg', selected=True)]), None)
            backend = SDLViewer(viewer)
            for launch in (backend._duplicate_window, backend._open_selected_image_window):
                with patch('gigaview.sdl_viewer.subprocess.Popen') as popen:
                    launch()
                command = popen.call_args.args[0]
                for option, value in (('--cpu-cache-mib', '512'), ('--gpu-cache-mib', '1024')):
                    if configured:
                        self.assertEqual(command[command.index(option) + 1], value)
                    else:
                        self.assertNotIn(option, command)
