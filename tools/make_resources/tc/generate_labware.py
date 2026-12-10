"""Generate standalone Tecan labware factories from a Carrier.cfg file.

The Y size is the depth of the first allowed site present in the configuration,
or an explicitly supplied site depth. Item centres are measured from its rear.
Other footprint and item dimensions are approximations, not measurements.
"""

import argparse
import json
import keyword
import re
import sys
from pathlib import Path
from typing import Optional, Sequence

from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import parse_carrier_cfg


def factory_name(name: str) -> str:
  """Convert a labware name to a Python identifier."""
  result = re.sub(r"\W+", "_", name).strip("_")
  if not result or result[0].isdigit() or keyword.iskeyword(result):
    result = "_" + result
  return result


def site_depths(text: str) -> dict[str, float]:
  """Find the first available allowed carrier site for each labware."""
  config = parse_carrier_cfg(text)
  carriers = config.carriers_by_id
  depths: dict[str, float] = {}
  name = None
  remaining = 0
  for line in text.splitlines():
    parts = line.split(";")
    if parts[0] == "15":
      name = parts[1]
      remaining = int(parts[21]) if len(parts) > 21 and parts[21].isdigit() else 0
    elif name is not None and remaining and parts[0] == "998":
      remaining -= 1
      if len(parts) < 3 or not parts[1].isdigit() or len(parts[2]) < 5:
        continue
      carrier = carriers.get(int(parts[1]))
      if carrier is None or name in depths:
        continue
      mask = parts[2][4:]
      for index, site in enumerate(carrier.sites):
        byte_index, bit = divmod(index, 6)
        if byte_index < len(mask) and (ord(mask[byte_index]) - 48) & (1 << bit):
          if site.depth > 0:
            depths[name] = site.depth / 10
            break
    elif parts[0] != "998":
      name = None
      remaining = 0
  return depths


def generate(
  text: str, names: Optional[Sequence[str]] = None, site_depth: Optional[float] = None
) -> str:
  """Return Python factories for the selected labware records."""
  records = parse_carrier_cfg(text).labware
  depths = site_depths(text)
  selected = list(records) if names is None else list(names)
  missing = set(selected) - records.keys()
  if missing:
    raise ValueError(f"Labware not found: {sorted(missing)}")
  identifiers = [factory_name(name) for name in selected]
  if len(set(identifiers)) != len(identifiers):
    raise ValueError("Labware names produce duplicate Python identifiers")
  lines = [
    '"""Tecan labware generated from Carrier.cfg; footprint dimensions are approximations."""',
    "",
    "from pylabrobot.resources import Well, create_ordered_items_2d",
    "from pylabrobot.resources.tecan.plates import TecanPlate",
    "from pylabrobot.resources.tecan.tecan_resource import TipPositions",
    "from pylabrobot.resources.tecan.tip_creators import TecanTip, TipType",
    "from pylabrobot.resources.tecan.tip_racks import TecanTipRack",
    "from pylabrobot.resources.tecan.trash import TecanTrash",
    "from pylabrobot.resources.tip_rack import TipSpot",
  ]
  for name, identifier in zip(selected, identifiers):
    r = records[name]
    if r.columns < 1 or r.rows < 1 or r.x2 < r.x1 or r.y2 < r.y1:
      raise ValueError(f"Unsupported labware geometry: {name}")
    size_x = max((r.x1 + r.x2) / 10, 0.1)
    size_y = site_depth if site_depth is not None else depths.get(name)
    if size_y is None or size_y <= 0:
      raise ValueError(f"No allowed site depth for {name}; provide site_depth")
    size_z = max((r.z_max - r.z_start) / 10, 0.0)
    rack = "DiTi" in name and r.tip_volume > 0
    trash = r.columns == 1 and ("waste" in name.lower() or "cleaner" in name.lower())
    positions = r.columns == 1 and (r.positions > 1 or trash)
    if (r.positions > 1 and not positions) or (not rack and (r.tip_volume or r.tip_length)):
      raise ValueError(f"Unsupported labware metadata: {name}")
    kind = "TecanTipRack" if rack else "TecanTrash" if trash else "TecanPlate"
    lines.extend(
      [
        "",
        "",
        f"def {identifier}(name: str) -> {kind}:",
        f'  """Create {name}."""',
        f"  return {kind}(",
        "    name=name,",
        f"    model={name!r},",
        f"    size_x={size_x!r},",
        f"    size_y={size_y!r},",
        f"    size_z={size_z!r},",
        f"    z_max={r.z_max!r},",
        f"    z_start={r.z_start!r},",
        f"    z_dispense={r.z_dispense!r},",
        f"    z_travel={r.z_travel!r},",
        f"    area={r.area!r},",
      ]
    )
    if positions:
      lines.append(
        f"    tip_positions=TipPositions({max(1, r.positions // r.rows)}, {r.rows}, {r.x1 / 10!r}, {size_y - r.y1 / 10!r}, {r.x2 / 10!r}, {size_y - r.y2 / 10!r}, count={r.positions}),"
      )
      if not trash:
        lines.append(
          f"    ordered_items=create_ordered_items_2d(Well, name_prefix=name, num_items_x=1, num_items_y=1, dx=0, dy=0, dz=0, item_dx=0, item_dy=0, size_x={size_x!r}, size_y={size_y!r}, size_z={size_z!r}, cross_section_type='rectangle'),"
        )
    else:
      pitch_x = (r.x2 - r.x1) / 10 / (r.columns - 1) if r.columns > 1 else 0.1
      pitch_y = (r.y2 - r.y1) / 10 / (r.rows - 1) if r.rows > 1 else 0.1
      width = max(pitch_x, 0.1)
      depth = max(pitch_y, 0.1)
      lines.extend(
        [
          "    ordered_items=create_ordered_items_2d(",
          "      TipSpot," if rack else "      Well,",
          "      name_prefix=name,",
          f"      num_items_x={r.columns},",
          f"      num_items_y={r.rows},",
          f"      dx={r.x1 / 10 - width / 2!r},",
          f"      dy={size_y - r.y2 / 10 - depth / 2!r},",
          "      dz=0,",
          f"      item_dx={pitch_x!r},",
          f"      item_dy={pitch_y!r},",
          f"      size_x={width!r},",
          f"      size_y={depth!r},",
        ]
      )
      if rack:
        lines.append(
          f"      make_tip=lambda name: TecanTip(name=name, model={identifier + '_tip'!r}, diameter={width!r}, has_filter={'Filter' in name!r}, size_z={r.tip_length / 10!r}, maximal_volume={r.tip_volume!r}, tip_type=TipType.DITI),"
        )
      else:
        lines.append(f"      size_z={size_z!r},")
        lines.append("      cross_section_type='rectangle',")
      lines.append("    ),")
    lines.append("  )")
  return "\n".join(lines) + "\n"


def rejection_report(
  text: str, names: Optional[Sequence[str]] = None, site_depth: Optional[float] = None
) -> dict[str, str]:
  """Return a reason for each selected record that cannot be generated."""
  selected = list(parse_carrier_cfg(text).labware) if names is None else list(names)
  rejected: dict[str, str] = {}
  identifiers: dict[str, str] = {}
  for name in selected:
    identifier = factory_name(name)
    if identifier in identifiers:
      rejected[name] = f"Python identifier conflicts with {identifiers[identifier]}"
      continue
    identifiers[identifier] = name
    try:
      generate(text, [name], site_depth)
    except ValueError as exc:
      rejected[name] = str(exc)
  return rejected


def main() -> None:
  """Generate a Python module from a Carrier.cfg path."""
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("carrier_cfg", type=Path)
  parser.add_argument("output", type=Path)
  parser.add_argument("names", nargs="*")
  parser.add_argument("--site-depth", type=float)
  args = parser.parse_args()
  text = args.carrier_cfg.read_text(encoding="latin-1")
  rejected = rejection_report(text, args.names or None, args.site_depth)
  if rejected:
    print(json.dumps(rejected, indent=2), file=sys.stderr)
    raise SystemExit(1)
  args.output.write_text(generate(text, args.names or None, args.site_depth))


if __name__ == "__main__":
  main()
