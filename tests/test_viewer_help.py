from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import sdl2

from galapix_py.image import Image
from galapix_py.models import ViewerOptions
from galapix_py.sdl_viewer import SDLViewer
from galapix_py.viewer import LabelTexture, Viewer, _measure_text
from galapix_py.workspace import Workspace


class ViewerHelpTests(unittest.TestCase):
    def setUp(self):
        self.image = Image("/tmp/cat.jpg", selected=True)
        self.viewer = Viewer(ViewerOptions(database=Path("/tmp/unused-help-test")), Workspace([self.image]), None)
        self.backend = SDLViewer(self.viewer)
        self.backend.running = True

    def key(self, sym, repeat=0):
        self.backend._process_event(SimpleNamespace(
            type=sdl2.SDL_KEYDOWN,
            key=SimpleNamespace(keysym=SimpleNamespace(sym=sym, mod=0), repeat=repeat),
        ))

    def test_help_opens_in_selection_mode_and_preserves_selection_on_close(self):
        self.viewer.toggle_keyboard_selection_mode()
        self.key(sdl2.SDLK_h)
        self.assertTrue(self.viewer.help_active)
        self.key(sdl2.SDLK_h, repeat=1)
        self.assertTrue(self.viewer.help_active)
        self.key(sdl2.SDLK_RETURN)
        self.key(sdl2.SDLK_DELETE)
        self.key(sdl2.SDLK_ESCAPE)
        self.assertFalse(self.viewer.help_active)
        self.assertTrue(self.viewer.keyboard_selection_active)
        self.assertTrue(self.image.selected)
        self.assertEqual(self.viewer.workspace.images, [self.image])
        self.assertTrue(self.backend.running)
        self.key(sdl2.SDLK_h)
        self.key(sdl2.SDLK_h)
        self.assertFalse(self.viewer.help_active)

    def test_help_scrolls_without_panning_or_zooming_workspace(self):
        self.key(sdl2.SDLK_h)
        self.key(sdl2.SDLK_DOWN)
        self.assertEqual(self.viewer.help_scroll, 1)
        self.key(sdl2.SDLK_PAGEDOWN)
        self.assertEqual(self.viewer.help_scroll, 9)
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_MOUSEWHEEL, wheel=SimpleNamespace(y=-1)))
        self.assertEqual(self.viewer.help_scroll, 12)
        self.key(sdl2.SDLK_UP)
        self.key(sdl2.SDLK_PAGEUP)
        self.assertEqual(self.viewer.help_scroll, 3)
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_MOUSEMOTION))
        with patch("galapix_py.sdl_viewer.sdl2.SDL_GetKeyboardState") as keyboard:
            self.backend._process_keyboard_state()
            keyboard.assert_not_called()
        self.assertEqual(self.viewer.state.target_scale, 1.0)
        self.assertEqual(self.viewer.state.target_offset_y, 0.0)

    def test_h_remains_search_text_while_search_box_is_open(self):
        self.viewer.open_search()
        self.key(sdl2.SDLK_h)
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_TEXTINPUT, text=SimpleNamespace(text=b"h\0")))
        self.assertEqual(self.viewer.search_query, "h")
        self.assertFalse(self.viewer.help_active)

    def test_help_wraps_and_scrolls_in_small_windows_with_bounded_textures(self):
        self.viewer.options.quit_key = "Q"
        def texture(text, **kwargs):
            width, height = _measure_text(text, kwargs["font_size"])
            return LabelTexture(1, width, height)

        with (
            patch.object(self.viewer, "_create_text_texture", side_effect=texture),
            patch.object(self.viewer, "_draw_tinted_rect"),
            patch.object(self.viewer, "_draw_solid_rect"),
            patch.object(self.viewer, "_draw_text_label") as draw,
            patch("galapix_py.viewer.glDeleteTextures"),
        ):
            for width, height in ((1280, 720), (400, 300)):
                self.viewer.viewport_width, self.viewer.viewport_height = width, height
                for scroll in (0, 10, 10000):
                    draw.reset_mock()
                    self.viewer.help_scroll = scroll
                    self.viewer._draw_help_overlay()
                    for call in draw.call_args_list:
                        label, x, y = call.args
                        self.assertGreaterEqual(x, 0)
                        self.assertGreaterEqual(y, 0)
                        self.assertLessEqual(x + label.width, width)
                        self.assertLessEqual(y + label.height, height)
            self.assertLessEqual(len(self.viewer.overlay_textures), 30)
            visible = [value[0] for key, value in self.viewer.overlay_textures.items() if key.startswith("help_row_")]
            self.assertTrue(any("QUIT: Q" in text for text in visible))
