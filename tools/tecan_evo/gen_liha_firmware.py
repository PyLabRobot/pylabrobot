"""Generate liha_firmware_commands.py (LiHa command table + one method per command) from test_data/liha_spec.

Usage:
  python tools/tecan_evo/gen_liha_firmware.py [--check]

--check exits 1 if the generated file on disk differs from what would be generated (no write).
The output is passed through `ruff format` (the repo pins ruff==0.15.4); set RUFF=/path/to/ruff if
ruff is not on PATH.

Commands with status "excluded" are skipped entirely: they get no table entry and no method
(no memory-write or calibration command on any arm). The pass-through
"T" is hand-written in liha_firmware.py (whitelist of read-only subdevice reports).
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

TECAN = Path(__file__).resolve().parents[2] / "pylabrobot/legacy/liquid_handling/backends/tecan"
SPEC = TECAN / "test_data" / "liha_spec"
OUT = TECAN / "liha_firmware_commands.py"

METHOD = {
  "RFV": "report_firmware_version",
  "RDF": "report_diagnostics",
  "RGD": "report_global_data",
  "RED": "report_flash_data",
  "RDA": "report_device_allocation",
  "RKA": "report_keep_alive",
  "RSU": "report_stack_usage",
  "RBT": "report_board_temperature",
  "RSL": "report_second_liha",
  "RNT": "report_number_of_tips",
  "RSD": "report_lower_diti_eject_present",
  "RDE": "report_lower_diti_eject_status",
  "RST": "report_lower_diti_eject_positions",
  "RDT": "report_diti_discard_aspirate",
  "RYS": "report_y_space_minimum",
  "RYB": "report_y_backlash_z_overdrive",
  "RPX": "report_x_parameter",
  "RPY": "report_y_parameter",
  "RPZ": "report_z_parameter",
  "RTG": "report_tip_guard",
  "RVZ": "report_z_values",
  "RGZ": "report_z_force_parameters",
  "RFP": "report_force_parameter",
  "RTL": "report_search_z_start",
  "RML": "report_search_z_max",
  "RBL": "report_search_submerge",
  "RDL": "report_search_retract_distance",
  "RDR": "report_clot_retract_distance",
  "RSR": "report_clot_retract_speed",
  "RLR": "report_clot_limit",
  "RDM": "report_detection_mode",
  "RLA": "report_detection_acceleration",
  "RTZ": "report_tracking_distance",
  "RTS": "report_tip_status",
  "RSM": "report_smooth_move_mode",
  "REE": "report_extended_error",
  "RDX": "report_x_diagnostics",
  "RDY": "report_y_diagnostics",
  "RDZ": "report_z_diagnostics",
  "RYR": "report_y_auto_range",
  "RHS": "report_enhanced_speed",
  "RBK": "report_z_brake",
  "RXT": "report_discard_offset",
  "RPP": "report_plunger_parameter",
  "RDS": "report_dilutor_errors",
  "RDD": "report_dilutor_drive_status",
  "RYV": "report_syringe_volume",
  "RAP": "report_plld_aspirate_parameters",
  "RDP": "report_plld_dispense_parameters",
  "RVP": "report_pmp_pressure",
  "RPE": "report_pmp_error_handling",
  "SHZ": "set_z_travel_height",
  "STZ": "set_tracking_distance",
  "SSL": "set_search_speed",
  "SSX": "set_x_slow_speed",
  "SSY": "set_y_slow_speed",
  "SSZ": "set_z_slow_speed",
  "SPS": "set_pierce_parameters",
  "SFP": "set_force_parameter",
  "SSP": "set_pick_parameters",
  "SSD": "set_discard_parameters",
  "SDE": "switch_lower_diti_eject",
  "SDT": "set_diti_discard_aspirate",
  "STL": "set_search_z_start",
  "SML": "set_search_z_max",
  "SBL": "set_search_submerge",
  "SDL": "set_search_retract_distance",
  "SDR": "set_clot_retract_distance",
  "SSR": "set_clot_retract_speed",
  "SLR": "set_clot_limit",
  "SDM": "set_detection_mode",
  "SLA": "set_detection_acceleration",
  "STM": "set_tip_monitoring",
  "SFX": "set_x_move_parameters",
  "SFY": "set_y_move_parameters",
  "SFZ": "set_z_move_parameters",
  "SSM": "set_smooth_move_mode",
  "SEP": "set_plunger_end_speed",
  "SPP": "set_plunger_stop_speed",
  "STP": "set_plunger_start_speed",
  "SAP": "set_plld_aspirate_parameters",
  "SDP": "set_plld_dispense_parameters",
  "SVP": "set_pressure_overrun_limit",
  "SPE": "set_pmp_error_handling",
  "PIA": "initialize_all_axes",
  "PIB": "pre_initialize",
  "PIX": "initialize_x",
  "PIY": "initialize_y",
  "PIZ": "initialize_z",
  "PAA": "move_absolute",
  "PXZ": "move_absolute_xz_fast",
  "PAX": "move_absolute_x",
  "PAY": "move_absolute_y",
  "PSY": "move_y_spacing",
  "PAZ": "move_absolute_z",
  "PRX": "move_relative_x",
  "PRY": "move_relative_y",
  "PRZ": "move_relative_z",
  "PCX": "move_relative_x_increments",
  "PCY": "move_relative_y_increments",
  "PTG": "move_tip_guard",
  "MAX": "move_absolute_x_slow",
  "MAY": "move_absolute_y_slow",
  "MAZ": "move_absolute_z_slow",
  "MAA": "move_absolute_slow",
  "MRX": "move_relative_x_slow",
  "MRY": "move_relative_y_slow",
  "MRZ": "move_relative_z_slow",
  "MDT": "detect_liquid",
  "MET": "detect_liquid_stay_on_error",
  "MCT": "check_clot",
  "APT": "pierce",
  "AGT": "get_diti",
  "ADT": "discard_diti",
  "AST": "discard_diti_lower_eject",
  "AXT": "discard_diti_8plus1",
  "BMX": "stop_x",
  "BMY": "stop_y",
  "BMZ": "stop_z",
  "BMA": "stop_all",
  "MSD": "spiral_move",
  "PPR": "move_plunger_relative",
  "PPA": "move_plunger_absolute",
  "MTR": "move_tracking_relative",
  "PID": "initialize_plunger",
  "PVL": "move_valve",
  "AHS": "start_pinch_valve",
  "APS": "start_piezo_pump",
  "ADV": "dispense_piezo_volume",
}
HANDWRITTEN = {"T"}
RENAME_ARG = {"type": "type_"}


def arg_name(name: str) -> str:
  s = re.sub(r"[^A-Za-z0-9]", "", name)
  s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", s).lower()
  return RENAME_ARG.get(s, s)


def bound_text(p) -> str:
  if "allowed" in p:
    return "one of " + ", ".join(map(str, p["allowed"]))
  if "allowed_range" in p:
    return " or ".join(f"{lo}..{hi}" if lo != hi else str(lo) for lo, hi in p["allowed_range"])
  if "min" in p or "max" in p:
    return f"{p.get('min', '?')}..{p.get('max', '?')}"
  return "see spec"


def param_entry(p):
  def num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None

  default = p.get("default")
  optional = bool(p.get("optional"))
  return {
    "name": p["name"],
    "arg": arg_name(p["name"]),
    "count": p.get("count", 1),
    "min": num(p.get("min")),
    "max": num(p.get("max")),
    "bound": bound_text(p),
    "allowed": p.get("allowed"),
    "allowed_range": p.get("allowed_range"),
    "excluded_values": p.get("excluded_values"),
    "optional": optional,
    "required": not optional and default is None,
    "excluded": bool(p.get("excluded")),
    "unit": p.get("unit"),
  }


def load():
  out = []
  for path in sorted(SPEC.glob("4.*.json")):
    for c in json.loads(path.read_text())["commands"]:
      if c["status"] == "excluded" or c["code"] in HANDWRITTEN:
        continue
      out.append(c)
  return out


def docstring(c, params) -> str:
  lines = [f"{c['code']}: {c['name']} (spec 392736 V1.80 p. {c['page']}).", ""]
  shown = [p for p in params if not p["excluded"]]
  if shown:
    lines.append("Args:")
    for p, raw in zip(params, c["params"]):
      if p["excluded"]:
        continue
      kind = f"list of up to {p['count']}" if p["count"] > 1 else "int"
      flags = (
        "optional, keeps current"
        if p["optional"]
        else ("required" if p["required"] else f"default {raw.get('default')}")
      )
      unit = f" [{p['unit']}]" if p["unit"] else ""
      desc = f" {raw['description']}" if raw.get("description") else ""
      lines.append(f"  {p['arg']}: {raw['name']}, {kind}, {p['bound']}{unit}; {flags}.{desc}")
  if c.get("response"):
    lines += ["", f"Response: {json.dumps(c['response'], ensure_ascii=True)}"]
  lines += ["", f"Return codes: {', '.join(map(str, c['return_codes']))}."]
  if c["status"] == "hardware_option":
    lines.append(
      f"Hardware option '{c['option']}': refused unless declared in LihaFirmware(options=...)."
    )
  if c.get("moves_x"):
    lines.append("Moves the X axis: the caller must clear the X path of the other arms first.")
  if c.get("untested"):
    lines.append("NOT TESTED on hardware.")
  excluded = [p["name"] for p in c["params"] if p.get("excluded")]
  if excluded:
    lines.append(f"Never sent (TECAN-internal calibration parameters): {', '.join(excluded)}.")
  if c.get("note"):
    lines += ["", c["note"]]
  wrapped = []
  for line in lines:
    while len(line) > 100:
      cut = line.rfind(" ", 0, 100)
      cut = cut if cut > 20 else 100
      wrapped.append(line[:cut])
      line = "    " + line[cut:].lstrip() if line.startswith("  ") else line[cut:].lstrip()
    wrapped.append(line)
  clean = [w.replace('"""', "'''").replace("\\", "/") for w in wrapped]
  body = clean[0] + "".join(("\n    " + w) if w else "\n" for w in clean[1:])
  return f'    """{body}\n    """'


def method(c, params) -> str:
  args, call = ["self"], []
  exposed = [p for p in params if not p["excluded"]]
  # Required parameters first so they can be positional; all others keyword with None default.
  first_optional = next((i for i, p in enumerate(exposed) if not p["required"]), len(exposed))
  if any(p["required"] for p in exposed[first_optional:]):
    # A required parameter after an omissible one: make everything keyword-only to stay unambiguous.
    args.append("*")
    first_optional = 0
  for i, p in enumerate(exposed):
    t = "Optional[Sequence[Optional[int]]]" if p["count"] > 1 else "Optional[int]"
    if p["required"]:
      args.append(f"{p['arg']}: {'Sequence[Optional[int]]' if p['count'] > 1 else 'int'}")
    else:
      args.append(f"{p['arg']}: {t} = None")
    call.append(p["arg"])
  sig = ", ".join(args)
  call_args = ", ".join([repr(c["code"])] + call)
  return f"  async def {METHOD[c['code']]}({sig}):\n{docstring(c, params)}\n    return await self.execute({call_args})\n"


def generate() -> str:
  cmds = load()
  missing = sorted(c["code"] for c in cmds if c["code"] not in METHOD)
  if missing:
    raise SystemExit(f"no method name for: {missing}")
  table, methods = {}, []
  for c in cmds:
    params = [param_entry(p) for p in c["params"]]
    table[c["code"]] = {
      "method": METHOD[c["code"]],
      "name": c["name"],
      "page": c["page"],
      "status": c["status"],
      "option": c.get("option"),
      "moves_x": bool(c.get("moves_x")),
      "untested": bool(c.get("untested")),
      "params": params,
    }
    methods.append(method(c, params))
  head = (
    '"""LiHa (C5) firmware command table and methods.\n\n'
    "GENERATED by tools/tecan_evo/gen_liha_firmware.py from test_data/liha_spec/*.json (spec 392736 V1.80).\n"
    "Do not edit by hand: change the JSON, then regenerate.\n\n"
    "Excluded commands (flash writes, calibration, machine configuration, service) are not in this file.\n"
    '"""\n'
    "from typing import Any, Dict, Optional, Sequence\n\n"
    f"COMMANDS: Dict[str, Dict[str, Any]] = {pformat(table)}\n\n\n"
    "class LihaCommandsMixin:\n"
    '  """One method per LiHa command; all validation is in LihaFirmware.execute."""\n\n'
    "  async def execute(self, code: str, *values):  # pragma: no cover - implemented by LihaFirmware\n"
    "    raise NotImplementedError\n\n"
  )
  return head + "\n".join(methods)


def pformat(obj, indent=0) -> str:
  pad = "  " * (indent + 1)
  if isinstance(obj, dict):
    if not obj:
      return "{}"
    if indent >= 3:
      return "{" + ", ".join(f"{k!r}: {pformat(v, indent + 1)}" for k, v in obj.items()) + "}"
    items = [f"{pad}{k!r}: {pformat(v, indent + 1)}," for k, v in obj.items()]
    return "{\n" + "\n".join(items) + "\n" + "  " * indent + "}"
  if isinstance(obj, list):
    if indent >= 2 and all(not isinstance(v, (dict, list)) for v in obj):
      return "[" + ", ".join(pformat(v, indent + 1) for v in obj) + "]"
    if not obj:
      return "[]"
    if all(isinstance(v, list) for v in obj):
      return "[" + ", ".join(pformat(v, indent + 1) for v in obj) + "]"
    items = [f"{pad}{pformat(v, indent + 1)}," for v in obj]
    return "[\n" + "\n".join(items) + "\n" + "  " * indent + "]"
  return repr(obj)


def ruff_format(text: str) -> str:
  ruff = os.environ.get("RUFF") or shutil.which("ruff")
  if not ruff:
    raise SystemExit("ruff not found: set RUFF=/path/to/ruff (repo pins ruff==0.15.4)")
  done = subprocess.run(
    [ruff, "format", "--stdin-filename", str(OUT), "-"],
    input=text,
    capture_output=True,
    text=True,
    cwd=TECAN,
    check=True,
  )
  return done.stdout


def main() -> int:
  ap = argparse.ArgumentParser()
  ap.add_argument("--check", action="store_true")
  args = ap.parse_args()
  text = ruff_format(generate())
  if args.check:
    same = OUT.exists() and OUT.read_text() == text
    print("up to date" if same else f"OUT OF DATE: {OUT}")
    return 0 if same else 1
  OUT.write_text(text)
  print(f"wrote {OUT} ({len(text.splitlines())} lines)")
  return 0


if __name__ == "__main__":
  sys.exit(main())
