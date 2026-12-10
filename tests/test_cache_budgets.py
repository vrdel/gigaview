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
