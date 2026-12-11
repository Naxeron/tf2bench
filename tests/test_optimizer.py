"""The optimizer: its numerical routines, and the search against a simulated game."""

import math
import random
import unittest

import sim_benchmark as sim
from tf2bench.optimize import design, mathx, strategy
from tf2bench.optimize.runlog import LaunchRecord, RunLog


class MathTest(unittest.TestCase):
    def test_student_t_quantiles_match_tables(self):
        for p, df, expected in ((0.975, 10, 2.228139), (0.99, 4, 3.746947), (0.95, 1, 6.313752),
                                (0.99, 30, 2.457262), (0.995, 7, 3.499483), (0.9, 20, 1.325341), (0.5, 3, 0.0),
                                (0.025, 10, -2.228139)):
            self.assertAlmostEqual(mathx.t_ppf(p, df), expected, places=3)

    def test_t_cdf_and_sf_are_complements(self):
        for t in (-3.0, -0.5, 0.0, 1.7, 4.2):
            self.assertAlmostEqual(mathx.t_cdf(t, 7) + mathx.t_sf(t, 7), 1.0, places=12)
        self.assertAlmostEqual(mathx.t_sf(2.228139, 10), 0.025, places=5)
        self.assertAlmostEqual(mathx.t_cdf(mathx.t_ppf(0.9, 5), 5), 0.9, places=9)

    def test_f_tail(self):
        self.assertAlmostEqual(mathx.f_sf(4.964603, 1, 10), 0.05, places=4)
        self.assertEqual(mathx.f_sf(0.0, 3, 9), 1.0)

    def test_least_squares_recovers_exact_coefficients(self):
        rng = random.Random(4)
        rows = [[1.0, rng.random(), rng.random()] for _ in range(12)]
        y = [2.0 - 3.0 * r[1] + 0.5 * r[2] for r in rows]
        fit = mathx.least_squares(rows, y)
        for got, want in zip(fit.coefficients, (2.0, -3.0, 0.5)):
            self.assertAlmostEqual(got, want, places=9)
        self.assertAlmostEqual(fit.rss, 0.0, places=12)
        self.assertEqual(fit.df, 9)

    def test_invert(self):
        inverse = mathx.invert([[4.0, 7.0], [2.0, 6.0]])
        for got, want in zip(sum(inverse, []), (0.6, -0.7, -0.2, 0.4)):
            self.assertAlmostEqual(got, want, places=12)
        with self.assertRaises(ValueError):
            mathx.invert([[1.0, 2.0], [2.0, 4.0]])

    def test_benjamini_hochberg(self):
        self.assertEqual(mathx.benjamini_hochberg([0.001, 0.008, 0.039, 0.041, 0.6], 0.05), [True, True, False, False, False])
        self.assertEqual(mathx.benjamini_hochberg([0.5, 0.9], 0.1), [False, False])

    def test_orthogonal_designs_are_balanced_and_orthogonal(self):
        for runs in design.SIZES:
            rows = design.paley(runs)
            self.assertEqual((len(rows), len(rows[0])), (runs, runs - 1))
            signs = [[1 if cell else -1 for cell in row] for row in rows]
            for a in range(runs - 1):
                self.assertEqual(sum(row[a] for row in signs), 0, f"column {a} of the {runs}-run design is unbalanced")
                for b in range(a + 1, runs - 1):
                    self.assertEqual(sum(row[a] * row[b] for row in signs), 0)

    def test_design_size_leaves_room_for_error(self):
        self.assertEqual([design.runs_for(k) for k in (1, 4, 5, 8, 16, 20, 28, 29)], [8, 8, 12, 12, 20, 24, 32, 44])
        with self.assertRaises(ValueError):
            design.runs_for(80)


def small_world(**overrides) -> sim.World:
    """Six modules: two free, one costly at the top only, one costly everywhere, one whose lowest
    level is slower than the rest, one binary and costly."""
    ladders = {"free_a": ["l0", "l1", "l2"], "free_b": ["l0", "l1"], "top_costs": ["l0", "l1", "l2", "l3"],
               "all_cost": ["l0", "l1", "l2"], "slow_floor": ["l0", "l1", "l2"], "switch": ["off", "on"]}
    cpu = {"top_costs": [0.0, 0.0, 0.0, 0.20], "all_cost": [0.0, 0.10, 0.30], "slow_floor": [0.08, 0.0, 0.0],
           "switch": [0.0, 0.15]}
    return sim.World(ladders, cpu, **overrides)


BEST = {"free_a": "l2", "free_b": "l1", "top_costs": "l2", "all_cost": "l0", "slow_floor": "l2", "switch": "off"}


class NoiselessSearchTest(unittest.TestCase):
    QUIET = dict(launch_sd=1e-5, pass_sd=1e-5)

    def test_finds_the_best_free_level_of_every_module(self):
        evaluation, simulator = sim.optimize(small_world(**self.QUIET), mode="optimize")
        result = evaluation.result
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["recommended"], BEST)
        self.assertEqual(result["base"]["slow_floor"], "l2")        # the faster level became the base
        self.assertIn("all_cost", result["dropped"])
        self.assertLess(len(simulator.launches), 80)

    def test_screen_mode_only_decides_top_or_lowest(self):
        evaluation, _ = sim.optimize(small_world(**self.QUIET), mode="screen")
        result = evaluation.result
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["recommended"]["top_costs"], "l0")  # top costs FPS and screen mode does not step down
        self.assertEqual(result["recommended"]["free_a"], "l2")
        self.assertEqual(result["recommended"]["switch"], "off")

    def test_everything_free(self):
        world = sim.World({f"m{i}": ["a", "b", "c"] for i in range(8)}, **self.QUIET)
        result = sim.optimize(world, mode="optimize")[0].result
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["recommended"], {f"m{i}": "c" for i in range(8)})

    def test_nothing_free(self):
        ladders = {f"m{i}": ["a", "b"] for i in range(5)}
        world = sim.World(ladders, {name: [0.0, 0.2] for name in ladders}, **self.QUIET)
        result = sim.optimize(world, mode="optimize")[0].result
        self.assertEqual(result["verdict"], "NOTHING_FREE")
        self.assertEqual(result["recommended"], {name: "a" for name in ladders})

    def test_gpu_bottleneck_that_only_appears_in_combination(self):
        # Each GPU upgrade is free alone (CPU-bound at 2 ms); together they push the GPU past the CPU.
        ladders = {f"gpu{i}": ["off", "on"] for i in range(6)} | {"cpu_free": ["a", "b"]}
        world = sim.World(ladders, gpu_cost={f"gpu{i}": [0.0, 0.3] for i in range(6)}, base_gpu_ms=1.0, **self.QUIET)
        evaluation, _ = sim.optimize(world, mode="optimize")
        result = evaluation.result
        self.assertIn(result["verdict"], ("PASS", "BORDERLINE"))
        recommended = result["recommended"]
        self.assertGreaterEqual(world.true_fps(recommended), 0.99 * world.true_fps(result["base"]))
        self.assertEqual(recommended["cpu_free"], "b")
        self.assertEqual(sum(recommended[f"gpu{i}"] == "on" for i in range(6)), 3)     # 1.0 + 3 x 0.3 < 2.0 ms
        self.assertTrue(any(e["type"] == "repair" for e in evaluation.events))

    def test_current_configuration_is_measured_for_the_report(self):
        world = small_world(current={**BEST, "all_cost": "l2"}, **self.QUIET)
        result = sim.optimize(world, mode="screen")[0].result
        self.assertAlmostEqual(result["current_fps"], world.true_fps(world.current), delta=0.5)
        self.assertGreater(result["gain_over_current_pct"], 5.0)


class NoisySearchTest(unittest.TestCase):
    def test_never_recommends_a_configuration_that_loses_more_than_the_tolerance(self):
        for seed in range(6):
            world = sim.typical_world(seed=seed, launch_sd=0.001, pass_sd=0.0068)
            evaluation, _ = sim.optimize(world, mode="optimize", seed=seed)
            result = evaluation.result
            fastest = max(world.true_fps(result["base"]), world.true_fps(sim.best_free(world)))
            loss = 1.0 - world.true_fps(result["recommended"]) / fastest
            self.assertLess(loss, 0.01, f"seed {seed}: true loss {loss:.3%} with verdict {result['verdict']}")
            if result["verdict"] == "PASS":
                best = sim.best_free(world)
                self.assertGreaterEqual(sum(result["recommended"][m] == best[m] for m in best), 26)

    def test_too_much_noise_stops_instead_of_loosening_the_tolerance(self):
        world = sim.typical_world(seed=1, launch_sd=0.02, pass_sd=0.01)
        evaluation, simulator = sim.optimize(world, mode="optimize")
        self.assertEqual(evaluation.result["verdict"], "NOT_CERTIFIABLE")
        self.assertEqual(len(simulator.launches), 6)                 # calibration only
        self.assertIn("--tolerance", evaluation.result["message"])
        proceeded, _ = sim.optimize(world, mode="optimize", proceed_anyway=True)
        self.assertNotEqual(proceeded.result["verdict"], "NOT_CERTIFIABLE")
        coarse, _ = sim.optimize(world, mode="screen")              # the coarse mode warns and carries on
        self.assertNotEqual(coarse.result["verdict"], "NOT_CERTIFIABLE")
        self.assertTrue(any(e["id"] == "warning/resolution-screen" for e in coarse.events))

    def test_an_extra_pass_is_added_when_that_makes_the_tolerance_certifiable(self):
        # Pass noise of 1.05% and no launch noise: two passes certify about 1.09%, three about 0.94%.
        world = sim.World({"m": ["a", "b"], "n": ["a", "b"]})
        header = world.header(mode="optimize")

        def record(key, config, base):
            passes = [{"avg_fps": math.exp(math.log(base) + shift)} for shift in (-0.0105, 0.0, 0.0105)]
            return LaunchRecord(id=1, key=key, stage="calibrate", config=config, passes=3, ok=True,
                                started=1000.0 + len(key), duration=100.0, pass_metrics=passes)

        launches = [record("cal/ceiling/1", {"m": "b", "n": "b"}, 300.0)]
        launches += [record(f"cal/floor/{i}", {"m": "a", "n": "a"}, 400.0) for i in range(1, 6)]
        evaluation = strategy.evaluate(header, launches)
        self.assertEqual(evaluation.stats["main_passes"], 3)
        self.assertLess(evaluation.stats["certifiable_pct"], 1.0)
        self.assertEqual((evaluation.next.key, evaluation.next.passes), ("screen/1/ref/1", 3))

    def test_drift_and_disturbed_launches_do_not_break_the_guarantee(self):
        for extra in ({"drift_per_hour": -0.01}, {"outlier_rate": 0.05}):
            world = sim.typical_world(seed=3, launch_sd=0.001, pass_sd=0.005, **extra)
            result = sim.optimize(world, mode="optimize", seed=3)[0].result
            fastest = max(world.true_fps(result["base"]), world.true_fps(sim.best_free(world)))
            self.assertLess(1.0 - world.true_fps(result["recommended"]) / fastest, 0.01, extra)


class ConfirmTest(unittest.TestCase):
    def test_a_true_loss_at_the_tolerance_rarely_passes(self):
        # One upgrade that costs exactly the tolerance; the confirm test may pass it about 5% of the time.
        cost_ms = 2.0 * (1.0 / 0.99 - 1.0)
        passed, runs = 0, 120
        for seed in range(runs):
            world = sim.World({"m": ["a", "b"]}, {"m": [0.0, cost_ms]}, launch_sd=0.002, pass_sd=0.004, seed=seed)
            header = world.header(mode="optimize", seed=seed, proceed_anyway=True)
            simulator = sim.Simulator(world)
            verdict = None
            for _ in range(200):
                run = strategy._Run(header, simulator.launches)
                try:
                    run.calibrate()
                    verdict = run._paired("confirm/1", {"m": "b"}, *strategy.LOOKS["optimize"], "test")[0]
                    break
                except strategy._Need as need:
                    simulator.run(need.planned)
            passed += verdict == "PASS"
        self.assertLessEqual(passed / runs, 0.10)

    def test_a_free_upgrade_usually_passes(self):
        # The search drops an upgrade when its cost looks detectable, so a free one is lost now and then.
        kept = 0
        for seed in range(12):
            world = sim.World({"m": ["a", "b"]}, launch_sd=0.001, pass_sd=0.004, seed=seed)
            result = sim.optimize(world, mode="optimize", seed=seed)[0].result
            if result["recommended"] == {"m": "b"}:
                kept += 1
                self.assertIn(result["verdict"], ("PASS", "FASTEST"))
                self.assertLess(result["loss_pct"]["upper"], 1.0)
        self.assertGreaterEqual(kept, 9)


class ReplayTest(unittest.TestCase):
    def test_resuming_after_any_launch_gives_the_same_decisions(self):
        world = small_world(launch_sd=0.001, pass_sd=0.003, seed=7)
        full, simulator = sim.optimize(world, mode="optimize", seed=7)
        header = world.header(mode="optimize", seed=7)
        keys = [record.key for record in simulator.launches]
        for cut in range(0, len(keys), 5):
            evaluation = strategy.evaluate(header, simulator.launches[:cut])
            self.assertFalse(evaluation.finished)
            self.assertEqual(evaluation.next.key, keys[cut], f"after {cut} launches")
        again = strategy.evaluate(header, list(simulator.launches))
        self.assertTrue(again.finished)
        self.assertEqual(again.result["recommended"], full.result["recommended"])
        self.assertEqual([e["id"] for e in again.events], [e["id"] for e in full.events])

    def test_every_launch_asked_for_is_used_by_the_final_decisions(self):
        # Verdicts must not change once later references arrive, or earlier launches are stranded.
        for seed in range(8):
            world = sim.typical_world(seed=seed, launch_sd=0.001, pass_sd=0.0068)
            evaluation, simulator = sim.optimize(world, mode="optimize", seed=seed)
            self.assertEqual(evaluation.stats["unused_launches"], 0, f"seed {seed}")
            self.assertEqual(len({r.key for r in simulator.launches}), len(simulator.launches))

    def test_a_stored_launch_of_another_configuration_is_measured_again(self):
        world = small_world(launch_sd=1e-5, pass_sd=1e-5)
        header = world.header(mode="screen")
        first = strategy.evaluate(header, []).next
        stale = LaunchRecord(id=1, key=first.key, stage=first.stage, config={**first.config, "switch": "off"},
                             passes=first.passes, ok=True, pass_metrics=[{"avg_fps": 400.0}] * first.passes)
        self.assertNotEqual(stale.config, first.config)
        self.assertEqual(strategy.evaluate(header, [stale]).next.key, first.key)
        short = LaunchRecord(id=1, key=first.key, stage=first.stage, config=first.config, passes=1, ok=True,
                             pass_metrics=[{"avg_fps": 400.0}])
        self.assertEqual(strategy.evaluate(header, [short]).next.key, first.key)     # too few passes

    def test_a_failed_launch_is_never_data_and_is_asked_for_again(self):
        world = small_world(launch_sd=1e-5, pass_sd=1e-5)
        header = world.header(mode="screen")
        first = strategy.evaluate(header, []).next
        failed = [LaunchRecord(id=i, key=first.key, stage=first.stage, config=first.config, passes=first.passes,
                               ok=False, error="the game exited") for i in range(1, 6)]
        again = strategy.evaluate(header, failed)
        self.assertEqual((again.next.key, again.stats["launches_ok"]), (first.key, 0))

    def test_launch_statistic_is_the_mean_log_of_the_first_passes(self):
        record = LaunchRecord(id=1, key="k", stage="s", config={}, passes=3, ok=True,
                              pass_metrics=[{"avg_fps": 100.0}, {"avg_fps": 400.0}, {"avg_fps": 50.0}])
        self.assertAlmostEqual(record.y("avg_fps", 2), math.log(200.0))
        self.assertAlmostEqual(record.y("avg_fps", 1), math.log(100.0))
        self.assertIsNone(record.y("avg_fps", 4))
        self.assertIsNone(record.y("low_1pct_fps", 1))

    def test_budget_hours_is_replay_deterministic(self):
        # Set budget tight enough to cross during refine/confirm; replay must stay consistent with zero unused launches.
        world = small_world(launch_sd=0.001, pass_sd=0.004, seed=4, launch_seconds=180.0)
        full, simulator = sim.optimize(world, mode="optimize", seed=4, budget_hours=1.5)
        self.assertEqual(full.stats["unused_launches"], 0)
        header = world.header(mode="optimize", seed=4, budget_hours=1.5)
        keys = [r.key for r in simulator.launches]
        for cut in range(len(keys)):
            ev = strategy.evaluate(header, simulator.launches[:cut])
            self.assertFalse(ev.finished)
            self.assertEqual(ev.next.key, keys[cut], f"budget replay diverged at launch {cut}")

    def test_boundary_retest_emits_distinct_event_id_for_runlog(self):
        import tempfile
        from pathlib import Path
        world = sim.World({"m": ["low", "high", "ultra"]}, {"m": [0.0, 0.0, 0.25]},
                          launch_sd=1e-5, pass_sd=1e-5, seed=1)
        header = world.header(mode="optimize", seed=1)
        simulator = sim.Simulator(world)
        with tempfile.TemporaryDirectory() as tmp:
            log = RunLog.create(Path(tmp) / "run", header)
            for _ in range(100):
                ev = strategy.evaluate(header, log.launches)
                log.record_decisions(ev.events)
                if ev.finished:
                    break
                log.append(simulator.run(ev.next))
            ids = [e["id"] for e in log.decisions]
            self.assertIn("screen/m=ultra", ids)
            self.assertIn("screen/boundary/m=ultra", ids)

    def test_failed_launch_with_zero_started_does_not_poison_t0(self):
        world = small_world(launch_sd=1e-5, pass_sd=1e-5)
        header = world.header(mode="screen")
        failed = LaunchRecord(id=1, key="cal/ceiling/1", stage="calibrate", config=None, passes=3,
                              ok=False, error="boom", started=0.0)
        good = LaunchRecord(id=2, key="cal/ceiling/1", stage="calibrate", config={n: lv[-1] for n, lv in world.ladders.items()},
                            passes=3, ok=True, started=1_700_000_000.0, pass_metrics=[{"avg_fps": 400.0}] * 3)
        run = strategy._Run(header, [failed, good])
        self.assertEqual(run.t0, 1_700_000_000.0)

    def test_screen_mode_borderline_does_not_emit_zero_detectable_warning(self):
        world = sim.World({"m": ["a", "b"]}, {"m": [0.0, 0.008]}, launch_sd=0.005, pass_sd=0.005, seed=2)
        evaluation, _ = sim.optimize(world, mode="screen", seed=2)
        resolution_warnings = [e["message"] for e in evaluation.events if e["id"] == "warning/resolution"]
        self.assertEqual(resolution_warnings, [])


if __name__ == "__main__":
    unittest.main()
