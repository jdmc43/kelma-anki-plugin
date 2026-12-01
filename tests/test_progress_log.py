from __future__ import annotations

from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma.progress_log import ProgressBuffer, format_lines


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class ProgressBufferTest(unittest.TestCase):
    def test_a_burst_wakes_the_ui_once_and_is_drained_in_one_batch(self) -> None:
        clock = FakeClock()
        buffer = ProgressBuffer(clock=clock)
        wakes = 0
        for index in range(10_000):
            clock.now += 0.001
            wakes += buffer.push(f"line {index}")
        self.assertEqual(wakes, 1)
        lines, dropped = buffer.drain()
        # Bounded: only the newest max_pending lines survive a burst.
        self.assertEqual(len(lines), 2000)
        self.assertEqual(dropped, 8000)
        self.assertEqual(lines[-1][1], "line 9999")
        self.assertAlmostEqual(lines[-1][0], 10.0, places=6)

    def test_draining_rearms_the_wake_up(self) -> None:
        buffer = ProgressBuffer()
        self.assertTrue(buffer.push("a"))
        self.assertFalse(buffer.push("b"))
        self.assertEqual([text for _, text in buffer.drain()[0]], ["a", "b"])
        self.assertEqual(buffer.drain(), ([], 0))
        self.assertTrue(buffer.push("c"))

    def test_concurrent_producers_lose_nothing_below_the_bound(self) -> None:
        buffer = ProgressBuffer(max_pending=100_000)
        wakes: list[bool] = []
        lock = threading.Lock()

        def produce(worker: int) -> None:
            local = [buffer.push(f"{worker}:{index}") for index in range(5_000)]
            with lock:
                wakes.extend(local)

        threads = [threading.Thread(target=produce, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        lines, dropped = buffer.drain()
        self.assertEqual(len(lines), 40_000)
        self.assertEqual(dropped, 0)
        self.assertEqual(sum(wakes), 1)

    def test_format_mentions_skipped_lines(self) -> None:
        out = format_lines([(1.25, "hello")], 3)
        self.assertIn("3 earlier progress lines skipped", out[0])
        self.assertEqual(out[1], "   1.2s  hello")
        self.assertEqual(format_lines([], 1), ["        … 1 earlier progress line skipped"])


if __name__ == "__main__":
    unittest.main()
