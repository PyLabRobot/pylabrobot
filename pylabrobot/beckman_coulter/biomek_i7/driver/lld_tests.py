"""The Span-8's liquid-level sensing on the simulator: an aspirate, a dispense and a probe that
search for the liquid first, as Biomek's logs show it (2026-11-25, a sense in a 96-well plate
before an aspirate with conductive tips), with STAR's arguments (`lld_mode`, `immersion_depths`,
`search_speed`, `probe_liquid_heights`)."""

from typing import Dict, List, NamedTuple, Optional

from pylabrobot.beckman_coulter.biomek_i7.driver import protocol as p
from pylabrobot.beckman_coulter.biomek_i7.driver.liquid_tests import LiquidTest
from pylabrobot.beckman_coulter.biomek_i7.driver.simulator import simulate_liquid
from pylabrobot.beckman_coulter.biomek_i7.resource_model.labware import biomek_tip
from pylabrobot.beckman_coulter.biomek_i7 import units
from pylabrobot.beckman_coulter.biomek_i7.simulation_tests_support import generic_pods
from pylabrobot.beckman_coulter.biomek_i7.techniques import (
  BiomekTechnique,
  LiquidSearch,
  LLDMode,
  aspirate_arguments,
)
from pylabrobot.beckman_coulter.biomek_i7.units import field_to_rate
from pylabrobot.legacy.liquid_handling.errors import ChannelizedError
from pylabrobot.resources import set_volume_tracking
from pylabrobot.resources.errors import TooLittleLiquidError, TooLittleVolumeError

ROWS = "ABCDEFGH"


class Move(NamedTuple):
  """A move the Span-8 pod was asked for."""

  targets: Dict[str, int]
  speed: int
  armed: bool  # its sensors armed
  stops: Dict[str, int]  # where a sensor stopped each axis, in target counts
  sent: int  # the Span-8 board's requests before it


class LiquidLevelSensingTests(LiquidTest):
  async def sensing_deck(self, volumes: List[float], tip_class: str = "T190F_LLS"):  # type: ignore[no-untyped-def]
    driver, lh = await self.setup_deck()
    simulate_liquid(driver, driver.boards)
    pipettes = lh.pipettes
    tips = {n: biomek_tip(tip_class, f"tip {n}") for n in range(1, len(volumes) + 1)}
    pipettes._set_tips(tips)
    pipettes._tips.update(tips)
    plate = lh.deck.get_resource("Plate")
    wells = [plate.get_well(f"{ROWS[i]}1") for i in range(len(volumes))]
    for well, volume in zip(wells, volumes):
      well.tracker.set_volume(volume)
    return driver, lh, wells, tips

  def record_sensing(self, driver) -> List[Move]:  # type: ignore[no-untyped-def]
    """Each move the Span-8 pod is asked for."""
    pod = self.pod(driver, "right")
    usb = self.usb(driver, "span8")
    moves: List[Move] = []
    original = pod.move_axes

    async def move_axes(targets, speed=1000, **kwargs):  # type: ignore[no-untyped-def]
      stops: Dict[str, int] = {}
      moves.append(
        Move(dict(targets), speed, bool(kwargs.get("sensors")), stops, len(usb.requests))
      )
      result = await original(targets, speed, **kwargs)
      stops.update({a: at for a in targets if (at := result.stopped_at(a)) is not None})
      return result

    pod.move_axes = move_axes  # type: ignore[method-assign, assignment]
    return moves

  def sensitivities(self, driver, since: int) -> List[int]:  # type: ignore[no-untyped-def]
    """Where among the Span-8 board's requests the sensors' sensitivity was set, from `since`."""
    requests = self.usb(driver, "span8").requests
    return [
      i
      for i in range(since, len(requests))
      if p.COMMANDS[(requests[i][0], requests[i][4])] == "Set LLS/CD Sensitivity"
    ]

  def assert_under_own_stops(self, driver, search: Move, down: Move, depth: float) -> None:  # type: ignore[no-untyped-def]
    """Each probe of `search` goes `depth` mm under where its own sensor stopped it, within a
    count."""
    declared = self.pod(driver, "right").declared
    assert declared is not None
    self.assertEqual(set(down.targets), set(search.targets))
    self.assertEqual(set(search.stops), set(search.targets))
    for a, stop in search.stops.items():
      under = declared.to_value(a, stop) - declared.to_value(a, down.targets[a])
      count = declared.to_value(a, 1) - declared.to_value(a, 0)
      self.assertAlmostEqual(under, depth / 10, delta=count)

  async def test_an_aspirate_senses_then_goes_under_each_probes_own_surface(self) -> None:
    # As Biomek's logs show (2026-11-25): the sensors' sensitivity once, the probes to the search's
    # start at the Z speed, the search, then each probe under the surface it found, at the Z speed.
    volumes = [200.0 - 10 * n for n in range(8)]
    driver, lh, wells, tips = await self.sensing_deck(volumes)
    pod = self.pod(driver, "right")
    declared = pod.declared
    assert declared is not None
    usb = self.usb(driver, "span8")
    moves = self.record_sensing(driver)
    since = len(usb.requests)
    await lh.pipettes.aspirate(
      wells, [50] * 8, lld_mode=LLDMode.CAPACITIVE, immersion_depths=[2.0] * 8,
      z_speed=field_to_rate(pod, "Z1", 50), search_speed=field_to_rate(pod, "Z1", 200),
    )  # fmt: skip
    i = next(i for i, m in enumerate(moves) if m.armed)
    start, search, down = moves[i - 1 : i + 2]
    self.assertEqual(set(search.targets), {f"Z{n}" for n in range(1, 9)})
    self.assertEqual([start.speed, search.speed, down.speed], [50, 200, 50])
    self.assertFalse(down.armed)
    self.assert_under_own_stops(driver, search, down, 2.0)
    # The fuller the well, the higher its probe stopped.
    found = [declared.to_value(f"Z{n}", search.stops[f"Z{n}"]) for n in range(1, 9)]
    self.assertEqual(found, sorted(found, reverse=True))
    self.assertEqual(len(set(found)), 8)
    sensitivities = self.sensitivities(driver, since)
    self.assertEqual(len(sensitivities), 1)
    self.assertLess(sensitivities[0], search.sent)
    # The wells hold what was found less what was drawn; the tips what was drawn.
    for well, volume, n in zip(wells, volumes, range(1, 9)):
      self.assertAlmostEqual(well.tracker.get_used_volume(), volume - 50, delta=0.05)
      self.assertAlmostEqual(tips[n].tracker.get_used_volume(), 50)

  async def finished_lift(self, n: int, end: Optional[float] = None) -> Dict[str, int]:
    """Where a sensed aspirate that succeeds leaves `n` probes: its last move (the lift)."""
    driver, lh, wells, _ = await self.sensing_deck([120.0] * n)
    moves = self.record(driver, "right")
    await lh.pipettes.aspirate(
      wells, [20] * n, lld_mode=LLDMode.CAPACITIVE, minimum_traverse_height_end=end
    )
    return {f"Z{k}": moves[-1][0][f"Z{k}"] for k in range(1, n + 1)}

  async def test_no_liquid_found_raises_with_the_probes_where_a_finished_aspirate_leaves_them(
    self,
  ) -> None:
    # Biomek leaves the probes at the search's floor for its recovery; the driver raises, so it
    # lifts them first, as a finished operation does (to `minimum_traverse_height_end`).
    for end in (None, 250.0):
      with self.subTest(minimum_traverse_height_end=end):
        driver, lh, wells, tips = await self.sensing_deck([120.0, 0.0])
        moves = self.record(driver, "right")
        with self.assertRaises(ChannelizedError) as raised:
          await lh.pipettes.aspirate(
            wells, [20, 20], lld_mode=LLDMode.CAPACITIVE, minimum_traverse_height_end=end
          )
        # Channel 1 (probe 2) found nothing; the caller decides what follows.
        self.assertEqual(list(raised.exception.errors), [1])
        self.assertIsInstance(raised.exception.errors[1], TooLittleLiquidError)
        last, speed = moves[-1]
        self.assertEqual({a: last[a] for a in ("Z1", "Z2")}, await self.finished_lift(2, end))
        self.assertEqual(speed, 1000)
        # Nothing drawn, nothing booked.
        self.assertAlmostEqual(wells[0].tracker.get_used_volume(), 120.0)
        self.assertEqual([tips[n].tracker.get_used_volume() for n in (1, 2)], [0, 0])

  async def test_less_liquid_than_to_aspirate_raises_and_keeps_what_was_found(self) -> None:
    driver, lh, wells, tips = await self.sensing_deck([30.0])
    with self.assertRaises(ChannelizedError) as raised:
      await lh.pipettes.aspirate(wells, [50], lld_mode=LLDMode.CAPACITIVE)
    self.assertIsInstance(raised.exception.errors[0], TooLittleLiquidError)
    self.assertIn("less than the 50.00 uL to aspirate", str(raised.exception.errors[0]))
    self.assertAlmostEqual(wells[0].tracker.get_used_volume(), 30.0, delta=0.05)
    self.assertEqual(tips[1].tracker.get_used_volume(), 0)

  async def test_sensing_needs_conductive_tips_and_refuses_before_moving(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([100.0], tip_class="T190F")
    moves = self.record(driver, "right")
    with self.assertRaisesRegex(ValueError, "conductive tips"):
      await lh.pipettes.aspirate(wells, [20], lld_mode=LLDMode.CAPACITIVE)
    self.assertEqual(moves, [])

  async def test_the_arguments_that_go_with_sensing(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([100.0])
    pipettes = lh.pipettes
    moves = self.record(driver, "right")
    refused: List[Dict[str, object]] = [
      {"lld_mode": LLDMode.CAPACITIVE, "liquid_heights": [1.0]},  # the search finds the surface
      {"lld_mode": LLDMode.CAPACITIVE, "height_from": "bottom"},
      {"lld_mode": "PRESSURE"},  # the Span-8 senses by capacitance only
      {"immersion_depths": [2.0]},  # sensing's arguments without sensing
      {"lld_mode": LLDMode.CAPACITIVE, "liquid_search": LiquidSearch(start_from="liquid")},
    ]
    for kwargs in refused:
      with self.subTest(**kwargs), self.assertRaises(ValueError):
        await pipettes.aspirate(wells, [20], **kwargs)  # type: ignore[arg-type]
    self.assertEqual(moves, [])

  async def test_a_dispense_senses_too_and_refuses_to_overfill(self) -> None:
    driver, lh, wells, tips = await self.sensing_deck([100.0, 100.0])
    pipettes = lh.pipettes
    await pipettes.aspirate(wells, [40, 40], lld_mode=LLDMode.CAPACITIVE)
    await pipettes.dispense(wells, [40, 40], lld_mode=LLDMode.CAPACITIVE, immersion_depths=[1.0])
    for well in wells:
      self.assertAlmostEqual(well.tracker.get_used_volume(), 100.0, delta=0.1)
    await pipettes.aspirate(wells, [40, 40], lld_mode=LLDMode.CAPACITIVE)
    wells[0].tracker.set_volume(wells[0].max_volume - 10)
    with self.assertRaises(ChannelizedError) as raised:
      await pipettes.dispense(wells, [40, 40], lld_mode=LLDMode.CAPACITIVE)
    self.assertEqual(list(raised.exception.errors), [0])
    self.assertIsInstance(raised.exception.errors[0], TooLittleVolumeError)
    self.assertEqual([tips[n].tracker.get_used_volume() for n in (1, 2)], [40, 40])
    # Over an empty well the probe finds nothing to dispense under: refused, nothing set.
    wells[0].tracker.set_volume(0)
    with self.assertRaises(ChannelizedError) as raised:
      await pipettes.dispense(wells, [40, 40], lld_mode=LLDMode.CAPACITIVE)
    self.assertEqual(list(raised.exception.errors), [0])
    self.assertIsInstance(raised.exception.errors[0], TooLittleLiquidError)
    self.assertEqual(wells[0].tracker.get_used_volume(), 0)
    self.assertEqual([tips[n].tracker.get_used_volume() for n in (1, 2)], [40, 40])

  async def test_probing_reports_heights_and_volumes_and_books_nothing(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([150.0, 0.0, 80.0])
    pipettes = lh.pipettes
    heights = await pipettes.probe_liquid_heights(wells, n_replicates=2)
    self.assertAlmostEqual(heights[0], wells[0].compute_height_from_volume(150.0), delta=0.01)
    self.assertEqual(heights[1], 0.0)
    self.assertAlmostEqual(heights[2], wells[2].compute_height_from_volume(80.0), delta=0.01)
    volumes = await pipettes.probe_liquid_volumes(wells)
    self.assertEqual([round(v, 1) for v in volumes], [150.0, 0.0, 80.0])
    self.assertEqual([w.tracker.get_used_volume() for w in wells], [150.0, 0.0, 80.0])
    with self.assertRaises(ValueError):
      await pipettes.probe_liquid_heights(wells, lld_mode=LLDMode.OFF)

  async def test_without_tracking_the_simulator_senses_nothing(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([150.0])
    set_volume_tracking(False)
    self.assertEqual(await lh.pipettes.probe_liquid_heights(wells), [0.0])

  async def test_the_search_starts_at_the_top_and_goes_at_most_to_the_floor(self) -> None:
    # Biomek's default start is the well's top (0 mm from it); the floor, the technique's minimum
    # height above the bottom.
    for minimum_height in (0.0, 1.5):
      with self.subTest(minimum_height=minimum_height):
        driver, lh, wells, _ = await self.sensing_deck([100.0])
        pipettes = lh.pipettes
        declared = self.pod(driver, "right").declared
        assert declared is not None
        moves = self.record_sensing(driver)
        await pipettes.aspirate(
          wells, [20], lld_mode=LLDMode.CAPACITIVE, minimum_height=minimum_height
        )
        i = next(i for i, m in enumerate(moves) if m.armed)
        start, search = moves[i - 1 : i + 1]
        plan = pipettes.plan_liquid("aspirate", wells, [20], None, pipettes._settings(), 90)[0]
        c = plan.channels[0]
        bottom = c.bottom + c.tip_length  # cm: the tip's end on the well's bottom
        top = bottom + c.well.depth
        self.assertAlmostEqual(start.targets["Z1"], declared.to_counts("Z1", top), delta=1)
        floor = declared.to_counts("Z1", bottom + minimum_height / 10)
        self.assertAlmostEqual(search.targets["Z1"], floor, delta=1)
        self.assertGreaterEqual(search.targets["Z1"], declared.to_counts("Z1", bottom) - 1)

  def count_searches(self, moves: List[Move]) -> int:
    return sum(1 for m in moves if m.armed)

  async def test_repeated_searches_stop_early_when_every_probe_agrees(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([150.0, 120.0])
    moves = self.record_sensing(driver)
    search = LiquidSearch(repeats=3, accept_tolerance=0.5)
    await lh.pipettes.probe_liquid_heights(wells, liquid_search=search)
    self.assertEqual(self.count_searches(moves), 2)  # the second agrees with the first
    moves.clear()
    await lh.pipettes.probe_liquid_heights(wells, liquid_search=LiquidSearch(repeats=3))
    self.assertEqual(self.count_searches(moves), 3)  # without a tolerance, every search is made

  async def test_an_unsteady_level_is_refused_after_the_last_search(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([150.0])
    hook = driver.simulated_liquid
    assert hook is not None
    rounds = []

    def rising(arm, levels):  # type: ignore[no-untyped-def]
      # Each search finds the surface 40 counts higher (about 0.1 mm), as liquid that settles.
      rounds.append(1)
      hook(arm, {a: None if at is None else at + 40 * len(rounds) for a, at in levels.items()})

    driver.simulated_liquid = rising
    moves = self.record_sensing(driver)
    with self.assertRaisesRegex(RuntimeError, "not steady"):
      await lh.pipettes.aspirate(
        wells, [20], lld_mode=LLDMode.CAPACITIVE,
        liquid_search=LiquidSearch(repeats=2, fail_tolerance=0.01),
      )  # fmt: skip
    self.assertEqual(self.count_searches(moves), 2)
    self.assertEqual(moves[-1].targets["Z1"], (await self.finished_lift(1))["Z1"])
    self.assertAlmostEqual(wells[0].tracker.get_used_volume(), 150.0)  # nothing booked

  async def test_searching_from_where_the_probes_stand(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([150.0])
    moves = self.record_sensing(driver)
    await lh.pipettes.probe_liquid_heights(wells, liquid_search=LiquidSearch(move_to_start=False))
    search = next(i for i, m in enumerate(moves) if m.armed)
    self.assertEqual(moves[search - 1].speed, 1000)  # straight from the approach (full speed)
    moves.clear()
    await lh.pipettes.probe_liquid_heights(wells)
    search = next(i for i, m in enumerate(moves) if m.armed)
    self.assertEqual(moves[search - 1].speed, lh.pipettes._settings().z_speed_field)  # to the start

  async def test_a_dispense_lets_the_air_out_then_dispenses_under_each_probes_own_surface(
    self,
  ) -> None:
    # As Biomek's logs show (2026-11-30): the trailing air out at the approach, before the search;
    # the dispense and the blowout under the surface found, and out of the liquid at the Z speed.
    driver, lh, wells, _ = await self.sensing_deck([200.0 - 10 * n for n in range(8)])
    pipettes = lh.pipettes
    pod = self.pod(driver, "right")
    declared = pod.declared
    assert declared is not None
    usb = self.usb(driver, "span8")
    z_speed = field_to_rate(pod, "Z1", 50)
    await pipettes.aspirate(
      wells, [50] * 8, lld_mode=LLDMode.CAPACITIVE, z_speed=z_speed, blow_out_air_volumes=[10] * 8,
      transport_air_volumes=[1] * 8,
    )  # fmt: skip
    moves = self.record_sensing(driver)
    since = len(usb.requests)
    await pipettes.dispense(
      wells, [50] * 8, lld_mode=LLDMode.CAPACITIVE, z_speed=z_speed, immersion_depths=[1.5] * 8,
      blow_out_air_volumes=[10] * 8,
    )  # fmt: skip
    i = next(i for i, m in enumerate(moves) if m.armed)
    search, down = moves[i : i + 2]
    self.assertFalse(down.armed)
    self.assert_under_own_stops(driver, search, down, 1.5)
    # The trailing air out over the well, before the sensitivity is set and the search starts.
    travel = max(k for k, m in enumerate(moves[:i]) if "X" in m.targets)
    air = [m for m in moves[travel + 1 : i] if all(a.startswith("D") for a in m.targets)]
    self.assertEqual(len(air), 1)
    sensitivities = self.sensitivities(driver, since)
    self.assertEqual(len(sensitivities), 1)
    self.assertLess(air[0].sent, sensitivities[0])
    self.assertLess(sensitivities[0], search.sent)
    # The dispense and the blowout at that depth; then the probes out of the liquid at the Z speed,
    # the first move after them.
    out = next(
      k for k in range(i + 2, len(moves)) if not all(a.startswith("D") for a in moves[k].targets)
    )
    self.assertEqual(len(moves[i + 2 : out]), 2)
    self.assertEqual(moves[out].speed, 50)
    for a, stop in search.stops.items():
      self.assertGreater(moves[out].targets[a], stop)

  async def test_a_probe_that_found_nothing_retries_alone_then_is_refused(self) -> None:
    # As logged (2026-11-30, empty wells, one retry): the probe alone up to 10 mm above its
    # well's top at the search's speed, then the search down again.
    driver, lh, wells, _ = await self.sensing_deck([120.0, 0.0])
    pipettes = lh.pipettes
    pod = self.pod(driver, "right")
    declared = pod.declared
    assert declared is not None
    moves = self.record_sensing(driver)
    with self.assertRaises(ChannelizedError) as raised:
      await pipettes.aspirate(
        wells, [20, 20], lld_mode=LLDMode.CAPACITIVE, liquid_search=LiquidSearch(retries=1),
        search_speed=field_to_rate(pod, "Z2", 200),
      )  # fmt: skip
    self.assertEqual(list(raised.exception.errors), [1])
    first = next(i for i, m in enumerate(moves) if m.armed)
    up, again = moves[first + 1 : first + 3]
    self.assertEqual((set(up.targets), up.speed, up.armed), ({"Z2"}, 200, False))
    plan = pipettes.plan_liquid("aspirate", wells, [20, 20], None, pipettes._settings(), 90)[0]
    c = plan.channels[1]
    top = c.bottom + c.tip_length + c.well.depth
    self.assertAlmostEqual(up.targets["Z2"], declared.to_counts("Z2", top + 1.0), delta=1)
    self.assertEqual((set(again.targets), again.speed, again.armed), ({"Z2"}, 200, True))
    self.assertEqual(self.count_searches(moves), 2)

  async def test_a_retry_that_finds_the_liquid_goes_on(self) -> None:
    driver, lh, wells, _ = await self.sensing_deck([120.0, 120.0])
    hook = driver.simulated_liquid
    assert hook is not None
    calls = []

    def late(arm, levels):  # type: ignore[no-untyped-def]
      # Probe 2 senses nothing the first time (a bubble, a meniscus), then the liquid.
      calls.append(1)
      hook(arm, {a: None if a == "Z2" and len(calls) == 1 else at for a, at in levels.items()})

    driver.simulated_liquid = late
    moves = self.record_sensing(driver)
    await lh.pipettes.aspirate(
      wells, [20, 20], lld_mode=LLDMode.CAPACITIVE, liquid_search=LiquidSearch(retries=2)
    )
    self.assertEqual(self.count_searches(moves), 2)  # all, then probe 2 alone once
    for well in wells:
      self.assertAlmostEqual(well.tracker.get_used_volume(), 100.0, delta=0.1)

  def test_a_techniques_sensing_settings(self) -> None:
    # "S8 1000 Medium" as exported from the project database, its Sense count raised to 3 with
    # both tolerances on; one retry, then the prompt (`llserrorautorecover` 2: the caller's).
    technique = BiomekTechnique(
      name="S8 1000 Medium",
      aspirate={"height": -2.0, "heightfrom": 0, "speed": 5.0, "followliquid": True},
      general={
        "minimumheight": 1.5, "detectionspeed": 20.0, "llsinitial": True, "llsinitialheight": 0,
        "llsinitialheightfrom": 2, "llsrepeat": 3, "llsaccept": True, "llsacceptvalue": 0.5,
        "llsfail": True, "llsfailvalue": 2.0, "conductivity": "3500", "llserrorautoretry": 1,
        "llserrorautorecover": 2,
      },
    )  # fmt: skip
    _, span8 = generic_pods()
    args = aspirate_arguments(technique, arm=span8, lld=True)
    self.assertEqual(args["lld_mode"], LLDMode.CAPACITIVE)
    self.assertEqual(args["immersion_depth"], 2.0)
    self.assertNotIn("liquid_height", args)
    self.assertEqual(units.rate_to_field(span8, "Z1", args["search_speed"]), 200)
    self.assertEqual(
      args["liquid_search"],
      LiquidSearch(start_height=0.0, start_from="top", repeats=3, accept_tolerance=0.5,
                   fail_tolerance=2.0, retries=1),
    )  # fmt: skip
    self.assertNotIn("lld_mode", aspirate_arguments(technique, arm=span8))
    off = BiomekTechnique(technique.name, aspirate=technique.aspirate,
                          general={**technique.general, "llsrepeat": 0})  # fmt: skip
    with self.assertRaisesRegex(ValueError, "Sense 0"):
      aspirate_arguments(off, arm=span8, lld=True)
    from_liquid = BiomekTechnique(technique.name, aspirate=technique.aspirate,
                                  general={**technique.general, "llsinitialheightfrom": 0})  # fmt: skip
    with self.assertRaises(NotImplementedError):
      aspirate_arguments(from_liquid, arm=span8, lld=True)
