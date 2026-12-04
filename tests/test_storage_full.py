from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma.kelma_sync_v2 import media_sync
from kelma.kelma_sync_v2.client import V2Error
from kelma.kelma_sync_v2.media_sync import StorageFull

REFUSAL = {
    "error": "storage_quota_exceeded", "message": "your storage on this server is full",
    "used_bytes": 5 * 1024 ** 3, "quota_bytes": 5 * 1024 ** 3, "plans_url": "https://kelma.tech/#pricing",
}


class StorageFullTest(unittest.TestCase):
    def test_only_kelmasyncs_quota_refusal_is_a_full_storage(self) -> None:
        full = StorageFull.from_error(V2Error(507, "full", REFUSAL))
        self.assertIsNotNone(full)
        self.assertEqual(
            full.message,
            "KelmaSync storage is full (5.0 GB of 5.0 GB used). Studying keeps syncing; new media waits in "
            "this collection until you delete media or get more storage. Plans: https://kelma.tech/#pricing",
        )
        self.assertIsNone(StorageFull.from_error(V2Error(507, "disk", {"error": "internal"})))
        self.assertIsNone(StorageFull.from_error(V2Error(500, "x", REFUSAL)))
        self.assertIsNone(StorageFull.from_error(RuntimeError("x")))
        no_page = StorageFull.from_error(V2Error(507, "full", {**REFUSAL, "plans_url": "javascript:alert(1)"}))
        self.assertNotIn("Plans", no_page.message)

    def test_a_full_storage_stops_media_uploads_and_the_sync_goes_on(self) -> None:
        names = [f"f{index:02d}.png" for index in range(60)]
        attempts: list[str] = []
        lock = threading.Lock()

        class Client:
            def put_media(self, filename, _data, _content_type):
                with lock:
                    attempts.append(filename)
                if filename == "f00.png":
                    raise V2Error(507, "full", REFUSAL)
                time.sleep(0.2)  # the refusal is seen before these finish
                return {}

        class Db:
            def all(self, *_args):
                return [("".join(f"<img src='{name}'>" for name in names),)]

        class Media:
            def __init__(self, folder: str) -> None:
                self.folder = folder

            def dir(self) -> str:
                return self.folder

        class Col:
            def __init__(self, folder: str) -> None:
                self.db = Db()
                self.media = Media(folder)

        lines: list[str] = []
        with tempfile.TemporaryDirectory() as root:
            media_dir = Path(root) / "collection.media"
            media_dir.mkdir()
            for name in names:
                (media_dir / name).write_bytes(b"x")
            result = media_sync.sync_media_once(
                Col(str(media_dir)), Client(), server_manifest={"media": []}, progress=lines.append
            )
        self.assertIsNotNone(result.storage_full)
        self.assertEqual(len(attempts), 50, "after the refusal no further file is sent")
        self.assertEqual(attempts.count("f00.png"), 1, "a quota refusal is not retried")
        self.assertEqual(result.uploaded, 49)
        self.assertTrue(any("KelmaSync storage is full" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
