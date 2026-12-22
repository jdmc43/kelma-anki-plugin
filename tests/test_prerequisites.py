"""Card prerequisites in Anki: the shared rule and Anki's own bury (prerequisites.py)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma.kelma_sync_v2 import frontier  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "kelma-frontier-cases.v1.json"


def _key(value: str) -> tuple[str, int]:
    guid, ord_ = value.rsplit(":", 1)
    return guid, int(ord_)


class SharedFixtureTest(unittest.TestCase):
    """The same cases as KelmaSync, Kelma Review, the web and Immersion."""

    def test_every_case(self) -> None:
        data = json.loads(FIXTURE.read_text("utf-8"))
        self.assertEqual(data["format"], "kelma-frontier-cases")
        for case in data["cases"]:
            cards = {
                _key(card["card"]): frontier.FrontierCard(
                    card.get("answer", "none"), bool(card.get("suspended")), card.get("deck_on", True)
                )
                for card in case["cards"]
            }
            links = [(_key(a), _key(b), kind == ["until_learned"]) for a, b, *kind in case["links"]]
            actual = {
                f"{guid}:{ord_}": [{"card": f"{b[0]}:{b[1]}", "reason": reason} for b, reason in blockers]
                for (guid, ord_), blockers in frontier.waiting(links, cards).items()
            }
            self.assertEqual(actual, case["waiting"], case["name"])

    def test_long_chains_need_no_recursion(self) -> None:
        cards = {("chain", i): frontier.FrontierCard(frontier.PASS) for i in range(5000)}
        links = [(("chain", i - 1), ("chain", i)) for i in range(1, 5000)]
        self.assertEqual(frontier.waiting(links, cards), {})


class AnkiHoldBackTest(unittest.TestCase):
    def setUp(self) -> None:
        from anki.collection import Collection
        from kelma.kelma_sync_v2 import prerequisites

        self.prerequisites = prerequisites
        self.folder = tempfile.TemporaryDirectory()
        self.col = Collection(str(Path(self.folder.name) / "collection.anki2"))
        self.did = self.col.decks.id("Chemie")
        self.base = self._note("base")
        self.built = self._note("built")
        self.other = self._note("other")
        guid = lambda nid: self.col.db.scalar("SELECT guid FROM notes WHERE id=?", nid)
        self.link = [guid(self.base[0]), 0, guid(self.built[0]), 0]
        prerequisites.save_links(self.col, [self.link])

    def tearDown(self) -> None:
        self.col.close()
        self.folder.cleanup()

    def _note(self, front: str) -> tuple[int, int]:
        note = self.col.new_note(self.col.models.by_name("Basic"))
        note["Front"] = front
        self.col.add_note(note, self.did)
        return note.id, self.col.db.scalar("SELECT id FROM cards WHERE nid=?", note.id)

    def _queue(self, card: tuple[int, int]) -> int:
        return self.col.db.scalar("SELECT queue FROM cards WHERE id=?", card[1])

    def _answer(self, card: tuple[int, int], ease: int) -> None:
        self.col.db.execute("UPDATE cards SET type=2, queue=2, due=?, ivl=3 WHERE id=?", self.col.sched.today + 3, card[1])
        revlog_id = int(self.col.db.scalar("SELECT coalesce(max(id), 1700000000000) FROM revlog")) + 1000
        self.col.db.execute(
            "INSERT INTO revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) VALUES (?,?,0,?,3,0,2500,1000,1)",
            revlog_id, card[1], ease,
        )

    def test_a_waiting_card_is_buried_and_unburied_when_its_prerequisite_passes(self) -> None:
        self.assertEqual(self.prerequisites.waiting_card_ids(self.col, [self.link]), {self.built[1]})
        self.assertTrue(self.prerequisites.apply(self.col))
        self.assertEqual(self._queue(self.built), -2)  # Anki's scheduler bury
        self.assertEqual(self._queue(self.other), 0)

        self._answer(self.base, 3)
        self.assertTrue(self.prerequisites.apply(self.col))
        self.assertEqual(self._queue(self.built), 0)

        self._answer(self.base, 1)  # a lapse: the dependent waits again
        self.prerequisites.apply(self.col)
        self.assertEqual(self._queue(self.built), -2)
        self.assertFalse(self.prerequisites.apply(self.col), "nothing changes twice")

    def test_todays_counts_leave_waiting_cards_out_as_kelma_review_does(self) -> None:
        from kelma.kelma_sync_v2 import kelma_queue

        self.assertEqual(kelma_queue.allot(kelma_queue._Snapshot(self.col), "Chemie")[0], 3)
        self.prerequisites.apply(self.col)
        self.assertEqual(kelma_queue.allot(kelma_queue._Snapshot(self.col), "Chemie")[0], 2)

    def test_only_its_own_buries_are_undone(self) -> None:
        self.col.sched.bury_cards([self.other[1]], manual=True)
        self.prerequisites.apply(self.col)
        self.prerequisites.save_links(self.col, [])
        self.prerequisites.apply(self.col)
        self.assertEqual(self._queue(self.built), 0, "its own bury is undone when the link goes")
        self.assertEqual(self._queue(self.other), -3, "the user's bury stays")

    def test_the_dependents_deck_switch_and_suspension(self) -> None:
        deck = self.col.decks.get(self.did)
        deck["prerequisites"] = False
        self.col.decks.save(deck)
        self.assertEqual(self.prerequisites.waiting_card_ids(self.col, [self.link]), set())
        deck["prerequisites"] = True
        self.col.decks.save(deck)
        self.col.sched.suspend_cards([self.base[1]])
        self.assertEqual(self.prerequisites.waiting_card_ids(self.col, [self.link]), set())

    def test_after_an_answer_one_undo_reverts_the_answer_and_the_hold_back(self) -> None:
        from anki.scheduler.v3 import CardAnswer

        self.prerequisites.apply(self.col)  # built waits (base is new): buried
        self.col.decks.select(self.did)
        queued = self.col.sched.get_queued_cards(fetch_limit=10)
        card = next(c for c in queued.cards if c.card.id == self.base[1])
        studied = self.col.get_card(self.base[1])
        studied.start_timer()
        answer = self.col.sched.build_answer(card=studied, states=card.states, rating=CardAnswer.GOOD)
        self.col.sched.answer_card(answer)
        step = self.col.undo_status().last_step
        # base passed: built stops waiting; its unbury joins the answer's undo step.
        self.assertTrue(self.prerequisites.apply(self.col, merge_into_undo_step=step))
        self.assertEqual(self._queue(self.built), 0)
        self.assertEqual(self.col.undo_status().undo, "Answer Card")
        self.col.undo()
        self.assertEqual(self._queue(self.base), 0, "the answer is undone")
        self.assertEqual(self._queue(self.built), -2, "and the hold-back with it")

    def test_the_switch_turned_back_on_elsewhere_reaches_anki_whatever_the_timestamps(self) -> None:
        from kelma.kelma_sync_v2 import anki_apply, anki_local, deck_sync

        def record(config, modified):
            return {"name": "Chemie", "config": config, "client_modified_at": modified,
                    "checksum": anki_local.deck_checksum(anki_local.normalize_deck_config(config))}

        off = record({"newLimit": 20, "reviewLimit": 200, "prerequisites": False}, "2026-12-03T15:20:00Z")
        anki_apply.apply_deck(self.col, off)
        self.assertEqual(self.prerequisites.waiting_card_ids(self.col, [self.link]), set(), "switched off")
        # Anki's daily limits save the deck later than the server's change (its mod moves on).
        deck = self.col.decks.get(self.did)
        deck["newLimitToday"] = {"limit": 20, "today": self.col.sched.today}
        self.col.decks.save(deck)
        on = record({"newLimit": 20, "reviewLimit": 200}, "2026-12-03T15:30:00Z")
        local = {item["name"]: item for item in anki_local.deck_manifest(self.col)}["Chemie"]

        class Client:
            pushed: list = []

            def batch_pull(self, **request):
                return {"decks": [on]}

            def put_deck(self, *args, **kwargs):
                self.pushed.append(args)

        # An "equivalent" verdict from before (local off, server on) must not hide the change.
        stale = {"Chemie": [local["checksum"], on["checksum"]]}
        result = deck_sync.sync_decks_once(
            self.col, Client(), server_manifest={"decks": [on]}, newest_wins=True, equivalent=stale,
        )
        self.assertEqual((result.pulled, result.pushed, Client.pushed), (1, 0, []))
        self.assertNotIn("prerequisites", self.col.decks.get(self.did), "on is the key's absence")
        self.assertEqual(self.prerequisites.waiting_card_ids(self.col, [self.link]), {self.built[1]})

        # And off again elsewhere: pulled the same way.
        off_again = record({"newLimit": 20, "reviewLimit": 200, "prerequisites": False}, "2026-12-03T15:00:00Z")
        Client.batch_pull = lambda self, **request: {"decks": [off_again]}
        result = deck_sync.sync_decks_once(self.col, Client(), server_manifest={"decks": [off_again]}, newest_wins=True)
        self.assertEqual(result.pulled, 1)
        self.assertIs(self.col.decks.get(self.did)["prerequisites"], False)

    def test_links_from_a_manifest(self) -> None:
        rows = [
            {"prerequisite_note_guid": "a", "prerequisite_ord": 0, "dependent_note_guid": "b", "dependent_ord": 1, "linked": True},
            {"prerequisite_note_guid": "c", "prerequisite_ord": 0, "dependent_note_guid": "d", "dependent_ord": 0, "linked": False},
        ]
        self.assertEqual(self.prerequisites.links_from_manifest({"card_links": rows}), [["a", 0, "b", 1]])
        self.assertIsNone(self.prerequisites.links_from_manifest({"notes": []}))


if __name__ == "__main__":
    unittest.main()
