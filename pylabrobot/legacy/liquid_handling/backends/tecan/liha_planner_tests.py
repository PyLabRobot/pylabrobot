"""Replay complete EVOware runs through the LiHa planners and compare every LiHa command.

Each step of a logged run is planned with liha.py from the configuration in force, feeding in only
what EVOware itself read from the instrument during the step (liquid heights after MDT/MET, plunger
positions RPP0). Our plunger bookkeeping is checked against every RPP0 EVOware read. Outcomes:

  same            identical to EVOware after normalize_log
  plate model     identical except MDT/MET Zadd, STZ or SSZ by at most 1 in a plate (EVOware's
                  well-shape model is not reproduced; 0.1 mm / 0.1 mm/s)
  drop air gap    a chute drop identical except the speed of the final air gap (rule unknown)
  expected        a listed step that differs for a stated reason
  refused / not planned / instrument error   steps outside what the planners do
"""

import collections
import dataclasses
import json
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Tuple, cast

from pylabrobot.legacy.liquid_handling.backends.tecan import evoware_config, liha
from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_liquid_classes import (
  LiquidClassLibrary,
)
from pylabrobot.legacy.liquid_handling.backends.tecan.liha_tests import DITI_WASTE
from pylabrobot.legacy.liquid_handling.backends.tecan.liha import (
  LihaGeometry,
  LihaSite,
  normalize_log,
  plan_strings,
)

HERE = Path(__file__).parent / "test_data"
REPORTS = ("RPX", "RPY", "RPZ", "RPP")
PLATE_MAX_AREA = 100.0  # mm2; wells of 96-well plates are ~33 mm2, troughs thousands

# The run starts after an earlier session dropped its DiTis, which leaves the 10 uL DropDITI air gap
# (30 steps) in every adapter. The first Dispense's RPP0 (573 = 30 + 45 + 468 + 30) confirms it.
INITIAL_PLUNGER = 30

END_OF_RUN = "last steps of the run: EVOware raises Z (PAZ2100) or re-reads RTS as the program ends"
TROUGH_300 = (
  "300 ul from the 300 ml trough: EVOware MDT Zadd/STZ 3, area rule gives 1 (156 ul gives 1 in"
  " both; 779 ul gave 1 in 2025); rule unknown, 0.2 mm"
)

SMOOTH_MOVE = (
  "SSM1 instead of SSM0 after the DiTi move, otherwise identical: a setting of some EVOware sessions"
  " (2024-09-24/25, 2026-06-16) for every DiTi step type; SSM0 in 654 of 756 logged DiTi steps"
)

UNUSED_TIP_TRAVEL = (
  "single tip 1-4 aspirating alone: identical move and liquid values, but EVOware first re-sends"
  " SSM1/SSM0 and sets the travel height (SHZ before MDT) of the unused tips too (1461 over the"
  " plate, 635 beyond its last row); we keep unused tips at the Z range; MDT Zadd +-1 (plate model)"
)

MIX_TRACKING = (
  "Mix at the liquid level, surface at 1020: EVOware's dispense tracking speed SSZ185, ours 181"
  " (at 1021 both 181); EVOware's well-shape model is not reproduced (2 %)"
)

ASPIRATE_MIX_ZADD = (
  "aspirate with the class's Aspirate/Mix (3 x 100 uL): identical except MDT Zadd, EVOware 55, ours"
  " 48 as a plain aspirate (rule unknown from one class and volume; 0.7 mm), and STZ +-1 (plate model)"
)

EXPECTED: Dict[str, Dict[int, str]] = {
  "EVO_20260409_115221.json": {
    25: TROUGH_300,
    33: ASPIRATE_MIX_ZADD,
    37: ASPIRATE_MIX_ZADD,
    41: ASPIRATE_MIX_ZADD,
    44: END_OF_RUN,
    45: END_OF_RUN,
  },
  "EVO_20260409_111830.json": {
    25: TROUGH_300,
    75: END_OF_RUN,
  },
  # every step: single tip 1, or tips 1-3 and 5-8 (tip 4 left out)
  "EVO_20260616_175039.json": {i: SMOOTH_MOVE for i in range(48)},
  "EVO_20261117_114851.json": {},
  # checker pattern: per loop Get DiTis, Mix (refused or error), tips 1-4 aspirate one by one,
  # one Dispense of tips 1-4 over rows 2, 4, 6, 8 (row stride 2), Drop DiTis
  "EVO_20260205_141912.json": {
    **{i: UNUSED_TIP_TRAVEL for i in range(121) if i % 10 in (3, 4, 5)},
    **{i: MIX_TRACKING for i in (1, 51, 71)},
    # tip 1 aspirating alone right after a Mix there (after-mix path): as UNUSED_TIP_TRAVEL
    **{i: UNUSED_TIP_TRAVEL for i in (2, 12, 22, 32, 52, 72)},
  },
}


def run_setup(run) -> Tuple[LihaGeometry, LiquidClassLibrary]:
  config = evoware_config.parse_carrier_cfg("\n".join(run["config_records"]))
  inf = (HERE / "evoware" / "evoware.inf").read_text(encoding="latin-1")
  evoware_config.parse_evoware_inf(inf, config)
  geo = LihaGeometry(config, run["z_range"])
  assert geo.machine.tip_offset == run["tip_offset"]
  classes = tuple(
    evoware_config.liquid_class_from_xml(ET.fromstring(text))
    for text in run["liquid_classes"].values()
  )
  return geo, LiquidClassLibrary(classes, run["log"])


def reply_after(commands, code: str, after: str) -> List[int]:
  """Reply data of the first ``code`` after the first command starting with ``after``."""
  seen = False
  for c, _, data in commands:
    if c.startswith(after):
      seen = True
    elif seen and c == code:
      return [int(v) for v in data.split(",")]
  raise AssertionError(f"no {code} after {after}")


def first_reply(commands, code: str) -> List[int]:
  return next([int(v) for v in d.split(",")] for c, _, d in commands if c == code)


def mask_tips(mask: int) -> List[int]:
  return [t for t in range(1, 9) if mask & (1 << (t - 1))]


def _values(command: str) -> List[Optional[int]]:
  return [None if v == "" else int(v) for v in command[3:].split(",")]


def within_one(a: str, b: str, skip: int = 0) -> bool:
  """Same command, per-tip values differing by at most 1 (after ``skip`` leading parameters)."""
  if a[:3] != b[:3]:
    return False
  va, vb = _values(a), _values(b)
  if len(va) != len(vb) or va[:skip] != vb[:skip]:
    return False
  return all(
    x == y or (x is not None and y is not None and abs(x - y) <= 1) for x, y in zip(va, vb)
  )


def classify(ours: List[str], logged: List[str], plate: bool, drop: bool) -> str:
  if ours == logged:
    return "same"
  if len(ours) != len(logged):
    return "different"
  diffs = [(i, a, b) for i, (a, b) in enumerate(zip(ours, logged)) if a != b]
  if plate and all(
    (a[:3] in ("MDT", "MET") and within_one(a, b, skip=4))
    or (a[:3] in ("STZ", "SSZ") and within_one(a, b))
    for _, a, b in diffs
  ):
    return "plate model"
  if drop and len(diffs) == 1 and diffs[0][1][:3] == "SEP" and diffs[0][0] == len(ours) - 2:
    return "drop air gap"
  return "different"


class Replay:
  def __init__(self, run):
    self.run = run
    self.geo, self.lib = run_setup(run)
    self.n = self.geo.machine.tip_count
    self.plunger: List[Optional[int]] = [INITIAL_PLUNGER] * self.n
    self.diti: Optional[str] = None
    # (site, column, row, tips, Z) of a Mix in the previous step: an Aspirate there follows on
    self.mixed: Optional[Tuple[LihaSite, int, int, List[int], int]] = None
    self.results: List[Tuple[int, str, str, object]] = []  # (index, step, outcome, detail)

  def site(self, note) -> LihaSite:
    carrier_id = self.run["layout"][str(note["grid"])]
    config = cast(evoware_config.EvowareConfig, self.geo.config)
    carrier = config.carriers_by_id[carrier_id].name
    return LihaSite(note["grid"], note["site"] - 1, carrier, note["labware"])

  def step(self, index: int, step) -> None:
    mixed, self.mixed = self.mixed, None
    try:
      self._step(index, step, mixed)
    except NotImplementedError as exc:
      self.results.append((index, step["step"], "refused", str(exc)))
      self._unknown_after(step)

  def _unknown_after(self, step) -> None:
    """State after a step EVOware did but we did not plan."""
    for note in step["tips"]:
      if note["action"] == "fetch DiTis":
        self.diti = note["labware"]
      elif note["action"] in ("aspirate", "dispense", "mix"):
        self.plunger[note["tip"] - 1] = None

  def _step(self, index: int, step, mixed) -> None:
    name = step["step"]
    cmds = step["commands"]
    errors = [(c, s) for c, s, _ in cmds if s not in (0, -1)]
    if errors:  # the instrument reported an error; EVOware's recovery is not planned here
      self.results.append((index, name, "instrument error", errors))
      self._unknown_after(step)
      return
    logged = normalize_log([c for c, _, _ in cmds if not c.startswith(REPORTS)])
    notes = step["tips"]
    plate = drop = False
    if name.startswith(("Drop DiTis", "DiTi already mounted")):
      ast = next(c for c, _, _ in cmds if c.startswith("AST"))
      tips = mask_tips(int(ast[3:].split(",")[0]))
      plan = plan_strings(liha.plan_drop_ditis(self.geo, tips, DITI_WASTE))
      for t in tips:
        self.plunger[t - 1] = round(liha.DROP_AIR_GAP_UL * self.geo.machine.steps_per_ul)
      self.diti = None
      drop = True
    elif name.startswith("Set DiTis Back"):
      first = notes[0]
      tips = [t["tip"] for t in notes]
      slow = any(c.startswith("SFX4999") for c, _, _ in cmds)
      plan = plan_strings(
        liha.plan_set_ditis_back(
          self.geo, self.site(first), first["column"], first["row"], tips, slow
        )
      )
      self.diti = None  # the plungers are not touched
    elif name.startswith(("Get DiTis", "Pick Up DiTis")):
      first = notes[0]
      tips = [t["tip"] for t in notes]
      slow = any(c.startswith("SFX4999") for c, _, _ in cmds)
      site = self.site(first)
      plan = plan_strings(
        liha.plan_get_ditis(self.geo, site, first["column"], first["row"], tips, slow)
      )
      self.diti = first["labware"]
    elif name.startswith("Aspirate"):
      first, lcn = notes[0], step["liquid_class"]
      tips = [t["tip"] for t in notes]
      lc = self.lib.liha(lcn["name"], lcn["volume"])
      before = list(self.plunger)
      if any(before[t - 1] is None for t in tips):
        self.results.append((index, name, "not planned", "plunger unknown after an unplanned step"))
        return
      site = self.site(first)
      assert self.diti is not None, "aspirate without DiTis"
      after_mix = mixed is not None and mixed[:4] == (site, first["column"], first["row"], tips)
      asp = liha.plan_aspirate(
        self.geo,
        lc,
        site,
        first["column"],
        first["row"],
        tips,
        lcn["volume"],
        self.diti,
        [p if p is not None else 0 for p in before],
        after_mix_z=mixed[4] if after_mix and mixed is not None else None,
      )
      detected = reply_after(cmds, "RPZ0", "MDT")
      plan = plan_strings(asp.search) + plan_strings(asp.finish(detected))
      for t in tips:
        b = before[t - 1]
        assert b is not None
        self.plunger[t - 1] = liha.aspirated_steps(lc, self.geo, lcn["volume"], b, after_mix)
      plate = self.geo._parts(site)[2].area <= PLATE_MAX_AREA
    elif name.startswith("Dispense"):
      first, lcn = notes[0], step["liquid_class"]
      tips = [t["tip"] for t in notes]
      lc = self.lib.liha(lcn["name"], lcn["volume"])
      read = first_reply(cmds, "RPP0")
      tracked = [self.plunger[t - 1] for t in tips]
      if all(p is not None for p in tracked):
        self.results.append((index, name, "plunger", (tracked, [read[t - 1] for t in tips])))
      site = self.site(first)
      assert self.diti is not None, "dispense without DiTis"
      stride = notes[1]["row"] - notes[0]["row"] if len(notes) > 1 else 1
      disp = liha.plan_dispense(
        self.geo, lc, site, first["column"], first["row"], tips, self.diti, read, stride
      )
      plan = plan_strings(disp.first)
      if disp.finish_args is not None:
        plan += plan_strings(disp.finish(reply_after(cmds, "RPZ0", "MET")))
      steps = liha.dispense_steps(lc, self.geo, read, tips)
      for t in tips:
        self.plunger[t - 1] = read[t - 1] - steps[t - 1]
      plate = self.geo._parts(site)[2].area <= PLATE_MAX_AREA
    elif name.startswith("Mix"):
      first, lcn = notes[0], step["liquid_class"]
      tips = [t["tip"] for t in notes]
      lc = self.lib.liha(lcn["name"], lcn["volume"])
      before = list(self.plunger)
      if any(before[t - 1] is None for t in tips):
        self.results.append((index, name, "not planned", "plunger unknown after an unplanned step"))
        self._unknown_after(step)
        return
      site = self.site(first)
      assert self.diti is not None, "mix without DiTis"
      cycles = int(re.search(r"\((\d+)x\)", step["notes"][0]).group(1))  # type: ignore[union-attr]
      mix = liha.plan_mix(
        self.geo,
        lc,
        site,
        first["column"],
        first["row"],
        tips,
        lcn["volume"],
        cycles,
        self.diti,
        [p if p is not None else 0 for p in before],
      )
      plan = plan_strings(mix.search) + plan_strings(mix.finish(reply_after(cmds, "RPZ0", "MET")))
      for t in tips:
        b = before[t - 1]
        assert b is not None
        self.plunger[t - 1] = liha.mixed_steps(lc, self.geo, b)
      maz = next(c for c, _, _ in reversed(cmds) if c.startswith("MAZ"))
      self.mixed = (site, first["column"], first["row"], tips, _values(maz)[tips[0] - 1] or 0)
      plate = self.geo._parts(site)[2].area <= PLATE_MAX_AREA
    else:
      self.results.append((index, name, "not planned", name))
      self._unknown_after(step)
      return
    ours = normalize_log(plan)
    self.results.append((index, name, classify(ours, logged, plate, drop), (ours, logged)))

  def replay(self):
    for i, step in enumerate(self.run["steps"]):
      self.step(i, step)
    return self.results


def load(name: str):
  return json.loads((HERE / "liha_logs" / "runs" / name).read_text())


def first_difference(ours: List[str], logged: List[str]) -> str:
  for i, (a, b) in enumerate(zip(ours, logged)):
    if a != b:
      return f"#{i}: ours {a!r} vs EVOware {b!r}"
  return f"length {len(ours)} vs {len(logged)}"


class ReplayTests(unittest.TestCase):
  def replay(self, name: str) -> Dict[str, int]:
    run = load(name)
    results = Replay(run).replay()
    self.results = results
    expected = EXPECTED[name]
    unexplained = {}
    for i, step, outcome, detail in results:
      if outcome == "different" and i not in expected:
        unexplained[(i, step)] = first_difference(*detail)  # type: ignore[misc]
    stale = sorted(
      i for i in expected if not any(r[0] == i and r[2] == "different" for r in results)
    )
    plunger = [(i, d) for i, _, outcome, d in results if outcome == "plunger" and d[0] != d[1]]
    self.assertEqual(unexplained, {})
    self.assertEqual(stale, [], "listed steps that no longer differ")
    self.assertEqual(plunger, [], "plunger bookkeeping vs EVOware's RPP0")
    counts: Dict[str, int] = {}
    for _, _, outcome, _ in results:
      counts[outcome] = counts.get(outcome, 0) + 1
    return counts

  def test_free_dispense_run(self):
    """dilution_series 2026-04-09 11:52: 1000 ul DiTis, 150/300 ul 'Water free dispense' from the
    300 ml trough into a TecanExtractionPlate, 'Water wet contact' dispenses, drops into the chute."""
    counts = self.replay("EVO_20260409_115221.json")
    self.assertGreaterEqual(counts.get("same", 0), 34)
    # every Dispense's RPP0 matched our bookkeeping, including after the aspirates that mix first
    # ('>> Water wet contact <<\t15', Aspirate/Mix enabled: steps 33/37/41, listed)
    self.assertEqual(counts.get("plunger"), 16)
    self.assertFalse(any(o == "refused" for _, _, o, _ in self.results))

  def test_wet_contact_run(self):
    """dilution_series 2026-04-09 11:18: as above plus Mix steps ('>> Water Mix Gentle <<\t11',
    3 x 150 uL at z_max, each followed by an Aspirate in the same wells) and instrument errors."""
    counts = self.replay("EVO_20260409_111830.json")
    self.assertGreaterEqual(counts.get("same", 0), 49)
    self.assertEqual(counts.get("plunger"), 19)
    mixes = [outcome for _, step, outcome, _ in self.results if step.startswith("Mix")]
    self.assertEqual(mixes, ["same"] * 9)

  def test_set_ditis_back_runs(self):
    """transfer_hanging_tips2: DiTis fetched and set back in loops ("Pick Up DiTis" = Get DiTis,
    "Set DiTis Back" = the fetch position at Z 1075, AST). 2026-11-17: 72 + 72 steps with the slow X
    move, all identical."""
    self.replay("EVO_20261117_114851.json")
    steps = [(step.split()[0], outcome) for _, step, outcome, _ in self.results]
    self.assertEqual(steps.count(("Set", "same")), 72)
    self.assertEqual(steps.count(("Pick", "same")), 72)
    # 2026-06-16: tips 1-3 and 5-8 (mask 247) and single tips; only its session's SSM1 differs
    self.replay("EVO_20260616_175039.json")
    self.assertFalse(any(o == "refused" for _, _, o, _ in self.results))

  def test_checker_pattern_row_stride_dispense(self):
    """Checker pattern run 2026-02-05: every Dispense puts tips 1-4 over rows 2, 4, 6, 8 (PAA
    spacing 181 on a 9.05 mm plate); all 12 identical, as are the 12 Get DiTis."""
    self.replay("EVO_20260205_141912.json")
    outcomes = collections.Counter((step, o) for _, step, o, _ in self.results)
    self.assertEqual(outcomes[("Dispense", "same")], 12)
    self.assertEqual(outcomes[("Get DiTis", "same")], 12)
    # Mix at the liquid level with tracking ("Water free dispense", 30 uL, DeepWell): 3 identical,
    # 3 differing only in the dispense SSZ (listed); the others stopped with instrument errors
    self.assertEqual(outcomes[("Mix", "same")], 3)
    self.assertEqual(outcomes[("Mix", "different")], 3)

  def test_multi_pipetting_worklist(self):
    """EVO_20251105_141257 (worklist, "Water free dispense" Multi, 4 error-free runs): tips 1, 3, 5,
    7 aspirate 100 uL and dispense it in 2 portions of 50. Liquid commands as logged; positions and
    Z heights come from that day's worktable (not in the fixtures) and are not compared."""
    run = load("EVO_20260409_115221.json")
    geo, _ = run_setup(run)
    lib = evoware_config.load_liquid_classes(HERE / "evoware")
    lc = lib.liha("Water free dispense", 100)
    src = LihaSite(3, 2, "MP 3Pos", "96 Well TecanExtractionPlate")
    dst = LihaSite(15, 2, "MP 3Pos", "96 Well TecanExtractionPlate")
    diti, tips = "DiTi 1000ul LiHa", list(range(1, 9))
    positional = ("PAA", "SHZ", "STL", "SML")

    def liquid(commands, odd_tips=True):
      # tips 1, 3, 5, 7 took 100 uL (the even tips 200 uL); compare those tips' values
      out = []
      for c in commands:
        if c[:3] in positional:
          continue
        vals = c[3:].split(",")
        if len(vals) >= 8 and c[:3] not in ("SDM",):
          per_tip = vals[-8:]
          c = c[:3] + ",".join(vals[:-8] + [v if i % 2 == 0 else "" for i, v in enumerate(per_tip)])
        out.append(c)
      return out

    asp = liha.plan_aspirate(geo, lc, src, 1, 1, tips, 100, diti, [30] * 8, multi=True)
    detected = [1109, 1110, 1109, 1112, 1110, 1112, 1110, 1115]
    ours = plan_strings(asp.search) + plan_strings(asp.finish(detected))
    logged = [
      "SSM1", "SSM0", "RTS", "PVL0,0,0,0,0,0,0,0", "SEP420,420,420,420,420,420,420,420",
      "PPR30,30,30,30,30,30,30,30", "SDM7,1", "SSL600,600,600,600,600,600,600,600",
      "SDL40,40,40,40,40,40,40,40", "SBL20,20,20,20,20,20,20,20",
      "MDT255,,,,49,80,49,80,49,80,49,80", "SSZ31,31,31,31,31,31,31,31",
      "SEP600,600,600,600,600,600,600,600", "STZ-48,-78,-48,-79,-48,-79,-48,-79",
      "MTR480,780,480,780,480,780,480,780", "SSZ200,200,200,200,200,200,200,200",
      "MAZ1179,1180,1179,1182,1180,1182,1180,1185", "PVL0,0,0,0,0,0,0,0",
      "SEP3600,3600,3600,3600,3600,3600,3600,3600", "SPP2400,2400,2400,2400,2400,2400,2400,2400",
      "PPR-90,-90,-90,-90,-90,-90,-90,-90", "RTS",
    ]  # fmt: skip
    a, b = liquid(ours), liquid(logged)
    self.assertEqual(len(a), len(b))
    for x, y in zip(a, b):
      self.assertTrue(
        x == y or (x[:3] in ("MDT", "STZ") and within_one(x, y, skip=4 if x[:3] == "MDT" else 0)),
        (x, y),
      )
    # RPP0 before the first dispense (logged 450): 30 air + 30 top-up to the STAG + 300 + 90 excess
    self.assertEqual(liha.aspirated_steps(lc, geo, 100, 30, multi=True), 450)
    for plunger in (450, 300):  # two portions of 50 uL; the 30 uL excess stays (RPP0 150)
      disp = liha.plan_dispense(geo, lc, dst, 12, 1, tips, diti, [plunger] * 8, multi_volume=50)
      self.assertEqual(
        liquid(plan_strings(disp.first)),
        liquid([
          "SSM1", "SSM0", "RTS", "SEP3600,3600,3600,3600,3600,3600,3600,3600",
          "SPP2400,2400,2400,2400,2400,2400,2400,2400", "STZ0,0,0,0,0,0,0,0",
          "MTR-150,-300,-150,-300,-150,-300,-150,-300", "RTS",
        ]),
      )  # fmt: skip
    with self.assertRaisesRegex(ValueError, "less than 50"):
      liha.plan_dispense(geo, lc, dst, 12, 1, tips, diti, [150] * 8, multi_volume=50)
    wet = lib.liha("Water wet contact", 100)
    with self.assertRaisesRegex(NotImplementedError, "air gaps|wet-contact"):
      liha.plan_dispense(geo, wet, dst, 12, 1, tips, diti, [450] * 8, multi_volume=50)

  def test_planners_for_the_2026_11_24_deck(self):
    """The test deck: plain 1000 ul DiTis at grid 46 site 1 (MCA carrier),
    300 ml trough at grid 15 site 3, chute at grid 1."""
    config = evoware_config.load(HERE / "evoware")
    geo = LihaGeometry(config, 2100)
    lib = evoware_config.load_liquid_classes(HERE / "evoware")
    rack = LihaSite(46, 0, "MCA96 Carrier 4 pos", "DiTi 1000ul LiHa")
    trough = LihaSite(15, 2, "MP 3Pos", "Trough 300ml MCA96")
    tips = list(range(1, 9))
    z8 = ",".join(["2100"] * 8)
    self.assertEqual(
      plan_strings(liha.plan_get_ditis(geo, rack, 1, 1, tips)),
      [
        "SSM1",
        "SFX4999,550",
        "SHZ" + z8,
        "SSM1",
        "PAA11347,-348,90," + z8,
        "SSM0",
        "SFX10000,1600",
        "AGT255,783,210,0",
        "RTS",
      ],
    )
    lc = lib.liha("Water free dispense", 150)
    asp = liha.plan_aspirate(geo, lc, trough, 1, 1, tips, 150, "DiTi 1000ul LiHa", [30] * 8)
    search = plan_strings(asp.search)
    self.assertIn("PAA3563,2022,96," + ",".join(["1411"] * 8), search)
    self.assertIn("PPR" + ",".join(["45"] * 8), search)  # (20 - 10) + 5 uL
    self.assertIn("STL" + ",".join(["1260"] * 8), search)
    self.assertIn("MDT255,,,," + ",".join(["1"] * 8), search)
    finish = plan_strings(asp.finish([1034] * 8))
    self.assertIn("MTR" + ",".join(["468"] * 8), finish)
    self.assertIn("MAZ" + ",".join(["1104"] * 8), finish)
    drop = plan_strings(liha.plan_drop_ditis(geo, tips, DITI_WASTE))
    self.assertIn("PAA126,2810,90," + ",".join(["1075"] * 8), drop)
    self.assertIn("AST255,0", drop)

  def test_refusals(self):
    config = evoware_config.load(HERE / "evoware")
    geo = LihaGeometry(config, 2100)
    rack = LihaSite(46, 0, "MCA96 Carrier 4 pos", "DiTi 1000ul LiHa")
    # tips may be left out for DiTi steps (logged), not for liquid steps (never logged)
    self.assertIn("AGT5,783,210,0", plan_strings(liha.plan_get_ditis(geo, rack, 1, 1, [1, 3])))
    with self.assertRaisesRegex(NotImplementedError, "consecutive"):
      liha.plan_aspirate(
        geo,
        evoware_config.load_liquid_classes(HERE / "evoware").liha("Water free dispense", 150),
        LihaSite(15, 2, "MP 3Pos", "Trough 300ml MCA96"),
        1,
        1,
        [1, 3],
        150,
        "DiTi 1000ul LiHa",
        [30] * 8,
      )
    with self.assertRaises(ValueError):
      liha.plan_get_ditis(geo, rack, 1, 1, [0])
    lc = evoware_config.load_liquid_classes(HERE / "evoware").liha("Water free dispense", 150)
    with self.assertRaisesRegex(ValueError, "nothing to dispense"):
      liha.dispense_steps(lc, geo, [60] * 8, [1])
    trough = LihaSite(15, 2, "MP 3Pos", "Trough 300ml MCA96")
    diti = "DiTi 1000ul LiHa"
    # unverified position codes parse, but the planners refuse them before planning anything
    odd = dataclasses.replace(
      lc, dispense_retract_position="unverified dispense retract position 0"
    )
    with self.assertRaisesRegex(NotImplementedError, "dispense retract position"):
      liha.plan_dispense(geo, odd, trough, 1, 1, [1], diti, [500] * 8)
    with self.assertRaisesRegex(NotImplementedError, "dispense retract position"):
      liha.plan_mix(
        geo,
        dataclasses.replace(odd, aspirate_position="z_max"),
        trough,
        1,
        1,
        [1],
        100,
        3,
        diti,
        [30] * 8,
      )
    # a z_max class cannot aspirate
    with self.assertRaisesRegex(NotImplementedError, "aspirate position 'z_max'"):
      liha.plan_aspirate(
        geo,
        dataclasses.replace(lc, aspirate_position="z_max"),
        trough,
        1,
        1,
        [1],
        100,
        diti,
        [30] * 8,
      )


if __name__ == "__main__":
  unittest.main()
