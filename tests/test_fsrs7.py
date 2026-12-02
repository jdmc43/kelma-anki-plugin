"""The add-on's FSRS-7 matches the shared fsrs-rs v7.0.0 golden vectors."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from kelma import fsrs7

FIXTURE = Path(__file__).parent / "fixtures" / "fsrs-rs-7.0.0-vectors.json"
SHA256 = "49a2cc0a00547d6ae6fbfef8d717023144991dd0bf3e869f58e08e61f387176a"
RATINGS = {"again": 1, "hard": 2, "good": 3, "easy": 4}


class Fsrs7FixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        raw = FIXTURE.read_bytes()
        cls.digest = hashlib.sha256(raw).hexdigest()
        cls.fixture = json.loads(raw)
        cls.schedulers = {
            config["id"]: fsrs7.Scheduler(fsrs7.Config(
                parameters=tuple(config["parameters"]),
                desired_retention=config["desiredRetention"],
                learning_steps_seconds=tuple(config["learningStepsSeconds"]),
                relearning_steps_seconds=tuple(config["relearningStepsSeconds"]),
                maximum_interval=config["maximumInterval"],
            ))
            for config in cls.fixture["configurations"]
        }

    def close(self, actual: float, expected: float, message: str) -> None:
        tolerance = max(self.fixture["tolerance"]["absolute"], abs(expected) * self.fixture["tolerance"]["relative"])
        self.assertLessEqual(abs(actual - expected), tolerance, f"{message}: {actual} vs fsrs-rs {expected}")

    def memory(self, actual: fsrs7.Memory, expected: dict, message: str) -> None:
        self.close(actual.stability, expected["stability"], f"{message} stability")
        self.close(actual.difficulty, expected["difficulty"], f"{message} difficulty")
        self.close(actual.stability_fast, expected["stabilityFast"], f"{message} stabilityFast")

    def test_fixture_is_the_shared_pinned_file(self) -> None:
        self.assertEqual(SHA256, self.digest)
        self.assertEqual("7.0.0", self.fixture["oracle"]["packageVersion"])
        self.assertEqual(fsrs7.POLICY_VERSION, self.fixture["policy"]["version"])
        self.assertEqual(list(fsrs7.DEFAULT_PARAMETERS), self.fixture["defaultParameters"])

    def test_model_matches_every_single_step_vector(self) -> None:
        for case in self.fixture["modelCases"]:
            scheduler = self.schedulers[case["configurationId"]]
            previous = case["memory"] and fsrs7.Memory(
                case["memory"]["stability"], case["memory"]["difficulty"], case["memory"]["stabilityFast"])
            if previous and case["retrievability"] is not None:
                self.close(scheduler.model.retrievability(case["elapsedDays"], previous), case["retrievability"],
                           f"{case['name']} R")
            for label, expected in case["next"].items():
                rating = RATINGS[label]
                memory = (scheduler.model.next_memory(previous, case["elapsedDays"], rating)
                          if previous else scheduler.model.initial_memory(rating))
                self.memory(memory, expected["memory"], f"{case['name']}/{label}")
                self.close(scheduler.model.interval(memory, scheduler.config.desired_retention),
                           expected["intervalDays"], f"{case['name']}/{label} interval")

    def test_scheduler_matches_every_trajectory_exactly(self) -> None:
        for case in self.fixture["cases"]:
            scheduler = self.schedulers[case["configurationId"]]
            card = None
            for index, (review, expected) in enumerate(zip(case["reviews"], case["expected"])):
                name = f"{case['name']}#{index}"
                at = review["reviewedAtMillis"]
                if card is not None and expected["retrievabilityBefore"] is not None:
                    self.close(scheduler.retrievability(card, at), expected["retrievabilityBefore"], f"{name} R")
                card = scheduler.review(card, fsrs7.RATINGS[review["rating"]], at)
                self.memory(card.memory, expected["memory"], name)
                self.close(card.interval_days, expected["intervalDays"], f"{name} interval")
                self.assertEqual(expected["state"], card.state, name)
                self.assertEqual(expected["dueAtMillis"], card.due_at_ms, name)

    def test_invalid_parameters_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            fsrs7.validate_parameters(fsrs7.DEFAULT_PARAMETERS[:33])
        bad = list(fsrs7.DEFAULT_PARAMETERS)
        bad[1] = 0.05
        with self.assertRaises(ValueError):
            fsrs7.Model(bad)


if __name__ == "__main__":
    unittest.main()
