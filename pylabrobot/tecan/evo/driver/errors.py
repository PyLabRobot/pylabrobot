"""Errors an EVO module reports in the status byte of its reply."""

from typing import Dict, Type

from pylabrobot.resources.errors import NoTipError


class EVOError(Exception):
  """A module refused or failed a command."""

  def __init__(self, module: str, code: int, message: str):
    """
    Args:
      module: address of the module that answered, such as `C5`.
      code: the error code in its reply.
      message: what the code means.
    """
    super().__init__(f"{module} error {code}: {message}")
    self.module = module
    self.code = code
    self.message = message


class EVONotFittedError(EVOError):
  """Nothing is fitted at the address."""


class EVONotInitializedError(EVOError):
  """A move was sent to a drive that is not initialized."""


class EVOPlateNotGrippedError(EVOError):
  """A gripper closed to its target without meeting a plate."""


class EVOCrashError(EVOError):
  """A drive lost its load: the arm met something. Its position is no longer known."""


class EVOTipNotFetchedError(EVOError, NoTipError):
  """A tip fetch reached its end without meeting a tip."""


class EVONoLiquidError(EVOError):
  """A channel searched down to its limit without meeting liquid."""


class EVODilutorError(EVOError):
  """A dilutor, or another part behind the module, failed."""


class EVODoorOpenError(EVOError):
  """The command is blocked because the door locks are open."""


_COMMON: Dict[int, str] = {
  1: "initialization failed",
  2: "invalid command",
  3: "invalid operand",
  4: "CAN acknowledge problem",
  5: "device not implemented",
  6: "CAN answer timeout",
  7: "device not initialized",
  8: "command overflow",
  10: "drive no load",
  250: "command blocked, the door locks are open",
}

LIHA_ERRORS: Dict[int, str] = {
  **_COMMON,
  9: "no liquid detected",
  11: "not enough liquid",
  12: "not enough liquid",
  13: "no flash access",
  15: "command overflow of a subdevice",
  16: "power fail circuit error",
  17: "measurement failed",
  18: "clot limit passed",
  19: "no clot exit detected",
  20: "no liquid exit detected",
  21: "delta pressure overrun",
  22: "tip guard in wrong position",
  23: "not yet moved or move aborted",
  24: "liquid detection pulse or crosstalk error",
  25: "tip not fetched",
  26: "tip not mounted",
  27: "tip mounted",
  28: "subdevice error",
  29: "application switch and axes mismatch",
  30: "wrong DC servo type",
  31: "virtual drive",
}

ROMA_ERRORS: Dict[int, str] = {
  **_COMMON,
  9: "plate not fetched",
  11: "subdevice not ready yet",
  13: "no flash access",
  14: "hardware not defined",
  15: "command overflow of this device",
  17: "verification failed",
  21: "barcode scanner communication error",
  25: "download error",
  28: "subdevice error",
  30: "invalid servo version",
}

MCA_ERRORS: Dict[int, str] = {
  **_COMMON,
  9: "plate not fetched",
  16: "subdevice error",
  25: "tips not fetched",
  26: "plunger blocked",
}

DOOR_ERRORS: Dict[int, str] = {**_COMMON, 18: "door open, it cannot be locked"}

_TABLES: Dict[str, Dict[int, str]] = {
  "C1": ROMA_ERRORS,
  "C3": ROMA_ERRORS,
  "C5": LIHA_ERRORS,
  "C7": LIHA_ERRORS,
  "W1": MCA_ERRORS,
  "W3": MCA_ERRORS,
  "O1": DOOR_ERRORS,
}

_COMMON_CLASSES: Dict[int, Type[EVOError]] = {
  5: EVONotFittedError,
  7: EVONotInitializedError,
  10: EVOCrashError,
  28: EVODilutorError,
  250: EVODoorOpenError,
}

_LIHA_CLASSES: Dict[int, Type[EVOError]] = {
  9: EVONoLiquidError,
  11: EVONoLiquidError,
  12: EVONoLiquidError,
  25: EVOTipNotFetchedError,
  26: EVOTipNotFetchedError,
}

_CLASSES: Dict[str, Dict[int, Type[EVOError]]] = {
  "C1": {9: EVOPlateNotGrippedError, 28: EVOError},
  "C3": {9: EVOPlateNotGrippedError, 28: EVOError},
  "C5": _LIHA_CLASSES,
  "C7": _LIHA_CLASSES,
  "W1": {9: EVOPlateNotGrippedError, 25: EVOTipNotFetchedError},
  "W3": {9: EVOPlateNotGrippedError, 25: EVOTipNotFetchedError},
  "O1": {18: EVODoorOpenError},
}


def error_from_code(module: str, code: int) -> EVOError:
  """The exception for an error code.

  Args:
    module: address of the module that answered.
    code: the error code in its reply, not 0.
  """
  message = _TABLES.get(module, _COMMON).get(code, "unknown error")
  cls = _CLASSES.get(module, {}).get(code, _COMMON_CLASSES.get(code, EVOError))
  return cls(module, code, message)
