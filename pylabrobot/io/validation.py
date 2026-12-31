from typing import Optional

from pylabrobot.io.capture import CaptureReader, get_capture_or_validation_active

cr: Optional[CaptureReader] = None


def validate(capture_file: str) -> CaptureReader:
  """Start replay with explicitly configured validators. Live transports fail closed."""
  global cr
  if get_capture_or_validation_active():
    raise RuntimeError("Capture or validation already active")
  cr = CaptureReader(path=capture_file)
  cr.start()
  return cr


def end_validation() -> None:
  """Check replay completion and always release the validation session."""
  global cr
  if cr is None:
    raise RuntimeError("Validation not started")
  try:
    cr.done()
  finally:
    cr = None
