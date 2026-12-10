from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import sdl2

from gigaview.image import Image
from gigaview.models import TileRecord, ViewerOptions
from gigaview.sdl_viewer import SDLViewer
from gigaview.tile_textures import _Page
from gigaview.viewer import LabelTexture, Viewer, _measure_text
from gigaview.workspace import Workspace


class CacheInfoTests(unittest.TestCase):
    def setUp(self):
        self.image = Image('/tmp/cache-info.jpg', selected=True)
        self.image.set_provider(Mock())
        self.image.provider.get_size.return_value = (256, 256)
        self.viewer = Viewer(ViewerOptions(database=Path('/tmp/unused-info')), Workspace([self.image]), None)
        self.backend = SDLViewer(self.viewer)
        self.backend.running = True

    def key(self, sym, repeat=0):
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_KEYDOWN,
            key=SimpleNamespace(keysym=SimpleNamespace(sym=sym, mod=0), repeat=repeat)))

    def test_zero_toggles_in_selection_mode_and_escape_preserves_view(self):
        self.viewer.toggle_keyboard_selection_mode()
        self.key(sdl2.SDLK_0)
        self.assertTrue(self.viewer.cache_info_active)
        self.key(sdl2.SDLK_0, repeat=1)
        self.assertTrue(self.viewer.cache_info_active)
        self.key(sdl2.SDLK_RETURN)
        self.key(sdl2.SDLK_ESCAPE)
        self.assertFalse(self.viewer.cache_info_active)
        self.assertTrue(self.viewer.keyboard_selection_active)
        self.assertTrue(self.image.selected)
        self.assertTrue(self.backend.running)
        self.key(sdl2.SDLK_0)
        self.key(sdl2.SDLK_0)
        self.assertFalse(self.viewer.cache_info_active)

    def test_switching_between_help_and_info_is_exclusive(self):
        self.key(sdl2.SDLK_h)
        self.key(sdl2.SDLK_0)
        self.assertTrue(self.viewer.cache_info_active)
        self.assertFalse(self.viewer.help_active)
        self.key(sdl2.SDLK_h)
        self.assertFalse(self.viewer.cache_info_active)
        self.assertTrue(self.viewer.help_active)

    def test_search_zero_remains_input(self):
        self.viewer.open_search()
        self.key(sdl2.SDLK_0)
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_TEXTINPUT, text=SimpleNamespace(text=b'0\0')))
        self.assertEqual(self.viewer.search_query, '0')
        self.assertFalse(self.viewer.cache_info_active)

    def test_scroll_and_mouse_input_do_not_move_or_select_images(self):
        self.key(sdl2.SDLK_0)
        self.key(sdl2.SDLK_DOWN)
        self.key(sdl2.SDLK_PAGEDOWN)
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_MOUSEWHEEL, wheel=SimpleNamespace(y=-1)))
        self.assertEqual(self.viewer.cache_info_scroll, 12)
        self.key(sdl2.SDLK_PAGEUP)
        self.key(sdl2.SDLK_UP)
        self.assertEqual(self.viewer.cache_info_scroll, 3)
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_MOUSEMOTION))
        with patch('gigaview.sdl_viewer.sdl2.SDL_GetKeyboardState') as keyboard:
            self.backend._process_keyboard_state()
        keyboard.assert_not_called()
        self.assertEqual(self.viewer.state.offset_y, 0)
        self.assertEqual(self.viewer.state.target_scale, 1)
        self.assertTrue(self.image.selected)
        with patch.object(self.viewer, 'clear_all_caches') as clear:
            self.key(sdl2.SDLK_c)
        clear.assert_called_once()

    def test_usage_reports_defaults_and_allocated_page_slack(self):
        value = TileRecord(None, 0, 0, 0, 256, 256, b'x' * 1536)
        self.image.cache.receive_tile(value)
        self.image.cache.process_queue()
        self.viewer.texture_cache.arrays.pages[1] = _Page(1, (256, 256, 3), 4, [1, 2, 3], {0})
        self.viewer.texture_cache.textures[self.image.url, 0, 0, 0] = 1
        self.viewer.texture_cache.byte_sizes[self.image.url, 0, 0, 0] = 256 * 256 * 3
        lines = '\n'.join(self.viewer.cache_info_lines())
        self.assertIn('1,536 bytes', lines)
        self.assertIn('Tiles: 1', lines)
        self.assertIn('192 tiles/image', lines)
        self.assertIn('Allocated: 0.75 MiB', lines)
        self.assertIn('Array slack: 0.56 MiB', lines)
        self.assertIn('Layers used / allocated: 1 / 4', lines)
        self.assertIn('120 unused rendered frames', lines)

    def test_usage_reports_configured_budgets_and_refreshes_only_on_change(self):
        viewer = Viewer(ViewerOptions(database=Path('/tmp/unused-info'), cpu_cache_mib=256, gpu_cache_mib=512),
                        Workspace([self.image]), None)
        viewer.toggle_cache_info()
        viewer._cache_info_snapshot = viewer.cache_info_lines()
        viewer.needs_redraw = False
        viewer.update(.6)
        self.assertFalse(viewer.needs_redraw)
        self.assertIn('256 MiB shared LRU budget', '\n'.join(viewer.cache_info_lines()))
        self.assertIn('512 MiB target', '\n'.join(viewer.cache_info_lines()))
        self.image.cache.receive_tile(TileRecord(None, 0, 0, 0, 256, 256, b'new'))
        self.image.cache.process_queue()
        viewer.update(.6)
        self.assertTrue(viewer.needs_redraw)

    def test_panel_wraps_scrolls_and_reuses_bounded_texture_slots(self):
        def texture(text, **kwargs):
            width, height = _measure_text(text, kwargs['font_size'])
            return LabelTexture(1, width, height)
        with patch.object(self.viewer, '_create_text_texture', side_effect=texture), \
                patch.object(self.viewer, '_draw_tinted_rect'), patch.object(self.viewer, '_draw_solid_rect'), \
                patch.object(self.viewer, '_draw_text_label') as draw, patch('gigaview.viewer.glDeleteTextures'):
            for width, height in ((1280, 720), (400, 300)):
                self.viewer.viewport_width, self.viewer.viewport_height = width, height
                for scroll in (0, 10, 10000):
                    draw.reset_mock()
                    self.viewer.cache_info_scroll = scroll
                    self.viewer._draw_cache_info_overlay()
                    for call in draw.call_args_list:
                        label, x, y = call.args
                        self.assertGreaterEqual(x, 0)
                        self.assertGreaterEqual(y, 0)
                        self.assertLessEqual(x + label.width, width)
                        self.assertLessEqual(y + label.height, height)
            self.assertLessEqual(len(self.viewer.overlay_textures), 32)
