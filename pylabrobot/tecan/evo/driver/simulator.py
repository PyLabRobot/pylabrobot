"""An EVO that answers without being plugged in.

Only the exchange of a command for its reply is replaced, so discovery, initialization, and the
clearing of the rail run as they do against a device. The arms arrive where they are sent at once.
"""

import logging
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from pylabrobot.io.io import IOBase
from pylabrobot.resources.tecan.tecan_decks import TecanDeck
from pylabrobot.tecan.evo.driver.configuration import LiHaSettings, MCA96Settings
from pylabrobot.tecan.evo.driver.master import EVODriver

logger = logging.getLogger(__name__)

# The ranges of an EVO 200 with a LiHa, an MCA96 and a RoMa, as the firmware counts them.
SIMULATED_FIRMWARE = {
  "C5": "LIHACU-V1.60-02/2010",
  "W1": "MCA-V1.21-04/2012",
  "C1": "ROMACU-V2.21-09/2007",
}
SIMULATED_RANGES = {
  "C5": (13559, 2825, 2100),
  "W1": (15371, 2942, 2370, 1284),
  "C1": (17288, 4000, 2540, 3600, 1300),
}
SIMULATED_POSITIONS = {
  "C5": (45, 1031, 2100),
  "W1": (13000, 1000, 2370, 690),
  "C1": (15788, 2000, 2464, 1800, 900),
}
_NUM_CHANNELS = 8
_X_SPEED, _X_ACCELERATION = 10000, 1600


class _SimulatedLiHa:
  """What the channels of a simulated LiHa do."""

  def __init__(self, z: int, tips: int):
    """
    Args:
      z: where the channels start, in the firmware's units.
      tips: which channels carry a tip, one bit each.
    """
    self.zs = [z] * _NUM_CHANNELS
    self.plungers = [0] * _NUM_CHANNELS
    self.tips = tips
    self.lowest = [0] * _NUM_CHANNELS
    self.immersion = [0] * _NUM_CHANNELS
    self.errors = [0] * _NUM_CHANNELS


class _SimulatedError(Exception):
  """A simulated command failed with an error code."""

  def __init__(self, code: int):
    """
    Args:
      code: the error code to reply with.
    """
    super().__init__(code)
    self.code = code


class _UnusedTransport(IOBase):
  """Stands where the USB link would be. Nothing reaches it."""

  async def setup(self, *args, **kwargs) -> None:
    """Open nothing."""

  async def stop(self) -> None:
    """Close nothing."""

  async def write(self, data: bytes, *args, **kwargs) -> None:
    """Refuse: a simulated command does not get here."""
    raise RuntimeError(f"the simulator tried to write {data!r}")

  async def read(self, *args, **kwargs) -> bytes:
    """Refuse: a simulated command does not get here."""
    raise RuntimeError("the simulator tried to read")


class EVOSimulationDriver(EVODriver):
  """An EVO driver whose device is simulated."""

  def __init__(
    self,
    deck: Optional[TecanDeck] = None,
    liha: Optional[LiHaSettings] = LiHaSettings(flush_position=(4.5, 103.1, 120.0)),
    liha2: Optional[LiHaSettings] = None,
    mca96: Optional[MCA96Settings] = None,
    x_separations: Optional[Mapping[Tuple[str, str], float]] = None,
    x_speed: Optional[float] = None,
    firmware: Optional[Mapping[str, str]] = None,
    ranges: Optional[Mapping[str, Sequence[int]]] = None,
    positions: Optional[Mapping[str, Sequence[int]]] = None,
    initialized: bool = False,
  ):
    """
    Args:
      deck: the deck the device carries.
      liha: as for `EVODriver`. A wash station on the first rail by default.
      liha2: as for `EVODriver`.
      mca96: as for `EVODriver`.
      x_separations: as for `EVODriver`.
      x_speed: as for `EVODriver`.
      firmware: the firmware identification of each fitted arm, by module. A LiHa, an MCA96 and a
        RoMa by default.
      ranges: the range of each arm's axes, in the firmware's units: x, y, z, then the MCA96's
        gripper if it has one, or the RoMa's rotation and gripper.
      positions: where the axes start, likewise.
      initialized: whether the arms come up initialized.
    """
    super().__init__(
      deck=deck,
      liha=liha,
      liha2=liha2,
      mca96=mca96,
      x_separations=x_separations,
      x_speed=x_speed,
      io=_UnusedTransport(),
    )
    self._firmware = dict(SIMULATED_FIRMWARE if firmware is None else firmware)
    self._ranges = {k: list(v) for k, v in (ranges or SIMULATED_RANGES).items()}
    self._positions = {k: list(v) for k, v in (positions or SIMULATED_POSITIONS).items()}
    self._initialized = {module: initialized for module in self._firmware}
    self._vectors: Dict[int, List[Optional[int]]] = {}
    self._speeds: Dict[str, List[int]] = {}
    self._plunger = 50000
    self._channels: Dict[str, _SimulatedLiHa] = {}
    for module, settings in (("C5", liha), ("C7", liha2)):
      if module in self._firmware:
        fixed = settings is not None and settings.fixed_tips
        z = self._positions[module][2]
        self._channels[module] = _SimulatedLiHa(z, 255 if fixed else 0)
    self.liquid_z: Optional[List[Optional[int]]] = None
    """Where each channel of a LiHa meets liquid, in the firmware's units, None where it meets none.
    Without a list every channel meets it 5 mm above where its search ends."""
    self.sent: List[str] = []
    """The commands sent so far, without their framing."""

  async def _exchange(self, module: str, command: bytes, timeout: float) -> bytes:
    """Answer a command as the device would."""
    text = command[1:-1].decode("ascii")
    self.sent.append(text)
    if text == "W1T40RDP4":
      return self._reply(module, [-(self._plunger + 1000)])
    name = text[2:5]
    params = [int(p) if p else None for p in text[5:].split(",")] if len(text) > 5 else []
    logger.debug("simulated: %s", text)
    if module == "O1":
      return self._reply(module)
    if module not in self._firmware:
      return self._reply(module, error=5)
    try:
      return self._reply(module, self._answer(module, name, params))
    except _SimulatedError as error:
      return self._reply(module, error=error.code)

  @staticmethod
  def _reply(module: str, values: Sequence[object] = (), error: int = 0) -> bytes:
    """The bytes of a reply."""
    body = ",".join(str(value) for value in values).encode("ascii")
    return b"\x02" + module.encode("ascii") + bytes([error ^ 0x80]) + body + b"\x00"

  def _answer(self, module: str, name: str, params: List[Optional[int]]) -> List[object]:
    """Carry out a command and return what it reports."""
    if name == "RFV":
      return [self._firmware[module]]
    if name == "RNT":
      return [_NUM_CHANNELS]
    if name == "REE":
      if module in self._channels and self._initialized[module]:
        return ["@@@" + "".join(chr(0x40 + code) for code in self._channels[module].errors)]
      drives = 3 + _NUM_CHANNELS if module in self._channels else 5
      return [("@" if self._initialized[module] else "G") * drives]
    if name == "RTS":
      return [self._channels[module].tips]
    if name == "RDS":
      return [0]
    if name == "RPP":
      return list(self._channels[module].plungers)
    if name[:2] == "RP":
      return self._report_position(module, name[2], params[0] or 0)
    self._act(module, name, params)
    return []

  def _report_position(self, module: str, axis: str, selector: int) -> List[object]:
    """What a position report gives: selector 0 the position, 1 the acceleration, 2 the speed, 5 the
    range."""
    if selector in (1, 2):
      default = [_X_SPEED, _X_ACCELERATION] if module[0] == "C" else [_X_SPEED, _X_SPEED]
      speeds = self._speeds.get(module, default)
      if module[0] == "W":
        return list(speeds)
      return [speeds[0] if selector == 2 else speeds[1]]
    values = self._ranges[module] if selector == 5 else self._positions[module]
    if axis == "A":
      return list(values)
    value = values["XYZRG".index(axis)]
    if module in self._channels:
      if axis == "Z":
        return list(self._channels[module].zs) if selector == 0 else [value] * _NUM_CHANNELS
      if axis == "Y":
        return [value, 90]
    return [value]

  def _act(self, module: str, name: str, params: List[Optional[int]]) -> None:
    """Change what the simulated device reports, for a command that does."""
    position = self._positions[module]
    if module in self._channels:
      self._act_channels(self._channels[module], name, params)
    if name == "PIA":
      self._initialized[module] = True
    elif name == "SFX":
      self._speeds[module] = [p for p in params if p is not None]
    elif name == "SPA":
      self._speeds[module] = [p for p in params[1:] if p is not None]
    elif name in ("PAX", "PAZ", "PAG"):
      if params[0] is not None:
        position["XYZRG".index(name[2])] = params[0]
    elif name == "PAA" and module[0] == "W":
      for axis, value in enumerate(params):
        if value is not None:
          position[axis] = value
    elif name == "PAA":
      moved = [params[0], params[1], *params[3:4]]
      for axis, value in enumerate(moved):
        if value is not None:
          position[axis] = value
    elif name == "SAA" and params[0] is not None:
      self._vectors[params[0]] = params[1:5]
    elif name in ("AAC", "AAA"):
      for axis, value in enumerate(self._vectors[max(self._vectors)]):
        if value is not None:
          position[axis] = value
      self._vectors.clear()
    elif name == "ATF" and params[2] is not None:
      position[2] = params[2]
    elif name == "PPA" and module == "W1" and params[0] is not None:
      self._plunger = params[0]
    elif name == "PPR" and module == "W1" and params[0] is not None:
      self._plunger += params[0]
    elif name == "AGR" and params[0] is not None:
      position[3 if module[0] == "W" else 4] = params[0] + (40 if module[0] == "W" else 100)

  def _act_channels(self, liha: _SimulatedLiHa, name: str, params: List[Optional[int]]) -> None:
    """Change what the channels of a simulated LiHa report, for a command that does."""

    def update(values: List[int], given: Sequence[Optional[int]], add: bool = False) -> None:
      """Take over the parameters that are not left out."""
      for channel, value in enumerate(given[:_NUM_CHANNELS]):
        if value is not None:
          values[channel] = values[channel] + value if add else value

    if name == "PAA":
      update(liha.zs, params[3:])
    elif name in ("PAZ", "MAZ"):
      update(liha.zs, params)
    elif name == "SML":
      update(liha.lowest, params)
    elif name == "SBL":
      update(liha.immersion, params)
    elif name == "PPA":
      update(liha.plungers, params)
    elif name in ("PPR", "MTR"):
      update(liha.plungers, params, add=True)
    elif name == "AGT" and params[0] is not None:
      liha.tips |= params[0]
    elif name == "AST" and params[0] is not None:
      liha.tips &= ~params[0]
    elif name == "MDT" and params[0] is not None:
      liha.errors = [0] * _NUM_CHANNELS
      for channel in range(_NUM_CHANNELS):
        if params[0] >> channel & 1:
          surface: Optional[int] = liha.lowest[channel] + 50
          if self.liquid_z is not None:
            surface = self.liquid_z[channel]
          z = liha.lowest[channel] if surface is None else surface - liha.immersion[channel]
          liha.zs[channel] = max(z, liha.lowest[channel])
          liha.errors[channel] = 9 if surface is None or surface < liha.lowest[channel] else 0
      if any(liha.errors):
        raise _SimulatedError(9)
