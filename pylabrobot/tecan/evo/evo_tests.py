"""Tests of the EVO driver against the simulated device."""

import unittest
from typing import Tuple

from pylabrobot.tecan.evo.driver.errors import (
  EVOCrashError,
  EVODoorOpenError,
  EVONotFittedError,
  error_from_code,
)
from pylabrobot.tecan.evo.driver.protocol import assemble_command, parse_reply
from pylabrobot.tecan.evo.driver.x_axis import plan_x_moves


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


class PlanXMovesTests(unittest.TestCase):
  """Which arms are pushed aside."""

  limits = [(-140, 13559), (2060, 15371), (4500, 17288)]
  separations = [2200, 2440]

  def plan(self, positions: Tuple[int, int, int], index: int, target: int):
    return plan_x_moves(positions, self.limits, self.separations, index, target, tolerance=2)

  def test_nothing_in_the_way(self):
    self.assertEqual(self.plan((45, 13000, 15788), 0, 9000), [(0, 9000)])

  def test_a_neighbour_is_pushed_only_as_far_as_needed(self):
    self.assertEqual(self.plan((45, 9000, 15788), 0, 9000), [(1, 11200), (0, 9000)])

  def test_the_farthest_arm_moves_first(self):
    self.assertEqual(self.plan((45, 3000, 6000), 0, 9000), [(2, 13640), (1, 11200), (0, 9000)])

  def test_to_the_left(self):
    self.assertEqual(self.plan((8000, 11000, 14000), 2, 7000), [(0, 2360), (1, 4560), (2, 7000)])

  def test_no_room(self):
    with self.assertRaises(ValueError):
      self.plan((45, 13000, 15788), 0, 13000)

  def test_jitter_moves_nothing(self):
    self.assertEqual(self.plan((8999, 11199, 15788), 0, 9000), [(0, 9000)])

  def test_arms_that_are_too_close_may_only_part(self):
    self.assertEqual(self.plan((0, 1300, 15788), 1, 9000), [(1, 9000)])
    with self.assertRaises(ValueError):
      self.plan((0, 1300, 15788), 1, 2100)


if __name__ == "__main__":
  unittest.main()
