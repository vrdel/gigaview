from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from galapix_py.database import Database
from galapix_py.database_thread import DatabaseThread, RequestCachedFiles
from galapix_py.models import FileEntry, TileRecord


class CacheInventoryTests(unittest.TestCase):
    def test_worker_reports_deleted_entries_and_tile_only_removals_for_hidden_images(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            self.addCleanup(database.close)
            entries = [database.store_file_entry(FileEntry(None, f"/tmp/{i}.jpg", 1, 1, 64, 64, "jpeg")) for i in (1, 2)]
            for entry in entries:
                database.store_tiles(entry.file_id, [TileRecord(entry.file_id, 0, 0, 0, 64, 64, b"tile")])
            database.conn.execute("DELETE FROM tiles WHERE file_id = ?", (entries[1].file_id,))
            database.conn.commit()
            worker = DatabaseThread(database, Mock())
            callback = Mock()
            request = RequestCachedFiles(
                (entries[0].url,), callback, known_urls=frozenset(entry.url for entry in entries),
                workspace_urls=tuple(entry.url for entry in entries), workspace_entries=tuple(entries),
            )
            worker._handle_request_cached_files(request)
            worker.poll_deliveries()
            self.assertEqual(callback.call_args.args[3], frozenset([entries[1].url]))
            self.assertEqual(set(callback.call_args.args[0]), {entries[0].url})
            database.delete_file_entry(entries[0].file_id)
            with patch.object(database, "tile_signature", side_effect=AssertionError("removed payload hashed")):
                worker._handle_request_cached_files(request)
            worker.poll_deliveries()
            self.assertEqual(callback.call_args.args[3], frozenset(entry.url for entry in entries))


    def test_new_metadata_without_tiles_defers_removal_and_partial_tiles_remain_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            self.addCleanup(database.close)
            previous = database.store_file_entry(FileEntry(None, "/tmp/preparing.jpg", 1, 1, 512, 512, "jpeg"))
            current = database.store_file_entry(replace(previous, mtime_ns=2))
            worker = DatabaseThread(database, Mock())
            callback = Mock()
            request = RequestCachedFiles(
                (previous.url,), callback, known_urls=frozenset([previous.url]),
                workspace_urls=(previous.url,), workspace_entries=(previous,),
            )
            worker._handle_request_cached_files(request)
            worker.poll_deliveries()
            self.assertEqual(callback.call_args.args[3], frozenset())
            self.assertEqual(callback.call_args.args[0], {})
            database.store_tiles(current.file_id, [TileRecord(current.file_id, 0, 0, 0, 256, 256, b"partial pyramid")])
            worker._handle_request_cached_files(request)
            worker.poll_deliveries()
            self.assertEqual(callback.call_args.args[3], frozenset())
            self.assertIn(previous.url, callback.call_args.args[0])
