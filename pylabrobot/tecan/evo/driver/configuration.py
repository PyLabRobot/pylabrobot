"""What an EVO is fitted with, read from the device, and what has to be declared about it.

Lengths are in mm. The firmware counts in tenths of a millimetre.
"""

import re
from dataclasses import dataclass
from typing import ClassVar, Literal, Optional, Tuple, Union

ArmKind = Literal["liha", "mca96", "roma", "pnp", "unknown"]

# What an arm's firmware identification starts with.
_FIRMWARE_PREFIXES: Tuple[Tuple[str, ArmKind], ...] = (
  ("LIHACU", "liha"),
  ("ROMACU", "roma"),
  ("PNPCU", "pnp"),
  ("MCA-", "mca96"),
)

# The first RoMa firmware with window classes.
_ROMA_WINDOW_CLASSES_SINCE = (2, 20)

# The syringe sizes the dilutors take, in uL.
SYRINGE_VOLUMES = (25, 50, 100, 250, 500, 1000, 2500, 5000)


def mm_to_increments(mm: float) -> int:
  """A length in the firmware's tenths of a millimetre."""
  return round(mm * 10)


def increments_to_mm(increments: int) -> float:
  """A length in mm from the firmware's tenths of a millimetre."""
  return increments / 10


def arm_kind_from_firmware(firmware: str) -> ArmKind:
  """The kind of arm a firmware identification such as `LIHACU-V1.60-02/2010` names."""
  for prefix, kind in _FIRMWARE_PREFIXES:
    if firmware.upper().startswith(prefix):
      return kind
  return "unknown"


@dataclass(frozen=True)
class LiHaSettings:
  """What a syringe LiHa does not report about itself."""

  flush_position: Tuple[float, float, float]
  """(x, y, z) of the arm over its wash station, in mm of the arm's own axes: where the plungers
  are initialized and flushed, and where the arm parks, raised. x is `4.5 + 25 * (rail - 1)` for a
  wash station on `rail`."""
  syringe_volume: Optional[int] = None
  """The size of the dilutors' syringes, in uL. Only pipetting needs it."""
  out_of_service_channels: Tuple[int, ...] = ()
  """Channels, 0-indexed from the back, whose dilutor does not work. They stay raised and get no
  plunger command."""

  def __post_init__(self):
    """Refuse a syringe the dilutors do not take."""
    if self.syringe_volume is not None and self.syringe_volume not in SYRINGE_VOLUMES:
      raise ValueError(f"syringe_volume must be one of {SYRINGE_VOLUMES}")


@dataclass(frozen=True)
class LiHaConfiguration:
  """A liquid handling arm with syringe dilutors, as it reports itself."""

  module: str
  firmware: str
  num_channels: int
  x_max: float
  y_max: float
  z_max: float

  kind: ClassVar[ArmKind] = "liha"


@dataclass(frozen=True)
class MCA96Configuration:
  """A 96-channel arm, as it reports itself."""

  module: str
  firmware: str
  x_max: float
  y_max: float
  z_max: float
  gripper_max: Optional[float]
  """How far the plate gripper opens. None without one."""

  kind: ClassVar[ArmKind] = "mca96"


@dataclass(frozen=True)
class RoMaConfiguration:
  """A plate handling arm, as it reports itself."""

  module: str
  firmware: str
  x_max: float
  y_max: float
  z_max: float
  rotation_max: float
  """In degrees."""
  gripper_max: float

  kind: ClassVar[ArmKind] = "roma"

  @property
  def has_window_classes(self) -> bool:
    """Whether the firmware passes through intermediate positions instead of stopping at each."""
    version = re.search(r"-V(\d+)\.(\d+)", self.firmware)
    if version is None:
      return True
    return (int(version.group(1)), int(version.group(2))) >= _ROMA_WINDOW_CLASSES_SINCE


ArmConfiguration = Union[LiHaConfiguration, MCA96Configuration, RoMaConfiguration]
