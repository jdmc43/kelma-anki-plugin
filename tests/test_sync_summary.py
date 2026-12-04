"""The green KelmaSync line must match Kelma Review's for the same synced state.

Kelma Review runs the same cases from an identical copy of
fixtures/kelma_sync_summary_cases.json (KelmaSyncSummaryFixtureTest).
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma import sync_summary
from kelma.kelma_sync_v2 import manifest_cache

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "kelma_sync_summary_cases.json").read_text("utf-8")
)


def _manifest(server: dict) -> dict:
    """The fixture's server state in the shape of a KelmaSync manifest."""
    return {
        "server_time": "2026-12-01T00:00:00Z",
        "cards": [
            {"card_id": c["id"], "note_guid": c["guid"], "ord": c["ord"]} for c in server["cards"]
        ],
        "notes": [{"guid": guid} for guid in server["notes"]],
        "media": [{"filename": m["filename"], "size_bytes": m["size"]} for m in server["media"]],
    }


def _state(case: dict):
    server = case["server"]
    if server is None:
        return sync_summary.NOT_SYNCED_YET
    local = case["local"]
    held = set(local["media"])
    snapshot = sync_summary.snapshot_from_manifest(_manifest(server), held.__contains__)
    return sync_summary.summarize(
        snapshot,
        [(c["guid"], c["ord"]) for c in local["cards"]],
        [(n["guid"], n["fields"], n["tags"]) for n in local["notes"]],
    )


class SyncSummaryFixtureTest(unittest.TestCase):
    def test_sizes_are_binary_with_shared_rounding(self) -> None:
        for size, expected in CASES["sizes"]:
            with self.subTest(size=size):
                self.assertEqual(sync_summary.format_size(size), expected)

    def test_lines(self) -> None:
        for case in CASES["lines"]:
            with self.subTest(case=case["expected"]):
                if "state" in case:
                    state = {"loading": sync_summary.LOADING, "not_synced_yet": sync_summary.NOT_SYNCED_YET}[
                        case["state"]
                    ]
                else:
                    s = case["summary"]
                    state = sync_summary.Summary(s["synced_cards"], s["waiting_cards"], s["synced_bytes"])
                self.assertEqual(sync_summary.summary_line(state), case["expected"])

    def test_collections(self) -> None:
        for case in CASES["collections"]:
            with self.subTest(case=case["name"]):
                state = _state(case)
                expected = case["expected"]
                self.assertEqual(sync_summary.summary_line(state), expected["line"])
                if "synced_cards" in expected:
                    self.assertEqual(
                        state,
                        sync_summary.Summary(
                            expected["synced_cards"], expected["waiting_cards"], expected["synced_bytes"]
                        ),
                    )

    def test_card_generated_for_a_server_note_without_cards_waits_to_sync(self) -> None:
        # The account behind the 11,755 vs 11,754 report: the server holds a note
        # with no card, and Anki generated one locally when it pulled the note.
        snapshot = sync_summary.SyncSnapshot(frozenset({("g1", 0)}), frozenset({"g1", "g2"}), 0)
        summary = sync_summary.summarize(snapshot, [("g1", 0), ("g2", 0)], [])
        self.assertEqual(summary, sync_summary.Summary(1, 1, 0))


class LastSyncedManifestTest(unittest.TestCase):
    def _save(self, directory: str, endpoint: str, token: str, full_at: float) -> str:
        col_path = str(Path(directory) / "collection.anki2")
        client = SimpleNamespace(endpoint=endpoint, token=token)
        manifest = {"server_time": "2026-12-01T00:00:00Z", "cards": [], "_kelma_full_at": full_at,
                    "_kelma_changes": -1}
        manifest_cache.save(SimpleNamespace(path=col_path), client, manifest)
        return col_path

    def test_old_snapshot_still_describes_the_last_sync(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            col_path = self._save(directory, "https://sync.example", "t", time.time() - 9 * 86400)
            loaded = manifest_cache.last_synced(col_path, "https://sync.example/", "t")
            self.assertEqual(loaded["server_time"], "2026-12-01T00:00:00Z")
            self.assertNotIn("_kelma_full_at", loaded)

    def test_other_account_or_server_is_not_synced_yet(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            col_path = self._save(directory, "https://sync.example", "t", time.time())
            self.assertIsNone(manifest_cache.last_synced(col_path, "https://sync.example", "other"))
            self.assertIsNone(manifest_cache.last_synced(col_path, "https://other.example", "t"))

    def test_missing_or_corrupt_file_is_not_synced_yet(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            col_path = str(Path(directory) / "collection.anki2")
            self.assertIsNone(manifest_cache.last_synced(col_path, "https://sync.example", "t"))
            with gzip.open(Path(directory) / manifest_cache.FILENAME, "wb") as handle:
                handle.write(b"{not json")
            self.assertIsNone(manifest_cache.last_synced(col_path, "https://sync.example", "t"))


if __name__ == "__main__":
    unittest.main()
