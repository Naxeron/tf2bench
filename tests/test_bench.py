"""Launch preparation, vanilla/mastercomfig overlays, JSON protocol, paired compare, and CLI."""

import json
import math
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tf2bench import bench, cli, demo, launch, mastercomfig, protocol, steam, vdf
from tf2bench.capture import markers
from tf2bench.errors import ConfigError


def write_demo(path: Path, ticks: int = 5241) -> Path:
    def text(value: bytes) -> bytes:
        return value.ljust(260, b"\0")
    path.write_bytes(b"HL2DEMO\0" + struct.pack("<ii", 3, 24) + text(b"server") + text(b"player") + text(b"pl_test")
                     + text(b"tf") + struct.pack("<fiii", ticks * 0.015, ticks, ticks, 0) + b"\0" * 64)
    return path


class Fixture:
    """A fake installation in a temporary directory."""

    def __init__(self, *, with_comfig: bool = True):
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
        if with_comfig:
            modules = {"lod": ("low", "high", "ultra"), "shadows": ("off", "on"), "fpscap": ("400", "unlimited"),
                       "vsync": ("off", "on")}
            comfig = mastercomfig.Mastercomfig(root / "x.vpk", "9.9.9", modules, {"fpscap": "400"}, {})
            user = mastercomfig.UserConfig("lod=ultra // mine\n", {"lod": "ultra"}, None)
        else:
            comfig = None
            user = mastercomfig.UserConfig("", {}, None)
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

    def build(self, spec, ctx=None):
        bench.build_overlay(ctx or self.fixture.ctx, spec, self.overlay, self.header, *bench.window_ticks(self.header, spec))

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

    def test_vanilla_overlay_works_without_mastercomfig(self):
        vanilla = Fixture(with_comfig=False)
        self.addCleanup(vanilla.close)
        overlay = vanilla.root / "vanilla_overlay"
        spec = bench.BenchSpec(
            vanilla.demo,
            segments=(
                bench.Segment(cvars={"r_occlusion": "0"}, passes=1),
                bench.Segment(cvars={"r_occlusion": "1"}, passes=1),
            ),
            warmup_scale=0,
        )
        hdr = demo.read_header(vanilla.demo)
        bench.build_overlay(vanilla.ctx, spec, overlay, hdr, *bench.window_ticks(hdr, spec))
        self.assertFalse((overlay / "cfg/overrides/modules.cfg").exists())
        self.assertFalse((overlay / "cfg/overrides/game_overrides.cfg").exists())
        self.assertEqual((overlay / "cfg/tf2bench_run.cfg").read_text().splitlines(),
                         ["echo TF2BENCH_BEGIN", "fps_max 0", "mat_vsync 0", "r_occlusion 0", "playdemo tf2bench_p1"])
        self.assertEqual((overlay / "cfg/tf2bench_seg2.cfg").read_text().splitlines(),
                         ["r_occlusion 1", "echo TF2BENCH_APPLY_2", "playdemo tf2bench_p2"])
        # Explicit user fps_max cvar overrides the default forced fps_max 0.
        overlay2 = vanilla.root / "vanilla_overlay2"
        spec2 = bench.BenchSpec(vanilla.demo, segments=(bench.Segment(cvars={"fps_max": "300"}),), warmup_scale=0)
        bench.build_overlay(vanilla.ctx, spec2, overlay2, hdr, *bench.window_ticks(hdr, spec2))
        self.assertEqual((overlay2 / "cfg/tf2bench_run.cfg").read_text().splitlines(),
                         ["echo TF2BENCH_BEGIN", "fps_max 300", "mat_vsync 0", "playdemo tf2bench_p1"])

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

        vanilla = Fixture(with_comfig=False)
        self.addCleanup(vanilla.close)
        with self.assertRaises(ConfigError) as caught_v:
            bench.preflight(vanilla.ctx, bench.BenchSpec(vanilla.demo, segments=(bench.Segment({"lod": "low"}),)))
        self.assertIn("mastercomfig", str(caught_v.exception))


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

    def test_vanilla_context_serializes_mastercomfig_none(self):
        vanilla = Fixture(with_comfig=False)
        self.addCleanup(vanilla.close)
        spec = bench.BenchSpec(vanilla.demo)
        payload = protocol.metric_object(bench.BenchResult(spec, [fake_launch([400.0])], "/tmp/out"), vanilla.ctx)
        self.assertEqual(payload["details"]["game_build"], "123")
        self.assertIsNone(payload["details"]["mastercomfig"])


class CompareTest(unittest.TestCase):
    def test_compare_benchmarks_runs_paired_and_formats_table(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        base_spec = bench.BenchSpec(fixture.demo, segments=(bench.Segment(cvars={"r_occlusion": "1"}, passes=2, label="baseline"),))
        cand_spec = bench.BenchSpec(fixture.demo, segments=(bench.Segment(cvars={"r_occlusion": "0"}, passes=2, label="candidate"),))
        out_dir = fixture.root / "cmp"

        def fake_run(_ctx, spec, _session_dir, _progress=None):
            fps = 440.0 if spec.segments[0].cvars.get("r_occlusion") == "0" else 400.0
            return fake_launch([fps, fps])

        with mock.patch.object(bench, "preflight"), mock.patch.object(bench, "run_launch", side_effect=fake_run):
            payload = bench.compare_benchmarks(fixture.ctx, base_spec, cand_spec, out_dir, pairs=3, seed=2)

        self.assertTrue((out_dir / "compare.json").is_file())
        self.assertEqual(payload["pairs"], 3)
        self.assertAlmostEqual(payload["paired_delta"]["avg_fps"]["pct"], 10.0, places=4)
        table = bench.format_compare_table(payload)
        self.assertIn("Compare (3 paired launch(es), 2 pass(es) each)", table)
        self.assertIn("+10.00%", table)
        self.assertIn("GPU load %", table)


class CliTest(unittest.TestCase):
    def test_argument_parsing(self):
        parser = cli.build_parser()
        args = parser.parse_args(["run", "--set", "lod=low", "--set", "shadows=off", "--passes", "3", "--json"])
        self.assertEqual((args.set, args.passes, args.json, args.launches), (["lod=low", "shadows=off"], 3, True, 1))
        self.assertEqual(cli.parse_pairs(args.set, "--set"), {"lod": "low", "shadows": "off"})
        with self.assertRaises(ConfigError):
            cli.parse_pairs(["nonsense"], "--set")

        cmp_args = parser.parse_args([
            "compare", "--pairs", "3", "--base-launch-options", "-vulkan -novid",
            "--launch-options", "-vulkan -novid -particles 1", "--game-dir", "auto",
            "--client-trace", "--perf", "--vprof",
        ])
        self.assertEqual(cmp_args.base_launch_options, "-vulkan -novid")
        self.assertEqual(cmp_args.launch_options, "-vulkan -novid -particles 1")
        self.assertEqual(cmp_args.game_dir, "auto")
        self.assertTrue(cmp_args.client_trace and cmp_args.perf and cmp_args.vprof)

        self.assertEqual(parser.parse_args(["modules"]).command, "modules")

    def test_marker_tokens_used_by_the_overlay_are_what_the_tail_parses(self):
        self.assertEqual(markers.token("LEVELS", 2), "TF2BENCH_LEVELS_2")


if __name__ == "__main__":
    unittest.main()
