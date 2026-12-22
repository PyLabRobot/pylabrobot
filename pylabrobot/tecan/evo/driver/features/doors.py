"""The locks of the front door."""

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from pylabrobot.tecan.evo.driver.master import EVODriver

logger = logging.getLogger(__name__)


class Doors:
  """The two locks of the front door.

  The device answers whether it took the command, not whether a bolt is home.
  """

  _module = "O1"
  _locks = (1, 2)

  def __init__(self, driver: "EVODriver"):
    """
    Args:
      driver: the driver the locks are reached through.
    """
    self._driver = driver

  async def lock(self) -> None:
    """Lock the door.

    Raises:
      EVODoorOpenError: If the door is open. One lock may have closed.
    """
    for lock in self._locks:
      await self._driver.send_command(self._module, "ALO", [lock, 1])

  async def unlock(self) -> None:
    """Unlock the door. Both locks are tried, also when the first one fails."""
    failure = None
    for lock in self._locks:
      try:
        await self._driver.send_command(self._module, "ALO", [lock, 0])
      except Exception as error:
        logger.warning("door lock %d did not open: %s", lock, error)
        failure = failure or error
    if failure is not None:
      raise failure
