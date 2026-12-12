"""BMG Labtech CLARIOstar Plus on firmware 2.x as a PyLabRobot resource."""

import os
from typing import Any, Awaitable, Callable, Optional

from pylabrobot.io.usb import USB
from pylabrobot.resources import Coordinate, Resource

from ..device import LOCATION_IN, LOCATION_OUT, SIZE_X, SIZE_Y, SIZE_Z, _CLARIOstarPlateHolder
from .driver.features.absorbance import Absorbance
from .driver.features.drawer import Drawer
from .driver.features.fluorescence import Fluorescence
from .driver.features.luminescence import Luminescence
from .driver.features.shaker import Shaker
from .driver.features.temperature_controller import TemperatureController
from .driver.master import CLARIOstarFirmware2Driver
from .driver.simulator import CLARIOstarFirmware2SimulationDriver

# The configuration the tested reader reported (CLARIOstar Plus, firmware 2.11, with the
# temperature controller).
RECORDING_CLARIOSTAR_PLUS_2_11 = os.path.join(
  os.path.dirname(__file__),
  "driver",
  "recordings",
  "clariostar_plus_2_11_temperature_controller.json",
)


class CLARIOstarFirmware2Device(Resource):
  """A CLARIOstar Plus on firmware 2.x as a PyLabRobot resource: its plate holder, its features
  (``drawer``, ``absorbance``, ``fluorescence``, ``luminescence``, ``shaker``,
  ``temperature_controller``), and the driver that runs it.

  Build one with the ``CLARIOstarPlusFirmware2`` factory.  Readers with serial number 430-4000 and
  up run firmware 2.x; older ones run firmware 1.x and take ``pylabrobot.bmg_labtech.clariostar``'s
  ``CLARIOstarPlus``.
  """

  def __init__(
    self,
    name: str = "CLARIOstarPlus",
    *,
    device_id: Optional[str] = None,
    io: Optional[USB] = None,
    size_x: float = SIZE_X,
    size_y: float = SIZE_Y,
    size_z: float = SIZE_Z,
    declared_configuration_json: Optional[str] = None,
    simulation: bool = False,
  ):
    """
    Args:
      name: the resource name.
      device_id: the USB serial number; None uses the first reader found.
      io: an already-built ``USB``, used instead of building one.
      size_x: width, in mm.
      size_y: depth, in mm.
      size_z: height, in mm.
      declared_configuration_json: a file ``save_configuration`` wrote, passed to the driver:
        setup refuses a reader that disagrees with it on what is fitted; a simulated reader's
        configuration.
      simulation: build a simulated reader, with no link, from ``declared_configuration_json``.

    Raises:
      ValueError: if ``simulation`` is given without ``declared_configuration_json``, or with
        ``device_id`` or ``io``.
    """
    super().__init__(
      name=name,
      size_x=size_x,
      size_y=size_y,
      size_z=size_z,
      category="device",
      model="CLARIOstarPlus",
    )
    self.driver: CLARIOstarFirmware2Driver
    if simulation:
      if declared_configuration_json is None:
        raise ValueError("a simulated reader needs declared_configuration_json")
      if device_id is not None or io is not None:
        raise ValueError("a simulated reader has no link: no device_id or io")
      self.driver = CLARIOstarFirmware2SimulationDriver(declared_configuration_json, name=name)
    else:
      self.driver = CLARIOstarFirmware2Driver(
        device_id=device_id,
        io=io,
        name=name,
        declared_configuration_json=declared_configuration_json,
      )
    self.plate_holder = _CLARIOstarPlateHolder(f"{name}_plate_holder", self.driver.drawer)
    # Drawn in until the drawer is first sensed; every sense and move then updates it.
    self.assign_child_resource(self.plate_holder, location=LOCATION_IN)
    self.driver.drawer.plate_holder = self.plate_holder
    self.driver.drawer.location_in = LOCATION_IN
    self.driver.drawer.location_out = LOCATION_OUT

  def check_can_drop_resource_here(self, resource: Resource, *, reassign: bool = True) -> None:
    """Raise: a plate goes on the plate holder, not on the reader."""
    raise RuntimeError(
      f"cannot place {resource.name} on {self.name}: place it on {self.plate_holder.name}"
    )

  def assign_child_resource(
    self,
    resource: Resource,
    location: Optional[Coordinate],
    reassign: bool = True,
  ):
    """Assign the reader's own plate holder; anything else goes on the plate holder."""
    if resource is not self.plate_holder:
      self.check_can_drop_resource_here(resource, reassign=reassign)
    return super().assign_child_resource(resource, location, reassign)

  @property
  def drawer(self) -> Drawer:
    """The drawer."""
    return self.driver.drawer

  @property
  def absorbance(self) -> Absorbance:
    """Absorbance measurement."""
    return self.driver.absorbance

  @property
  def fluorescence(self) -> Fluorescence:
    """Fluorescence intensity measurement, and the automatic gain and focus."""
    return self.driver.fluorescence

  @property
  def luminescence(self) -> Luminescence:
    """Luminescence measurement."""
    return self.driver.luminescence

  @property
  def shaker(self) -> Shaker:
    """The shaker."""
    return self.driver.shaker

  @property
  def temperature_controller(self) -> TemperatureController:
    """The temperature controller (the incubator)."""
    return self.driver.temperature_controller

  async def setup(self) -> None:
    """Connect and initialize the reader (about 13 s); it pulls the drawer in, plate and all."""
    await self.driver.setup()

  async def estimate_duration(self, read: Callable[[], Awaitable[Any]]) -> int:
    """The run time in s the reader expects for a read, without reading: ``read`` is called as
    usual, e.g. ``lambda: reader.absorbance.measure([450])``, and ends at the read's RUN with the
    reader's estimate (``CLARIOstarFirmware2Driver.estimate_duration``).  Shaking before the read
    and ``pause_before_reading`` are skipped and left out of the estimate; nothing moves.

    Raises:
      ValueError: if ``read`` ends without a read.
      RuntimeError: if ``read`` sends a command other than a read's (a drawer move, a gain and
        focus adjustment), or as the read raises it (the drawer is open, no plate).
    """
    return await self.driver.estimate_duration(read)

  async def stop(self, accept_plate_left_in_device: bool = False) -> None:
    """Stop a running measurement, close the drawer, and disconnect.

    Raises:
      RuntimeError: if a plate is still in the reader, unless ``accept_plate_left_in_device``; the
        drawer is then open for it to be taken out.
    """
    await self.driver.stop(accept_plate_left_in_device=accept_plate_left_in_device)

  async def disconnect(self) -> None:
    """Stop what the reader runs and disconnect, leaving the drawer and any plate as they are:
    for a controller that hands the reader over, with a plate inside, to the next one."""
    await self.driver.disconnect()


def CLARIOstarPlusFirmware2(
  name: str = "CLARIOstarPlus",
  *,
  device_id: Optional[str] = None,
  io: Optional[USB] = None,
  size_x: float = SIZE_X,
  size_y: float = SIZE_Y,
  size_z: float = SIZE_Z,
  declared_configuration_json: Optional[str] = None,
  simulation: bool = False,
) -> CLARIOstarFirmware2Device:
  """Build a CLARIOstar Plus on firmware 2.x (serial number 430-4000 and up) as a resource.

  Args:
    name: the resource name.
    device_id: the USB serial number; None uses the first reader found.
    io: an already-built ``USB``; used instead of building one.
    size_x: width, in mm.
    size_y: depth, in mm.
    size_z: height, in mm.
    declared_configuration_json: a file ``save_configuration`` wrote: setup refuses a reader that
      disagrees with it on what is fitted, e.g. ``RECORDING_CLARIOSTAR_PLUS_2_11``; a simulated
      reader's configuration.
    simulation: build a simulated reader, with no link; it defaults to
      ``RECORDING_CLARIOSTAR_PLUS_2_11``.
  """
  if simulation and declared_configuration_json is None:
    declared_configuration_json = RECORDING_CLARIOSTAR_PLUS_2_11
  return CLARIOstarFirmware2Device(
    name=name,
    device_id=device_id,
    io=io,
    size_x=size_x,
    size_y=size_y,
    size_z=size_z,
    declared_configuration_json=declared_configuration_json,
    simulation=simulation,
  )
