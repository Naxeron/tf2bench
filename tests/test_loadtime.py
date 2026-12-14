"""Tests for COM_TimestampedLog parsing/diffing and startup/demo load-time benchmarking."""

import io
import json
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tf2bench import bench, cli, launch, loadtime, mastercomfig, steam, timelog, vdf
from tf2bench.errors import ConfigError


SAMPLE_TIMELOG = """\
  0.3500 /   0.3500:  LoadAppSystems:  Took 0.0140 secs to load libraries and get factories.
  0.8500 /   0.5000:  Steam3Client().Activate()
  0.8600 /   0.0100:  COM_InitFilesystem( m_StartupInfo.m_pInitialMod )
  0.8601 /   0.0001:  KeyValues::LoadFromBuffer(tf/gameinfo.txt): Begin
  0.8602 /   0.0001:  KeyValues::LoadFromBuffer(tf/gameinfo.txt): End
  6.8602 /   6.0000:  KeyValues::LoadFromFile(gameinfo.txt): Begin
  6.8700 /   0.0098:  game->Init
  6.9200 /   0.0500:  SetMode - Finish
  6.9210 /   0.0010:  audiosourcecache->Init( host_parms.memsize >> 2 )
  7.9710 /   1.0500:  DrawStartupGraphic - Start
  8.0110 /   0.0400:  DrawStartupGraphic - Finish
  8.0200 /   0.0090:  SV_InitGameDLL
  8.8200 /   0.8000:  SV_InitSendTables
  8.8300 /   0.0100:  EngineVGui()->Init()
  9.1300 /   0.3000:  ClientDLL_Init()
  9.3000 /   0.1700:  KeyValues::LoadFromFile(/game/tf/custom/hud/info.vdf): Begin
  9.3001 /   0.0001:  KeyValues::LoadFromFile(/game/tf/custom/hud/info.vdf): End / Success
  9.3002 /   0.0001:  KeyValues::LoadFromFile(/game/tf/custom/mod1.vpk/info.vdf): Begin
  9.3003 /   0.0001:  KeyValues::LoadFromFile(/game/tf/custom/mod1.vpk/info.vdf): End / FileNotFound
  9.4104 /   0.1101:  KeyValues::LoadFromFile(/game/tf/custom/mod2.vpk/info.vdf): Begin
  9.4105 /   0.0001:  KeyValues::LoadFromFile(/game/tf/custom/mod2.vpk/info.vdf): End / FileNotFound
  9.5206 /   0.1101:  KeyValues::LoadFromFile(scripts/vgui_screens.txt): Begin
  9.5300 /   0.0094:  ReloadFontGlyphs(): Start
  9.5700 /   0.0400:  ReloadFontGlyphs(): End
 11.5000 /   1.9300:  KeyValues::LoadFromFile(resource/UI/vguipreload.res): Begin
 11.8000 /   0.3000:  KeyValues::LoadFromFile(resource/UI/vguipreload.res): End / Success
 12.4000 /   0.6000:  KeyValues::LoadFromFile(GAME/materials/vgui/../models/a.vmt): Begin
 13.0000 /   0.6000:  KeyValues::LoadFromFile(GAME/materials/vgui/../models/b.vmt): Begin
 13.1000 /   0.1000:  CBaseClient::ProcessServerInfo
 13.1300 /   0.0300:  CClientState::SetSignonState: start 3
 13.3300 /   0.2000:  Map_LoadModel: Start
 13.3301 /   0.0001:  CM_LoadMap
 13.4301 /   0.1000:  Mod_LoadVertices
 13.4500 /   0.0199:  Mod_LoadLighting
 13.6500 /   0.2000:  Mod_LoadPrimitives
 13.7300 /   0.0800:  Map_LoadModel: Finish - loading took 0.4000 seconds
 13.9000 /   0.1700:  Load of models/player/scout.mdl took 1.200 msec
 13.9500 /   0.0500:  KeyValues::LoadFromFile(GAME/materials/console/models/weapons/v_bat/console/models/weapons/v_bat/v_bat.vmt): End / FileNotFound
 14.0000 /   0.0500:  KeyValues::LoadFromFile(GAME/materials/models/plain_missing.vmt): End / FileNotFound
 14.7300 /   0.7300:  R_LevelInit: Start
 14.8800 /   0.1500:  R_LevelInit: Finish
 14.9000 /   0.0200:  LevelInitPreEntity: start 5
 15.1000 /   0.2000:  LevelInitPreEntity: end 5
 15.1001 /   0.0001:  CClientState::SetSignonState: end 5
 15.2501 /   0.1500:  CClientState::SetSignonState: start 6
 15.4800 /   0.2299:  Sound Loading time 0.4500
 15.4800 /   0.0000:  Model Loading time 0.9000
 15.4800 /   0.0000:  Model Loading time studio 0.3000
 15.4800 /   0.0000:  Model Loading time GetVCollide 0.0700 -async
 15.4800 /   0.0000:  Model loading time Mod_GetModelMaterials only 0.1200
 15.4800 /   0.0000:  Model Loading time world 0.5500
 15.4800 /   0.0000:  *** Map Load Complete
 15.4800 /   0.0000:  CClientState::SetSignonState: end 6
 17.9000 /   2.4200:  KeyValues::LoadFromFile(SKIN/Resource/LoadingDialogNoBanner.res): Begin
 17.9300 /   0.0300:  CBaseClient::ProcessServerInfo
 17.9600 /   0.0300:  CClientState::SetSignonState: start 3
 18.1200 /   0.1600:  Map_LoadModel: Start
 18.4800 /   0.3600:  Map_LoadModel: Finish - loading took 0.3600 seconds
 18.5800 /   0.1000:  KeyValues::LoadFromFile(GAME/materials/console/models/weapons/v_bat/console/models/weapons/v_bat/v_bat.vmt): End / FileNotFound
 18.7000 /   0.1200:  R_LevelInit: Start
 18.7600 /   0.0600:  R_LevelInit: Finish
 18.7800 /   0.0200:  LevelInitPreEntity: start 5
 18.9200 /   0.1400:  LevelInitPreEntity: end 5
 18.9201 /   0.0001:  CClientState::SetSignonState: end 5
 19.0101 /   0.0900:  CClientState::SetSignonState: start 6
 19.1600 /   0.1499:  Sound Loading time 0.4520
 19.1600 /   0.0000:  Model Loading time 1.3800
 19.1600 /   0.0000:  Model Loading time studio 0.3010
 19.1600 /   0.0000:  Model Loading time GetVCollide 0.0700 -async
 19.1600 /   0.0000:  Model loading time Mod_GetModelMaterials only 0.1200
 19.1600 /   0.0000:  Model Loading time world 1.0200
 19.1600 /   0.0000:  *** Map Load Complete
 19.1600 /   0.0000:  CClientState::SetSignonState: end 6
"""


def _write_demo(path: Path, map_name: bytes = b"pl_swiftwater", ticks: int = 5000) -> Path:
    def text(value: bytes) -> bytes:
        return value.ljust(260, b"\0")
    path.write_bytes(
        b"HL2DEMO\0" + struct.pack("<ii", 3, 24) + text(b"server") + text(b"player")
        + text(map_name) + text(b"tf") + struct.pack("<fiii", ticks * 0.015, ticks, ticks, 0) + b"\0" * 64
    )
    return path


class _Fixture:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        game = root / "Team Fortress 2"
        (game / "tf/cfg/overrides").mkdir(parents=True)
        (game / "tf/custom").mkdir(parents=True)
        (game / "tf.sh").write_text("#!/bin/sh\n")
        (root / "sniper").mkdir()
        (root / "sniper/run").write_text("#!/bin/sh\n")
        self.root = root
        self.demo_a = _write_demo(root / "swift.dem", b"pl_swiftwater_final1", 7500)
        self.demo_b = _write_demo(root / "suijin.dem", b"koth_suijin", 7400)
        inst = steam.Installation(root, game, "123", root / "sniper")
        modules = {"lod": ("low", "ultra"), "fpscap": ("400", "unlimited"), "vsync": ("off", "on")}
        comfig = mastercomfig.Mastercomfig(root / "x.vpk", "9.9.9", modules, {"fpscap": "400"}, {})
        user = mastercomfig.UserConfig("lod=low\n", {"lod": "low"}, None)
        self.ctx = bench.Context(
            inst, comfig, user,
            steam.LaunchOptions("-vulkan -novid +exec w/config.cfg", ("-vulkan", "-novid", "+exec", "w/config.cfg"), {}),
        )

    def close(self):
        self.tmp.cleanup()


class TimelogTest(unittest.TestCase):
    def test_parses_startup_and_cold_warm_demo_loads(self):
        rep = timelog.parse_timelog(SAMPLE_TIMELOG)
        self.assertGreater(rep.line_count, 50)
        sb = rep.startup
        self.assertAlmostEqual(sb.load_app_systems_s, 0.35, places=4)
        self.assertAlmostEqual(sb.steam_init_s, 0.50, places=4)
        self.assertAlmostEqual(sb.filesystem_init_s, 6.0002, places=3)
        self.assertAlmostEqual(sb.startup_video_sleep_s, 1.05, places=4)
        self.assertAlmostEqual(sb.server_dll_init_s, 0.80, places=4)
        self.assertAlmostEqual(sb.custom_mod_check_s, 0.2206, places=3)
        self.assertEqual(sb.info_vdf_found, 1)
        self.assertEqual(sb.info_vdf_missing, 2)
        self.assertAlmostEqual(sb.vguipreload_parse_s, 0.30, places=4)
        self.assertAlmostEqual(sb.vguipreload_upload_s, 1.20, places=4)
        self.assertEqual(sb.vguipreload_vmt_loads, 2)
        self.assertAlmostEqual(sb.reload_font_glyphs_s, 0.04, places=4)
        self.assertEqual(sb.reload_font_glyphs_calls, 1)
        self.assertAlmostEqual(sb.total_to_ready_s, 13.10, places=4)

        self.assertEqual(len(rep.demo_loads), 2)
        cold, warm = rep.demo_loads
        self.assertAlmostEqual(cold.total_load_s, 2.38, places=4)
        self.assertAlmostEqual(cold.map_load_model_s, 0.40, places=4)
        self.assertAlmostEqual(cold.engine_sound_s, 0.45, places=4)
        self.assertAlmostEqual(cold.engine_model_world_s, 0.55, places=4)
        self.assertAlmostEqual(cold.engine_model_materials_s, 0.12, places=4)
        self.assertEqual(cold.model_loads, 1)
        self.assertEqual(cold.vmt_misses, 2)
        self.assertEqual(cold.doubled_vmt_misses, 1)

        # Cumulative engine counters must become per-load deltas on the warm reload.
        self.assertAlmostEqual(warm.dialog_to_server_info_s, 0.03, places=4)
        self.assertAlmostEqual(warm.total_load_s, 1.23, places=4)
        self.assertAlmostEqual(warm.engine_sound_s, 0.002, places=4)
        self.assertAlmostEqual(warm.engine_model_studio_s, 0.001, places=4)
        self.assertAlmostEqual(warm.engine_model_world_s, 0.47, places=4)
        self.assertEqual(warm.doubled_vmt_misses, 1)

        # JSON round-trip and report/diff formatting
        reloaded = timelog.TimelogReport.from_json(rep.to_json())
        self.assertEqual(reloaded.to_json(), rep.to_json())
        formatted = timelog.format_report(rep)
        self.assertIn("COM_InitFilesystem", formatted)
        self.assertIn("doubled-path misses=1", formatted)

        faster = SAMPLE_TIMELOG.replace("6.8602 /   6.0000:", "3.8602 /   3.0000:")
        diff_text = timelog.format_diff(rep, timelog.parse_timelog(faster))
        self.assertIn("-3.000s", diff_text)

    def test_startup_only_without_vguipreload(self):
        only_startup = "\n".join(SAMPLE_TIMELOG.splitlines()[:24])
        rep = timelog.parse_timelog(only_startup)
        self.assertEqual(rep.demo_loads, [])
        self.assertEqual(rep.startup.vguipreload_parse_s, 0.0)
        self.assertEqual(rep.startup.vguipreload_upload_s, 0.0)
        self.assertAlmostEqual(rep.startup.total_to_ready_s, 9.57, places=3)

    def test_load_path_reads_raw_json_and_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "timestamped.log"
            raw.write_text(SAMPLE_TIMELOG, encoding="utf-8")
            rep_raw = timelog.load_path(raw)
            rep_dir = timelog.load_path(root)
            self.assertEqual(rep_raw.line_count, rep_dir.line_count)
            as_json = root / "timelog.json"
            as_json.write_text(json.dumps(rep_raw.to_json()), encoding="utf-8")
            rep_json = timelog.load_path(as_json)
            self.assertEqual(rep_json.to_json(), rep_raw.to_json())


class LoadOverlayAndPlanTest(unittest.TestCase):
    def setUp(self):
        self.fx = _Fixture()
        self.addCleanup(self.fx.close)

    def test_plan_demo_loads_classifies_cold_warm_and_cross_map(self):
        spec = loadtime.LoadSpec(demos=(self.fx.demo_a, self.fx.demo_b), reloads=1)
        items = loadtime.plan_demo_loads(spec)
        self.assertEqual([(i.index, i.demo.name, i.kind) for i in items], [
            (1, "swift.dem", "cold"),
            (2, "swift.dem", "warm"),
            (3, "suijin.dem", "cross_map"),
        ])

    def test_plan_demo_loads_startup_only_and_validation(self):
        self.assertEqual(loadtime.plan_demo_loads(loadtime.LoadSpec(startup_only=True)), [])
        with self.assertRaises(ConfigError):
            loadtime.plan_demo_loads(loadtime.LoadSpec(demos=(self.fx.demo_a,), reloads=-1))
        tiny = _write_demo(self.fx.root / "tiny.dem", b"pl_tiny", ticks=10)
        with self.assertRaises(ConfigError):
            loadtime.plan_demo_loads(loadtime.LoadSpec(demos=(tiny,)))

    def test_build_load_overlay_default_and_keep_preloader(self):
        overlay = self.fx.root / "overlay_default"
        spec = loadtime.LoadSpec(
            demos=(self.fx.demo_a,), reloads=1, cvars={"mod_dynamicunloadtex": "0"},
        )
        items = loadtime.plan_demo_loads(spec)
        loadtime.build_load_overlay(self.fx.ctx, spec, overlay, items)
        self.assertTrue((overlay / "cfg/w/config.cfg").is_file())
        cfg_lines = (overlay / "cfg/tf2bench_load.cfg").read_text().splitlines()
        self.assertEqual(cfg_lines[0], "echo TF2BENCH_EXEC")
        self.assertIn("mod_dynamicunloadtex 0", cfg_lines)
        self.assertIn("wait 3; echo TF2BENCH_MENU; echo TF2BENCH_LOAD_1; playdemo tf2bench_l1", cfg_lines)

        vdm1 = vdf.loads((overlay / "tf2bench_l1.vdm").read_text())["demoactions"].values()
        vdm2 = vdf.loads((overlay / "tf2bench_l2.vdm").read_text())["demoactions"].values()
        self.assertEqual([(int(a["starttick"]), a["commands"]) for a in vdm1], [
            (1, "echo TF2BENCH_READY_1"),
            (20, "echo TF2BENCH_LOAD_2; disconnect; playdemo tf2bench_l2"),
        ])
        self.assertEqual([(int(a["starttick"]), a["commands"]) for a in vdm2], [
            (1, "echo TF2BENCH_READY_2"),
            (20, "disconnect; echo TF2BENCH_DONE"),
        ])

        overlay_pre = self.fx.root / "overlay_keep_pre"
        spec_pre = loadtime.LoadSpec(startup_only=True, keep_preloader=True)
        loadtime.build_load_overlay(self.fx.ctx, spec_pre, overlay_pre, [])
        self.assertFalse((overlay_pre / "cfg/w/config.cfg").exists())
        cfg_pre = (overlay_pre / "cfg/tf2bench_load.cfg").read_text()
        self.assertIn("wait 20; echo TF2BENCH_MENU; echo TF2BENCH_DONE", cfg_pre)

        # Vanilla TF2 without mastercomfig omits modules.cfg and module_levels.
        vanilla_ctx = bench.Context(
            self.fx.ctx.inst, None, mastercomfig.UserConfig("", {}, None), self.fx.ctx.launch_options,
        )
        overlay_van = self.fx.root / "overlay_vanilla"
        loadtime.build_load_overlay(vanilla_ctx, loadtime.LoadSpec(startup_only=True), overlay_van, [])
        self.assertFalse((overlay_van / "cfg/overrides/modules.cfg").exists())
        self.assertNotIn("module_levels", (overlay_van / "cfg/tf2bench_load.cfg").read_text())
        with self.assertRaises(ConfigError):
            loadtime.preflight_load(vanilla_ctx, loadtime.LoadSpec(startup_only=True, overrides={"lod": "low"}))


class LoadTrackerAndMockLaunchTest(unittest.TestCase):
    def setUp(self):
        self.fx = _Fixture()
        self.addCleanup(self.fx.close)

    def test_tracker_ignores_preloader_lightmaps_before_demo_play(self):
        log_path = self.fx.root / "console.log"
        now = [10.0]
        tracker = loadtime.LoadLogTracker(log_path, clock=lambda: now[0])
        log_path.write_text("TF2BENCH_EXEC \nRedownloading all lightmaps\n", encoding="utf-8")
        tracker.poll()
        self.assertEqual(tracker.lightmaps, {})  # preloader map itemtest must not pollute demo #1

        now[0] = 15.0
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("TF2BENCH_MENU \nTF2BENCH_LOAD_1 \nPlaying demo from tf2bench_l1.dem.\n")
        tracker.poll()
        self.assertEqual(tracker.playing[1], 15.0)

        now[0] = 17.5
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("Redownloading all lightmaps\nTF2BENCH_READY_1 \n")
        tracker.poll()
        self.assertEqual(tracker.lightmaps[1], 17.5)

    def test_run_load_launch_end_to_end_with_profile_and_guard_cleanup(self):
        console_path = self.fx.ctx.inst.tf_dir / bench.CONSOLE_LOG
        timelog_path = self.fx.ctx.inst.game_root / "timestamped.log"
        state_dir = self.fx.root / "guard_state"
        out_dir = self.fx.root / "out" / "launches" / "0001"

        class FakeGame:
            def __init__(self, plan, inst, stdout_path, stderr_path):
                self.plan = plan
                self.stderr_path = stderr_path
                self.calls = 0
                stderr_path.write_bytes(b"SDL video target is 'wayland'\n")
                timelog_path.write_text(SAMPLE_TIMELOG, encoding="utf-8")

            def poll(self):
                self.calls += 1
                if self.calls == 1:
                    console_path.write_text(
                        "TF2BENCH_EXEC \nlod=low \nTF2BENCH_LEVELS_1 \n", encoding="utf-8",
                    )
                elif self.calls == 2:
                    with console_path.open("a", encoding="utf-8") as fh:
                        fh.write(
                            "TF2BENCH_MENU \nTF2BENCH_LOAD_1 \nPlaying demo from tf2bench_l1.dem.\n"
                            "Redownloading all lightmaps\nTF2BENCH_READY_1 \n"
                            "TF2BENCH_LOAD_2 \nPlaying demo from tf2bench_l2.dem.\n"
                            "Redownloading all lightmaps\nTF2BENCH_READY_2 \nTF2BENCH_DONE \n"
                        )
                return None

            def stop(self):
                return 0.1

        spec = loadtime.LoadSpec(demos=(self.fx.demo_a,), reloads=1, profile=True, mute=True)
        with (
            mock.patch.object(steam, "steam_running", return_value=True),
            mock.patch.object(steam, "game_pids", return_value=[]),
            mock.patch.object(launch, "kill_stale", return_value=0),
            mock.patch.object(launch, "GameProcess", FakeGame),
            mock.patch.object(loadtime.guard, "state_dir", return_value=state_dir),
        ):
            lr = loadtime.run_load_launch(self.fx.ctx, spec, out_dir)

        self.assertTrue(lr.ok, lr.error)
        self.assertIsNotNone(lr.container_s)
        self.assertIsNotNone(lr.startup_exec_s)
        self.assertIsNotNone(lr.startup_total_s)
        self.assertEqual(len(lr.loads), 2)
        self.assertEqual([x.kind for x in lr.loads], ["cold", "warm"])
        self.assertIsNotNone(lr.timelog)
        self.assertTrue((out_dir / "timestamped.log").is_file())
        self.assertTrue((out_dir / "timelog.json").is_file())
        self.assertTrue((out_dir / "timelog.txt").is_file())
        self.assertTrue((out_dir / "loadtime.json").is_file())
        # Guard must remove the game_root timestamped.log it created!
        self.assertFalse(timelog_path.exists())

    def test_paired_delta_and_compare_formatting(self):
        d = loadtime.paired_delta([10.0, 10.2, 9.8], [8.0, 8.1, 7.9])
        self.assertEqual(d["n"], 3)
        self.assertAlmostEqual(d["delta_s"], -2.0, places=4)
        self.assertLess(d["pct"], -19.0)
        self.assertLess(d["ci95_high_s"], -1.5)

        spec = loadtime.LoadSpec(startup_only=True)
        r1 = loadtime.LoadLaunchResult(True, None, 1.0, 5.0, 0.5, 5.5, [], {}, [], 10, 100, "t", 1.0, 6.0, "/tmp/1")
        r2 = loadtime.LoadLaunchResult(True, None, 1.2, 5.2, 0.5, 5.7, [], {}, [], 10, 100, "t", 2.0, 6.2, "/tmp/2")
        table = loadtime.format_run_table(loadtime.LoadBenchResult(spec, [r1, r2], "/tmp/out"))
        self.assertIn("(sd ", table)


class LoadtimeCliTest(unittest.TestCase):
    def test_cli_parses_all_loadtime_subcommands(self):
        parser = cli.build_parser()
        a_run = parser.parse_args([
            "loadtime", "run", "--demo", "a.dem", "--demo", "b.dem",
            "--reloads", "2", "--keep-preloader", "--profile", "--mute",
            "--cvar", "mod_dynamicunloadtex=0", "--launches", "3",
        ])
        self.assertEqual(a_run.command, "loadtime")
        self.assertEqual(a_run.loadtime_command, "run")
        self.assertEqual(a_run.demo, ["a.dem", "b.dem"])
        self.assertEqual(a_run.reloads, 2)
        self.assertTrue(a_run.keep_preloader)
        self.assertTrue(a_run.profile)

        a_cmp = parser.parse_args([
            "loadtime", "compare", "--demo", "a.dem", "--pairs", "3",
            "--base-cvar", "mod_dynamicunloadtex=1", "--cvar", "mod_dynamicunloadtex=0",
            "--base-launch-options", "-vulkan -novid", "--launch-options", "-vulkan -novid -NoLoadPluginsForClient",
            "--profile", "--mute",
        ])
        self.assertEqual(a_cmp.loadtime_command, "compare")
        self.assertEqual(a_cmp.pairs, 3)
        self.assertEqual(a_cmp.base_cvar, ["mod_dynamicunloadtex=1"])
        self.assertEqual(a_cmp.cvar, ["mod_dynamicunloadtex=0"])

        a_insp = parser.parse_args(["loadtime", "inspect", "foo/timestamped.log", "--top", "5"])
        self.assertEqual(a_insp.loadtime_command, "inspect")
        self.assertEqual(a_insp.top, 5)

        a_diff = parser.parse_args(["loadtime", "diff", "a/timestamped.log", "b/timestamped.log"])
        self.assertEqual(a_diff.loadtime_command, "diff")

    def test_cli_inspect_and_diff_run_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "base.log"
            p2 = Path(tmp) / "cand.log"
            p1.write_text(SAMPLE_TIMELOG, encoding="utf-8")
            p2.write_text(SAMPLE_TIMELOG.replace("6.8602 /   6.0000:", "4.8602 /   4.0000:"), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["loadtime", "inspect", str(p1)])
            self.assertEqual(rc, 0)
            self.assertIn("COM_InitFilesystem", buf.getvalue())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["loadtime", "diff", str(p1), str(p2)])
            self.assertEqual(rc2, 0)
            self.assertIn("-2.000s", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
