import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from typing import Dict, Literal, Tuple, get_args

from .link import CFXOpusError

RunState = Literal[
  "idle",
  "running",
  "paused",
  "hold",
  "complete",
  "self_test",
  "incubate",
  "cancel",
  "abort",
  "instrument_check",
]
StepState = Literal[
  "idle",
  "ramping",
  "dwell",
  "settle",
  "lid_preheat",
  "start_ramp",
  "plate_read",
  "instrument_check",
]
LidPosition = Literal["open", "opening", "closed", "closing", "stopped", "error", "unknown"]

_RUN_STATES: Tuple[RunState, ...] = get_args(RunState)
_STEP_STATES: Tuple[StepState, ...] = get_args(StepState)
_LID_STATUS: Dict[int, LidPosition] = {
  0: "open",
  1: "closed",
  2: "opening",
  3: "closing",
  7: "stopped",
  8: "error",
}


@dataclass(frozen=True)
class Temperatures:
  """Temperatures in °C."""

  block: float
  sample: float
  lid: float


@dataclass(frozen=True)
class RunProgress:
  """Where a run is. ``step`` and ``steps`` count run-definition lines (TEMP, PLATEREAD, GOTO);
  ``cycle`` is the pass of the current cycle, from 1, of ``cycles``. Times are in seconds."""

  step: int
  steps: int
  cycle: int
  cycles: int
  step_remaining_time: int
  total_remaining_time: int


@dataclass(frozen=True)
class CFXOpusStatus:
  """The instrument's status, refreshed once a second. Start failures and faults appear only in
  ``errors``."""

  run_state: RunState
  step_state: StepState
  progress: RunProgress
  temperatures: Temperatures
  lid_position: LidPosition
  errors: Tuple[str, ...]

  @property
  def is_active(self) -> bool:
    """Whether a protocol is under way: running, paused, holding or incubating."""
    return self.run_state in ("running", "paused", "hold", "incubate")


def parse_status(xml: str) -> CFXOpusStatus:
  """The status in a ``STATUS?`` reply.

  Raises:
    CFXOpusError: if the reply is not the status document, or lacks a field read here. A missing
      field is never taken for 0, which would read as idle, lid open and no errors.
  """
  try:
    root = ElementTree.fromstring(re.sub(r"^<\?xml[^>]*\?>", "", xml.strip()))
  except ElementTree.ParseError as error:
    raise CFXOpusError(f"the status is not well-formed XML: {error}") from error

  def number(tag: str) -> float:
    """The number in the status's ``tag``; raises CFXOpusError if it is missing or not one."""
    text = root.findtext(tag)
    if text is None:
      raise CFXOpusError(f"the status has no {tag}")
    try:
      return float(text)
    except ValueError as error:
      raise CFXOpusError(f"the status's {tag} is not a number: {text!r}") from error

  errors = root.find("Errors")
  if errors is None:
    raise CFXOpusError("the status has no Errors")
  run_state = int(number("RunState"))
  if not 0 <= run_state < len(_RUN_STATES):
    raise CFXOpusError(f"unknown run state {run_state}")
  return CFXOpusStatus(
    run_state=_RUN_STATES[run_state],
    step_state=_STEP_STATES[min(int(number("StepState")), len(_STEP_STATES) - 1)],
    progress=RunProgress(
      step=int(number("StepNumber")),
      steps=int(number("NumberOfSteps")),
      cycle=int(number("CurrentRepeat")) + 1,
      cycles=int(number("TotalRepeat")) + 1,
      step_remaining_time=int(number("StepRemainingTime")),
      total_remaining_time=int(number("TotalRemainingTime")),
    ),
    temperatures=Temperatures(
      block=number("BlockTemp"), sample=number("SampleTemp"), lid=number("LidTemp")
    ),
    lid_position=_LID_STATUS.get(int(number("LidPosition")), "unknown"),
    errors=tuple(error.text or "" for error in errors),
  )
