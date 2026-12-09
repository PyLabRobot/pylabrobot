"""Read EVOware's instrument configuration (Carrier.cfg, evoware.inf).

EVOware stores every carrier and labware definition of an instrument in
``ProgramData/Tecan/EVOware/database/Carrier.cfg`` and arm offsets in
``evoware.inf``. Positions of an arm over labware follow from these values; for
the MCA96 (verified against EVOware USB captures):

  X = 250 * (grid - 1) + site_x + labware_x1 - carrier_x + XOfs
  Y = site_y + labware_y1 - carrier_y + YOfs
  Z = ZTransform + carrier_z + tip_length - labware_z

with ``labware_z`` one of the labware's z_travel / z_start / z_dispense / z_max
(1/10 mm, larger = deeper) and ``tip_length`` 0 for tip handling without tips.

Carrier.cfg records (semicolon separated, continuation lines start with 998):
  13;<carrier>;<id>/<?>;<x>/<y>/<z>;<?>/<?>;<n sites>;<?>;  + one 998 line per site:
     998;0;<w>/<h>;<site x>/<site y>/<site z>;;
  15;<labware>;0;<cols>/<rows>/<?>;<x1>/<y1>/<x2>/<y2>/<?>;<z_max>/<z_start>/<z_dispense>/<z_travel>;
     <area>;<positions>;...;<tip volume>;<tip length>;...
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple, Union

from pylabrobot.legacy.liquid_handling.backends.tecan.evo_liquid_classes import (
  AirGap,
  Calibration,
  GlobalLLD,
  LiquidClass,
  LiquidSubClass,
  Mix,
  PipettingValues,
  PositionLLD,
  Retract,
)
from pylabrobot.legacy.liquid_handling.backends.tecan.labware_records import (
  ArmOffsets,
  EvowareCarrier,
  EvowareLabware,
  EvowareSite,
)

if TYPE_CHECKING:
  from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_liquid_classes import (
    LiquidClassLibrary,
  )


@dataclass
class EvowareConfig:
  carriers: Dict[str, EvowareCarrier] = field(default_factory=dict)
  labware: Dict[str, EvowareLabware] = field(default_factory=dict)
  arms: Dict[str, ArmOffsets] = field(default_factory=dict)
  sections: Dict[str, Dict[str, str]] = field(default_factory=dict)  # evoware.inf, raw

  @property
  def carriers_by_id(self) -> Dict[int, EvowareCarrier]:
    return {c.id: c for c in self.carriers.values() if c.id is not None}

  def carrier(self, name: str) -> EvowareCarrier:
    try:
      return self.carriers[name]
    except KeyError:
      raise KeyError(f"carrier {name!r} not in EVOware configuration") from None

  def labware_def(self, name: str) -> EvowareLabware:
    try:
      return self.labware[name]
    except KeyError:
      raise KeyError(f"labware {name!r} not in EVOware configuration") from None

  def has_labware(self, name: str) -> bool:
    return name in self.labware

  def arm_offsets(self, name: str) -> ArmOffsets:
    return self.arms[name]


def _ints(text: str) -> List[int]:
  return [int(v) for v in text.split("/") if v.strip() != ""]


def parse_carrier_cfg(text: str, config: Optional[EvowareConfig] = None) -> EvowareConfig:
  config = config or EvowareConfig()
  lines = text.splitlines()
  i = 0
  while i < len(lines):
    parts = lines[i].split(";")
    kind = parts[0]
    if kind == "13" and len(parts) >= 7:
      ident = _ints(parts[2])[0]
      x, y, z = _ints(parts[3])[:3]
      n = int(parts[5])
      sites = []
      for site_line in lines[i + 1 : i + 1 + n]:
        sp = site_line.split(";")
        w, d = _ints(sp[2])[:2]
        sx, sy, sz = _ints(sp[3])[:3]
        sites.append(EvowareSite(sx, sy, sz, w, d))
      config.carriers[parts[1]] = EvowareCarrier(parts[1], ident, x, y, z, tuple(sites))
      i += 1 + n
      continue
    if kind == "15" and len(parts) >= 15:
      cols, rows = _ints(parts[3])[:2]
      x1, y1, x2, y2 = _ints(parts[4])[:4]
      z_max, z_start, z_dispense, z_travel = _ints(parts[5])[:4]
      config.labware[parts[1]] = EvowareLabware(
        parts[1],
        cols,
        rows,
        x1,
        y1,
        x2,
        y2,
        z_max,
        z_start,
        z_dispense,
        z_travel,
        float(parts[6]),
        int(parts[13]),
        int(parts[14]),
        int(parts[7]),
      )
    i += 1
  return config


def parse_evoware_inf(text: str, config: Optional[EvowareConfig] = None) -> EvowareConfig:
  """Arm offsets (``XOfs``, ``YOfs``, ``ZTransform``) per ``[section]``; every
  section's raw ``key=value`` pairs are kept in ``config.sections``."""
  config = config or EvowareConfig()
  section: Optional[str] = None
  values: Dict[str, str] = {}

  def flush():
    if section:
      config.sections[section] = dict(values)
    if section and {"XOfs", "YOfs", "ZTransform"} <= values.keys():
      config.arms[section] = ArmOffsets(
        int(values["XOfs"]), int(values["YOfs"]), int(values["ZTransform"])
      )

  for raw in text.splitlines():
    line = raw.strip()
    if line.startswith("[") and line.endswith("]"):
      flush()
      section, values = line[1:-1], {}
    elif "=" in line and not line.startswith(";"):
      k, v = line.split("=", 1)
      values[k.strip()] = v.strip()
  flush()
  return config


def load(database_dir: Union[str, Path]) -> EvowareConfig:
  """Load ``Carrier.cfg`` and ``evoware.inf`` from an EVOware ``database`` folder."""
  d = Path(database_dir)
  config = parse_carrier_cfg((d / "Carrier.cfg").read_text(encoding="latin-1"))
  return parse_evoware_inf((d / "evoware.inf").read_text(encoding="latin-1"), config)


def parse_ewt_layout(text: str) -> Dict[int, Tuple[int, List[Tuple[int, str, str]]]]:
  """Worktable (.ewt / embedded in .esc): {grid: (carrier id, [(site, labware, label)])}.

  Grid numbering as in EVOware scripts (first grid = 1).
  """
  lines = text.splitlines()
  start = next(n for n, line in enumerate(lines) if line.startswith("999;"))
  ids = lines[start + 1].split(";")
  carriers = {index - 1: int(c) for index, c in enumerate(ids) if c not in ("", "-1")}
  layout: Dict[int, Tuple[int, List[Tuple[int, str, str]]]] = {}
  j, block = start + 2, 0
  while j < len(lines) and lines[j].startswith("998;") and block <= len(ids):
    parts = lines[j].split(";")
    n = int(parts[1]) if parts[1].isdigit() else 0
    if block >= 1 and n > 0:
      labels = lines[j + 1].split(";")[1 : 1 + n]
      grid = block
      items = [
        (s + 1, name, label)
        for s, (name, label) in enumerate(zip(parts[2 : 2 + n], labels))
        if name
      ]
      if grid in carriers:
        layout[grid] = (carriers[grid], items)
      j += 2
    else:
      j += 1
    block += 1
  for grid, ident in carriers.items():
    layout.setdefault(grid, (ident, []))
  return layout


# --- liquid classes (DefaultLCs.XML, CustomLCs.XML) -----------------------------------------------

LIQUID_CLASS_TIP_TYPES = ("DiTi", "MCADiTi")
"""Sub-class tip types the EVO backend supports: LiHa and MCA96 disposable tips."""


def _node(parent: ET.Element, path: str) -> ET.Element:
  """Find a required XML element."""
  result = parent.find(path)
  if result is None:
    raise ValueError(f"missing {path} in {parent.tag}")
  return result


def _gap(parent: ET.Element, path: str) -> AirGap:
  """Parse an air gap."""
  a = _node(parent, path).attrib
  return AirGap(float(a["volume"]), float(a["speed"]))


def _mode(sub: ET.Element, name: str) -> PipettingValues:
  """Parse pipetting values for one mode."""
  a = _node(sub, f"Aspirate/{name}")
  d = _node(sub, f"Dispense/{name}").attrib
  c = _node(sub, f"Calibration/{name}").attrib
  excess = _node(a, "Excess").attrib
  return PipettingValues(
    float(a.attrib["speed"]),
    int(a.attrib["delay"]),
    _gap(a, "LAG"),
    _gap(a, "TAG"),
    _gap(a, "STAG"),
    float(excess["volume"]),
    int(excess["unit"]),
    float(_node(a, "Conditioning").attrib["volume"]),
    float(d["speed"]),
    float(d["breakoff"]),
    int(d["delay"]),
    d["tag"] == "True",
    Calibration(float(c["factor"]), float(c["offset"])),
  )


def _position(sub: ET.Element, path: str) -> PositionLLD:
  """Parse detection and position."""
  a = _node(sub, path).attrib
  return PositionLLD(a["detect"] == "True", int(a["position"]), float(a["offset"]))


def _retract(sub: ET.Element, path: str) -> Retract:
  """Parse retraction settings."""
  a = _node(sub, path).attrib
  return Retract(int(a["position"]), float(a["offset"]), float(a["speed"]))


def _mix(sub: ET.Element, path: str) -> Mix:
  """Parse mix settings."""
  a = _node(sub, path).attrib
  return Mix(
    a["enabled"] == "True",
    int(a["position"]),
    float(a["offset"]),
    float(a["volume"]),
    int(a["cycles"]),
  )


def liquid_subclass_from_xml(sub: ET.Element) -> LiquidSubClass:
  """A ``<SubClass>`` element as a model sub-class."""
  a = sub.attrib
  return LiquidSubClass(
    a["tipType"],
    float(a["min"]),
    float(a["max"]),
    _mode(sub, "Single"),
    _mode(sub, "Multi"),
    _position(sub, "Aspirate/LLD"),
    _retract(sub, "Aspirate/Retract"),
    _mix(sub, "Aspirate/Mix"),
    _position(sub, "Dispense/LLD"),
    _retract(sub, "Dispense/Retract"),
    _mix(sub, "Dispense/Mix"),
    _node(sub, "Aspirate/ExitSignal").attrib["detect"] == "True",
    int(_node(sub, "Dispense/TipTouching").attrib["direction"]),
  )


def global_lld_from_xml(global_: ET.Element) -> GlobalLLD:
  """The ``<Global>`` element's liquid detection settings."""
  lld = _node(global_, "LLD").attrib
  return GlobalLLD(
    int(lld["mode"]), int(lld["conductivity"]), float(lld["speed"]), float(lld["doubleDist"])
  )


def read_liquid_classes(
  path: Union[str, Path], tip_types: Tuple[str, ...] = LIQUID_CLASS_TIP_TYPES
) -> Tuple[LiquidClass, ...]:
  """EVOware liquid classes (DefaultLCs.XML or CustomLCs.XML) with their sub-classes for
  ``tip_types``; classes without such a sub-class are left out."""
  text = Path(path).read_text(encoding="utf-8-sig")
  root = ET.fromstring(re.sub(r"<Signature [^>]*/>", "", text))  # signatures hold invalid refs
  return tuple(
    liquid_class_from_xml(lc, tip_types)
    for lc in root.iter("LiquidClass")  # CustomLCs.XML also holds an <EVOware> header
    if any(sub.attrib.get("tipType") in tip_types for sub in lc.iter("SubClass"))
  )


def liquid_class_from_xml(
  lc: ET.Element, tip_types: Tuple[str, ...] = LIQUID_CLASS_TIP_TYPES
) -> LiquidClass:
  """A ``<LiquidClass>`` element with its sub-classes for ``tip_types``."""
  return LiquidClass(
    lc.attrib["name"],
    global_lld_from_xml(_node(lc, "Global")),
    float(_node(lc, "Global/LAC").attrib["density"]),
    tuple(
      liquid_subclass_from_xml(sub)
      for sub in lc.iter("SubClass")
      if sub.attrib["tipType"] in tip_types
    ),
  )


def liquid_class_library(*files: Union[str, Path]) -> "LiquidClassLibrary":
  """A library of the classes in ``files``; a class in a later file replaces one of the same
  name (CustomLCs.XML after DefaultLCs.XML). Missing files are skipped."""
  from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_liquid_classes import (
    LiquidClassLibrary,
  )

  library = LiquidClassLibrary()
  for f in files:
    if Path(f).exists():
      for lc in read_liquid_classes(f):
        library.add(lc, Path(f).name)
  return library


def load_liquid_classes(database_dir: Union[str, Path]) -> "LiquidClassLibrary":
  """The liquid classes of an EVOware ``database`` folder."""
  d = Path(database_dir)
  return liquid_class_library(d / "DefaultLCs.XML", d / "CustomLCs.XML")
