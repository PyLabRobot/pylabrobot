"""Generate the EVO backend's default liquid classes from an EVOware DefaultLCs.XML.

  python tools/make_resources/tc/make_evo_liquid_classes.py DefaultLCs.XML \\
    pylabrobot/legacy/liquid_handling/backends/tecan/evo_liquid_class_defaults.py
"""

import argparse
from pathlib import Path

from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import read_liquid_classes


def write_classes(path: Path, output: Path) -> None:
  """Write a reproducible Python data module."""
  classes = read_liquid_classes(path)
  lines = [
    '"""Generated EVOware liquid class definitions; do not edit by hand."""',
    "",
    "from pylabrobot.legacy.liquid_handling.backends.tecan.evo_liquid_classes import (",
    *(
      f"  {name},"
      for name in (
        "AirGap",
        "Calibration",
        "GlobalLLD",
        "LiquidClass",
        "LiquidSubClass",
        "Mix",
        "PipettingValues",
        "PositionLLD",
        "Retract",
      )
    ),
    ")",
    "",
    "# fmt: off",
    "DEFAULT_LIQUID_CLASSES = (",
  ]
  for lc in classes:
    lines.append(f"  LiquidClass({lc.name!r}, {lc.lld!r}, {lc.density!r}, (")
    lines.extend(f"    {sub!r}," for sub in lc.subclasses)
    lines.append("  )),")
  lines.extend([")", "# fmt: on", ""])
  output.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
  """Generate a Python module from the requested XML file."""
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("xml", type=Path)
  parser.add_argument("output", type=Path)
  args = parser.parse_args()
  write_classes(args.xml, args.output)


if __name__ == "__main__":
  main()
