"""The drawer: carries a plate in and out of the reader."""

import logging
from typing import TYPE_CHECKING, Optional

from pylabrobot.resources import Coordinate, PlateHolder

if TYPE_CHECKING:
  from ..master import CLARIOstarFirmware2Driver

logger = logging.getLogger(__name__)


class MovePlateMode:
  """PlateCommand byte 1."""

  PLATE_IN = 0x00
  PLATE_OUT = 0x01


class Drawer:
  """The drawer (PlateCommand).

  Reached as ``driver.drawer``.  With ``plate_holder``, ``location_in`` and ``location_out`` set,
  every move and every sense updates the plate holder to where the drawer is.

  Attributes:
    drawer_open: whether the drawer was out when last sensed; None until it is first sensed, and
      while it moves.
    plate_holder: the plate holder the drawer carries (set by ``CLARIOstarFirmware2Device``); the
      measurement features read the plate from it.
    location_in: the plate holder's location with the drawer in.
    location_out: the plate holder's location with the drawer out.
  """

  # Seconds a move may take: on the tested reader an open or a close took 3-5 s.
  default_move_timeout: float = 20.0

  def __init__(self, driver: "CLARIOstarFirmware2Driver"):
    """
    Args:
      driver: the driver to send commands through.
    """
    self._driver = driver
    self.drawer_open: Optional[bool] = None
    self.plate_holder: Optional[PlateHolder] = None
    self.location_in: Optional[Coordinate] = None
    self.location_out: Optional[Coordinate] = None

  def update_drawer_open(self, drawer_open: Optional[bool]) -> None:
    """Record where the drawer was sensed (None: unknown), and move the plate holder there; the
    plate holder stays until all of it, ``location_in`` and ``location_out`` are set."""
    self.drawer_open = drawer_open
    if (
      drawer_open is None
      or self.plate_holder is None
      or self.location_in is None
      or self.location_out is None
    ):
      return
    self.plate_holder.location = self.location_out if drawer_open else self.location_in

  async def sense_drawer_open(self) -> bool:
    """Sense whether the drawer is out, and update the plate holder to match."""
    drawer_open = (await self._driver.request_status()).drawer_open
    self.update_drawer_open(drawer_open)
    return drawer_open

  async def sense_plate_present(self) -> bool:
    """Sense whether the reader detects a plate.  It detects one only with the drawer in: with the
    drawer out it reports none, also with a plate on the drawer."""
    return (await self._driver.request_status()).plate_detected

  async def _move(self, open_drawer: bool) -> None:
    """Move the drawer and wait until it is where it was told to go and the reader is idle.

    Raises:
      TimeoutError: if the drawer is not there within ``default_move_timeout`` seconds.
      CLARIOstarCommandRefusedError: if the reader refuses the move.
    """
    mode = MovePlateMode.PLATE_OUT if open_drawer else MovePlateMode.PLATE_IN
    # Unknown until the move is seen to end, so that a failed move leaves no stale position.
    self.update_drawer_open(None)
    await self._driver._move_plate(mode)
    status = await self._driver._wait_until_ready(
      timeout=self.default_move_timeout,
      poll_interval=self._driver.default_poll_interval,
      until=lambda s: not s.busy and s.drawer_open == open_drawer,
    )
    self.update_drawer_open(status.drawer_open)

  async def open(self) -> None:
    """Move the drawer out (about 4 s)."""
    await self._move(open_drawer=True)
    logger.info("drawer open")

  async def close(self) -> None:
    """Move the drawer in (about 4 s)."""
    await self._move(open_drawer=False)
    logger.info("drawer closed")
