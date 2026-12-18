import os
import struct
import unittest
from datetime import datetime, timezone
from typing import List, Tuple, Union

from pylabrobot.biorad.cfx_opus.plate_read import (
  CFXOpusPlateRead,
  parse_container,
  parse_plate_read,
  plate_read_number,
)

TEST_DATA = os.path.join(os.path.dirname(__file__), "test_data")

Value = Union[int, float, str, Tuple[float, ...]]


def make_container(fields: List[Tuple[str, str, Value]]) -> bytes:
  """An index-content container holding ``fields`` as (name, kind, value), kind one of
  ``"int"``, ``"float"``, ``"str"`` and ``"array"``."""
  body = b""
  index = []
  for name, kind, value in fields:
    if kind == "int":
      encoded = struct.pack(">i", value)
    elif kind == "float":
      encoded = struct.pack(">f", value)
    elif kind == "array":
      assert isinstance(value, tuple)
      encoded = struct.pack(f"<i{len(value)}f", len(value), *value)
    else:
      encoded = str(value).encode("ascii") + b"\0"
    name_field = name.encode("ascii").ljust(255, b"\0")
    index.append(name_field + struct.pack("<ii", len(body), len(encoded)))
    body += encoded
  entries = b"".join(entry + b"\x01" for entry in index)
  return body + b"ICFF" + entries + struct.pack("<ii", len(body), 264)


def make_plate_read(
  columns: int, rows: int, retrieval: int, mask: int, values: Tuple[float, ...], version: int = 2
) -> bytes:
  """The bytes of a plate read file with the given geometry, channel mask and well values."""
  return make_container(
    [
      ("PRFILEVERSION", "int", 1),
      ("PLATEREADVERSION", "int", version),
      ("SCANMODE", "int", 1),
      ("RETRIEVALTYPE", "int", retrieval),
      ("STEP", "int", 1),
      ("CYCLE", "int", 7),
      ("BLOCKTEMP", "float", 60.0),
      ("SAMPLETEMP", "float", 59.5),
      ("LIDTEMP", "float", 105.0),
      ("CHANNELMASK", "int", mask),
      ("NUMBERCOLUMNS", "int", columns),
      ("NUMBERROWS", "int", rows),
      ("DATETIME", "str", "Thu, 12 Nov 2026 15:46:50 GMT"),
      ("WELLDATA", "array", values),
      ("DARKDATA", "array", tuple(float(i) for i in range(6 * {1: 1, 2: 2, 3: 4}[retrieval]))),
    ]
  )


class TestRealPlateRead(unittest.TestCase):
  """An all-channel read from a CFX Opus 96, empty plate, serial numbers replaced."""

  read: CFXOpusPlateRead

  @classmethod
  def setUpClass(cls) -> None:
    """Parse the recorded plate read once for all tests."""
    with open(os.path.join(TEST_DATA, "all_channels.Plateread"), "rb") as file:
      cls.read = parse_plate_read(file.read())

  def test_metadata(self) -> None:
    self.assertEqual(self.read.channels, (1, 2, 3, 4, 5, 6))
    self.assertEqual((self.read.cycle, self.read.step), (1, 2))
    self.assertEqual(self.read.scan_mode, "step_and_repeat")
    self.assertAlmostEqual(self.read.block_temperature, 59.998, places=3)
    self.assertAlmostEqual(self.read.lid_temperature, 105.0, places=3)
    self.assertEqual(self.read.timestamp, datetime(2026, 11, 12, 15, 46, 50, tzinfo=timezone.utc))

  def test_wells(self) -> None:
    first, last = self.read.results[0], self.read.results[5]
    self.assertEqual(len(first.data), 96)
    self.assertAlmostEqual(first.data["A1"], 2476.49, places=2)
    self.assertAlmostEqual(last.data["H12"], 2303.135, places=3)
    self.assertEqual((first.excitation_wavelength, first.emission_wavelength), (470, 522.5))
    self.assertIsNone(first.current_cycle["cycle"])

  def test_reference_and_dark(self) -> None:
    self.assertEqual(len(self.read.reference[1]), 12)
    self.assertAlmostEqual(self.read.reference[1][0], 2317.896, places=3)
    self.assertEqual([round(x, 3) for x in self.read.dark[1]], [2049.823, 30.702, 2019.0, 2133.0])


class TestSyntheticPlateRead(unittest.TestCase):
  """Plate reads built here, for layouts and faults the recorded read does not have."""

  def test_384_wells_averages_only(self) -> None:
    columns, rows = 24, 17
    positions = columns * rows
    values = tuple(float(c * 10000 + p) for c in range(6) for p in range(positions))
    read = parse_plate_read(make_plate_read(columns, rows, 1, 0x81, values))
    self.assertEqual(read.channels, (1,))
    self.assertEqual(read.scan_mode, "fly_over")
    self.assertEqual(len(read.results[0].data), 384)
    self.assertEqual(read.results[0].data["A1"], 0.0)
    self.assertEqual(read.results[0].data["P24"], float(15 * 24 + 23))
    self.assertEqual(read.reference[1][0], float(16 * 24))

  def test_fret_channel(self) -> None:
    values = tuple(float(c) for c in range(6) for _ in range(108 * 2))
    read = parse_plate_read(make_plate_read(12, 9, 2, 0xA0, values))
    self.assertEqual(read.channels, (6,))
    self.assertEqual(read.results[0].data["C3"], 5.0)
    result = read.results[0]
    self.assertEqual((result.excitation_wavelength, result.emission_wavelength), (None, None))

  def test_instrument_channel_order_is_refused(self) -> None:
    with self.assertRaisesRegex(ValueError, "application channel order"):
      parse_plate_read(make_plate_read(12, 9, 1, 0x3F, tuple([0.0] * 648), version=1))

  def test_wrong_value_count(self) -> None:
    with self.assertRaisesRegex(ValueError, "do not fit"):
      parse_plate_read(make_plate_read(12, 9, 3, 0x3F, tuple([0.0] * 100)))

  def test_not_a_container(self) -> None:
    with self.assertRaisesRegex(ValueError, "not an index-content container"):
      parse_container(b"\0" * 64)

  def test_index_with_a_partial_entry(self) -> None:
    data = make_container([("CYCLE", "int", 1)])
    with self.assertRaisesRegex(ValueError, "whole number of entries"):
      parse_container(data[:-8] + b"\0" + data[-8:])

  def test_truncated_container(self) -> None:
    data = make_container([("CYCLE", "int", 1)])
    with self.assertRaises(ValueError):
      parse_container(data[:4] + data[8:])


class TestFileNames(unittest.TestCase):
  """Telling plate read files from the other files of a run."""

  def test_plate_read_number(self) -> None:
    self.assertEqual(plate_read_number("Read00012.Plateread"), 12)
    self.assertIsNone(plate_read_number("Read00012.xlateread"))
    self.assertIsNone(plate_read_number("RunInfo.xml"))
