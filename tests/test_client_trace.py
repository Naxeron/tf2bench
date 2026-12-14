"""Tests for instrumented client.so profiling target integration (client_trace, timelog, launch, CLI)."""

import gzip
import json
import struct
import tempfile
import unittest
from pathlib import Path

from tf2bench import bench, cli, client_trace, demo, guard, launch, mastercomfig, steam, timelog, vdf
from tf2bench.errors import ConfigError

SAMPLE_FRAMES_CSV = """frame,demo_tick,t_start_ns,t_end_ns,view_render_us,render_start_us,sim_ents_us,threaded_bones_us,tempents_us,particles_sim_us,draw_world_us,draw_opaque_us,draw_translucent_us,draw_hud_us,net_update_us,setup_bones_us,setup_bones_calls,draw_model_us,draw_model_calls
0,201,100000000000,100000800000,800.00,250.00,50.00,1.00,2.00,40.00,45.00,320.00,50.00,60.00,0.00,180.00,120,300.00,140
1,202,100002000000,100002850000,850.00,260.00,55.00,1.00,2.00,42.00,48.00,340.00,52.00,62.00,10.00,190.00,125,310.00,145
2,203,100004000000,100007200000,3200.00,900.00,200.00,5.00,10.00,350.00,90.00,1500.00,220.00,250.00,100.00,800.00,240,1200.00,260
3,204,100008500000,100009300000,800.00,240.00,52.00,1.00,2.00,38.00,44.00,315.00,48.00,58.00,0.00,175.00,118,295.00,138
"""

SAMPLE_HUD_CSV = """panel,calls,self_ms,avg_frame_us,avg_call_us,peak_call_us,peak_frame_us,peak_tick
HudChat/HudChatHistory,4,0.4000,100.000,100.000,250.00,250.00,203
HudPlayerHealth/PlayerStatusHealthValue,4,0.0400,10.000,10.000,15.00,15.00,202
"""

SAMPLE_PARTICLES_CSV = """effect,updates,update_ms,sims,sim_ms,total_ms,avg_frame_us,peak_us,peak_tick
medicgun_beam_blue,8,0.2000,8,0.0400,0.2400,60.000,80.00,203
rockettrail,4,0.0200,4,0.0200,0.0400,10.000,15.00,202
"""

SAMPLE_MODELS_CSV = """model,bones_calls,bones_rebuilds,bones_ms,bones_avg_frame_us,bones_peak_us,bones_peak_tick,bone_mask_hex,draw_calls,draw_ms,draw_avg_frame_us,draw_peak_us,draw_peak_tick,total_avg_frame_us
models/player/scout.mdl,4,4,0.4000,100.00,150.00,203,0x0007ff00,4,0.2000,50.00,70.00,203,150.00
"""

SAMPLE_ENTITIES_CSV = """classname,think_calls,think_ms,think_avg_frame_us,think_peak_us,sim_calls,sim_ms,sim_avg_frame_us,sim_peak_us,dc_calls,dc_ms,dc_avg_frame_us,dc_peak_us,total_ms,avg_frame_us,peak_us,peak_tick
C_TFPlayer,4,0.2000,50.00,80.00,4,0.1200,30.00,40.00,2,0.0800,20.00,30.00,0.4000,100.00,120.00,203
"""

SAMPLE_CLIENT_TIMELOG = """  0.5000 /  0.5000:  LoadAppSystems: done
  1.0000 /  0.5000:  Steam3Client().Activate()
  2.0000 /  1.0000:  COM_InitFilesystem( tf )
  2.5000 /  0.5000:  game->Init
  3.0000 /  0.5000:  SetMode - Finish
  4.0000 /  1.0000:  ClientDLL_Init()
  4.1000 /  0.1000:  TF2BENCH_CLIENT: Init/ParticleMgr: Start
  4.2500 /  0.1500:  TF2BENCH_CLIENT: Init/ParticleMgr: End
  4.2500 /  0.0000:  TF2BENCH_CLIENT: Init/IGameSystems: Start
  4.7500 /  0.5000:  TF2BENCH_CLIENT: Init/IGameSystems: End
  5.0000 /  0.2500:  CBaseClient::ProcessServerInfo
  5.1000 /  0.1000:  LevelInitPreEntity: start 5
  5.1100 /  0.0100:  TF2BENCH_CLIENT: LevelInitPreEntity/ReloadPCFs: Start
  5.2600 /  0.1500:  TF2BENCH_CLIENT: LevelInitPreEntity/ReloadPCFs: End
  5.3000 /  0.0400:  LevelInitPreEntity: end 5
  5.4000 /  0.1000:  *** Map Load Complete
"""


def _write_demo(path: Path, ticks: int = 2000) -> Path:
    def text(value: bytes) -> bytes:
        return value.ljust(260, b"\0")
    path.write_bytes(
        b"HL2DEMO\0" + struct.pack("<ii", 3, 24) + text(b"server") + text(b"player")
        + text(b"pl_test") + text(b"tf") + struct.pack("<fiii", ticks * 0.015, ticks, ticks, 0) + b"\0" * 64
    )
    return path


class ClientTraceParsingTest(unittest.TestCase):
    def test_parses_correlates_mangohud_and_roundtrips(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = root / "client_trace_p1.csv"
            hud = root / "client_trace_p1.hud.csv"
            parts = root / "client_trace_p1.particles.csv"
            frames.write_text(SAMPLE_FRAMES_CSV, encoding="utf-8")
            hud.write_text(SAMPLE_HUD_CSV, encoding="utf-8")
            parts.write_text(SAMPLE_PARTICLES_CSV, encoding="utf-8")

            # Anchor MangoHud at t=99.990s; present occurs ~0.5ms after each View_Render end.
            anchor_s = 99.990
            mh_elapsed = [
                0.0093,   # frame before trace
                0.0113,   # frame 0 (t_end = 100.0008 -> +0.5ms = 100.0013)
                0.01335,  # frame 1 (t_end = 100.00285 -> +0.5ms = 100.00335)
                0.0177,   # frame 2 spike (4.35ms dt, t_end = 100.0072 -> +0.5ms = 100.0077)
                0.0198,   # frame 3 (t_end = 100.0093 -> +0.5ms = 100.0098)
            ]
            rep = client_trace.build_report(
                frames, hud, parts, mangohud_elapsed=mh_elapsed, anchor_s=anchor_s, top_spikes=5,
            )
            self.assertEqual(rep.frames, 4)
            self.assertAlmostEqual(rep.max_client_ms, 4.2, places=2)
            self.assertIsNotNone(rep.mangohud_present_lag_ms)
            self.assertAlmostEqual(rep.mangohud_present_lag_ms, 0.5, places=1)
            self.assertTrue(rep.mangohud_spikes)
            # Slowest MangoHud frame must map to tick 203 (frame 2).
            self.assertEqual(rep.mangohud_spikes[0].demo_tick, 203)
            self.assertAlmostEqual(rep.mangohud_spikes[0].mangohud_ms, 4.35, places=2)
            self.assertEqual(rep.hud_panels[0].panel, "HudChat/HudChatHistory")
            self.assertEqual(rep.particles[0].effect, "medicgun_beam_blue")

            reloaded = client_trace.ClientTraceReport.from_json(json.loads(json.dumps(rep.to_json())))
            self.assertEqual(reloaded.frames, rep.frames)
            self.assertEqual(reloaded.mangohud_spikes[0].demo_tick, 203)

            text = client_trace.format_report(reloaded, top=5)
            self.assertIn("HudChat/HudChatHistory", text)
            self.assertIn("medicgun_beam_blue", text)
            self.assertIn("203", text)

            # Verify .csv.gz loading and diff formatting (including models & entities).
            models = root / "client_trace_p1.models.csv"
            ents = root / "client_trace_p1.entities.csv"
            models.write_text(SAMPLE_MODELS_CSV, encoding="utf-8")
            ents.write_text(SAMPLE_ENTITIES_CSV, encoding="utf-8")
            rep_full = client_trace.build_report(frames, hud, parts, models_path=models, entities_path=ents)
            gz = root / "client_trace_p2.csv.gz"
            with gzip.open(gz, "wt", encoding="utf-8") as handle:
                handle.write(SAMPLE_FRAMES_CSV.replace("3200.00", "1200.00"))
            models2 = root / "client_trace_p2.models.csv"
            models2.write_text(SAMPLE_MODELS_CSV.replace(",150.00\n", ",80.00\n"), encoding="utf-8")
            cand = client_trace.build_report(gz, hud, parts, models_path=models2, entities_path=ents)
            diff_text = client_trace.format_diff(rep_full, cand, top=5)
            self.assertIn("View_Render", diff_text)
            self.assertIn("models/player/scout.mdl", diff_text)
            self.assertIn("C_TFPlayer", diff_text)
            self.assertIn("-70.00", diff_text)


class ClientTimelogTest(unittest.TestCase):
    def test_extracts_instrumented_client_phases(self):
        rep = timelog.parse_timelog(SAMPLE_CLIENT_TIMELOG)
        self.assertAlmostEqual(rep.startup.client_phases["Init/ParticleMgr"], 0.15, places=4)
        self.assertAlmostEqual(rep.startup.client_phases["Init/IGameSystems"], 0.50, places=4)
        self.assertEqual(len(rep.demo_loads), 1)
        self.assertAlmostEqual(rep.demo_loads[0].client_phases["LevelInitPreEntity/ReloadPCFs"], 0.15, places=4)

        formatted = timelog.format_report(rep)
        self.assertIn("Init/IGameSystems", formatted)
        self.assertIn("LevelInitPreEntity/ReloadPCFs", formatted)

        roundtrip = timelog.TimelogReport.from_json(rep.to_json())
        self.assertEqual(roundtrip.startup.client_phases, rep.startup.client_phases)
        diff_text = timelog.format_diff(rep, roundtrip)
        self.assertIn("Init/ParticleMgr", diff_text)


class GameDirAndOverlayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        game = root / "Team Fortress 2"
        (game / "tf/cfg/overrides").mkdir(parents=True)
        (game / "tf/custom").mkdir(parents=True)
        (game / "tf.sh").write_text("#!/bin/sh\n")
        (root / "sniper").mkdir()
        (root / "sniper/run").write_text("#!/bin/sh\n")
        self.root = root
        self.game_dir = root / "prof" / "tf"
        (self.game_dir / "bin/linux64").mkdir(parents=True)
        (self.game_dir / "gameinfo.txt").write_text('"GameInfo" {}\n')
        (self.game_dir / "bin/linux64/client.so").write_bytes(b"\x7fELF")
        self.demo = _write_demo(root / "bench.dem")
        inst = steam.Installation(root, game, "123", root / "sniper")
        modules = {"lod": ("low", "ultra"), "fpscap": ("400", "unlimited"), "vsync": ("off", "on")}
        comfig = mastercomfig.Mastercomfig(root / "x.vpk", "9.9.9", modules, {"fpscap": "400"}, {})
        user = mastercomfig.UserConfig("lod=low\n", {"lod": "low"}, None)
        self.ctx = bench.Context(inst, comfig, user, steam.LaunchOptions("-vulkan", ("-vulkan",), {}))

    def test_validate_game_dir_checks_structure_and_basename(self):
        self.assertEqual(bench.validate_game_dir(self.game_dir), self.game_dir.resolve())
        bad_name = self.root / "mod_tf_prof"
        (bad_name / "bin/linux64").mkdir(parents=True)
        (bad_name / "gameinfo.txt").write_text('"GameInfo" {}\n')
        (bad_name / "bin/linux64/client.so").write_bytes(b"\x7fELF")
        with self.assertRaises(ConfigError):
            bench.validate_game_dir(bad_name)

    def test_plan_launch_mounts_and_passes_game_dir(self):
        overlay = self.root / "s" / launch.OVERLAY_MARK
        plan = launch.plan_launch(
            self.ctx.inst, overlay=overlay, session_dir=self.root / "s", user_args=("-vulkan",),
            console_log="c.log", exec_cfg="run", game_dir=self.game_dir,
        )
        self.assertIn(f"--filesystem={self.game_dir}", plan.argv)
        idx = plan.argv.index("-game")
        self.assertEqual(plan.argv[idx + 1], str(self.game_dir))

    def test_build_overlay_emits_client_trace_vdm_commands(self):
        overlay = self.root / "overlay"
        trace_dir = self.root / "trace"
        header = demo.read_header(self.demo)
        spec = bench.BenchSpec(self.demo, game_dir=self.game_dir, client_trace=True)
        bench.build_overlay(self.ctx, spec, overlay, header, 200, 1200, trace_dir=trace_dir)
        blocks = vdf.loads((overlay / "tf2bench_p1.vdm").read_text())["demoactions"].values()
        cmds = {int(b["starttick"]): b["commands"] for b in blocks}
        self.assertIn(f"tf2bench_trace_start {trace_dir / 'client_trace_p1'}", cmds[200])
        self.assertIn("tf2bench_trace_stop", cmds[1200])

    def test_cli_parses_profiling_flags(self):
        parser = cli.build_parser()
        args = parser.parse_args(["profile", "--client-trace", "--perf", "--no-vprof", "--mute"])
        self.assertTrue(args.client_trace)
        self.assertTrue(args.perf)
        self.assertTrue(args.no_vprof)
        lt_args = parser.parse_args(["loadtime", "run", "--game-dir", "auto", "--profile", "--startup-only"])
        self.assertEqual(lt_args.game_dir, "auto")
        self.assertTrue(lt_args.profile)

    def test_sync_game_dir_configs_mirrors_and_restores_under_guard(self):
        tf_dir = self.ctx.inst.tf_dir
        (tf_dir / "cfg/config.cfg").write_text('cl_hud_minmode "1"\nviewmodel_fov_demo "0"\n')
        (tf_dir / "videoconfig_linux.cfg").write_text('"mat_trilinear" "0"\n')
        # Pre-seed a stale shadow video.txt that does not exist in live tf_dir
        (self.game_dir / "cfg").mkdir(parents=True, exist_ok=True)
        stale_video = self.game_dir / "cfg/video.txt"
        stale_video.write_text('"stale" "1"\n')

        state_dir = self.root / "guard_state"
        guarded = guard.guarded_files(tf_dir) + guard.guarded_files(self.game_dir)
        with guard.Guard(guarded, directory=state_dir):
            synced = guard.sync_game_dir_configs(tf_dir, self.game_dir)
            self.assertEqual(len(synced), 2)
            self.assertEqual((self.game_dir / "cfg/config.cfg").read_text(), 'cl_hud_minmode "1"\nviewmodel_fov_demo "0"\n')
            self.assertEqual((self.game_dir / "videoconfig_linux.cfg").read_text(), '"mat_trilinear" "0"\n')
            self.assertFalse(stale_video.exists())

        # On exit, Guard removes copied files that didn't exist before and restores pre-existing ones
        self.assertFalse((self.game_dir / "cfg/config.cfg").exists())
        self.assertFalse((self.game_dir / "videoconfig_linux.cfg").exists())
        self.assertEqual(stale_video.read_text(), '"stale" "1"\n')
        # No-op when game_dir is None or equals tf_dir
        self.assertEqual(guard.sync_game_dir_configs(tf_dir, None), [])
        self.assertEqual(guard.sync_game_dir_configs(tf_dir, tf_dir), [])


if __name__ == "__main__":
    unittest.main()
