"""Launch preparation, the JSON protocol, the optimization runner and the report."""

import json
import math
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sim_benchmark as sim
from tf2bench import bench, cli, demo, launch, mastercomfig, protocol, report, space, steam, vdf
from tf2bench.capture import markers
from tf2bench.errors import ConfigError
from tf2bench.optimize import runner
from tf2bench.optimize.runlog import RunLog


def write_demo(path: Path, ticks: int = 5241) -> Path:
    def text(value: bytes) -> bytes:
        return value.ljust(260, b"\0")
    path.write_bytes(b"HL2DEMO\0" + struct.pack("<ii", 3, 24) + text(b"server") + text(b"player") + text(b"pl_test")
                     + text(b"tf") + struct.pack("<fiii", ticks * 0.015, ticks, ticks, 0) + b"\0" * 64)
    return path


class Fixture:
    """A fake installation in a temporary directory."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        game = root / "Team Fortress 2"
        (game / "tf/cfg/overrides").mkdir(parents=True)
        (game / "tf.sh").write_text("#!/bin/sh\n")
        (root / "sniper").mkdir()
        (root / "sniper/run").write_text("#!/bin/sh\n")
        self.root = root
        self.demo = write_demo(root / "bench.dem")
        inst = steam.Installation(root, game, "123", root / "sniper")
        modules = {"lod": ("low", "high", "ultra"), "shadows": ("off", "on"), "fpscap": ("400", "unlimited"),
                   "vsync": ("off", "on")}
        comfig = mastercomfig.Mastercomfig(root / "x.vpk", "9.9.9", modules, {"fpscap": "400"}, {})
        user = mastercomfig.UserConfig("lod=ultra // mine\n", {"lod": "ultra"}, None)
        self.ctx = bench.Context(inst, comfig, user, steam.LaunchOptions("-novid", ("-novid",), {"MY": "1"}))

    def close(self):
        self.tmp.cleanup()


class WindowTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.header = demo.read_header(self.fixture.demo)

    def test_default_window_leaves_margins(self):
        self.assertEqual(bench.window_ticks(self.header, bench.BenchSpec(self.fixture.demo)), (200, 5000))

    def test_rejects_windows_that_cannot_be_measured(self):
        for start, end in ((100, 4000), (200, 500), (200, 5200)):
            with self.assertRaises(ConfigError):
                bench.window_ticks(self.header, bench.BenchSpec(self.fixture.demo, start_tick=start, end_tick=end))

    def test_time_estimate_counts_warmup_and_passes(self):
        one = bench.estimate_seconds(bench.BenchSpec(self.fixture.demo), self.header)
        two = bench.estimate_seconds(bench.BenchSpec(self.fixture.demo, segments=(bench.Segment(passes=2),)), self.header)
        cold = bench.estimate_seconds(bench.BenchSpec(self.fixture.demo, warmup_scale=0), self.header)
        self.assertAlmostEqual(two - one, 5100 * 0.015 + 5.0, places=6)
        self.assertLess(cold, one)
        self.assertTrue(100 < one < 160, one)


class OverlayTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.overlay = self.fixture.root / "overlay"
        self.header = demo.read_header(self.fixture.demo)

    def build(self, spec):
        bench.build_overlay(self.fixture.ctx, spec, self.overlay, self.header, *bench.window_ticks(self.header, spec))

    def actions(self, name):
        blocks = vdf.loads((self.overlay / name).read_text())["demoactions"].values()
        return [(int(b["starttick"]), b["commands"]) for b in blocks]

    def test_single_configuration_two_passes(self):
        overrides = {"lod": "low", "fpscap": "unlimited", "vsync": "off"}
        self.build(bench.BenchSpec(self.fixture.demo, segments=(bench.Segment(overrides, {"mat_queue_mode": "2"}, 2),)))
        modules = (self.overlay / "cfg/overrides/modules.cfg").read_text()
        self.assertTrue(modules.startswith("lod=ultra // mine\n"))
        self.assertEqual(mastercomfig.parse_assignments(modules), overrides)          # ours come last and win
        self.assertIn("echo TF2BENCH_GO", (self.overlay / "cfg/overrides/game_overrides.cfg").read_text())
        startup = (self.overlay / "cfg/tf2bench_run.cfg").read_text().splitlines()
        self.assertEqual(startup, ["echo TF2BENCH_BEGIN", "module_levels", "echo TF2BENCH_LEVELS_1", "mat_queue_mode 2",
                                   "playdemo tf2bench_w1"])
        self.assertEqual(self.actions("tf2bench_w1.vdm"),
                         [(30, "demo_timescale 4"), (5100, "demo_timescale 1; disconnect; playdemo tf2bench_p1")])
        first, second = self.actions("tf2bench_p1.vdm"), self.actions("tf2bench_p2.vdm")
        self.assertEqual([tick for tick, _ in first], [5, 100, 200, 5000, 5050, 5100])
        self.assertEqual(first[1][1], "echo TF2BENCH_PRE_1")
        self.assertEqual(first[-1][1], "disconnect; developer 0; playdemo tf2bench_p2")
        self.assertEqual(second[2][1], "echo TF2BENCH_START_2")
        self.assertEqual(second[-1][1], "disconnect; developer 0; echo TF2BENCH_DONE")
        for name in ("tf2bench_w1.dem", "tf2bench_p1.dem", "tf2bench_p2.dem"):
            self.assertEqual((self.overlay / name).read_bytes(), self.fixture.demo.read_bytes())

    def test_user_game_overrides_are_kept(self):
        (self.fixture.ctx.inst.tf_dir / "cfg/overrides/game_overrides.cfg").write_text("r_drawviewmodel 1\n")
        self.build(bench.BenchSpec(self.fixture.demo))
        self.assertEqual((self.overlay / "cfg/overrides/game_overrides.cfg").read_text(),
                         "r_drawviewmodel 1\necho TF2BENCH_GO\n")

    def test_several_configurations_are_applied_between_playbacks(self):
        a, b = bench.Segment({"lod": "low", "shadows": "off"}), bench.Segment({"lod": "ultra", "shadows": "on"})
        self.build(bench.BenchSpec(self.fixture.demo, segments=(a, b), warmup_scale=0))
        self.assertFalse((self.overlay / "tf2bench_w1.dem").exists())
        self.assertEqual(self.actions("tf2bench_p1.vdm")[-1][1], "disconnect; developer 0; exec tf2bench_seg2")
        self.assertEqual((self.overlay / "cfg/tf2bench_seg2.cfg").read_text().splitlines(),
                         ["lod=ultra", "shadows=on", "run_modules", "echo TF2BENCH_APPLY_2", "module_levels",
                          "echo TF2BENCH_LEVELS_2", "playdemo tf2bench_p2"])
        spec = bench.BenchSpec(self.fixture.demo, segments=(bench.Segment(passes=2), bench.Segment(passes=1)))
        self.assertEqual([spec.segment_of(i) for i in (1, 2, 3)], [1, 1, 2])
        self.assertEqual(spec.total_passes, 3)

    def test_preflight_rejects_bad_requests_before_touching_the_machine(self):
        ctx = self.fixture.ctx
        with self.assertRaises(ConfigError):
            bench.preflight(ctx, bench.BenchSpec(self.fixture.root / "missing.dem"))
        with self.assertRaises(ConfigError):
            bench.preflight(ctx, bench.BenchSpec(self.fixture.demo, segments=(bench.Segment({"lod": "extreme"}),)))
        mismatched = (bench.Segment({"lod": "low"}), bench.Segment({"shadows": "on"}))
        with self.assertRaises(ConfigError) as caught:
            bench.preflight(ctx, bench.BenchSpec(self.fixture.demo, segments=mismatched))
        self.assertIn("same modules", str(caught.exception))


class LaunchPlanTest(unittest.TestCase):
    def test_command_runs_the_game_inside_the_container_with_the_overlay(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        inst = fixture.ctx.inst
        overlay = fixture.root / "session" / launch.OVERLAY_MARK
        plan = launch.plan_launch(inst, overlay=overlay, session_dir=fixture.root / "session", user_args=("-novid",),
                                  console_log="c.log", exec_cfg="tf2bench_run", extra_env={"MANGOHUD": "1"})
        self.assertEqual(plan.argv, [str(inst.sniper_dir / "run"), f"--filesystem={fixture.root / 'session'}", "--",
                                     str(inst.game_root / "tf.sh"), "-steam", "-novid", "-insecure",
                                     "-insert_search_path", str(overlay), "+con_logfile", "c.log", "+exec", "tf2bench_run"])
        self.assertEqual(plan.cwd, inst.game_root)                # tf.sh picks the 64-bit binary relative to it
        self.assertEqual(plan.env["SteamAppId"], "440")
        self.assertEqual(plan.env["MANGOHUD"], "1")
        self.assertIn("MANGOHUD_CONFIG", plan.unset)
        self.assertIn(launch.OVERLAY_MARK, " ".join(plan.argv))  # how leftover benchmark games are recognised

    def test_missing_runtime_is_a_config_error(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        bare = steam.Installation(fixture.root, fixture.ctx.inst.game_root, "1", None)
        with self.assertRaises(ConfigError):
            launch.plan_launch(bare, overlay=fixture.root, session_dir=fixture.root, user_args=(), console_log="c",
                               exec_cfg="x")

    def test_flatpak_steam_uses_launch_alongside_steam(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fp_home = fake_home / ".var/app/com.valvesoftware.Steam"
            steam_root = fp_home / ".local/share/Steam"
            game = steam_root / "steamapps/common/Team Fortress 2"
            sniper = steam_root / "steamapps/common/SteamLinuxRuntime_sniper"
            client = sniper / "pressure-vessel/bin/steam-runtime-launch-client"
            work = fp_home / ".cache/tf2bench/run-1"
            overlay = work / launch.OVERLAY_MARK
            game.mkdir(parents=True)
            (game / "tf.sh").write_text("#!/bin/sh\n")
            client.parent.mkdir(parents=True)
            (sniper / "run").write_text("#!/bin/sh\n")
            client.write_text("#!/bin/sh\n")
            work.mkdir(parents=True)
            inst = steam.Installation(steam_root, game, "123", sniper)
            bus = "com.steampowered.PressureVessel.LaunchAlongsideSteam.Instance61"
            with mock.patch.object(Path, "home", return_value=fake_home), \
                 mock.patch.object(steam, "flatpak_launcher_bus", return_value=bus), \
                 mock.patch.object(launch, "_restricted_cpus", return_value=None):
                self.assertTrue(inst.is_flatpak)
                self.assertEqual(inst.sandbox_path(game),
                                 fake_home / ".local/share/Steam/steamapps/common/Team Fortress 2")
                self.assertEqual(inst.sandbox_path(work), fake_home / ".cache/tf2bench/run-1")
                plan = launch.plan_launch(inst, overlay=overlay, session_dir=work, user_args=("-vulkan",),
                                          console_log="c.log", exec_cfg="tf2bench_run", extra_env={"MANGOHUD": "1"})
            self.assertEqual(plan.argv[0:3], [str(client), f"--bus-name={bus}",
                                              f"--directory={fake_home / '.local/share/Steam/steamapps/common/Team Fortress 2'}"])
            self.assertIn("--pass-env=SteamAppId", plan.argv)
            self.assertIn("--pass-env=MANGOHUD", plan.argv)
            self.assertIn("--pass-env=MANGOHUD_CONFIG", plan.argv)
            self.assertIn("--pass-env=DISABLE_MANGOHUD", plan.argv)
            self.assertIn(str(fake_home / ".local/share/Steam/steamapps/common/SteamLinuxRuntime_sniper/run"), plan.argv)
            self.assertIn(f"--filesystem={fake_home / '.cache/tf2bench/run-1'}", plan.argv)
            self.assertEqual(plan.marker, str(fake_home / ".cache/tf2bench/run-1" / launch.OVERLAY_MARK))
            self.assertEqual(plan.argv[-10:], [
                str(fake_home / ".local/share/Steam/steamapps/common/Team Fortress 2/tf.sh"),
                "-steam", "-vulkan", "-insecure", "-insert_search_path",
                str(fake_home / ".cache/tf2bench/run-1" / launch.OVERLAY_MARK),
                "+con_logfile", "c.log", "+exec", "tf2bench_run",
            ])

    def test_flatpak_steam_preserves_restricted_cpu_affinity(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fp_home = fake_home / ".var/app/com.valvesoftware.Steam"
            steam_root = fp_home / ".local/share/Steam"
            game = steam_root / "steamapps/common/Team Fortress 2"
            sniper = steam_root / "steamapps/common/SteamLinuxRuntime_sniper"
            client = sniper / "pressure-vessel/bin/steam-runtime-launch-client"
            work = fp_home / ".cache/tf2bench/run-2"
            overlay = work / launch.OVERLAY_MARK
            game.mkdir(parents=True)
            (game / "tf.sh").write_text("#!/bin/sh\n")
            client.parent.mkdir(parents=True)
            (sniper / "run").write_text("#!/bin/sh\n")
            client.write_text("#!/bin/sh\n")
            work.mkdir(parents=True)
            inst = steam.Installation(steam_root, game, "123", sniper)
            bus = "com.steampowered.PressureVessel.LaunchAlongsideSteam.Instance61"
            with mock.patch.object(Path, "home", return_value=fake_home), \
                 mock.patch.object(steam, "flatpak_launcher_bus", return_value=bus), \
                 mock.patch.object(launch, "_restricted_cpus", return_value="0-3,8"):
                plan = launch.plan_launch(inst, overlay=overlay, session_dir=work, user_args=("-vulkan",),
                                          console_log="c.log", exec_cfg="tf2bench_run")
            last_sep = len(plan.argv) - 1 - plan.argv[::-1].index("--")
            self.assertEqual(plan.argv[last_sep + 1:last_sep + 4], ["taskset", "-c", "0-3,8"])


def fake_launch(fps_values, ok=True, error=None, warnings=()):
    passes = [bench.PassResult(i, 1, {"avg_fps": fps, "low_1pct_fps": fps / 2, "low_0p1pct_fps": fps / 3,
                                      "frametime_p99_ms": 1000 / fps * 2, "frametime_max_ms": 12.0, "frames": 1.0,
                                      "seconds": 72.0}, {"gpu_load": 77.0, "gpu_power": None}, 72.0, 72.0, fps, 5.0, None)
              for i, fps in enumerate(fps_values, 1)]
    return bench.LaunchResult(ok, error, passes if ok else [], {}, list(warnings), "2026-01-01T00:00:00Z", 1.0, 16.0,
                              120.0, "/tmp/x")


class ProtocolTest(unittest.TestCase):
    def test_object_follows_the_schedbench_metric_protocol(self):
        spec = bench.BenchSpec(Path("demo.dem"), segments=(bench.Segment({"lod": "low"}, passes=2),))
        result = bench.BenchResult(spec, [fake_launch([400.0, 396.0]), fake_launch([], ok=False, error="boom"),
                                          fake_launch([390.0, 394.0], warnings=["w"])], "/tmp/out")
        payload = json.loads(json.dumps(protocol.metric_object(result)))
        self.assertEqual(set(payload), {"metrics", "details"})
        self.assertEqual(set(payload["metrics"]), set(protocol.METRICS))
        for name, item in payload["metrics"].items():
            self.assertEqual(set(item), {"value", "unit", "direction"})
            self.assertIsInstance(item["value"], float)
            self.assertTrue(math.isfinite(item["value"]))
            self.assertIn(item["direction"], ("higher", "lower", "neutral"))
        self.assertAlmostEqual(payload["metrics"]["avg_fps"]["value"], (398.0 + 392.0) / 2)      # mean of launch means
        self.assertEqual(payload["metrics"]["frametime_p99_ms"]["direction"], "lower")
        details = payload["details"]
        self.assertEqual((details["launches"], details["launches_ok"]), (3, 2))
        self.assertEqual(details["errors"], ["boom"])
        self.assertEqual(details["warnings"], ["w"])
        self.assertEqual(details["telemetry"], {"gpu_load": 77.0})

    def test_no_data_means_no_metrics_rather_than_zeroes(self):
        spec = bench.BenchSpec(Path("demo.dem"))
        payload = protocol.metric_object(bench.BenchResult(spec, [fake_launch([], ok=False, error="x")], "/tmp/out"))
        self.assertEqual(payload["metrics"], {})


class RunnerTest(unittest.TestCase):
    """The real runner and run log, with only the game launch replaced by the simulated world."""

    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.world = sim.World({"lod": ["low", "high", "ultra"], "shadows": ["off", "on"]},
                               {"lod": [0.0, 0.0, 0.3], "shadows": [0.0, 0.2]}, launch_sd=1e-5, pass_sd=1e-5)
        self.simulator = sim.Simulator(self.world)
        self.fail_next = 0
        metadata = {"forced": {"fpscap": "unlimited", "vsync": "off"}, "groups": {"visual": ["lod", "shadows"]},
                    "pinned": {"modules": ["fpscap", "vsync"]}}
        self.search = space.build(self.fixture.ctx.comfig, metadata=metadata)
        self.template = bench.BenchSpec(self.fixture.demo, mute=True)

    def launch(self, ctx, spec, session_dir, progress=None):
        segment = spec.segments[0]
        self.assertEqual(segment.overrides["fpscap"], "unlimited")
        if self.fail_next:
            self.fail_next -= 1
            return fake_launch([], ok=False, error="the game exited")
        config = {m: segment.overrides.get(m, "low" if m == "lod" else "off") for m in self.world.ladders}
        from tf2bench.optimize import strategy
        record = self.simulator.run(strategy.Planned("k", "s", config, segment.passes, ""))
        return fake_launch([p["avg_fps"] for p in record.pass_metrics])

    def run_to_end(self, directory, params):
        header = runner.build_header(self.fixture.ctx, self.search, params, self.template)
        log = RunLog.create(directory, header)
        events = []
        with mock.patch.object(bench, "run_launch", self.launch):
            evaluation = runner.run(self.fixture.ctx, log, self.template, lambda kind, data: events.append((kind, data)))
        return log, evaluation, events

    def test_runs_to_a_recommendation_and_writes_a_report(self):
        directory = self.fixture.root / "run"
        self.fail_next = 1
        log, evaluation, events = self.run_to_end(directory, {"mode": "optimize"})
        result = evaluation.result
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["recommended"], {"lod": "high", "shadows": "off"})
        self.assertEqual(sum(1 for r in log.launches if not r.ok), 1)                 # the failed launch was repeated
        self.assertTrue(any(kind == "decision" and data["type"] == "confirm" for kind, data in events))
        reopened = RunLog.open(directory)                                             # everything is on disk
        self.assertEqual(len(reopened.launches), len(log.launches))
        self.assertEqual(len(reopened.decisions), len(log.decisions))
        written = report.write(reopened, evaluation, "lod=ultra // mine\nbind f1 say\n")
        text = (directory / report.REPORT_NAME).read_text()
        self.assertIn("PASS", text)
        self.assertIn("| lod | visual | ultra | **high** | low | ultra |", text)
        config = (directory / report.CONFIG_NAME).read_text()
        self.assertEqual(config.splitlines()[0], "bind f1 say")
        self.assertEqual(mastercomfig.parse_assignments(config), {"lod": "high", "shadows": "off"})
        self.assertEqual(len(written), 2)
        target, backup = report.apply(directory, self.fixture.ctx.inst.tf_dir)
        self.assertEqual(target.read_text(), config)
        self.assertIsNone(backup)                                                     # there was no file to back up
        target.write_text("old\n")
        _, backup = report.apply(directory, self.fixture.ctx.inst.tf_dir)
        self.assertEqual(backup.read_text(), "old\n")

    def test_resume_continues_from_the_log(self):
        directory = self.fixture.root / "run"
        header = runner.build_header(self.fixture.ctx, self.search, {"mode": "screen"}, self.template)
        log = RunLog.create(directory, header)
        calls = 0

        def interrupted(ctx, spec, session_dir, progress=None):
            nonlocal calls
            calls += 1
            if calls > 7:
                raise KeyboardInterrupt
            return self.launch(ctx, spec, session_dir, progress)

        with mock.patch.object(bench, "run_launch", interrupted), self.assertRaises(KeyboardInterrupt):
            runner.run(self.fixture.ctx, log, self.template, lambda *_: None)
        resumed = RunLog.open(directory)
        self.assertEqual(len(resumed.launches), 7)
        template = runner.template_from_header(resumed.header)
        self.assertEqual((template.demo, template.mute, template.start_tick, template.end_tick),
                         (self.fixture.demo, True, 200, 5000))
        self.assertEqual(runner.check_resumable(self.fixture.ctx, resumed.header, template), [])
        with mock.patch.object(bench, "run_launch", self.launch):
            evaluation = runner.run(self.fixture.ctx, resumed, template, lambda *_: None)
        self.assertEqual(evaluation.result["recommended"], {"lod": "low", "shadows": "off"})   # screen mode: ultra costs
        with self.assertRaises(ConfigError):
            RunLog.create(directory, header)

    def test_repeated_failures_stop_the_invocation_but_not_the_run(self):
        from tf2bench.errors import MeasurementError
        directory = self.fixture.root / "run"
        log = RunLog.create(directory, runner.build_header(self.fixture.ctx, self.search, {"mode": "screen"}, self.template))
        self.fail_next = 3
        with mock.patch.object(bench, "run_launch", self.launch), self.assertRaises(MeasurementError) as caught:
            runner.run(self.fixture.ctx, log, self.template, lambda *_: None)
        self.assertIn("--resume", str(caught.exception))
        resumed = RunLog.open(directory)
        self.assertEqual([r.ok for r in resumed.launches], [False, False, False])
        with mock.patch.object(bench, "run_launch", self.launch):
            evaluation = runner.run(self.fixture.ctx, resumed, self.template, lambda *_: None)
        self.assertTrue(evaluation.finished)                                          # earlier failures do not block it

    def test_relative_run_directories_become_absolute(self):
        import os
        directory = self.fixture.root / "relative-run"
        previous = os.getcwd()
        os.chdir(self.fixture.root)
        try:
            created = RunLog.create(Path("relative-run"), {"params": {}})
            self.assertTrue(created.directory.is_absolute())
            self.assertTrue(RunLog.open(Path("relative-run")).directory.is_absolute())
        finally:
            os.chdir(previous)
        self.assertTrue(directory.is_dir())

    def test_a_changed_machine_blocks_resuming(self):
        header = runner.build_header(self.fixture.ctx, self.search, {}, self.template)
        header["game_build"] = "older"
        with self.assertRaises(ConfigError):
            runner.check_resumable(self.fixture.ctx, header, self.template)
        self.assertEqual(len(runner.check_resumable(self.fixture.ctx, header, self.template, force=True)), 1)
        opts_header = runner.build_header(self.fixture.ctx, self.search, {}, self.template)
        opts_header["bench"]["launch_options"] = "SDL_VIDEODRIVER=wayland %command% -vulkan"
        with self.assertRaises(ConfigError) as caught:
            runner.check_resumable(self.fixture.ctx, opts_header, self.template)
        self.assertIn("launch options", str(caught.exception))

    def test_estimate_is_plausible(self):
        full = runner.estimate(self.search, {"mode": "optimize"}, self.template)
        quick = runner.estimate(self.search, {"mode": "screen"}, self.template)
        self.assertGreater(full["launches"], quick["launches"])
        self.assertGreater(full["hours"], 0.5)


class ReportTest(unittest.TestCase):
    def test_recommended_config_keeps_everything_that_is_not_searched(self):
        text = "lighting=ultra\n// my notes\nlod=ultra\nfpscap=1000\n\n"
        out = report.recommended_modules_cfg(text, {"lod": "high", "shadows": "low"}, ["shadows", "lod"])
        lines = out.splitlines()
        self.assertEqual(lines[:3], ["lighting=ultra", "// my notes", "fpscap=1000"])
        self.assertTrue(lines[3].startswith("// --- chosen by tf2bench"))
        self.assertEqual(lines[4:], ["shadows=low", "lod=high"])
        again = report.recommended_modules_cfg(out, {"lod": "medium", "shadows": "off"}, ["shadows", "lod"])
        self.assertEqual(sum(1 for line in again.splitlines() if "chosen by tf2bench" in line), 1)

    def test_apply_needs_a_finished_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                report.apply(Path(tmp), Path(tmp))


class CliTest(unittest.TestCase):
    def test_builtin_profiles_load_and_unknown_options_are_errors(self):
        self.assertEqual(cli.load_profile("optimize")["search"]["mode"], "optimize")
        self.assertEqual(cli.load_profile("screen")["search"]["mode"], "screen")
        with self.assertRaises(ConfigError):
            cli.load_profile("no-such-profile")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.toml"
            path.write_text("[search]\ntolerence = 0.01\n")
            with self.assertRaises(ConfigError) as caught:
                cli.load_profile(str(path))
            self.assertIn("tolerence", str(caught.exception))

    def test_argument_parsing(self):
        args = cli.build_parser().parse_args(["run", "--set", "lod=low", "--set", "shadows=off", "--passes", "3", "--json"])
        self.assertEqual((args.set, args.passes, args.json, args.launches), (["lod=low", "shadows=off"], 3, True, 1))
        self.assertEqual(cli.parse_pairs(args.set, "--set"), {"lod": "low", "shadows": "off"})
        with self.assertRaises(ConfigError):
            cli.parse_pairs(["nonsense"], "--set")
        self.assertEqual(cli.build_parser().parse_args(["optimize", "-c", "screen", "--only", "lod"]).profile, "screen")

    def test_marker_tokens_used_by_the_overlay_are_what_the_tail_parses(self):
        self.assertEqual(markers.token("LEVELS", 2), "TF2BENCH_LEVELS_2")


if __name__ == "__main__":
    unittest.main()
