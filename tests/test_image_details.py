from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image as PILImage
import sdl2

from gigaview.image import Image
from gigaview.image_details import describe_image
from gigaview.models import FileEntry, ViewerOptions
from gigaview.providers import DatabaseTileProvider
from gigaview.sdl_viewer import SDLViewer
from gigaview.viewer import LabelTexture, Viewer, _measure_text, _wrapped_text_lines
from gigaview.workspace import Workspace


class ImageDetailsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'photo  č.jpg'
        PILImage.new('RGB', (128, 64), 'red').save(self.path, dpi=(72, 72))
        self.alias = self.root / 'link.jpg'
        self.alias.symlink_to(self.path.name)
        self.image = Image(str(self.alias), selected=True)
        self.image.set_provider(DatabaseTileProvider(None, FileEntry(1, str(self.alias), 0, 0, 128, 64, 'jpg')))
        self.viewer = Viewer(ViewerOptions(database=self.root / 'cache'), Workspace([self.image]), None)
        self.backend = SDLViewer(self.viewer)
        self.backend.running = True

    def key(self, sym=sdl2.SDLK_d, modifiers=0, repeat=0):
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_KEYDOWN,
            key=SimpleNamespace(keysym=SimpleNamespace(sym=sym, mod=modifiers), repeat=repeat)))

    def test_d_toggles_details_and_escape_preserves_selection(self):
        self.key()
        self.assertTrue(self.viewer.image_details_active)
        self.key(repeat=1)
        self.assertTrue(self.viewer.image_details_active)
        self.key(sdl2.SDLK_RETURN)
        self.key(sdl2.SDLK_ESCAPE)
        self.assertFalse(self.viewer.image_details_active)
        self.assertTrue(self.image.selected)
        self.assertTrue(self.backend.running)
        self.key()
        self.key()
        self.assertFalse(self.viewer.image_details_active)

    def test_help_cache_and_details_panels_are_exclusive(self):
        self.key(sdl2.SDLK_h)
        self.key()
        self.assertFalse(self.viewer.help_active)
        self.assertTrue(self.viewer.image_details_active)
        self.key(sdl2.SDLK_0)
        self.assertFalse(self.viewer.image_details_active)
        self.assertTrue(self.viewer.cache_info_active)
        self.key()
        self.assertFalse(self.viewer.cache_info_active)
        self.key(sdl2.SDLK_h)
        self.assertFalse(self.viewer.image_details_active)
        self.assertTrue(self.viewer.help_active)

    def test_keyboard_focus_and_empty_selection(self):
        self.image.selected = False
        self.assertIn('No image selected.', self.viewer.image_details_lines())
        self.viewer.toggle_keyboard_selection_mode()
        self.key()
        self.assertTrue(self.viewer.keyboard_selection_active)
        self.assertIn(f'Full path: {self.alias}', self.viewer._image_details_snapshot)
        self.key(sdl2.SDLK_ESCAPE)
        self.assertTrue(self.viewer.keyboard_selection_active)
        self.assertFalse(self.image.selected)

    def test_multiple_selections_and_search_visibility(self):
        peer = self.root / 'other.png'
        PILImage.new('RGBA', (32, 32)).save(peer)
        image = Image(str(peer), selected=True)
        self.viewer.workspace.add_image(image)
        lines = self.viewer.image_details_lines()
        self.assertIn('IMAGE 1 OF 2', lines)
        self.assertIn('IMAGE 2 OF 2', lines)
        self.viewer.workspace.set_search_query('^link')
        self.assertNotIn(f'Full path: {peer}', self.viewer.image_details_lines())
        self.image.selected = False
        self.assertIn(f'Full path: {peer}', self.viewer.image_details_lines())

    def test_search_d_remains_text_and_shift_d_keeps_duplicate_binding(self):
        self.viewer.open_search()
        self.key()
        self.backend._process_event(SimpleNamespace(type=sdl2.SDL_TEXTINPUT, text=SimpleNamespace(text=b'd\0')))
        self.assertEqual(self.viewer.search_query, 'd')
        self.assertFalse(self.viewer.image_details_active)
        self.viewer.close_search(clear=True)
        with patch.object(self.backend, '_duplicate_window') as duplicate:
            self.key(modifiers=sdl2.KMOD_SHIFT)
        duplicate.assert_called_once()
        self.assertFalse(self.viewer.image_details_active)

    def test_scrolling_blocks_panning_and_does_not_reread_metadata(self):
        with patch('gigaview.viewer.describe_image', wraps=describe_image) as describe:
            self.key()
            self.key(sdl2.SDLK_DOWN)
            self.key(sdl2.SDLK_PAGEDOWN)
            self.backend._process_event(SimpleNamespace(type=sdl2.SDL_MOUSEWHEEL, wheel=SimpleNamespace(y=-1)))
            self.assertEqual(self.viewer.image_details_scroll, 12)
            self.backend._process_event(SimpleNamespace(type=sdl2.SDL_MOUSEMOTION))
            with patch('gigaview.sdl_viewer.sdl2.SDL_GetKeyboardState') as keyboard:
                self.backend._process_keyboard_state()
            keyboard.assert_not_called()
            with patch.object(self.viewer, '_draw_text_panel', return_value=0):
                self.viewer._draw_image_details_overlay()
                self.viewer._draw_image_details_overlay()
            describe.assert_called_once()
        self.assertEqual(self.viewer.state.target_scale, 1)
        self.assertEqual(self.viewer.state.target_offset_y, 0)

    def test_wrapping_preserves_full_path_and_repeated_spaces(self):
        text = f'Full path: {self.path}'
        lines = _wrapped_text_lines((text,), 80, preserve_whitespace=True)
        self.assertGreater(len(lines), 1)
        self.assertEqual(''.join(lines), text)

    def test_copy_buttons_use_full_values_even_when_the_path_wraps(self):
        long_alias = self.root / ('long  č ' * 14 + '.jpg')
        missing_target = self.root / 'image (target missing)'
        long_alias.symlink_to(missing_target.name)
        self.image.source_path = str(long_alias)
        self.key()
        self.viewer.viewport_width, self.viewer.viewport_height = 400, 480

        def texture(text, **kwargs):
            return LabelTexture(1, *_measure_text(text, kwargs['font_size']))

        with patch.object(self.viewer, '_create_text_texture', side_effect=texture), \
                patch.object(self.viewer, '_draw_tinted_rect'), patch.object(self.viewer, '_draw_solid_rect'), \
                patch.object(self.viewer, '_draw_text_label'), \
                patch('gigaview.sdl_viewer.sdl2.SDL_SetClipboardText', return_value=0) as clipboard:
            self.viewer._draw_image_details_overlay()
            buttons = self.viewer._image_details_copy_buttons
            self.assertEqual([field for _, _, field, _ in buttons], ['Filename', 'Full path', 'Resolved path'])
            for (x, y, _, _), expected in zip(buttons, (long_alias.name, str(long_alias), str(missing_target))):
                event = SimpleNamespace(type=sdl2.SDL_MOUSEBUTTONDOWN,
                    button=SimpleNamespace(button=sdl2.SDL_BUTTON_LEFT, x=int(x) + 1, y=int(y) + 1))
                self.backend._process_event(event)
                clipboard.assert_called_with(expected.encode('utf-8'))
            self.assertEqual(self.viewer._image_details_feedback, 'Copied resolved path')
            self.viewer.scroll_image_details(5)
            self.backend._process_event(event)
            self.assertEqual(clipboard.call_count, 3)

    def test_panel_fits_small_windows_and_reuses_texture_slots(self):
        def texture(text, **kwargs):
            width, height = _measure_text(text, kwargs['font_size'])
            return LabelTexture(1, width, height)
        self.key()
        with patch.object(self.viewer, '_create_text_texture', side_effect=texture), \
                patch.object(self.viewer, '_draw_tinted_rect'), patch.object(self.viewer, '_draw_solid_rect'), \
                patch.object(self.viewer, '_draw_text_label') as draw, patch('gigaview.viewer.glDeleteTextures'):
            for width, height in ((1280, 720), (400, 300)):
                self.viewer.viewport_width, self.viewer.viewport_height = width, height
                for scroll in (0, 10, 10000):
                    draw.reset_mock()
                    self.viewer.image_details_scroll = scroll
                    self.viewer._draw_image_details_overlay()
                    for call in draw.call_args_list:
                        label, x, y = call.args
                        self.assertGreaterEqual(x, 0)
                        self.assertGreaterEqual(y, 0)
                        self.assertLessEqual(x + label.width, width)
                        self.assertLessEqual(y + label.height, height)
            self.assertLessEqual(len(self.viewer.overlay_textures), 32)
