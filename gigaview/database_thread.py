from __future__ import annotations

import logging
import queue
import re
import sqlite3
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from .database import Database
from .jobs import JobHandle, JobManager
from .models import FileEntry, TileRecord
from .notifications import DeliveryQueue
from .tiling import generate_tiles_for_entry, probe_file_entry


logger = logging.getLogger(__name__)


FileCallback = Callable[[FileEntry], None]
CacheVersionCallback = Callable[[int], None]
CachedFilesCallback = (
    Callable[[dict[str, FileEntry], dict[str, bytes], int | None], None]
    | Callable[[dict[str, FileEntry], dict[str, bytes], int | None, frozenset[str]], None]
)
TileCallback = Callable[[FileEntry, TileRecord], None]
SingleTileCallback = Callable[[TileRecord | None], None]
LevelKey = tuple[int, int, int, int]


@dataclass(slots=True)
class RequestFile:
    url: str
    file_callback: FileCallback
    tile_callback: Optional[TileCallback]


@dataclass(slots=True)
class RequestCachedFiles:
    urls: tuple[str, ...]
    callback: CachedFilesCallback
    known_urls: frozenset[str] | None = None
    patterns: tuple[re.Pattern[str], ...] = ()
    workspace_urls: tuple[str, ...] = ()
    workspace_entries: tuple[FileEntry, ...] = ()


@dataclass(slots=True)
class RequestCacheVersion:
    callback: CacheVersionCallback


@dataclass(slots=True)
class RequestTile:
    entry: FileEntry
    scale: int
    x: int
    y: int
    handle: JobHandle
    callback: SingleTileCallback


@dataclass(slots=True)
class GeneratedLevel:
    key: LevelKey
    tiles: list[TileRecord]


class DatabaseThread:
    def __init__(self, database: Database, jobs: JobManager, *, generate_missing_tiles: bool = False) -> None:
        self.database = database
        self.jobs = jobs
        self.generate_missing_tiles = generate_missing_tiles
        self.requests: queue.Queue[object] = queue.Queue()
        # Cache checks return False: they request redraws themselves only when
        # something changed. Normal file/tile deliveries return None.
        self.deliveries = DeliveryQueue()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="database-thread", daemon=True)
        self._pending_levels: dict[LevelKey, list[RequestTile]] = {}
        self.initial_cache_version = database.data_version()

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.requests.put(None)
        self.thread.join()

    def request_file(self, url: str, file_callback: FileCallback, tile_callback: Optional[TileCallback] = None) -> None:
        self.requests.put(RequestFile(url=url, file_callback=file_callback, tile_callback=tile_callback))

    def request_cached_files(
        self, urls: tuple[str, ...], callback: CachedFilesCallback, *,
        known_urls: frozenset[str] | None = None, patterns: tuple[re.Pattern[str], ...] = (),
        workspace_urls: tuple[str, ...] = (),
        workspace_entries: tuple[FileEntry, ...] = (),
    ) -> None:
        """Snapshot cached files without source probes; optionally report workspace removals."""
        self.requests.put(RequestCachedFiles(
            urls=urls, callback=callback, known_urls=known_urls, patterns=patterns,
            workspace_urls=workspace_urls, workspace_entries=workspace_entries,
        ))

    def request_cache_version(self, callback: CacheVersionCallback) -> None:
        self.requests.put(RequestCacheVersion(callback=callback))

    def request_tile(self, entry: FileEntry, scale: int, x: int, y: int, callback: SingleTileCallback) -> JobHandle:
        handle = JobHandle()
        self.requests.put(RequestTile(entry=entry, scale=scale, x=x, y=y, handle=handle, callback=callback))
        return handle

    def poll_deliveries(self, limit: int = 128) -> int:
        processed = 0
        for _ in range(limit):
            try:
                callback = self.deliveries.get_nowait()
            except queue.Empty:
                break
            if callback() is not False:
                processed += 1
        self.jobs.release_idle_memory()
        return processed

    def has_pending_deliveries(self) -> bool:
        return not self.deliveries.empty()

    def _run(self) -> None:
        while not self.stop_event.is_set():
            message = self.requests.get()
            if message is None:
                continue
            if isinstance(message, RequestFile):
                self._handle_request_file(message)
            elif isinstance(message, RequestCachedFiles):
                self._handle_request_cached_files(message)
            elif isinstance(message, RequestCacheVersion):
                self._handle_request_cache_version(message)
            elif isinstance(message, RequestTile):
                self._handle_request_tile(message)
            elif isinstance(message, GeneratedLevel):
                self._handle_generated_level(message)

    def _handle_request_cached_files(self, message: RequestCachedFiles) -> None:
        version_before = self.database.data_version()
        entries = {
            url: entry
            for url in message.urls
            if (entry := self.database.get_file_entry(url)) is not None
        }
        removed_urls = frozenset()
        if message.known_urls is not None:
            prepared = self.database.list_files(prepared_only=True)
            prepared_urls = {entry.url for entry in prepared}
            previous = {entry.url: entry for entry in message.workspace_entries}
            removed = set()
            missing_tiles = set(message.workspace_urls).difference(prepared_urls)
            generating_urls = {pending[0].entry.url for pending in self._pending_levels.values()}
            for url in missing_tiles:
                if url in generating_urls:
                    continue
                current = entries.get(url) or self.database.get_file_entry(url)
                # New metadata with no tiles yet can be an in-progress prepare.
                # Preserve the old image until a later commit supplies its tiles.
                if current is None or url not in previous or current == previous[url]:
                    removed.add(url)
            removed_urls = frozenset(removed)
            # Keep the previous image during preparation until tiles arrive.
            for url in missing_tiles:
                entries.pop(url, None)
            for entry in prepared:
                if entry.url not in message.known_urls and (
                    not message.patterns or any(pattern.search(entry.url) for pattern in message.patterns)
                ) and self.database.has_thumbnail_tile(entry):
                    entries.setdefault(entry.url, entry)
        signatures = {
            url: self.database.tile_signature(entry.file_id)
            for url, entry in entries.items()
            if entry.file_id is not None
        }
        version_after = self.database.data_version()
        snapshot_version = version_after if version_after == version_before else None

        def deliver() -> bool:
            if not message.workspace_urls:
                message.callback(entries, signatures, snapshot_version)
            else:
                message.callback(entries, signatures, snapshot_version, removed_urls)
            return False

        self.deliveries.put(deliver)

    def _handle_request_cache_version(self, message: RequestCacheVersion) -> None:
        version = self.database.data_version()

        def deliver() -> bool:
            message.callback(version)
            return False

        self.deliveries.put(deliver)

    def _handle_request_file(self, message: RequestFile) -> None:
        entry = self.database.get_file_entry(message.url)
        if entry and self.database.file_exists_and_matches(entry):
            self.deliveries.put(lambda entry=entry: message.file_callback(entry))
            preload = self.database.get_tile(entry.file_id, entry.thumbnail_scale, 0, 0) if entry.file_id else None
            if preload is not None and message.tile_callback is not None:
                self.deliveries.put(lambda entry=entry, preload=preload: message.tile_callback(entry, preload))
            return
        if entry and entry.file_id is not None:
            self.database.delete_file_entry(entry.file_id)
            entry = None

        def store_metadata() -> None:
            fresh = probe_file_entry(message.url)
            stored = self.database.store_file_entry(fresh)
            self.deliveries.put(lambda stored=stored: message.file_callback(stored))
            tile_callback = message.tile_callback
            if self.generate_missing_tiles and tile_callback is not None:
                def deliver_thumbnail(tile: TileRecord | None) -> None:
                    if tile is not None:
                        tile_callback(stored, tile)

                self.request_tile(stored, stored.thumbnail_scale, 0, 0, deliver_thumbnail)

        self.jobs.submit(store_metadata)

    def _handle_request_tile(self, message: RequestTile) -> None:
        if message.handle.is_aborted():
            return
        entry = message.entry
        file_id = entry.file_id
        tile = self.database.get_tile(file_id, message.scale, message.x, message.y) if file_id is not None else None
        if tile is not None or not self.generate_missing_tiles or file_id is None:
            self._deliver_tile(message, tile)
            return

        key = (file_id, entry.mtime_ns, entry.size_bytes, message.scale)
        pending = self._pending_levels.get(key)
        if pending is not None:
            pending.append(message)
            return
        self._pending_levels[key] = [message]

        def generate() -> None:
            tiles = []
            try:
                if self.database.file_exists_and_matches(entry):
                    tiles = list(generate_tiles_for_entry(entry, message.scale, message.scale))
            except Exception:
                logger.warning("Could not generate tile level %s for %s", message.scale, entry.url, exc_info=True)
            self.requests.put(GeneratedLevel(key, tiles))

        self.jobs.submit(generate)

    def _handle_generated_level(self, message: GeneratedLevel) -> None:
        pending = self._pending_levels.pop(message.key)
        entry = pending[0].entry
        file_id = message.key[0]
        tiles = {}
        try:
            if (message.tiles and self.database.get_file_entry(entry.url) == entry
                    and self.database.file_exists_and_matches(entry)):
                with self.database.conn:
                    self.database.store_tiles(file_id, message.tiles, commit=False)
                for tile in message.tiles:
                    tile.file_id = file_id
                tiles = {(tile.x, tile.y): tile for tile in message.tiles}
        except (OSError, sqlite3.Error):
            logger.warning("Could not cache generated tile level %s for %s", message.key[-1], entry.url, exc_info=True)
        for request in pending:
            self._deliver_tile(request, tiles.get((request.x, request.y)))

    def _deliver_tile(self, message: RequestTile, tile: TileRecord | None) -> None:
        def deliver() -> bool:
            if not message.handle.is_aborted():
                message.callback(tile)
                return tile is not None
            return False

        self.deliveries.put(deliver)
