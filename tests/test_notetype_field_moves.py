"""A note type whose fields were added, deleted or reordered on the server (Kelma Review's Note types screen)
moves Anki's note contents the same way, so Anki's notes match the server's before they're pulled."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma.kelma_sync_v2 import anki_apply  # noqa: E402


class FieldOrdsTest(unittest.TestCase):
    def test_matched_by_id_then_name_new_fields_are_none(self) -> None:
        local = [{"name": "A", "id": 1, "ord": 0}, {"name": "B", "id": 2, "ord": 1}, {"name": "C", "id": 3, "ord": 2}]
        remote = [{"name": "C", "id": 3, "ord": 0}, {"name": "Renamed A", "id": 1, "ord": 1}, {"name": "X", "id": 9, "ord": 2}]
        self.assertEqual(anki_apply._field_ords_before(remote, local), [2, 0, None])

    def test_fields_without_ids_fall_back_to_name_then_position(self) -> None:
        local = [{"name": "Front", "ord": 0}, {"name": "Back", "ord": 1}]
        renamed = [{"name": "Front", "ord": 0}, {"name": "Answer", "ord": 1}]
        self.assertEqual(anki_apply._field_ords_before(renamed, local), [0, 1])
        added = [{"name": "Front", "ord": 0}, {"name": "Back", "ord": 1}, {"name": "Notes", "ord": 2}]
        self.assertEqual(anki_apply._field_ords_before(added, local), [0, 1, None])

    def test_a_new_field_never_takes_a_deleted_fields_place(self) -> None:
        local = [{"name": "A", "id": 1}, {"name": "B", "id": 2}]
        remote = [{"name": "X", "id": 7, "ord": 0}, {"name": "B", "id": 2, "ord": 1}]
        self.assertEqual(anki_apply._field_ords_before(remote, local), [None, 1])


class AnkiNoteContentsTest(unittest.TestCase):
    def setUp(self) -> None:
        from anki.collection import Collection

        self.folder = tempfile.TemporaryDirectory()
        self.col = Collection(str(Path(self.folder.name) / "collection.anki2"))
        model = self.col.models.new("Vocab")
        for name in ("A", "B", "C"):
            self.col.models.add_field(model, self.col.models.new_field(name))
        template = self.col.models.new_template("Card 1")
        template["qfmt"], template["afmt"] = "{{A}}", "{{B}} {{C}}"
        self.col.models.add_template(model, template)
        self.col.models.add(model)
        self.model = self.col.models.by_name("Vocab")
        note = self.col.new_note(self.model)
        note["A"], note["B"], note["C"] = "a1", "b1", "c1"
        self.col.add_note(note, 1)
        self.nid = note.id

    def tearDown(self) -> None:
        self.col.close()
        self.folder.cleanup()

    def test_deleted_reordered_and_added_fields_move_note_contents(self) -> None:
        definition = json.loads(json.dumps(self.model))
        fields = {field["name"]: field for field in definition["flds"]}
        # As Kelma Review saves it: B deleted, C first, X added (new id); ord is the new position.
        definition["flds"] = [dict(fields["C"], ord=0), dict(fields["A"], ord=1), {"name": "X", "ord": 2, "id": 1234567}]
        definition["tmpls"][0]["afmt"] = "{{C}}"
        anki_apply.apply_notetype(self.col, {
            "notetype_id": self.model["id"], "name": "Vocab", "definition": definition,
            "modified_at": "2026-12-03T00:00:00Z",
        })
        note = self.col.get_note(self.nid)
        self.assertEqual(dict(note.items()), {"C": "c1", "A": "a1", "X": ""})
        self.assertEqual([f["ord"] for f in self.col.models.get(self.model["id"])["flds"]], [0, 1, 2])

    def test_an_unchanged_note_type_leaves_notes_alone(self) -> None:
        definition = json.loads(json.dumps(self.model))
        definition["css"] = ".card { color: teal; }"
        anki_apply.apply_notetype(self.col, {
            "notetype_id": self.model["id"], "name": "Vocab", "definition": definition,
            "modified_at": "2026-12-03T00:00:00Z",
        })
        self.assertEqual(dict(self.col.get_note(self.nid).items()), {"A": "a1", "B": "b1", "C": "c1"})


if __name__ == "__main__":
    unittest.main()
