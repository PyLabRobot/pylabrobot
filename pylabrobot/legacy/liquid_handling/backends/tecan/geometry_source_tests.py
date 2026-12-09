"""Geometry planners accept sources independent of the EVOware parser."""

from pathlib import Path

from pylabrobot.legacy.liquid_handling.backends.tecan import evoware_config, mca


class GeometrySource:
  def __init__(self, config):
    self._config = config

  def carrier(self, name):
    return self._config.carrier(name)

  def labware_def(self, name):
    return self._config.labware_def(name)

  def has_labware(self, name):
    return name in self._config.labware

  def arm_offsets(self, name):
    return self._config.arms[name]


def test_planners_accept_independent_geometry_source():
  config = evoware_config.load(Path(__file__).parent / "test_data" / "evoware")
  source = GeometrySource(config)
  assert mca.McaGeometry(source).offsets == config.arms["MCA"]
  assert mca.McaGeometry(source).tip_length("DiTi_200ul_MCA96_tip") > 0
