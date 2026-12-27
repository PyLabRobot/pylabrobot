"""What a declared configuration takes from an instrument file, read from one written in the test
from the package's generic configuration."""

import tempfile
import unittest
from pathlib import Path

from pylabrobot.beckman_coulter.biomek_i7.biomek_files.files_tests_support import (
  STATE,
  container,
  instrument_file_tree,
  stream,
  write_instrument_file,
)
from pylabrobot.beckman_coulter.biomek_i7.biomek_files.instrument_file import (
  is_state,
  read_instrument_file,
)
from pylabrobot.beckman_coulter.biomek_i7.simulation_tests_support import generic_configuration


class InstrumentFileTests(unittest.TestCase):
  def setUp(self) -> None:
    folder = tempfile.TemporaryDirectory()
    self.addCleanup(folder.cleanup)
    self.path = Path(folder.name) / "Biomek_i7.bif"
    self.config = generic_configuration()
    write_instrument_file(self.config, self.path)
    self.read = read_instrument_file(self.path)

  def test_runtime_state_is_left_out(self) -> None:
    for side in ("left", "right"):
      for key in STATE:
        self.assertNotIn(key, self.read["pods"][side]["settings"])
    for key in ("RT_Anything", "Tip8", "D3Position", "Z1Position", "GrippedLabware"):
      self.assertTrue(is_state(key), key)
    for key in ("TipLoadForceLimitSlope", "Tips2Load", "ZMargin"):
      self.assertFalse(is_state(key), key)

  def test_a_position_without_both_corners_is_left_out(self) -> None:
    tree = instrument_file_tree(self.config)
    positions = tree["Decks"]["Deck1"]["Positions"]
    name = next(iter(positions))
    del positions[name]["Z2"]
    self.path.write_bytes(container(stream(tree)))
    self.assertNotIn(name, read_instrument_file(self.path)["deck_positions"])


if __name__ == "__main__":
  unittest.main()
