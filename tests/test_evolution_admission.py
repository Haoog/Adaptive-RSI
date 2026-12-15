"""Promotion feasibility at the normal evolution entry and in recorded evidence."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from adaptive_rsi.config import DEFAULTS, merge, validate
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.store import Store, encode


def all_winning_trials(cases_per_split, repeats, usage_known=True):
    return [{"case": f"{split}-{index}", "source": "real", "split": split, "repetition": repetition,
             "stable": {"pass": False, "tokens": 100, "usage_known": usage_known},
             "candidate": {"pass": True, "tokens": 50, "usage_known": usage_known}}
            for split in ("validation", "holdout") for index in range(cases_per_split)
            for repetition in range(repeats)]


class EvolutionAdmissionTest(unittest.TestCase):
    def test_impossible_plans_load_but_skip_before_reservation_or_calls(self):
        for size, repeats, blocker, best_p in (
                (2, 2, "insufficient_planned_families", 0.0625),
                (3, 1, "insufficient_repeats", 0.015625)):
            with self.subTest(size=size, repeats=repeats), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config = validate(merge(DEFAULTS, {"evolution": {
                    "min_cases_per_split": size, "repeats": repeats}}))
                store = Store(root / "state")
                try:
                    invoke, execute = Mock(), Mock()
                    runtime = SimpleNamespace(store=store, invoke=invoke, execute_candidate=execute,
                                              active_strategies=lambda project: [])
                    evolution = Evolution(runtime)
                    for split in ("validation", "holdout"):
                        for index in range(3):
                            name = f"{split}-{index}"
                            spec = {"task": name, "base": "HEAD", "repository": str(root), "checks": []}
                            store.execute("INSERT INTO cases VALUES (?,?,?,?,?,?,?)",
                                          (name, "p", name, split, encode(spec), 0, index))
                    store.execute("CREATE TRIGGER reject_candidate_insert BEFORE INSERT ON candidates "
                                  "BEGIN SELECT RAISE(ABORT, 'unexpected holdout reservation'); END")
                    run = {"id": "run", "config": encode(config)}
                    args = ({"id": "p"}, root, root / "run", run)
                    result = evolution.propose_and_evaluate(*args)
                    self.assertEqual(evolution.propose_and_evaluate(*args, force=True), result)
                    self.assertEqual(result["status"], "insufficient_evidence")
                    self.assertEqual(result["code"], "evolution_promotion_unattainable")
                    self.assertEqual(result["blockers"], [blocker])
                    self.assertEqual(result["max_consistent_family_wins"], size * 2)
                    self.assertEqual(result["best_possible_sign_test_p"], best_p)
                    self.assertEqual(store.setting("evolution-attempt:p")["reason"], result["reason"])
                    invoke.assert_not_called()
                    execute.assert_not_called()
                    self.assertEqual(store.query("SELECT * FROM candidates"), [])
                    self.assertEqual(store.query("SELECT * FROM calls"), [])
                    self.assertEqual(store.query("SELECT id FROM cases WHERE uses != 0"), [])
                    decision = Evolution.decide(all_winning_trials(size, repeats), config)
                    self.assertEqual(decision["decision"], "insufficient_evidence")
                    self.assertEqual(decision["sign_test_p"], best_p)
                finally:
                    store.close()

    def test_repeated_family_and_mixed_source_cannot_supply_independent_wins(self):
        trials = all_winning_trials(3, 2)
        for row in trials[:4]:
            row['family'] = 'same'
        self.assertEqual(Evolution.decide(trials, DEFAULTS)['decision'], 'insufficient_evidence')
        trials = all_winning_trials(3, 2)
        trials[0]['source'] = 'synthetic'
        self.assertEqual(Evolution.decide(trials, DEFAULTS)['decision'], 'insufficient_evidence')

    def test_real_wins_must_independently_clear_the_sign_test(self):
        self.assertIs(DEFAULTS['evolution']['allow_synthetic_promotion'], False)
        self.assertEqual(DEFAULTS['evolution']['ablation_cases'], 0)
        with self.assertRaises(ValueError):
            validate({'evolution': {'allow_synthetic_promotion': 1}})
        for count in (0, 1, 4, 5, 6):
            with self.subTest(real_wins=count):
                trials = all_winning_trials(3, 2)
                for row in trials[2 * count:]:
                    row['source'] = 'synthetic'
                result = Evolution.decide(trials, DEFAULTS)
                self.assertEqual(result['real_consistent_wins'], count)
                self.assertEqual(result['decision'], 'pass' if count >= 5 else 'insufficient_evidence')
                self.assertEqual(result['evidence_level'], 'real' if count >= 5 else
                                 'insufficient_real_evidence' if count else 'synthetic_only')
                config = validate({'evolution': {'allow_synthetic_promotion': True}})
                self.assertEqual(Evolution.decide(trials, config)['decision'], 'pass')
        for row in trials:
            del row['source']
        self.assertEqual(Evolution.decide(trials, DEFAULTS)['decision'], 'insufficient_evidence')

    def test_default_all_wins_pass_and_partial_usage_has_no_cost_ratio(self):
        trials = all_winning_trials(3, 2)
        known = Evolution.decide(trials, DEFAULTS)
        self.assertEqual(known["decision"], "pass")
        self.assertEqual(known["sign_test_p"], 0.015625)
        self.assertEqual(known["cost_ratio"], 0.5)

        for arm in ("stable", "candidate"):
            trials[0][arm]["usage_known"] = False
        partial = Evolution.decide(trials, DEFAULTS)
        self.assertEqual(partial["decision"], "pass")
        self.assertEqual(partial["cost_state"], "unknown_usage")
        self.assertFalse(partial["cost_comparable"])
        self.assertIsNone(partial["cost_ratio"])
        self.assertIn("ratio is unknown", partial["cost_warning"])
        self.assertNotIn("lower bound", partial["cost_warning"])
