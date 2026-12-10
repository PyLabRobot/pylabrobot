"""Geometry planners accept sources independent of the EVOware parser."""

from pathlib import Path

from pylabrobot.legacy.liquid_handling.backends.tecan import evoware_config, liha, mca
from pylabrobot.legacy.liquid_handling.backends.tecan.liha_tests import WASH_WASTE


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
  machine = liha.LihaMachine.from_config(config)
  geo = liha.LihaGeometry(source, 2100, machine=machine)
  assert geo.xy(WASH_WASTE) == liha.Position(-18, 748, 90)
  assert geo.z(WASH_WASTE, "z_travel") == 690
  assert mca.McaGeometry(source).offsets == config.arms["MCA"]
  assert mca.McaGeometry(source).tip_length("DiTi_200ul_MCA96_tip") > 0
