"""The search, as a pure function of the run header and the launch log.

``evaluate`` replays everything measured so far, makes every decision the data supports, and
returns either the next launch to run or the final result. It keeps no state of its own, so an
interrupted run resumes by calling it again, and a report is the same replay.

Stages (see ``docs/methodology.md``):

  calibrate  one ceiling launch, several floor launches: noise, passes per launch, sanity checks
  screen     each module alone at its top level on the floor; costly levels step down
  refine     every shortlisted upgrade at once in an orthogonal design; detectable costs dropped
  confirm    candidate against base in adjacent pairs; the only formal claim the tool makes
  repair     only after a failed confirm: remove what the evidence blames, confirm again
  context    the user's current configuration, for the report

The unit of evidence is a launch: ``y`` = mean of ln(fps) over its measured passes. A cost is
``y(without) - y(with)``, which for small values is the fractional FPS loss.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from . import design, mathx
from .runlog import PRIMARY, SECONDARY, LaunchRecord

DEFAULTS = {
    "mode": "optimize",          # "optimize" (all stages) or "screen" (calibrate, screen top level, confirm)
    "tolerance": 0.01,           # FPS the final configuration may lose against the base
    "seed": 1,
    "cal_floor": 5,
    "cal_passes": 3,
    "probe_passes": 1,           # passes of a screening probe: cheap and coarse
    "main_passes": 2,            # passes of references and of refine and confirm launches
    "ref_every": 8,
    "budget_hours": None,
    "proceed_anyway": False,     # continue when the tolerance cannot be certified at this noise level
}
MARGINAL_T = 4.5                 # a single launch must clear this to be called costly without a re-test
LOOKS = {"optimize": ((3, 4, 6, 8, 12, 16), 0.0152, 8), "screen": ((2, 3, 4, 6), 0.0205, 6)}
REPAIR_LOOKS = ((2, 3, 4), 0.0258)
VETO_NOISE = 0.015               # 1% low is only consulted when its launch-to-launch sd is below this
VETO_REFINE, VETO_CONFIRM = 0.02, 0.03


class StrategyError(Exception):
    """The run cannot continue because the log contradicts the header."""


@dataclass(frozen=True)
class Planned:
    key: str
    stage: str
    config: dict[str, str] | None
    passes: int
    note: str


@dataclass
class Evaluation:
    stage: str
    next: Planned | None
    finished: bool
    result: dict | None
    events: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)


class _Need(Exception):
    def __init__(self, planned: Planned):
        self.planned = planned


class _Stop(Exception):
    def __init__(self, result: dict):
        self.result = result


def evaluate(header: dict, launches: list[LaunchRecord]) -> Evaluation:
    run = _Run(header, launches)
    try:
        run.calibrate()
        run.screen()
        if run.mode == "optimize":
            run.refine()
        run.confirm_and_repair()
        run.context()
        return Evaluation("done", None, True, run.finish(), run.events, run.stats)
    except _Need as need:
        return Evaluation(need.planned.stage, need.planned, False, None, run.events, run.stats)
    except _Stop as stop:
        return Evaluation("done", None, True, stop.result, run.events, run.stats)


def _pct(log_ratio: float) -> float:
    """A log-ratio cost as a percentage of FPS lost."""
    return 100.0 * (1.0 - math.exp(-log_ratio))


class _Run:
    def __init__(self, header: dict, launches: list[LaunchRecord]):
        self.params = {**DEFAULTS, **header.get("params", {})}
        self.mode = self.params["mode"]
        if self.mode not in LOOKS:
            raise StrategyError(f"Unknown mode {self.mode!r}")
        self.delta = -math.log(1.0 - float(self.params["tolerance"]))
        self.modules = header["modules"]                       # [{name, ladder, gpu}] in priority order
        self.ladder = {m["name"]: list(m["ladder"]) for m in self.modules}
        self.priority = {m["name"]: i for i, m in enumerate(self.modules)}
        self.gpu = {m["name"] for m in self.modules if m.get("gpu")}
        self.floor = {name: ladder[0] for name, ladder in self.ladder.items()}
        self.ceiling = {name: ladder[-1] for name, ladder in self.ladder.items()}
        self.launches = launches
        # Failed launches stay in the log for the record but are never data; the runner repeats them.
        self.by_key: dict[str, LaunchRecord] = {record.key: record for record in launches if record.ok}
        self.used: set[int] = set()                            # ids of the launches the decisions rest on
        self.t0 = min((r.started for r in launches if r.ok and r.started > 0), default=0.0)
        self.events: list[dict] = []
        self.stats: dict = {"launches": len(launches), "launches_ok": len(self.by_key),
                            "seconds": math.fsum(r.duration for r in launches)}
        self.k_probe, self.k_main = 1, 2
        self.base = dict(self.floor)                           # F*: fastest known level of every module
        self.shortlist: dict[str, str] = {}                    # module -> level that survived screening
        self.cost: dict[str, tuple[float, float]] = {}         # module -> (estimated cost, se) of its kept step
        self.kept: dict[str, str] = {}
        self.dropped: dict[str, str] = {}                      # module -> why its upgrade was not kept
        self.verdict = "NONE"
        self.loss: tuple[float, float, float] | None = None    # (estimate, lower, upper) of the candidate's loss
        self.veto = False
        self.interaction = False                              # upgrades cost more together than apart
        self.current: LaunchRecord | None = None

    # ------------------------------------------------------------------ plumbing

    def rng(self, *scope) -> random.Random:
        return random.Random(f"{self.params['seed']}/" + "/".join(map(str, scope)))

    def get(self, key: str, stage: str, config: dict[str, str] | None, note: str, passes: int | None = None) -> LaunchRecord:
        wanted = passes or self.k_main
        record = self.by_key.get(key)
        if record is not None and record.config == config and len(record.pass_metrics) >= wanted:
            self.used.add(record.id)
            return record
        raise _Need(Planned(key, stage, config, wanted, note))

    def event(self, kind: str, ident: str, **data) -> None:
        self.events.append({"id": f"{kind}/{ident}", "type": kind, **data})

    def warn(self, ident: str, message: str) -> None:
        self.event("warning", ident, message=message)

    def hours(self, record: LaunchRecord) -> float:
        return (record.started - self.t0) / 3600.0

    def y(self, record: LaunchRecord, metric: str = PRIMARY, k: int | None = None) -> float:
        value = record.y(metric, k or self.k_main)
        if value is None:
            raise StrategyError(f"Launch {record.key} has fewer than {k or self.k_main} measured passes")
        return value

    def with_steps(self, steps: dict[str, str]) -> dict[str, str]:
        return {**self.base, **steps}

    def spent_seconds(self) -> float:
        """Game time spent up to the latest launch consumed so far, so budget checks replay identically."""
        limit = max(self.used, default=0)
        return math.fsum(r.duration for r in self.launches if r.id <= limit)

    def over_budget(self) -> bool:
        budget = self.params["budget_hours"]
        return budget is not None and self.spent_seconds() > float(budget) * 3600.0

    # ------------------------------------------------------------------ reference model

    def references(self, limit: int | None = None) -> list[LaunchRecord]:
        """Successful launches of the floor configuration, in time order.

        ``limit`` keeps only launches up to that id. A screening round is judged with the
        references that existed when it closed, so replaying the log later, with more references
        in it, reaches the same verdicts.
        """
        found = [r for r in self.by_key.values() if r.config == self.floor and r.stage in ("calibrate", "screen")
                 and (limit is None or r.id <= limit)]
        return sorted(found, key=lambda r: r.started)

    def reference_model(self, metric: str = PRIMARY, k: int | None = None, limit: int | None = None):
        """Pooled floor level with a linear time trend, and the launch-to-launch variance around it.

        ``k`` is how many passes of each launch count: a probe measured with one pass is compared
        with the first pass of every reference, so pass position never differs between the two.
        """
        k = k or self.k_main
        refs = [r for r in self.references(limit) if r.y(metric, k) is not None]
        times = [self.hours(r) for r in refs]
        values = [r.y(metric, k) for r in refs]
        count = len(values)
        centre, t_bar = mathx.mean(values), mathx.mean(times)
        s_tt = math.fsum((t - t_bar) ** 2 for t in times)
        slope = 0.0
        if count >= 6 and s_tt > 1e-9:
            slope = math.fsum((t - t_bar) * (v - centre) for t, v in zip(times, values)) / s_tt
            residuals = [v - centre - slope * (t - t_bar) for t, v in zip(times, values)]
            df = count - 2
        else:
            residuals = [v - centre for v in values]
            df = count - 1
        variance = math.fsum(r * r for r in residuals) / df if df > 0 else 0.0

        def level(t: float) -> float:
            return centre + slope * (t - t_bar)

        def leverage(t: float) -> float:
            return 1.0 / count + ((t - t_bar) ** 2 / s_tt if slope != 0.0 else 0.0)

        return level, leverage, variance, df, slope, count

    # ------------------------------------------------------------------ stage 0

    def calibrate(self) -> None:
        params = self.params
        k_cal = int(params["cal_passes"])
        ceiling = self.get("cal/ceiling/1", "calibrate", self.ceiling, "ceiling (everything at top level)", k_cal)
        floors = [self.get(f"cal/floor/{i}", "calibrate", self.floor, f"floor {i}/{params['cal_floor']}", k_cal)
                  for i in range(1, int(params["cal_floor"]) + 1)]
        logs = [r.pass_logs() for r in floors]
        within_df = sum(len(v) - 1 for v in logs)
        within = math.fsum(mathx.variance(v) * (len(v) - 1) for v in logs) / within_df if within_df > 0 else 0.0
        full_means = [mathx.mean(v) for v in logs]
        used = min(len(v) for v in logs)
        between = max(0.0, mathx.variance(full_means) - within / used)
        self.k_probe = max(1, min(int(params["probe_passes"]), k_cal))
        self.k_main = max(self.k_probe, min(int(params["main_passes"]), k_cal))
        if between > within:
            # Launches differ more than passes inside a launch do: extra passes buy nothing.
            self.k_probe = self.k_main = 1
        _level, _leverage, _variance, df, _slope, _count = self.reference_model()
        # Noise of a launch statistic, from its two components. The pass-level part is estimated
        # from every pass of every calibration launch, so this is steadier than the variance of
        # five launch means alone.
        looks, _alpha, cap = LOOKS[self.mode]

        def certifiable_with(passes: int) -> float:
            return 0.003 + 3.0 * math.sqrt(2.0 / looks[-1]) * math.sqrt(between + within / passes)

        # Spend an extra pass per launch if that is what it takes to certify the tolerance.
        while certifiable_with(self.k_main) > self.delta and self.k_main < k_cal and between <= within:
            self.k_main += 1
        s = math.sqrt(between + within / self.k_main)
        certifiable = certifiable_with(self.k_main)
        ceiling_cost = mathx.mean(full_means) - mathx.mean(ceiling.pass_logs())
        first = [v[0] - mathx.mean(v[1:]) for v in logs if len(v) > 1]
        self.stats.update(
            probe_passes=self.k_probe, main_passes=self.k_main, pass_sd_pct=100 * math.sqrt(within),
            launch_sd_pct=100 * math.sqrt(between),
            launch_mean_sd_pct=100 * s, noise_df=df, certifiable_pct=100 * (1 - math.exp(-certifiable)),
            floor_fps=math.exp(mathx.mean(full_means)), ceiling_fps=math.exp(mathx.mean(ceiling.pass_logs())),
            ceiling_cost_pct=_pct(ceiling_cost))
        self.event("calibration", "noise", probe_passes=self.k_probe, main_passes=self.k_main,
                   pass_sd_pct=self.stats["pass_sd_pct"],
                   launch_sd_pct=self.stats["launch_sd_pct"], launch_mean_sd_pct=self.stats["launch_mean_sd_pct"],
                   floor_fps=self.stats["floor_fps"], ceiling_fps=self.stats["ceiling_fps"],
                   certifiable_pct=self.stats["certifiable_pct"])
        if first and abs(mathx.mean(first)) > max(0.003, 2.0 * math.sqrt(2.0 * within / len(first))):
            self.warn("warmup", f"The first measured pass differs from later ones by {_pct(-mathx.mean(first)):+.2f}% "
                                "on average; the warm-up pass may not be settling the game")
        low = [r.y(SECONDARY, self.k_main) for r in floors]
        self.veto = all(v is not None for v in low) and math.sqrt(mathx.variance(low)) <= VETO_NOISE
        self.ceiling_cost = ceiling_cost
        if certifiable > self.delta and self.mode == "screen":
            self.warn("resolution-screen", f"At this noise a screening run can certify a loss of about "
                                           f"{self.stats['certifiable_pct']:.1f}%, not {100 * params['tolerance']:.1f}%; "
                                           "expect BORDERLINE, or use the full search")
        elif certifiable > self.delta and not params["proceed_anyway"]:
            raise _Stop(self.result_dict(
                "NOT_CERTIFIABLE",
                f"Launch-to-launch noise is {100 * s:.2f}%. With {looks[-1]} confirmation pairs that certifies a loss of "
                f"about {self.stats['certifiable_pct']:.1f}%, not {100 * params['tolerance']:.1f}%. Close other programs and "
                f"calibrate again, raise --tolerance to at least {self.stats['certifiable_pct'] / 100:.3f}, or pass "
                "--proceed to search anyway and accept a BORDERLINE verdict."))

    # ------------------------------------------------------------------ stage 1

    def _probe_stat(self, records: list[LaunchRecord], model) -> tuple[float, float, float, int]:
        """Cost of a step from its probe launches against the reference model: (cost, se, t, df)."""
        level, leverage, variance, df, _slope, _count = model
        costs = [level(self.hours(r)) - self.y(r, k=self.k_probe) for r in records]
        cost = sorted(costs)[1] if len(costs) == 3 else mathx.mean(costs)
        t_mid = mathx.mean([self.hours(r) for r in records])
        se = math.sqrt(variance * (1.0 / len(records) + leverage(t_mid)))
        return cost, se, (cost / se if se > 0 else math.inf), df

    def screen(self) -> None:
        step_down = self.mode == "optimize"
        index = {name: len(ladder) - 1 for name, ladder in self.ladder.items()}
        status = {name: "pending" for name in self.ladder}
        probes: dict[tuple[str, str], list[LaunchRecord]] = {}
        costly: dict[str, list[str]] = {name: [] for name in self.ladder}
        ref_count = 0

        def reference(tag: str) -> LaunchRecord:
            nonlocal ref_count
            ref_count += 1
            return self.get(f"screen/{tag}/ref/{ref_count}", "screen", self.floor, "floor reference", self.k_main)

        def decide(name: str, level: str, final: bool, limit: int, tag: str = "") -> str:
            cost, se, t, df = self._probe_stat(probes[(name, level)], self.reference_model(k=self.k_probe, limit=limit))
            critical = mathx.t_ppf(0.99, df) if df > 0 else math.inf
            count = len(probes[(name, level)])
            if t > critical:
                verdict = "costly" if (count >= 2 or t >= MARGINAL_T or final) else "retest"
            elif t < -critical:
                verdict = "faster" if count >= 2 or final else "retest"
            else:
                verdict = "free"
            if verdict != "retest":
                ident = f"{tag}/{name}={level}" if tag else f"{name}={level}"
                self.event("screen", ident, module=name, level=level, verdict=verdict,
                           cost_pct=_pct(cost), se_pct=100 * se, t=t, launches=count)
            self.step_stats[(name, level)] = (cost, se)
            return verdict

        self.step_stats: dict[tuple[str, str], tuple[float, float]] = {}
        max_rounds = max(len(v) for v in self.ladder.values()) * 2 + 2
        for round_number in range(1, max_rounds + 1):
            pending = [name for name in self.ladder if status[name] == "pending"]
            if not pending:
                break
            order = sorted(pending, key=self.priority.get)
            self.rng("screen", round_number).shuffle(order)
            for position, name in enumerate(order):
                if position % int(self.params["ref_every"]) == 0:
                    reference(str(round_number))
                level = self.ladder[name][index[name]]
                rep = len(probes.get((name, level), [])) + 1
                record = self.get(f"screen/{round_number}/probe/{name}={level}/{rep}", "screen",
                                  {**self.floor, name: level}, f"{name}={level} alone on the floor", self.k_probe)
                probes.setdefault((name, level), []).append(record)
            closing = reference(str(round_number))
            last_round = round_number == max_rounds
            for name in order:
                level = self.ladder[name][index[name]]
                verdict = decide(name, level, last_round, closing.id)
                if verdict == "retest":
                    continue
                if verdict == "free":
                    self.shortlist[name] = level
                    status[name] = "done"
                elif verdict == "faster":
                    self.base[name] = level              # this level beats the lowest: it is the new base
                    status[name] = "done"
                else:
                    costly[name].append(level)
                    if step_down and index[name] - 1 > 0:
                        index[name] -= 1
                    else:
                        status[name] = "done"
                        self.dropped[name] = f"{level} costs FPS on its own"
        if step_down:
            # A module that stepped down did so on the word of the costly level just above where it
            # settled. Make sure that word rests on two launches before giving the level up.
            boundary = []
            for name in sorted(self.ladder, key=self.priority.get):
                settled = self.shortlist.get(name, self.base[name])
                above = [lv for lv in costly[name] if self.ladder[name].index(lv) == self.ladder[name].index(settled) + 1]
                if above and len(probes[(name, above[0])]) < 2:
                    boundary.append((name, above[0]))
            if boundary:
                reference("b")
                for name, level in boundary:
                    record = self.get(f"screen/b/probe/{name}={level}/2", "screen", {**self.floor, name: level},
                                      f"{name}={level} again (boundary re-test)", self.k_probe)
                    probes[(name, level)].append(record)
                closing = reference("b")
                for name, level in boundary:
                    self.events = [e for e in self.events if e["id"] != f"screen/{name}={level}"]
                    if decide(name, level, True, closing.id, tag="boundary") == "free":
                        self.shortlist[name] = level
                        self.dropped.pop(name, None)
        for name, level in self.shortlist.items():
            self.cost[name] = self.step_stats[(name, level)]
        self.kept = dict(self.shortlist)
        costly_seen = any(costly.values())
        if not costly_seen and abs(self.ceiling_cost) < self.delta:
            self.warn("flat", "No module costs FPS and the ceiling is as fast as the floor. Either this machine has "
                              "headroom for everything, or settings are not being applied or FPS is capped.")
        _level, _leverage, _variance, _df, slope, count = self.reference_model()
        span = self.hours(self.references()[-1]) - self.hours(self.references()[0])
        if abs(slope * span) > 0.02:
            self.warn("drift", f"Floor FPS drifted by {_pct(-slope * span):+.1f}% over the run (temperature or "
                               "background load); decisions are trend-corrected but treat them with care")

    # ------------------------------------------------------------------ stage 2

    def _design_round(self, tag: str, steps: dict[str, str]) -> tuple[dict[str, tuple[float, float, float]], int, bool]:
        """Measure all ``steps`` together; returns module -> (cost, se, t), the error df, and a lack-of-fit flag."""
        names = sorted(steps, key=self.priority.get)
        runs = design.runs_for(len(names))
        matrix = design.paley(runs)
        columns = list(range(runs - 1))
        rng = self.rng("refine", tag)
        rng.shuffle(columns)
        rows = [[matrix[r][columns[j]] for j in range(len(names))] for r in range(runs)]
        rows += [[False] * len(names), [False] * len(names)]
        rng.shuffle(rows)
        records = []
        for number, row in enumerate(rows, 1):
            on = {name: steps[name] for name, flag in zip(names, row) if flag}
            records.append(self.get(f"refine/{tag}/run/{number}", "refine", self.with_steps(on),
                                    f"combination {number}/{len(rows)} ({len(on)} of {len(names)} upgrades on)"))
        results = {}
        lack_of_fit = False
        df_total = 0
        for metric in (PRIMARY, SECONDARY):
            values = [r.y(metric, self.k_main) for r in records]
            if any(v is None for v in values):
                continue
            times = [self.hours(r) for r in records]
            t_bar = mathx.mean(times)
            # A time term absorbs slow drift; leave it out if the launches carry no usable timestamps.
            trend = max(times) - min(times) > 1e-6
            fit = mathx.least_squares(
                [[1.0, *(1.0 if flag else 0.0 for flag in row), *([t - t_bar] if trend else [])]
                 for row, t in zip(rows, times)], values)
            _l, _lev, pool_variance, pool_df, _s, _c = self.reference_model(metric)
            sigma2, df = (fit.rss + pool_df * pool_variance) / (fit.df + pool_df), fit.df + pool_df
            if metric == PRIMARY and fit.df > 0 and pool_variance > 0 and \
                    mathx.f_sf((fit.rss / fit.df) / pool_variance, fit.df, pool_df) < 0.01:
                sigma2, df, lack_of_fit = fit.rss / fit.df, fit.df, True
            for position, name in enumerate(names, 1):
                se = math.sqrt(fit.variance(position, sigma2))
                cost = -fit.coefficients[position]
                results.setdefault(name, {})[metric] = (cost, se, cost / se if se > 0 else 0.0)
            if metric == PRIMARY:
                df_total = df
        return results, df_total, lack_of_fit

    def _apply_design(self, tag: str, steps: dict[str, str]) -> list[str]:
        """Run a design round and sort its steps into kept, dropped and faster. Returns the dropped modules."""
        results, df, lack_of_fit = self._design_round(tag, steps)
        names = sorted(steps, key=self.priority.get)
        p_values = [mathx.t_sf(results[name][PRIMARY][2], df) for name in names]
        # With lack of fit, costs depend on which other upgrades are on, so no single upgrade can be
        # blamed from this fit. Keep them all and let the combined tests in confirm and repair decide.
        rejected = [False] * len(names) if lack_of_fit else mathx.benjamini_hochberg(p_values, 0.10)
        dropped = []
        detectable = (mathx.t_ppf(0.99, df) + 0.84)
        for name, reject in zip(names, rejected):
            cost, se, t = results[name][PRIMARY]
            low = results[name].get(SECONDARY)
            vetoed = bool(self.veto and low and low[0] > VETO_REFINE and mathx.t_sf(low[2], df) < 0.05 / len(names))
            if reject or vetoed:
                verdict = "costly" if reject else "hurts 1% low"
                self.kept.pop(name, None)
                self.dropped[name] = f"{steps[name]} {'costs FPS' if reject else 'lowers the 1% low'} in combination"
                dropped.append(name)
            elif mathx.t_cdf(t, df) <= 0.01 and not lack_of_fit:
                verdict = "faster"
                self.kept.pop(name, None)
                self.base[name] = steps[name]
            else:
                verdict = "free"
                self.kept[name] = steps[name]
                self.cost[name] = (cost, se)
                self.dropped.pop(name, None)
            self.event("refine", f"{tag}/{name}={steps[name]}", module=name, level=steps[name], verdict=verdict,
                       cost_pct=_pct(cost), se_pct=100 * se, t=t, detectable_pct=100 * detectable * se,
                       low_cost_pct=_pct(low[0]) if low else None)
        if lack_of_fit:
            self.interaction = True
            self.warn(f"lack-of-fit/{tag}", "Upgrades cost more together than their separate costs add up to "
                                            "(for example the GPU becoming the bottleneck); the combination is "
                                            "tested directly instead")
        self.stats["detectable_pct"] = 100 * detectable * max((self.cost[n][1] for n in self.kept), default=0.0)
        return dropped

    def refine(self) -> None:
        if not self.shortlist:
            return
        self.kept = {}
        dropped = self._apply_design("1", dict(self.shortlist))
        retry = {}
        for name in dropped:
            position = self.ladder[name].index(self.shortlist[name])
            if position - 1 > self.ladder[name].index(self.base[name]):
                retry[name] = self.ladder[name][position - 1]
        if retry and not self.over_budget():
            self._apply_design("2", retry)

    # ------------------------------------------------------------------ stages 3 and 4

    def _paired(self, tag: str, candidate: dict[str, str], looks, alpha: float, cap: int, note: str):
        """Sequential paired test of ``candidate`` against the base. Returns (verdict, loss, lower, upper, pairs)."""
        base_config, cand_config = dict(self.base), self.with_steps(candidate)
        _l, _lev, pool_variance, pool_df, _s, _c = self.reference_model()
        differences, low_differences = [], []
        outcome = None
        for pairs in looks:
            while len(differences) < pairs:
                number = len(differences) + 1
                order = ["base", "cand"]
                self.rng("pair", tag, number).shuffle(order)
                got = {}
                for arm in order:
                    got[arm] = self.get(f"{tag}/pair/{number}/{arm}", "confirm",
                                        base_config if arm == "base" else cand_config,
                                        f"{note}: pair {number}, {'base' if arm == 'base' else 'candidate'}")
                differences.append(self.y(got["base"]) - self.y(got["cand"]))
                a, b = got["base"].y(SECONDARY, self.k_main), got["cand"].y(SECONDARY, self.k_main)
                if a is not None and b is not None:
                    low_differences.append(a - b)
            loss = mathx.mean(differences)
            own = mathx.variance(differences)
            variance, df = (own, pairs - 1) if own >= 2.0 * pool_variance else (2.0 * pool_variance, max(pool_df, 1))
            se = math.sqrt(variance / pairs)
            critical = mathx.t_ppf(1.0 - alpha, df)
            lower, upper = loss - critical * se, loss + critical * se
            outcome = (loss, lower, upper, pairs)
            if upper <= self.delta:
                verdict = "PASS"
            elif lower > self.delta or (pairs >= 6 and loss > self.delta):
                verdict = "FAIL"
            elif pairs >= cap and (loss > 0.6 * self.delta or pairs == looks[-1] or self.over_budget()):
                verdict = "BORDERLINE" if loss <= 0.6 * self.delta else "FAIL"
            else:
                continue
            if verdict != "FAIL" and self.veto and len(low_differences) == pairs and pairs >= 3:
                low_loss = mathx.mean(low_differences)
                low_se = math.sqrt(mathx.variance(low_differences) / pairs)
                if low_loss - mathx.t_ppf(0.95, pairs - 1) * low_se > VETO_CONFIRM:
                    verdict = "FAIL"
                    self.warn(f"veto/{tag}", f"The candidate lowers the 1% low by about {_pct(low_loss):.1f}%")
            return verdict, loss, lower, upper, pairs
        loss, lower, upper, pairs = outcome
        return ("BORDERLINE" if loss <= 0.6 * self.delta else "FAIL"), loss, lower, upper, pairs

    def confirm_and_repair(self) -> None:
        looks, alpha, cap = LOOKS[self.mode]
        rounds = 3 if self.mode == "optimize" else 2
        for attempt in range(1, rounds + 1):
            if not self.kept:
                self.verdict = "NOTHING_FREE" if self.base == self.floor else "FASTEST"
                self.loss = (0.0, 0.0, 0.0)
                return
            verdict, loss, lower, upper, pairs = self._paired(f"confirm/{attempt}", self.kept, looks, alpha, cap,
                                                              "confirm")
            self.event("confirm", str(attempt), verdict=verdict, loss_pct=_pct(loss), lower_pct=_pct(lower),
                       upper_pct=_pct(upper), pairs=pairs, upgrades=len(self.kept))
            self.verdict, self.loss = verdict, (loss, lower, upper)
            if verdict != "FAIL":
                return
            if attempt == rounds:
                break
            self._repair(attempt, loss, (upper - lower) / 2.0)
        unconfirmed = dict(self.kept)
        self.event("fallback", "base", message="No combination of upgrades could be confirmed; recommending the base",
                   unconfirmed=unconfirmed)
        for name, level in unconfirmed.items():
            self.dropped[name] = f"{level} was in a combination that failed confirmation"
        self.kept = {}
        self.verdict = "UNCONFIRMED"

    def _repair(self, attempt: int, loss: float, half_width: float) -> None:
        names = sorted(self.kept, key=self.priority.get)
        estimates = {n: self.cost.get(n, (0.0, 0.0)) for n in names}
        predicted = math.fsum(max(0.0, c) for c, _se in estimates.values())
        spread = math.sqrt(math.fsum(se * se for _c, se in estimates.values()))
        additive = not self.interaction and abs(loss - predicted) <= 2.0 * math.sqrt(half_width ** 2 + spread ** 2)
        if additive and predicted > 0:
            costs = [estimates[n][0] for n in names]
            mean_se2 = mathx.mean([estimates[n][1] ** 2 for n in names])
            tau2 = max(0.0, mathx.variance(costs) - mean_se2)
            shrink = min(1.0, max(0.3, tau2 / (tau2 + mean_se2))) if tau2 + mean_se2 > 0 else 1.0
            need, removed = loss - 0.3 * self.delta, 0.0
            for name in sorted(names, key=lambda n: -estimates[n][0]):
                if removed >= need or estimates[name][0] <= 0:
                    break
                removed += shrink * estimates[name][0]
                self.dropped[name] = f"{self.kept.pop(name)} removed to bring the combination back within tolerance"
            gone = sorted(set(names) - set(self.kept))
            if gone:
                self.event("repair", str(attempt), mode="additive", removed=gone)
                return
            names = sorted(self.kept, key=self.priority.get)       # nothing to blame: search instead
        # The combination costs more than its parts: find the longest priority-ordered prefix that passes.
        self.warn(f"interaction/{attempt}", f"The combination loses {_pct(loss):.1f}% although its upgrades add up to "
                                            f"{_pct(predicted):.1f}% separately; searching for the culprit")
        ordered = sorted(names, key=lambda n: (n in self.gpu, self.priority[n]))
        looks, alpha = REPAIR_LOOKS
        low, high = 0, len(ordered)
        while high - low > 1:
            middle = (low + high) // 2
            subset = {n: self.kept[n] for n in ordered[:middle]}
            verdict, *_rest = self._paired(f"repair/{attempt}/prefix/{middle}", subset, looks, alpha, looks[-1],
                                           f"repair: first {middle} upgrades")
            if verdict in ("PASS", "BORDERLINE"):
                low = middle
            else:
                high = middle
        tipping = ordered[low]
        rest = {n: self.kept[n] for n in ordered[:low] + ordered[low + 1:]}
        keep = {n: self.kept[n] for n in ordered[:low]}
        if len(rest) > len(keep):
            verdict, *_rest = self._paired(f"repair/{attempt}/skip/{tipping}", rest, looks, alpha, looks[-1],
                                           f"repair: all but {tipping}")
            if verdict in ("PASS", "BORDERLINE"):
                keep = rest
        for name in names:
            if name not in keep:
                self.dropped[name] = f"{self.kept[name]} makes the combination lose FPS"
        self.kept = keep
        self.event("repair", str(attempt), mode="interaction", tipping=tipping, kept=sorted(keep))

    # ------------------------------------------------------------------ stage 5 and result

    def context(self) -> None:
        self.current = self.get("context/current/1", "context", None, "your current configuration")

    def recommended(self) -> dict[str, str]:
        return self.with_steps(self.kept)

    def result_dict(self, verdict: str, message: str) -> dict:
        return {"verdict": verdict, "message": message, "recommended": self.recommended(), "base": dict(self.base),
                "kept": dict(self.kept), "dropped": dict(self.dropped), "floor": dict(self.floor),
                "ceiling": dict(self.ceiling), "loss_pct": None, "stats": dict(self.stats)}

    def finish(self) -> dict:
        loss, lower, upper = self.loss or (0.0, 0.0, 0.0)
        tolerance = 100 * self.params["tolerance"]
        messages = {
            "PASS": f"The recommended configuration is within {tolerance:.1f}% of the fastest configuration found "
                    f"(measured loss {_pct(loss):+.2f}%, at most {_pct(upper):.2f}%).",
            "BORDERLINE": f"The recommended configuration measured {_pct(loss):+.2f}% slower than the fastest, but noise "
                          f"leaves room up to {_pct(upper):.2f}%, above the {tolerance:.1f}% tolerance.",
            "NOTHING_FREE": "No quality upgrade was free; the fastest configuration is recommended.",
            "FASTEST": "The recommended configuration is the fastest one found: its upgrades over the lowest "
                       "levels measured faster, not slower.",
            "UNCONFIRMED": "No combination of upgrades could be confirmed within tolerance; the fastest "
                           "configuration is recommended.",
        }
        result = self.result_dict(self.verdict, messages.get(self.verdict, self.verdict))
        result["loss_pct"] = {"estimate": _pct(loss), "lower": _pct(lower), "upper": _pct(upper)}
        base_records = [r for r in self.by_key.values() if r.stage == "confirm" and r.config == self.base]
        cand_records = [r for r in self.by_key.values() if r.stage == "confirm" and r.config == self.recommended()
                        and r.config != self.base]
        source = cand_records or base_records or self.references()
        recommended_y = mathx.mean([self.y(r) for r in source])
        result["recommended_fps"] = math.exp(recommended_y)
        result["base_fps"] = math.exp(mathx.mean([self.y(r) for r in (base_records or self.references())]))
        if self.current is not None and self.current.y(PRIMARY, self.k_main) is not None:
            current_y = self.current.y(PRIMARY, self.k_main)
            result["current_fps"] = math.exp(current_y)
            result["gain_over_current_pct"] = 100.0 * (math.exp(recommended_y - current_y) - 1.0)
            _l, _lev, variance, _df, _s, _c = self.reference_model()
            if current_y - recommended_y > 3.0 * math.sqrt(2.0 * variance):
                self.warn("slower-than-current", "The recommended configuration measured slower than your current one")
        detectable = self.stats.get("detectable_pct")
        if detectable is not None and (self.verdict == "BORDERLINE" or detectable > 0.5):
            self.warn("resolution", f"Costs below about {detectable:.2f}% per upgrade could "
                                    "not be told apart from noise")
        unused = [r.key for r in self.by_key.values() if r.id not in self.used]
        self.stats["unused_launches"] = len(unused)
        if unused:
            self.warn("unused", f"{len(unused)} launch(es) in the log were not needed for any decision "
                                f"(first: {unused[0]})")
        result["stats"] = dict(self.stats)
        return result
