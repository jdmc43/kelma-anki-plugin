from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma.kelma_sync_v2 import media_download, portable_files
from kelma.kelma_sync_v2.client import V2Error, _retry_after_seconds
from kelma.kelma_sync_v2.portable_files import replace_with_retry, windows_name_problem


class WindowsNameTest(unittest.TestCase):
    def test_names_windows_cannot_store_are_explained(self) -> None:
        bad = {
            "a:b.jpg": "characters",
            'quote".png': "characters",
            "what?.mp3": "characters",
            "star*.ogg": "characters",
            "pipe|.png": "characters",
            "tab\t.png": "characters",
            "trailing.png.": "dot or space",
            "trailing.png ": "dot or space",
            "NUL.mp3": "reserved",
            "con": "reserved",
            "Com1.txt": "reserved",
            "lpt9.wav": "reserved",
            "x" * 256: "longer",
        }
        for name, reason in bad.items():
            problem = windows_name_problem(name)
            self.assertIsNotNone(problem, name)
            self.assertIn(reason, problem, name)

    def test_ordinary_media_names_are_fine(self) -> None:
        for name in ("paste-1234.jpg", "Ünïcödé 音声.mp3", "con-man.png", "nul_.wav", "COM10.txt", "x" * 255,
                     ".hidden", "a.b.c"):
            self.assertIsNone(windows_name_problem(name), name)

    def test_long_paths_get_the_extended_prefix_on_windows_only(self) -> None:
        with patch.object(portable_files, "IS_WINDOWS", True), patch.object(
            portable_files.os.path, "abspath", side_effect=lambda value: value
        ):
            self.assertEqual(portable_files.long_path("C:\\a\\b"), "\\\\?\\C:\\a\\b")
            self.assertEqual(portable_files.long_path("\\\\server\\share\\x"), "\\\\?\\UNC\\server\\share\\x")
            self.assertEqual(portable_files.long_path("\\\\?\\C:\\a"), "\\\\?\\C:\\a")
        with patch.object(portable_files, "IS_WINDOWS", False):
            self.assertFalse(portable_files.long_path("relative").startswith("\\\\?\\"))


class ReplaceRetryTest(unittest.TestCase):
    def test_a_sharing_violation_is_retried_until_the_lock_is_released(self) -> None:
        calls: list[tuple[str, str]] = []
        sleeps: list[float] = []

        def flaky(src: str, dst: str) -> None:
            calls.append((src, dst))
            if len(calls) < 3:
                raise PermissionError(32, "The process cannot access the file")

        replace_with_retry("a", "b", sleep=sleeps.append, replace=flaky)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.02, 0.04])

    def test_a_persistent_lock_raises_the_original_error(self) -> None:
        sleeps: list[float] = []

        def locked(_src: str, _dst: str) -> None:
            raise PermissionError(5, "Access is denied")

        with self.assertRaises(PermissionError):
            replace_with_retry("a", "b", attempts=4, sleep=sleeps.append, replace=locked)
        self.assertEqual(len(sleeps), 3)

    def test_a_real_locked_destination_is_replaced_once_released(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "media.png"
            source = Path(root) / "media.part"
            target.write_bytes(b"old")
            source.write_bytes(b"new")
            handle = open(target, "rb")  # Python opens without FILE_SHARE_DELETE on Windows
            released: list[float] = []

            def release(delay: float) -> None:
                released.append(delay)
                handle.close()

            try:
                replace_with_retry(source, target, sleep=release)
            finally:
                handle.close()
            self.assertEqual(target.read_bytes(), b"new")
            if portable_files.IS_WINDOWS:
                self.assertEqual(released, [0.02])


class MediaRetryPolicyTest(unittest.TestCase):
    def test_backoff_is_exponential_jittered_capped_and_respects_retry_after(self) -> None:
        low = [media_download._retry_delay(n, rand=lambda: 0.0) for n in range(7)]
        high = [media_download._retry_delay(n, rand=lambda: 1.0) for n in range(7)]
        self.assertEqual(low, [0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 15.0])
        self.assertEqual(high, [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0])
        self.assertEqual(media_download._retry_delay(0, 5, rand=lambda: 0.0), 5.0)
        self.assertEqual(media_download._retry_delay(0, 9999, rand=lambda: 0.0), 120.0)
        self.assertEqual(_retry_after_seconds("7"), 7.0)
        self.assertIsNone(_retry_after_seconds("Wed, 21 Oct 2026 07:28:00 GMT"))
        self.assertIsNone(_retry_after_seconds(None))

    def test_a_flaky_prepare_is_retried_and_reports_its_cause_when_it_gives_up(self) -> None:
        class Client:
            def __init__(self, failures: list[V2Error]) -> None:
                self.failures = failures
                self.calls = 0

            def prepare_media_tar(self, filenames):
                self.calls += 1
                if self.failures:
                    raise self.failures.pop(0)
                return {"job_id": "j", "archive_bytes": 1024, "payload_bytes": 1, "files": 1}

        entry = (media_download.MediaEntry("a.png", "v1", 1),)
        sleeps: list[float] = []
        with patch.object(media_download.time, "sleep", sleeps.append), patch.object(
            media_download.random, "random", return_value=0.0
        ):
            busy = Client([V2Error(503, "database unavailable"), V2Error(429, "busy", retry_after=7)])
            prepared = media_download._prepare(busy, entry, 1)
            self.assertEqual(prepared.job_id, "j")
            self.assertEqual(sleeps, [0.5, 7.0])

            down = Client([V2Error(500, "disk full") for _ in range(20)])
            with self.assertRaises(V2Error) as raised:
                media_download._prepare(down, entry, 1)
        self.assertEqual(down.calls, media_download.MAX_PREPARE_ATTEMPTS)
        message = str(raised.exception)
        self.assertIn("HTTP 500: disk full", message)
        self.assertIn("retry sync to resume", message)

    def test_unstorable_names_are_rejected_before_any_write_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.object(portable_files, "IS_WINDOWS", True):
            with self.assertRaises(ValueError) as raised:
                media_download._safe_path(Path(root), "a:b.png")
            self.assertIn("Windows does not allow", str(raised.exception))
            self.assertEqual(list(Path(root).iterdir()), [])


class UnstorableServerMediaTest(unittest.TestCase):
    def test_sync_skips_names_this_computer_cannot_store_and_says_why(self) -> None:
        from kelma.kelma_sync_v2 import media_sync

        downloaded: list[list[str]] = []
        lines: list[str] = []

        class Db:
            def all(self, *_args):
                return []

        class Media:
            def __init__(self, folder: str) -> None:
                self.folder = folder

            def dir(self) -> str:
                return self.folder

        class Col:
            def __init__(self, folder: str) -> None:
                self.db = Db()
                self.media = Media(folder)

        def fake_download(_client, entries, _media_dir, _progress):
            downloaded.append([entry["filename"] for entry in entries])
            return media_download.MediaDownloadResult(len(entries), 0, 0, "test")

        manifest = {"media": [
            {"filename": "ok.png", "size_bytes": 1},
            {"filename": "clip:1.mp3", "size_bytes": 1},
            {"filename": "NUL.jpg", "size_bytes": 1},
        ]}
        with tempfile.TemporaryDirectory() as root, patch.object(
            portable_files, "IS_WINDOWS", True
        ), patch.object(media_sync, "download_media", fake_download):
            result = media_sync.sync_media_once(
                Col(str(Path(root) / "collection.media")), object(), server_manifest=manifest, progress=lines.append
            )
        self.assertEqual(downloaded, [["ok.png"]])
        self.assertEqual(result.downloaded, 1)
        self.assertEqual(result.skipped, 2)
        skipped = [line for line in lines if "cannot store" in line]
        self.assertEqual(len(skipped), 1)
        self.assertIn("'clip:1.mp3'", skipped[0])


class AtomicSnapshotTest(unittest.TestCase):
    def test_the_deletion_snapshot_is_replaced_atomically(self) -> None:
        from kelma.kelma_sync_v2 import sync_state

        class Media:
            def __init__(self, folder: str) -> None:
                self.folder = folder

            def dir(self) -> str:
                return self.folder

        class Col:
            def __init__(self, folder: str) -> None:
                self.media = Media(folder)

        with tempfile.TemporaryDirectory() as root:
            col = Col(str(Path(root) / "collection.media"))
            state = sync_state.empty_state()
            state["notes"] = ["guid-1"]
            sync_state.save_state(col, state)
            state["notes"] = ["guid-1", "guid-2"]
            sync_state.save_state(col, state)
            self.assertEqual(sync_state.load_state(col)["notes"], ["guid-1", "guid-2"])
            self.assertEqual(
                sorted(p.name for p in Path(col.media.dir()).iterdir()), ["kelma_sync_v2_state.json"]
            )


if __name__ == "__main__":
    unittest.main()
