from __future__ import annotations

import queue
import re
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from .database import Database
from .jobs import JobHandle, JobManager
from .models import FileEntry, TileRecord
from .notifications import DeliveryQueue
from .tiling import probe_file_entry


FileCallback = Callable[[FileEntry], None]
CacheVersionCallback = Callable[[int], None]
CachedFilesCallback = (
    Callable[[dict[str, FileEntry], dict[str, bytes], int | None], None]
    | Callable[[dict[str, FileEntry], dict[str, bytes], int | None, frozenset[str]], None]
)
TileCallback = Callable[[FileEntry, TileRecord], None]
SingleTileCallback = Callable[[TileRecord | None], None]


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


class DatabaseThread:
    def __init__(self, database: Database, jobs: JobManager) -> None:
        self.database = database
        self.jobs = jobs
        self.requests: queue.Queue[object] = queue.Queue()
        # Cache checks return False: they request redraws themselves only when
        # something changed. Normal file/tile deliveries return None.
        self.deliveries = DeliveryQueue()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="database-thread", daemon=True)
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
            for url in missing_tiles:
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

        self.jobs.submit(store_metadata)

    def _handle_request_tile(self, message: RequestTile) -> None:
        if message.handle.is_aborted():
            return
        file_id = message.entry.file_id
        tile = self.database.get_tile(file_id, message.scale, message.x, message.y) if file_id is not None else None

        def deliver() -> bool:
            if not message.handle.is_aborted():
                message.callback(tile)
                return tile is not None
            return False

        self.deliveries.put(deliver)
