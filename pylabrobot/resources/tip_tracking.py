import contextlib
from contextvars import ContextVar
from typing import Optional

_tip_tracking_enabled = False
_tip_tracking_override: ContextVar[Optional[bool]] = ContextVar(
  "tip_tracking_override", default=None
)


def set_tip_tracking(enabled: bool):
  """Set tracking for the whole process: every thread, task and notebook cell."""
  global _tip_tracking_enabled
  _tip_tracking_enabled = enabled


def does_tip_tracking() -> bool:
  """Return the process setting, unless the calling context has paused tracking."""
  override = _tip_tracking_override.get()
  return _tip_tracking_enabled if override is None else override


@contextlib.contextmanager
def no_tip_tracking():
  """Temporarily disable tracking in this context only; sibling tasks keep the process setting."""
  token = _tip_tracking_override.set(False)
  try:
    yield
  finally:
    _tip_tracking_override.reset(token)
