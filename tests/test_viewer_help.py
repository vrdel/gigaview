from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import sdl2

from gigaview.image import Image
from gigaview.models import ViewerOptions
from gigaview.sdl_viewer import SDLViewer
from gigaview.viewer import LabelTexture, Viewer, _measure_text
from gigaview.workspace import Workspace


class ViewerHelpTests(unittest.TestCase):
    def setUp(self):
        self.image = Image("/tmp/cat.jpg", selected=True)
        self.viewer = Viewer(ViewerOptions(database=Path("/tmp/unused-help-test")), Workspace([self.image]), None)
        self.backend = SDLViewer(self.viewer)
        self.backend.running = True

    def key(self, sym, repeat=0, modifiers=0):
        self.backend._process_event(SimpleNamespace(
            type=sdl2.SDL_KEYDOWN,
            key=SimpleNamespace(keysym=SimpleNamespace(sym=sym, mod=modifiers), repeat=repeat),
        ))

    def test_toolbar_opens_help_and_find_and_resets_to_filtered_view(self):
        def click(x, y):
            for event_type in (sdl2.SDL_MOUSEBUTTONDOWN, sdl2.SDL_MOUSEBUTTONUP):
                self.backend._process_event(SimpleNamespace(
                    type=event_type,
                    button=SimpleNamespace(button=sdl2.SDL_BUTTON_LEFT, x=x, y=y),
                ))

        with (
            patch("gigaview.viewer._load_icon_font") as icon_font,
            patch.object(self.viewer, "_get_overlay_texture", return_value=LabelTexture(1, 13, 13)) as texture,
            patch.object(self.viewer, "_draw_solid_rect") as button_rect,
            patch.object(self.viewer, "_draw_text_label") as draw_icon,
            patch("gigaview.sdl_viewer.sdl2.SDL_StartTextInput") as start_text,
            patch("gigaview.sdl_viewer.sdl2.SDL_StopTextInput") as stop_text,
        ):
            self.viewer._draw_toolbar()
            self.assertEqual([call.args[1] for call in texture.call_args_list], ["\uf0b2", "\uf002", "\uf059"])
            self.assertTrue(all(call.kwargs["font"] is icon_font.return_value for call in texture.call_args_list))
            reset_rect, find_rect, help_rect = (call.args[:4] for call in button_rect.call_args_list)
            self.assertLess(reset_rect[2], find_rect[0])
            self.assertLess(find_rect[2], help_rect[0])
            self.assertEqual(self.viewer.viewport_width - help_rect[2], help_rect[1])
            _, icon_x, icon_y = draw_icon.call_args.args
            self.assertEqual((icon_x, icon_y), (round(icon_x), round(icon_y)))
            click(help_rect[0] + 1, help_rect[1] + 1)
            self.assertTrue(self.viewer.help_active)
            click(find_rect[0] + 1, find_rect[1] + 1)
            start_text.assert_not_called()
            self.key(sdl2.SDLK_ESCAPE)
            click(find_rect[0] + 1, find_rect[1] + 1)
            self.assertTrue(self.viewer.search_active)
            start_text.assert_called_once()
            for text in (b"/\0", b"cat\0"):
                self.backend._process_event(SimpleNamespace(
                    type=sdl2.SDL_TEXTINPUT, text=SimpleNamespace(text=text),
                ))
            self.assertEqual(self.viewer.search_query, "/cat")
            click(help_rect[0] + 1, help_rect[1] + 1)
            self.assertFalse(self.viewer.search_active)
            self.assertFalse(self.viewer.help_active)
            self.assertEqual(self.viewer.search_query, "/cat")
            self.assertTrue(self.viewer.workspace.has_active_search())
            stop_text.assert_called_once()

            self.image.set_absolute(100, 50, 100 / self.image.size()[0])
            hidden = Image("/tmp/dog.jpg")
            hidden.set_absolute(10_000, 10_000, 1)
            self.viewer.workspace.add_image(hidden)
            self.viewer.set_search_query("cat")
            click(reset_rect[0] + 1, reset_rect[1] + 1)
            width, height = self.viewer.viewport_width, self.viewer.viewport_height
            self.assertAlmostEqual(self.viewer.state.scale, min(width, height) / 100)
            x, y = self.viewer.world_to_screen(100, 50)
            self.assertAlmostEqual(x, width / 2)
            self.assertAlmostEqual(y, height / 2)
            self.assertEqual(self.viewer.search_query, "cat")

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
        with patch("gigaview.sdl_viewer.sdl2.SDL_GetKeyboardState") as keyboard:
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

    def test_ctrl_w_deletes_search_words_without_closing_the_dialog(self):
        self.viewer.open_search()
        self.viewer.set_search_query("cat čičak  ")
        with patch("gigaview.sdl_viewer.sdl2.SDL_StopTextInput") as stop_text:
            for expected in ("cat ", "", ""):
                self.key(sdl2.SDLK_w, modifiers=sdl2.KMOD_CTRL)
                self.assertEqual(self.viewer.search_query, expected)
                self.assertEqual(self.viewer.workspace.search_query, expected)
                self.assertTrue(self.viewer.search_active)
            stop_text.assert_not_called()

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
            patch("gigaview.viewer.glDeleteTextures"),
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
