"""A simulated game for testing the optimizer without launching anything.

The world gives every module level a cost in milliseconds of CPU frame time and a GPU load.
Frame time is ``max(cpu_ms, gpu_ms)``, so GPU-heavy upgrades can each be free on their own and
still cost FPS together once the GPU becomes the bottleneck. Noise has a launch-level and a
pass-level part, plus optional drift and disturbed launches.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from tf2bench.optimize import strategy
from tf2bench.optimize.runlog import LaunchRecord


@dataclass
class World:
    ladders: dict[str, list[str]]
    cpu_cost: dict[str, list[float]] = field(default_factory=dict)   # ms added at each level, index-aligned
    gpu_cost: dict[str, list[float]] = field(default_factory=dict)
    base_cpu_ms: float = 2.0
    base_gpu_ms: float = 1.0
    launch_sd: float = 0.0            # sd of ln fps between launches
    pass_sd: float = 0.0              # sd of ln fps between passes of one launch
    drift_per_hour: float = 0.0       # ln fps per hour
    outlier_rate: float = 0.0
    outlier_shift: float = -0.03
    launch_seconds: float = 120.0
    current: dict[str, str] | None = None
    seed: int = 0

    def frame_ms(self, config: dict[str, str]) -> float:
        cpu, gpu = self.base_cpu_ms, self.base_gpu_ms
        for name, level in config.items():
            position = self.ladders[name].index(level)
            cpu += self.cpu_cost.get(name, [0.0] * len(self.ladders[name]))[position]
            gpu += self.gpu_cost.get(name, [0.0] * len(self.ladders[name]))[position]
        return max(cpu, gpu)

    def true_fps(self, config: dict[str, str]) -> float:
        return 1000.0 / self.frame_ms(config)

    def header(self, **params) -> dict:
        return {"modules": [{"name": n, "ladder": lv, "gpu": bool(self.gpu_cost.get(n))} for n, lv in self.ladders.items()],
                "params": params}


class Simulator:
    """Plays the role of the benchmark runner: fulfils planned launches from a World."""

    def __init__(self, world: World):
        self.world = world
        self.random = random.Random(world.seed)
        self.clock = 1_000_000.0
        self.launches: list[LaunchRecord] = []

    def run(self, planned: strategy.Planned) -> LaunchRecord:
        world = self.world
        config = planned.config if planned.config is not None else (world.current or {n: lv[0] for n, lv in world.ladders.items()})
        level = math.log(world.true_fps(config))
        level += self.random.gauss(0.0, world.launch_sd) + world.drift_per_hour * (self.clock - 1_000_000.0) / 3600.0
        if self.random.random() < world.outlier_rate:
            level += world.outlier_shift
        passes = []
        for _ in range(planned.passes):
            fps = math.exp(level + self.random.gauss(0.0, world.pass_sd))
            passes.append({"avg_fps": fps, "low_1pct_fps": fps * 0.5 * math.exp(self.random.gauss(0.0, 3 * world.pass_sd))})
        record = LaunchRecord(id=len(self.launches) + 1, key=planned.key, stage=planned.stage, config=planned.config,
                              passes=planned.passes, ok=True, started=self.clock, duration=world.launch_seconds,
                              pass_metrics=passes)
        self.clock += world.launch_seconds
        self.launches.append(record)
        return record


def optimize(world: World, limit: int = 2000, stop_after: int | None = None, **params) -> tuple[strategy.Evaluation, Simulator]:
    """Drive the strategy to completion (or for ``stop_after`` launches) against a simulated world."""
    simulator = Simulator(world)
    header = world.header(**params)
    for _ in range(limit):
        evaluation = strategy.evaluate(header, simulator.launches)
        if evaluation.finished or (stop_after is not None and len(simulator.launches) >= stop_after):
            return evaluation, simulator
        simulator.run(evaluation.next)
    raise AssertionError(f"strategy did not finish within {limit} launches")


def typical_world(seed: int = 0, launch_sd: float = 0.003, pass_sd: float = 0.003, **overrides) -> World:
    """Thirty modules: ten with real costs at their upper levels, twenty free."""
    rng = random.Random(1000 + seed)
    ladders, cpu = {}, {}
    for i in range(30):
        levels = rng.choice([2, 3, 4, 5])
        name = f"m{i:02d}"
        ladders[name] = [f"l{k}" for k in range(levels)]
        if i % 3 == 0:                                   # a costly module
            free_up_to = rng.randrange(0, levels - 1)    # highest level that is still free
            top = rng.uniform(0.04, 0.5)                 # ms at the top level (about 2% to 25% at 500 fps)
            steps = levels - 1 - free_up_to
            cpu[name] = [0.0 if k <= free_up_to else top * (k - free_up_to) / steps for k in range(levels)]
        else:
            cpu[name] = [0.0] * levels
    return World(ladders, cpu, launch_sd=launch_sd, pass_sd=pass_sd, seed=seed, **overrides)


def best_free(world: World) -> dict[str, str]:
    """The highest level of every module that truly costs nothing on its own."""
    best = {}
    for name, levels in world.ladders.items():
        costs = world.cpu_cost.get(name, [0.0] * len(levels))
        best[name] = levels[max(k for k in range(len(levels)) if costs[k] <= min(costs) + 1e-12)]
    return best
