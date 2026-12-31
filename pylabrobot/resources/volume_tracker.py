import contextlib
import math
import warnings
from contextvars import ContextVar
from typing import Callable, List, Optional, Tuple

from pylabrobot.resources.errors import (
  TooLittleLiquidError,
  TooLittleVolumeError,
)
from pylabrobot.resources.liquid import Liquid
from pylabrobot.serializer import SerializableMixin

_volume_tracking_enabled = False
_volume_tracking_override: ContextVar[Optional[bool]] = ContextVar(
  "volume_tracking_override", default=None
)


def set_volume_tracking(enabled: bool):
  """Set tracking for the whole process: every thread, task and notebook cell."""
  global _volume_tracking_enabled
  _volume_tracking_enabled = enabled


def does_volume_tracking() -> bool:
  """Return the process setting, unless the calling context has paused tracking."""
  override = _volume_tracking_override.get()
  return _volume_tracking_enabled if override is None else override


@contextlib.contextmanager
def no_volume_tracking():
  """Temporarily disable tracking in this context only; sibling tasks keep the process setting."""
  token = _volume_tracking_override.set(False)
  try:
    yield
  finally:
    _volume_tracking_override.reset(token)


VolumeTrackerCallback = Callable[[], None]


def validate_volume(volume: float) -> None:
  """Check a liquid amount independently of container capacity."""
  if not math.isfinite(volume) or volume < 0:
    raise ValueError(f"Expected a finite, non-negative volume, got {volume}.")


def _check_capacity(volume: float, capacity: float) -> None:
  """Check explicit state assignments with the same tolerance as additions."""
  validate_volume(volume)
  if math.isnan(capacity) or volume > capacity + 1e-6:
    raise ValueError(f"Volume {volume} exceeds capacity {capacity}")


class VolumeTracker(SerializableMixin):
  """A volume tracker tracks operations that change the volume in a container and raises errors
  if the volume operations are invalid."""

  def __init__(
    self,
    thing: str,
    max_volume: float,
    initial_volume: Optional[float] = None,
  ) -> None:
    if initial_volume is not None:
      _check_capacity(initial_volume, max_volume)
    self._is_unknown = False
    self._is_disabled = False
    self.thing = thing
    self.max_volume = max_volume
    self.volume = initial_volume or 0
    self.pending_volume = initial_volume or 0

    # Everyone who wants to hear of a change: the thing tracked, and the spot a tip rests in.
    self._callbacks: List[VolumeTrackerCallback] = []

  @property
  def is_disabled(self) -> bool:
    return self._is_disabled

  def disable(self) -> None:
    """Disable the volume tracker."""
    self._is_disabled = True

  def enable(self) -> None:
    """Enable the volume tracker."""
    self._is_disabled = False

  def mark_unknown(self) -> None:
    """Discard pending changes when hardware completion cannot be determined."""
    self.pending_volume = self.volume
    self._is_unknown = True
    for callback in self._callbacks:
      callback()

  def set_volume(self, volume: float) -> None:
    """Set the volume in the container."""
    _check_capacity(volume, self.max_volume)
    self._is_unknown = False
    self.volume = volume
    self.pending_volume = volume

    for callback in self._callbacks:
      callback()

  def set_liquids(self, liquids: List[Tuple[Optional["Liquid"], float]]) -> None:
    """Set the liquids in the container.

    Deprecated:
    Use `set_volume` instead. This method will be removed in a future version.
    """
    warnings.warn(
      "`set_liquids` is deprecated and will be removed in a future version. "
      "Use `set_volume` instead.",
      DeprecationWarning,
      stacklevel=2,
    )
    self.set_volume(sum(volume for _, volume in liquids))

  def get_used_volume(self) -> float:
    """Get the used volume of the container. Note that this includes pending operations."""
    if self._is_unknown:
      raise RuntimeError(f"Unknown volume for {self.thing}. Reconcile with set_volume().")
    return self.pending_volume

  def get_free_volume(self) -> float:
    """Get the free volume of the container. Note that this includes pending operations."""
    return self.max_volume - self.get_used_volume()

  def validate_remove_liquid(self, volume: float) -> None:
    """Check available liquid without changing volumes or notifying callbacks."""
    validate_volume(volume)
    if (volume - self.get_used_volume()) > 1e-6:
      raise TooLittleLiquidError(
        f"Not enough liquid in container: {volume}uL > {self.get_used_volume()}uL."
      )

  def remove_liquid(self, volume: float) -> None:
    """Remove liquid from the container."""
    self.validate_remove_liquid(volume)
    self.pending_volume -= volume

    for callback in self._callbacks:
      callback()

  def validate_add_liquid(self, volume: float) -> None:
    """Check available capacity without changing volumes or notifying callbacks."""
    validate_volume(volume)
    if (volume - self.get_free_volume()) > 1e-6:
      raise TooLittleVolumeError(
        f"Not enough space in container: {volume}uL > {self.get_free_volume()}uL."
      )

  def add_liquid(self, volume: float) -> None:
    """Add liquid to the container."""
    self.validate_add_liquid(volume)
    self.pending_volume += volume

    for callback in self._callbacks:
      callback()

  def get_liquids(self, top_volume: float) -> List[Tuple[Optional[Liquid], float]]:
    """Get the liquids in the top `top_volume` uL.

    Deprecated:
    This method is deprecated and will be removed in a future version.
    The volume tracker no longer tracks individual liquids.
    """
    warnings.warn(
      "`get_liquids` is deprecated and will be removed in a future version. "
      "The volume tracker no longer tracks individual liquids.",
      DeprecationWarning,
      stacklevel=2,
    )
    if (top_volume - self.get_used_volume()) > 1e-6:
      raise TooLittleLiquidError(f"Tracker only has {self.get_used_volume()}uL")

    return [(None, top_volume)]

  def commit(self) -> None:
    """Commit the pending operations."""
    if self.is_disabled:
      raise RuntimeError(f"Volume tracker {self.thing} is disabled. Call `enable()`.")
    self.volume = self.pending_volume

    for callback in self._callbacks:
      callback()

  def rollback(self) -> None:
    """Rollback the pending operations."""
    if self.is_disabled:
      raise RuntimeError("Volume tracker is disabled. Call `enable()`.")
    self.pending_volume = self.volume

    for callback in self._callbacks:
      callback()

  def serialize(self) -> dict:
    """Serialize the volume tracker."""
    return {
      **({"is_unknown": True} if self._is_unknown else {}),
      "volume": self.volume,
      "pending_volume": self.pending_volume,
      "thing": self.thing,
      "max_volume": self.max_volume,
    }

  def load_state(self, state: dict) -> None:
    """Load the state of the volume tracker."""
    _check_capacity(state["volume"], state["max_volume"])
    _check_capacity(state["pending_volume"], state["max_volume"])
    self._is_unknown = state.get("is_unknown", False)
    self.volume = state["volume"]
    self.pending_volume = state["pending_volume"]
    self.thing = state["thing"]
    self.max_volume = state["max_volume"]

  def register_callback(self, callback: VolumeTrackerCallback) -> None:
    """Call `callback` on every change; one already registered is not added again."""
    if callback not in self._callbacks:
      self._callbacks.append(callback)
