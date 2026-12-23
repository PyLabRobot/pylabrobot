"""The 96-channel arm."""

import asyncio
from contextlib import asynccontextmanager, suppress
from typing import (
  TYPE_CHECKING,
  AsyncIterator,
  Dict,
  FrozenSet,
  List,
  Optional,
  Sequence,
  Tuple,
  Union,
)

from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.resource_holder import ResourceHolder
from pylabrobot.resources.tecan.plates import TecanPlate
from pylabrobot.resources.tecan.tip_creators import TecanTip
from pylabrobot.resources.tecan.tip_racks import TecanTipRack
from pylabrobot.tecan.evo.driver.configuration import (
  MCA96Configuration,
  MCA96Settings,
  increments_to_mm,
  mm_to_increments,
)
from pylabrobot.tecan.evo.driver.errors import EVOPlateNotGrippedError
from pylabrobot.tecan.evo.driver.features.arm import Arm

if TYPE_CHECKING:
  from pylabrobot.tecan.evo.driver.master import EVODriver


class MCA96(Arm):
  """A 96-channel arm.

  Positions are of the arm's own axes: x along the rail, y towards the front, and z upwards from the
  lowest position to `configuration.z_max`, raised.
  """

  _initialized_codes: FrozenSet[int] = frozenset({0, 25})

  # Where in y the arm parks, in mm.
  park_y = 100.0

  # The plunger's position with nothing drawn, and the ramps and speed it goes there with, in steps,
  # steps/s2 and steps/s.
  _plunger_ready = 50000
  _plunger_ready_speed = (1152000, 80000, 3200000)

  # Plunger steps per uL, and how far off a position the plunger may read at rest, in steps.
  _steps_per_ul = 200
  _plunger_tolerance = 10

  # How far the gripper opens over a tip rack and over a plate, in mm.
  _gripper_over_tips = 90.0
  _gripper_over_plate = 95.0

  # How far below a plate's top the tips of the fingers grip it, and how far below the channels' ends
  # they are, in mm.
  _finger_depth = 10.0
  _finger_length = 26.6

  # How much narrower than the plate the gripper closes to find it, in mm: walls are narrower than
  # the foot. And the speed, in mm/s, and force, in PWM units, it closes with.
  _grip_margin = 10.5
  _grip_speed = 10.0
  _grip_pwm = 75

  # How far above the height it was gripped at a plate is let go, in mm.
  _release_height = 0.2

  # The most force a tip pickup may use, in percent, and how far above a rack's start height tips are
  # let go and how far the arm then moves to each side, so that none stays on, in mm.
  _pick_up_force = 90
  _drop_height = 11.0
  _drop_wiggle = 1.0

  # How long tips hang still above a rack before they are lowered into it, in seconds.
  _settling_time = 1.0

  def __init__(
    self,
    driver: "EVODriver",
    configuration: MCA96Configuration,
    settings: Optional[MCA96Settings] = None,
  ):
    """
    Args:
      driver: the driver the arm is reached through.
      configuration: what the arm reported about itself.
      settings: what it does not report. Moving to resources needs them.
    """
    super().__init__(driver, configuration)
    self._configuration = configuration
    self.settings = settings
    self._tips: Dict[int, TecanTip] = {}
    self._held: Optional[Resource] = None

  @property
  def configuration(self) -> MCA96Configuration:
    """What the arm reported about itself at discovery."""
    return self._configuration

  def _drive_states(self, states: str) -> str:
    """Leave out the gripper drive, the fourth, of an arm without one."""
    if self._configuration.gripper_max is None:
      return states[:3] + states[4:]
    return states

  # -- reading ------------------------------------------------------------------------------

  async def fw_request_x(self) -> int:
    """Where the arm is on the rail, in the firmware's tenths of a millimetre."""
    return (await self._request("RPA", 0, count=3))[0]

  async def request_y_position(self) -> float:
    """Where the arm is in y, in mm."""
    return increments_to_mm((await self._request("RPA", 0, count=3))[1])

  async def request_z_position(self) -> float:
    """How high the arm is, in mm."""
    return increments_to_mm((await self._request("RPA", 0, count=3))[2])

  # -- moving -------------------------------------------------------------------------------

  async def fw_move_x(self, x: int) -> None:
    """Move the arm along the rail alone, whatever is in its way."""
    await self._send("PAA", [x])

  async def _request_x_speed(self) -> List[int]:
    """The speeds in x and y."""
    return (await self._request("RPA", 2, count=2))[:2]

  async def _set_x_speed(self, registers: Sequence[int]) -> None:
    """Write the speeds in x and y."""
    await self._send("SPA", [2, *registers])

  def _limited_x_speed(self, registers: Sequence[int], speed: int) -> List[int]:
    """The registers with both speeds no higher than `speed`."""
    return [min(register, speed) for register in registers]

  async def move_to_safe_z(self) -> None:
    """Raise the arm all the way, if it is lower."""
    if await self.request_z_position() < self._configuration.z_max - self.safe_z_tolerance:
      await self.move_to_z_position(self._configuration.z_max)

  async def move_to_z_position(self, z: float) -> None:
    """Move the arm up or down.

    Args:
      z: where to, in mm.

    Raises:
      ValueError: If the height is out of range.
    """
    self._check_range("z", z, (0.0, self._configuration.z_max))
    await self._send("PAA", [None, None, mm_to_increments(z)])

  def _check_y(self, y: float) -> None:
    """Refuse a y the arm does not reach."""
    if y > self._configuration.y_max:
      raise ValueError(f"y must be at most {self._configuration.y_max}, got {y}")

  async def _travel(self, x: float, y: float) -> None:
    """Raise the arm and move it over a place. The rail must be clear."""
    await self.move_to_safe_z()
    await self._send("PAA", [mm_to_increments(x), mm_to_increments(y)])

  @asynccontextmanager
  async def _smooth_motion(self) -> AsyncIterator[None]:
    """Move in the mode that keeps tips and plates from swinging, and leave it afterwards."""
    await self._send("SSM", [1])
    try:
      yield
    except BaseException:
      with suppress(Exception):
        await self._send("SSM", [0])
      raise
    await self._send("SSM", [0])

  async def move_to(self, x: float, y: float) -> None:
    """Raise the arm and move it over a place.

    Args:
      x: along the rail, in mm.
      y: in mm.

    Raises:
      ValueError: If a position is out of range. Nothing has moved.
    """
    self._check_y(y)
    async with self._driver.x_axis.path(self, x):
      await self._travel(x, y)

  # -- where resources are --------------------------------------------------------------------

  def _require_settings(self) -> MCA96Settings:
    """The settings, for a move that is placed from the deck."""
    if self.settings is None:
      raise RuntimeError("moving the MCA96 to a resource needs its MCA96Settings")
    return self.settings

  def get_position_over(
    self, resource: Union[TecanPlate, TecanTipRack], offset: Coordinate = Coordinate.zero()
  ) -> Tuple[float, float]:
    """Where the arm stands with its channels over a resource.

    Args:
      resource: a tip rack or plate of 96, which gets channel A1 over its A1, or a trough, over which
        the channels are centred.
      offset: how far from there, in mm along the axes of the deck.

    Returns:
      The arm's x and y, in mm.

    Raises:
      ValueError: If the resource has neither 1 nor 96 positions.
    """
    origin_x, origin_y, _ = self._require_settings().deck_origin
    deck = self._driver.require_deck()
    if resource.num_items not in (1, 96):
      raise ValueError(f"{resource.name} has {resource.num_items} positions, not 1 or 96")
    first = resource.get_item(0)
    a1 = first.get_location_wrt(deck, x="c", y="c", z="b") + offset
    if resource.num_items == 1:
      a1 += Coordinate(-5.5 * 9.0, 3.5 * 9.0, 0)
    return round(a1.x - 100 + origin_x, 1), round(345 - a1.y + origin_y, 1)

  def _get_z(self, resource: Union[TecanPlate, TecanTipRack], height: float) -> float:
    """The arm's z, in mm, with the ends of its channels or tips at a Tecan labware height."""
    origin_z = self._require_settings().deck_origin[2]
    site = resource.get_location_wrt(self._driver.require_deck()).z
    tip = next(iter(self._tips.values())).get_size_z() if self._tips else 0.0
    z = round(origin_z + site - height / 10 + tip, 1)
    self._check_range("z", z, (0.0, self._configuration.z_max))
    return z

  async def move_to_resource(
    self, resource: Union[TecanPlate, TecanTipRack], offset: Coordinate = Coordinate.zero()
  ) -> None:
    """Raise the arm and move it over a resource.

    Args:
      resource: as for `get_position_over`.
      offset: as for `get_position_over`.
    """
    await self.move_to(*self.get_position_over(resource, offset))

  # -- the plunger --------------------------------------------------------------------------

  async def request_plunger_position(self) -> int:
    """Where the plunger is, in steps: `_plunger_ready` with nothing drawn, 0 with the most."""
    return -(await self._request("T40RDP", 4))[0] - 1000

  async def move_plunger(self, volume: float, flow_rate: float) -> None:
    """Draw into, or push out of, every channel, where the arm stands.

    Args:
      volume: in uL per channel. Positive draws, negative pushes out.
      flow_rate: in uL/s per channel.

    Raises:
      ValueError: If the plunger cannot travel that far, or the flow rate is not supported.
    """
    if not 0 < flow_rate <= 400:
      raise ValueError(f"flow_rate must be above 0 and at most 400 uL/s, got {flow_rate}")
    steps = -round(volume * self._steps_per_ul)
    position = await self.request_plunger_position()
    if not 0 <= position + steps <= self._plunger_ready + self._plunger_tolerance:
      raise ValueError(f"the plunger cannot move {volume} uL from {position} steps")
    await self._send("SLP", [1152000, round(flow_rate * self._steps_per_ul), 3200000])
    await self._send("PPR", [steps])

  async def empty_plunger(self) -> None:
    """Push everything out."""
    await self._send("SLP", list(self._plunger_ready_speed))
    await self._send("PPA", [self._plunger_ready])

  # -- tips and liquid ------------------------------------------------------------------------

  @property
  def has_tips(self) -> bool:
    """Whether tips were picked up and not dropped since."""
    return len(self._tips) > 0

  def _require_empty_gripper(self) -> None:
    """Refuse what opens the gripper while it holds a plate."""
    if self._held is not None:
      raise RuntimeError(f"the MCA96 holds {self._held.name}")

  async def _open_gripper(self, width: float) -> None:
    """Open the plate gripper clear of the labware, on an arm that has one."""
    if self._configuration.gripper_max is not None:
      await self._send("PAA", [None, None, None, mm_to_increments(width)])

  async def _approach(
    self, x: float, y: float, z: float, gripper: Optional[float], settling_time: float = 0.0
  ) -> None:
    """Move over a place and down to a height, smoothly. The rail must be clear.

    Args:
      x: along the rail, in mm.
      y: in mm.
      z: the height, in mm.
      gripper: how far to open the plate gripper before going down, in mm. None leaves it.
      settling_time: how long to stand still above the place first, in seconds.
    """
    async with self._smooth_motion():
      await self._travel(x, y)
      if gripper is not None:
        await self._open_gripper(gripper)
      await asyncio.sleep(settling_time)
      await self.move_to_z_position(z)

  async def pick_up_tips(
    self, tip_rack: TecanTipRack, offset: Coordinate = Coordinate.zero()
  ) -> None:
    """Pick up all 96 tips of a rack.

    Args:
      tip_rack: a full rack.
      offset: how far from its middle, in mm.

    Raises:
      RuntimeError: If the arm already has tips.
      ValueError: If the rack is not full of Tecan tips.
      EVOTipNotFetchedError: If the firmware does not find the tips. The arm stays down, and moves
        along the rail are refused until `XAxis.acknowledge_fault`.
    """
    self._require_empty_gripper()
    if self.has_tips:
      raise RuntimeError("the MCA96 already has tips")
    spots = tip_rack.get_all_items()
    tips = {i: spot.tip for i, spot in enumerate(spots) if isinstance(spot.tip, TecanTip)}
    if len(tips) != 96:
      raise ValueError(f"{tip_rack.name} holds {len(tips)} Tecan tips, not 96")
    start, end = self._get_z(tip_rack, tip_rack.z_start), self._get_z(tip_rack, tip_rack.z_max)
    x, y = self.get_position_over(tip_rack, offset)
    self._check_y(y)
    top = mm_to_increments(self._configuration.z_max)
    async with self._driver.x_axis.path(self, x):
      await self.empty_plunger()
      await self._approach(x, y, start, self._gripper_over_tips)
      await self._send("SLP", list(self._plunger_ready_speed))
      await self._send(
        "ATF", [mm_to_increments(start), mm_to_increments(end), top, 0, self._pick_up_force]
      )
      for i, spot in enumerate(spots):
        spot.unassign_tip()
        self._tips[i] = tips[i]  # type: ignore[assignment]

  async def drop_tips(self, tip_rack: TecanTipRack, offset: Coordinate = Coordinate.zero()) -> None:
    """Put the tips into an empty rack, and wiggle so that none stays on the arm.

    Liquid left in them is not pushed out first.

    Args:
      tip_rack: an empty rack.
      offset: how far from its middle, in mm.

    Raises:
      RuntimeError: If the arm has no tips.
      ValueError: If the rack holds tips.
    """
    self._require_empty_gripper()
    if not self.has_tips:
      raise RuntimeError("the MCA96 has no tips")
    spots = tip_rack.get_all_items()
    if len(spots) != 96 or any(spot.tip is not None for spot in spots):
      raise ValueError(f"{tip_rack.name} is not an empty rack of 96")
    tips, self._tips = self._tips, {}
    try:
      z = self._get_z(tip_rack, tip_rack.z_start)
    finally:
      self._tips = tips
    x, y = self.get_position_over(tip_rack, offset)
    wiggle = self._drop_wiggle
    self._check_y(y + wiggle)
    above = round(z + self._drop_height, 1)
    async with self._driver.x_axis.path(self, x):
      await self._approach(x, y, above, self._gripper_over_tips, self._settling_time)
      await self._send("SLP", list(self._plunger_ready_speed))
      await self._send("ATD")
      self._tips = {}
      for i, spot in enumerate(spots):
        spot.assign_tip(tips[i])
      for dx, dy in ((1, 0), (1, 1), (-1, 1), (-1, -1), (1, -1), (0, 0)):
        await self._send(
          "PAA", [mm_to_increments(x + dx * wiggle), mm_to_increments(y + dy * wiggle), None]
        )
      await self.move_to_safe_z()
      await self.empty_plunger()

  async def mix(
    self,
    plate: TecanPlate,
    volume: float,
    repetitions: int,
    liquid_height: float = 0.0,
    aspirate_flow_rate: float = 50.0,
    dispense_flow_rate: float = 400.0,
    leading_air_volume: float = 20.0,
    offset: Coordinate = Coordinate.zero(),
  ) -> None:
    """Draw and push out liquid again and again without leaving it, then raise the arm.

    The leading air is drawn above the plate, and pushed out again there afterwards.

    Args:
      plate: a plate of 96 or a trough.
      volume: in uL per channel and stroke.
      repetitions: how many times to draw and push out.
      liquid_height: how high above the plate's lowest pipetting height the tips stand, in mm.
      aspirate_flow_rate: in uL/s.
      dispense_flow_rate: in uL/s.
      leading_air_volume: air drawn first, so that all liquid leaves the tips, in uL.
      offset: how far from the middle, in mm.

    Raises:
      RuntimeError: If the arm has no tips.
      ValueError: If the strokes do not fit the tips.
    """
    self._require_empty_gripper()
    if not self.has_tips:
      raise RuntimeError("the MCA96 has no tips")
    capacity = min(tip.maximal_volume for tip in self._tips.values())
    if repetitions < 1 or volume <= 0 or leading_air_volume < 0 or liquid_height < 0:
      raise ValueError("volume and repetitions must be positive, air and height not negative")
    if volume + leading_air_volume > capacity:
      raise ValueError(f"{volume} uL and the leading air do not fit tips of {capacity} uL")
    z = self._get_z(plate, plate.z_max - 10 * liquid_height)
    x, y = self.get_position_over(plate, offset)
    self._check_y(y)
    async with self._driver.x_axis.path(self, x):
      async with self._smooth_motion():
        await self._travel(x, y)
      await self._open_gripper(self._gripper_over_plate)
      if leading_air_volume > 0:
        await self.move_plunger(leading_air_volume, aspirate_flow_rate)
      await self.move_to_z_position(z)
      for _ in range(repetitions):
        await self.move_plunger(volume, aspirate_flow_rate)
        await self.move_plunger(-volume, dispense_flow_rate)
      async with self._smooth_motion():
        await self.move_to_safe_z()
      await self.empty_plunger()

  # -- plates -------------------------------------------------------------------------------

  @property
  def held_resource(self) -> Optional[Resource]:
    """What the plate gripper holds, or None."""
    return self._held

  async def request_gripper_width(self) -> float:
    """How far apart the gripper's fingers are, in mm.

    Raises:
      RuntimeError: If the arm has no gripper.
    """
    if self._configuration.gripper_max is None:
      raise RuntimeError("this MCA96 has no plate gripper")
    return increments_to_mm((await self._request("RPA", 0, count=4))[3])

  def get_grip_position(
    self,
    resource: Resource,
    site: Optional[ResourceHolder] = None,
    offset: Coordinate = Coordinate.zero(),
  ) -> Tuple[float, float, float]:
    """Where the arm stands when its fingers grip a plate.

    Args:
      resource: the plate, not turned.
      site: where the plate would stand, when that is not where it stands now.
      offset: how far from there, in mm along the axes of the deck.

    Returns:
      The arm's x, y and z, in mm.

    Raises:
      RuntimeError: If the arm has no gripper, or it is not calibrated.
      ValueError: If the arm does not reach there.
    """
    settings, limits = self._require_settings(), self._configuration
    if limits.gripper_max is None:
      raise RuntimeError("this MCA96 has no plate gripper")
    if settings.gripper_offset is None:
      raise RuntimeError("gripping needs the gripper_offset of the MCA96Settings")
    size = Coordinate(
      resource.get_absolute_size_x(), resource.get_absolute_size_y(), resource.get_absolute_size_z()
    )
    corner = (resource if site is None else site).get_location_wrt(self._driver.require_deck())
    centre = corner + Coordinate(size.x / 2, size.y / 2, 0) + offset
    x = centre.x - 5.5 * 9 - 100 + settings.deck_origin[0] + settings.gripper_offset[0]
    y = 345 - (centre.y + 3.5 * 9) + settings.deck_origin[1] + settings.gripper_offset[1]
    z = centre.z + size.z - self._finger_depth + self._finger_length
    self._check_range("x", x, (0.0, limits.x_max))
    self._check_y(y)
    self._check_range("z", z, (0.0, limits.z_max))
    return round(x, 1), round(y, 1), round(z, 1)

  async def pick_up_resource(
    self, resource: Resource, offset: Coordinate = Coordinate.zero()
  ) -> None:
    """Grip a plate and raise it.

    Args:
      resource: the plate.
      offset: how far from its middle to grip, in mm along the axes of the deck.

    Raises:
      RuntimeError: If the arm has tips, no calibrated gripper, or already holds something.
      ValueError: If the plate is out of reach. Nothing has moved.
      EVOPlateNotGrippedError: If there was no plate. The arm is raised again, its gripper open.
    """
    self._require_empty_gripper()
    if self.has_tips:
      raise RuntimeError("the MCA96 has tips; they would hit the plate")
    x, y, z = self.get_grip_position(resource, offset=offset)
    target = resource.get_absolute_size_y() - self._grip_margin
    missing: Optional[EVOPlateNotGrippedError] = None
    async with self._driver.x_axis.path(self, x):
      await self._approach(x, y, z, self._gripper_over_plate)
      try:
        await self._send(
          "AGR", [mm_to_increments(target), mm_to_increments(self._grip_speed), self._grip_pwm]
        )
        self._held = resource
      except EVOPlateNotGrippedError as error:
        missing = error
        await self._open_gripper(self._gripper_over_plate)
      await self.move_to_safe_z()
    if missing is not None:
      raise missing

  async def drop_resource(
    self, destination: ResourceHolder, offset: Coordinate = Coordinate.zero()
  ) -> None:
    """Put the held plate on a site, let it go, assign it there and raise the arm.

    Args:
      destination: the empty site.
      offset: how far from its place to put the plate, in mm along the axes of the deck.

    Raises:
      RuntimeError: If the gripper holds nothing.
      ValueError: If the site is taken, or out of reach. Nothing has moved.
    """
    if self._held is None:
      raise RuntimeError("the MCA96 holds no plate")
    resource = self._held
    if any(child is not resource for child in destination.children):
      raise ValueError(f"{destination.name} is taken")
    x, y, z = self.get_grip_position(resource, destination, offset)
    async with self._driver.x_axis.path(self, x):
      await self._approach(x, y, round(z + self._release_height, 1), None)
      await self._open_gripper(self._gripper_over_plate)
      self._held = None
      if resource.parent is not destination:
        resource.unassign()
        destination.assign_child_resource(resource)
      await self.move_to_safe_z()

  # -- initializing -------------------------------------------------------------------------

  async def initialize_plunger(self) -> None:
    """Initialize the plunger, which the arm's own initialization leaves out.

    Raises:
      RuntimeError: If the arm is not raised.
    """
    self._require_empty_gripper()
    z = await self.request_z_position()
    if z < self._configuration.z_max - self.safe_z_tolerance:
      raise RuntimeError(f"{self.module} is at {z} mm; raise it before initializing the plunger")
    gripper: Optional[float] = self._configuration.gripper_max
    if gripper is not None:
      await self._send("PAA", [None, None, None, mm_to_increments(gripper)])
    await self._send("PID", read_timeout=self._driver.initialization_timeout)
    await self._send("ASH", [0])
    await self._send("ASH", [0])
    await self.empty_plunger()
