"""A Span-8 pod's eight independent channels: their syringe pumps, valves, liquid-level sensors and
tip sensor. Reached as `driver.right_x_arm.pipettes` (on whichever pod is a Span-8).

The channels' axes (Y1-Y8, Z1-Z8, D1-D8) are the pod's, moved through `Pod.move_axes`. The pumps'
valves and cutoff velocity are kept in the pod's state, because every pump move carries them;
this feature is what sets them. The host commands here are the Master Controller's Span-8 ones, as
its logs show them: `CV`, `VI`/`VO`/`VB`/`VE`, `SS`, `GT`, `VT`.

Picking tips up and discarding them are Biomek's compositions of plain moves, as its logs show
them, replayed against every logged one:

- pick up, per set of spots the probes reach in one X/Y/S move (one rack, one X, evenly spaced in
  Y): probe 1 over its spot with the span the spots need; the probes used, and every other probe
  without a tip over an emptied spot of the rack (tip tracking), down to an approach over the rack's top (`AdditionalSafeHeight` +
  `AvoidanceMargin`, Biomek's safe height there, in its world model: by pod 1's corner of the
  position); then pressed in groups (the first probe still waiting and later ones
  at least `MinLoadingInterval` from the last taken, up to `MaxLoadingProbes`: 1+5, 2+6, 3+7, 4+8).
  One move per group at `LoadSpeed` sends the group to the seat (the rack's top + `TipLoadZOffset`
  + the probe's `LoadingOffsets`) and the group before it up to the exit (the top + 1.0 cm); the
  last group then rises alone. `TiploadExitZOffset` and `TipLoadTime` are declared, but no logged
  move depends on either;
- discard: probe 1 at the trash's `XSpan`/2 + `Span8TipDisposalOffsetX`, the probes centred in Y
  ((`YSpan` - span)/2 + `Span8TipDisposalOffsetY`) at the narrowest span, the probes at
  `DiscardHeight` - 1.0 cm; then shucked in groups (the first probe still to go and
  later ones at least `MinUnloadingInterval` from the last taken, up to `MaxUnloadingProbes`): each
  probe of a group driven to the top of its travel + `DiscardOvershoot` at `DiscardSpeed`, where
  the pod's stripper pushes the tip off, and back;
- with `DetectTips` set, the tip sensor then checks the probes worked (`VT`).

Priming fills the pumps and probes with system fluid over the Span-8 wash station, as Biomek's
prime dialog does (the pumps homed, then strokes until the operator stops it), and as logged
(2026-10-09; the same position in four logs): the probes,
without tips, centred in Y at the narrowest span and lowered at speed 250 to the wash position's
height; the pumps homed (`HD`); then strokes, each a full draw with the valves to the system fluid
(`VI`) and a full push out through the probes (`VO`), at the pumps' `D1SpeedLimit` (80.17 % is the
logged 801); when stopped, the probes up and the system trailing air gap drawn at speed 10.
`start_prime` and `stop_prime` are those two halves, for an operator who watches for bubbles;
`prime` runs a set number of strokes.

The stripper works only at the top of travel, so a Span-8 cannot put tips back into a rack: they go
to waste. Carrying probes travel no higher than the top less `DiscardOffset`
(`Pod._traverse_ceilings`). Which probes carry which tips is its record of what they picked up.
"""

import asyncio
import collections
import dataclasses
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from pylabrobot.beckman_coulter.biomek_i7 import targeting, units
from pylabrobot.beckman_coulter.biomek_i7.driver import liquid, motion
from pylabrobot.beckman_coulter.biomek_i7.driver import protocol as p
from pylabrobot.beckman_coulter.biomek_i7.driver.errors import NotHomedError, TipCheckError
from pylabrobot.beckman_coulter.biomek_i7.driver.planning import traverse
from pylabrobot.beckman_coulter.biomek_i7.resource_model.heads import shaft_of, show_tip
from pylabrobot.beckman_coulter.biomek_i7.techniques import (
  Conditioning,
  HeightFrom,
  LiquidSearch,
  LLDMode,
  MixHeights,
  TipTouch,
)
from pylabrobot.beckman_coulter.biomek_i7.units import (
  cutoff_to_counts,
  offset_to_biomek,
  percent_to_field,
  rate_to_field,
)
from pylabrobot.lib.liquid_handling.mix import Mix
from pylabrobot.resources.container import Container
from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.legacy.liquid_handling.errors import ChannelizedError
from pylabrobot.resources.errors import HasTipError, TooLittleLiquidError, TooLittleVolumeError
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.tip import Tip
from pylabrobot.resources.tip_rack import TipSpot
from pylabrobot.resources.volume_tracker import VolumeTracker, does_volume_tracking

if TYPE_CHECKING:
  from pylabrobot.beckman_coulter.biomek_i7.deck import BiomekI7Deck
  from pylabrobot.beckman_coulter.biomek_i7.driver.configuration import (
    DeviceConfiguration,
    PodConfiguration,
  )
  from pylabrobot.beckman_coulter.biomek_i7.driver.features.pod import Pod

logger = logging.getLogger(__name__)

# The valves' Move All timeout, as the Master Controller's logs show it.
VALVE_MOVE_ALL_TIMEOUT_MS = 6000

# Cutoff velocity range (`CV`), counts/s; quantized to 4.
CUTOFF_VELOCITY_RANGE = (200, 10800)

PROBES = 8
DEFAULT_TRASH = "TR2"  # the right trash, where Biomek discards the Span-8's tips
EXIT_ABOVE_TOP = 1.0  # cm: the probes leave a pickup this far above the rack (logged)
DISCARD_BELOW = 1.0  # cm: the probes shuck from `DiscardHeight` less this (logged)
# How far apart, cm, two spots may be in X, or off the probes' even spacing in Y, for one move.
ALIGNMENT_TOLERANCE = 0.005
# uL: how far a pump read back from counts may sit below what it was sent to (a count is 0.042 uL).
PLUNGER_TOLERANCE = 0.05
AIR_GAP_SPEED = 200  # the speed field Biomek draws the system trailing air gap at
DEFAULT_WASH = "W2"  # the Span-8 wash station's position, where Biomek primes
# cm: probe 1's X from the wash position's centre in every logged prime (X -7761 counts, 143.375
# cm, where W2's centre is 143.855). Not traced to Biomek's code; kept so the probes enter the
# trough where Biomek's do.
PRIME_X_OFFSET = -0.48
PRIME_Z_SPEED = 250  # the speed field the probes are lowered into the wash station at
PRIME_AIR_GAP_SPEED = 10  # the speed field of the air gap drawn after priming
# s: the least a prime stroke takes. A stroke takes about 4.4 s on the instrument (logged); this
# keeps an instant simulator to one a second rather than hundreds.
MINIMUM_STROKE_SECONDS = 1.0
# The Span-8's `HD`: these pumps enabled together, then D1, then one Home of D1 homes all eight.
PUMP_ENABLE_ORDER = ("D2", "D4", "D3", "D6", "D5", "D8", "D7")


def press_groups(probes: Sequence[int], most: int, interval: int) -> List[Tuple[int, ...]]:
  """Biomek's grouping of probes for pressing onto tips or shucking them, as its logs show it: each
  group takes the first probe still waiting, then later ones at least
  `interval` probes from the last one taken, up to `most`."""
  waiting = sorted(probes)
  groups = []
  while waiting:
    group = [waiting.pop(0)]
    for probe in list(waiting):
      if len(group) < most and probe - group[-1] >= interval:
        group.append(probe)
        waiting.remove(probe)
    groups.append(tuple(group))
  return groups


@dataclass(frozen=True)
class PrimePlan:
  """Where a prime goes (probe 1, Biomek cm; the probes' ends at `z`), and its strokes: uL per
  pump and the pumps' speed field."""

  x: float
  y: float
  span: float
  z: float
  stroke: float
  speed: int
  # The wash station's position, for the deck check.
  where: Tuple[Resource, ...] = ()


class _Job(NamedTuple):
  """A probe and its tip spot, with where the probe must be (Biomek cm), the rack's top for this
  pod, the rack's top in Biomek's world model (pod 1's corner of the position) and the rack's
  spots with where each is (X, Y)."""

  probe: int
  spot: TipSpot
  x: float
  y: float
  top: float
  world_top: float
  rack_spots: Tuple[Tuple[TipSpot, float, float], ...]


@dataclass(frozen=True)
class PickUpPlan:
  """One X/Y/S move's pickup, in Biomek's frame (cm): probe 1's X/Y, the span from probe 1 to 8,
  which probe meets which spot, the heights (the probes' bottoms), the probes lowered to the
  approach (those picking up, and those without tips over the rack) and the press groups."""

  x: float
  y: float
  span: float
  pairs: Tuple[Tuple[int, TipSpot], ...]
  approach: float
  lowered: Tuple[int, ...]
  seats: Dict[int, float]
  exit: float
  groups: Tuple[Tuple[int, ...], ...]


@dataclass(frozen=True)
class DiscardPlan:
  """A discard, in Biomek's frame (cm): probe 1's X/Y, the span, the probes' Z before the shuck,
  the shuck groups and each probe's shuck target."""

  x: float
  y: float
  span: float
  z: float
  groups: Tuple[Tuple[int, ...], ...]
  shuck: Dict[int, float]
  # The trash's position, for the deck check.
  where: Tuple[Resource, ...] = ()


@dataclass(frozen=True)
class ProbePlan:
  """One X/Y/S move's aspirate or dispense, in Biomek's frame (cm): probe 1's X/Y, the span, the
  probes' channels, the template's moves (`driver/liquid.py`) and which probe works which
  container."""

  x: float
  y: float
  span: float
  channels: Tuple[liquid.Channel, ...]
  steps: Tuple[liquid.Step, ...]
  pairs: Tuple[Tuple[int, Container], ...]
  # With liquid-level sensing: `steps` end where the liquid's level is first needed, and this is
  # the search that finds it; the rest is planned from what it finds.
  seek: Optional[liquid.Seek] = None


def tip_problems(states: Sequence[Optional[str]], expected: Mapping[int, bool]) -> List[str]:
  """What the Master Controller's `VT` reports, in its words: per probe (1..8) whose tip is not as
  `expected` says, in probe order. A state of `loaded` is a tip, `unknown` cannot be told, and
  anything else is no tip."""
  problems = []
  for probe, should in sorted(expected.items()):
    state = states[probe - 1]
    if state == "unknown":
      problems.append(f"The system cannot determine whether or not probe {probe} has a tip on.")
    elif state == "loaded" and not should:
      problems.append(f"Probe {probe} should not have a tip on, but it does.")
    elif state != "loaded" and should:
      problems.append(f"Probe {probe} should have a tip on, but it does not.")
  return problems


class Pipettes:
  """The eight channels of a Span-8 pod."""

  LLDMode = LLDMode

  # Where neither the caller nor a technique gives a value (STAR P6): the tips' ends 1 mm above
  # the bottom, Biomek's Water liquid type's 90 uL/s and cutoff velocity, the Z speed and the
  # conductivity of its S8 techniques.
  default_liquid_height: float = 1.0  # mm
  default_flow_rate: float = 90.0  # uL/s
  default_z_speed: float = 109.3  # mm/s: its S8 techniques' 30 % of a Span-8 Z on this unit
  default_cutoff_velocity: float = 150.0  # uL/s
  default_lls_sensitivity: int = 3500
  # Liquid-level sensing (`lld_mode=LLDMode.CAPACITIVE`): how far under the surface found the tips
  # go (STAR's default, and its S8 techniques' 2 mm under the liquid), how fast they search
  # (Biomek's default sense speed, 20 % of a Span-8 Z on this unit) and where from (Biomek's
  # default: 0 mm from the container's top, once).
  default_immersion_depth: float = 2.0  # mm
  default_search_speed: float = 72.9  # mm/s
  default_liquid_search: LiquidSearch = LiquidSearch()

  def __init__(self, pod: "Pod"):
    self._pod = pod
    # The tips on the probes, by probe (1..8), as this session picked them up.
    self._tips: Dict[int, Tip] = {}
    # The trailing air each probe's tip holds, uL: an aspirate adds its own, the next dispense
    # pushes it all out at its approach (as STAR's channels hold their transport air).
    self._held_transport_air: Dict[int, float] = {}
    # The probes' channels in the resource tree, probe 1 first, as the STAR's
    # `pipettes.resources`: each one's shaft carries its tip. Set by the device that models them
    # (`BiomekI7Device`); empty when nothing models them.
    self.resources: List[Resource] = []
    self._priming: Optional["asyncio.Task[int]"] = None
    self._priming_in: Tuple[Resource, ...] = ()  # the prime's wash station, until it stops
    self._stop_priming = asyncio.Event()
    # Whether the pumps are homed: None until this session homes them (`home_pumps`) or asks
    # (`_require_pumps_homed`); a power-up leaves them not homed, and Home All does not home them.
    self._pumps_homed: Optional[bool] = None

  @property
  def default_minimum_traverse_height(self) -> traverse.TraverseDefault:
    """How the probes travel by default: "safe", Biomek's safe height over the way (the tallest
    thing under they, plus Biomek's margins); "max", as high as they go; or a height, mm of
    their lowest point above the deck. A call's `minimum_traverse_height_start` / `_end` overrides
    it. It starts as Biomek's setting for the pod (`AlwaysMaxZ`); the deck check refuses any travel
    too low, whatever the height."""
    return self._pod.traverse_defaults["channels"]

  @default_minimum_traverse_height.setter
  def default_minimum_traverse_height(self, value: traverse.TraverseDefault) -> None:
    self._pod.traverse_defaults["channels"] = traverse.traverse_default(value)

  def __str__(self) -> str:
    return f"{self._pod}'s channels"

  @property
  def arm(self) -> "Pod":
    """The pod these channels are on (STAR's `feature.arm`)."""
    return self._pod

  # -- pumps -------------------------------------------------------------------------

  def _set_cutoff_velocity(self, velocity: int) -> None:
    """The syringe pumps' cutoff velocity for the moves that follow, counts/s: the Master
    Controller's `CV`, quantized to 4 as it does. Sends nothing.

    Private: callers pass it per call (`aspirate` / `dispense`'s `cutoff_velocity`, uL/s). It is
    kept as the Master Controller keeps it, because Biomek's moves between two `CV`s (the air gap
    before an aspirate, a prime) carry the last one set.

    Raises:
      ValueError: outside 200..10800.
    """
    low, high = CUTOFF_VELOCITY_RANGE
    if not low <= velocity <= high:
      raise ValueError(f"cutoff velocity {velocity} is outside {low}..{high}")
    self._pod._cutoff_velocity = motion.quantize(velocity, 4.0)

  @property
  def valves(self) -> Dict[str, Optional[p.Valve]]:
    """Each syringe pump's valve, as this driver last set it; None until set."""
    return dict(self._pod._valves)

  async def set_valves(self, valves: Mapping[str, p.Valve]) -> None:
    """Turn syringe pumps' valves: the Master Controller's `VI`/`VO`/`VB`/`VE`. Each pump is sent Set Move Parameters at the position it is at, with
    its minimum start and cutoff velocities, maximum velocity and acceleration, and the new valve;
    then one Move All. Positions not known are read first, as before any move.

    Raises:
      ValueError: for an axis that is not a syringe pump, or an unknown valve.
    """
    pod = self._pod
    for name, valve in valves.items():
      if not pod.axis(name).is_pump:
        raise ValueError(f"{pod}: {name} is not a syringe pump")
      if valve not in p.VALVE_POSITIONS:
        raise ValueError(f"unknown valve {valve!r}; have {sorted(p.VALVE_POSITIONS)}")
    if not valves:
      return
    logger.info("%s V %s", pod.component, " ".join(f"{n}={v}" for n, v in valves.items()))
    try:
      await pod._read_unknown_positions(pumps=True)
      await self._unchecked_fw_set_valves(valves)
      await pod._unchecked_fw_move_all(VALVE_MOVE_ALL_TIMEOUT_MS)
    except BaseException:
      for name in valves:
        pod._valves[name] = None
      pod._forget_positions(valves)
      raise
    pod._valves.update(valves)

  async def _unchecked_fw_set_valves(self, valves: Mapping[str, p.Valve]) -> None:
    """Each pump's Set Move Parameters to turn its valve where it stands, sent together."""
    pod = self._pod
    requests = []
    for name, valve in valves.items():
      axis = pod.axis(name)
      limits, pump = axis.limits, axis.pump_limits
      requests.append(
        p.set_pump_move_parameters(
          axis.index,
          pod._cpositions[name][0] or 0,  # read before this is called
          pump.min_start_velocity,
          limits.max_velocity,
          pump.min_cutoff_velocity,
          limits.max_acceleration,
          valve,
        )
      )
    await pod.board.send_many(requests)

  # -- sensors -----------------------------------------------------------------------

  async def _set_lls_sensitivity(self, value: int) -> None:
    """The liquid-level sensors' sensitivity, 0-4095: the Master Controller's `SS` (Biomek sends
    3500 on this instrument). Moves nothing. Private: callers pass it per call (`aspirate` /
    `dispense`'s `lls_sensitivity`), which sets it before each move measured from the liquid.

    Raises:
      ValueError: outside 0..4095.
    """
    if not 0 <= value <= 4095:
      raise ValueError(f"{self._pod}: LLS sensitivity is 0..4095, not {value}")
    logger.info("%s SS %d", self._pod.component, value)
    await self._pod.board.send(p.set_lls_cd_sensitivity(False, value))

  async def sense_tip_presence(self) -> List[Optional[str]]:
    """Each probe's tip, `loaded`, `unloaded` or `unknown`, as the tip sensor reports it: the
    Master Controller's `GT` (STAR's `sense_tip_presence`, which answers 1 or 0 per channel; the
    Span-8's sensor can also answer that it cannot tell). Moves nothing."""
    return p.parse_tip_status((await self._pod.board.send(p.get_tip_status())).payload)

  async def verify_tips(self, expected: Mapping[int, bool]) -> None:
    """Check that channels do or do not carry a tip, from the tip sensor: the Master Controller's
    `VT`. `expected` maps a channel (0-indexed from the back, as `use_channels`) to whether it
    should have a tip. Moves nothing.

    Raises:
      ValueError: for a channel out of range.
      TipCheckError: naming every probe that does not match, or whose tip cannot be determined.
    """
    states = await self.sense_tip_presence()
    for channel in expected:
      if not 0 <= channel < len(states):
        raise ValueError(f"{self._pod}: no channel {channel}; have 0..{len(states) - 1}")
    problems = tip_problems(states, {channel + 1: want for channel, want in expected.items()})
    if problems:
      raise TipCheckError(f"{self._pod}: " + "\n".join(problems))

  # -- priming ------------------------------------------------------------------------------------

  async def home_pumps(self) -> None:
    """Home the syringe pumps, the Master Controller's Span-8 `HD`: the pumps enabled (D1 last)
    and one Home of D1, after which all eight read 0 (logged 2026-10-09). `start_prime` does this;
    Home All does not home the Span-8's pumps."""
    pod = self._pod
    logger.info("%s HD", pod.component)
    await pod._unchecked_fw_enable(PUMP_ENABLE_ORDER)
    await pod._unchecked_fw_enable(["D1"])
    await pod._unchecked_fw_home(["D1"])
    pod._set_home_positions(f"D{n}" for n in range(1, PROBES + 1))
    self._pumps_homed = True

  def plan_prime(self, wash: Optional[Resource] = None) -> PrimePlan:
    """Where a prime goes, over `wash` (the deck's `W2` by default), and its strokes: a full
    stroke at the pumps' `D1SpeedLimit`."""
    deck, configuration, declared = self._context()
    position = wash if wash is not None else deck.get_position(DEFAULT_WASH)
    at = targeting.target(deck, configuration, self._pod.pod_number, position)
    span = declared.limits["Span"][0]
    return PrimePlan(
      x=at.x + PRIME_X_OFFSET,
      y=at.y - span / 2,
      span=span,
      z=at.z,
      stroke=declared.limits["D1"][1],
      speed=percent_to_field(declared.settings["D1SpeedLimit"], truncate=True),
      where=(position,),
    )

  @property
  def priming(self) -> bool:
    """Whether a prime started by `start_prime` has not been stopped."""
    return self._priming is not None

  async def start_prime(
    self,
    wash: Optional[Resource] = None,
    strokes: Optional[int] = None,
    minimum_traverse_height: Optional[float] = None,
    minimum_stroke_seconds: float = MINIMUM_STROKE_SECONDS,
  ) -> None:
    """Lower the probes into the wash station, home the pumps and start priming: strokes run in
    the background until `stop_prime` (or, given `strokes`, until that many are done; `stop_prime`
    still lifts the probes). Heights in mm, as `pick_up_tips`. A stroke takes at least
    `minimum_stroke_seconds`: on the instrument one takes longer (about 4.4 s), so this only paces
    a simulator that answers at once, which would otherwise stroke hundreds of times a second.

    Raises:
      RuntimeError: if a prime is running, or a probe carries a tip.
    """
    if self._priming is not None:
      raise RuntimeError(f"{self}: already priming; call stop_prime first")
    carrying = [n for n, t in enumerate(self.tips, start=1) if t is not None]
    if carrying:
      raise RuntimeError(f"{self}: probes {carrying} carry tips; discard them before priming")
    plan = self.plan_prime(wash)
    _, _, declared = self._context()
    pod = self._pod
    logger.info("%s prime over %s", pod.component, wash.name if wash else DEFAULT_WASH)
    await self._travel(plan.x, plan.y, plan.span, minimum_traverse_height)
    with pod.working_at(*plan.where):
      await pod.move_axes(
        {f"Z{n}": declared.to_counts(f"Z{n}", plan.z) for n in range(1, PROBES + 1)}, PRIME_Z_SPEED
      )
      await self.home_pumps()
    self._priming_in = plan.where
    self._stop_priming.clear()
    self._priming = asyncio.ensure_future(
      self._prime_strokes(plan, strokes, minimum_stroke_seconds)
    )

  async def _prime_strokes(self, plan: PrimePlan, limit: Optional[int], least: float) -> int:
    _, _, declared = self._context()
    pumps = [f"D{n}" for n in range(1, PROBES + 1)]
    loop = asyncio.get_running_loop()
    done = 0
    while not self._stop_priming.is_set() and (limit is None or done < limit):
      started = loop.time()
      await self.set_valves({a: "input" for a in pumps})
      await self._pod.move_axes({a: declared.to_counts(a, plan.stroke) for a in pumps}, plan.speed)
      await self.set_valves({a: "output" for a in pumps})
      await self._pod.move_axes({a: 0 for a in pumps}, plan.speed)
      done += 1
      logger.debug("%s prime stroke %d", self._pod.component, done)
      rest = least - (loop.time() - started)
      if rest > 0 and (limit is None or done < limit):
        try:  # the rest of the stroke's least time, cut short by a stop
          await asyncio.wait_for(self._stop_priming.wait(), rest)
        except asyncio.TimeoutError:
          pass
    return done

  async def stop_prime(
    self, park: bool = True, minimum_traverse_height_end: Optional[float] = None
  ) -> int:
    """Stop priming once the stroke under way has pushed out, lift the probes, draw the system
    trailing air gap and, as Biomek does, park the pod (`park`; over the wash station, so only the
    probes and the gripper move). Returns the strokes made. `minimum_traverse_height_end` (mm):
    where the probes are lifted to without parking.

    Raises:
      RuntimeError: if no prime was started. A stroke's error is raised here.
    """
    task = self._priming
    if task is None:
      raise RuntimeError(f"{self}: not priming")
    self._stop_priming.set()
    try:
      strokes = await task
    finally:
      self._priming = None
    _, _, declared = self._context()
    pod = self._pod
    end = minimum_traverse_height_end
    with pod.working_at(*self._priming_in):  # out of the wash station: the prime's own rise
      await pod._lift_channels(None if end is None else end / 10)
    gap = declared.settings["SystemTrailingAirgap"]
    pumps = [f"D{n}" for n in range(1, PROBES + 1)]
    await pod.move_axes({a: declared.to_counts(a, gap) for a in pumps}, PRIME_AIR_GAP_SPEED)
    logger.info("%s primed: %d strokes", pod.component, strokes)
    if park:
      await self.park()
    return strokes

  async def park(self, wash: Optional[Resource] = None) -> None:
    """Park the pod as Biomek parks a Span-8: over its wash station (`wash`, the deck's `W2` by
    default), where it primes, at the narrowest span (logged after Home All and after a prime:
    X -7760, Y 203370), the probes and the gripper raised and the gripper to its park
    (`Pod.park`). Without a wash station on the deck, it parks where it stands.
    """
    deck, _, declared = self._context()
    over = None
    if wash is not None or DEFAULT_WASH in deck.position_names:
      plan = self.plan_prime(wash)
      over = {
        "X": declared.to_counts("X", plan.x),
        "Y": declared.to_counts("Y", plan.y),
        "S": declared.to_counts("S", plan.span),
      }
    await self._pod._park(over)

  async def prime(
    self,
    strokes: int,
    wash: Optional[Resource] = None,
    minimum_stroke_seconds: float = MINIMUM_STROKE_SECONDS,
  ) -> int:
    """`start_prime` for `strokes` strokes, then `stop_prime`. Returns the strokes made."""
    await self.start_prime(wash, strokes=strokes, minimum_stroke_seconds=minimum_stroke_seconds)
    if self._priming is None:
      raise RuntimeError(f"{self._pod}: the prime did not start")
    await asyncio.shield(self._priming)
    return await self.stop_prime()

  # -- tips ---------------------------------------------------------------------------------------

  @property
  def tips(self) -> List[Optional[str]]:
    """Each probe's tip (its model, else its name), probe 1..8; None for none: the ones picked up,
    or that the shafts carried when the device restored the last session's state (`_adopt_tips`),
    checked against the tip sensor after each load and discard."""
    out: List[Optional[str]] = []
    for probe in range(1, PROBES + 1):
      tip = self._tips.get(probe)
      out.append(None if tip is None else tip.model or tip.name)
    return out

  def _set_tips(self, probes: Mapping[int, Optional[Tip]]) -> None:
    """Record the tip each of `probes` (1..8) carries (None: none), show it on the probe's shaft
    (`_show_tips`), and tell the driver (`on_tips_changed`: the device saves its heads' tips)."""
    for probe, tip in probes.items():
      if tip is None:
        self._tips.pop(probe, None)
        self._held_transport_air.pop(probe, None)
      else:
        self._tips[probe] = tip
    self._show_tips(list(probes))
    if self._pod.driver is not None:
      self._pod.driver.on_tips_changed()

  def _adopt_tips(self) -> None:
    """Take as carried the tips the probes' shafts hold: the device puts them there from the last
    session's state."""
    for probe, channel in enumerate(self.resources, start=1):
      tip = shaft_of(channel).tip
      if isinstance(tip, Tip):
        self._tips[probe] = tip

  def _show_tips(self, probes: Optional[Sequence[int]] = None) -> None:
    """Put on each of `probes`' (1..8; all, when None) shafts in the model the tip it carries, and
    take off the shaft of one that carries none, as the STAR mounts and releases its tips."""
    if not self.resources:
      return
    for probe in range(1, PROBES + 1) if probes is None else probes:
      if 1 <= probe <= len(self.resources):
        show_tip(shaft_of(self.resources[probe - 1]), self._carried_tip(probe))

  def _carried_tip(self, probe: int) -> Optional[Tip]:
    """The tip on `probe`, or None."""
    return self._tips.get(probe)

  def _context(self) -> Tuple["BiomekI7Deck", "DeviceConfiguration", "PodConfiguration"]:
    driver, declared = self._pod.driver, self._pod.declared
    if driver is None or driver.deck is None or declared is None:
      raise RuntimeError(f"{self} needs a deck and a declared configuration (use `BiomekI7`)")
    return driver.deck, driver.declared, declared

  @staticmethod
  def tip_length(tip: Tip) -> float:
    """How far below its probe `tip`'s end is, mm: its length less its `SpanSeatingDepth`
    (`fitting_depth`)."""
    return units.to_mm(Pipettes._tip_length(tip))

  @staticmethod
  def _tip_length(tip: Tip) -> float:
    """How far below its probe `tip`'s end is, cm: its length less its `SpanSeatingDepth`
    (`fitting_depth`)."""
    return float((tip.get_size_z() - tip.fitting_depth) / 10)

  def _carried_tip_lengths(self) -> Dict[str, float]:
    """Per probe carrying a tip, its Z axis and how far below the probe the tip ends, cm
    (`_carried_tip`).

    Raises:
      RuntimeError: for a tip whose length is not known.
    """
    lengths = {}
    for probe, model in enumerate(self.tips, start=1):
      if model is None:
        continue
      tip = self._carried_tip(probe)
      if tip is None:
        raise RuntimeError(f"{self}: the length of probe {probe}'s tip ({model}) is not known")
      lengths[f"Z{probe}"] = self._tip_length(tip)
    return lengths

  def _probe(self, channel: int) -> int:
    if not 0 <= channel < PROBES:
      raise ValueError(f"{self}: no channel {channel}; have 0..{PROBES - 1}")
    return channel + 1

  def plan_pick_up(
    self,
    tip_spots: Sequence[TipSpot],
    use_channels: Optional[Sequence[int]] = None,
    offsets: Optional[Sequence[Coordinate]] = None,
  ) -> List[PickUpPlan]:
    """The moves a pickup takes: one per set of spots the probes reach at once (one rack, one X,
    spaced evenly in Y for the probes taking them, a span the pod reaches), in channel order.

    Raises:
      ValueError: for a channel out of range or given twice, or not one channel per spot.
    """
    deck, configuration, declared = self._context()
    channels = list(range(len(tip_spots))) if use_channels is None else list(use_channels)
    if len(channels) != len(tip_spots) or len(set(channels)) != len(channels):
      raise ValueError(f"{self}: one distinct channel per tip spot, please")
    offsets = [Coordinate.zero()] * len(tip_spots) if offsets is None else list(offsets)
    number = self._pod.pod_number
    jobs: List[_Job] = []
    spots_of: Dict[str, Tuple[Tuple[TipSpot, float, float], ...]] = {}
    for channel, spot, offset in sorted(zip(channels, tip_spots, offsets), key=lambda j: j[0]):
      rack = spot.parent
      if rack is None:
        raise ValueError(f"{self}: tip spot {spot.name} is in no rack")
      at = targeting.target(deck, configuration, number, spot, offset=offset)
      top = targeting.target(deck, configuration, number, rack, z="t").z
      world_top = targeting.target(deck, configuration, 1, rack, z="t").z
      if rack.name not in spots_of:
        spots_of[rack.name] = tuple(
          (s, t.x, t.y)
          for s, t in (
            (s, targeting.target(deck, configuration, number, s)) for s in rack.get_all_items()
          )
        )
      jobs.append(_Job(self._probe(channel), spot, at.x, at.y, top, world_top, spots_of[rack.name]))
    low, high = declared.limits["Span"]
    plans: List[PickUpPlan] = []
    while jobs:
      first = jobs.pop(0)
      batch: List[_Job] = [first]
      span: Optional[float] = None
      for job in list(jobs):
        if abs(job.x - first.x) > ALIGNMENT_TOLERANCE or abs(job.top - first.top) > 1e-6:
          continue
        if span is None:
          wanted = (job.y - first.y) * (PROBES - 1) / (job.probe - first.probe)
          if not low - 1e-6 <= wanted <= high + 1e-6:
            continue
          span = wanted
        if abs(first.y + (job.probe - first.probe) * span / (PROBES - 1) - job.y) <= (
          ALIGNMENT_TOLERANCE
        ):
          batch.append(job)
          jobs.remove(job)
      plans.append(self._pick_up_plan(batch, low if span is None else span, declared))
    return plans

  def _pick_up_plan(
    self, batch: List["_Job"], span: float, declared: "PodConfiguration"
  ) -> PickUpPlan:
    s, geometry = declared.settings, declared.geometry
    first = batch[0]
    loading = s["LoadingOffsets"]
    probes = [job.probe for job in batch]
    y = first.y - (first.probe - 1) * span / (PROBES - 1)
    # Biomek also lowers every probe without a tip that stands over an emptied spot of the rack; one
    # over a spot still holding a tip, or over none, stays up (as logged). Spots whose contents are
    # not tracked count as holding tips.
    tips = self.tips

    def over_an_empty_spot(n: int) -> bool:
      yn = y + (n - 1) * span / (PROBES - 1)
      return any(
        abs(sx - first.x) <= ALIGNMENT_TOLERANCE
        and abs(sy - yn) <= ALIGNMENT_TOLERANCE
        and spot.tracks_tips
        and not spot.has_tip()
        for spot, sx, sy in first.rack_spots
      )

    over = [n for n in range(1, PROBES + 1) if tips[n - 1] is None and over_an_empty_spot(n)]
    return PickUpPlan(
      x=first.x,
      y=y,
      span=span,
      pairs=tuple((job.probe, job.spot) for job in batch),
      # Biomek's safe height over the rack, in its world model, which places labware by pod 1's
      # corner of the position (the press uses this pod's: they differ by up to 0.008 cm here).
      approach=first.world_top + geometry.additional_safe_height + geometry.avoidance_margin,
      lowered=tuple(sorted(set(probes) | set(over))),
      seats={n: first.top + s["TipLoadZOffset"] + loading[n - 1] for n in probes},
      exit=first.top + EXIT_ABOVE_TOP,
      groups=tuple(press_groups(probes, s["MaxLoadingProbes"], s["MinLoadingInterval"])),
    )

  def plan_discard(self, probes: Sequence[int], trash: Optional[Resource] = None) -> DiscardPlan:
    """Where a discard of `probes` (1..8) goes and how they are shucked, as Biomek does it.

    Raises:
      ValueError: for a position that is not a trash (no `tip_disposal`).
    """
    deck, configuration, declared = self._context()
    position = trash if trash is not None else deck.get_position(DEFAULT_TRASH)
    disposal = getattr(position, "tip_disposal", None)
    if disposal is None:
      raise ValueError(f"{position.name} is not a trash position (no tip disposal offsets)")
    corner = targeting.target(
      deck, configuration, self._pod.pod_number, position, x="l", y="b", z="b"
    )
    calibrated = configuration.deck_positions.get(position.name)
    x_span = calibrated.x_span if calibrated else position.get_size_x() / 10
    y_span = calibrated.y_span if calibrated else position.get_size_y() / 10
    s = declared.settings
    span = declared.limits["Span"][0]
    overshoot = s["DiscardOvershoot"]
    return DiscardPlan(
      x=corner.x + x_span / 2 + disposal.span8_x,
      y=corner.y + (y_span - span) / 2 + disposal.span8_y,
      span=span,
      z=s["DiscardHeight"] - DISCARD_BELOW,
      groups=tuple(press_groups(probes, s["MaxUnloadingProbes"], s["MinUnloadingInterval"])),
      shuck={n: declared.limits[f"Z{n}"][1] + overshoot for n in probes},
      where=(position,),
    )

  async def _travel(self, x: float, y: float, span: float, height: Optional[float]) -> None:
    """Probe 1 to X/Y with the span (Biomek cm), clear of the deck; `height` in mm (lowest points)."""
    _, _, declared = self._context()
    await self._pod._move_over(
      {
        "X": declared.to_counts("X", x),
        "Y": declared.to_counts("Y", y),
        "S": declared.to_counts("S", span),
      },
      minimum_traverse_height=None if height is None else height / 10,
    )

  async def pick_up_tips(
    self,
    tip_spots: Sequence[TipSpot],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    *,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> None:
    """Pick up a tip from each spot, one channel per spot (STAR's `Pipettes` signature), as Biomek
    does: see the module's description. With `DetectTips` set, the tip sensor checks every probe
    afterwards.

    Args:
      tip_spots: where to pick up from, one per channel.
      use_channels: which channels, 0-indexed from the back (channel 0 is probe 1). The first
        `len(tip_spots)` when None.
      offsets: added to each spot's centre, in mm. None for none.
      minimum_traverse_height_start: how high the channels' lowest points (a tip's end, else the
        probe's) travel, mm above the deck. When None, the probes travel as high as they go.
      minimum_traverse_height_end: where the channels' lowest points are left, mm. When None, the
        probes are left as high as they go.

    Raises:
      HasTipError: if a channel already carries a tip.
      ValueError: for a channel out of range, or a height out of reach.
      TipCheckError: if the tip sensor disagrees afterwards.
    """
    if not tip_spots:
      return
    channels = list(range(len(tip_spots))) if use_channels is None else list(use_channels)
    tips = self.tips
    for channel in channels:
      if tips[self._probe(channel) - 1] is not None:
        raise HasTipError(f"{self}: channel {channel} already carries a tip")
    plans = self.plan_pick_up(tip_spots, channels, offsets)
    _, _, declared = self._context()
    pod = self._pod
    speed = percent_to_field(declared.settings["LoadSpeed"])

    def z(probes: Sequence[int], height: float) -> Dict[str, int]:
      return {f"Z{n}": declared.to_counts(f"Z{n}", height) for n in probes}

    # Each batch's travel is planned, nothing exempt; its own moves work in its spots' positions,
    # the last batch's through the rise out.
    for i, plan in enumerate(plans):
      probes = [n for n, _ in plan.pairs]
      logger.info(
        "%s pick up tips on probes %s at X %.3f Y %.3f S %.3f",
        pod.component, probes, plan.x, plan.y, plan.span,
      )  # fmt: skip
      await self._travel(plan.x, plan.y, plan.span, minimum_traverse_height_start)
      with pod.working_at(*(s for _, s in plan.pairs)):
        await pod.move_axes(z(plan.lowered, plan.approach))
        previous: Tuple[int, ...] = ()
        for group in plan.groups:
          targets = z(previous, plan.exit)
          targets.update({f"Z{n}": declared.to_counts(f"Z{n}", plan.seats[n]) for n in group})
          await pod.move_axes(targets, speed)
          previous = group
        await pod.move_axes(z(previous, plan.exit), speed)
        picked: Dict[int, Optional[Tip]] = {}
        for probe, spot in plan.pairs:
          tip = spot.tip_for_pickup()
          if spot.tracks_tips:
            spot.unassign_tip()
          self._tips[probe] = tip
          picked[probe] = tip
        self._set_tips(picked)
        if i == len(plans) - 1:
          end = minimum_traverse_height_end
          await pod._lift_channels(None if end is None else end / 10)
    await self._check_tips(sorted(n for plan in plans for n, _ in plan.pairs))

  async def drop_tips(self, tip_spots: Sequence[TipSpot], *args: Any, **kwargs: Any) -> None:
    """Not possible on a Span-8: its stripper pushes tips off only at the top of the probes'
    travel, so tips cannot be put back into a rack; they go to waste with `discard_tips`.

    Raises:
      NotImplementedError: always.
    """
    raise NotImplementedError(
      f"{self}: a Span-8 cannot put tips back into a rack (its stripper works only at the top of "
      "the probes' travel); use discard_tips"
    )

  async def discard_tips(
    self,
    use_channels: Optional[List[int]] = None,
    *,
    trash: Optional[Resource] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> None:
    """Shuck the channels' tips into the trash (`TR2` by default), as Biomek does: see the module's
    description. With `DetectTips` set, the tip sensor checks every probe afterwards.

    Args:
      use_channels: which channels, 0-indexed from the back. Every channel carrying a tip when None.
      trash: the trash position.
      minimum_traverse_height_start: how high the channels' lowest points (the tips' ends) travel
        to the trash, mm above the deck. When None, the probes travel as high as they go.
      minimum_traverse_height_end: where the probes are left, mm. When None, as high as they go.

    Raises:
      RuntimeError: if no channel named carries a tip.
      TipCheckError: if the tip sensor disagrees afterwards.
    """
    tips = self.tips
    named = range(PROBES) if use_channels is None else use_channels
    probes = sorted(n for n in (self._probe(c) for c in named) if tips[n - 1] is not None)
    if not probes:
      raise RuntimeError(f"{self}: no channel named carries a tip")
    plan = self.plan_discard(probes, trash)
    _, _, declared = self._context()
    pod = self._pod
    logger.info("%s discard tips on probes %s", pod.component, probes)

    def z(group: Sequence[int], height: Mapping[int, float]) -> Dict[str, int]:
      return {f"Z{n}": declared.to_counts(f"Z{n}", height[n]) for n in group}

    below = {n: plan.z for n in probes}
    await self._travel(plan.x, plan.y, plan.span, minimum_traverse_height_start)
    with pod.working_at(*plan.where):
      await pod.move_axes(z(probes, below))
      speed = percent_to_field(declared.settings["DiscardSpeed"])
      for group in plan.groups:
        await pod.move_axes(z(group, plan.shuck), speed)
        await pod.move_axes(z(group, below), speed)
      for probe in probes:
        self._tips.pop(probe, None)
      self._set_tips({n: None for n in probes})
      end = minimum_traverse_height_end
      await pod._lift_channels(None if end is None else end / 10)
    await self._check_tips(probes)

  async def _check_tips(self, probes: Sequence[int]) -> None:
    """With `DetectTips` set, the tip sensor checks the probes worked against its record, as
    Biomek's `VT <probes> <expected>`."""
    declared = self._pod.declared
    if declared is not None and declared.settings["DetectTips"]:
      tips = self.tips
      await self.verify_tips({n - 1: tips[n - 1] is not None for n in probes})

  # -- aspirate and dispense ----------------------------------------------------------------------

  def _tip_of(self, probe: int) -> Tip:
    tip = self._carried_tip(probe)
    if tip is None:
      key = self.tips[probe - 1]
      raise RuntimeError(f"{self}: probe {probe}'s tip ({key or 'none'}) is not known")
    return tip

  def plan_liquid(
    self,
    operation: str,
    containers: Sequence[Container],
    volumes: Sequence[float],
    use_channels: Optional[Sequence[int]],
    settings: liquid.Settings,
    flow_rate: float,
  ) -> List[ProbePlan]:
    """The moves an aspirate (`operation` "aspirate") or dispense takes: one batch per set of
    containers the probes reach in one X/Y/S move (one X, evenly spaced in Y; every probe working
    one container goes in together, centred at the narrowest span), in channel order. Levels come
    from the containers' trackers when volume tracking is on.

    Raises:
      ValueError: for a channel out of range or given twice, a channel without a tip, or a height
        that cannot be worked out (from the liquid, or following, in a container without a
        height <-> volume function or with untracked contents).
    """
    deck, configuration, declared = self._context()
    channels = list(range(len(containers))) if use_channels is None else list(use_channels)
    if len(channels) != len(containers) or len(volumes) != len(containers):
      raise ValueError(f"{self}: one channel and one volume per container, please")
    if len(set(channels)) != len(channels):
      raise ValueError(f"{self}: a channel given twice")
    number = self._pod.pod_number
    low, high = declared.limits["Span"]
    tracking = does_volume_tracking()
    jobs = []
    for channel, container, volume in sorted(
      zip(channels, containers, volumes), key=lambda j: j[0]
    ):
      probe = self._probe(channel)
      if self.tips[probe - 1] is None:
        raise ValueError(f"{self}: channel {channel} carries no tip")
      at = targeting.target(deck, configuration, number, container)
      jobs.append((probe, container, float(volume), at.x, at.y))
    batches: List[Tuple[float, float, List[Tuple[int, Container, float]]]] = []
    while jobs:
      first = jobs.pop(0)
      batch = [first]
      shared = [j for j in jobs if j[1] is first[1]]
      if shared:  # one container for several probes: centred, at the narrowest span
        batch += shared
        for j in shared:
          jobs.remove(j)
        probes = [j[0] for j in batch]
        mid = (min(probes) + max(probes)) / 2
        span = low
        y1 = first[4] - (mid - 1) * span / (PROBES - 1)
        batches.append((first[3], y1, span, [(j[0], j[1], j[2]) for j in batch]))  # type: ignore[arg-type]
        continue
      span_: Optional[float] = None
      for job in list(jobs):
        if abs(job[3] - first[3]) > ALIGNMENT_TOLERANCE:
          continue
        if span_ is None:
          wanted = (job[4] - first[4]) * (PROBES - 1) / (job[0] - first[0])
          if not low - 1e-6 <= wanted <= high + 1e-6:
            continue
          span_ = wanted
        if (
          abs(first[4] + (job[0] - first[0]) * span_ / (PROBES - 1) - job[4]) <= ALIGNMENT_TOLERANCE
        ):
          batch.append(job)
          jobs.remove(job)
      span = low if span_ is None else span_
      y1 = first[4] - (first[0] - 1) * span / (PROBES - 1)
      batches.append((first[3], y1, span, [(j[0], j[1], j[2]) for j in batch]))  # type: ignore[arg-type]
    plans = []
    for x, y1, span, members in batches:  # type: ignore[misc]
      share: Dict[int, int] = collections.Counter(id(c) for _, c, _ in members)  # type: ignore[assignment]
      chans = []
      for probe, container, volume in members:
        shape = liquid.ContainerShape(container)
        tip = self._tip_of(probe)
        if settings.search is not None and not getattr(tip, "is_conductive", False):
          raise ValueError(
            f"{self}: probe {probe}'s tip cannot sense liquid: liquid-level sensing needs "
            "conductive tips (Biomek's LLS tips)"
          )
        chans.append(
          liquid.Channel(
            name=f"Z{probe}",
            well=shape,
            bottom=targeting.target(deck, configuration, number, container, z="b").z
            + shape.floor / 10,
            tip_length=self._tip_length(tip),
            volume=volume,
            held=container.tracker.get_used_volume() if tracking else None,
            tip_radius=tip.get_size_x() / 20,  # its diameter, mm -> its radius, cm
            share=share[id(container)],
            air=self._held_transport_air.get(probe, 0.0),
          )
        )
      seek: Optional[liquid.Seek] = None
      if settings.search is not None:
        for _, container, _ in members:
          if not container.supports_compute_height_volume_functions():
            raise ValueError(
              f"{self}: {container.name} has no height <-> volume function: liquid-level sensing "
              "needs one to know what it found"
            )
        steps = liquid.plan_to_level(operation, chans, settings, flow_rate)
        seek = liquid.seek(chans, settings)
      else:
        steps = (liquid.plan_aspirate if operation == "aspirate" else liquid.plan_dispense)(
          chans, settings, flow_rate
        )
      plans.append(
        ProbePlan(
          x, y1, span, tuple(chans), tuple(steps), tuple((p, c) for p, c, _ in members), seek
        )
      )
    return plans

  def moves(
    self,
    plan: ProbePlan,
    offset: Coordinate,
    d_start: Mapping[str, float],
    approach: bool = True,
  ) -> List[Tuple[Dict[str, float], int, float, bool]]:
    """One batch's moves after the travel: (axis targets in Biomek's units, Z1..Z8 / X / Y / S
    cm, D1..D8 uL; speed field; delay s after; whether its sensors' sensitivity is set first). The
    approach carries `offset` (mm) with X/Y/S, as the reservoir templates' first move does (not
    when `approach` is False: the steps go on from a search for the liquid). The
    plungers start at `d_start` uL and stop at `SystemTrailingAirgap`, the air that keeps the
    system liquid from the sample.

    Raises:
      ValueError: for a dispense of more than a tip holds.
    """
    _, _, declared = self._context()
    floor = declared.settings["SystemTrailingAirgap"]
    x, y = offset_to_biomek(plan.x, plan.y, offset)
    d = {
      f"D{name[1:]}": d_start.get(f"D{name[1:]}", floor) for name in (c.name for c in plan.channels)
    }
    out: List[Tuple[Dict[str, float], int, float, bool]] = []
    first = approach
    for step in plan.steps:
      if isinstance(step, liquid.ZMove):
        targets: Dict[str, float] = dict(step.z)
        if first and (offset.x or offset.y):
          targets.update(X=x, Y=y, S=plan.span)
        first = False
        out.append((targets, step.speed, 0.0, step.liquid))
      elif isinstance(step, liquid.PlungerMove):
        targets = {}
        for z_name, amount in step.volume.items():
          axis = f"D{z_name[1:]}"
          new = floor if step.empty else d[axis] + amount
          if new < floor - PLUNGER_TOLERANCE:
            raise ValueError(
              f"{self}: a dispense of {-amount:.3f} uL is more than probe {z_name[1:]} holds"
            )
          new = max(new, floor)
          if abs(new - d[axis]) > PLUNGER_TOLERANCE:
            targets[axis] = round(new, 6)
          d[axis] = new
        if not targets:
          continue  # nothing to move (a 0 uL operation): Biomek sends no move
        targets.update(step.z)
        out.append((targets, self._d_speed(step.flow_rate), step.delay, False))
      elif step.dx or step.dy:
        out.append(({"X": x + step.dx, "Y": y + step.dy, "S": plan.span}, step.speed, 0.0, False))
        out.append(({"X": x, "Y": y, "S": plan.span}, step.speed, step.delay, False))
    return out

  def _d_speed(self, flow_rate: float) -> int:
    """The `AM` speed field for the pumps at `flow_rate` uL/s: per mille of a pump's maximum."""
    return rate_to_field(self._pod, "D1", flow_rate, clamp=True)

  def _settings(self, **given: Any) -> liquid.Settings:
    """The template's settings: the arguments given, else this feature's `default_*`."""
    z_speed = given.pop("z_speed", None)
    rate = self.default_z_speed if z_speed is None else z_speed
    base = liquid.Settings(
      liquid_height=self.default_liquid_height,
      z_speed_field=units.rate_to_field(self._pod, "Z1", rate),
    )
    return liquid.settings(base, **given)

  async def _run_liquid(
    self,
    operation: str,
    plans: List[ProbePlan],
    settings: liquid.Settings,
    flow_rate: float,
    offset: Coordinate,
    cutoff_velocity: float,
    lls_sensitivity: int,
    minimum_traverse_height_start: Optional[float],
    minimum_traverse_height_end: Optional[float],
    booked: List[VolumeTracker],
  ) -> None:
    """Carry out `plans`. A batch that searches for the liquid books its volumes into `booked`
    once it knows them (the others are booked by the caller)."""
    _, _, declared = self._context()
    pod = self._pod
    pumps = [f"D{n}" for n in range(1, PROBES + 1)]
    gap = declared.settings["SystemTrailingAirgap"]
    d_start = {
      a: declared.to_value(a, pod.cpositions[a][1])
      for a in pumps
      if pod.cpositions[a][1] is not None
    }
    # The system trailing air gap keeps the system liquid from the sample: Biomek draws it into
    # every pump (at 20 %) when a method starts; a pump below it draws it before pipetting.
    short = [a for a in pumps if d_start.get(a, 0.0) < gap - PLUNGER_TOLERANCE]
    d_start.update({a: gap for a in short})
    d = dict(d_start)
    for plan in plans:  # all checked before anything moves (a search's as if it found full wells)
      check = plan if plan.seek is None else self._as_if_full(operation, plan, settings, flow_rate)
      for targets, _, _, _ in self.moves(check, offset, d):
        d.update({a: v for a, v in targets.items() if a.startswith("D")})
    if short:
      if any(self._pod._valves.get(a) != "output" for a in pumps):
        await self.set_valves({a: "output" for a in pumps})
      await pod.move_axes({a: declared.to_counts(a, gap) for a in pumps}, AIR_GAP_SPEED)
    self._set_cutoff_velocity(cutoff_to_counts(self._pod, "D1", cutoff_velocity))
    extra = settings.conditioning.excess if operation == "aspirate" else 0.0
    d = dict(d_start)
    end = minimum_traverse_height_end
    # Each batch's travel is planned, nothing exempt; its own moves work in its containers'
    # positions, the last batch's through the rise out.
    for i, plan in enumerate(plans):
      await self._travel(plan.x, plan.y, plan.span, minimum_traverse_height_start)
      with pod.working_at(*(c for _, c in plan.pairs)):
        await self._send_moves(self.moves(plan, offset, d), lls_sensitivity, d)
        if plan.seek is not None:
          try:
            surfaces = await self._sense(plan, lls_sensitivity)
            rest = self._after_seek(operation, plan, settings, flow_rate, surfaces)
            booked += self._book([rest], extra, operation == "aspirate")
          except BaseException:
            # Biomek leaves the probes where the search stopped (its recovery decides); the
            # driver raises, so it leaves them where a finished operation would.
            await pod._lift_channels(None if end is None else end / 10)
            raise
          # The search set the sensors' sensitivity: the move from the liquid follows at once.
          await self._send_moves(
            self.moves(rest, offset, d, approach=False), lls_sensitivity, d, sensitivity_set=True
          )
        for probe, _ in plan.pairs:
          if operation == "dispense":
            self._held_transport_air.pop(probe, None)
          elif settings.transport_air_volume > 0:
            held = self._held_transport_air.get(probe, 0.0)
            self._held_transport_air[probe] = held + settings.transport_air_volume
        # Biomek turns every valve to output after each operation (`VO 255`).
        await self.set_valves({a: "output" for a in pumps})
        if i == len(plans) - 1:
          await pod._lift_channels(None if end is None else end / 10)

  async def _send_moves(
    self,
    moves: List[Tuple[Dict[str, float], int, float, bool]],
    lls_sensitivity: int,
    d: Dict[str, float],
    sensitivity_set: bool = False,
  ) -> None:
    """Send a batch's `moves` (`moves()`), keeping `d`, the plungers' uL, up to date. With
    `sensitivity_set`, the first move measured from the liquid goes without setting it again."""
    _, _, declared = self._context()
    pumps = [f"D{n}" for n in range(1, PROBES + 1)]
    for targets, speed, delay, sense in moves:
      if sense and not sensitivity_set:
        await self._set_lls_sensitivity(lls_sensitivity)
      sensitivity_set = False
      if any(a.startswith("D") for a in targets) and any(
        self._pod._valves.get(a) != "output" for a in targets if a.startswith("D")
      ):
        await self.set_valves({a: "output" for a in pumps})
      await self._pod.move_axes({a: declared.to_counts(a, v) for a, v in targets.items()}, speed)
      d.update({a: v for a, v in targets.items() if a.startswith("D")})
      if delay > 0:
        await asyncio.sleep(delay)

  # -- liquid-level sensing -----------------------------------------------------------------------

  @staticmethod
  def _planner(operation: str) -> Any:
    return liquid.plan_aspirate if operation == "aspirate" else liquid.plan_dispense

  def _as_if_full(
    self, operation: str, plan: ProbePlan, settings: liquid.Settings, flow_rate: float
  ) -> ProbePlan:
    """`plan` as if its search found each container full (an aspirate) or empty (a dispense):
    what is checked before anything moves (the plungers' travel does not depend on what is
    found)."""
    chans = tuple(
      dataclasses.replace(c, held=float(container.max_volume) if operation == "aspirate" else 0.0)
      for c, (_, container) in zip(plan.channels, plan.pairs)
    )
    steps = self._planner(operation)(
      chans, dataclasses.replace(settings, search=None, sensed=True), flow_rate
    )
    return dataclasses.replace(plan, channels=chans, steps=tuple(steps), seek=None)

  async def _sense(self, plan: ProbePlan, lls_sensitivity: int) -> Dict[str, Optional[float]]:
    """Biomek's search for the liquid, for one batch, as its logs show it (2026-11-25): the
    sensors' sensitivity (`SS`), the probes to the search's start at the operation's Z speed, then
    down at the search's speed until each senses the liquid (sensor LLS/CD, "SENSOR_TRIP"), at
    most to its floor; a probe that sensed none retried alone (`Seek.retries`, logged 2026-11-30).
    Returns, per channel, the liquid's height above its container's cavity bottom, mm; None where
    it sensed none."""
    seek = plan.seek
    assert seek is not None
    _, _, declared = self._context()
    pod = self._pod

    def counts(targets: Mapping[str, float]) -> Dict[str, int]:
      return {a: declared.to_counts(a, v) for a, v in targets.items()}

    await self._set_lls_sensitivity(lls_sensitivity)
    sensors = {a: (p.LLS_CD_SENSOR, p.SENSOR_TRIP) for a in seek.floor}
    previous: Optional[Dict[str, float]] = None
    for search in range(1, seek.repeats + 1):
      if seek.move_to_start:
        await pod.move_axes(counts(seek.start), seek.start_speed)
      self._simulate_liquid(plan)
      result = await pod.move_axes(counts(seek.floor), seek.speed, sensors=sensors)
      surfaces: Dict[str, Optional[float]] = {}
      for c in plan.channels:
        at = result.stopped_at(c.name)
        surfaces[c.name] = (
          None if at is None else liquid.surface_height(c, declared.to_value(c.name, at))
        )
      # A probe that sensed nothing searches again, alone, each in turn, as Biomek's logs show it
      # (2026-11-30): up to its retry start at the search's speed, then the search down again.
      for c in plan.channels:
        for _ in range(seek.retries):
          if surfaces[c.name] is not None:
            break
          await pod.move_axes(counts({c.name: seek.retry_start[c.name]}), seek.speed)
          self._simulate_liquid(plan)
          result = await pod.move_axes(
            counts({c.name: seek.floor[c.name]}), seek.speed, sensors={c.name: sensors[c.name]}
          )
          at = result.stopped_at(c.name)
          surfaces[c.name] = (
            None if at is None else liquid.surface_height(c, declared.to_value(c.name, at))
          )
      logger.info(
        "%s LLS %s", pod.component,
        {n: None if h is None else round(h, 3) for n, h in surfaces.items()},
      )  # fmt: skip
      if seek.repeats == 1 or any(h is None for h in surfaces.values()):
        return surfaces
      # Each search is judged as the volume up to where each probe stopped; the first is kept to
      # compare the next with, the last is refused when unsteady, one between ends the searching
      # when every probe agrees with its search before.
      volumes = {
        c.name: c.well.container.compute_volume_from_height(surfaces[c.name])  # type: ignore[arg-type]
        for c in plan.channels
      }
      if previous is not None:
        change = {n: abs(volumes[n] - previous[n]) for n in volumes}
        if search == seek.repeats:
          if seek.fail_tolerance is not None and any(
            v > seek.fail_tolerance for v in change.values()
          ):
            worst = max(change, key=change.__getitem__)
            raise RuntimeError(
              f"{self}: the liquid under probe {worst[1:]} is not steady: its last two searches "
              f"differ by {change[worst]:.2f} uL, more than {seek.fail_tolerance} uL"
            )
        elif seek.accept_tolerance is not None and all(
          v <= seek.accept_tolerance for v in change.values()
        ):
          return surfaces
      previous = volumes
    return surfaces

  def _simulate_liquid(self, plan: ProbePlan) -> None:
    """In simulation, have each probe's sensor fire at the liquid its container's tracker holds."""
    driver = self._pod.driver
    if driver is None or driver.simulated_liquid is None:
      return
    _, _, declared = self._context()
    levels: Dict[str, Optional[int]] = {}
    for c, (_, container) in zip(plan.channels, plan.pairs):
      volume = container.tracker.get_used_volume() if does_volume_tracking() else 0.0
      if volume <= 0:
        levels[c.name] = None
        continue
      z = c.bottom + c.tip_length + container.compute_height_from_volume(volume) / 10
      # On the way down the drive stops past the target counts by the channel's hysteresis.
      levels[c.name] = declared.to_counts(c.name, z) + self._pod.axis(c.name).hysteresis
    driver.simulated_liquid(self._pod, levels)

  def _after_seek(
    self,
    operation: str,
    plan: ProbePlan,
    settings: liquid.Settings,
    flow_rate: float,
    surfaces: Mapping[str, Optional[float]],
  ) -> ProbePlan:
    """The rest of `plan` once its search found `surfaces`: each container's contents set from
    its probes' heights (Biomek sets them from what it senses), and the template planned on from
    the move that needs them.

    Raises:
      ChannelizedError: per channel (0-indexed), `TooLittleLiquidError` where its probe sensed no
        liquid or its container holds less than the aspirate draws (Biomek's 560, 557), or
        `TooLittleVolumeError` where the dispense would overfill its container (558). Nothing is
        drawn or dispensed, and no container's contents are set.
    """
    errors: Dict[int, Exception] = {}
    for c, (_, container) in zip(plan.channels, plan.pairs):
      if surfaces[c.name] is None:
        errors[int(c.name[1:]) - 1] = TooLittleLiquidError(
          f"probe {c.name[1:]} sensed no liquid in {container.name}"
        )
    if errors:
      raise ChannelizedError(errors)
    held = {
      c.name: c.well.container.compute_volume_from_height(surfaces[c.name])  # type: ignore[arg-type]
      for c in plan.channels
    }
    by_container: Dict[int, List[liquid.Channel]] = collections.defaultdict(list)
    for c in plan.channels:
      by_container[id(c.well.container)].append(c)
    found_in: Dict[int, float] = {}
    for key, chans in by_container.items():
      container = chans[0].well.container
      found = found_in[key] = sum(held[c.name] for c in chans) / len(chans)
      moved = sum(c.volume for c in chans)
      problem: Optional[Exception] = None
      if operation == "aspirate":
        moved += settings.conditioning.excess * len(chans)
        if moved > found + 1e-6:
          problem = TooLittleLiquidError(
            f"{container.name} holds {found:.2f} uL as sensed, less than the {moved:.2f} uL to "
            "aspirate"
          )
      elif found + moved > container.max_volume + 1e-6:
        problem = TooLittleVolumeError(
          f"{container.name} holds {found:.2f} uL as sensed; {moved:.2f} uL more would overfill "
          f"it ({container.max_volume} uL)"
        )
      if problem is not None:
        errors.update({int(c.name[1:]) - 1: problem for c in chans})
    if errors:
      raise ChannelizedError(errors)
    for key, chans in by_container.items():
      if does_volume_tracking():
        chans[0].well.container.tracker.set_volume(found_in[key])
    known = tuple(dataclasses.replace(c, held=held[c.name]) for c in plan.channels)
    # As Biomek's, the template goes on as for contents it was not told (logged 2026-11-30: the
    # sensed dispense blew out where it dispensed).
    steps = self._planner(operation)(
      known, dataclasses.replace(settings, search=None, sensed=True), flow_rate
    )
    return dataclasses.replace(
      plan, channels=known, steps=tuple(steps[len(plan.steps) :]), seek=None
    )

  async def _rise_out(self, plan: ProbePlan, settings: liquid.Settings) -> None:
    """The probes up to 1 mm above their containers (the templates' way out), at the Z speed."""
    _, _, declared = self._context()
    await self._pod.move_axes(
      {
        c.name: declared.to_counts(c.name, liquid._top(c, liquid.EXIT_ABOVE_TOP))
        for c in plan.channels
      },
      settings.z_speed_field,
    )

  def _book(self, plans: List[ProbePlan], extra: float, aspirate: bool) -> List[Any]:
    """Move each probe's volume (+ `extra`) between its container's and its tip's trackers
    (pending, to commit or roll back)."""
    if not does_volume_tracking():
      return []
    booked: List[VolumeTracker] = []
    try:
      for plan in plans:
        for c, (probe, container) in zip(plan.channels, plan.pairs):
          tip = self._tips.get(probe)
          giver: Optional[VolumeTracker] = container.tracker
          taker: Optional[VolumeTracker] = tip.tracker if tip is not None else None
          if not aspirate:
            giver, taker = taker, giver
          amount = c.volume + extra
          if giver is not None:
            booked.append(giver)
            giver.remove_liquid(amount)
          if taker is not None:
            booked.append(taker)
            taker.add_liquid(amount)
    except BaseException:  # too little liquid or room: refused before anything moves
      for tracker in booked:
        tracker.rollback()
      raise
    return booked

  async def _require_pumps_homed(self, operation: str) -> None:
    """Refuse `operation` before anything moves when the pumps are not homed. Known once this
    session homes them; otherwise each pump is asked once, as the Master Controller asks them.

    Raises:
      NotHomedError: a pump is not homed; nothing is sent.
    """
    if self._pumps_homed is None:
      states = [await self._pod.request_homed_state(f"D{n}") for n in range(1, PROBES + 1)]
      self._pumps_homed = all(state == "homed" for state in states)
    if not self._pumps_homed:
      raise NotHomedError(
        0x32,
        None,
        f"{self._pod}: the pumps, before {operation}: prime the Span-8 (`prime`) or home its pumps "
        "(`home_pumps`) first",
      )

  async def _liquid(
    self,
    operation: str,
    containers: Sequence[Container],
    volumes: Sequence[float],
    use_channels: Optional[Sequence[int]],
    offsets: Optional[Sequence[Coordinate]],
    flow_rates: Optional[Sequence[Optional[float]]],
    settings: liquid.Settings,
    cutoff_velocity: Optional[float],
    lls_sensitivity: Optional[int],
    start: Optional[float],
    end: Optional[float],
  ) -> None:
    rates = {r for r in (flow_rates or []) if r is not None}
    if len(rates) > 1:
      raise ValueError(
        f"{self}: the pumps move together: one flow rate, please (got {sorted(rates)})"
      )
    offset_set = {(o.x, o.y, o.z) for o in (offsets or [])}
    if len(offset_set) > 1:
      raise ValueError(f"{self}: the probes move together in X: one offset, please")
    offset = (offsets or [Coordinate.zero()])[0]
    flow = rates.pop() if rates else self.default_flow_rate
    plans = self.plan_liquid(operation, containers, volumes, use_channels, settings, flow)
    aspirate = operation == "aspirate"
    if settings.mix is not None:
      chans = [(probe, c) for plan in plans for c, (probe, _) in zip(plan.channels, plan.pairs)]
      liquid.check_tips_empty_for_mix(
        self, [self._tips.get(probe) for probe, _ in chans],
        [0.0 if aspirate else c.volume for _, c in chans], settings,
      )  # fmt: skip
    await self._require_pumps_homed(operation)
    logger.info(
      "%s %s %s uL on probes %s", self._pod.component, operation, list(volumes),
      [p for plan in plans for p, _ in plan.pairs],
    )  # fmt: skip
    # With a search, each batch books what it moves once it knows what its containers hold.
    booked = (
      []
      if settings.search is not None
      else self._book(plans, settings.conditioning.excess if aspirate else 0.0, aspirate)
    )
    try:
      await self._run_liquid(
        operation, plans, settings, flow, offset,
        cutoff_velocity or self.default_cutoff_velocity,
        self.default_lls_sensitivity if lls_sensitivity is None else lls_sensitivity, start, end,
        booked,
      )  # fmt: skip
    except BaseException:
      for tracker in booked:
        tracker.rollback()
      raise
    for tracker in booked:
      tracker.commit()

  async def aspirate(
    self,
    containers: Sequence[Container],
    volumes: Sequence[float],
    use_channels: Optional[Sequence[int]] = None,
    offsets: Optional[Sequence[Coordinate]] = None,
    liquid_heights: Optional[Sequence[Optional[float]]] = None,
    lld_mode: Optional[Any] = None,
    flow_rates: Optional[Sequence[Optional[float]]] = None,
    *,
    height_from: Optional[HeightFrom] = None,
    follow_liquid: Optional[bool] = None,
    minimum_height: Optional[float] = None,
    z_speed: Optional[float] = None,
    approach_height: Optional[float] = None,
    settling_times: Optional[Sequence[float]] = None,
    blow_out_air_volumes: Optional[Sequence[float]] = None,
    pre_mixes: Optional[Sequence[Optional[Mix]]] = None,
    mix_heights: Optional[MixHeights] = None,
    transport_air_volumes: Optional[Sequence[float]] = None,
    conditioning: Optional[Conditioning] = None,
    tip_touch: Optional[TipTouch] = None,
    cutoff_velocity: Optional[float] = None,
    lls_sensitivity: Optional[int] = None,
    immersion_depths: Optional[Sequence[float]] = None,
    search_speed: Optional[float] = None,
    liquid_search: Optional[LiquidSearch] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> None:
    """Draw `volumes` (uL, one per channel) from `containers`, as Biomek's "S8 Pipetting" template
    does (see `driver/liquid.py`): one batch per set of containers the probes reach in one move
    (a shared container: the probes centred in it at the narrowest span). STAR's `Pipettes`
    signature; `techniques.aspirate_arguments(..., arm=pod)` gives the keywords a Biomek
    technique stands for (`liquid_height`, `flow_rate` as one value for every channel).

    Args:
      containers: one per channel.
      volumes: uL, one per channel.
      use_channels: 0-indexed from the back (channel 0 is probe 1); the first ones when None.
      offsets: added to the targets, mm; one for every channel (the probes share X).
      liquid_heights: mm from `height_from`, one per channel or one for all. Refused with
        `lld_mode` CAPACITIVE, whose search finds the surface.
      lld_mode: `LLDMode.OFF` (or None): the heights as given, from the liquid only where the
        containers' contents are tracked. `LLDMode.CAPACITIVE`: each batch searches for the
        liquid first, as Biomek's liquid-level sensing does (conductive tips only): the probes go
        to the search's start, then down at `search_speed` until each senses the liquid, at
        most to `minimum_height` above the bottom; the container's contents are set from what
        they find, and the operation goes on `immersion_depths` under it.
      flow_rates: uL/s; the pumps move together, so one rate for all.
      settling_times: STAR per-channel list (as ``Head96.aspirate`` ``settling_time``); one value for all probes.
      blow_out_air_volumes: STAR per-channel list; values must agree across probes.
      transport_air_volumes: STAR per-channel list; values must agree across probes.
      pre_mixes: STAR per-channel ``Mix``es (as ``Head96.aspirate`` ``pre_mix``), or None for all.
      height_from: as ``Head96.aspirate``.
      follow_liquid: as ``Head96.aspirate``.
      minimum_height: as ``Head96.aspirate``.
      z_speed: as ``Head96.aspirate``.
      approach_height: as ``Head96.aspirate``.
      conditioning: as ``Head96.aspirate``.
      tip_touch: as ``Head96.aspirate``.
      mix_heights: as ``Head96.aspirate``.
      cutoff_velocity: the pumps' cutoff velocity, uL/s (Biomek's technique; ``CV``).
      lls_sensitivity: liquid-level sensor sensitivity before each measured move (``SS``).
      immersion_depths: with sensing, how far under the surface found the tips go, mm; one for
        all. `default_immersion_depth` when None.
      search_speed: with sensing, how fast the probes search, mm/s. `default_search_speed` when
        None.
      liquid_search: with sensing, where the search starts, how often it searches and its
        tolerances (`LiquidSearch`); `default_liquid_search` (0 mm from the top, once) when None.
      minimum_traverse_height_start: as ``pick_up_tips``.
      minimum_traverse_height_end: as ``pick_up_tips``.

    Raises:
      ValueError: for channels, containers or heights that cannot be worked out, per-channel
        values that differ, or sensing with tips that are not conductive.
      ChannelizedError: with sensing, per channel (0-indexed), `TooLittleLiquidError` where its
        probe found no liquid after `liquid_search.retries` retries, or its container holds less
        than to aspirate. Nothing of that batch is drawn (earlier batches are), the probes lifted
        first as `minimum_traverse_height_end` leaves them; what to do next (search again,
        aspirate from the bottom with `lld_mode=OFF`, abort) is the caller's.
      RuntimeError: with sensing, a level not steady within `liquid_search.fail_tolerance` (the
        probes lifted first).
    """
    heights = self._heights(
      lld_mode, liquid_heights, height_from, immersion_depths, search_speed, liquid_search,
    )  # fmt: skip
    settings = self._settings(
      **heights, follow_liquid=follow_liquid, minimum_height=minimum_height, z_speed=z_speed,
      approach_height=approach_height, settling_time=_one("settling_times", settling_times),
      blow_out_air_volume=_one("blow_out_air_volumes", blow_out_air_volumes),
      transport_air_volume=_one("transport_air_volumes", transport_air_volumes),
      conditioning=conditioning, tip_touch=tip_touch,
    )  # fmt: skip
    settings = liquid.with_mix(settings, _one_mix("pre_mixes", pre_mixes), mix_heights)
    await self._liquid(
      "aspirate", containers, volumes, use_channels, offsets, flow_rates, settings,
      cutoff_velocity, lls_sensitivity, minimum_traverse_height_start, minimum_traverse_height_end,
    )  # fmt: skip

  async def dispense(
    self,
    containers: Sequence[Container],
    volumes: Sequence[float],
    use_channels: Optional[Sequence[int]] = None,
    offsets: Optional[Sequence[Coordinate]] = None,
    liquid_heights: Optional[Sequence[Optional[float]]] = None,
    lld_mode: Optional[Any] = None,
    flow_rates: Optional[Sequence[Optional[float]]] = None,
    *,
    height_from: Optional[HeightFrom] = None,
    follow_liquid: Optional[bool] = None,
    minimum_height: Optional[float] = None,
    z_speed: Optional[float] = None,
    approach_height: Optional[float] = None,
    settling_times: Optional[Sequence[float]] = None,
    post_mixes: Optional[Sequence[Optional[Mix]]] = None,
    mix_heights: Optional[MixHeights] = None,
    blow_out_air_volumes: Optional[Sequence[float]] = None,
    blow_out_delay: Optional[float] = None,
    tip_touch: Optional[TipTouch] = None,
    empty: bool = False,
    cutoff_velocity: Optional[float] = None,
    lls_sensitivity: Optional[int] = None,
    immersion_depths: Optional[Sequence[float]] = None,
    search_speed: Optional[float] = None,
    liquid_search: Optional[LiquidSearch] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> None:
    """Push `volumes` (uL, one per channel) into `containers`, as Biomek's "S8 Pipetting" template
    does; arguments as `aspirate` and `Head96.dispense` (`post_mixes` one `Mix` for every probe,
    as `pre_mixes`). The pumps stop at `SystemTrailingAirgap`. With `lld_mode` CAPACITIVE, each
    batch searches for the liquid first, as `aspirate` does, and dispenses `immersion_depths`
    under it.

    Raises:
      ValueError: for channels, containers or heights that cannot be worked out, more than a tip
        holds, per-channel values that differ, or sensing with tips that are not conductive.
      ChannelizedError: with sensing, per channel (0-indexed), `TooLittleLiquidError` where its
        probe found no liquid after `liquid_search.retries` retries, or `TooLittleVolumeError`
        where the dispense would overfill its container. Nothing of that batch is dispensed
        (earlier batches are), the probes lifted first as `minimum_traverse_height_end` leaves
        them; what to do next is the caller's.
      RuntimeError: with sensing, a level not steady within `liquid_search.fail_tolerance` (the
        probes lifted first).
    """
    heights = self._heights(
      lld_mode, liquid_heights, height_from, immersion_depths, search_speed, liquid_search,
    )  # fmt: skip
    settings = self._settings(
      **heights, follow_liquid=follow_liquid, minimum_height=minimum_height, z_speed=z_speed,
      approach_height=approach_height, settling_time=_one("settling_times", settling_times),
      blow_out_air_volume=_one("blow_out_air_volumes", blow_out_air_volumes),
      blow_out_delay=blow_out_delay, tip_touch=tip_touch, empty=empty,
    )  # fmt: skip
    settings = liquid.with_mix(settings, _one_mix("post_mixes", post_mixes), mix_heights)
    await self._liquid(
      "dispense", containers, volumes, use_channels, offsets, flow_rates, settings,
      cutoff_velocity, lls_sensitivity, minimum_traverse_height_start, minimum_traverse_height_end,
    )  # fmt: skip

  def _heights(
    self,
    lld_mode: Any,
    liquid_heights: Optional[Sequence[Optional[float]]],
    height_from: Optional[HeightFrom],
    immersion_depths: Optional[Sequence[float]],
    search_speed: Optional[float],
    liquid_search: Optional[LiquidSearch],
  ) -> Dict[str, Any]:
    """The template's height settings: as given without sensing; with it, `immersion_depths`
    under the surface the search finds, and the search."""
    searching = (immersion_depths, search_speed, liquid_search)
    if not _senses(self, lld_mode):
      if any(v is not None for v in searching):
        raise ValueError(
          f"{self}: immersion_depths, search_speed and liquid_search go with "
          "lld_mode=LLDMode.CAPACITIVE"
        )
      return {"liquid_height": _one("liquid_heights", liquid_heights), "height_from": height_from}
    if any(h is not None for h in liquid_heights or []):
      raise ValueError(
        f"{self}: liquid_heights with lld_mode CAPACITIVE: the search finds the surface; give "
        "immersion_depths"
      )
    if height_from not in (None, "liquid"):
      raise ValueError(
        f"{self}: with lld_mode CAPACITIVE the heights are from the liquid, not {height_from}"
      )
    how = self.default_liquid_search if liquid_search is None else liquid_search
    if how.start_from not in ("top", "bottom"):
      raise ValueError(
        f"{self}: the search starts from the top or the bottom, not {how.start_from}"
      )
    if how.repeats < 1:
      raise ValueError(f"{self}: a search is made at least once, not {how.repeats} times")
    if how.retries < 0:
      raise ValueError(f"{self}: a search is retried 0 or more times, not {how.retries}")
    immersion = _one("immersion_depths", immersion_depths)
    speed = self.default_search_speed if search_speed is None else search_speed
    search = liquid.Search(
      start_height=how.start_height,
      start_from=how.start_from,
      speed=rate_to_field(self._pod, "Z1", speed),
      repeats=how.repeats,
      accept_tolerance=how.accept_tolerance,
      fail_tolerance=how.fail_tolerance,
      move_to_start=how.move_to_start,
      retries=how.retries,
    )
    depth = self.default_immersion_depth if immersion is None else immersion
    return {"liquid_height": -depth, "height_from": "liquid", "search": search}

  async def probe_liquid_heights(
    self,
    containers: Sequence[Container],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    lld_mode: Optional[Any] = None,
    search_speed: Optional[float] = None,
    n_replicates: int = 1,
    *,
    liquid_search: Optional[LiquidSearch] = None,
    z_speed: Optional[float] = None,
    minimum_height: Optional[float] = None,
    lls_sensitivity: Optional[int] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> List[float]:
    """Find the liquid's surface in each container with a probe's conductive tip, and say how high
    it stands (STAR's `probe_liquid_heights`). Containers are batched as `aspirate` batches them;
    each batch's probes go to 1 mm above their containers, search as `aspirate(lld_mode=
    LLDMode.CAPACITIVE)` does, `n_replicates` times, and rise to 1 mm above them again. Nothing is
    drawn and the containers' trackers are left as they are.

    Args:
      containers: one per channel.
      use_channels: 0-indexed from the back (channel 0 is probe 1); the first ones when None.
      offsets: added to the targets, mm; one for every channel (the probes share X).
      lld_mode: `LLDMode.CAPACITIVE` (the one the Span-8 has) or None for it.
      search_speed: mm/s. `default_search_speed` when None.
      n_replicates: how many times each container is searched; the heights are averaged.
      liquid_search: where each search starts, and Biomek's repeated searching (`LiquidSearch`;
        each of the `n_replicates` rounds searches so); `default_liquid_search` when None.
      z_speed: of the move to the search's start and of the rise, mm/s; `default_z_speed` when
        None.
      minimum_height: how low the search may go, mm above the cavity bottom; 0 when None.
      lls_sensitivity: the sensors' sensitivity (``SS``); `default_lls_sensitivity` when None.
      minimum_traverse_height_start: as ``pick_up_tips``.
      minimum_traverse_height_end: as ``pick_up_tips``.

    Returns:
      How high the liquid stands above each container's cavity bottom, mm, in the order given;
      0.0 where none was found.

    Raises:
      ValueError: for an argument out of range, a channel without a conductive tip, or a
        container without a height <-> volume function.
      RuntimeError: if liquid was found in some rounds and not in others, or a level is not
        steady within `liquid_search.fail_tolerance` (the probes lifted first, as
        `minimum_traverse_height_end` leaves them).
    """
    if lld_mode is not None and not _senses(self, lld_mode):
      raise ValueError(f"{self}: a liquid search is LLDMode.CAPACITIVE, not OFF")
    if n_replicates < 1:
      raise ValueError(f"n_replicates must be at least 1, is {n_replicates}")
    heights = self._heights(LLDMode.CAPACITIVE, None, None, None, search_speed, liquid_search)
    settings = self._settings(z_speed=z_speed, minimum_height=minimum_height, **heights)
    offset_set = {(o.x, o.y, o.z) for o in (offsets or [])}
    if len(offset_set) > 1:
      raise ValueError(f"{self}: the probes move together in X: one offset, please")
    offset = (offsets or [Coordinate.zero()])[0]
    channels = list(range(len(containers))) if use_channels is None else list(use_channels)
    plans = self.plan_liquid(
      "aspirate", containers, [0.0] * len(containers), channels, settings, self.default_flow_rate
    )
    sensitivity = self.default_lls_sensitivity if lls_sensitivity is None else lls_sensitivity
    pod = self._pod
    end = minimum_traverse_height_end
    found: Dict[str, float] = {}
    for i, plan in enumerate(plans):
      await self._travel(plan.x, plan.y, plan.span, minimum_traverse_height_start)
      with pod.working_at(*(c for _, c in plan.pairs)):
        d: Dict[str, float] = {}
        await self._send_moves(self.moves(plan, offset, d), sensitivity, d)
        try:
          rounds = [await self._sense(plan, sensitivity) for _ in range(n_replicates)]
          for c in plan.channels:
            seen = [r[c.name] for r in rounds]
            if any(h is None for h in seen) and not all(h is None for h in seen):
              raise RuntimeError(
                f"{self}: probe {c.name[1:]} found liquid in some rounds and not in others"
              )
            found[c.name] = 0.0 if seen[0] is None else sum(seen) / len(seen)  # type: ignore[arg-type]
        except BaseException:  # left where a finished probing would leave them
          await pod._lift_channels(None if end is None else end / 10)
          raise
        await self._rise_out(plan, settings)
        if i == len(plans) - 1:
          await pod._lift_channels(None if end is None else end / 10)
    return [found[f"Z{self._probe(channel)}"] for channel in channels]

  async def probe_liquid_volumes(
    self,
    containers: Sequence[Container],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    lld_mode: Optional[Any] = None,
    search_speed: Optional[float] = None,
    n_replicates: int = 1,
    **kwargs: Any,
  ) -> List[float]:
    """Find the liquid in each container as `probe_liquid_heights` does, and say how much there is,
    uL, through each container's height <-> volume function (STAR's `probe_liquid_volumes`; Biomek
    logs the same as "LLS" lines).

    Raises:
      As `probe_liquid_heights`.
    """
    heights = await self.probe_liquid_heights(
      containers, use_channels, offsets, lld_mode, search_speed, n_replicates, **kwargs
    )
    return [
      0.0 if h <= 0 else container.compute_volume_from_height(h)
      for container, h in zip(containers, heights)
    ]


def _one(name: str, values: Optional[Sequence[Optional[float]]]) -> Optional[float]:
  """The one value a per-channel argument (STAR's lists) gives every channel: the template applies
  one value to all probes (one height measured the same way, one wait, one air volume)."""
  given = {v for v in (values or []) if v is not None}
  if len(given) > 1:
    raise ValueError(f"{name}: one value for all channels, please (got {sorted(given)})")
  return given.pop() if given else None


def _one_mix(name: str, mixes: Optional[Sequence[Optional[Mix]]]) -> Optional[Mix]:
  """The one mix a per-channel list (STAR's `pre_mixes` / `post_mixes`) gives every probe: the
  template mixes with all of them alike, so a mix on some channels only, or mixes that differ, are
  refused."""
  given = set(mixes or [])
  if len(given) > 1:
    raise ValueError(f"{name}: one mix for all channels, or None for all, please (got {given})")
  return given.pop() if given else None


def _senses(pipettes: Pipettes, lld_mode: Any) -> bool:
  """Whether `lld_mode` (`LLDMode`, or STAR's of the same name) asks for a search."""
  name = getattr(lld_mode, "name", lld_mode)
  if lld_mode is None or name == "OFF":
    return False
  if name == "CAPACITIVE":
    return True
  raise ValueError(
    f"{pipettes}: a Span-8 senses liquid by capacitance (LLDMode.CAPACITIVE), not {name}"
  )
