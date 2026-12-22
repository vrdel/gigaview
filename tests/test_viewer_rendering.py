import ctypes
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import sdl2

from gigaview.image import Image, ImageTileCache
from gigaview.models import ViewerOptions
from gigaview.sdl_viewer import SDLViewer
from gigaview.viewer import FrameRenderStats, LabelTexture, Viewer, _measure_text
from gigaview.workspace import Workspace


class ViewerRenderingTests(unittest.TestCase):
    def setUp(self):
        self.viewer = Viewer(ViewerOptions(database=Path("/tmp/unused-render-test")), Workspace(), None)

    def test_double_click_cycles_between_fit_and_centered_native_zoom(self):
        selected = Image("/tmp/selected.png", selected=True)
        topmost = Image("/tmp/topmost.png")
        for image, x, y in ((selected, 130, 100), (topmost, 150, 110)):
            image.provider = Mock()
            image.provider.get_size.return_value = (4096, 4096)
            image.set_absolute(x, y, 100 / image.size()[0])
            self.viewer.workspace.add_image(image)
        with patch("gigaview.viewer.glViewport"):
            self.viewer.set_viewport(600, 400, 1200, 800)
        self.viewer.state.scale = 2
        self.viewer.state.offset_x, self.viewer.state.offset_y = 20, 30
        backend = SDLViewer(self.viewer)

        def click(x, y, count):
            for event_type in (sdl2.SDL_MOUSEBUTTONDOWN, sdl2.SDL_MOUSEBUTTONUP):
                backend._process_event(SimpleNamespace(
                    type=event_type,
                    button=SimpleNamespace(button=sdl2.SDL_BUTTON_LEFT, x=x, y=y, clicks=count),
                ))

        click(500, 380, 2)
        click(320, 250, 1)
        self.assertEqual(self.viewer.state.scale, 2)
        click(320, 250, 2)
        self.assertEqual(self.viewer.state.scale, 4)
        self.assertEqual(self.viewer.world_to_screen(150, 110), (300, 200))

        x, y = 360, 250
        world_point = self.viewer.state.screen_to_world(x, y)
        click(x, y, 2)
        self.assertAlmostEqual(self.viewer.state.scale * topmost.placement.scale * self.viewer.drawable_scale, 1)
        self.assertEqual(self.viewer.world_to_screen(*world_point), (300, 200))

        click(300, 200, 2)
        self.assertEqual(self.viewer.state.scale, 4)
        self.assertEqual(self.viewer.workspace.selected_images(), [selected])

    def test_ctrl_shift_drag_selects_touching_images_while_shift_drag_pans(self):
        inside = Image("/tmp/keep-inside.png")
        touching = Image("/tmp/keep-touching.png")
        outside = Image("/tmp/keep-outside.png", selected=True)
        filtered_out = Image("/tmp/hidden.png", selected=True)
        for image, x in ((inside, 150), (touching, 210), (outside, 225), (filtered_out, 150)):
            image.set_absolute(x, 150, 20 / image.size()[0])
            self.viewer.workspace.add_image(image)
        self.viewer.workspace.set_search_query("keep")
        self.viewer.state.scale = self.viewer.state.target_scale = 2
        self.viewer.state.offset_x = self.viewer.state.target_offset_x = 20
        self.viewer.state.offset_y = self.viewer.state.target_offset_y = 30
        backend = SDLViewer(self.viewer)

        def left_button(event_type, x, y):
            backend._process_event(SimpleNamespace(
                type=event_type, button=SimpleNamespace(button=sdl2.SDL_BUTTON_LEFT, x=x, y=y),
            ))

        with patch("gigaview.sdl_viewer.sdl2.SDL_GetModState", return_value=sdl2.KMOD_SHIFT) as modifiers:
            left_button(sdl2.SDL_MOUSEBUTTONDOWN, 420, 430)
            backend._process_event(SimpleNamespace(
                type=sdl2.SDL_MOUSEMOTION,
                motion=SimpleNamespace(x=410, y=420, xrel=-10, yrel=-10, state=sdl2.SDL_BUTTON_LMASK),
            ))
            left_button(sdl2.SDL_MOUSEBUTTONUP, 410, 420)
            self.assertIsNone(self.viewer._selection_drag)
            self.assertEqual(self.viewer._camera_target(), (2, -10, 0))
            self.viewer.state.target_offset_x, self.viewer.state.target_offset_y = 20, 30

            modifiers.return_value = sdl2.KMOD_CTRL | sdl2.KMOD_SHIFT
            left_button(sdl2.SDL_MOUSEBUTTONDOWN, 420, 430)
            backend._process_event(SimpleNamespace(
                type=sdl2.SDL_MOUSEMOTION,
                motion=SimpleNamespace(x=220, y=230, state=sdl2.SDL_BUTTON_LMASK),
            ))
            self.assertEqual(self.viewer._selection_drag_rect(self.viewer._selection_drag), (220, 230, 420, 430))
            self.assertEqual(self.viewer.workspace.selected_images(), [outside, filtered_out])
            left_button(sdl2.SDL_MOUSEBUTTONUP, 220, 230)
            self.assertEqual(self.viewer.workspace.selected_images(), [inside, touching, filtered_out])
            self.assertIsNone(self.viewer._selection_drag)
            self.assertEqual(self.viewer._camera_target(), (2, 20, 30))

            left_button(sdl2.SDL_MOUSEBUTTONDOWN, 420, 430)
            backend._process_event(SimpleNamespace(
                type=sdl2.SDL_KEYDOWN, key=SimpleNamespace(keysym=SimpleNamespace(sym=sdl2.SDLK_ESCAPE)),
            ))
            left_button(sdl2.SDL_MOUSEBUTTONUP, 430, 440)
            self.assertEqual(self.viewer.workspace.selected_images(), [inside, touching, filtered_out])

    def test_overlay_cache_reuses_and_replaces_without_growing(self):
        with (
            patch.object(self.viewer, "_create_text_texture", side_effect=[
                LabelTexture(i, 50, 20) for i in range(1, 23)
            ]) as create,
            patch("gigaview.viewer.glDeleteTextures") as delete,
        ):
            first = self.viewer._get_overlay_texture("query", "cat", 16)
            self.assertIs(self.viewer._get_overlay_texture("query", "cat", 16), first)
            create.assert_called_once()
            delete.assert_not_called()
            for index in range(20):
                self.viewer._get_overlay_texture("query", str(index), 16)
            self.assertEqual(len(self.viewer.overlay_textures), 1)
            self.assertEqual(delete.call_count, 20)
            self.viewer._get_overlay_texture("query", "19", 18)
            self.assertEqual(create.call_count, 22)
            delete.assert_called_with([21])

    def test_failed_replacement_preserves_cached_texture(self):
        cached = LabelTexture(5, 50, 20)
        self.viewer.overlay_textures["query"] = ("cat", 16, cached)
        with (
            patch.object(self.viewer, "_create_text_texture", side_effect=RuntimeError("upload failed")),
            patch("gigaview.viewer.glDeleteTextures") as delete,
        ):
            with self.assertRaises(RuntimeError):
                self.viewer._get_overlay_texture("query", "dog", 16)
            self.assertIs(self.viewer._get_overlay_texture("query", "cat", 16), cached)
            delete.assert_not_called()

    def test_cache_clear_and_shutdown_release_overlay_textures(self):
        for action in (self.viewer.clear_all_caches, self.viewer.release_gl_resources):
            with self.subTest(action=action.__name__):
                self.viewer.label_textures["file"] = LabelTexture(1, 50, 20)
                self.viewer.overlay_textures["query"] = ("cat", 16, LabelTexture(2, 50, 20))
                with patch("gigaview.viewer.glDeleteTextures") as delete:
                    action()
                    action()
                delete.assert_called_once_with([1, 2])
                self.assertEqual(self.viewer.label_textures, {})
                self.assertEqual(self.viewer.overlay_textures, {})

    def test_search_measures_without_uploading_invisible_text(self):
        with (
            patch.object(self.viewer, "_create_text_texture", return_value=LabelTexture(1, 50, 20)) as create,
            patch.object(self.viewer, "_draw_solid_rect"),
            patch.object(self.viewer, "_draw_text_label"),
            patch("gigaview.viewer.glDeleteTextures"),
        ):
            self.viewer._draw_search_overlay()
            self.viewer._draw_search_overlay()
            self.assertEqual(create.call_count, 2)  # Only title and visible query.
            self.viewer.search_query = "cat"
            self.viewer._draw_search_overlay()
            self.assertEqual(create.call_count, 3)
        self.assertTrue(all(value > 0 for value in _measure_text("Mg", 16)))

    def test_viewport_keeps_logical_coordinates_and_physical_density(self):
        with patch("gigaview.viewer.glViewport") as viewport:
            self.viewer.set_viewport(400, 300, 800, 600)
            viewport.assert_called_once_with(0, 0, 800, 600)
            self.assertEqual((self.viewer.viewport_width, self.viewer.viewport_height), (400, 300))
            self.assertEqual(self.viewer.drawable_scale, 2)
            self.viewer.set_viewport(400, 300)
            self.assertEqual(self.viewer.drawable_scale, 1)
            self.viewer.set_viewport(0, 0, 0, 0)
            viewport.assert_called_with(0, 0, 1, 1)
            self.assertEqual(self.viewer.drawable_scale, 1)

    def test_sdl_syncs_both_sizes_on_resize_and_display_change(self):
        viewer = Mock()
        backend = SDLViewer(viewer)

        def size_result(width, height):
            def get_size(window, w, h):
                ctypes.cast(w, ctypes.POINTER(ctypes.c_int))[0] = width
                ctypes.cast(h, ctypes.POINTER(ctypes.c_int))[0] = height
            return get_size

        with (
            patch("gigaview.sdl_viewer.sdl2.SDL_GetWindowSize", side_effect=size_result(400, 300)),
            patch("gigaview.sdl_viewer.sdl2.SDL_GL_GetDrawableSize", side_effect=size_result(800, 600)),
        ):
            for event_type in (sdl2.SDL_WINDOWEVENT_SIZE_CHANGED, sdl2.SDL_WINDOWEVENT_MOVED,
                               sdl2.SDL_WINDOWEVENT_DISPLAY_CHANGED, sdl2.SDL_WINDOWEVENT_RESTORED):
                viewer.reset_mock()
                backend._process_event(SimpleNamespace(type=sdl2.SDL_WINDOWEVENT,
                                                       window=SimpleNamespace(event=event_type)))
                viewer.set_viewport.assert_called_once_with(400, 300, 800, 600)

    def test_high_dpi_requests_higher_resolution_tiles(self):
        provider = Mock()
        provider.get_size.return_value = (1024, 1024)
        provider.get_max_scale.return_value = 4
        image = Image("/tmp/sample.png")
        image.provider = provider
        image.cache = ImageTileCache(provider)
        image.set_absolute(512, 512, 1)
        self.viewer.state.scale = 0.25
        with patch("gigaview.viewer.glViewport"), patch.object(self.viewer, "_draw_solid_rect"):
            self.viewer.set_viewport(400, 300, 400, 300)
            self.viewer._draw_image(image, FrameRenderStats())
            self.assertEqual(image.cache.focus_scale, 2)
            self.viewer.set_viewport(400, 300, 800, 600)
            self.viewer._draw_image(image, FrameRenderStats())
            self.assertEqual(image.cache.focus_scale, 1)
