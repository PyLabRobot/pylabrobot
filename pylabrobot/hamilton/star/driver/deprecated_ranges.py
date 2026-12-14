"""Deprecated names of the pipetting ranges; remove with the last of them."""

import warnings
from operator import attrgetter
from typing import Any, Tuple


def deprecated_range_in_tenths(name: str) -> property:
  """`<name>_increments`: the configuration's range `name`, times ten, as it was stored.

  Args:
    name: the range that replaces it.
  """

  def get_range_in_tenths(configuration: Any) -> Tuple[int, int]:
    warnings.warn(
      f"`{name}_increments` is deprecated and will be removed in the release after next; use "
      f"`{name}`, in PyLabRobot's default units.",
      DeprecationWarning,
      stacklevel=2,
    )
    lowest, highest = attrgetter(name)(configuration)
    return round(lowest * 10), round(highest * 10)

  return property(get_range_in_tenths)
