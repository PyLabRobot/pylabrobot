"""Local Opentrons labware without a network dependency."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pylabrobot.resources.opentrons.load import _download_ot_resource_file


class OfflineTests(unittest.TestCase):
  def test_offline_definitions(self):
    with (
      tempfile.TemporaryDirectory() as d,
      patch.dict(os.environ, {"PLR_OT_LABWARE_DIR": d}),
      patch("urllib.request.urlopen", side_effect=AssertionError("network")),
    ):
      Path(d, "fixture.json").write_text('{"name":"local"}')
      self.assertEqual(_download_ot_resource_file("fixture", False), {"name": "local"})
      with self.assertRaises(FileNotFoundError):
        _download_ot_resource_file("missing", False)
      with self.assertRaises(ValueError):
        _download_ot_resource_file("../fixture", False)
