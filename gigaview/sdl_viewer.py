from __future__ import annotations

import ctypes
import ctypes.util
import math
import subprocess
import sys
import time
from threading import Event
from dataclasses import dataclass
from pathlib import Path

import sdl2

from .frozen import system_subprocess_env
from .viewer import FrameRenderStats, Viewer

APP_ID = b"gigaview"
FOCUS_WARMUP_SECONDS = 3.0


def enable_vsync() -> bool:
    return sdl2.SDL_GL_SetSwapInterval(1) == 0


class XClassHint(ctypes.Structure):
    _fields_ = [
        ("res_name", ctypes.c_char_p),
        ("res_class", ctypes.c_char_p),
    ]


def configure_app_identity_hint(app_id: bytes = APP_ID) -> None:
    sdl2.SDL_SetHint(b"SDL_APP_NAME", app_id)


def set_x11_window_class(window: object, app_id: bytes = APP_ID) -> None:
    x11_library = ctypes.util.find_library("X11")
    if not x11_library:
        return
    wm_info = sdl2.SDL_SysWMinfo()
    sdl2.SDL_VERSION(wm_info.version)
    if not sdl2.SDL_GetWindowWMInfo(window, ctypes.byref(wm_info)):
        return
    if wm_info.subsystem != sdl2.SDL_SYSWM_X11:
        return
    x11 = ctypes.CDLL(x11_library)
    x11.XSetClassHint.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(XClassHint)]
    x11.XSetClassHint.restype = ctypes.c_int
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XFlush.restype = ctypes.c_int
    hint = XClassHint(res_name=app_id, res_class=app_id)
    if x11.XSetClassHint(wm_info.info.x11.display, wm_info.info.x11.window, ctypes.byref(hint)):
        x11.XFlush(wm_info.info.x11.display)


@dataclass(slots=True)
class LiveRenderValidation:
    timeout: float
    frames_seen: int = 0
    last_stats: FrameRenderStats | None = None

    def observe(self, elapsed: float, stats: FrameRenderStats) -> tuple[bool, str | None]:
        self.frames_seen += 1
        self.last_stats = stats
        if stats.textured_tiles > 0:
            return True, (
                "live render validation passed: "
                f"frames={self.frames_seen} visible_images={stats.visible_images} textured_tiles={stats.textured_tiles}"
            )
        if elapsed >= self.timeout:
            return False, (
                "live render validation timed out: "
                f"frames={self.frames_seen} visible_images={stats.visible_images} "
                f"textured_tiles={stats.textured_tiles} placeholder_tiles={stats.placeholder_tiles}"
            )
        return False, None

    def timeout_message(self, elapsed: float) -> str | None:
        if elapsed < self.timeout:
            return None
        stats = self.last_stats or FrameRenderStats()
        return (
            "live render validation timed out: "
            f"frames={self.frames_seen} visible_images={stats.visible_images} "
            f"textured_tiles={stats.textured_tiles} placeholder_tiles={stats.placeholder_tiles}"
        )


def quit_key_matches(configured: str | None, sym: int, modifiers: int) -> bool:
    if configured is None:
        return False
    key = configured[0]
    if len(key) != 1:
        return False
    expected_sym = ord(key.lower())
    shift_required = key.isalpha() and key.isupper()
    shift_pressed = bool(modifiers & sdl2.KMOD_SHIFT)
    return sym == expected_sym and shift_pressed == shift_required


class SDLViewer:
    def __init__(
        self,
        viewer: Viewer,
        fullscreen: bool = False,
        validate_render: bool = False,
        validation_timeout: float = 5.0,
    ) -> None:
        self.viewer = viewer
        self.fullscreen = fullscreen
        self.validate_render = validate_render
        self.validation_timeout = validation_timeout
        self.window = None
        self.context = None
        self.running = False
        self.mouse_down_pos: tuple[int, int] | None = None
        self.middle_mouse_down_pos: tuple[int, int] | None = None
        self._double_click_pos: tuple[int, int] | None = None
        self._selection_drag_active = False
        self._last_title: str | None = None
        self._suppress_opening_search_text = False
        self._search_left_button_down = False
        self._current_sort = getattr(getattr(viewer, "options", None), "sort", None)
        self._child_viewers: list[subprocess.Popen] = []
        self._focus_warmup_until = 0.0
        self._navigation_active = False
        self._wake_event_type: int | None = None
        self._wake_pending = Event()

    def _wake(self) -> None:
        if not self.running or self._wake_event_type is None or self._wake_pending.is_set():
            return
        self._wake_pending.set()
        event = sdl2.SDL_Event()
        event.type = self._wake_event_type
        if sdl2.SDL_PushEvent(ctypes.byref(event)) <= 0:
            self._wake_pending.clear()

    def _wait_timeout(self, now: float) -> int:
        if now < self._focus_warmup_until:
            return 1
        if self._navigation_active or self.viewer.needs_redraw or self.viewer.is_animating():
            return 10
        if self.viewer.workspace.has_pending_deliveries():
            return 0
        if self.viewer.db_thread is not None and self.viewer.db_thread.has_pending_deliveries():
            return 0
        # External SQLite writers cannot post SDL events, so retain the existing
        # cache-check deadline even while otherwise waiting for input/deliveries.
        remaining = self.viewer.CACHE_REFRESH_INTERVAL - self.viewer._cache_refresh_elapsed
        timeout = max(1, min(500, math.ceil(remaining * 1000)))
        return min(timeout, 20) if self._wake_event_type is None else timeout

    def _ctrl_pressed(self) -> bool:
        mods = sdl2.SDL_GetModState()
        return bool(mods & sdl2.KMOD_CTRL)

    def _shift_pressed(self) -> bool:
        mods = sdl2.SDL_GetModState()
        return bool(mods & sdl2.KMOD_SHIFT)

    def _wheel_zoom_factor(self) -> float:
        if self._shift_pressed():
            return 1.36125
        if self._ctrl_pressed():
            return 1.180625
        return 1.07225

    def _drag_pan_factor(self) -> float:
        if self._shift_pressed():
            return 3.0
        if self._ctrl_pressed():
            return 2.0
        return 1.15

    def _selected_image_urls(self) -> list[str]:
        workspace = getattr(self.viewer, "workspace", None)
        if workspace is None:
            return []
        selected = workspace.filtered_selected_images()
        if not selected:
            selected = workspace.selected_images()
        return [image.url for image in selected]

    def _current_background_color_arg(self) -> str | None:
        colors = getattr(self.viewer, "background_colors", None)
        index = getattr(self.viewer, "background_index", None)
        if colors is None or index is None:
            return None
        try:
            color = colors[index]
        except (IndexError, TypeError):
            return None
        channels = [max(0, min(255, round(channel * 255))) for channel in color[:3]]
        return "#" + "".join(f"{channel:02x}" for channel in channels)

    def _current_selection_color_arg(self) -> str | None:
        selection_outline_color = getattr(self.viewer, "selection_outline_color", None)
        if callable(selection_outline_color):
            color = selection_outline_color()
        else:
            color = getattr(getattr(self.viewer, "options", None), "selection_border_color", None)
        if color is None:
            return None
        channels = [max(0, min(255, round(channel * 255))) for channel in color[:3]]
        return "#" + "".join(f"{channel:02x}" for channel in channels)

    def _open_selected_image_window(self) -> None:
        urls = self._selected_image_urls()
        title = ", ".join(Path(url).name for url in urls)
        self._open_image_window(urls, title or self.viewer.options.title)

    def _duplicate_window(self) -> None:
        urls = [image.url for image in self.viewer.workspace.images]
        self._open_image_window(urls, f"{self.viewer.options.title} (duplicate)", exact_images=True)

    def _open_image_window(self, urls: list[str], title: str, *, exact_images: bool = False) -> None:
        if not urls and not exact_images:
            return
        options = self.viewer.options
        width = getattr(self.viewer, "viewport_width", options.width)
        height = getattr(self.viewer, "viewport_height", options.height)
        if getattr(sys, "frozen", False):
            command = [sys.executable, "gigaview-view"]
            env = system_subprocess_env()
            # Child windows can outlive the parent and need their own onefile extraction.
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        else:
            command = [sys.executable, "-m", "gigaview.cli_view"]
            env = None
        command.extend([
            "-d",
            str(options.database),
            "-t",
            str(options.threads),
            "-g",
            f"{width}x{height}",
            "-r",
            title,
            "--exact-images" if exact_images else "--temp-cache",
        ])
        if exact_images and options.temp_cache:
            command.append("--temp-cache")
        if not exact_images or options.temp_cache:
            command.extend(["--prepare-interval", str(options.prepare_interval)])
        background_color = self._current_background_color_arg()
        if background_color is not None:
            command.extend(["--background-color", background_color])
        selection_color = self._current_selection_color_arg()
        if selection_color is not None:
            command.extend(["--selection-border-color", selection_color])
        if self._current_sort is not None:
            command.extend(["--sort", self._current_sort])
        if options.resort_on_change:
            command.append("--resort-on-change")
        if options.images_per_row is not None:
            command.extend(["--images-per-row", str(options.images_per_row)])
        command.extend(["--spacing", str(max(1, options.spacing))])
        if options.ignore_pattern_case:
            command.append("--ignore-pattern-case")
        if options.case_insensitive_sort:
            command.append("--case-insensitive-sort")
        if options.show_filenames:
            command.append("--show-filenames")
        for flag, value in (("--cpu-cache-mib", options.cpu_cache_mib), ("--gpu-cache-mib", options.gpu_cache_mib)):
            if value is not None:
                command.extend([flag, str(value)])
        if options.fullscreen:
            command.append("--fullscreen")
        if options.generate_missing_tiles:
            command.append("--generate-missing-tiles")
        if options.quit_key is not None:
            command.extend(["--quit-key", options.quit_key])
        command.extend(["--", *urls])
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
        self._child_viewers.append(child)

    def _reap_child_viewers(self) -> None:
        self._child_viewers = [child for child in self._child_viewers if child.poll() is None]

    def run(self) -> None:
        configure_app_identity_hint()
        if sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO) != 0:
            raise RuntimeError(f"SDL_Init failed: {sdl2.SDL_GetError().decode()}")
        try:
            self._run_with_video()
        finally:
            self.running = False
            self.viewer.workspace.wakeup = None
            if self.viewer.db_thread is not None:
                self.viewer.db_thread.deliveries.wakeup = None
            try:
                if self.context:
                    self.viewer.release_gl_resources()
            finally:
                self._reap_child_viewers()
                sdl2.SDL_StopTextInput()
                if self.context:
                    sdl2.SDL_GL_DeleteContext(self.context)
                    self.context = None
                if self.window:
                    sdl2.SDL_DestroyWindow(self.window)
                    self.window = None
                sdl2.SDL_Quit()

    def _run_with_video(self) -> None:
        attributes = (
            (sdl2.SDL_GL_CONTEXT_MAJOR_VERSION, 3),
            (sdl2.SDL_GL_CONTEXT_MINOR_VERSION, 3),
            (sdl2.SDL_GL_CONTEXT_PROFILE_MASK, sdl2.SDL_GL_CONTEXT_PROFILE_CORE),
            (sdl2.SDL_GL_CONTEXT_FLAGS, sdl2.SDL_GL_CONTEXT_FORWARD_COMPATIBLE_FLAG),
            (sdl2.SDL_GL_DOUBLEBUFFER, 1),
        )
        for attribute, value in attributes:
            if sdl2.SDL_GL_SetAttribute(attribute, value) != 0:
                raise RuntimeError(f"OpenGL 3.3 setup failed: {sdl2.SDL_GetError().decode()}")
        flags = (sdl2.SDL_WINDOW_OPENGL | sdl2.SDL_WINDOW_RESIZABLE
                 | sdl2.SDL_WINDOW_HIDDEN | sdl2.SDL_WINDOW_ALLOW_HIGHDPI)
        if self.fullscreen:
            flags |= sdl2.SDL_WINDOW_FULLSCREEN_DESKTOP
        self.window = sdl2.SDL_CreateWindow(
            self.viewer.options.title.encode(),
            sdl2.SDL_WINDOWPOS_CENTERED,
            sdl2.SDL_WINDOWPOS_CENTERED,
            self.viewer.options.width,
            self.viewer.options.height,
            flags,
        )
        if not self.window:
            raise RuntimeError(f"SDL_CreateWindow failed: {sdl2.SDL_GetError().decode()}")
        set_x11_window_class(self.window)
        self.context = sdl2.SDL_GL_CreateContext(self.window)
        if not self.context:
            raise RuntimeError(f"OpenGL 3.3 core context creation failed: {sdl2.SDL_GetError().decode()}")
        if not enable_vsync():
            print(
                f"warning: could not enable OpenGL vsync: {sdl2.SDL_GetError().decode()}",
                file=sys.stderr,
            )
        sdl2.SDL_ShowWindow(self.window)
        self._sync_viewport()
        self.viewer.zoom_to_workspace()
        self.running = True
        wake_event = int(sdl2.SDL_RegisterEvents(1))
        if 0 <= wake_event < 0xFFFFFFFF:
            self._wake_event_type = wake_event
            self.viewer.workspace.wakeup = self._wake
            if self.viewer.db_thread is not None:
                self.viewer.db_thread.deliveries.wakeup = self._wake
        event = sdl2.SDL_Event()
        last = time.monotonic()
        started = last
        validator = LiveRenderValidation(self.validation_timeout) if self.validate_render else None
        wait_timeout = 0
        while self.running:
            had_event = False
            if wait_timeout and sdl2.SDL_WaitEventTimeout(ctypes.byref(event), wait_timeout):
                had_event = event.type != self._wake_event_type
                self._process_event(event)
            while sdl2.SDL_PollEvent(event):
                had_event |= event.type != self._wake_event_type
                self._process_event(event)
            if not self.running:
                break
            self._process_keyboard_state()
            now = time.monotonic()
            delta = now - last
            last = now
            self.viewer.update(delta)
            if had_event or self.viewer.needs_redraw or now < self._focus_warmup_until:
                stats = self.viewer.draw()
                self._update_title()
                sdl2.SDL_GL_SwapWindow(self.window)
                if self.viewer.profiler is not None:
                    self.viewer.profiler.report()
                if validator is not None:
                    success, message = validator.observe(now - started, stats)
                    if message is not None:
                        if success:
                            print(message)
                            self.running = False
                        else:
                            raise RuntimeError(message)
            if validator is not None:
                timeout_message = validator.timeout_message(now - started)
                if timeout_message is not None:
                    raise RuntimeError(timeout_message)
            self._reap_child_viewers()
            wait_timeout = self._wait_timeout(time.monotonic())

    def _sync_viewport(self) -> None:
        width, height = ctypes.c_int(), ctypes.c_int()
        pixel_width, pixel_height = ctypes.c_int(), ctypes.c_int()
        sdl2.SDL_GetWindowSize(self.window, ctypes.byref(width), ctypes.byref(height))
        sdl2.SDL_GL_GetDrawableSize(self.window, ctypes.byref(pixel_width), ctypes.byref(pixel_height))
        self.viewer.set_viewport(width.value, height.value, pixel_width.value, pixel_height.value)

    def _process_keyboard_state(self) -> None:
        self._navigation_active = False
        if (self._selection_drag_active or getattr(self.viewer, "search_active", False)
                or getattr(self.viewer, "help_active", False)
                or getattr(self.viewer, "cache_info_active", False)
                or getattr(self.viewer, "image_details_active", False)):
            return
        numkeys = ctypes.c_int()
        keystate = sdl2.SDL_GetKeyboardState(ctypes.byref(numkeys))

        def pressed(key: int) -> bool:
            scancode = sdl2.SDL_GetScancodeFromKey(key)
            return bool(keystate[scancode])

        ctrl = self._ctrl_pressed()
        shift = self._shift_pressed()
        alt = pressed(sdl2.SDLK_LALT) or pressed(sdl2.SDLK_RALT)
        if alt:
            return

        pan_step = 48.0 if shift else (32.0 if ctrl else 16.0)
        zoom_factor = 1.21675 if shift else (1.108375 if ctrl else 1.036125)
        keyboard_selection_active = getattr(self.viewer, "keyboard_selection_active", False)
        moved = False

        if not keyboard_selection_active and pressed(sdl2.SDLK_LEFT):
            self.viewer.state.move(+pan_step, 0.0)
            moved = True
        if not keyboard_selection_active and pressed(sdl2.SDLK_RIGHT):
            self.viewer.state.move(-pan_step, 0.0)
            moved = True
        if not keyboard_selection_active and pressed(sdl2.SDLK_UP):
            self.viewer.state.move(0.0, +pan_step)
            moved = True
        if not keyboard_selection_active and pressed(sdl2.SDLK_DOWN):
            self.viewer.state.move(0.0, -pan_step)
            moved = True
        if not keyboard_selection_active and pressed(sdl2.SDLK_j):
            self.viewer.state.move(+pan_step, 0.0)
            moved = True
        if not keyboard_selection_active and pressed(sdl2.SDLK_l):
            self.viewer.state.move(-pan_step, 0.0)
            moved = True
        if not keyboard_selection_active and pressed(sdl2.SDLK_i):
            self.viewer.state.move(0.0, +pan_step)
            moved = True
        if not keyboard_selection_active and pressed(sdl2.SDLK_k):
            self.viewer.state.move(0.0, -pan_step)
            moved = True
        if pressed(sdl2.SDLK_w):
            self.viewer.state.zoom(zoom_factor, self.viewer.viewport_width / 2.0, self.viewer.viewport_height / 2.0)
            moved = True
        if pressed(sdl2.SDLK_s):
            self.viewer.state.zoom(1.0 / zoom_factor, self.viewer.viewport_width / 2.0, self.viewer.viewport_height / 2.0)
            moved = True

        if moved:
            self._navigation_active = True
            self.viewer.request_redraw()

    def _pan_by_keyboard_shortcut(self, sym: int, step: float = 48.0) -> bool:
        if sym in {sdl2.SDLK_LEFT, sdl2.SDLK_j}:
            self.viewer.state.move(+step, 0.0)
        elif sym in {sdl2.SDLK_RIGHT, sdl2.SDLK_l}:
            self.viewer.state.move(-step, 0.0)
        elif sym in {sdl2.SDLK_UP, sdl2.SDLK_i}:
            self.viewer.state.move(0.0, +step)
        elif sym in {sdl2.SDLK_DOWN, sdl2.SDLK_k}:
            self.viewer.state.move(0.0, -step)
        else:
            return False
        self.viewer.request_redraw()
        return True

    def _start_search(self, *, from_shortcut: bool = False) -> None:
        self.viewer.open_search()
        self._suppress_opening_search_text = from_shortcut
        self._search_left_button_down = False
        sdl2.SDL_StartTextInput()

    def _finish_search(self, *, clear: bool = False) -> None:
        self.viewer.close_search(clear=clear)
        self._suppress_opening_search_text = False
        self._search_left_button_down = False
        sdl2.SDL_StopTextInput()

    def _process_event(self, event: sdl2.SDL_Event) -> None:
        if self._wake_event_type is not None and event.type == self._wake_event_type:
            self._wake_pending.clear()
        elif event.type == sdl2.SDL_QUIT:
            self.running = False
        elif self._selection_drag_active and event.type in {
            sdl2.SDL_MOUSEMOTION, sdl2.SDL_MOUSEBUTTONDOWN, sdl2.SDL_MOUSEBUTTONUP,
            sdl2.SDL_MOUSEWHEEL, sdl2.SDL_KEYDOWN, sdl2.SDL_KEYUP,
        }:
            if event.type == sdl2.SDL_MOUSEMOTION:
                self.viewer.update_selection_drag(event.motion.x, event.motion.y)
            elif event.type == sdl2.SDL_MOUSEBUTTONUP and event.button.button == sdl2.SDL_BUTTON_LEFT:
                self._selection_drag_active = False
                self.viewer.finish_selection_drag(event.button.x, event.button.y)
            elif event.type == sdl2.SDL_KEYDOWN and event.key.keysym.sym == sdl2.SDLK_ESCAPE:
                self.viewer.cancel_selection_drag()
        elif (getattr(self.viewer, "help_active", False) or getattr(self.viewer, "cache_info_active", False)
              or getattr(self.viewer, "image_details_active", False)) and event.type in {
            sdl2.SDL_KEYDOWN, sdl2.SDL_KEYUP, sdl2.SDL_TEXTINPUT,
            sdl2.SDL_MOUSEWHEEL, sdl2.SDL_MOUSEBUTTONDOWN,
            sdl2.SDL_MOUSEBUTTONUP, sdl2.SDL_MOUSEMOTION,
        }:
            cache_info = getattr(self.viewer, "cache_info_active", False)
            image_details = getattr(self.viewer, "image_details_active", False)
            if image_details:
                toggle = self.viewer.toggle_image_details
                scroll = self.viewer.scroll_image_details
            else:
                toggle = self.viewer.toggle_cache_info if cache_info else self.viewer.toggle_help
                scroll = self.viewer.scroll_cache_info if cache_info else self.viewer.scroll_help
            if event.type == sdl2.SDL_KEYDOWN:
                sym = event.key.keysym.sym
                if sym == sdl2.SDLK_ESCAPE:
                    toggle()
                elif not getattr(event.key, "repeat", 0) and sym == sdl2.SDLK_h:
                    self.viewer.toggle_help()
                elif not getattr(event.key, "repeat", 0) and sym == sdl2.SDLK_0:
                    self.viewer.toggle_cache_info()
                elif (sym == sdl2.SDLK_d and not getattr(event.key, "repeat", 0)
                      and not event.key.keysym.mod & (sdl2.KMOD_SHIFT | sdl2.KMOD_CTRL)):
                    self.viewer.toggle_image_details()
                elif cache_info and sym == sdl2.SDLK_c and not getattr(event.key, "repeat", 0):
                    self.viewer.clear_all_caches()
                elif sym == sdl2.SDLK_UP:
                    scroll(-1)
                elif sym == sdl2.SDLK_DOWN:
                    scroll(1)
                elif sym == sdl2.SDLK_PAGEUP:
                    scroll(-8)
                elif sym == sdl2.SDLK_PAGEDOWN:
                    scroll(8)
            elif event.type == sdl2.SDL_MOUSEWHEEL:
                scroll(-3 * event.wheel.y)
            elif (image_details and event.type == sdl2.SDL_MOUSEBUTTONDOWN
                  and event.button.button == sdl2.SDL_BUTTON_LEFT):
                self.viewer.copy_image_detail(
                    event.button.x, event.button.y,
                    lambda value: sdl2.SDL_SetClipboardText(value.encode("utf-8", errors="replace")) == 0,
                )
        elif event.type == sdl2.SDL_TEXTINPUT and getattr(self.viewer, "search_active", False):
            raw = bytes(event.text.text)
            text = raw.split(b"\0", 1)[0].decode("utf-8", errors="ignore")
            if self._suppress_opening_search_text and text == "/":
                self._suppress_opening_search_text = False
                return
            self._suppress_opening_search_text = False
            self.viewer.append_search_text(text)
        elif event.type == sdl2.SDL_MOUSEWHEEL:
            if getattr(self.viewer, "search_active", False):
                return
            mouse_x, mouse_y = ctypes.c_int(), ctypes.c_int()
            sdl2.SDL_GetMouseState(mouse_x, mouse_y)
            wheel_zoom_factor = self._wheel_zoom_factor()
            factor = wheel_zoom_factor if event.wheel.y > 0 else (1.0 / wheel_zoom_factor)
            self.viewer.state.zoom(factor, mouse_x.value, mouse_y.value)
            self.viewer.request_redraw()
        elif event.type == sdl2.SDL_MOUSEBUTTONDOWN:
            self._double_click_pos = None
            if getattr(self.viewer, "search_active", False):
                if event.button.button == sdl2.SDL_BUTTON_LEFT:
                    self._search_left_button_down = True
                return
            if event.button.button == sdl2.SDL_BUTTON_LEFT:
                button = self.viewer.toolbar_button_at(event.button.x, event.button.y)
                if button is not None:
                    self.mouse_down_pos = None
                    self.middle_mouse_down_pos = None
                    if button == "Help":
                        self.viewer.toggle_help()
                    elif button == "Find":
                        self._start_search()
                    elif button == "Reset zoom":
                        self.viewer.zoom_to_workspace()
                elif self._ctrl_pressed() and self._shift_pressed():
                    self.mouse_down_pos = None
                    self.middle_mouse_down_pos = None
                    self._selection_drag_active = True
                    self.viewer.start_selection_drag(event.button.x, event.button.y)
                elif getattr(event.button, "clicks", 1) == 2:
                    self._double_click_pos = (event.button.x, event.button.y)
            elif event.button.button == sdl2.SDL_BUTTON_RIGHT:
                self.mouse_down_pos = (event.button.x, event.button.y)
            elif event.button.button == sdl2.SDL_BUTTON_MIDDLE:
                self.middle_mouse_down_pos = (event.button.x, event.button.y)
        elif event.type == sdl2.SDL_MOUSEMOTION:
            if getattr(self.viewer, "search_active", False):
                return
            left_drag = bool(event.motion.state & sdl2.SDL_BUTTON_LMASK)
            right_drag = bool(event.motion.state & sdl2.SDL_BUTTON_RMASK)
            middle_drag = bool(event.motion.state & sdl2.SDL_BUTTON_MMASK)
            if left_drag and self._double_click_pos is not None:
                x, y = self._double_click_pos
                if abs(event.motion.x - x) > 3 or abs(event.motion.y - y) > 3:
                    self._double_click_pos = None
            if middle_drag and self.middle_mouse_down_pos is not None:
                dx = event.motion.x - self.middle_mouse_down_pos[0]
                dy = event.motion.y - self.middle_mouse_down_pos[1]
                if abs(dx) > 3 or abs(dy) > 3:
                    self.middle_mouse_down_pos = None
            if left_drag or right_drag or middle_drag:
                drag_pan_factor = self._drag_pan_factor()
                if middle_drag:
                    drag_pan_factor = max(3.0, drag_pan_factor)
                if right_drag:
                    drag_pan_factor = max(2.0, drag_pan_factor)
                self.viewer.state.move(event.motion.xrel * drag_pan_factor, event.motion.yrel * drag_pan_factor)
                self.viewer.request_redraw()
        elif event.type == sdl2.SDL_MOUSEBUTTONUP:
            if event.button.button == sdl2.SDL_BUTTON_LEFT:
                down_pos = self._double_click_pos
                self._double_click_pos = None
                if self._search_left_button_down:
                    self._search_left_button_down = False
                    if getattr(self.viewer, "search_active", False):
                        self._finish_search()
                elif down_pos is not None and not getattr(self.viewer, "search_active", False):
                    x, y = down_pos
                    if abs(event.button.x - x) <= 3 and abs(event.button.y - y) <= 3:
                        self.viewer.zoom_to_image_at_screen(x, y)
                return
            if event.button.button == sdl2.SDL_BUTTON_MIDDLE:
                down_pos = self.middle_mouse_down_pos
                self.middle_mouse_down_pos = None
                if not getattr(self.viewer, "search_active", False) and down_pos is not None:
                    dx = event.button.x - down_pos[0]
                    dy = event.button.y - down_pos[1]
                    if abs(dx) <= 3 and abs(dy) <= 3:
                        self._open_selected_image_window()
                return
            if getattr(self.viewer, "search_active", False):
                return
            if event.button.button == sdl2.SDL_BUTTON_RIGHT and self.mouse_down_pos is not None:
                dx = event.button.x - self.mouse_down_pos[0]
                dy = event.button.y - self.mouse_down_pos[1]
                if abs(dx) <= 3 and abs(dy) <= 3:
                    self.viewer.select_at_screen(event.button.x, event.button.y, toggle=self._ctrl_pressed())
                self.mouse_down_pos = None
        elif event.type == sdl2.SDL_WINDOWEVENT:
            if event.window.event in {
                sdl2.SDL_WINDOWEVENT_SIZE_CHANGED,
                sdl2.SDL_WINDOWEVENT_MOVED,
                sdl2.SDL_WINDOWEVENT_DISPLAY_CHANGED,
                sdl2.SDL_WINDOWEVENT_RESTORED,
            }:
                self._sync_viewport()
            elif event.window.event == sdl2.SDL_WINDOWEVENT_FOCUS_GAINED:
                # Briefly resume rendering so the graphics driver can warm up
                # before interaction, then return to drawing only on demand.
                self._focus_warmup_until = time.monotonic() + FOCUS_WARMUP_SECONDS
                self.viewer.request_redraw()
            elif event.window.event in {
                sdl2.SDL_WINDOWEVENT_FOCUS_LOST,
                sdl2.SDL_WINDOWEVENT_MINIMIZED,
                sdl2.SDL_WINDOWEVENT_HIDDEN,
            }:
                self._focus_warmup_until = 0.0
                if self._selection_drag_active:
                    self._selection_drag_active = False
                    self.viewer.cancel_selection_drag()
        elif event.type == sdl2.SDL_KEYDOWN:
            sym = event.key.keysym.sym
            modifiers = event.key.keysym.mod
            if getattr(self.viewer, "search_active", False):
                if sym == sdl2.SDLK_ESCAPE:
                    self._finish_search(clear=True)
                elif sym == sdl2.SDLK_RETURN:
                    self._finish_search()
                elif sym == sdl2.SDLK_BACKSPACE:
                    self.viewer.backspace_search()
                elif sym == sdl2.SDLK_w and modifiers & sdl2.KMOD_CTRL:
                    self.viewer.delete_search_word()
                return
            quit_key = getattr(getattr(self.viewer, "options", None), "quit_key", None)
            ctrl = bool(modifiers & sdl2.KMOD_CTRL)
            shift = bool(modifiers & sdl2.KMOD_SHIFT)
            if sym == sdl2.SDLK_h:
                if not getattr(event.key, "repeat", 0):
                    self.mouse_down_pos = None
                    self.middle_mouse_down_pos = None
                    self.viewer.toggle_help()
            elif sym == sdl2.SDLK_0:
                if not getattr(event.key, "repeat", 0):
                    self.mouse_down_pos = None
                    self.middle_mouse_down_pos = None
                    self.viewer.toggle_cache_info()
            elif shift and not ctrl and sym == sdl2.SDLK_d:
                if not getattr(event.key, "repeat", 0):
                    self._duplicate_window()
            elif sym == sdl2.SDLK_d and not shift and not ctrl:
                if not getattr(event.key, "repeat", 0):
                    self.mouse_down_pos = None
                    self.middle_mouse_down_pos = None
                    self.viewer.toggle_image_details()
            elif ctrl and sym == sdl2.SDLK_e:
                self.viewer.toggle_keyboard_selection_mode()
            elif sym == sdl2.SDLK_SLASH:
                self._start_search(from_shortcut=True)
            elif getattr(self.viewer, "keyboard_selection_active", False):
                if shift and self._pan_by_keyboard_shortcut(sym):
                    pass
                elif sym in {sdl2.SDLK_LEFT, sdl2.SDLK_j}:
                    self.viewer.move_keyboard_selection(-1, 0)
                elif sym in {sdl2.SDLK_RIGHT, sdl2.SDLK_l}:
                    self.viewer.move_keyboard_selection(1, 0)
                elif sym in {sdl2.SDLK_UP, sdl2.SDLK_i}:
                    self.viewer.move_keyboard_selection(0, -1)
                elif sym in {sdl2.SDLK_DOWN, sdl2.SDLK_k}:
                    self.viewer.move_keyboard_selection(0, 1)
                elif sym == sdl2.SDLK_RETURN:
                    self.viewer.toggle_keyboard_selection_image()
                elif sym == sdl2.SDLK_n:
                    self.viewer.zoom_to_original()
                    self.viewer.request_redraw()
                elif sym == sdl2.SDLK_o:
                    self._open_selected_image_window()
            elif (quit_key is None and sym == sdl2.SDLK_ESCAPE) or quit_key_matches(quit_key, sym, modifiers):
                self.running = False
            elif sym == sdl2.SDLK_x:
                self.viewer.zoom_to_selection()
                self.viewer.request_redraw()
            elif sym == sdl2.SDLK_n:
                self.viewer.zoom_to_original()
                self.viewer.request_redraw()
            elif sym == sdl2.SDLK_o:
                self._open_selected_image_window()
            elif sym == sdl2.SDLK_b:
                shift = bool(event.key.keysym.mod & sdl2.KMOD_SHIFT)
                self.viewer.cycle_background(backwards=shift)
            elif sym == sdl2.SDLK_c:
                self.viewer.clear_all_caches()
            elif sym == sdl2.SDLK_F1:
                self.viewer.toggle_status()
            elif sym == sdl2.SDLK_F5:
                self.viewer.refresh_selection()
            elif sym == sdl2.SDLK_1:
                shift = bool(event.key.keysym.mod & sdl2.KMOD_SHIFT)
                self._current_sort = "name-reverse" if shift else "name"
                self.viewer.current_sort = self._current_sort
                self.viewer.workspace.sort_by_name(reverse=shift)
                self.viewer.workspace.layout_row(
                    spacing=40.0 * max(1, self.viewer.options.spacing),
                    max_per_row=self.viewer.options.images_per_row,
                    images=self.viewer.workspace.filtered_images() if self.viewer.has_active_filter() else None,
                )
                self.viewer.request_redraw()
            elif sym == sdl2.SDLK_2:
                shift = bool(event.key.keysym.mod & sdl2.KMOD_SHIFT)
                self._current_sort = "mtime-reverse" if shift else "mtime"
                self.viewer.current_sort = self._current_sort
                self.viewer.workspace.sort_by_mtime(reverse=shift)
                self.viewer.workspace.layout_row(
                    spacing=40.0 * max(1, self.viewer.options.spacing),
                    max_per_row=self.viewer.options.images_per_row,
                    images=self.viewer.workspace.filtered_images() if self.viewer.has_active_filter() else None,
                )
                self.viewer.request_redraw()
            elif sym == sdl2.SDLK_3:
                shift = bool(event.key.keysym.mod & sdl2.KMOD_SHIFT)
                self._current_sort = "url-reverse" if shift else "url"
                self.viewer.current_sort = self._current_sort
                self.viewer.workspace.sort_by_url(reverse=shift, case_insensitive=self.viewer.options.case_insensitive_sort)
                self.viewer.workspace.layout_row(
                    spacing=40.0 * max(1, self.viewer.options.spacing),
                    max_per_row=self.viewer.options.images_per_row,
                    images=self.viewer.workspace.filtered_images() if self.viewer.has_active_filter() else None,
                )
                self.viewer.request_redraw()
            elif sym == sdl2.SDLK_SPACE:
                self.viewer.print_visible_images()

    def _update_title(self) -> None:
        title = self.viewer.status_text() if self.viewer.show_status else self.viewer.options.title
        if title != self._last_title:
            sdl2.SDL_SetWindowTitle(self.window, title.encode("utf-8"))
            self._last_title = title
