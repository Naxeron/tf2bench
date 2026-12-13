"""File-format readers: KeyValues, VPK, demo headers, mastercomfig discovery, launch options."""

import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tf2bench import demo, mastercomfig, space, steam, vdf
from tf2bench.errors import ConfigError
from tf2bench.vpk import VpkFile

COMFIG = '''alias lod_low"r_rootlod 2;alias lod_level echo lod=low"
alias lod_high"r_rootlod 0;alias lod_level echo lod=high"
alias lod=low"alias lod lod_low"
alias lod=high"alias lod lod_high"
alias shadows=off"alias shadows shadows_off"
alias shadows=low"alias shadows shadows_low"
alias shadows=ultra"alias shadows shadows_ultra"
alias decals_sprays_support_aliases"decals=medium;decals_medium"
alias decals_off"r_decals 1;alias decals_sprays_support decals_sprays_support_aliases;alias decals_level echo decals=off"
alias decals_low"r_decals 9;alias decals_sprays_support;alias decals_level echo decals=low"
alias decals_medium"r_decals 32;alias decals_sprays_support;alias decals_level echo decals=medium"
alias decals=off"alias decals decals_off"
alias decals=low"alias decals decals_low"
alias decals=medium"alias decals decals_medium"
alias sprays_off"cl_spraydisable 1;alias sprays_level echo sprays=off"
alias sprays_keep"cl_spraydisable 0;decals_sprays_support;alias sprays_level echo sprays=keep"
alias sprays=off"alias sprays sprays_off"
alias sprays=keep"alias sprays sprays_keep"
alias jigglebones_off"cl_jiggle_bone_framerate_cutoff 0;alias jigglebones_level echo jigglesbones=off"
alias jigglebones_on"cl_jiggle_bone_framerate_cutoff 67;alias jigglebones_level echo jigglesbones=on"
alias jigglebones=off"alias jigglebones jigglebones_off"
alias jigglebones=on"alias jigglebones jigglebones_on"
alias post_processing=off"alias post_processing post_processing_off"
alias post_processing=low"alias post_processing post_processing_low"
alias post_processing=default"alias post_processing post_processing_default"
alias post_processing=calm"alias post_processing post_processing_calm"
alias fpscap=400"alias fpscap fpscap_400"
alias fpscap=unlimited"alias fpscap fpscap_unlimited"
alias vsync=off"alias vsync vsync_off"
alias vsync=on"alias vsync vsync_on"
alias brand_new=a"alias brand_new brand_new_a"
alias brand_new=b"alias brand_new brand_new_b"
alias preset=low"alias preset preset_low"
alias lod
alias shadows
alias fpscap fpscap_400
'''


def build_vpk(files: dict[str, bytes]) -> bytes:
    """A version-2 VPK with every file embedded after the directory tree."""
    tree, data = b"", b""
    by_ext: dict[str, dict[str, list[tuple[str, bytes]]]] = {}
    for full, content in files.items():
        directory, _, filename = full.rpartition("/")
        name, _, ext = filename.rpartition(".")
        by_ext.setdefault(ext, {}).setdefault(directory or " ", []).append((name, content))
    for ext, directories in by_ext.items():
        tree += ext.encode() + b"\0"
        for directory, entries in directories.items():
            tree += directory.encode() + b"\0"
            for name, content in entries:
                tree += name.encode() + b"\0" + struct.pack("<IHHIIH", 0, 0, 0x7FFF, len(data), len(content), 0xFFFF)
                data += content
            tree += b"\0"
        tree += b"\0"
    tree += b"\0"
    return struct.pack("<IIIIIII", 0x55AA1234, 2, len(tree), len(data), 0, 0, 0) + tree + data


def write_comfig_vpk(directory: Path) -> Path:
    path = directory / "mastercomfig-base.vpk"
    path.write_bytes(build_vpk({
        "cfg/comfig/comfig.cfg": COMFIG.encode(),
        "cfg/comfig/echo.cfg": b'alias version_comfig"echo mastercomfig version: 9.100.1 | July 3, 2026"\n',
        "cfg/presets/low.cfg": b'lod=low\nshadows=low\nsome_cvar 1\necho"Low preset selected"\n',
        "cfg/presets/ultra.cfg": b"lod=high\nshadows=ultra\n",
    }))
    return path


class VdfTest(unittest.TestCase):
    def test_nested_blocks_comments_and_escapes(self):
        data = vdf.loads('"Root"\n{\n\t"Key"\t\t"va\\"lue"  // trailing\n\t"Sub" { "a" "1" bare 2 }\n}\n')
        self.assertEqual(data, {"Root": {"Key": 'va"lue', "Sub": {"a": "1", "bare": "2"}}})

    def test_case_insensitive_lookup(self):
        data = vdf.loads('"UserLocalConfigStore" { "Software" { "valve" { "Steam" { "Apps" { "440" { "LaunchOptions" "-novid" } } } } } }')
        self.assertEqual(vdf.get(data, "userlocalconfigstore", "software", "Valve", "steam", "apps", "440", "launchoptions"), "-novid")
        self.assertIsNone(vdf.get(data, "nothing", "here"))

    def test_round_trip(self):
        original = {"demoactions": {"1": {"factory": "PlayCommands", "commands": 'echo "x"'}}}
        self.assertEqual(vdf.loads(vdf.dumps(original)), original)

    def test_unbalanced_input_is_rejected(self):
        for bad in ('"a" {', '"a" "b" }', '"lonely"'):
            with self.assertRaises(ValueError):
                vdf.loads(bad)


class VpkTest(unittest.TestCase):
    def test_reads_embedded_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.vpk"
            path.write_bytes(build_vpk({"cfg/a.cfg": b"hello", "cfg/sub/b.cfg": b"world", "root.txt": b"!"}))
            vpk = VpkFile(path)
            self.assertEqual(vpk.names(), ["cfg/a.cfg", "cfg/sub/b.cfg", "root.txt"])
            self.assertEqual(vpk.read("cfg/sub/b.cfg"), b"world")
            self.assertEqual(vpk.read_text("ROOT.TXT"), "!")
            self.assertIn("cfg/a.cfg", vpk)
            with self.assertRaises(KeyError):
                vpk.read("missing.cfg")

    def test_rejects_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.vpk"
            path.write_bytes(b"not a vpk at all")
            with self.assertRaises(ValueError):
                VpkFile(path)


class DemoTest(unittest.TestCase):
    def header_bytes(self, client=b"player", ticks=5241, seconds=78.615):
        def text(value):
            return value.ljust(260, b"\0")
        return (b"HL2DEMO\0" + struct.pack("<ii", 3, 24) + text(b"1.2.3.4:27015") + text(client) + text(b"pl_barnblitz")
                + text(b"tf") + struct.pack("<fiii", seconds, ticks, 5135, 1000))

    def test_reads_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.dem"
            path.write_bytes(self.header_bytes() + b"rest")
            header = demo.read_header(path)
            self.assertEqual((header.map_name, header.ticks, header.network_protocol), ("pl_barnblitz", 5241, 24))
            self.assertAlmostEqual(header.tick_interval, 0.015, places=5)
            self.assertTrue(header.is_pov)
            path.write_bytes(self.header_bytes(client=b"SourceTV Demo"))
            self.assertFalse(demo.read_header(path).is_pov)

    def test_rejects_non_demos(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.dem"
            path.write_bytes(b"x" * 2000)
            with self.assertRaises(ConfigError):
                demo.read_header(path)
            with self.assertRaises(ConfigError):
                demo.read_header(Path(tmp) / "missing.dem")

    def test_action_file_is_valid_keyvalues_in_tick_order(self):
        text = demo.render_actions([demo.Action(200, "echo B"), demo.Action(100, "echo A; developer 1")])
        actions = vdf.loads(text)["demoactions"]
        self.assertEqual([a["starttick"] for a in actions.values()], ["100", "200"])
        self.assertEqual(actions["1"]["commands"], "echo A; developer 1")
        self.assertTrue(all(a["factory"] == "PlayCommands" for a in actions.values()))
        with self.assertRaises(ValueError):
            demo.render_actions([demo.Action(5, 'say "quoted"')])


class MastercomfigTest(unittest.TestCase):
    def test_discovers_modules_levels_defaults_and_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            comfig = mastercomfig.load(write_comfig_vpk(Path(tmp)))
        self.assertEqual(comfig.version, "9.100.1")
        self.assertEqual(comfig.modules["shadows"], ("off", "low", "ultra"))
        self.assertNotIn("preset", comfig.modules)
        self.assertEqual(comfig.defaults, {"fpscap": "400"})
        self.assertEqual(comfig.presets["low"], {"lod": "low", "shadows": "low"})
        comfig.validate({"lod": "high"})
        with self.assertRaises(ConfigError):
            comfig.validate({"lod": "extreme"})
        with self.assertRaises(ConfigError):
            comfig.validate({"nope": "x"})

    def test_user_config_layers_preset_then_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            tf = Path(tmp)
            (tf / "custom").mkdir()
            comfig = mastercomfig.load(write_comfig_vpk(tf / "custom"))
            self.assertEqual(mastercomfig.find_vpk(tf).name, "mastercomfig-base.vpk")
            (tf / "custom/comfig-custom/cfg/app").mkdir(parents=True)
            (tf / "custom/comfig-custom/cfg/app/setup_hook.cfg").write_text("preset=low\n")
            (tf / "cfg/overrides").mkdir(parents=True)
            (tf / "cfg/overrides/modules.cfg").write_text("lod=high // mine\nbind x y\nfpscap=unlimited\n")
            user = mastercomfig.read_user_config(tf)
            self.assertEqual(user.preset, "low")
            self.assertEqual(user.modules, {"lod": "high", "fpscap": "unlimited"})
            self.assertEqual(user.effective(comfig), {"fpscap": "unlimited", "lod": "high", "shadows": "low"})
            rendered = mastercomfig.render_modules_cfg(user.modules_text, {"lod": "low"})
            self.assertTrue(rendered.startswith("lod=high // mine\nbind x y"))
            self.assertEqual(mastercomfig.parse_assignments(rendered)["lod"], "low")   # tf2bench's line comes last

    def test_missing_vpk_is_a_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                mastercomfig.find_vpk(Path(tmp))

    def test_level_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            comfig = mastercomfig.load(write_comfig_vpk(Path(tmp)))
        echoed = mastercomfig.parse_level_echo("preset=low lod=high noise shadows=ultra jigglesbones=on x=y".split(), comfig)
        self.assertEqual(echoed, {"preset": "low", "lod": "high", "shadows": "ultra", "jigglebones": "on"})

    def test_directory_hosted_mastercomfig_and_vpk_setup_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            tf = Path(tmp)
            hud = tf / "custom" / "technohud"
            (hud / "cfg" / "comfig").mkdir(parents=True)
            (hud / "cfg" / "presets").mkdir(parents=True)
            (hud / "cfg" / "app").mkdir(parents=True)
            (hud / "cfg" / "comfig" / "comfig.cfg").write_text(
                'alias lod=low "alias lod lod_low"\nalias lod=high "alias lod lod_high"\nalias lod lod_high\n',
                encoding="utf-8",
            )
            (hud / "cfg" / "comfig" / "echo.cfg").write_text("mastercomfig version: 9.100.1 |\n", encoding="utf-8")
            (hud / "cfg" / "presets" / "low.cfg").write_text("lod=low\n", encoding="utf-8")
            (hud / "cfg" / "app" / "setup_hook.cfg").write_text("preset=low\n", encoding="utf-8")
            found = mastercomfig.find_vpk(tf)
            self.assertEqual(found, hud)
            comfig = mastercomfig.load(found)
            self.assertEqual(comfig.version, "9.100.1")
            self.assertEqual(comfig.presets["low"], {"lod": "low"})
            self.assertEqual(mastercomfig.read_user_config(tf).preset, "low")

            # Also verify VPK-packed setup_hook.cfg is read when loose hook is absent.
            tf2 = Path(tmp) / "tf2"
            (tf2 / "custom").mkdir(parents=True)
            (tf2 / "custom" / "hook.vpk").write_bytes(build_vpk({"cfg/app/setup_hook.cfg": b"preset=medium-low\n"}))
            self.assertEqual(mastercomfig.read_user_config(tf2).preset, "medium-low")


class SpaceTest(unittest.TestCase):
    META = {"forced": {"fpscap": "unlimited", "vsync": "off"},
            "groups": {"visual": ["lod", "shadows", "decals", "post_processing", "gone"], "sound": ["sound"]},
            "ladders": {"post_processing": ["off", "low", "calm", "removed"]},
            "pinned": {"modules": ["fpscap", "vsync", "sprays", "jigglebones"]}, "hints": {"gpu": ["shadows"]}}

    def comfig(self):
        with tempfile.TemporaryDirectory() as tmp:
            return mastercomfig.load(write_comfig_vpk(Path(tmp)))

    def test_builds_from_installed_levels(self):
        built = space.build(self.comfig(), metadata=self.META)
        self.assertEqual([m.name for m in built.modules], ["lod", "shadows", "decals", "post_processing"])
        self.assertEqual(built["decals"].ladder, ("off", "low", "medium"))
        constrained = space.build(self.comfig(), metadata=self.META, effective={"sprays": "keep"})
        self.assertEqual(constrained["decals"].ladder, ("low", "medium"))
        self.assertIn("sprays=keep", " ".join(constrained.notes))
        unlocked = space.build(self.comfig(), metadata=self.META, effective={"sprays": "keep"}, pins={"sprays": "off"})
        self.assertEqual(unlocked["decals"].ladder, ("off", "low", "medium"))
        self.assertEqual(built["post_processing"].ladder, ("off", "low", "calm"))
        self.assertTrue(built["shadows"].gpu_hint)
        self.assertEqual(built.floor(), {"lod": "low", "shadows": "off", "decals": "off", "post_processing": "off"})
        self.assertEqual(built.ceiling()["shadows"], "ultra")
        notes = " ".join(built.notes)
        self.assertIn("gone: not defined", notes)
        self.assertIn("removed", notes)
        self.assertIn("brand_new: unknown", notes)
        self.assertEqual(built.overrides({"lod": "high"}), {"lod": "high", "fpscap": "unlimited", "vsync": "off"})
        with self.assertRaises(ConfigError):
            built.overrides({"fpscap": "400"})

    def test_only_groups_and_pins(self):
        comfig = self.comfig()
        self.assertEqual([m.name for m in space.build(comfig, only=["shadows"], metadata=self.META).modules], ["shadows"])
        pinned = space.build(comfig, pins={"lod": "high"}, metadata=self.META)
        self.assertNotIn("lod", [m.name for m in pinned.modules])
        self.assertEqual(pinned.overrides({})["lod"], "high")
        with self.assertRaises(ConfigError):
            space.build(comfig, only=["fpscap"], metadata=self.META)
        with self.assertRaises(ConfigError):
            space.build(comfig, groups=["nonsense"], metadata=self.META)

    def test_shipped_metadata_is_consistent(self):
        meta = space.load_metadata()
        searched = [name for group in meta["groups"].values() for name in group]
        self.assertEqual(len(searched), len(set(searched)))
        self.assertFalse(set(searched) & set(meta["pinned"]["modules"]))
        self.assertEqual(set(meta["groups"]), set(space.GROUP_NAMES))


class LaunchOptionsTest(unittest.TestCase):
    def test_plain_arguments(self):
        options = steam.parse_launch_options("-novid -particles 1")
        self.assertEqual((options.args, options.env, options.wrapper), (("-novid", "-particles", "1"), {}, ()))

    def test_command_placeholder_splits_env_and_wrapper(self):
        options = steam.parse_launch_options("FOO=1 BAR=x gamemoderun %command% -novid")
        self.assertEqual(options.env, {"FOO": "1", "BAR": "x"})
        self.assertEqual(options.wrapper, ("gamemoderun",))
        self.assertEqual(options.args, ("-novid",))

    def test_empty(self):
        self.assertEqual(steam.parse_launch_options("  ").args, ())

    def test_flatpak_library_folders_remaps_sandbox_home_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fp_home = fake_home / ".var/app/com.valvesoftware.Steam"
            steam_root = fp_home / ".local/share/Steam"
            extra_lib = fp_home / "Games/SteamLib"
            (steam_root / "steamapps").mkdir(parents=True)
            extra_lib.mkdir(parents=True)
            (steam_root / "steamapps/libraryfolders.vdf").write_text(
                f'"libraryfolders" {{ "0" {{ "path" "{fake_home / ".local/share/Steam"}" }} '
                f'"1" {{ "path" "{fake_home / "Games/SteamLib"}" }} }}\n',
                encoding="utf-8",
            )
            with mock.patch.object(Path, "home", return_value=fake_home):
                folders = steam.library_folders(steam_root)
            self.assertEqual([f.resolve() for f in folders], [steam_root.resolve(), extra_lib.resolve()])

    def test_find_steam_root_prefers_install_with_tf2(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            empty_native = fake_home / ".local/share/Steam"
            (empty_native / "steamapps").mkdir(parents=True)
            fp_steam = fake_home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"
            (fp_steam / "steamapps/common/Team Fortress 2").mkdir(parents=True)
            (fp_steam / "steamapps/appmanifest_440.acf").write_text(
                '"AppState" { "installdir" "Team Fortress 2" "buildid" "999" }\n', encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=fake_home), \
                 mock.patch.dict("os.environ", {"TF2BENCH_STEAM_ROOT": ""}):
                self.assertEqual(steam.find_steam_root(), fp_steam.resolve())


if __name__ == "__main__":
    unittest.main()
