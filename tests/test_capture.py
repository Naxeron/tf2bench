"""Markers from the console log, MangoHud frame logs, window metrics, and the file guard."""

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tf2bench import guard, stats
from tf2bench.capture import mangohud, markers
from tf2bench.errors import ConfigError, MeasurementError

FIXTURES = Path(__file__).parent / "fixtures"


class MarkerTest(unittest.TestCase):
    def test_tail_reports_each_marker_once_with_the_time_it_appeared(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console.log"
            ticks = iter(range(100, 200))
            tail = markers.LogTail(path, clock=lambda: float(next(ticks)))
            self.assertEqual(tail.poll(), [])                      # file not there yet
            path.write_text("noise\nTF2BENCH_BEGIN \nlod=low \n")
            first = tail.poll()
            self.assertEqual([(m.kind, m.index) for m in first], [("BEGIN", None)])
            with path.open("a") as handle:
                handle.write("TF2BENCH_LEVELS_1 \nTF2BENCH_PRE_2 \n")
            second = tail.poll()
            self.assertEqual([(m.kind, m.index) for m in second], [("LEVELS", 1), ("PRE", 2)])
            self.assertGreater(second[0].seen, first[0].seen)
            self.assertEqual(tail.poll(), [])
            self.assertEqual(tail.first("PRE", 2).seen, second[1].seen)
            self.assertEqual(tail.count("BEGIN"), 1)

    def test_marker_split_across_reads_is_not_reported_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console.log"
            tail = markers.LogTail(path)
            path.write_text("TF2BENCH_STA")
            self.assertEqual(tail.poll(), [])
            with path.open("a") as handle:
                handle.write("RT_12 \n")
            self.assertEqual([(m.kind, m.index) for m in tail.poll()], [("START", 12)])

    def test_survives_the_scrambling_the_engine_does(self):
        # Real behaviour: other console output lands on the marker's line, before or after it.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console.log"
            path.write_text("somebody :  hello TF2BENCH_START_1 \nTF2BENCH_END_1 x killed y with z.\n")
            tail = markers.LogTail(path)
            self.assertEqual([(m.kind, m.index) for m in tail.poll()], [("START", 1), ("END", 1)])

    def test_real_console_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console.log"
            path.write_bytes((FIXTURES / "console.log").read_bytes())
            tail = markers.LogTail(path)
            kinds = [(m.kind, m.index) for m in tail.poll()]
        self.assertEqual(kinds[:2], [("BEGIN", None), ("LEVELS", None)])    # recorded before segments were numbered
        self.assertIn(("START", 1), kinds)
        self.assertIn(("DONE", None), kinds)
        self.assertGreaterEqual(tail.count("GO"), 2)                          # warm-up and measured pass
        levels = markers.parse_assignments(tail.text.split("TF2BENCH_BEGIN")[1].split("TF2BENCH_LEVELS")[0])
        self.assertEqual(levels["lod"], "low")
        self.assertEqual(levels["fpscap"], "unlimited")
        self.assertGreater(len(levels), 50)
        seconds, frames, fps = markers.engine_playback_reports(tail.text)[0]
        self.assertEqual(seconds, 75.0)
        self.assertAlmostEqual(frames / seconds, fps, delta=0.5)
        self.assertIsNone(tail.fatal())

    def test_between_and_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console.log"
            path.write_text("TF2BENCH_APPLY_2 \nlod=high \nTF2BENCH_LEVELS_2 \n")
            tail = markers.LogTail(path)
            tail.poll()
            self.assertIsNone(tail.between(("BEGIN", None), ("LEVELS", 1)))
            self.assertEqual(markers.parse_assignments(tail.between(("APPLY", 2), ("LEVELS", 2))), {"lod": "high"})
            with path.open("a") as handle:
                handle.write("CDemoFile::Open: couldn't open file tf2bench_p1.dem for reading.\n")
            tail.poll()
            self.assertIn("couldn't open file", tail.fatal())

    def test_fatal_incremental_across_split_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console.log"
            tail = markers.LogTail(path)
            path.write_text("ok line 1\nMissing ")
            tail.poll()
            self.assertIsNone(tail.fatal())
            with path.open("a") as handle:
                handle.write("map pl_nowhere.bsp\n")
            tail.poll()
            self.assertIn("Missing map", tail.fatal())

    def test_token(self):
        self.assertEqual(markers.token("GO"), "TF2BENCH_GO")
        self.assertEqual(markers.token("END", 3), "TF2BENCH_END_3")


class MangoHudTest(unittest.TestCase):
    def test_parses_real_log(self):
        log = mangohud.parse_log(FIXTURES / "mangohud_frames.csv", telemetry_step=100)
        self.assertEqual(len(log.elapsed), 1200)
        self.assertEqual(log.elapsed, sorted(log.elapsed))
        self.assertLess(log.elapsed[0], 0.05)
        self.assertEqual(log.system["cpu"], "Example CPU")
        self.assertEqual(len(log.telemetry["gpu_load"]), 12)
        fps = (len(log.elapsed) - 1) / (log.elapsed[-1] - log.elapsed[0])
        self.assertTrue(200 < fps < 700, fps)

    def test_ignores_a_row_cut_short_and_rejects_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log.csv"
            path.write_text("os,cpu\nx,y\nfps,frametime,elapsed\n100,10,1000000\n100,10,11000000\n100,1")
            self.assertEqual(mangohud.parse_log(path).elapsed, [0.001, 0.011])
            path.write_text("something,else\n1,2\n")
            with self.assertRaises(MeasurementError):
                mangohud.parse_log(path)

    def test_config_logs_every_frame_without_a_limiter(self):
        text = mangohud.config_text(Path("/tmp/out"), "tf2bench-1")
        lines = text.splitlines()
        self.assertIn("no_display", lines)
        self.assertIn("log_interval=0", lines)
        self.assertIn("fps_limit=0", lines)
        self.assertIn("control=tf2bench-1", lines)
        self.assertIn("output_folder=/tmp/out", lines)

    def test_frame_log_files_skips_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("tf_1.csv", "tf_1_summary.csv", "tf_2.csv"):
                (Path(tmp) / name).write_text("x")
            self.assertEqual([p.name for p in mangohud.frame_log_files(Path(tmp))], ["tf_1.csv", "tf_2.csv"])

    def test_control_reports_unreachable_socket(self):
        control = mangohud.Control("tf2bench-test-socket-that-does-not-exist", connect_timeout=0.05)
        with self.assertRaises(MeasurementError) as caught:
            control.start_logging()
        self.assertIn("-vulkan", str(caught.exception))
        self.assertIsNone(control.stop_logging())

    def test_control_retries_connect_and_drains_stale_finished_bytes(self):
        name = f"tf2bench-test-ctrl-{os.getpid()}-{time.monotonic_ns()}"
        received: list[bytes] = []
        ready = threading.Event()

        def server():
            time.sleep(0.08)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind("\0" + name)
            srv.listen(1)
            srv.settimeout(2.0)
            ready.set()
            conn, _ = srv.accept()
            conn.settimeout(2.0)
            try:
                conn.sendall(b"MangoHudControlVersion=1;")
                received.append(conn.recv(64))          # :logging=1;
                # Inject a stale LoggingFinished before :logging=0; arrives.
                conn.sendall(b"LoggingFinished;")
                received.append(conn.recv(64))          # :logging=0;
                time.sleep(0.05)
                conn.sendall(b"LoggingFinished;")
            finally:
                conn.close()
                srv.close()

        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        control = mangohud.Control(name, connect_timeout=1.0)
        try:
            control.start_logging()
            time.sleep(0.05)                            # let the stale LoggingFinished sit in the recv buffer
            before_stop = time.monotonic()
            finished = control.stop_logging(timeout=1.0)
            self.assertIsNotNone(finished)
            self.assertGreaterEqual(finished - before_stop, 0.04)   # waited for the fresh LoggingFinished
        finally:
            control.close()
            thread.join(timeout=2.0)
        self.assertEqual(received, [b":logging=1;", b":logging=0;"])

    def test_flatpak_layer_detection_checks_matching_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(mangohud.installed(flatpak=True, runtime_branch=("x86_64", "26.08"), flatpak_roots=(root,)))
            layer_dir = (root / "runtime" / mangohud.FLATPAK_MANGOHUD_EXT / "x86_64" / "26.08"
                         / "active/files/share/vulkan/implicit_layer.d")
            layer_dir.mkdir(parents=True)
            (layer_dir / "MangoHud.x86_64.json").write_text("{}")
            self.assertTrue(mangohud.installed(flatpak=True, runtime_branch=("x86_64", "26.08"), flatpak_roots=(root,)))
            self.assertTrue(mangohud.installed(flatpak=True, runtime_branch=None, flatpak_roots=(root,)))
            self.assertFalse(mangohud.installed(flatpak=True, runtime_branch=("x86_64", "24.08"), flatpak_roots=(root,)))


class PresentMonTest(unittest.TestCase):
    def test_parser_and_command_line(self):
        from tf2bench.capture import presentmon
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pm.csv"
            path.write_text("Application,ProcessID,MsBetweenPresents\ntf_win64.exe,42,2.5\ntf_win64.exe,42,2.5\ntf_win64.exe,42,5.0\n")
            log = presentmon.parse_log(path)
            self.assertEqual([round(v, 4) for v in log.elapsed], [0.0025, 0.005, 0.01])
            path.write_text("a,b\n1,2\n")
            with self.assertRaises(MeasurementError):
                presentmon.parse_log(path)
        argv = presentmon.command("PresentMon.exe", 42, Path("out.csv"), 80.4)
        self.assertEqual(argv[:5], ["PresentMon.exe", "--process_id", "42", "--output_file", "out.csv"])
        self.assertIn("--terminate_after_timed", argv)


class WindowMetricsTest(unittest.TestCase):
    def test_steady_frames(self):
        times = [i * 0.0025 for i in range(4001)]                 # 400 fps for 10 s
        m = stats.window_metrics(times)
        self.assertAlmostEqual(m["avg_fps"], 400.0, places=6)
        self.assertAlmostEqual(m["low_1pct_fps"], 400.0, places=6)
        self.assertAlmostEqual(m["frametime_p99_ms"], 2.5, places=6)
        self.assertEqual(m["frames"], 4000.0)

    def test_stutter_shows_in_the_lows_not_the_average(self):
        times, now = [0.0], 0.0
        for i in range(10000):
            now += 0.020 if i % 200 == 0 else 0.002               # a 20 ms hitch every 200 frames
            times.append(now)
        m = stats.window_metrics(times)
        self.assertAlmostEqual(m["avg_fps"], 10000 / now, places=6)
        self.assertGreater(m["avg_fps"], 450)
        self.assertLess(m["low_1pct_fps"], 100)                   # slowest 1% are half hitches
        self.assertAlmostEqual(m["low_0p1pct_fps"], 50.0, places=6)
        self.assertAlmostEqual(m["frametime_max_ms"], 20.0, places=6)

    def test_cut_window_is_half_open(self):
        times = [0.0, 1.0, 2.0, 3.0, 4.0]
        self.assertEqual(list(stats.cut_window(times, 1.0, 3.0)), [1.0, 2.0])
        self.assertEqual(list(stats.cut_window(times, 0.5, 10.0)), [1.0, 2.0, 3.0, 4.0])

    def test_too_few_frames_is_an_error(self):
        with self.assertRaises(MeasurementError):
            stats.window_metrics([0.0, 0.1, 0.2])
        with self.assertRaises(MeasurementError):
            stats.window_metrics([1.0] * 120)

    def test_summarize(self):
        s = stats.summarize([10.0, 12.0, 14.0])
        self.assertEqual((s["n"], s["mean"], s["median"], s["min"], s["max"]), (3, 12.0, 12.0, 10.0, 14.0))
        self.assertAlmostEqual(s["stdev"], 2.0)
        self.assertIsNone(stats.summarize([5.0])["stdev"])
        self.assertEqual(stats.summarize([])["n"], 0)

    def test_student_t_and_paired_statistics(self):
        for p, df, expected in ((0.975, 10, 2.228139), (0.99, 4, 3.746947), (0.95, 1, 6.313752),
                                (0.99, 30, 2.457262), (0.5, 3, 0.0), (0.025, 10, -2.228139)):
            self.assertAlmostEqual(stats.t_ppf(p, df), expected, places=3)
        self.assertAlmostEqual(stats.t_cdf(2.228139, 10) + stats.t_sf(2.228139, 10), 1.0, places=12)

        r = stats.paired_ratio([400.0, 410.0, 390.0], [440.0, 451.0, 429.0])
        self.assertEqual(r["n"], 3)
        self.assertAlmostEqual(r["pct"], 10.0, places=4)
        self.assertAlmostEqual(r["se_pct"], 0.0, places=4)

        d = stats.paired_delta([10.0, 10.2, 9.8], [8.0, 8.1, 7.9])
        self.assertEqual(d["n"], 3)
        self.assertAlmostEqual(d["delta_s"], -2.0, places=4)
        self.assertLess(d["ci95_high_s"], -1.5)


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.config = root / "config.cfg"
        self.video = root / "video.cfg"
        self.created = root / "created.cfg"
        self.config.write_text("original config")
        self.video.write_text("original video")

    def tearDown(self):
        self.tmp.cleanup()

    def files(self):
        return [self.config, self.video, self.created]

    def test_restores_changed_and_removes_created_files(self):
        with guard.Guard(self.files(), self.state):
            self.config.write_text("rewritten by the game")
            self.created.write_text("new file")
        self.assertEqual(self.config.read_text(), "original config")
        self.assertEqual(self.video.read_text(), "original video")
        self.assertFalse(self.created.exists())
        self.assertFalse((self.state / "guard.json").exists())

    def test_restores_when_the_body_raises(self):
        with self.assertRaises(KeyboardInterrupt):
            with guard.Guard(self.files(), self.state):
                self.video.write_text("changed")
                raise KeyboardInterrupt
        self.assertEqual(self.video.read_text(), "original video")

    def test_recovers_after_a_killed_run(self):
        held = guard.Guard(self.files(), self.state)
        held.__enter__()
        self.config.write_text("left behind")
        journal = json.loads((self.state / "guard.json").read_text())
        journal["pid"], journal["token"] = 2 ** 22 + 12345, "gone"          # a process that no longer exists
        (self.state / "guard.json").write_text(json.dumps(journal))
        self.assertEqual(guard.recover(self.state), [str(self.config)])
        self.assertEqual(self.config.read_text(), "original config")
        self.assertEqual(guard.recover(self.state), [])

    def test_refuses_while_another_run_holds_the_guard(self):
        held = guard.Guard(self.files(), self.state)
        held.__enter__()
        journal = json.loads((self.state / "guard.json").read_text())
        journal["pid"] = os.getppid()                                         # some other live process
        journal["token"] = guard._process_token(os.getppid())
        (self.state / "guard.json").write_text(json.dumps(journal))
        self.assertEqual(guard.recover(self.state), "busy")
        with self.assertRaises(ConfigError):
            guard.Guard(self.files(), self.state).__enter__()

    def test_entering_again_repairs_a_stale_journal_first(self):
        held = guard.Guard(self.files(), self.state)
        held.__enter__()
        self.config.write_text("left behind")
        journal = json.loads((self.state / "guard.json").read_text())
        journal["pid"], journal["token"] = 2 ** 22 + 12345, "gone"
        (self.state / "guard.json").write_text(json.dumps(journal))
        with guard.Guard(self.files(), self.state):
            self.assertEqual(self.config.read_text(), "original config")     # repaired before the new snapshot


if __name__ == "__main__":
    unittest.main()
