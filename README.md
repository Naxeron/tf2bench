# tf2bench

Automated, repeatable FPS benchmarks of Team Fortress 2, and a search that uses them to find
the [mastercomfig](https://comfig.app) module settings with the highest visual quality that
costs no measurable FPS.

It plays a demo in **real time** and records every presented frame, so the numbers are what
you would see in play. It does not use `timedemo` (see [methodology](docs/methodology.md)).

Linux with the native TF2 client (`-vulkan`) is the tested platform, with both native and
Flatpak Steam (`com.valvesoftware.Steam`). Windows code paths exist but are untested. Python
3.11+, standard library only. Needs Steam running,
[MangoHud](https://github.com/flightlessmango/MangoHud) installed (or the Flatpak Vulkan layer
`org.freedesktop.Platform.VulkanLayer.MangoHud` matching Steam's runtime branch), and
mastercomfig installed.

## Start here

From this checkout:

```sh
python3 -m tf2bench doctor             # what this machine can do, and what is missing
python3 -m tf2bench run --mute         # benchmark your current settings (about 4 minutes)
```

`run` starts the game, plays the benchmark demo once quickly as a warm-up and then twice at
normal speed, prints average FPS and frame-time lows per pass, and closes the game. The game
takes over the screen while it runs.

The default demo is shounic's 24-player `sbmrk24.dem`, the one
[mastercomfig's benchmark guide](https://docs.comfig.app/latest/benchmarks/) uses. Put it in
`demos/`, or pass any demo with `--demo`.

```sh
python3 -m tf2bench run --set shadows=ultra --set lod=low     # try module levels
python3 -m tf2bench run --cvar mat_queue_mode=2               # or a console variable
python3 -m tf2bench run --mod /path/to/mod --vprof            # test a mod overlay + CPU VPROF
python3 -m tf2bench profile --mod /path/to/mod --mute         # top main-thread CPU scopes
python3 -m tf2bench profile --diff base.txt cand.txt          # diff two VPROF captures
python3 -m tf2bench compare --pairs 3 --mod /path/to/mod      # paired randomized A/B test
python3 -m tf2bench run --launches 3 --passes 2               # repeat for a spread
python3 -m tf2bench modules                                   # modules, levels, your values
```

## Startup and demo load times

```sh
python3 -m tf2bench loadtime run --demo swift.dem --mute                    # startup + cold + warm reload (~25 s)
python3 -m tf2bench loadtime run --demo swift.dem --demo suijin.dem --mute  # also measures cross-map load
python3 -m tf2bench loadtime run --demo swift.dem --mute --profile          # sub-ms COM_TimestampedLog breakdown
python3 -m tf2bench loadtime run --startup-only --keep-preloader --mute     # real daily startup incl. preloader
python3 -m tf2bench loadtime compare --demo swift.dem --pairs 3 --mute --cvar mod_dynamicunloadtex=0
python3 -m tf2bench loadtime inspect results/loadtime-...                   # summarize a saved timestamped.log
python3 -m tf2bench loadtime diff results/base results/cand                 # phase-by-phase timelog diff
```

`loadtime` does not require MangoHud and stops each demo at tick 20 (~0.3 s). With `--profile`,
`-profile` captures Source's `timestamped.log` into the run directory and restores the game folder
via the file guard.

## Find the best settings

```sh
python3 -m tf2bench plan               # what would be searched, and how long it takes
python3 -m tf2bench optimize           # the full search; plan for an unattended night
python3 -m tf2bench optimize -c screen # a shorter, coarser search
```

The search measures the noise of your machine first, then tests every module, then tests the
surviving upgrades together, and finally confirms the result against the fastest
configuration. It ends with a verdict:

| Verdict | Meaning |
| --- | --- |
| `PASS` | The recommended settings are within the tolerance (default 1%) of the fastest configuration found, with statistical confidence. |
| `BORDERLINE` | They measured close, but noise leaves room for more than the tolerance. |
| `FASTEST` / `NOTHING_FREE` | The recommendation is the fastest configuration itself. |
| `UNCONFIRMED` | No combination of upgrades could be confirmed; the fastest configuration is recommended. |
| `NOT_CERTIFIABLE` | The machine is too noisy for the full search to certify the tolerance. Nothing was searched; the message says what to do. |

A run can be interrupted at any time and continued:

```sh
python3 -m tf2bench optimize --resume results/optimize-20261113-220000
python3 -m tf2bench report             # summarize the latest run again
python3 -m tf2bench apply              # install its modules.cfg (your file is backed up)
```

Useful options: `--only lod,shadows` or `--groups visual,sound` to narrow the search,
`--pin ragdolls=off` to fix a module, `--tolerance 0.02` to accept a larger loss.

For steady results close browsers, chat clients and anything else that uses the CPU or GPU,
and leave the machine alone while it runs.

## What it does to your files

- Your `modules.cfg` is never edited. Each launch gets a temporary folder that the game
  searches first (`-insert_search_path`), holding the settings for that launch.
- The game rewrites `tf/cfg/config.cfg` and `tf/videoconfig_linux.cfg` while it runs. tf2bench
  copies both aside beforehand and puts them back afterwards, including after Ctrl-C. If a
  run is killed outright, the next tf2bench command repairs them, or run
  `python3 -m tf2bench restore`.
- Benchmark launches use `-insecure` (VAC off; only demos are played) on top of your own
  Steam launch options.
- Only `tf2bench apply` changes your settings, and it keeps a dated backup next to the file.

## Use it from other tools

`tf2bench run --json` prints one JSON object on stdout and nothing else, in the metric
protocol that [schedbench](https://github.com/Naxeron/schedbench) reads. See
[docs/integration.md](docs/integration.md) for the format, a schedbench workload and the
Python API.

## Documentation

- [docs/methodology.md](docs/methodology.md): how a launch is measured and how the search decides
- [docs/configuration.md](docs/configuration.md): commands, profiles and options
- [docs/integration.md](docs/integration.md): JSON output, schedbench, Python API

## Development

```sh
python3 -m unittest discover -s tests -v
```

The optimizer is tested against a simulated game in `tests/sim_benchmark.py`; nothing in the
test suite starts Team Fortress 2.
