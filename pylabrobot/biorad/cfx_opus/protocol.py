"""Thermal protocols for the CFX Opus, encoded as the instrument's run definition, e.g.

  METHOD CALC;HOTLID 105,30;VOLUME 20;TEMP 95.0,180;TEMP 95.0,10;TEMP 55.0,30;PLATEREAD #h3F;
  GOTO 2,39;END

The instrument says OK to a protocol it will not run, so limits are checked here.
"""

from dataclasses import dataclass
from typing import Callable, Dict, List, Literal, Optional, Sequence, Union

PlateRead = Literal["all", "fam_sybr", "fret"]
"""``"all"`` channels step-and-repeat, or channel 1 or FRET only as a fast fly-over scan."""

PLATE_READ_MASKS: Dict[PlateRead, str] = {"all": "#h3F", "fam_sybr": "#h81", "fret": "#hA0"}

BlockType = Literal["96", "384", "96_deep_well"]

MAX_STEPS = 98


@dataclass(frozen=True)
class _Limit:
  """Values from ``low`` to ``high`` in steps of ``resolution``."""

  low: float
  high: float
  resolution: float = 1

  def check(self, name: str, value: float) -> None:
    """Check ``value`` against the limit.

    Raises:
      ValueError: if it is outside the range or not a multiple of the resolution, naming it
        ``name``.
    """
    steps = value / self.resolution
    if not self.low <= value <= self.high or abs(steps - round(steps)) > 1e-6:
      allowed = f"{self.low}..{self.high} in steps of {self.resolution}"
      raise ValueError(f"{name} {value} must be {allowed}")


@dataclass(frozen=True)
class _Block:
  """The limits of a reaction block: sample volume in µL and ramp rate in °C/s."""

  volume: _Limit
  rate: _Limit


_BLOCKS: Dict[BlockType, _Block] = {
  "96": _Block(volume=_Limit(0, 50), rate=_Limit(0.1, 5.0, 0.1)),
  "384": _Block(volume=_Limit(0, 30), rate=_Limit(0.1, 2.5, 0.1)),
  "96_deep_well": _Block(volume=_Limit(0, 125), rate=_Limit(0.1, 2.5, 0.1)),
}
_TEMPERATURE = _Limit(4, 100, 0.1)
_HOLD_TIME = _Limit(0, 64800)
_LAST_HOLD_TIME = _Limit(1, 64800)
_TEMPERATURE_INCREMENT = _Limit(-10, 10, 0.1)
_HOLD_TIME_INCREMENT = _Limit(-60, 60)
_LID_TEMPERATURE = _Limit(1, 110)
_LID_OFF_TEMPERATURE = _Limit(0, 100)
_CYCLES = _Limit(2, 10000)


def _tenths(value: float) -> str:
  """``value`` as the instrument writes tenths: one decimal."""
  return f"{value:.1f}"


def _whole(value: float) -> str:
  """``value`` as the instrument writes whole numbers."""
  return str(int(value))


def _option(keyword: str, value: Optional[float], encode: Callable[[float], str]) -> List[str]:
  """The run-definition line ``keyword`` with ``value``, or no line when ``value`` is None."""
  return [] if value is None else [f"{keyword} {encode(value)}"]


def _counted(lines: Sequence[str]) -> int:
  """Run-definition steps among ``lines``: TEMP, GOTO and PLATEREAD lines count."""
  return sum(line.split(" ", 1)[0] in ("TEMP", "GOTO", "PLATEREAD") for line in lines)


@dataclass(frozen=True)
class TemperatureStep:
  """Reach ``temperature`` (°C) and hold it ``hold_time`` seconds; 0 holds until skipped.

  Temperatures, rates and increments are multiples of 0.1. The increments add to each pass
  after the first, so they only apply inside a ``Cycle``.
  """

  temperature: float
  hold_time: int
  rate: Optional[float] = None
  temperature_increment: Optional[float] = None
  hold_time_increment: Optional[int] = None
  plate_read: Optional[PlateRead] = None
  beep: bool = False

  def check(self, block: _Block, cycles: int) -> None:
    """Check the step against the limits of ``block``, as one pass of ``cycles`` (1 outside a
    cycle).

    Raises:
      ValueError: if a value breaks a limit, on the first pass or on the last.
    """
    _TEMPERATURE.check("temperature", self.temperature)
    _HOLD_TIME.check("hold_time", self.hold_time)
    if self.rate is not None:
      block.rate.check("rate", self.rate)
    if self.plate_read is not None and self.plate_read not in PLATE_READ_MASKS:
      raise ValueError(f"plate_read must be one of {sorted(PLATE_READ_MASKS)}")
    if cycles == 1 and (self.temperature_increment, self.hold_time_increment) != (None, None):
      raise ValueError("temperature and hold time increments only apply inside a cycle")
    if self.temperature_increment is not None:
      _TEMPERATURE_INCREMENT.check("temperature_increment", self.temperature_increment)
      last = round(self.temperature + self.temperature_increment * (cycles - 1), 1)
      _TEMPERATURE.check("temperature on the last cycle", last)
    if self.hold_time_increment is not None:
      _HOLD_TIME_INCREMENT.check("hold_time_increment", self.hold_time_increment)
      if self.hold_time == 0:
        raise ValueError("a hold until skipped (hold_time 0) cannot change per cycle")
      last_hold = self.hold_time + self.hold_time_increment * (cycles - 1)
      _LAST_HOLD_TIME.check("hold_time on the last cycle", last_hold)

  def lines(self) -> List[str]:
    """The run-definition lines of the step: its TEMP line, then its options and plate read."""
    plate_read = [f"PLATEREAD {PLATE_READ_MASKS[self.plate_read]}"] if self.plate_read else []
    return [
      f"TEMP {_tenths(self.temperature)},{_whole(self.hold_time)}",
      *_option("INC", self.temperature_increment, _tenths),
      *_option("EXT", self.hold_time_increment, _whole),
      *_option("RATE", self.rate, _tenths),
      *(["BEEP"] if self.beep else []),
      *plate_read,
    ]

  def encode(self, block: _Block, first_step: int) -> List[str]:
    """The run-definition lines of the step outside a cycle. ``first_step`` is not used: only a
    cycle refers back to a step.

    Raises:
      ValueError: if the step breaks a limit of ``block``.
    """
    self.check(block, cycles=1)
    return self.lines()


@dataclass(frozen=True)
class Cycle:
  """``steps`` run ``cycles`` times in a row (2 to 10000). Cycles do not nest."""

  steps: Sequence[TemperatureStep]
  cycles: int

  def encode(self, block: _Block, first_step: int) -> List[str]:
    """The run-definition lines of the cycle: its steps, then a GOTO back to ``first_step``, the
    number of the cycle's first step in the run definition.

    Raises:
      ValueError: if the cycle or one of its steps breaks a limit of ``block``.
    """
    _CYCLES.check("cycles", self.cycles)
    steps = tuple(self.steps)
    if not steps:
      raise ValueError("a cycle needs at least one step")
    if not all(isinstance(step, TemperatureStep) for step in steps):
      raise ValueError("a cycle holds temperature steps only; cycles do not nest")
    for step in steps:
      step.check(block, self.cycles)
    lines = [line for step in steps for line in step.lines()]
    return [*lines, f"GOTO {first_step},{self.cycles - 1}"]


@dataclass(frozen=True)
class CFXOpusProtocol:
  """Steps and cycles run in order.

  ``volume`` is in whole µL: above 0 the instrument controls the calculated sample temperature,
  at 0 the block temperature. ``lid_temperature`` None leaves the lid heater off; it switches off
  once the block is below ``lid_off_temperature`` at the end.
  """

  steps: Sequence[Union[TemperatureStep, Cycle]]
  volume: int
  lid_temperature: Optional[int] = 105
  lid_off_temperature: int = 30


def encode_protocol(protocol: CFXOpusProtocol, block_type: BlockType = "96") -> str:
  """The run definition of ``protocol``; ValueError if it breaks a limit."""
  block = _BLOCKS[block_type]
  block.volume.check("volume", protocol.volume)
  if protocol.lid_temperature is not None:
    _LID_TEMPERATURE.check("lid_temperature", protocol.lid_temperature)
  _LID_OFF_TEMPERATURE.check("lid_off_temperature", protocol.lid_off_temperature)
  if not protocol.steps:
    raise ValueError("a protocol needs at least one step")

  body: List[str] = []
  for item in tuple(protocol.steps):
    body += item.encode(block, first_step=_counted(body) + 1)
  if _counted(body) > MAX_STEPS:
    raise ValueError(f"the protocol has {_counted(body)} steps; the instrument runs at most 98")

  header = [
    f"METHOD {'CALC' if protocol.volume else 'BLOCK'}",
    f"HOTLID {_whole(protocol.lid_temperature or 0)},{_whole(protocol.lid_off_temperature)}",
    f"VOLUME {_whole(protocol.volume)}",
  ]
  return ";".join([*header, *body, "END"])
