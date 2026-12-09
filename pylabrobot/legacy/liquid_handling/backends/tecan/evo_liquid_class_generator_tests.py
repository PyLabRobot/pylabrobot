"""Tests for the EVOware liquid class generator."""

import copy
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import read_liquid_classes
from tools.make_resources.tc.make_evo_liquid_classes import write_classes


def test_generator_omits_classes_without_supported_subclasses(tmp_path: Path) -> None:
  """Keep supported subclasses, but omit unsupported-only and empty classes."""
  source = Path(__file__).parent / "test_data/evoware/DefaultLCs.XML"
  # The source contains an EVOware signature that is not well-formed XML.

  root = ET.fromstring(re.sub(r"<Signature [^>]*/>", "", source.read_text(encoding="utf-8-sig")))
  original = next(
    lc
    for lc in root.iter("LiquidClass")
    if any(sub.attrib["tipType"] in ("DiTi", "MCADiTi") for sub in lc.iter("SubClass"))
  )
  mixed = copy.deepcopy(original)
  mixed.set("name", "mixed")
  supported = next(
    sub for sub in mixed.iter("SubClass") if sub.attrib["tipType"] in ("DiTi", "MCADiTi")
  )
  unsupported = copy.deepcopy(supported)
  unsupported.set("tipType", "Unsupported")
  mixed.append(unsupported)
  unsupported_only = copy.deepcopy(original)
  unsupported_only.set("name", "unsupported")
  for sub in unsupported_only.iter("SubClass"):
    sub.set("tipType", "Unsupported")
  empty = ET.Element("LiquidClass", name="empty")
  test_root = ET.Element("LiquidClasses")
  test_root.extend((mixed, unsupported_only, empty))
  xml = tmp_path / "classes.xml"
  ET.ElementTree(test_root).write(xml, encoding="utf-8")

  classes = read_liquid_classes(xml)
  assert [lc.name for lc in classes] == ["mixed"]
  assert classes[0].subclasses
  assert all(sub.tip_type in ("DiTi", "MCADiTi") for sub in classes[0].subclasses)
  output = tmp_path / "defaults.py"
  write_classes(xml, output)
  assert "unsupported" not in output.read_text(encoding="utf-8")
  assert "'empty'" not in output.read_text(encoding="utf-8")
