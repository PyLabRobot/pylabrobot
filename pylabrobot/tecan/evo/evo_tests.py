"""Tests of the EVO driver against the simulated device."""

import unittest

from pylabrobot.tecan.evo.driver.errors import (
  EVOCrashError,
  EVODoorOpenError,
  EVONotFittedError,
  error_from_code,
)
from pylabrobot.tecan.evo.driver.protocol import assemble_command, parse_reply


class ProtocolTests(unittest.TestCase):
  """The framing of commands and replies."""

  def test_command(self):
    self.assertEqual(assemble_command("C5", "PAA", [45, None, 90]), b"\x02C5PAA45,,90\x00")
    self.assertEqual(assemble_command("C1", "REE"), b"\x02C1REE\x00")

  def test_reply(self):
    self.assertEqual(parse_reply(b"\x02C5\x80-186,2825\x00"), ("C5", [-186, 2825]))
    self.assertEqual(parse_reply(b"\x02W1\x80@@@E@\x00"), ("W1", ["@@@E@"]))
    self.assertEqual(parse_reply(b"\x02C5\x80\x00"), ("C5", []))

  def test_malformed_reply(self):
    for reply in (b"", b"\x02C5\x80", b"xC5\x80\x00"):
      with self.assertRaises(ValueError):
        parse_reply(reply)

  def test_errors(self):
    with self.assertRaises(EVONotFittedError):
      parse_reply(b"\x02C7\x85\x00")
    self.assertIsInstance(error_from_code("C5", 10), EVOCrashError)
    self.assertIsInstance(error_from_code("O1", 18), EVODoorOpenError)
    self.assertEqual(error_from_code("C1", 99).message, "unknown error")
    self.assertEqual(str(error_from_code("C7", 9)), "C7 error 9: no liquid detected")


if __name__ == "__main__":
  unittest.main()
