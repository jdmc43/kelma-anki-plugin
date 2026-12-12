"""FSRS-7 re-dating in the Anki add-on, with a stand-in collection."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma import fsrs7, fsrs7_redate
from kelma.kelma_sync_v2 import scheduler_settings

DAY_MS = 86_400_000
BASE = 1_800_000_000_000
FSRS6 = [0.212, 1.2931, 2.3065, 8.2956, 6.4133, 0.8334, 3.0194, 0.001, 1.8722, 0.1666, 0.796,
         1.4835, 0.0614, 0.2629, 1.6483, 0.6014, 1.8729, 0.5425, 0.0912, 0.0658, 0.1542]


class FakeCard:
    def __init__(self, card_id: int, guid: str) -> None:
        self.id, self.ord, self.odid, self.ivl = card_id, 0, 0, 3
        self.type, self.queue, self.due, self.left = 1, 1, 0, 2002
        self._guid = guid

    def note(self):
        return type("Note", (), {"guid": self._guid})()


class FakeCollection:
    def __init__(self, media_dir: str) -> None:
        self.config: dict = {}
        self.presets = [{"new": {}, "lapse": {}, "rev": {}}]
        self.revlog: list[tuple[int, int, int]] = []
        self.cards = {7: FakeCard(7, "guid-7")}
        self.updated: list[FakeCard] = []
        self.sched = type("Sched", (), {"today": 1000})()
        self.media = type("Media", (), {"dir": lambda _self: media_dir})()
        self.decks = type("Decks", (), {
            "all_config": lambda _self: self.presets,
            "update_config": lambda _self, conf: None,
        })()
        self.db = type("Db", (), {"all": lambda _self, _sql, _cid: list(self.revlog)})()

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def set_config(self, key, value):
        self.config[key] = value

    def get_card(self, card_id):
        return self.cards[card_id]

    def update_card(self, card, skip_undo_entry=False):
        assert not skip_undo_entry, "skip_undo_entry clears Anki's undo queue"
        self.updated.append(card)


def profile(algorithm: str, **extra) -> dict:
    value = {"version": 3, "algorithm": algorithm, "parameters": FSRS6, "desired_retention": 0.9,
             "learning_steps_seconds": [60, 600], "relearning_steps_seconds": [600],
             "maximum_interval": 36500, "config_hash": f"hash-{algorithm}"}
    if algorithm == "fsrs-7":
        value["fsrs7"] = {"parameters": list(fsrs7.DEFAULT_PARAMETERS), "parameter_source": "default"}
    value.update(extra)
    return {"profile": value}


class Fsrs7RedateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.col = FakeCollection(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fsrs6_accounts_keep_ankis_schedule(self) -> None:
        self.assertTrue(scheduler_settings.apply_profile(self.col, profile("fsrs-6")))
        self.assertEqual("fsrs-6", scheduler_settings.active_algorithm(self.col))
        self.assertEqual("Scheduler: FSRS-6", scheduler_settings.algorithm_label(self.col))
        self.col.revlog = [(BASE, 3, 0)]
        self.assertFalse(fsrs7_redate.redate_answered_card(self.col, 7))
        self.assertEqual([], self.col.updated)

    def test_fsrs7_accounts_redate_from_the_review_history(self) -> None:
        scheduler_settings.apply_profile(self.col, profile("fsrs-7"))
        self.assertEqual("Scheduler: FSRS-7", scheduler_settings.algorithm_label(self.col))
        self.assertEqual(FSRS6, self.col.presets[0]["fsrsParams6"], "Anki keeps the FSRS-6 settings")
        self.col.revlog = [(BASE, 3, 0), (BASE + 600_000, 3, 0)]
        self.assertTrue(fsrs7_redate.redate_answered_card(self.col, 7))
        card = self.col.cards[7]
        expected = fsrs7.Scheduler().replay([(BASE, 3), (BASE + 600_000, 3)])
        days = round((expected.due_at_ms - (BASE + 600_000)) / DAY_MS)
        self.assertEqual((2, 2, 1000 + days, days, 0), (card.type, card.queue, card.due, card.ivl, card.left))

    def test_cards_in_their_steps_keep_ankis_own_step(self) -> None:
        # FSRS-7 follows the same learning and relearning steps (policy v3): only graduation is re-dated.
        scheduler_settings.apply_profile(self.col, profile("fsrs-7"))
        before = vars(self.col.cards[7]).copy()
        self.col.revlog = [(BASE, 1, 0)]
        self.assertFalse(fsrs7_redate.redate_answered_card(self.col, 7), "a new card in its first step")
        self.col.revlog = [(BASE, 3, 0), (BASE + 600_000, 3, 0), (BASE + 30 * DAY_MS, 1, 1)]
        self.assertFalse(fsrs7_redate.redate_answered_card(self.col, 7), "a lapse in its relearning step")
        self.assertEqual(before, vars(self.col.cards[7]))
        self.assertEqual([], self.col.updated)

    def test_without_relearning_steps_a_lapse_gets_fsrs7s_own_short_delay(self) -> None:
        scheduler_settings.apply_profile(self.col, profile("fsrs-7", relearning_steps_seconds=[]))
        self.col.revlog = [(BASE, 3, 0), (BASE + 600_000, 3, 0), (BASE + 30 * DAY_MS, 1, 1)]
        fsrs7_redate.redate_answered_card(self.col, 7)
        card = self.col.cards[7]
        expected = fsrs7.Scheduler(fsrs7.Config(relearning_steps_seconds=())).replay(
            [(BASE, 3), (BASE + 600_000, 3), (BASE + 30 * DAY_MS, 1)])
        self.assertEqual((fsrs7.RELEARNING, None), (expected.state, expected.step))
        self.assertEqual((3, 1, expected.due_at_ms // 1000, 1001, 3), (card.type, card.queue, card.due, card.left, card.ivl))

    def test_answers_before_the_switch_to_fsrs7_never_leave_a_card_in_learning(self) -> None:
        # Again three weeks before the account switched to FSRS-7: a one-day Review, not relearning.
        scheduler_settings.apply_profile(self.col, profile("fsrs-7", fsrs7_switched_at_ms=BASE + 31 * DAY_MS,
                                                           config_hash="hash-fsrs-7-v2"))
        self.assertEqual(BASE + 31 * DAY_MS, scheduler_settings.fsrs7_settings(self.col)["switched_at_ms"])
        self.col.revlog = [(BASE, 3, 0), (BASE + 30 * DAY_MS, 1, 1)]
        fsrs7_redate.redate_answered_card(self.col, 7)
        card = self.col.cards[7]
        self.assertEqual((2, 2, 1000 + 1, 1), (card.type, card.queue, card.due, card.ivl))
        # An answer after the switch follows FSRS-7: Again starts the relearning steps, Anki's own step.
        self.col.revlog.append((BASE + 32 * DAY_MS, 1, 1))
        self.assertFalse(fsrs7_redate.redate_answered_card(self.col, 7))

    def test_spread_due_dates_apply_to_answers_given_since_the_account_turned_them_on(self) -> None:
        since = BASE + 10 * DAY_MS
        scheduler_settings.apply_profile(self.col, profile(
            "fsrs-7", enable_fuzzing=True, fuzzing_since_ms=since, config_hash="hash-fsrs-7-spread"))
        self.assertEqual(since, scheduler_settings.fsrs7_settings(self.col)["fuzz_since_ms"])
        history = [(BASE, 3), (BASE + 600_000, 3), (BASE + 4 * DAY_MS, 3), (BASE + 30 * DAY_MS, 3)]
        self.col.revlog = [(at, rating, 1) for at, rating in history]
        fsrs7_redate.redate_answered_card(self.col, 7)
        expected = fsrs7.Scheduler(fsrs7.Config(fuzz_since_ms=since)).replay(history)
        self.assertNotEqual(fsrs7.Scheduler().replay(history).due_at_ms, expected.due_at_ms, "the last answer is spread")
        days = (expected.due_at_ms - history[-1][0]) // fsrs7.DAY_MS
        self.assertEqual((1000 + days, days), (self.col.cards[7].due, self.col.cards[7].ivl))
        scheduler_settings.apply_profile(self.col, profile(
            "fsrs-7", enable_fuzzing=False, fuzzing_since_ms=since, config_hash="hash-fsrs-7-plain"))
        self.assertIsNone(scheduler_settings.fsrs7_settings(self.col)["fuzz_since_ms"], "off: nothing is spread")

    def test_history_starts_after_the_synchronized_reset_or_a_local_forget(self) -> None:
        rows = [(1, 3, 0), (2, 3, 1), (3, 0, 4), (4, 1, 0), (5, 0, 5), (6, 3, 0)]
        self.assertEqual([(4, 1), (6, 3)], fsrs7_redate.replay_history(rows))
        self.assertEqual([(6, 3)], fsrs7_redate.replay_history(rows, reset_through=5))
        state = Path(self.tmp.name) / "kelma_sync_v2_state.json"
        state.write_text(json.dumps({"cardScheduleResets": {"guid-7:0": {"throughReviewId": BASE}}}))
        scheduler_settings.apply_profile(self.col, profile("fsrs-7"))
        self.col.revlog = [(BASE, 1, 0)]
        self.assertFalse(fsrs7_redate.redate_answered_card(self.col, 7), "nothing after the reset")

    def test_rwkv_accounts_show_the_real_algorithm_and_use_the_fallback(self) -> None:
        scheduler_settings.apply_profile(self.col, profile("fsrs-7", account_algorithm="rwkv"))
        self.assertEqual("fsrs-7", scheduler_settings.active_algorithm(self.col))
        self.assertEqual("Scheduler: RWKV (in Anki until sync: FSRS-7)", scheduler_settings.algorithm_label(self.col))
        scheduler_settings.apply_profile(self.col, profile("fsrs-6"))
        self.assertIsNone(scheduler_settings.fsrs7_settings(self.col))


if __name__ == "__main__":
    unittest.main()
