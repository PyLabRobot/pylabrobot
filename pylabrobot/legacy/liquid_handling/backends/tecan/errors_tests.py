import unittest

from pylabrobot.legacy.liquid_handling.backends.tecan.errors import error_code_to_exception


class ErrorCodeTests(unittest.TestCase):
  def test_mca_error_codes(self):
    self.assertEqual(error_code_to_exception("W1", 25).message, "Tips not fetched")
    self.assertEqual(error_code_to_exception("W1", 10).message, "Drive no load")
    self.assertEqual(error_code_to_exception("W1", 26).message, "Plunger blocked")

  def test_door_lock_block_on_every_arm(self):
    for module in ("C5", "C1", "W1"):
      exc = error_code_to_exception(module, 250)
      self.assertEqual(exc.message, "Command blocked due open doorlocks")
      self.assertEqual((exc.module, exc.error_code), (module, 250))

  def test_unknown_code(self):
    self.assertEqual(error_code_to_exception("W1", 99).message, "Unknown error code 99")
