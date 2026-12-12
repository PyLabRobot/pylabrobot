"""Parsers for the replies BMG's VANTAstar-platform readers share: the VANTAstar and the CLARIOstar
on firmware 2.x.

A reply is ``[response id] + status header + payload``.  The header's first byte packs its length N
in the low nibble (N counts that byte, so N - 1 status flag bytes follow) with the refused, busy,
error and warning bits (bits 4-7).  The payload starts after the status flag bytes.  Data replies
carry their fields from the first payload byte.

The layouts below hold for the VANTAstar on firmware 1.11 and 1.12; BMG's protocol table for the
CLARIOstar on firmware 2.x gives the same ones.
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

MEASUREMENT_DATA_ID = 0x02
TIME_DATA_ID = 0x03
GAIN_DATA_ID = 0x05
WELL_LIST_ID = 0x1D
MW_BLOCK_DATA_ID = 0x2A

_HEADER_LENGTH_MASK = 0x0F

# MeasurementDataResponse payload: what the first byte says the block holds.
_MEASUREMENT_BLOCK = 0x01

# GainDataResponse payload: the gain found (0 without a target), the counts at it (u32) and their
# percent of the detector range (u16, 0.01 %), the well's column and row (from 1), then the focus
# curve: its point count (0 when the focus was not adjusted), the peak focal height (0.01 mm) and
# the smoothed curve's counts there (u32), and per point a focal height (s32, 0.01 mm) and its
# counts (u32).
_GD_GAIN = 1  # u16
_GD_COUNTS = 3
_GD_PERCENT = 7
_GD_COLUMN = 9
_GD_ROW = 10
_GD_FOCUS_CURVE_LENGTH = 11  # u16
_GD_FOCAL_HEIGHT = 13  # u16
_GD_FOCAL_COUNTS = 15
_GD_FOCUS_CURVE = 19
_GD_POINT_SIZE = 8

# LayoutWellListDataResponse payload: columns, rows, layout flags (bits 6 and 7: per-well times
# follow each well), reading direction, two move times (u32), moves (u16), then the wells count
# (u16) and each well's column and row in reading order.
_WL_FLAGS = 2
_WL_WELL_TIMES = 0xC0
_WL_WELLS = 14

# MwBlockDataResponse payload: blocks required (u32), block size in values (u32), channels, then
# per channel its sub-block count and 5 bytes per sub-block; then the 0%/100% calibration values
# (u16), blocks stored (u16), blocks sent (u16), the current block (u16) and the values saved in it
# (u32).
_MB_REQUIRED = 0
_MB_SIZE = 4
_MB_CHANNELS = 8
_MB_SUB_BLOCK_SIZE = 5


def split_reply(reply: bytes) -> Tuple[int, bytes, bytes]:
  """Split a reply into its header's first byte, its status flag bytes and its payload.

  Raises:
    ValueError: if the reply is shorter than its header.
  """
  if len(reply) < 2:
    raise ValueError(f"reply too short for a status header: {reply.hex()}")
  first = reply[1]
  length = first & _HEADER_LENGTH_MASK
  if length < 1 or len(reply) < 1 + length:
    raise ValueError(f"reply shorter than its {length}-byte status header: {reply.hex()}")
  return first, reply[2 : 1 + length], reply[1 + length :]


def is_measurement_page(reply: bytes) -> bool:
  """Whether ``reply`` is a MeasurementDataResponse page of a read (not of a focus scan)."""
  if not reply or reply[0] != MEASUREMENT_DATA_ID:
    return False
  try:
    _, _, payload = split_reply(reply)
  except ValueError:
    return False
  return bool(payload) and payload[0] == _MEASUREMENT_BLOCK


# TimeDataResponse payload (the reply to RUN): TestRunTime, the run time the reader expects in s.
_TD_RUN_TIME = 12  # u32


def parse_run_time(reply: bytes) -> int:
  """The run time in s the reader expects for a read, from the TimeDataResponse it answers a RUN
  with (TestRunTime).

  Raises:
    ValueError: if ``reply`` is not a TimeDataResponse or is truncated.
  """
  if not reply or reply[0] != TIME_DATA_ID:
    raise ValueError(f"not a TimeDataResponse: {reply[:16].hex()}")
  _, _, p = split_reply(reply)
  if len(p) < _TD_RUN_TIME + 4:
    raise ValueError(f"TimeDataResponse too short: {reply.hex()}")
  return int.from_bytes(p[_TD_RUN_TIME : _TD_RUN_TIME + 4], "big")


def parse_well_list(reply: bytes) -> List[Tuple[int, int]]:
  """Parse a LayoutWellListDataResponse: the (column, row), 1-based, of each measured well in the
  order the reader reads them.

  Raises:
    ValueError: if ``reply`` is not a well list, carries per-well times, or is truncated.
  """
  if not reply or reply[0] != WELL_LIST_ID:
    raise ValueError(f"not a LayoutWellListDataResponse: {reply[:16].hex()}")
  _, _, p = split_reply(reply)
  if len(p) < _WL_WELLS + 2:
    raise ValueError(f"LayoutWellListDataResponse too short: {reply.hex()}")
  if p[_WL_FLAGS] & _WL_WELL_TIMES:
    raise ValueError("LayoutWellListDataResponse with per-well times is not supported")
  count = int.from_bytes(p[_WL_WELLS : _WL_WELLS + 2], "big")
  wells = p[_WL_WELLS + 2 : _WL_WELLS + 2 + 2 * count]
  if len(wells) < 2 * count:
    raise ValueError(f"LayoutWellListDataResponse too short for {count} wells")
  return [(wells[2 * i], wells[2 * i + 1]) for i in range(count)]


@dataclass(frozen=True)
class MwBlockStatus:
  """The state of a read's measurement data blocks (MwBlockDataResponse).

  A read stores its data in ``required`` blocks of ``size`` values: one block, or one per kinetic
  cycle.

  Attributes:
    required: blocks the read stores.
    size: values per block, calibration values included.
    calibration_values: the block's 0%/100% calibration values (absorbance).
    stored: blocks finished so far.
    sent: blocks sent so far.
    current: the block being measured, from 1; 0 between blocks.
    saved: values saved so far in the current block.
  """

  required: int
  size: int
  calibration_values: int
  stored: int
  sent: int
  current: int
  saved: int


def parse_mw_block_data(reply: bytes) -> MwBlockStatus:
  """Parse a MwBlockDataResponse.

  Raises:
    ValueError: if ``reply`` is not a MwBlockDataResponse or is truncated.
  """
  if not reply or reply[0] != MW_BLOCK_DATA_ID:
    raise ValueError(f"not a MwBlockDataResponse: {reply[:16].hex()}")
  _, _, p = split_reply(reply)
  offset = _MB_CHANNELS + 1
  if len(p) < offset:
    raise ValueError(f"MwBlockDataResponse too short: {reply.hex()}")
  for _ in range(p[_MB_CHANNELS]):
    if len(p) <= offset:
      raise ValueError(f"MwBlockDataResponse too short: {reply.hex()}")
    offset += 1 + _MB_SUB_BLOCK_SIZE * p[offset]
  if len(p) < offset + 12:
    raise ValueError(f"MwBlockDataResponse too short: {reply.hex()}")

  def u16(o: int) -> int:
    """The u16 BE at ``o`` of the payload."""
    return int.from_bytes(p[o : o + 2], "big")

  return MwBlockStatus(
    required=int.from_bytes(p[_MB_REQUIRED : _MB_REQUIRED + 4], "big"),
    size=int.from_bytes(p[_MB_SIZE : _MB_SIZE + 4], "big"),
    calibration_values=u16(offset),
    stored=u16(offset + 2),
    sent=u16(offset + 4),
    current=u16(offset + 6),
    saved=int.from_bytes(p[offset + 8 : offset + 12], "big"),
  )


@dataclass(frozen=True)
class GainFocus:
  """The result of a gain and focus adjustment (GainDataResponse).

  Attributes:
    gain: the gain the adjustment found; 0 when only the focus was adjusted.
    focal_height: the focal height it found, in mm; None when the focus was not adjusted.
    well: the identifier of the well the reader names (``"H1"``): the reference well it fitted the
      gain on; with the focus alone, the well on one well, one of them on several.
  """

  gain: int
  focal_height: Optional[float]
  well: str


def parse_gain_data(reply: bytes) -> GainFocus:
  """Parse the gain, focal height and well of a GainDataResponse.

  Raises:
    ValueError: if ``reply`` is not a GainDataResponse, is truncated, or names no well.
  """
  if not reply or reply[0] != GAIN_DATA_ID:
    raise ValueError(f"not a GainDataResponse: {reply[:16].hex()}")
  _, _, p = split_reply(reply)
  if len(p) < _GD_FOCUS_CURVE_LENGTH + 2:
    raise ValueError(f"GainDataResponse too short: {reply.hex()}")
  curve = int.from_bytes(p[_GD_FOCUS_CURVE_LENGTH : _GD_FOCUS_CURVE_LENGTH + 2], "big")
  if curve and len(p) < _GD_FOCAL_HEIGHT + 2:
    raise ValueError(f"GainDataResponse too short: {reply.hex()}")
  column, row = p[_GD_COLUMN], p[_GD_ROW]
  if column < 1 or row < 1:
    raise ValueError(f"GainDataResponse names no well: column {column}, row {row}")
  return GainFocus(
    gain=int.from_bytes(p[_GD_GAIN : _GD_GAIN + 2], "big"),
    focal_height=(
      int.from_bytes(p[_GD_FOCAL_HEIGHT : _GD_FOCAL_HEIGHT + 2], "big") / 100 if curve else None
    ),
    well=f"{chr(ord('A') + row - 1)}{column}",
  )


@dataclass(frozen=True)
class ZProfileData:
  """The focus curve of a gain and focus adjustment (GainDataResponse), as the reader reports it.

  Attributes:
    gain: the gain the reader fitted; 0 without a gain target.
    counts: the counts at ``gain``; 0 without a gain target.
    percent: ``counts`` in percent of the detector range; 0 without a gain target.
    column, row: the well the reader names, from 1.
    peak_focal_height: the focal height the reader computes as the curve's peak, in mm.
    average_signal: the reader's smoothed curve at ``peak_focal_height``, counts; on the
      VANTAstar, the average of the five points around it when the peak falls on a point.
    z_profile: (focal height in mm, counts) from the highest to the lowest point.
  """

  gain: int
  counts: int
  percent: float
  column: int
  row: int
  peak_focal_height: float
  average_signal: int
  z_profile: List[Tuple[float, int]]


def parse_z_profile(reply: bytes) -> ZProfileData:
  """Parse the focus curve of a GainDataResponse (``_GD_*``).

  Raises:
    ValueError: if ``reply`` is not a GainDataResponse, is truncated, or holds no focus curve (the
      focus was not adjusted).
  """
  if not reply or reply[0] != GAIN_DATA_ID:
    raise ValueError(f"not a GainDataResponse: {reply[:16].hex()}")
  _, _, p = split_reply(reply)
  if len(p) < _GD_FOCUS_CURVE_LENGTH + 2:
    raise ValueError(f"GainDataResponse too short: {reply.hex()}")
  points = int.from_bytes(p[_GD_FOCUS_CURVE_LENGTH : _GD_FOCUS_CURVE_LENGTH + 2], "big")
  if points == 0:
    raise ValueError("the GainDataResponse holds no focus curve: the focus was not adjusted")
  end = _GD_FOCUS_CURVE + points * _GD_POINT_SIZE
  if len(p) < end:
    raise ValueError(f"GainDataResponse cut short: {points} points, got {len(reply)} bytes")
  return ZProfileData(
    gain=int.from_bytes(p[_GD_GAIN : _GD_GAIN + 2], "big"),
    counts=int.from_bytes(p[_GD_COUNTS : _GD_COUNTS + 4], "big"),
    percent=int.from_bytes(p[_GD_PERCENT : _GD_PERCENT + 2], "big") / 100,
    column=p[_GD_COLUMN],
    row=p[_GD_ROW],
    peak_focal_height=int.from_bytes(p[_GD_FOCAL_HEIGHT : _GD_FOCAL_HEIGHT + 2], "big") / 100,
    average_signal=int.from_bytes(p[_GD_FOCAL_COUNTS : _GD_FOCAL_COUNTS + 4], "big"),
    z_profile=[
      (
        int.from_bytes(p[i : i + 4], "big", signed=True) / 100,
        int.from_bytes(p[i + 4 : i + 8], "big"),
      )
      for i in range(_GD_FOCUS_CURVE, end, _GD_POINT_SIZE)
    ],
  )
