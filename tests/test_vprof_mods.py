"""Tests for VPROF report parsing/diffing, custom mod overlay staging, and CLI extensions."""

import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tf2bench import bench, cli, demo, guard, launch, mastercomfig, steam, vdf, vprof
from tf2bench.errors import ConfigError

SAMPLE_VPROF_CONSOLE = """
some noise
TF2BENCH_START_1
VProf reset.
TF2BENCH_END_1
******** BEGIN VPROF REPORT ********
-- Profile scopes sorted by time (including children) --
  Scope                                                      Calls Calls/Frame  Time+Child    Pct        Time    Pct   Avg/Frame    Avg/Call Avg-NoChild        Peak
  ---------------------------------------------------- ----------- ----------- ----------- ------ ----------- ------ ----------- ----------- ----------- -----------
                                        CEngine::Frame       10000       1.000   20000.000 100.00    1000.000   5.00       2.000       2.000       0.100      12.345
                                  _Host_RunFrame_Render       10000       1.000   16000.000  80.00     500.000   2.50       1.600       1.600       0.050      10.000
                     CViewRender::DrawOpaqueRenderables       10000       1.000    6000.000  30.00    2500.000  12.50       0.600       0.600       0.250       4.100
                              ParticleMgr()->Simulate       10000       1.000    3000.000  15.00    1800.000   9.00       0.300       0.300       0.180       2.500
                               Client SimulateEntities        4800       0.480    2000.000  10.00    1200.000   6.00       0.200       0.417       0.250       1.900
                                       CEngineVGui::Paint       10000       1.000    1500.000   7.50    1500.000   7.50       0.150       0.150       0.150       0.900
                                 _Host_RunFrame_Sound       10000       1.000     800.000   4.00     800.000   4.00       0.080       0.080       0.080       0.600

-- Profile scopes sorted by time (without children) --
  Scope                                                      Calls Calls/Frame  Time+Child    Pct        Time    Pct   Avg/Frame    Avg/Call Avg-NoChild        Peak
  ---------------------------------------------------- ----------- ----------- ----------- ------ ----------- ------ ----------- ----------- ----------- -----------
                     CViewRender::DrawOpaqueRenderables       10000       1.000    6000.000  30.00    2500.000  12.50       0.600       0.600       0.250       4.100
                              ParticleMgr()->Simulate       10000       1.000    3000.000  15.00    1800.000   9.00       0.300       0.300       0.180       2.500
                                       CEngineVGui::Paint       10000       1.000    1500.000   7.50    1500.000   7.50       0.150       0.150       0.150       0.900

******** END VPROF REPORT ********
******** BEGIN VPROF REPORT ********
-- Hierarchical Call Graph --
       Sum (ms)         Avg Time/Frame (ms)     Avg Time/Call (ms)
[ func+child   func ]  [ func+child   func ]  [ func+child   func ]  Count   Peak
  ---------- ------      ---------- ------      ---------- ------   ------ ------
   20000.000 1000.00       2.000   0.10       2.000   0.10    10000  12.35  CEngine::Frame
   16000.000  500.00       1.600   0.05       1.600   0.05    10000  10.00    _Host_RunFrame_Render
******** END VPROF REPORT ********
"""


def _write_vpk(path: Path, entries: dict[str, bytes]) -> None:
    """Write a minimal valid VPK v2 archive with embedded file data."""
    tree_parts: list[bytes] = []
    data_parts: list[bytes] = []
    offset = 0
    grouped: dict[str, dict[str, list[tuple[str, bytes]]]] = {}
    for rel, content in entries.items():
        if "/" in rel:
            directory, filename = rel.rsplit("/", 1)
        else:
            directory, filename = " ", rel
        if "." in filename:
            name, ext = filename.rsplit(".", 1)
        else:
            name, ext = filename, " "
        grouped.setdefault(ext, {}).setdefault(directory, []).append((name, content))
    for ext, dirs in grouped.items():
        tree_parts.append(ext.encode() + b"\0")
        for directory, files in dirs.items():
            tree_parts.append(directory.encode() + b"\0")
            for name, content in files:
                tree_parts.append(name.encode() + b"\0")
                tree_parts.append(struct.pack("<IHHIIH", 0, 0, 0x7FFF, offset, len(content), 0xFFFF))
                data_parts.append(content)
                offset += len(content)
            tree_parts.append(b"\0")
        tree_parts.append(b"\0")
    tree_parts.append(b"\0")
    tree = b"".join(tree_parts)
    blob = b"".join(data_parts)
    header = struct.pack("<IIIIIII", 0x55AA1234, 2, len(tree), len(blob), 0, 0, 0)
    path.write_bytes(header + tree + blob)


def _write_demo(path: Path, ticks: int = 5241) -> Path:
    def text(value: bytes) -> bytes:
        return value.ljust(260, b"\0")
    path.write_bytes(
        b"HL2DEMO\0" + struct.pack("<ii", 3, 24) + text(b"server") + text(b"player")
        + text(b"pl_test") + text(b"tf") + struct.pack("<fiii", ticks * 0.015, ticks, ticks, 0) + b"\0" * 64
    )
    return path


class VprofTest(unittest.TestCase):
    def test_parses_sorted_and_merges_hierarchy(self):
        reports = vprof.parse_console(SAMPLE_VPROF_CONSOLE)
        self.assertEqual(len(reports), 1)
        rep = reports[0]
        self.assertEqual(rep.frames, 10000)
        self.assertAlmostEqual(rep.avg_frame_ms, 2.0, places=3)
        by_name = rep.by_name()
        self.assertIn("Client SimulateEntities", by_name)          # scope name with spaces
        self.assertAlmostEqual(by_name["ParticleMgr()->Simulate"].self_frame_ms, 0.18, places=4)
        self.assertIn("Hierarchical", rep.raw)
        self.assertIn("CEngine::Frame", rep.hierarchy)
        subs = vprof.subsystem_breakdown(rep)
        self.assertIn("Particles", subs)
        self.assertIn("VGUI / HUD", subs)
        formatted = vprof.format_report(rep, top=5)
        self.assertIn("500.0 fps", formatted)
        self.assertIn("CViewRender::DrawOpaqueRenderables", formatted)

    def test_diff_reports_ranks_biggest_savings(self):
        base = vprof.parse_console(SAMPLE_VPROF_CONSOLE)[0]
        faster_text = SAMPLE_VPROF_CONSOLE.replace("3000.000  15.00    1800.000   9.00       0.300",
                                                   " 500.000   2.50     200.000   1.00       0.050")
        cand = vprof.parse_console(faster_text)[0]
        diff = vprof.diff_reports(base, cand, by="self", limit=5)
        self.assertEqual(diff[0]["scope"], "ParticleMgr()->Simulate")
        self.assertAlmostEqual(diff[0]["delta_self_ms"], -0.16, places=4)
        text = vprof.format_diff(base, cand, by="self", limit=5)
        self.assertIn("ParticleMgr()->Simulate", text)
        self.assertIn("-0.160", text)

    def test_from_json_and_load_path(self):
        rep = vprof.parse_console(SAMPLE_VPROF_CONSOLE)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            js = root / "vprof_p1.json"
            js.write_text(json.dumps(rep.to_json()), encoding="utf-8")
            loaded_dir = vprof.load_path(root)
            loaded_js = vprof.load_path(js)
            self.assertEqual(loaded_dir.frames, rep.frames)
            self.assertEqual(loaded_js.by_name()["CEngine::Frame"].avg_frame_ms, rep.by_name()["CEngine::Frame"].avg_frame_ms)
            raw = root / "console.log"
            raw.write_text(SAMPLE_VPROF_CONSOLE, encoding="utf-8")
            self.assertEqual(vprof.load_path(raw).frames, rep.frames)
            with self.assertRaises(ConfigError):
                vprof.load_path(root / "does_not_exist")


class ModStagingAndVprofOverlayTest(unittest.TestCase):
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
        self.demo = _write_demo(root / "bench.dem")
        inst = steam.Installation(root, game, "123", root / "sniper")
        modules = {"lod": ("low", "ultra"), "fpscap": ("400", "unlimited"), "vsync": ("off", "on")}
        comfig = mastercomfig.Mastercomfig(root / "x.vpk", "9.9.9", modules, {"fpscap": "400"}, {})
        user = mastercomfig.UserConfig("lod=low\n", {"lod": "low"}, None)
        self.ctx = bench.Context(inst, comfig, user, steam.LaunchOptions("-vulkan", ("-vulkan",), {}))

    def test_vprof_actions_use_separate_ticks_for_deferred_commands(self):
        overlay = self.root / "overlay"
        header = demo.read_header(self.demo)
        spec = bench.BenchSpec(self.demo, vprof=True)
        bench.build_overlay(self.ctx, spec, overlay, header, 200, 5000)
        blocks = vdf.loads((overlay / "tf2bench_p1.vdm").read_text())["demoactions"].values()
        actions = [(int(b["starttick"]), b["commands"]) for b in blocks]
        vprof_ticks = [(tick, cmd) for tick, cmd in actions if "vprof_" in cmd]
        self.assertEqual(len(vprof_ticks), 5)
        # No two deferred vprof_* commands may share the same tick.
        self.assertEqual(len({tick for tick, _ in vprof_ticks}), 5)
        for _tick, cmd in vprof_ticks:
            self.assertEqual(cmd.count("vprof_"), 1)

    def test_stage_mods_dir_skips_sound_cache_and_mirrors_hud(self):
        mod_dir = self.root / "my_perf_mod"
        (mod_dir / "particles").mkdir(parents=True)
        (mod_dir / "particles/flamethrower.pcf").write_bytes(b"PCF")
        (mod_dir / "sound").mkdir(parents=True)
        (mod_dir / "sound/sound.cache").write_bytes(b"STALE")
        (mod_dir / "resource/ui").mkdir(parents=True)
        (mod_dir / "resource/ui/targetid.res").write_text('"TargetID" {}')

        work_dir = self.root / "work"
        extra_paths, temp_dirs = bench.stage_mods((mod_dir,), work_dir, self.ctx.inst.tf_dir, "ctrl-1")
        self.assertEqual(len(extra_paths), 1)
        self.assertTrue((extra_paths[0] / "particles/flamethrower.pcf").is_file())
        self.assertFalse((extra_paths[0] / "sound/sound.cache").exists())
        self.assertEqual(len(temp_dirs), 1)
        self.assertTrue(temp_dirs[0].name.startswith("!00_tf2bench_"))
        self.assertTrue((temp_dirs[0] / "info.vdf").is_file())
        self.assertIn('"ui_version"\t"3"', (temp_dirs[0] / "info.vdf").read_text())
        self.assertTrue((temp_dirs[0] / "resource/ui/targetid.res").is_file())

        # Verify Guard removes temp_dirs cleanly on exit and on crash recovery.
        state = self.root / "state"
        with guard.Guard(guard.guarded_files(self.ctx.inst.tf_dir), state, temp_dirs=temp_dirs):
            self.assertTrue(temp_dirs[0].is_dir())
        self.assertFalse(temp_dirs[0].exists())

    def test_stage_mods_merges_multiple_dirs_preserving_precedence(self):
        mod_a = self.root / "mod_a"
        mod_b = self.root / "mod_b"
        (mod_a / "materials").mkdir(parents=True)
        (mod_b / "materials").mkdir(parents=True)
        (mod_a / "materials/shared.vmt").write_text("from_a")
        (mod_b / "materials/shared.vmt").write_text("from_b")
        (mod_b / "materials/only_b.vmt").write_text("only_b")
        extra_paths, _temp = bench.stage_mods((mod_a, mod_b), self.root / "work_merge", self.ctx.inst.tf_dir, "ctrl-m")
        self.assertEqual(len(extra_paths), 1)
        self.assertEqual((extra_paths[0] / "materials/shared.vmt").read_text(), "from_a")
        self.assertEqual((extra_paths[0] / "materials/only_b.vmt").read_text(), "only_b")

    def test_stage_mods_vpk_with_siblings_and_hud_extraction(self):
        vpk_dir = self.root / "vpks"
        vpk_dir.mkdir()
        main_vpk = vpk_dir / "pack_dir.vpk"
        sib_vpk = vpk_dir / "pack_000.vpk"
        _write_vpk(main_vpk, {"materials/a.vmt": b"UnlitGeneric {}", "resource/ui/hud.res": b"HUD"})
        sib_vpk.write_bytes(b"SIBLING")

        extra_paths, temp_dirs = bench.stage_mods((main_vpk,), self.root / "work2", self.ctx.inst.tf_dir, "ctrl-2")
        self.assertEqual(len(extra_paths), 1)
        self.assertTrue(extra_paths[0].name == "pack_dir.vpk")
        self.assertTrue((extra_paths[0].parent / "pack_000.vpk").is_file())
        self.assertEqual(len(temp_dirs), 1)
        self.assertEqual((temp_dirs[0] / "resource/ui/hud.res").read_bytes(), b"HUD")

    def test_plan_launch_joins_extra_search_paths(self):
        overlay = self.root / "sess" / launch.OVERLAY_MARK
        mod_a = self.root / "sess" / "mods" / "01_a"
        plan = launch.plan_launch(
            self.ctx.inst, overlay=overlay, session_dir=self.root / "sess",
            user_args=("-vulkan",), console_log="c.log", exec_cfg="tf2bench_run",
            extra_search_paths=(mod_a,),
        )
        idx = plan.argv.index("-insert_search_path")
        self.assertEqual(plan.argv[idx + 1], f"{overlay},{mod_a}")

        bad_mod = self.root / "sess" / "bad,name"
        with self.assertRaises(ConfigError):
            launch.plan_launch(
                self.ctx.inst, overlay=overlay, session_dir=self.root / "sess",
                user_args=("-vulkan",), console_log="c.log", exec_cfg="tf2bench_run",
                extra_search_paths=(bad_mod,),
            )

        with self.assertRaises(ConfigError):
            launch.plan_launch(
                self.ctx.inst, overlay=overlay, session_dir=self.root / "sess",
                user_args=("-vulkan",), console_log="c.log", exec_cfg="tf2bench_run",
                extra_args=("+" + "x" * 500,),
            )

    def test_guard_recovers_temp_dirs_after_crash(self):
        temp_hud = self.ctx.inst.tf_dir / "custom" / "!00_tf2bench_dead_01"
        temp_hud.mkdir(parents=True)
        (temp_hud / "info.vdf").write_text("x")
        state = self.root / "state2"
        held = guard.Guard(guard.guarded_files(self.ctx.inst.tf_dir), state, temp_dirs=(temp_hud,))
        held.__enter__()
        journal = json.loads((state / "guard.json").read_text())
        journal["pid"], journal["token"] = 2 ** 22 + 99999, "gone"
        (state / "guard.json").write_text(json.dumps(journal))
        restored = guard.recover(state)
        self.assertIn(str(temp_hud), restored)
        self.assertFalse(temp_hud.exists())

    def test_strip_conflicting_preloader_args_and_overlay_stub(self):
        # Known casual-pre-loader +exec w/config.cfg and +map/+map_background are stripped.
        cleaned, stripped = launch.strip_conflicting_user_args(
            ["-vulkan", "+exec", "w/config.cfg", "-novid", "+map", "itemtest", "+exec", "mybinds.cfg"],
            self.ctx.inst.tf_dir,
        )
        self.assertEqual(cleaned, ["-vulkan", "-novid", "+exec", "mybinds.cfg"])
        self.assertEqual(stripped, ["+exec w/config.cfg", "+map itemtest"])

        # Custom cfg on disk containing a map command is also stripped; commented map is kept.
        (self.ctx.inst.tf_dir / "cfg" / "preload_custom.cfg").write_text("map itemtest; wait 10; disconnect\n")
        (self.ctx.inst.tf_dir / "cfg" / "safe_binds.cfg").write_text("// map itemtest\nbind q lastinv\n")
        cleaned2, stripped2 = launch.strip_conflicting_user_args(
            ["-vulkan", "+exec", "preload_custom", "+exec", "safe_binds"],
            self.ctx.inst.tf_dir,
        )
        self.assertEqual(cleaned2, ["-vulkan", "+exec", "safe_binds"])
        self.assertEqual(stripped2, ["+exec preload_custom"])

        # build_overlay also plants a no-op cfg/w/config.cfg stub to neutralize autoexec invocations.
        overlay = self.root / "ov_stub"
        demo_path = _write_demo(self.root / "stub.dem")
        hdr = demo.read_header(demo_path)
        bench.build_overlay(self.ctx, bench.BenchSpec(demo=demo_path), overlay, hdr, 200, 4800)
        self.assertTrue((overlay / "cfg" / "w" / "config.cfg").is_file())
        self.assertNotIn("map ", (overlay / "cfg" / "w" / "config.cfg").read_text())


class CliExtensionTest(unittest.TestCase):
    def test_parses_mod_vprof_profile_and_compare(self):
        parser = cli.build_parser()
        run_args = parser.parse_args(["run", "--mod", "/tmp/a", "--mod", "/tmp/b.vpk", "--vprof"])
        self.assertEqual(run_args.mod, ["/tmp/a", "/tmp/b.vpk"])
        self.assertTrue(run_args.vprof)

        prof_args = parser.parse_args(["profile", "--mod", "/tmp/a", "--top", "15"])
        self.assertEqual((prof_args.mod, prof_args.top, prof_args.diff), (["/tmp/a"], 15, None))

        diff_args = parser.parse_args(["profile", "--diff", "/tmp/p1", "/tmp/p2", "--by", "inclusive"])
        self.assertEqual((diff_args.diff, diff_args.by), (["/tmp/p1", "/tmp/p2"], "inclusive"))

        cmp_args = parser.parse_args([
            "compare", "--pairs", "3", "--passes", "2", "--mute",
            "--base-cvar", "r_occlusion=1", "--cvar", "r_occlusion=0", "--mod", "/tmp/nohats",
        ])
        self.assertEqual((cmp_args.pairs, cmp_args.passes, cmp_args.mute), (3, 2, True))
        self.assertEqual((cmp_args.base_cvar, cmp_args.cvar, cmp_args.mod),
                         (["r_occlusion=1"], ["r_occlusion=0"], ["/tmp/nohats"]))


if __name__ == "__main__":
    unittest.main()
