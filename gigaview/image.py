from __future__ import annotations

import math
import queue
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Optional

from .jobs import JobHandle
from .models import FileEntry, ImagePlacement, TILE_SIZE, TileRecord
from .providers import TileProvider


def _touch_mapping_key(mapping: dict[tuple[int, int, int], TileRecord], key: tuple[int, int, int]) -> None:
    value = mapping.pop(key)
    mapping[key] = value


def _pop_oldest_mapping_item(mapping: dict[tuple[int, int, int], TileRecord]) -> None:
    oldest_key = next(iter(mapping))
    mapping.pop(oldest_key)


class TileMemoryBudget:
    """One LRU budget for compressed tile payloads across a viewer's images.

    Only the UI thread manages this cache; worker threads enqueue deliveries.
    Weak references let replaced image caches release their accounting too.
    """

    def __init__(self, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError('cache budget must be positive')
        self.max_bytes = max_bytes
        self.bytes_used = 0
        self.entries: OrderedDict[tuple[int, tuple[int, int, int]], int] = OrderedDict()
        self.caches: dict[int, weakref.ReferenceType[ImageTileCache]] = {}

    def remember(self, cache: ImageTileCache, key: tuple[int, int, int], tile: TileRecord) -> None:
        cache_id = id(cache)
        if cache_id not in self.caches:
            self.caches[cache_id] = weakref.ref(cache, lambda _, ident=cache_id: self.forget_cache(ident))
        self.discard(cache, key)
        size = len(tile.jpeg_bytes)
        self.entries[cache_id, key] = size
        self.bytes_used += size
        while self.bytes_used > self.max_bytes:
            (ident, oldest), size = self.entries.popitem(last=False)
            self.bytes_used -= size
            owner = self.caches[ident]()
            if owner is not None:
                owner.tiles.pop(oldest, None)

    def touch(self, cache: ImageTileCache, key: tuple[int, int, int]) -> None:
        entry = (id(cache), key)
        if entry in self.entries:
            self.entries.move_to_end(entry)

    def discard(self, cache: ImageTileCache, key: tuple[int, int, int]) -> None:
        self.bytes_used -= self.entries.pop((id(cache), key), 0)

    def forget_cache(self, cache_id: int) -> None:
        for entry in [entry for entry in self.entries if entry[0] == cache_id]:
            self.bytes_used -= self.entries.pop(entry)
        self.caches.pop(cache_id, None)


@dataclass(slots=True, weakref_slot=True)
class ImageTileCache:
    provider: TileProvider
    requested: set[tuple[int, int, int]] = field(default_factory=set)
    handles: dict[tuple[int, int, int], JobHandle] = field(default_factory=dict)
    tiles: "OrderedDict[tuple[int, int, int], TileRecord]" = field(default_factory=OrderedDict)
    queue: "queue.Queue[TileRecord | tuple[int, int, int]]" = field(default_factory=queue.Queue)
    focus_scale: int | None = None
    max_cached_tiles: int = 192
    memory_budget: TileMemoryBudget | None = None
    on_delivery: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    def request_tile(self, scale: int, x: int, y: int) -> TileRecord | None:
        key = (scale, x, y)
        tile = self.tiles.get(key)
        if tile is not None:
            _touch_mapping_key(self.tiles, key)
            if self.memory_budget is not None:
                self.memory_budget.touch(self, key)
            return tile
        if key not in self.requested:
            self._request_tile(key)
        return None

    def request_parent_tiles(self, scale: int, x: int, y: int) -> None:
        parent_scale = scale + 1
        parent_x = x // 2
        parent_y = y // 2
        max_scale = self.provider.get_max_scale()
        while parent_scale <= max_scale:
            key = (parent_scale, parent_x, parent_y)
            if key not in self.tiles and key not in self.requested:
                self._request_tile(key)
            parent_scale += 1
            parent_x //= 2
            parent_y //= 2

    def _request_tile(self, key: tuple[int, int, int]) -> None:
        self.requested.add(key)
        self.handles[key] = self.provider.request_tile(
            *key, lambda tile: self.receive_tile(tile if tile is not None else key),
        )

    def receive_tile(self, tile: TileRecord | tuple[int, int, int]) -> None:
        self.queue.put(tile)
        if self.on_delivery is not None:
            self.on_delivery()

    def process_queue(self) -> None:
        while True:
            try:
                tile = self.queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(tile, tuple):
                # Remember the miss until the cache is refreshed or pruned.
                self.handles.pop(tile, None)
                continue
            key = (tile.scale, tile.x, tile.y)
            self.tiles[key] = tile
            _touch_mapping_key(self.tiles, key)
            self.requested.discard(key)
            self.handles.pop(key, None)
            if self.memory_budget is not None:
                self.memory_budget.remember(self, key, tile)
            else:
                self._prune_tile_capacity()

    def set_memory_budget(self, budget: TileMemoryBudget | None) -> None:
        if self.memory_budget is budget:
            return
        if self.memory_budget is not None:
            self.memory_budget.forget_cache(id(self))
        self.memory_budget = budget
        if budget is not None:
            for key, tile in list(self.tiles.items()):
                budget.remember(self, key, tile)
        else:
            self._prune_tile_capacity()

    def clear(self) -> None:
        if self.memory_budget is not None:
            self.memory_budget.forget_cache(id(self))
        for handle in self.handles.values():
            handle.abort()
        self.requested.clear()
        self.handles.clear()
        self.tiles.clear()

    def set_focus_scale(self, scale: int) -> None:
        if self.focus_scale == scale:
            return
        self.focus_scale = scale
        self.prune_for_scale(scale)

    def prune_for_scale(self, scale: int, keep_distance: int = 2) -> None:
        min_scale = max(0, scale - keep_distance)
        max_scale = scale + keep_distance
        for key, handle in list(self.handles.items()):
            if not (min_scale <= key[0] <= max_scale):
                handle.abort()
                del self.handles[key]
        self.requested = {
            key for key in self.requested
            if min_scale <= key[0] <= max_scale
        }
        if self.memory_budget is None:
            self.tiles = {
                key: tile for key, tile in self.tiles.items()
                if min_scale <= key[0] <= max_scale
            }

    def get_cached_tile(self, scale: int, x: int, y: int) -> TileRecord | None:
        key = (scale, x, y)
        tile = self.tiles.get(key)
        if tile is not None:
            _touch_mapping_key(self.tiles, key)
            if self.memory_budget is not None:
                self.memory_budget.touch(self, key)
        return tile

    def _prune_tile_capacity(self) -> None:
        while len(self.tiles) > self.max_cached_tiles:
            _pop_oldest_mapping_item(self.tiles)

    def find_parent_tile(self, scale: int, x: int, y: int) -> tuple[TileRecord, int] | None:
        max_scale = self.provider.get_max_scale()
        parent_scale = scale + 1
        downscale = 2
        while parent_scale <= max_scale:
            tile = self.get_cached_tile(parent_scale, x // downscale, y // downscale)
            if tile is not None:
                return tile, downscale
            parent_scale += 1
            downscale *= 2
        return None


@dataclass(slots=True)
class Image:
    url: str
    placement: ImagePlacement = field(default_factory=ImagePlacement)
    provider: Optional[TileProvider] = None
    file_entry_queue: "queue.Queue[FileEntry]" = field(default_factory=queue.Queue)
    provider_queue: "queue.Queue[TileProvider]" = field(default_factory=queue.Queue)
    tile_queue: "queue.Queue[TileRecord]" = field(default_factory=queue.Queue)
    cache: Optional[ImageTileCache] = None
    file_entry_requested: bool = False
    selected: bool = False
    visible: bool = False
    on_delivery: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    tile_memory_budget: TileMemoryBudget | None = field(default=None, repr=False, compare=False)
    source_path: str | None = None

    def set_provider(self, provider: TileProvider) -> None:
        self.provider = provider
        self.cache = ImageTileCache(provider, on_delivery=self.on_delivery, memory_budget=self.tile_memory_budget)

    def set_memory_budget(self, budget: TileMemoryBudget) -> None:
        self.tile_memory_budget = budget
        if self.cache is not None:
            self.cache.set_memory_budget(budget)

    def set_delivery_callback(self, callback: Callable[[], None]) -> None:
        self.on_delivery = callback
        queues = [self.file_entry_queue, self.provider_queue, self.tile_queue]
        if self.cache is not None:
            self.cache.on_delivery = callback
            queues.append(self.cache.queue)
        if any(not pending.empty() for pending in queues):
            callback()

    def receive_file_entry(self, entry: FileEntry, provider: TileProvider) -> None:
        self.file_entry_queue.put(entry)
        self.provider_queue.put(provider)
        if self.on_delivery is not None:
            self.on_delivery()

    def receive_tile(self, tile: TileRecord) -> None:
        self.tile_queue.put(tile)
        if self.on_delivery is not None:
            self.on_delivery()

    def process_queues(self) -> None:
        while True:
            try:
                self.file_entry_queue.get_nowait()
            except queue.Empty:
                break
        while True:
            try:
                provider = self.provider_queue.get_nowait()
            except queue.Empty:
                break
            self.set_provider(provider)
        while True:
            try:
                tile = self.tile_queue.get_nowait()
            except queue.Empty:
                break
            if self.cache is not None:
                self.cache.receive_tile(tile)
        if self.cache is not None:
            self.cache.process_queue()

    def update_animation(self, progress: float) -> None:
        self.placement.x = (self.placement.last_x * (1.0 - progress)) + (self.placement.target_x * progress)
        self.placement.y = (self.placement.last_y * (1.0 - progress)) + (self.placement.target_y * progress)
        self.placement.scale = (self.placement.last_scale * (1.0 - progress)) + (self.placement.target_scale * progress)

    def set_target(self, x: float, y: float, scale: float) -> None:
        self.placement.last_x = self.placement.x
        self.placement.last_y = self.placement.y
        self.placement.last_scale = self.placement.scale
        self.placement.target_x = x
        self.placement.target_y = y
        self.placement.target_scale = scale

    def set_absolute(self, x: float, y: float, scale: float) -> None:
        self.placement.x = x
        self.placement.y = y
        self.placement.scale = scale
        self.placement.last_x = x
        self.placement.last_y = y
        self.placement.last_scale = scale
        self.placement.target_x = x
        self.placement.target_y = y
        self.placement.target_scale = scale

    def size(self) -> tuple[int, int]:
        if self.provider is not None:
            return self.provider.get_size()
        return TILE_SIZE, TILE_SIZE

    def rect(self) -> tuple[float, float, float, float]:
        width, height = self.size()
        scaled_w = width * self.placement.scale
        scaled_h = height * self.placement.scale
        left = self.placement.x - (scaled_w / 2.0)
        top = self.placement.y - (scaled_h / 2.0)
        return left, top, left + scaled_w, top + scaled_h

    def overlaps(self, clip_rect: tuple[float, float, float, float]) -> bool:
        left, top, right, bottom = self.rect()
        c_left, c_top, c_right, c_bottom = clip_rect
        return not (right < c_left or bottom < c_top or left > c_right or top > c_bottom)

    def contains_point(self, x: float, y: float) -> bool:
        left, top, right, bottom = self.rect()
        return left <= x <= right and top <= y <= bottom

    def choose_scale(self, zoom: float) -> int:
        if self.provider is None:
            return 0
        value = math.log(max(1e-6, 1.0 / max(zoom * self.placement.scale, 1e-6)), 2)
        return max(0, min(int(value), self.provider.get_max_scale()))

    def on_enter_screen(self) -> None:
        self.visible = True

    def on_leave_screen(self) -> None:
        self.visible = False

    def refresh(self) -> None:
        self.provider = None
        self.cache = None
        self.file_entry_requested = False
        self.visible = False
        while not self.file_entry_queue.empty():
            self.file_entry_queue.get_nowait()
        while not self.provider_queue.empty():
            self.provider_queue.get_nowait()
        while not self.tile_queue.empty():
            self.tile_queue.get_nowait()
