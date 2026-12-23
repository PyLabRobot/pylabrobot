"""The plate handling arm."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, FrozenSet, List, Optional, Sequence, Tuple

from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.resource_holder import ResourceHolder
from pylabrobot.resources.tecan.plate_carriers import TecanPlateCarrier
from pylabrobot.tecan.evo.driver.configuration import (
  RoMaConfiguration,
  increments_to_mm,
  mm_to_increments,
)
from pylabrobot.tecan.evo.driver.features.arm import Arm

if TYPE_CHECKING:
  from pylabrobot.tecan.evo.driver.master import EVODriver


@dataclass(frozen=True)
class RoMaPosition:
  """A place of the RoMa on its own axes: mm, and degrees for the rotation."""

  x: float
  y: float
  z: float
  rotation: float = 90.0


@dataclass(frozen=True)
class _Vector:
  """One stop of a path, and how close to it the arm turns to the next."""

  position: RoMaPosition
  window: int = 0


@dataclass(frozen=True)
class _Site:
  """Where the gripper is over a carrier site: clear of it, travelling into it, and around a plate."""

  safe: RoMaPosition
  travel: RoMaPosition
  end: RoMaPosition


class RoMa(Arm):
  """A plate handling arm.

  Positions are of the arm's own axes: x along the rail, y towards the front, z upwards.
  """

  _initialized_codes: FrozenSet[int] = frozenset({0, 9})

  # How high the arm travels, and where it parks, in mm and degrees.
  safe_z = 246.4
  park_y = 200.0
  park_rotation = 180.0

  # How high a plate is carried between the approach and its site, in mm.
  travel_z = 68.7
  # How far the gripper opens around a plate, and how much narrower than the plate it closes, in mm.
  open_width = 90.0
  grip_margin = 10.0
  # How deep the site is that a carrier's `roma_y` is given for, in mm.
  _site_size_y = 85.5
  # How fast the gripper closes, in mm/s, and the limit of its drive's pulse width modulation.
  grip_speed = 10.0
  _grip_pwm = 75

  # Speed and acceleration in y (tenths of mm) and of the rotation (tenths of degrees), without and
  # with a plate, and the speed in z.
  _fast_y = (5000, 1500)
  _slow_y = (3500, 1000)
  _fast_rotation = (5000, 1500)
  _slow_rotation = (2000, 600)
  _fast_z = 1300

  # The window classes paths use: how far from a stop, in tenths of mm and degrees, the arm turns to
  # the next, as (x, y, z, rotation, gripper).
  _windows = {1: (0, 0, 0, 135, 0), 2: (0, 0, 0, 53, 0), 3: (0, 0, 0, 55, 0), 4: (45, 0, 0, 0, 0)}

  def __init__(self, driver: "EVODriver", configuration: RoMaConfiguration):
    """
    Args:
      driver: the driver the arm is reached through.
      configuration: what the arm reported about itself.
    """
    super().__init__(driver, configuration)
    self._configuration = configuration
    self._held: Optional[Tuple[Resource, _Site]] = None

  @property
  def configuration(self) -> RoMaConfiguration:
    """What the arm reported about itself at discovery."""
    return self._configuration

  @property
  def held_resource(self) -> Optional[Resource]:
    """What the gripper holds, or None."""
    return None if self._held is None else self._held[0]

  # -- reading ------------------------------------------------------------------------------

  async def fw_request_x(self) -> int:
    """Where the arm is on the rail, in the firmware's tenths of a millimetre."""
    return (await self._request("RPX", 0))[0]

  async def request_position(self) -> RoMaPosition:
    """Where the arm is."""
    x, y, z, rotation = [
      increments_to_mm((await self._request(command, 0))[0])
      for command in ("RPX", "RPY", "RPZ", "RPR")
    ]
    return RoMaPosition(x, y, z, rotation)

  async def request_gripper_width(self) -> float:
    """How far the gripper is open, in mm."""
    return increments_to_mm((await self._request("RPG", 0))[0])

  # -- moving -------------------------------------------------------------------------------

  async def fw_move_x(self, x: int) -> None:
    """Move the arm along the rail alone, whatever is in its way."""
    await self._send("PAX", [x])

  async def _request_x_speed(self) -> List[int]:
    """The speed and acceleration along the rail."""
    return [(await self._request("RPX", 2))[0], (await self._request("RPX", 1))[0]]

  async def _set_x_speed(self, registers: Sequence[int]) -> None:
    """Write the speed and acceleration along the rail."""
    await self._send("SFX", list(registers))

  async def move_to_safe_z(self) -> None:
    """Raise the arm to the height it travels at, if it is lower."""
    if increments_to_mm((await self._request("RPZ", 0))[0]) < self.safe_z - self.safe_z_tolerance:
      await self._send("PAZ", [mm_to_increments(self.safe_z)])

  def _check_position(self, position: RoMaPosition) -> None:
    """Refuse a position the arm does not reach. `XAxis` checks x."""
    self._check_range("y", position.y, (0.0, self._configuration.y_max))
    self._check_range("z", position.z, (0.0, self._configuration.z_max))
    self._check_range("rotation", position.rotation, (0.0, self._configuration.rotation_max))

  async def _run_path(self, vectors: Sequence[_Vector]) -> None:
    """Drive through positions. The rail must be clear to all of them."""
    classes = self._configuration.has_window_classes
    if classes:
      for window in sorted({v.window for v in vectors if v.window != 0}):
        await self._send("STW", [window, *self._windows[window]])
    for number, vector in enumerate(vectors, start=1):
      p = vector.position
      params: List[Optional[int]] = [
        number,
        *(mm_to_increments(value) for value in (p.x, p.y, p.z, p.rotation)),
        None,
        1,
      ]
      await self._send("SAA", params + [0, vector.window] if classes else params)
    await self._send("AAC" if classes else "AAA")

  async def move_to(self, position: RoMaPosition) -> None:
    """Move all axes to a position together. The way there is not checked for labware.

    Args:
      position: where to.

    Raises:
      ValueError: If the arm does not reach it. Nothing has moved.
    """
    self._check_position(position)
    async with self._driver.x_axis.path(self, position.x):
      await self._run_path([_Vector(position)])

  async def move_gripper(self, width: float) -> None:
    """Open or close the gripper without expecting a plate.

    Args:
      width: how far open, in mm.

    Raises:
      ValueError: If the gripper does not open that far.
    """
    self._check_range("width", width, (0.0, self._configuration.gripper_max))
    await self._send("PAG", [mm_to_increments(width)])

  def _site(self, resource: Resource, carrier: TecanPlateCarrier, location: Coordinate) -> _Site:
    """Where the arm goes for a plate whose front left bottom corner is at `location` on the deck."""
    if (
      carrier.roma_x is None
      or carrier.roma_y is None
      or carrier.roma_z_safe is None
      or carrier.roma_z_end is None
    ):
      raise ValueError(f"{carrier.name} does not define where the RoMa grips on it")
    x = location.x - 100 + carrier.roma_x / 10
    # Carriers give the place for a plate as deep as a site; the gripper closes around the middle.
    centre = location.y + resource.get_absolute_size_y() / 2
    y = 345 - centre - self._site_size_y / 2 + carrier.roma_y / 10
    top = self._configuration.z_max
    heights = (
      top - carrier.roma_z_safe / 10,
      self.travel_z,
      top - carrier.roma_z_end / 10 + location.z,
    )
    site = _Site(*(RoMaPosition(x, y, z) for z in heights))
    for position in (site.safe, site.travel, site.end):
      self._check_position(position)
    return site

  @staticmethod
  def _carrier_of(place: Resource) -> TecanPlateCarrier:
    """The plate carrier a carrier site belongs to."""
    if not isinstance(place.parent, TecanPlateCarrier):
      raise ValueError(f"{place.name} is not a site of a Tecan plate carrier")
    return place.parent

  async def pick_up_resource(self, resource: Resource) -> None:
    """Pick a plate up from its carrier site.

    Args:
      resource: the plate, on a site of a carrier that defines where the RoMa grips.

    Raises:
      ValueError: If the plate is not on such a site, or out of reach. Nothing has moved.
      RuntimeError: If the gripper already holds something.
      EVOPlateNotGrippedError: If there was no plate. The gripper stays closed around the site.
    """
    if self._held is not None:
      raise RuntimeError(f"the RoMa already holds {self._held[0].name}")
    if resource.parent is None:
      raise ValueError(f"{resource.name} is not on a carrier site")
    site = self._site(
      resource,
      self._carrier_of(resource.parent),
      resource.get_location_wrt(self._driver.require_deck()),
    )
    async with self._driver.x_axis.path(self, site.end.x):
      await self.move_to_safe_z()
      await self._send("SFY", list(self._fast_y))
      await self._send("SFZ", self._without_empty([self._fast_z, None]))
      await self._send("SFR", list(self._fast_rotation))
      await self._run_path([_Vector(site.safe)])
      await self._send("PAG", [mm_to_increments(self.open_width)])
      await self._run_path([_Vector(site.travel, 1), _Vector(site.end)])
      await self._send("SFY", list(self._slow_y))
      await self._send("SFR", list(self._slow_rotation))
      await self._send(
        "SGG", self._without_empty([mm_to_increments(self.grip_speed), self._grip_pwm, None])
      )
      await self._send("AGR", [mm_to_increments(resource.get_absolute_size_y() - self.grip_margin)])
      self._held = (resource, site)

  def _without_empty(self, params: List[Optional[int]]) -> List[Optional[int]]:
    """Parameters without trailing empty ones, which firmware without window classes refuses."""
    if self._configuration.has_window_classes:
      return params
    while params and params[-1] is None:
      params = params[:-1]
    return params

  async def drop_resource(self, destination: ResourceHolder) -> None:
    """Put the held plate on a carrier site and assign it there.

    Args:
      destination: the empty site.

    Raises:
      RuntimeError: If the gripper holds nothing.
      ValueError: If the site is taken, or out of reach. Nothing has moved.
    """
    if self._held is None:
      raise RuntimeError("the RoMa holds nothing")
    resource, source = self._held
    if any(child is not resource for child in destination.children):
      raise ValueError(f"{destination.name} is taken")
    target = self._site(
      resource,
      self._carrier_of(destination),
      destination.get_location_wrt(self._driver.require_deck()),
    )
    async with self._driver.x_axis.path(self, target.end.x):
      await self._run_path(
        [
          _Vector(source.end, 1),
          _Vector(source.travel, 2),
          _Vector(source.safe, 3),
          _Vector(target.safe, 4),
          _Vector(target.travel, 3),
          _Vector(target.end),
        ]
      )
      await self._send("PAG", [mm_to_increments(self.open_width)])
      self._held = None
      if resource.parent is not destination:
        resource.unassign()
        destination.assign_child_resource(resource)
      await self._send("SFY", list(self._fast_y))
      await self._send("SFR", list(self._fast_rotation))
      await self._run_path(
        [_Vector(target.end, 1), _Vector(target.travel, 2), _Vector(target.safe)]
      )
