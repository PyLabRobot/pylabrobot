"""Tests for positions"""

import unittest

from pylabrobot.utils import expand_string_range


class TestPositions(unittest.TestCase):
  """Tests for position utilities."""

  def setUp(self) -> None:
    super().setUp()
    self.maxDiff = None

  def test_expand_string_range(self):
    self.assertEqual(expand_string_range("A1:A3"), ["A1", "A2", "A3"])
    self.assertEqual(expand_string_range("A1:C1"), ["A1", "B1", "C1"])
    self.assertEqual(
      expand_string_range("A1:C3"),
      ["A1", "A2", "A3", "B1", "B2", "B3", "C1", "C2", "C3"],
    )

  def test_expand_string_range_reverse(self):
    self.assertEqual(expand_string_range("C3:C1"), ["C3", "C2", "C1"])
    self.assertEqual(expand_string_range("C1:A1"), ["C1", "B1", "A1"])

  def test_expand_string_range_past_row_z(self):
    """Plates with more than 26 rows letter them AA, AB and on."""
    self.assertEqual(expand_string_range("Z1:AB1"), ["Z1", "AA1", "AB1"])
    self.assertEqual(expand_string_range("AE47:AF48"), ["AE47", "AE48", "AF47", "AF48"])

  def test_expand_string_range_refuses_what_is_not_a_position(self):
    for range_str in ("A1:1A", "a1:b2", "ABC1:ABC2", "A:B"):
      with self.subTest(range_str=range_str), self.assertRaises(ValueError):
        expand_string_range(range_str)
