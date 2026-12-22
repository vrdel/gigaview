from __future__ import annotations

from colorsys import hsv_to_rgb, rgb_to_hsv
from io import BytesIO
from functools import lru_cache
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Callable

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont
from OpenGL.GL import (
    GL_BLEND,
    GL_CLAMP_TO_EDGE,
    GL_COLOR_BUFFER_BIT,
    GL_LINEAR,
    GL_RED,
    GL_R8,
    GL_TEXTURE_SWIZZLE_G,
    GL_TEXTURE_SWIZZLE_B,
    GL_RGB,
    GL_RGBA,
    GL_TEXTURE_2D,
    GL_TEXTURE_MAG_FILTER,
    GL_TEXTURE_MIN_FILTER,
    GL_TEXTURE_WRAP_S,
    GL_TEXTURE_WRAP_T,
    GL_UNSIGNED_BYTE,
    GL_UNPACK_ALIGNMENT,
    glBindTexture,
    glBlendFunc,
    glClear,
    glClearColor,
    glDeleteTextures,
    glEnable,
    glGenTextures,
    GL_ONE_MINUS_SRC_ALPHA,
    GL_SRC_ALPHA,
    glTexImage2D,
    glTexParameteri,
    glViewport,
    glPixelStorei,
)

from .database_thread import DatabaseThread
from .image import Image, TileMemoryBudget
from .image_details import describe_image
from .memory import release_unused_memory
from .models import ViewerOptions
from .providers import DatabaseTileProvider
from .renderer import RectangleRenderer
from .render_profile import RenderProfiler
from .tile_textures import TileTexture, TileTextureArrays
from .viewer_state import ViewerState
from .workspace import Workspace

LABEL_FONT_SIZE = 14
SEARCH_FONT_SIZE = 16
LABEL_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
)
COPY_BUTTON_WIDTH = 44
COPY_BUTTON_GAP = 6
COPY_BUTTON_HEIGHT = 20


@lru_cache(maxsize=1)
def _load_icon_font() -> ImageFont.FreeTypeFont | None:
    for path in (
        "/usr/share/fonts/truetype/font-awesome/fontawesome-webfont.ttf",
        "/usr/share/fonts/opentype/font-awesome/FontAwesome.otf",
    ):
        try:
            return ImageFont.truetype(path, LABEL_FONT_SIZE)
        except OSError:
            continue
    return None

HELP_LINES = (
    "NAVIGATION AND MOUSE",
    "Mouse wheel: zoom around the cursor.",
    "Left drag: pan. Right drag: faster pan. Middle drag: fastest pan.",
    "Double left click an image: fit it to the viewport. Repeat to center the clicked spot at 1:1.",
    "A yellow border marks the focused image until you pan or zoom.",
    "Reset zoom (outward arrows): fit all images in the current view.",
    "Arrow keys or i / j / k / l: pan up / left / down / right.",
    "w / s: zoom in / out around the window center.",
    "Hold Ctrl for faster navigation; Shift for fastest navigation.",
    "x: fit selected images, or the workspace if none are selected.",
    "n: original size (1:1), centered on the focused or selected image.",
    "",
    "SELECTION",
    "Right click: select an image. Click it again to deselect it.",
    "Ctrl + right click: add or remove an image from the selection.",
    "Ctrl + Shift + left drag: select all images touching the rectangle. Esc cancels the drag.",
    "o or middle click: open selected images in a separate viewer.",
    "d: show details for selected images (or the keyboard-focused image).",
    "Shift + d: duplicate the full image set in a new viewer.",
    "F5: reload selected images.",
    "",
    "KEYBOARD SELECTION MODE",
    "Ctrl + e: enter / exit selection mode. Exiting clears the selection.",
    "Arrows or i / j / k / l: move the selection cursor.",
    "Enter: add or remove the focused image from the selection.",
    "Shift + arrows or Shift + i / j / k / l: pan the view.",
    "w / s, n, o, d, /, h and Shift + d also work in selection mode.",
    "Other editing, sorting and display shortcuts apply outside selection mode.",
    "",
    "FILENAME SEARCH",
    "/: open case-insensitive regex search (examples: cat|dog or \\.png$).",
    "Enter or left click anywhere: close the search box and keep the filter.",
    "Esc: close the search box and return to the full view.",
    "Backspace: delete one search character.",
    "Ctrl + w: delete the last search word.",
    "Selections are preserved across filters and returning to the full view.",
    "While typing a search, h is a search character; close the box for help.",
    "",
    "LAYOUT AND DISPLAY",
    "1 / 2 / 3: sort and arrange by name / modification time / full path.",
    "Shift + 1 / 2 / 3: reverse the corresponding sort order.",
    "b / Shift + b: next / previous background color.",
    "F1: toggle status in the window title.",
    "c: clear tile and texture caches; visible images reload.",
    "Unused heap memory is also released automatically after image jobs finish.",
    "Space: print visible image paths. 0: show cache and runtime usage.",
)


def _decode_texture_pixels(jpeg_bytes: bytes) -> tuple[np.ndarray, int, int, int]:
    with PILImage.open(BytesIO(jpeg_bytes)) as image:
        image.load()
        if image.mode not in {"L", "RGB", "RGBA"}:
            image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
        pixels = np.array(image, dtype=np.uint8)
        if pixels.ndim == 2:
            channels = 1
        else:
            channels = int(pixels.shape[2])
        return pixels, image.width, image.height, channels


@lru_cache(maxsize=16)
def _load_label_font(size: int = LABEL_FONT_SIZE) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for path in LABEL_FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


@lru_cache(maxsize=128)
def _measure_text(text: str, font_size: int) -> tuple[int, int]:
    left, top, right, bottom = _load_label_font(font_size).getbbox(text)
    return max(1, right - left), max(1, bottom - top)


@lru_cache(maxsize=16)
def _help_text_lines(width: int, quit_key: str) -> tuple[str, ...]:
    """Wrap using actual glyph widths; cache the layout across redraws."""
    return _wrapped_text_lines((*HELP_LINES, "", f"QUIT: {quit_key} (outside search and selection mode)."), width)


@lru_cache(maxsize=16)
def _wrapped_text_lines(paragraphs: tuple[str, ...], width: int, preserve_whitespace: bool = False) -> tuple[str, ...]:
    lines = []
    for paragraph in paragraphs:
        current = ""
        if preserve_whitespace:
            for character in paragraph:
                if character == "\n" or (current and _measure_text(current + character, LABEL_FONT_SIZE)[0] > width):
                    lines.append(current)
                    current = ""
                if character != "\n":
                    current += character
            lines.append(current)
            continue
        for word in paragraph.split():
            if current and _measure_text(current + " " + word, LABEL_FONT_SIZE)[0] > width:
                lines.append(current)
                current = ""
            if current:
                current += " " + word
            else:
                for character in word:
                    if current and _measure_text(current + character, LABEL_FONT_SIZE)[0] > width:
                        lines.append(current)
                        current = ""
                    current += character
        lines.append(current)
    return tuple(lines)


@lru_cache(maxsize=16)
def _image_details_rows(
    paragraphs: tuple[str, ...], width: int,
) -> tuple[tuple[str, tuple[str, str] | None], ...]:
    rows = []
    for paragraph in paragraphs:
        field, _, value = paragraph.partition(": ")
        copyable = field in {"Filename", "Full path"} or (field == "Resolved path" and Path(value).is_absolute())
        action = (field, value) if copyable and value and width >= 80 else None
        text_width = width - COPY_BUTTON_WIDTH - COPY_BUTTON_GAP if action else width
        for index, line in enumerate(_wrapped_text_lines((paragraph,), text_width, preserve_whitespace=True)):
            rows.append((line, action if index == 0 else None))
    return tuple(rows)


def configure_texture_upload_state() -> None:
    glPixelStorei(GL_UNPACK_ALIGNMENT, 1)
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE)
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE)


@dataclass(slots=True)
class TextureCache:
    textures: dict[tuple[str, int, int, int], int | TileTexture] = field(default_factory=dict)
    idle_frames: dict[tuple[str, int, int, int], int] = field(default_factory=dict)
    live_keys: set[tuple[str, int, int, int]] = field(default_factory=set)
    max_idle_frames: int = 120
    profiler: RenderProfiler | None = None
    arrays: TileTextureArrays | None = None
    max_bytes: int | None = None
    byte_sizes: dict[tuple[str, int, int, int], int] = field(default_factory=dict)
    flush_draws: Callable[[], None] | None = None

    @property
    def bytes_used(self) -> int:
        if self.arrays is not None:
            return self.arrays.allocated_bytes
        return sum(self.byte_sizes.values())

    def begin_frame(self) -> None:
        self.live_keys.clear()

    def get_cached(self, image: Image, scale: int, x: int, y: int) -> int | TileTexture | None:
        key = (image.url, scale, x, y)
        texture = self.textures.get(key)
        if texture is not None:
            if self.max_bytes is not None:
                self.textures.pop(key)
                self.textures[key] = texture
            self.live_keys.add(key)
            self.idle_frames[key] = 0
        return texture

    def get_or_create(self, image: Image, scale: int, x: int, y: int, jpeg_bytes: bytes) -> int | TileTexture:
        texture = self.get_cached(image, scale, x, y)
        if texture is not None:
            return texture
        key = (image.url, scale, x, y)
        upload_started = perf_counter() if self.profiler is not None else 0.0
        memory, width, height, channels = _decode_texture_pixels(jpeg_bytes)
        self._trim_to_budget(memory.nbytes, (width, height, channels))
        if self.arrays is not None:
            texture = self.arrays.upload(memory, width, height, channels)
        else:
            texture = int(glGenTextures(1))
            glBindTexture(GL_TEXTURE_2D, texture)
            configure_texture_upload_state()
            fmt = {1: GL_RED, 3: GL_RGB, 4: GL_RGBA}[channels]
            if channels == 1:
                # Core profiles replace luminance textures with a red channel swizzle.
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_SWIZZLE_G, GL_RED)
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_SWIZZLE_B, GL_RED)
            glTexImage2D(
                GL_TEXTURE_2D,
                0,
                GL_R8 if channels == 1 else fmt,
                width,
                height,
                0,
                fmt,
                GL_UNSIGNED_BYTE,
                memory,
            )
        if self.profiler is not None:
            self.profiler.record_upload(memory.nbytes, upload_started)
        self.textures[key] = texture
        self.byte_sizes[key] = memory.nbytes
        self.idle_frames[key] = 0
        self.live_keys.add(key)
        return texture

    def clear(self) -> None:
        if self.arrays is not None:
            self.arrays.clear()
        elif self.textures:
            glDeleteTextures(list(self.textures.values()))
        self.textures.clear()
        self.byte_sizes.clear()
        self.idle_frames.clear()
        self.live_keys.clear()

    def _evict(self, keys: list[tuple[str, int, int, int]], *, flush: bool = False) -> None:
        if not keys:
            return
        if flush and self.flush_draws is not None:
            self.flush_draws()
        if self.arrays is not None:
            for key in keys:
                self.arrays.release(self.textures[key])
        else:
            glDeleteTextures([self.textures[key] for key in keys])
        for key in keys:
            del self.textures[key]
            self.byte_sizes.pop(key, None)
            self.idle_frames.pop(key, None)
            self.live_keys.discard(key)

    def remove_image(self, image: Image) -> None:
        """Release this image's slots after the renderer has flushed its draws."""
        self._evict([key for key in self.textures if key[0] == image.url])

    def _trim_to_budget(self, extra_bytes: int = 0, shape: tuple[int, int, int] | None = None) -> None:
        if self.max_bytes is None:
            return
        # Keep every texture referenced this frame alive. A viewport larger
        # than the budget is a soft-limit exception, rather than a blank view.
        for key in list(self.textures):
            extra = (self.arrays.upload_allocation_bytes(*shape)
                     if self.arrays is not None and shape is not None else extra_bytes)
            if self.bytes_used + extra <= self.max_bytes:
                break
            if key not in self.live_keys:
                self._evict([key], flush=True)

    def end_frame(self) -> None:
        if self.max_bytes is not None:
            self._trim_to_budget()
            return
        expired: list[tuple[str, int, int, int]] = []
        for key in list(self.textures):
            if key in self.live_keys:
                self.idle_frames[key] = 0
            else:
                self.idle_frames[key] = self.idle_frames.get(key, 0) + 1
                if self.idle_frames[key] >= self.max_idle_frames:
                    expired.append(key)
        self._evict(expired)


@dataclass(slots=True)
class FrameRenderStats:
    visible_images: int = 0
    textured_tiles: int = 0
    placeholder_tiles: int = 0


@dataclass(slots=True)
class LabelTexture:
    texture_id: int
    width: int
    height: int


@dataclass(slots=True)
class SavedPlacement:
    x: float
    y: float
    scale: float
    target_x: float
    target_y: float
    target_scale: float


def overlay_label_text(path: str, max_chars: int = 48) -> str:
    name = Path(path).name or path
    if len(name) <= max_chars:
        return name
    return f"{name[:max_chars - 3]}..."


def build_label_rgba(text: str, padding_x: int = 6, padding_y: int = 4) -> tuple[np.ndarray, int, int]:
    font = _load_label_font()
    probe = PILImage.new("L", (1, 1), 0)
    probe_draw = ImageDraw.Draw(probe)
    left, top, right, bottom = probe_draw.textbbox((0, 0), text, font=font)
    text_width = max(1, right - left)
    text_height = max(1, bottom - top)
    width = text_width + padding_x * 2
    height = text_height + padding_y * 2
    mask_image = PILImage.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask_image)
    draw.text((padding_x - left, padding_y - top), text, fill=255, font=font)
    alpha = np.array(mask_image, dtype=np.uint8)
    alpha_max = int(alpha.max())
    if alpha_max and alpha_max < 255:
        alpha = np.clip((alpha.astype(np.uint16) * 255) // alpha_max, 0, 255).astype(np.uint8)
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[:, :, :3] = 255
    rgba[:, :, 3] = alpha
    return rgba, width, height


def filename_overlay_rect(
    screen_left: float,
    screen_top: float,
    screen_right: float,
    label_width: float,
    label_height: float,
    margin: float = 4.0,
) -> tuple[float, float, float, float] | None:
    available_width = screen_right - screen_left
    if available_width < 40.0:
        return None
    label_left = screen_left
    label_top = screen_top - label_height - margin
    label_right = min(screen_right, label_left + label_width)
    if label_right <= label_left:
        return None
    return label_left, label_top, label_right, label_top + label_height


def brighten_rgb(
    color: tuple[float, float, float, float],
    levels: int = 4,
    step: float = 1.0 / 16.0,
) -> tuple[float, float, float]:
    lift = levels * step
    return tuple(min(1.0, channel + lift) for channel in color[:3])


def darken_rgb(
    color: tuple[float, float, float, float],
    levels: int = 4,
    step: float = 1.0 / 16.0,
) -> tuple[float, float, float]:
    drop = levels * step
    return tuple(max(0.0, channel - drop) for channel in color[:3])


def shade_rgb(
    color: tuple[float, float, float, float],
    factor: float,
    floor: float = 0.06,
) -> tuple[float, float, float]:
    return tuple(max(floor, min(1.0, channel * factor)) for channel in color[:3])


class Viewer:
    CACHE_REFRESH_INTERVAL = 0.5
    CACHE_CHANGE_DEBOUNCE = 0.5

    def __init__(
        self,
        options: ViewerOptions,
        workspace: Workspace,
        db_thread: DatabaseThread | None,
        *,
        discover_cache_images: bool = False,
        discovery_patterns: tuple[re.Pattern[str], ...] = (),
    ) -> None:
        self.options = options
        self.workspace = workspace
        self.db_thread = db_thread
        self.current_sort = options.sort
        self.state = ViewerState()
        self._double_click_fit_image: Image | None = None
        self._zoom_focus: tuple[Image, tuple[float, float, float]] | None = None
        self._selection_drag: tuple[int, int, int, int] | None = None
        self.profiler = RenderProfiler() if options.profile_render else None
        self.cpu_cache_budget = (TileMemoryBudget(options.cpu_cache_mib * 1024 * 1024)
                                 if options.cpu_cache_mib is not None else None)
        self.texture_cache = TextureCache(
            profiler=self.profiler, arrays=TileTextureArrays(),
            max_bytes=options.gpu_cache_mib * 1024 * 1024 if options.gpu_cache_mib is not None else None,
            flush_draws=self._flush_texture_draws,
        )
        if self.cpu_cache_budget is not None:
            for image in workspace.images:
                image.set_memory_budget(self.cpu_cache_budget)
        self.renderer: RectangleRenderer | None = None
        self.label_textures: dict[str, LabelTexture] = {}
        self.overlay_textures: dict[str, tuple[str, int, LabelTexture]] = {}
        self.drawable_scale = 1.0
        self._drawable_scale_x = 1.0
        self._drawable_scale_y = 1.0
        self.background_colors = [
            (0.39, 0.39, 0.39, 1.0),
            (0.25, 0.25, 0.25, 1.0),
            (0.50, 0.50, 0.50, 1.0),
            (1.00, 1.00, 1.00, 1.0),
            (1.00, 0.00, 0.00, 1.0),
            (1.00, 1.00, 0.00, 1.0),
            (1.00, 0.00, 1.00, 1.0),
            (0.00, 1.00, 0.00, 1.0),
            (0.00, 1.00, 1.00, 1.0),
            (0.00, 0.00, 1.00, 1.0),
            (0.50, 0.00, 0.00, 1.0),
            (0.50, 0.50, 0.00, 1.0),
            (0.50, 0.00, 0.50, 1.0),
            (0.00, 0.50, 0.00, 1.0),
            (0.00, 0.50, 0.50, 1.0),
            (0.00, 0.00, 0.50, 1.0),
        ]
        if options.background_color is not None:
            self.background_colors = [options.background_color]
        self.background_index = 0
        self.needs_redraw = True
        self.viewport_width = options.width
        self.viewport_height = options.height
        self.show_status = True
        self.last_frame_stats = FrameRenderStats()
        self.search_active = False
        self.help_active = False
        self.help_scroll = 0
        self.image_details_active = False
        self.image_details_scroll = 0
        self._image_details_snapshot: tuple[str, ...] = ()
        self._image_details_copy_buttons: list[tuple[float, float, str, str]] = []
        self._image_details_feedback = ""
        self.cache_info_active = False
        self.cache_info_scroll = 0
        self._cache_info_elapsed = 0.0
        self._cache_info_snapshot: tuple[str, ...] | None = None
        self.search_query = ""
        self.search_saved_layout: dict[str, SavedPlacement] = {}
        self._search_layout_needs_relayout = False
        self.keyboard_selection_active = False
        self.keyboard_selection_index = 0
        self._cache_refresh_elapsed = 0.0
        self._cache_refresh_pending = False
        self._cache_version = getattr(db_thread, "initial_cache_version", 0)
        self._cache_change_elapsed: float | None = None
        self._cache_snapshots: dict[int, tuple[DatabaseTileProvider, bytes | None, int]] = {}
        self._discover_cache_images = discover_cache_images
        self._discovery_patterns = discovery_patterns
        self._known_cache_urls = {image.url for image in workspace.images}
        self._discovery_version: int | None = None

    def _flush_texture_draws(self) -> None:
        if self.renderer is not None:
            self.renderer.flush()

    def world_to_screen(self, x: float, y: float) -> tuple[float, float]:
        return (
            self.state.offset_x + x * self.state.scale,
            self.state.offset_y + y * self.state.scale,
        )

    def set_viewport(
        self, width: int, height: int,
        drawable_width: int | None = None, drawable_height: int | None = None,
    ) -> None:
        # Input, layout and shader coordinates stay in logical window units.
        self.viewport_width = max(1, width)
        self.viewport_height = max(1, height)
        self._image_details_copy_buttons.clear()
        pixel_width = max(1, width if drawable_width is None else drawable_width)
        pixel_height = max(1, height if drawable_height is None else drawable_height)
        self._drawable_scale_x = pixel_width / self.viewport_width
        self._drawable_scale_y = pixel_height / self.viewport_height
        self.drawable_scale = max(self._drawable_scale_x, self._drawable_scale_y)
        glViewport(0, 0, pixel_width, pixel_height)
        self.needs_redraw = True

    def zoom_home(self) -> None:
        self._reset_zoom_focus()
        self.state = ViewerState()
        self.needs_redraw = True

    def zoom_to_workspace(self) -> None:
        self._reset_zoom_focus()
        left, top, right, bottom = self.workspace.filtered_bounding_rect()
        self.state.zoom_to_rect(self.viewport_width, self.viewport_height, left, top, right, bottom)
        self.needs_redraw = True

    def zoom_to_selection(self) -> None:
        self._reset_zoom_focus()
        rect = self.workspace.filtered_selection_bounding_rect()
        if rect is None:
            self.zoom_to_workspace()
            return
        left, top, right, bottom = rect
        self.state.zoom_to_rect(self.viewport_width, self.viewport_height, left, top, right, bottom)
        self.needs_redraw = True

    def zoom_to_image_at_screen(self, x: float, y: float) -> None:
        world_x, world_y = self.state.screen_to_world(x, y)
        image = self.workspace.get_image_at(world_x, world_y)
        if image is None:
            return
        if image is self._double_click_fit_image:
            scale = 1.0 / (image.placement.scale * self.drawable_scale)
            self.state.target_scale = scale
            self.state.target_offset_x = self.viewport_width / 2 - world_x * scale
            self.state.target_offset_y = self.viewport_height / 2 - world_y * scale
            self.state.snap_to_target()
            self._double_click_fit_image = None
        else:
            self.state.zoom_to_rect(self.viewport_width, self.viewport_height, *image.rect())
            self._double_click_fit_image = image
        self._zoom_focus = (image, self._camera_target())
        self.request_redraw()

    def _camera_target(self) -> tuple[float, float, float]:
        return self.state.target_scale, self.state.target_offset_x, self.state.target_offset_y

    def _reset_zoom_focus(self) -> None:
        self._double_click_fit_image = None
        self._zoom_focus = None

    def zoom_to_original(self) -> None:
        images = self.workspace.filtered_images()
        selected = self.workspace.filtered_selected_images()
        focused = self.keyboard_selection_image()
        if focused is not None:
            image = focused
        elif selected:
            image = selected[0]
        elif images:
            image = images[0]
        else:
            return
        self._reset_zoom_focus()
        scale = 1.0 / image.placement.scale
        cx = image.placement.x
        cy = image.placement.y
        self.state.target_scale = scale
        self.state.target_offset_x = (self.viewport_width / 2.0) - cx * scale
        self.state.target_offset_y = (self.viewport_height / 2.0) - cy * scale
        self.needs_redraw = True

    def refresh_selection(self) -> None:
        refreshed = False
        for image in self.workspace.selected_images():
            self._invalidate_image_textures(image)
            if image.cache is not None:
                image.cache.clear()
            image.refresh()
            refreshed = True
        if refreshed:
            self.request_redraw()

    def _invalidate_image_textures(self, image: Image) -> None:
        # Instanced draws may still reference a shared array page or layer.
        if self.renderer is not None:
            self.renderer.flush()
        self.texture_cache.remove_image(image)

    def update(self, delta: float) -> None:
        processed = self.db_thread.poll_deliveries() if self.db_thread is not None else 0
        state_changed = self.state.update(delta)
        self.workspace.update(delta)
        images_changed = self.workspace.process_deliveries()
        self._poll_cache_updates(delta)
        if self.cache_info_active:
            self._cache_info_elapsed += delta
            if self._cache_info_elapsed >= 0.5:
                self._cache_info_elapsed %= 0.5
                if self.cache_info_lines() != self._cache_info_snapshot:
                    self.request_redraw()
        if processed or images_changed or state_changed or self.workspace.is_animated():
            self.needs_redraw = True

    def is_animating(self) -> bool:
        return self.workspace.is_animated() or (
            self.state.scale != self.state.target_scale
            or self.state.offset_x != self.state.target_offset_x
            or self.state.offset_y != self.state.target_offset_y
        )

    def _poll_cache_updates(self, delta: float) -> None:
        if self.db_thread is None:
            return
        self._cache_refresh_elapsed += delta
        if self._cache_change_elapsed is not None:
            self._cache_change_elapsed += delta
        if self._cache_refresh_elapsed < self.CACHE_REFRESH_INTERVAL:
            return
        self._cache_refresh_elapsed %= self.CACHE_REFRESH_INTERVAL

        visible = [
            image for image in self.workspace.images
            if image.visible and isinstance(image.provider, DatabaseTileProvider)
        ]
        monitored = visible
        if self.options.resort_on_change and self.current_sort in ("mtime", "mtime-reverse"):
            monitored = [
                image for image in self.workspace.images
                if isinstance(image.provider, DatabaseTileProvider)
            ]
        monitored += [image for image in self.workspace.images if image.provider is None and image.file_entry_requested]
        if (not monitored and not self._discover_cache_images) or self._cache_refresh_pending:
            return
        self._cache_refresh_pending = True

        def on_cache_version(version: int) -> None:
            self._cache_refresh_pending = False
            if version != self._cache_version:
                self._cache_version = version
                self._cache_change_elapsed = 0.0
                return
            # A hidden image can have missed a previous refresh. Track the
            # revision per provider so it is checked when it becomes visible.
            missing_baseline = any(
                (snapshot := self._cache_snapshots.get(id(image))) is None
                or snapshot[0] is not image.provider or snapshot[2] != version
                for image in monitored
            )
            missing_baseline |= self._discover_cache_images and self._discovery_version != version
            changes_settled = (
                self._cache_change_elapsed is not None
                and self._cache_change_elapsed >= self.CACHE_CHANGE_DEBOUNCE
            )
            if changes_settled or (missing_baseline and self._cache_change_elapsed is None):
                self._request_cache_snapshot(monitored)

        self.db_thread.request_cache_version(on_cache_version)

    def _request_cache_snapshot(self, images: list[Image]) -> None:
        if self.db_thread is None:
            return
        self._cache_refresh_pending = True
        expected_providers = {id(image): image.provider for image in images}
        expected_workspace = {id(image): image.provider for image in self.workspace.images}
        self._known_cache_urls.update(image.url for image in self.workspace.images)

        def on_cached_files(
            entries, signatures: dict[str, bytes], version: int | None,
            removed_urls: frozenset[str] = frozenset(),
        ) -> None:
            self._cache_refresh_pending = False
            if version is None or version != self._cache_version:
                if version is not None:
                    self._cache_version = version
                self._cache_change_elapsed = 0.0
                return
            removed = False
            if self._discover_cache_images and removed_urls:
                remaining = []
                removed_actual_urls = set()
                for image in self.workspace.images:
                    if (
                        image.url not in removed_urls
                        or id(image) not in expected_workspace
                        or image.provider is not expected_workspace[id(image)]
                    ):
                        remaining.append(image)
                        continue
                    if image.cache is not None:
                        image.cache.clear()
                    self._invalidate_image_textures(image)
                    self._cache_snapshots.pop(id(image), None)
                    self.search_saved_layout.pop(image.url, None)
                    removed_actual_urls.add(image.url)
                    removed = True
                self.workspace.images = remaining
                # Cache removals may be prepared again later. Keep URLs hidden
                # manually by the user in the known set, but allow these back.
                self._known_cache_urls.difference_update(removed_actual_urls)
            metadata_changed_any = False
            for image in images:
                if self._discover_cache_images and image.url in removed_urls:
                    continue
                expected_provider = expected_providers[id(image)]
                current_provider = image.provider
                entry = entries.get(image.url)
                if current_provider is not expected_provider:
                    continue
                previous = self._cache_snapshots.get(id(image))
                old_signature = previous[1] if previous is not None and previous[0] is expected_provider else None
                if entry is None:
                    if self._discover_cache_images and isinstance(current_provider, DatabaseTileProvider):
                        self._cache_snapshots[id(image)] = (current_provider, old_signature, version)
                    continue
                new_signature = signatures.get(image.url)
                metadata_changed = expected_provider is None or entry != expected_provider.entry
                tiles_changed = old_signature is not None and new_signature != old_signature
                # Without a baseline, an external write may already have
                # replaced tiles loaded before the first snapshot arrived.
                tiles_changed |= old_signature is None and version != self.db_thread.initial_cache_version
                self._cache_snapshots[id(image)] = (expected_provider, new_signature, version)
                if not metadata_changed and not tiles_changed:
                    continue
                metadata_changed_any = metadata_changed_any or metadata_changed
                if image.cache is not None:
                    image.cache.clear()
                image.set_provider(DatabaseTileProvider(self.db_thread, entry))
                self._cache_snapshots[id(image)] = (image.provider, new_signature, version)
                self._invalidate_image_textures(image)
                self.needs_redraw = True

            added = False
            was_empty = not self.workspace.images
            if self._discover_cache_images:
                self._discovery_version = version
                for url, entry in entries.items():
                    if url in self._known_cache_urls:
                        continue
                    self._known_cache_urls.add(url)
                    image = Image(url)
                    image.set_provider(DatabaseTileProvider(self.db_thread, entry))
                    self.workspace.add_image(image)
                    self._cache_snapshots[id(image)] = (image.provider, signatures.get(url), version)
                    added = True

            resort = (
                metadata_changed_any
                and self.options.resort_on_change
                and self.current_sort in ("mtime", "mtime-reverse")
            )
            if added or removed or resort:
                if self.current_sort in ("mtime", "mtime-reverse"):
                    self.workspace.sort_by_mtime(reverse=self.current_sort == "mtime-reverse")
                elif added and self.current_sort in ("name", "name-reverse"):
                    self.workspace.sort_by_name(reverse=self.current_sort == "name-reverse")
                elif added and self.current_sort in ("url", "url-reverse"):
                    self.workspace.sort_by_url(
                        reverse=self.current_sort == "url-reverse", case_insensitive=self.options.case_insensitive_sort,
                    )
                if self.has_active_filter():
                    self._search_layout_needs_relayout = True
                self.workspace.layout_row(
                    spacing=40.0 * max(1, self.options.spacing),
                    max_per_row=self.options.images_per_row,
                    images=self.workspace.filtered_images() if self.has_active_filter() else None,
                )
                self.request_redraw()
                if was_empty and self.workspace.filtered_images():
                    self.workspace.update(1.0)
                    self.zoom_to_workspace()

            self._cache_change_elapsed = None

        urls = tuple(dict.fromkeys(image.url for image in images))
        if self._discover_cache_images:
            self.db_thread.request_cached_files(
                urls, on_cached_files, known_urls=frozenset(self._known_cache_urls), patterns=self._discovery_patterns,
                workspace_urls=tuple(dict.fromkeys(image.url for image in self.workspace.images)),
                workspace_entries=tuple(
                    image.provider.entry for image in self.workspace.images
                    if isinstance(image.provider, DatabaseTileProvider)
                ),
            )
        else:
            self.db_thread.request_cached_files(urls, on_cached_files)

    def draw(self) -> FrameRenderStats:
        if self.renderer is None:
            self.renderer = RectangleRenderer(self.profiler, batch_solids=True)
        if self.profiler is not None:
            self.profiler.begin_frame()
        try:
            return self._draw_frame()
        finally:
            self.renderer.end_frame()
            if self.profiler is not None:
                self.profiler.end_frame()

    def _draw_frame(self) -> FrameRenderStats:
        stats = FrameRenderStats()
        self.texture_cache.begin_frame()
        glClearColor(*self.background_colors[self.background_index])
        glClear(GL_COLOR_BUFFER_BIT)
        self.renderer.begin_frame(self.viewport_width, self.viewport_height)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
        clip = self.state.world_rect(self.viewport_width, self.viewport_height)
        active_images = self.workspace.filtered_images()
        active_ids = {id(image) for image in active_images}
        for image in self.workspace.images:
            if id(image) not in active_ids and image.visible:
                image.on_leave_screen()
        for image in active_images:
            if not image.overlaps(clip):
                if image.visible:
                    image.on_leave_screen()
                continue
            stats.visible_images += 1
            if not image.visible:
                image.on_enter_screen()
            self._draw_image(image, stats)
        if self._zoom_focus is not None:
            image, target = self._zoom_focus
            if id(image) in active_ids and target == self._camera_target():
                self._draw_zoom_focus(image)
            else:
                self._zoom_focus = None
        if self._selection_drag is not None:
            left, top, right, bottom = self._selection_drag_rect(self._selection_drag)
            self._draw_tinted_rect(left, top, right, bottom, (0.25, 0.60, 1.0, 0.22))
            self._draw_outline(left, top, right, bottom, (0.50, 0.75, 1.0))
        if self.search_active:
            self._draw_overlay(self._draw_search_overlay)
        elif self.workspace.has_active_search():
            self._draw_overlay(self._draw_search_filter_badge)
        if self.keyboard_selection_active:
            self._draw_overlay(self._draw_keyboard_selection_badge)
        if self.help_active:
            self._draw_overlay(self._draw_help_overlay)
        elif self.cache_info_active:
            self._draw_overlay(self._draw_cache_info_overlay)
        elif self.image_details_active:
            self._draw_overlay(self._draw_image_details_overlay)
        elif not self.search_active:
            self._draw_overlay(self._draw_toolbar)
        self.renderer.flush()
        self.texture_cache.end_frame()
        self.needs_redraw = False
        self.last_frame_stats = stats
        return stats

    def request_redraw(self) -> None:
        self.needs_redraw = True

    def placeholder_color(self) -> tuple[float, float, float]:
        return shade_rgb(self.background_colors[self.background_index], 0.85, floor=0.0)

    def selection_outline_color(self) -> tuple[float, float, float]:
        if self.options.selection_border_color is not None:
            return self.options.selection_border_color[:3]
        return brighten_rgb(
            self.background_colors[self.background_index],
            levels=4,
        )

    def keyboard_selection_outline_color(self) -> tuple[float, float, float]:
        return shade_rgb(self.selection_outline_color() + (1.0,), 0.55, floor=0.0)

    def search_panel_color(self) -> tuple[float, float, float]:
        return brighten_rgb(
            self.background_colors[self.background_index],
            levels=2,
        )

    def search_query_box_color(self) -> tuple[float, float, float]:
        return shade_rgb(self.background_colors[self.background_index], 0.35)

    def toggle_status(self) -> None:
        self.show_status = not self.show_status
        self.request_redraw()

    def toggle_help(self) -> None:
        self.help_active = not self.help_active
        if self.help_active:
            self.cache_info_active = False
            self.image_details_active = False
        self.help_scroll = 0
        self.request_redraw()

    def toggle_cache_info(self) -> None:
        self.cache_info_active = not self.cache_info_active
        if self.cache_info_active:
            self.help_active = False
            self.image_details_active = False
        self.cache_info_scroll = 0
        self._cache_info_elapsed = 0.0
        self._cache_info_snapshot = None
        self.request_redraw()

    def toggle_image_details(self) -> None:
        self.image_details_active = not self.image_details_active
        if self.image_details_active:
            self.help_active = False
            self.cache_info_active = False
            self._image_details_snapshot = self.image_details_lines()
        self.image_details_scroll = 0
        self._image_details_copy_buttons.clear()
        self._image_details_feedback = ""
        self.request_redraw()

    def scroll_image_details(self, lines: int) -> None:
        self.image_details_scroll = max(0, self.image_details_scroll + lines)
        self._image_details_copy_buttons.clear()
        self._image_details_feedback = ""
        self.request_redraw()

    def copy_image_detail(self, x: int, y: int, copy_text: Callable[[str], bool]) -> None:
        if not self.image_details_active:
            return
        for left, top, field, value in self._image_details_copy_buttons:
            if left <= x < left + COPY_BUTTON_WIDTH and top <= y < top + COPY_BUTTON_HEIGHT:
                self._image_details_feedback = (
                    f"Copied {field.lower()}" if copy_text(value) else "Could not copy to clipboard"
                )
                self.request_redraw()
                return

    def image_details_lines(self) -> tuple[str, ...]:
        selected = self.workspace.filtered_selected_images() or self.workspace.selected_images()
        if not selected:
            focused = self.keyboard_selection_image()
            if focused is not None:
                selected = [focused]
        if not selected:
            return ("No image selected.", "Right click an image, or use Ctrl+e and Enter to select one.")
        lines = []
        for number, image in enumerate(selected, 1):
            if lines:
                lines.append("")
            if len(selected) > 1:
                lines.append(f"IMAGE {number} OF {len(selected)}")
            entry = getattr(image.provider, "entry", None)
            lines.extend(describe_image(
                image.source_path or image.url,
                cached_size=entry.size if entry is not None else None,
                cached_format=entry.image_format if entry is not None else None,
            ))
        return tuple(lines)

    def scroll_cache_info(self, lines: int) -> None:
        self.cache_info_scroll = max(0, self.cache_info_scroll + lines)
        self.request_redraw()

    def cache_info_lines(self) -> tuple[str, ...]:
        caches = [image.cache for image in self.workspace.images if image.cache is not None]
        cpu_tiles = sum(len(cache.tiles) for cache in caches)
        cpu_bytes = (self.cpu_cache_budget.bytes_used if self.cpu_cache_budget is not None else
                     sum(len(tile.jpeg_bytes) for cache in caches for tile in cache.tiles.values()))
        cpu_policy = (f"{self.options.cpu_cache_mib} MiB shared LRU budget"
                      if self.cpu_cache_budget is not None else "192 tiles/image; nearby zoom levels")
        textures = self.texture_cache
        gpu_policy = (f"{self.options.gpu_cache_mib} MiB target (current-frame textures protected)"
                      if textures.max_bytes is not None else f"expiry after {textures.max_idle_frames} unused rendered frames")
        arrays = textures.arrays
        pages = list(arrays.pages.values()) if arrays is not None else []
        layers = sum(page.capacity for page in pages)
        occupied = sum(len(page.used) for page in pages)
        payload_bytes = sum(textures.byte_sizes.values())
        clip = self.state.world_rect(self.viewport_width, self.viewport_height)
        mib = 1024 * 1024
        return (
            "CPU TILE CACHE (compressed payloads)",
            f"Usage: {cpu_bytes / mib:.2f} MiB ({cpu_bytes:,} bytes) | Tiles: {cpu_tiles:,}",
            f"Policy: {cpu_policy}",
            f"Images with cached tiles: {sum(bool(cache.tiles) for cache in caches):,} / {len(self.workspace.images):,}",
            f"Pending tile requests: {sum(len(cache.handles) for cache in caches):,}",
            f"Queued tile deliveries: {sum(cache.queue.qsize() for cache in caches) + sum(image.tile_queue.qsize() for image in self.workspace.images):,}",
            "",
            "GPU TILE CACHE (estimated allocations)",
            f"Allocated: {textures.bytes_used / mib:.2f} MiB ({textures.bytes_used:,} bytes)",
            f"Tile payloads: {payload_bytes / mib:.2f} MiB | Array slack: {max(0, textures.bytes_used - payload_bytes) / mib:.2f} MiB",
            f"Textures: {len(textures.textures):,} | Used this frame: {len(textures.live_keys):,}",
            f"Array pages: {len(pages):,} | Layers used / allocated: {occupied:,} / {layers:,}",
            f"Policy: {gpu_policy}",
            "",
            "WORKSPACE",
            f"Images: {len(self.workspace.images):,} | Matching search: {len(self.workspace.filtered_images()):,}",
            f"Visible: {len(self.workspace.visible_images(clip)):,} | Selected: {len(self.workspace.filtered_selected_images()):,}",
            f"Zoom: {self.state.scale:.3f} | Offset: ({self.state.offset_x:.1f}, {self.state.offset_y:.1f})",
            "",
            "Figures exclude decoder buffers, pending payloads, Python objects, text textures, SQLite and driver overhead.",
            "Budgets are per window. Active GPU allocations can exceed the target.",
        )

    def scroll_help(self, lines: int) -> None:
        self.help_scroll = max(0, self.help_scroll + lines)
        self.request_redraw()

    def cycle_background(self, backwards: bool = False) -> None:
        if backwards:
            self.background_index = (self.background_index - 1) % len(self.background_colors)
        else:
            self.background_index = (self.background_index + 1) % len(self.background_colors)
        self.request_redraw()

    def status_text(self) -> str:
        filtered = self.workspace.filtered_images()
        selected = len(self.workspace.filtered_selected_images())
        visible = sum(1 for image in filtered if image.visible)
        textures = len(self.texture_cache.textures)
        parts = [
            f"{self.options.title} | "
            f"zoom={self.state.scale:.2f} "
            f"images={len(self.workspace.images)} "
            f"selected={selected} "
            f"visible={visible} "
            f"textures={textures}"
        ]
        if self.workspace.has_active_search():
            parts.append(f" {self.search_filter_text()}")
        return "".join(parts)

    def search_filter_text(self) -> str:
        text = f'filtered={len(self.workspace.filtered_images())} search="{self.search_query}"'
        if self.workspace.search_error:
            text += f" invalid regex: {self.workspace.search_error}"
        return text

    def _clear_text_textures(self) -> None:
        textures = [label.texture_id for label in self.label_textures.values()]
        textures.extend(label.texture_id for _, _, label in self.overlay_textures.values())
        if textures:
            glDeleteTextures(textures)
        self.label_textures.clear()
        self.overlay_textures.clear()

    def release_gl_resources(self) -> None:
        """Release context-owned objects before SDL destroys the context."""
        try:
            if self.profiler is not None:
                self.profiler.report(force=True)
        finally:
            if self.profiler is not None:
                self.profiler.close()
            self.texture_cache.clear()
            self._clear_text_textures()
            if self.renderer is not None:
                self.renderer.close()
                self.renderer = None

    def clear_all_caches(self) -> None:
        for image in self.workspace.images:
            if image.cache is not None:
                image.cache.clear()
            image.visible = False
        self.texture_cache.clear()
        self._clear_text_textures()
        release_unused_memory()
        self.request_redraw()

    def print_visible_images(self) -> None:
        clip = self.state.world_rect(self.viewport_width, self.viewport_height)
        for image in self.workspace.visible_images(clip):
            print(image.url)

    def print_info(self) -> None:
        clip = self.state.world_rect(self.viewport_width, self.viewport_height)
        visible = self.workspace.visible_images(clip)
        print("Workspace Info:")
        print(f"  images: {len(self.workspace.images)}")
        print(f"  selected: {len(self.workspace.filtered_selected_images())}")
        print(f"  visible: {len(visible)}")
        print(f"  zoom: {self.state.scale:.3f}")
        print(f"  offset: ({self.state.offset_x:.1f}, {self.state.offset_y:.1f})")
        print(f"  textures: {len(self.texture_cache.textures)}")
        if self.cpu_cache_budget is not None:
            print(f"  cpu_tile_cache_bytes: {self.cpu_cache_budget.bytes_used} / {self.cpu_cache_budget.max_bytes}")
        if self.texture_cache.max_bytes is not None:
            print(f"  gpu_tile_cache_bytes: {self.texture_cache.bytes_used} / {self.texture_cache.max_bytes}")
        if self.workspace.has_active_search():
            print(f'  search: "{self.search_query}"')
            print(f"  filtered: {len(self.workspace.filtered_images())}")

    def toggle_keyboard_selection_mode(self) -> None:
        if self.keyboard_selection_active:
            self.keyboard_selection_active = False
            self.keyboard_selection_index = 0
            self.workspace.clear_selection()
            self.request_redraw()
            return
        images = self.workspace.filtered_images()
        if not images:
            return
        selected = self.workspace.filtered_selected_images()
        self.keyboard_selection_index = images.index(selected[0]) if selected else 0
        self.keyboard_selection_active = True
        self.request_redraw()

    def keyboard_selection_image(self) -> Image | None:
        if not self.keyboard_selection_active:
            return None
        images = self.workspace.filtered_images()
        if not images:
            return None
        self.keyboard_selection_index = max(0, min(self.keyboard_selection_index, len(images) - 1))
        return images[self.keyboard_selection_index]

    def _keyboard_selection_rows(self, images: list[Image]) -> list[list[int]]:
        rows: list[tuple[float, float, list[int]]] = []
        for index in sorted(range(len(images)), key=lambda i: (images[i].rect()[1], images[i].placement.x)):
            _, top, _, bottom = images[index].rect()
            for row_index, (row_top, row_bottom, row_indices) in enumerate(rows):
                if not (bottom < row_top or top > row_bottom):
                    row_indices.append(index)
                    rows[row_index] = (min(row_top, top), max(row_bottom, bottom), row_indices)
                    break
            else:
                rows.append((top, bottom, [index]))
        return [
            sorted(row_indices, key=lambda i: (images[i].rect()[0], images[i].placement.x))
            for _, _, row_indices in rows
        ]

    def _move_keyboard_selection_horizontally(self, dx: int, images: list[Image]) -> bool:
        rows = self._keyboard_selection_rows(images)
        for row_number, row in enumerate(rows):
            if self.keyboard_selection_index not in row:
                continue
            position = row.index(self.keyboard_selection_index)
            if dx > 0:
                if position + 1 < len(row):
                    self.keyboard_selection_index = row[position + 1]
                    return True
                if row_number + 1 < len(rows) and rows[row_number + 1]:
                    self.keyboard_selection_index = rows[row_number + 1][0]
                    return True
                return False
            if position > 0:
                self.keyboard_selection_index = row[position - 1]
                return True
            if row_number > 0 and rows[row_number - 1]:
                self.keyboard_selection_index = rows[row_number - 1][-1]
                return True
            return False
        return False

    def move_keyboard_selection(self, dx: int, dy: int) -> None:
        images = self.workspace.filtered_images()
        if not self.keyboard_selection_active or not images:
            return
        self.keyboard_selection_index = max(0, min(self.keyboard_selection_index, len(images) - 1))
        if dx and self._move_keyboard_selection_horizontally(dx, images):
            self.request_redraw()
            return
        if dx:
            return
        current = images[self.keyboard_selection_index]
        current_x, current_y = current.placement.x, current.placement.y
        current_left, current_top, current_right, current_bottom = current.rect()
        candidates: list[tuple[int, float, float, int]] = []
        for index, image in enumerate(images):
            if index == self.keyboard_selection_index:
                continue
            delta_x = image.placement.x - current_x
            delta_y = image.placement.y - current_y
            if dx < 0 and delta_x >= -1e-6:
                continue
            if dx > 0 and delta_x <= 1e-6:
                continue
            if dy < 0 and delta_y >= -1e-6:
                continue
            if dy > 0 and delta_y <= 1e-6:
                continue
            left, top, right, bottom = image.rect()
            if dx:
                same_line = not (bottom < current_top or top > current_bottom)
            else:
                same_line = not (right < current_left or left > current_right)
            primary = abs(delta_x) if dx else abs(delta_y)
            secondary = abs(delta_y) if dx else abs(delta_x)
            candidates.append((0 if same_line else 1, primary, secondary, index))
        if not candidates:
            return
        _, _, _, self.keyboard_selection_index = min(candidates)
        self.request_redraw()

    def toggle_keyboard_selection_image(self) -> None:
        image = self.keyboard_selection_image()
        if image is None:
            return
        image.selected = not image.selected
        self.request_redraw()

    def _get_label_texture(self, text: str) -> LabelTexture:
        label = self.label_textures.get(text)
        if label is not None:
            return label
        upload_started = perf_counter() if self.profiler is not None else 0.0
        texture = int(glGenTextures(1))
        glBindTexture(GL_TEXTURE_2D, texture)
        configure_texture_upload_state()
        rgba, width, height = build_label_rgba(text)
        glTexImage2D(
            GL_TEXTURE_2D,
            0,
            GL_RGBA,
            width,
            height,
            0,
            GL_RGBA,
            GL_UNSIGNED_BYTE,
            rgba,
        )
        if self.profiler is not None:
            self.profiler.record_upload(rgba.nbytes, upload_started)
        label = LabelTexture(texture, width, height)
        self.label_textures[text] = label
        return label

    def _get_overlay_texture(
        self, slot: str, text: str, font_size: int, *, font: ImageFont.FreeTypeFont | None = None,
    ) -> LabelTexture:
        # One entry per UI element bounds GPU memory while a query is edited.
        cached = self.overlay_textures.get(slot)
        if cached is not None and cached[:2] == (text, font_size):
            return cached[2]
        font_option = {"font": font} if font is not None else {}
        label = self._create_text_texture(text, padding_x=0, padding_y=0, font_size=font_size, **font_option)
        if cached is not None:
            glDeleteTextures([cached[2].texture_id])
        self.overlay_textures[slot] = (text, font_size, label)
        return label

    def _create_text_texture(
        self,
        text: str,
        padding_x: int = 6,
        padding_y: int = 4,
        font_size: int = LABEL_FONT_SIZE,
        font: ImageFont.FreeTypeFont | None = None,
    ) -> LabelTexture:
        font = font or _load_label_font(font_size)
        probe = PILImage.new("L", (1, 1), 0)
        probe_draw = ImageDraw.Draw(probe)
        left, top, right, bottom = probe_draw.textbbox((0, 0), text, font=font)
        text_width = max(1, right - left)
        text_height = max(1, bottom - top)
        width = text_width + padding_x * 2
        height = text_height + padding_y * 2
        mask_image = PILImage.new("L", (width, height), 0)
        draw = ImageDraw.Draw(mask_image)
        draw.text((padding_x - left, padding_y - top), text, fill=255, font=font)
        return self._upload_overlay_mask(mask_image)

    def _upload_overlay_mask(self, mask_image: PILImage.Image) -> LabelTexture:
        upload_started = perf_counter() if self.profiler is not None else 0.0
        texture = int(glGenTextures(1))
        glBindTexture(GL_TEXTURE_2D, texture)
        configure_texture_upload_state()
        width, height = mask_image.size
        alpha = np.array(mask_image, dtype=np.uint8)
        alpha_max = int(alpha.max())
        if alpha_max and alpha_max < 255:
            alpha = np.clip((alpha.astype(np.uint16) * 255) // alpha_max, 0, 255).astype(np.uint8)
        rgba = np.zeros((height, width, 4), dtype=np.uint8)
        rgba[:, :, :3] = 255
        rgba[:, :, 3] = alpha
        glTexImage2D(
            GL_TEXTURE_2D,
            0,
            GL_RGBA,
            width,
            height,
            0,
            GL_RGBA,
            GL_UNSIGNED_BYTE,
            rgba,
        )
        if self.profiler is not None:
            self.profiler.record_upload(rgba.nbytes, upload_started)
        return LabelTexture(texture, width, height)

    def _draw_solid_rect(self, left: float, top: float, right: float, bottom: float, color: tuple[float, float, float]) -> None:
        self.renderer.draw(left, top, right, bottom, color=(*color, 1.0))

    def _draw_tinted_rect(
        self,
        left: float,
        top: float,
        right: float,
        bottom: float,
        color: tuple[float, float, float, float],
    ) -> None:
        self.renderer.draw(left, top, right, bottom, color=color)

    def _draw_overlay(self, draw, *args) -> None:
        started = perf_counter() if self.profiler is not None else 0.0
        draw(*args)
        if self.profiler is not None:
            self.profiler.totals.overlay_cpu_ms += (perf_counter() - started) * 1000

    def _draw_filename_overlay(self, image: Image) -> None:
        left, top, right, _ = image.rect()
        screen_left, screen_top = self.world_to_screen(left, top)
        screen_right, _ = self.world_to_screen(right, top)
        label = self._get_label_texture(overlay_label_text(image.url))
        rect = filename_overlay_rect(screen_left, screen_top, screen_right, label.width, label.height)
        if rect is None:
            return
        label_left, label_top, label_right, label_bottom = rect
        self._draw_solid_rect(label_left, label_top, label_right, label_bottom, (0.0, 0.0, 0.0))
        u1 = (label_right - label_left) / label.width
        self._draw_textured_rect(label.texture_id, label_left, label_top, label_right, label_bottom, 0.0, 0.0, u1, 1.0)

    def _draw_text_panel(
        self, slot: str, title_text: str, hint_text: str,
        lines_for_width: Callable[[int], tuple[str, ...]], scroll: int,
        draw_row_action: Callable[[int, float, float], None] | None = None,
    ) -> int:
        margin = min(16.0, self.viewport_width / 8.0, self.viewport_height / 8.0)
        width = min(960.0, self.viewport_width - margin * 2)
        pad = min(20.0, width / 10.0)
        lines = lines_for_width(max(1, int(width - pad * 2)))
        height = min(self.viewport_height - margin * 2, 104.0 + len(lines) * 22.0)
        rows = max(1, int((height - 104.0) / 22.0))
        scroll = min(scroll, max(0, len(lines) - rows))
        left = (self.viewport_width - width) / 2.0
        top = (self.viewport_height - height) / 2.0
        self._draw_tinted_rect(0.0, 0.0, self.viewport_width, self.viewport_height, (0.0, 0.0, 0.0, 0.65))
        panel = shade_rgb(self.background_colors[self.background_index], 0.35, floor=0.04)
        self._draw_solid_rect(left, top, left + width, top + height, panel)
        title = self._get_overlay_texture(f"{slot}_title", title_text, SEARCH_FONT_SIZE)
        self._draw_text_label(title, left + pad, top + 14.0)
        hint = self._get_overlay_texture(f"{slot}_hint", hint_text, LABEL_FONT_SIZE)
        self._draw_text_label(hint, left + pad, top + 42.0)
        for row, line in enumerate(lines[scroll:scroll + rows]):
            if line:
                label = self._get_overlay_texture(f"{slot}_row_{row}", line, LABEL_FONT_SIZE)
                row_top = top + 76.0 + row * 22.0
                self._draw_text_label(label, left + pad, row_top)
                if draw_row_action is not None:
                    draw_row_action(scroll + row, left + pad + label.width, row_top)
        end = min(scroll + rows, len(lines))
        footer = self._get_overlay_texture(f"{slot}_footer", f"Lines {scroll + 1}-{end} of {len(lines)} | PgUp / PgDn", LABEL_FONT_SIZE)
        self._draw_text_label(footer, left + pad, top + height - 22.0)

        return scroll

    def _draw_help_overlay(self) -> None:
        quit_key = self.options.quit_key or "Esc"
        self.help_scroll = self._draw_text_panel(
            "help", "Viewer controls", "h / Esc: close | Wheel / arrows: scroll",
            lambda width: _help_text_lines(width, quit_key), self.help_scroll,
        )

    def _draw_cache_info_overlay(self) -> None:
        lines = self.cache_info_lines()
        self._cache_info_snapshot = lines
        self.cache_info_scroll = self._draw_text_panel(
            "cache_info", "Cache and runtime usage", "0 / Esc: close | Wheel / arrows: scroll",
            lambda width: _wrapped_text_lines(lines, width), self.cache_info_scroll,
        )

    def _draw_image_details_overlay(self) -> None:
        self._image_details_copy_buttons.clear()
        rows = ()

        def lines_for_width(width: int) -> tuple[str, ...]:
            nonlocal rows
            rows = _image_details_rows(self._image_details_snapshot, width)
            return tuple(line for line, _ in rows)

        def draw_copy_button(index: int, text_right: float, y: float) -> None:
            action = rows[index][1]
            if action is None:
                return
            x = text_right + COPY_BUTTON_GAP
            top = y - 3
            font = _load_icon_font()
            label = self._get_overlay_texture(
                "image_details_copy", "\uf0c5" if font else "Copy", LABEL_FONT_SIZE, font=font,
            )
            self._draw_solid_rect(x, top, x + COPY_BUTTON_WIDTH, top + COPY_BUTTON_HEIGHT, (0.25, 0.29, 0.35))
            self._draw_text_label(label, x + (COPY_BUTTON_WIDTH - label.width) / 2,
                                  top + (COPY_BUTTON_HEIGHT - label.height) / 2)
            self._image_details_copy_buttons.append((x, top, *action))

        self.image_details_scroll = self._draw_text_panel(
            "image_details", "Selected image details",
            self._image_details_feedback or "d / Esc: close | Wheel / arrows: scroll",
            lines_for_width, self.image_details_scroll, draw_copy_button,
        )

    def _draw_search_overlay(self) -> None:
        title_text = "Search regex (invalid)" if self.workspace.search_error else "Search regex"
        title = self._get_overlay_texture("search_title", title_text, SEARCH_FONT_SIZE)
        min_title_width, _ = _measure_text("Filename regex", SEARCH_FONT_SIZE)
        query = self._get_overlay_texture("search_query", self.search_query or " ", SEARCH_FONT_SIZE)
        min_query_width, _ = _measure_text("M" * 10, SEARCH_FONT_SIZE)
        _, min_query_height = _measure_text("Mg", SEARCH_FONT_SIZE)
        pad = 16.0
        gap = 10.0
        query_box_pad = 6.0
        panel_color = self.search_panel_color()
        query_box_color = self.search_query_box_color()
        query_display_width = max(query.width, min_query_width)
        query_display_height = max(query.height, min_query_height)
        width = max(title.width, min_title_width, query_display_width + 20) + pad * 2.0
        height = (
            pad * 2.0
            + title.height
            + gap
            + query_display_height
            + query_box_pad * 2.0
        )
        left = (self.viewport_width - width) / 2.0
        top = max(24.0, (self.viewport_height - height) / 4.0)
        right = left + width
        bottom = top + height
        self._draw_solid_rect(left, top, right, bottom, panel_color)
        y = top + pad
        self._draw_text_label(title, left + pad, y)
        y += title.height + gap
        query_top = y
        query_bottom = query_top + query_display_height + query_box_pad * 2.0
        self._draw_solid_rect(left + pad, query_top, right - pad, query_bottom, query_box_color)
        text_top = query_top + query_box_pad + (query_display_height - query.height) / 2.0
        self._draw_text_label(query, left + pad + query_box_pad, text_top)
        cursor_x = left + pad + query_box_pad + query.width + 2.0
        self._draw_solid_rect(
            cursor_x,
            query_top + query_box_pad,
            cursor_x + 2.0,
            query_bottom - query_box_pad,
            (1.0, 1.0, 1.0),
        )

    def _toolbar_buttons(self) -> tuple[tuple[str, int, int, int, int], ...]:
        if self.search_active or self.help_active or self.cache_info_active or self.image_details_active:
            return ()
        names = ("Reset zoom", "Find", "Help")
        margin, height, gap = 12, 30, 6
        width = min(36, (self.viewport_width - 2 * margin - (len(names) - 1) * gap) // len(names))
        if width < 22 or self.viewport_height < 2 * margin + height:
            return ()
        toolbar_width = len(names) * width + (len(names) - 1) * gap
        left = self.viewport_width - margin - toolbar_width
        buttons = []
        for name in names:
            buttons.append((name, left, margin, left + width, margin + height))
            left += width + gap
        return tuple(buttons)

    def toolbar_button_at(self, x: int, y: int) -> str | None:
        for name, left, top, right, bottom in self._toolbar_buttons():
            if left <= x < right and top <= y < bottom:
                return name
        return None

    def _get_toolbar_icon(self, name: str) -> LabelTexture:
        slot = f"toolbar_{name}"
        font = _load_icon_font()
        if font is not None:
            glyph = {"Help": "\uf059", "Find": "\uf002", "Reset zoom": "\uf0b2"}[name]
            return self._get_overlay_texture(slot, glyph, LABEL_FONT_SIZE, font=font)
        if name == "Help":
            return self._get_overlay_texture(slot, "?", LABEL_FONT_SIZE)

        cached = self.overlay_textures.get(slot)
        if cached is not None:
            return cached[2]
        mask = PILImage.new("L", (14, 14))
        draw = ImageDraw.Draw(mask)
        if name == "Find":
            draw.ellipse((0, 0, 10, 10), outline=255, width=2)
            draw.line((8, 8, 13, 13), fill=255, width=2)
        else:
            for x, dx in ((1, 4), (12, -4)):
                for y, dy in ((1, 4), (12, -4)):
                    draw.line(((x + dx, y), (x, y), (x, y + dy)), fill=255, width=2)
        label = self._upload_overlay_mask(mask)
        self.overlay_textures[slot] = (name, LABEL_FONT_SIZE, label)
        return label

    def _draw_toolbar(self) -> None:
        for name, left, top, right, bottom in self._toolbar_buttons():
            label = self._get_toolbar_icon(name)
            self._draw_solid_rect(left, top, right, bottom, self.search_panel_color())
            # Center odd-sized glyphs without sampling between framebuffer pixels.
            x = (left + right - label.width) / 2
            y = (top + bottom - label.height) / 2
            x = round(x * self._drawable_scale_x) / self._drawable_scale_x
            y = round(y * self._drawable_scale_y) / self._drawable_scale_y
            self._draw_text_label(label, x, y)

    def _draw_search_filter_badge(self) -> None:
        label = self._get_overlay_texture("filter_badge", self.search_filter_text(), LABEL_FONT_SIZE)
        pad_x = 10.0
        pad_y = 7.0
        margin = 14.0
        width = label.width + pad_x * 2.0
        height = label.height + pad_y * 2.0
        right = self.viewport_width - margin
        bottom = self.viewport_height - margin
        left = max(margin, right - width)
        top = max(margin, bottom - height)
        self._draw_solid_rect(left, top, right, bottom, self.search_panel_color())
        self._draw_text_label(label, left + pad_x, top + pad_y)

    def _draw_keyboard_selection_badge(self) -> None:
        selected_count = len(self.workspace.filtered_selected_images())
        label = self._get_overlay_texture("selection_badge", f"Select mode selected={selected_count}", LABEL_FONT_SIZE)
        pad_x = 10.0
        pad_y = 7.0
        margin = 14.0
        left = margin
        bottom = self.viewport_height - margin
        top = max(margin, bottom - label.height - pad_y * 2.0)
        right = left + label.width + pad_x * 2.0
        self._draw_solid_rect(left, top, right, bottom, self.search_panel_color())
        self._draw_text_label(label, left + pad_x, top + pad_y)

    def _draw_text_label(self, label: LabelTexture, left: float, top: float) -> None:
        self._draw_textured_rect(label.texture_id, left, top, left + label.width, top + label.height)

    def _draw_textured_rect(
        self,
        texture: int | TileTexture,
        left: float,
        top: float,
        right: float,
        bottom: float,
        u0: float = 0.0,
        v0: float = 0.0,
        u1: float = 1.0,
        v1: float = 1.0,
    ) -> None:
        if isinstance(texture, TileTexture):
            self.renderer.draw_tile(texture, left, top, right, bottom, uv=(u0, v0, u1, v1))
        else:
            self.renderer.draw(left, top, right, bottom, texture=texture, uv=(u0, v0, u1, v1))

    def _draw_outline(self, left: float, top: float, right: float, bottom: float, color: tuple[float, float, float]) -> None:
        self.renderer.draw(left, top, right, bottom, color=(*color, 1.0), outline=True)

    def _draw_zoom_focus(self, image: Image) -> None:
        left, top, right, bottom = image.rect()
        left, top = self.world_to_screen(left, top)
        right, bottom = self.world_to_screen(right, bottom)
        # Draw inward so all four edges are visible when the image fills the window.
        width = min(2.0, (right - left) / 2, (bottom - top) / 2)
        _, saturation, _ = rgb_to_hsv(*self.selection_outline_color())
        # A gray selection color has no saturation to borrow for a yellow border.
        yellow = hsv_to_rgb(0.85 / 6, saturation or 1.0, 1.0)
        self._draw_solid_rect(left, top, right, top + width, yellow)
        self._draw_solid_rect(left, bottom - width, right, bottom, yellow)
        self._draw_solid_rect(left, top + width, left + width, bottom - width, yellow)
        self._draw_solid_rect(right - width, top + width, right, bottom - width, yellow)

    def select_at_screen(self, screen_x: float, screen_y: float, toggle: bool = False) -> None:
        world_x, world_y = self.state.screen_to_world(screen_x, screen_y)
        self.workspace.select_at(world_x, world_y, toggle=toggle)
        self.request_redraw()

    def start_selection_drag(self, x: int, y: int) -> None:
        self._selection_drag = (x, y, x, y)

    def update_selection_drag(self, x: int, y: int) -> None:
        if self._selection_drag is not None:
            start_x, start_y, _, _ = self._selection_drag
            self._selection_drag = (start_x, start_y, x, y)
            self.request_redraw()

    def finish_selection_drag(self, x: int, y: int) -> None:
        self.update_selection_drag(x, y)
        if self._selection_drag is not None:
            left, top, right, bottom = self._selection_drag_rect(self._selection_drag)
            if left != right or top != bottom:
                world_left, world_top = self.state.screen_to_world(left, top)
                world_right, world_bottom = self.state.screen_to_world(right, bottom)
                self.workspace.select_in_rect((world_left, world_top, world_right, world_bottom))
        self.cancel_selection_drag()

    def cancel_selection_drag(self) -> None:
        if self._selection_drag is not None:
            self._selection_drag = None
            self.request_redraw()

    def _selection_drag_rect(self, drag: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        x1, y1, x2, y2 = drag
        left, right = sorted(min(self.viewport_width, max(0, x)) for x in (x1, x2))
        top, bottom = sorted(min(self.viewport_height, max(0, y)) for y in (y1, y2))
        return left, top, right, bottom

    def open_search(self) -> None:
        self.search_active = True
        self.request_redraw()

    def close_search(self, clear: bool = False) -> None:
        self.search_active = False
        if clear:
            self.set_search_query("")
        self.request_redraw()

    def append_search_text(self, text: str) -> None:
        if text:
            self.set_search_query(self.search_query + text)

    def backspace_search(self) -> None:
        if self.search_query:
            self.set_search_query(self.search_query[:-1])

    def delete_search_word(self) -> None:
        self.set_search_query(re.sub(r"\S+\Z", "", self.search_query.rstrip()))

    def has_active_filter(self) -> bool:
        return self.workspace.has_active_search()

    def set_search_query(self, query: str) -> None:
        previous_query = self.search_query
        normalized = query
        if normalized == previous_query:
            return
        self._reset_zoom_focus()
        if normalized and not previous_query:
            self._capture_search_layout()
        self.search_query = normalized
        self.workspace.set_search_query(normalized)
        if normalized:
            self._layout_search_results()
        elif previous_query:
            self._restore_search_layout()
        self.request_redraw()

    def _capture_search_layout(self) -> None:
        self._search_layout_needs_relayout = False
        self.search_saved_layout = {
            image.url: SavedPlacement(
                x=image.placement.x,
                y=image.placement.y,
                scale=image.placement.scale,
                target_x=image.placement.target_x,
                target_y=image.placement.target_y,
                target_scale=image.placement.target_scale,
            )
            for image in self.workspace.images
        }

    def _restore_search_layout(self) -> None:
        if self._search_layout_needs_relayout:
            # A live update sorted the images while only search results were
            # laid out. Saved full-view positions now belong to the old order.
            self.workspace.layout_row(
                spacing=40.0 * max(1, self.options.spacing),
                max_per_row=self.options.images_per_row,
            )
            self.workspace.update(1.0)
            self.search_saved_layout.clear()
            self._search_layout_needs_relayout = False
            self.zoom_to_workspace()
            return
        for image in self.workspace.images:
            saved = self.search_saved_layout.get(image.url)
            if saved is None:
                continue
            image.set_absolute(saved.x, saved.y, saved.scale)
            image.placement.target_x = saved.target_x
            image.placement.target_y = saved.target_y
            image.placement.target_scale = saved.target_scale
            image.placement.last_x = saved.x
            image.placement.last_y = saved.y
            image.placement.last_scale = saved.scale
        self.search_saved_layout.clear()
        self.workspace.animation_progress = 1.0
        self.zoom_to_workspace()

    def _layout_search_results(self) -> None:
        filtered = self.workspace.filtered_images()
        if not filtered:
            self.workspace.animation_progress = 1.0
            return
        self.workspace.layout_row(
            spacing=40.0 * max(1, self.options.spacing),
            max_per_row=self.options.images_per_row,
            images=filtered,
        )

    def _draw_image(self, image: Image, stats: FrameRenderStats) -> None:
        if self.cpu_cache_budget is not None and image.tile_memory_budget is not self.cpu_cache_budget:
            image.set_memory_budget(self.cpu_cache_budget)
        img_left, img_top, img_right, img_bottom = image.rect()
        if image.provider is None:
            left, top = self.world_to_screen(img_left, img_top)
            right, bottom = self.world_to_screen(img_right, img_bottom)
            self._draw_solid_rect(left, top, right, bottom, self.placeholder_color())
            stats.placeholder_tiles += 1
            if image.selected:
                self._draw_tinted_rect(left, top, right, bottom, (0.0, 1.0, 0.0, 0.22))
                self._draw_outline(left, top, right, bottom, self.selection_outline_color())
            if image is self.keyboard_selection_image():
                self._draw_tinted_rect(left, top, right, bottom, (1.0, 0.85, 0.0, 0.24))
                self._draw_outline(left, top, right, bottom, self.keyboard_selection_outline_color())
            if not image.file_entry_requested:
                image.file_entry_requested = True

                def on_file(entry, image=image) -> None:
                    image.receive_file_entry(entry, DatabaseTileProvider(self.db_thread, entry))

                def on_tile(entry, tile, image=image) -> None:
                    image.receive_tile(tile)

                if self.db_thread is None:
                    raise RuntimeError(f"image provider unavailable for {image.url}")
                self.db_thread.request_file(image.url, on_file, on_tile)
            return

        if image.cache is None:
            return

        zoom = self.state.scale * self.drawable_scale
        scale = image.choose_scale(zoom)
        image.cache.set_focus_scale(scale)
        factor = 2 ** scale
        source_w, source_h = image.provider.get_size()
        scaled_w = max(1, math.ceil(source_w / factor))
        scaled_h = max(1, math.ceil(source_h / factor))
        tiles_x = math.ceil(scaled_w / 256)
        tiles_y = math.ceil(scaled_h / 256)
        tile_world_w = 256 * factor * image.placement.scale
        tile_world_h = 256 * factor * image.placement.scale

        clip_left, clip_top, clip_right, clip_bottom = self.state.world_rect(self.viewport_width, self.viewport_height)
        start_x = max(0, int((clip_left - img_left) // tile_world_w))
        end_x = min(tiles_x, int(math.ceil((clip_right - img_left) / tile_world_w)))
        start_y = max(0, int((clip_top - img_top) // tile_world_h))
        end_y = min(tiles_y, int(math.ceil((clip_bottom - img_top) / tile_world_h)))

        for ty in range(start_y, end_y):
            for tx in range(start_x, end_x):
                tile_left_world = img_left + tx * tile_world_w
                tile_top_world = img_top + ty * tile_world_h
                left, top = self.world_to_screen(tile_left_world, tile_top_world)
                right, bottom = self.world_to_screen(
                    tile_left_world + tile_world_w,
                    tile_top_world + tile_world_h,
                )

                texture = (self.texture_cache.get_cached(image, scale, tx, ty)
                           if self.options.gpu_cache_mib is not None else None)
                tile = (image.cache.get_cached_tile(scale, tx, ty) if texture is not None
                        else image.cache.request_tile(scale, tx, ty))
                if tile is not None or texture is not None:
                    if texture is None:
                        texture = self.texture_cache.get_or_create(image, scale, tx, ty, tile.jpeg_bytes)
                    width = tile.width if tile is not None else min(256, scaled_w - tx * 256)
                    height = tile.height if tile is not None else min(256, scaled_h - ty * 256)
                    exact_right, exact_bottom = self.world_to_screen(
                        tile_left_world + width * factor * image.placement.scale,
                        tile_top_world + height * factor * image.placement.scale,
                    )
                    self._draw_textured_rect(texture, left, top, exact_right, exact_bottom)
                    stats.textured_tiles += 1
                    continue

                image.cache.request_parent_tiles(scale, tx, ty)

                child_scale = scale - 1
                if child_scale >= 0:
                    drew_child = False
                    child_factor = factor / 2.0
                    for child_y in range(2):
                        for child_x in range(2):
                            child_tx = tx * 2 + child_x
                            child_ty = ty * 2 + child_y
                            child_tile = image.cache.get_cached_tile(child_scale, child_tx, child_ty)
                            if child_tile is None:
                                continue
                            drew_child = True
                            child_texture = self.texture_cache.get_or_create(
                                image,
                                child_scale,
                                child_tx,
                                child_ty,
                                child_tile.jpeg_bytes,
                            )
                            child_left_world = tile_left_world + child_x * (tile_world_w / 2.0)
                            child_top_world = tile_top_world + child_y * (tile_world_h / 2.0)
                            child_left, child_top = self.world_to_screen(child_left_world, child_top_world)
                            child_right, child_bottom = self.world_to_screen(
                                child_left_world + child_tile.width * child_factor * image.placement.scale,
                                child_top_world + child_tile.height * child_factor * image.placement.scale,
                            )
                            self._draw_textured_rect(child_texture, child_left, child_top, child_right, child_bottom)
                            stats.textured_tiles += 1
                    if drew_child:
                        continue

                parent_result = image.cache.find_parent_tile(scale, tx, ty)
                if parent_result is not None:
                    parent_tile, downscale = parent_result
                    parent_texture = self.texture_cache.get_or_create(
                        image,
                        parent_tile.scale,
                        parent_tile.x,
                        parent_tile.y,
                        parent_tile.jpeg_bytes,
                    )
                    u0 = (tx % downscale) / downscale
                    v0 = (ty % downscale) / downscale
                    u1 = u0 + 1.0 / downscale
                    v1 = v0 + 1.0 / downscale
                    self._draw_textured_rect(parent_texture, left, top, right, bottom, u0, v0, u1, v1)
                    stats.textured_tiles += 1
                    continue

                self._draw_solid_rect(left, top, right, bottom, self.placeholder_color())
                stats.placeholder_tiles += 1

        if image.selected:
            left, top = self.world_to_screen(img_left, img_top)
            right, bottom = self.world_to_screen(img_right, img_bottom)
            self._draw_tinted_rect(left, top, right, bottom, (0.0, 1.0, 0.0, 0.22))
            self._draw_outline(left, top, right, bottom, self.selection_outline_color())
        if image is self.keyboard_selection_image():
            left, top = self.world_to_screen(img_left, img_top)
            right, bottom = self.world_to_screen(img_right, img_bottom)
            self._draw_tinted_rect(left, top, right, bottom, (1.0, 0.85, 0.0, 0.24))
            self._draw_outline(left, top, right, bottom, self.keyboard_selection_outline_color())
        if self.options.show_filenames:
            self._draw_overlay(self._draw_filename_overlay, image)
