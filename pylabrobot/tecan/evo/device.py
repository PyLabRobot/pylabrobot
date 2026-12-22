"""The EVO: the device, and the deck it carries."""

from typing import Optional

from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.tecan.tecan_decks import TecanDeck
from pylabrobot.tecan.evo.driver.features.doors import Doors
from pylabrobot.tecan.evo.driver.features.liha import LiHa
from pylabrobot.tecan.evo.driver.features.mca96 import MCA96
from pylabrobot.tecan.evo.driver.features.roma import RoMa
from pylabrobot.tecan.evo.driver.master import EVODriver
from pylabrobot.tecan.evo.driver.simulator import EVOSimulationDriver


class EVO(Resource):
  """A Tecan Freedom EVO.

  The device is a resource and its deck is its child, so everything on the deck is a descendant of
  the device that carries it. The arms are None until `setup` has found them.
  """

  def __init__(
    self,
    deck: TecanDeck,
    driver: Optional[EVODriver] = None,
    simulation: bool = False,
    name: str = "evo",
  ):
    """
    Args:
      deck: the deck the device carries, of the size of the device.
      driver: the driver to drive the device through.
      simulation: whether to build a simulated device, which answers without one being plugged in.
      name: what to call the device in the resource tree.

    Raises:
      ValueError: If not exactly one of `driver` and `simulation` is given, or the driver was built
        for another deck.
    """
    if (driver is None) == (not simulation):
      raise ValueError("pass either a driver or `simulation=True`")
    super().__init__(
      name=name,
      size_x=deck.get_size_x(),
      size_y=deck.get_size_y(),
      size_z=deck.get_size_z(),
      category="device",
      model=type(self).__name__,
    )
    self.driver = EVOSimulationDriver(deck=deck) if driver is None else driver
    if self.driver.deck is not None and self.driver.deck is not deck:
      raise ValueError("the driver was given another deck")
    self.driver.deck = deck
    self.deck = deck
    self.assign_child_resource(deck, location=Coordinate.zero())

  @property
  def doors(self) -> Doors:
    """The locks of the front door."""
    return self.driver.doors

  @property
  def liha(self) -> Optional[LiHa]:
    """The liquid handling arm, the left one of two, on a device that has one."""
    return self.driver.liha

  @property
  def liha2(self) -> Optional[LiHa]:
    """The right one of two liquid handling arms, on a device that has them."""
    return self.driver.liha2

  @property
  def mca96(self) -> Optional[MCA96]:
    """The 96-channel arm, on a device that has one."""
    return self.driver.mca96

  @property
  def roma(self) -> Optional[RoMa]:
    """The plate handling arm, on a device that has one."""
    return self.driver.roma

  async def setup(self, skip_initialization: bool = False) -> None:
    """Connect to the device and bring it up: see `EVODriver.setup`.

    Args:
      skip_initialization: move nothing, whatever state the arms are in.
    """
    await self.driver.setup(skip_initialization=skip_initialization)

  async def stop(self) -> None:
    """Let go of the device. The arms stay where they are."""
    await self.driver.stop()
