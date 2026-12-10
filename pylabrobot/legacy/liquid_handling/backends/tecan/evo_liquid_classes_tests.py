"""Offline tests of the EVOware liquid class model and generator."""

import re
import runpy
import xml.etree.ElementTree as ET
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest  # type: ignore[import-not-found]

from pylabrobot.legacy.liquid_handling.backends.tecan.evo_liquid_classes import LiquidClassLibrary
from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import read_liquid_classes
from tools.make_resources.tc.make_evo_liquid_classes import write_classes

HERE = Path(__file__).parent


def required(parent: ET.Element, path: str) -> ET.Element:
  """Find an element required by the source fixture."""
  result = parent.find(path)
  assert result is not None, path
  return result


@pytest.mark.parametrize(
  "filename", ["evoware/DefaultLCs.XML", "evoware/CustomLCs.XML", "evoware_factory/DefaultLCs.XML"]
)
def test_generated_fields_match_xml(filename, tmp_path):
  path = HERE / "test_data" / filename
  output = tmp_path / "generated.py"
  write_classes(path, output)
  classes = runpy.run_path(str(output))["DEFAULT_LIQUID_CLASSES"]
  root = ET.fromstring(re.sub(r"<Signature [^>]*/>", "", path.read_text(encoding="utf-8-sig")))
  xml_classes = [
    lc
    for lc in root.iter("LiquidClass")
    if any(sub.get("tipType") in ("DiTi", "MCADiTi") for sub in lc.iter("SubClass"))
  ]
  assert len(classes) == len(xml_classes)
  for lc, node in zip(classes, xml_classes):
    assert lc.name == node.attrib["name"]
    lld = node.find("Global/LLD")
    assert lld is not None
    assert (lc.lld.mode, lc.lld.conductivity, lc.lld.speed, lc.lld.double_dist) == (
      int(lld.attrib["mode"]),
      int(lld.attrib["conductivity"]),
      float(lld.attrib["speed"]),
      float(lld.attrib["doubleDist"]),
    )
    assert lc.density == float(required(node, "Global/LAC").attrib["density"])
    subs = [s for s in node.iter("SubClass") if s.get("tipType") in ("DiTi", "MCADiTi")]
    assert len(lc.subclasses) == len(subs)
    for sub, xml in zip(lc.subclasses, subs):
      assert (sub.tip_type, sub.min_volume, sub.max_volume) == (
        xml.attrib["tipType"],
        float(xml.attrib["min"]),
        float(xml.attrib["max"]),
      )
      for label in ("single", "multi"):
        mode = sub.single if label == "single" else sub.multi
        key = label.title()
        a, d, c = (
          required(xml, f"{section}/{key}") for section in ("Aspirate", "Dispense", "Calibration")
        )
        assert (
          mode.aspirate_speed,
          mode.aspirate_delay,
          mode.dispense_speed,
          mode.breakoff_speed,
          mode.dispense_delay,
          mode.dispense_tag,
        ) == (
          float(a.attrib["speed"]),
          int(a.attrib["delay"]),
          float(d.attrib["speed"]),
          float(d.attrib["breakoff"]),
          int(d.attrib["delay"]),
          d.attrib["tag"] == "True",
        )
        for value, tag in ((mode.lead, "LAG"), (mode.trail, "TAG"), (mode.system_trail, "STAG")):
          assert (value.volume, value.speed) == (
            float(required(a, tag).attrib["volume"]),
            float(required(a, tag).attrib["speed"]),
          )
        assert (mode.excess, mode.excess_unit, mode.conditioning) == (
          float(required(a, "Excess").attrib["volume"]),
          int(required(a, "Excess").attrib["unit"]),
          float(required(a, "Conditioning").attrib["volume"]),
        )
        assert (mode.calibration.factor, mode.calibration.offset) == (
          float(c.attrib["factor"]),
          float(c.attrib["offset"]),
        )
      for section, pos, retract, mix in (
        ("Aspirate", sub.aspirate_lld, sub.aspirate_retract, sub.aspirate_mix),
        ("Dispense", sub.dispense_lld, sub.dispense_retract, sub.dispense_mix),
      ):
        detection, r, m = (required(xml, f"{section}/{tag}") for tag in ("LLD", "Retract", "Mix"))
        assert (pos.detect, pos.position, pos.offset) == (
          detection.attrib["detect"] == "True",
          int(detection.attrib["position"]),
          float(detection.attrib["offset"]),
        )
        assert (retract.position, retract.offset, retract.speed) == (
          int(r.attrib["position"]),
          float(r.attrib["offset"]),
          float(r.attrib["speed"]),
        )
        assert (mix.enabled, mix.position, mix.offset, mix.volume, mix.cycles) == (
          m.attrib["enabled"] == "True",
          int(m.attrib["position"]),
          float(m.attrib["offset"]),
          float(m.attrib["volume"]),
          int(m.attrib["cycles"]),
        )
      assert sub.exit_signal == (required(xml, "Aspirate/ExitSignal").attrib["detect"] == "True")
      assert sub.tip_touch_direction == int(
        required(xml, "Dispense/TipTouching").attrib["direction"]
      )
  assert classes == read_liquid_classes(path)
  if filename.startswith("evoware_factory"):
    assert classes == tuple(LiquidClassLibrary.defaults().get(lc.name) for lc in classes)
    assert len(classes) == 24


def test_custom_and_ranges():
  library = LiquidClassLibrary.defaults()
  custom = replace(library.get("Water free dispense"), name=">> Water Mix Gentle <<")
  library.add(custom)
  assert library.get(custom.name) == custom
  sc = library.subclass(custom.name, 10, "DiTi")
  assert sc.min_volume <= 10 < sc.max_volume
  with pytest.raises(ValueError):
    library.subclass(custom.name, -1, "DiTi")
  with pytest.raises(FrozenInstanceError):
    custom.name = "changed"  # type: ignore[misc]


def test_backend_builtin_classes_and_custom_object():
  from pylabrobot.legacy.liquid_handling.backends.tecan.EVO_backend import EVOBackend

  backend = EVOBackend()
  lc = backend.liquid_classes.get("Water free dispense")
  custom = replace(lc, name=">> Water Mix Gentle <<")
  backend.liquid_classes.add(custom)
  assert backend._liha_lc(custom, 100).name == custom.name
  assert backend._mca_liquid_class("DiTi 200ul MCA96", 100, custom).name == custom.name
