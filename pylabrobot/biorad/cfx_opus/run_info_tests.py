import unittest
from typing import Sequence, Tuple

from pylabrobot.biorad.cfx_opus.link import CFXOpusError
from pylabrobot.biorad.cfx_opus.run_info import parse_run_identity

NAME = "20261114_181325_123BR45678_QPCR.zpcr"


def run_info(rows: Sequence[Tuple[str, str]]) -> bytes:
  """A ``RunInfo.xml`` as the instrument writes it: CRLF line ends, no XML declaration, and an
  empty value as an empty element."""
  lines = ["<RunInfo>"]
  for key, value in rows:
    lines += [
      "  <KeyValuePairs>",
      f"    <Key>{key}</Key>",
      f"    <Value>{value}</Value>" if value else "    <Value />",
      "  </KeyValuePairs>",
    ]
  return "\r\n".join([*lines, "</RunInfo>"]).encode("ascii")


class TestRunIdentity(unittest.TestCase):
  """Reading the name the instrument gave a run from its run information."""

  def test_the_data_file_names_the_run(self) -> None:
    rows = [
      ("Identifier", "0A1B2C3D-0000-4000-8000-123456789ABC"),
      ("BaseName", ""),
      ("DataFile", NAME),
      ("RunGuid", "123BR45678"),
      ("RunStartTime", "Sat, 14 Nov 2026 17:13:25 GMT"),
      ("RunEndTime", ""),
    ]
    self.assertEqual(parse_run_identity(run_info(rows)), NAME)

  def test_run_information_without_a_data_file_names_no_run(self) -> None:
    with self.assertRaisesRegex(CFXOpusError, "has 0 DataFile rows"):
      parse_run_identity(run_info([("RunGuid", "123BR45678")]))
    with self.assertRaisesRegex(CFXOpusError, "names no data file"):
      parse_run_identity(run_info([("DataFile", "")]))

  def test_two_data_files_are_not_chosen_between(self) -> None:
    with self.assertRaisesRegex(CFXOpusError, "has 2 DataFile rows"):
      parse_run_identity(run_info([("DataFile", NAME), ("DataFile", "other.zpcr")]))

  def test_a_file_that_is_not_the_table_is_refused(self) -> None:
    with self.assertRaisesRegex(CFXOpusError, "not well-formed XML"):
      parse_run_identity(run_info([("DataFile", NAME)])[:40])
    with self.assertRaisesRegex(CFXOpusError, "not well-formed XML"):
      parse_run_identity(b"")
    with self.assertRaisesRegex(CFXOpusError, "has 0 DataFile rows"):
      parse_run_identity(b"<DeviceStatus><DataFile>x.zpcr</DataFile></DeviceStatus>")
