"""Tests for the reply parsers, on the replies of a CLARIOstar Plus on firmware 2.11.

``test_data/reader_firmware_2_11.json`` holds two sessions with that reader with synthetic identifiers and unused EEPROM bytes cleared: ``info``
(INIT, then read-only requests: the EEPROM, firmware limits, temperature
monitoring) and ``read`` (INIT, then an absorbance read at 450 and 600 nm of an empty Nunc 96-well
plate, Voyager's RUN for BMG's "NUNC 96" plate definition, then the drawer out).  Each entry is a
command with its reply and the STATUS replies that followed it, repeats collapsed; ``not_initialized``
is the STATUS reply of the reader just after power-on.
"""

import json
import os
import statistics
import unittest
from typing import Any, Dict, List

from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses import (
  MAXIMUM_OPTICAL_DENSITY,
  MeasurementData,
  compute_optical_densities,
  parse_confirmation,
  parse_eeprom_data,
  parse_firmware_limits,
  parse_measurement_data,
)
from pylabrobot.bmg_labtech.protocol.responses import parse_run_time, parse_well_list, split_reply

SESSIONS_PATH = os.path.join(os.path.dirname(__file__), "test_data", "reader_firmware_2_11.json")


def load_sessions() -> Dict[str, Any]:
  """The recorded sessions (module docstring)."""
  with open(SESSIONS_PATH, encoding="utf-8") as f:
    return dict(json.load(f))


def find_reply(session: List[Dict[str, Any]], command: str) -> bytes:
  """The reply to the first ``command`` (hex) in ``session``."""
  for entry in session:
    if entry["command"] == command:
      return bytes.fromhex(entry["reply"])
  raise KeyError(command)


def find_statuses(session: List[Dict[str, Any]], command: str) -> List[bytes]:
  """The STATUS replies after the first ``command`` (hex) in ``session``."""
  for entry in session:
    if entry["command"] == command:
      return [bytes.fromhex(status) for status in entry["statuses"]]
  raise KeyError(command)


SESSIONS = load_sessions()
INFO = SESSIONS["info"]
READ = SESSIONS["read"]

INIT = "0100001002"
EEPROM_READ = "0e0900000420"
FIRMWARE_LIMITS = "051e000000000000"
MONITORING = "0602000003"
WELL_LIST = "051d000000000000"
MEASUREMENT_DATA = "0502000000000000"
DRAWER_OUT = "030100000000"

HARDWARE_INFO = find_reply(INFO, INIT)
READER_SERIAL = "0000-000999"
EEPROM_REPLY = find_reply(INFO, EEPROM_READ)
FIRMWARE_LIMITS_REPLY = find_reply(INFO, FIRMWARE_LIMITS)
MONITORING_REPLY = find_reply(INFO, MONITORING)
# After monitoring started: bottom 20.6 C, top 21.7 C, humidity 23.8 %, ready, a plate inside.
STATUS_MONITORING = find_statuses(INFO, MONITORING)[0]
STATUS_NOT_INITIALIZED = bytes.fromhex(SESSIONS["not_initialized"])
RUN_ABSORBANCE = bytes.fromhex(next(e["command"] for e in READ if e["command"].startswith("04")))
RUN_REPLY = bytes.fromhex(next(e["reply"] for e in READ if e["command"].startswith("04")))
WELL_LIST_REPLY = find_reply(READ, WELL_LIST)
ABSORBANCE_BLOCK = find_reply(READ, MEASUREMENT_DATA)


class StatusHeaderTests(unittest.TestCase):
  """The status header every reply opens with."""

  def test_split(self):
    """A ConfirmationResponse: header byte, 4 flag bytes, then the device info."""
    first, flags, payload = split_reply(STATUS_MONITORING)
    self.assertEqual(first, 0x05)
    self.assertEqual(flags, bytes.fromhex("00260000"))
    self.assertEqual(payload[0], 5)


class ConfirmationTests(unittest.TestCase):
  """The ConfirmationResponse: codes, text and the incubator block."""

  def test_temperatures_and_humidity(self):
    """Monitoring on: both sensors and the humidity report; nothing heats."""
    incubator = parse_confirmation(STATUS_MONITORING).incubator
    assert incubator is not None
    self.assertEqual(incubator.temperatures, (20.6, 21.7))
    self.assertEqual(incubator.humidity, 23.8)
    self.assertFalse(incubator.heating)
    self.assertEqual(incubator.not_reached, ())

  def test_sensors_off(self):
    """Before monitoring the sensors report 0: no value."""
    incubator = parse_confirmation(find_statuses(READ, INIT)[0]).incubator
    assert incubator is not None
    self.assertEqual(incubator.temperatures, (None, None))
    self.assertIsNone(incubator.humidity)

  def test_reply_to_monitoring(self):
    """The reply to the monitoring command: no temperature yet, the state "neither reached"."""
    incubator = parse_confirmation(MONITORING_REPLY).incubator
    assert incubator is not None
    self.assertEqual(incubator.temperatures, (None, None))
    self.assertEqual(incubator.not_reached, ("bottom", "top"))
    self.assertEqual(incubator.humidity, 23.8)

  def test_refusal_codes(self):
    """A reader just switched on refuses STATUS with quit code 201 (not initialized)."""
    first, _, _ = split_reply(STATUS_NOT_INITIALIZED)
    self.assertTrue(first & 0x10)
    self.assertEqual(parse_confirmation(STATUS_NOT_INITIALIZED).codes, (201, 0, 0, 0, 0))

  def test_busy_codes_name_the_command(self):
    """While INIT runs, the first busy code is INIT's command id."""
    status = find_statuses(READ, INIT)[0]
    self.assertTrue(status[1] & 0x20)
    self.assertEqual(parse_confirmation(status).codes[0], 1)


class RunReplyTests(unittest.TestCase):
  """The replies of an absorbance read."""

  def test_run_time(self):
    """The reader answered the RUN with its timing: 95 s."""
    self.assertEqual(parse_run_time(RUN_REPLY), 95)

  def test_well_list_meanders(self):
    """96 wells, row A left to right, row B right to left, and so on."""
    wells = parse_well_list(WELL_LIST_REPLY)
    self.assertEqual(len(wells), 96)
    self.assertEqual(wells[:2], [(1, 1), (2, 1)])
    self.assertEqual(wells[11:13], [(12, 1), (12, 2)])
    self.assertEqual(wells[-1], (1, 8))

  def test_measurement_block(self):
    """Four chromatics (450, 600 and the two reference wavelengths) on channel 1, the reference
    channel, 96 wells, 490 values; humidity included, no temperature monitored."""
    data = parse_measurement_data(ABSORBANCE_BLOCK)
    self.assertEqual(data.chromatics, (4, 1))
    self.assertEqual(data.wells, 96)
    self.assertEqual(data.total_values, 490)
    self.assertTrue(data.complete)
    self.assertEqual(len(data.values), 490)
    self.assertEqual(len(data.calibration), 10)
    self.assertEqual(data.sub_blocks, 1)
    self.assertIsNone(data.temperature)
    self.assertIsNone(data.well)
    self.assertEqual(data.cycle, 1)
    self.assertEqual(data.values[0], 0x010483D7)

  def test_optical_densities(self):
    """The optical densities BMG's parser and formula give for the empty plate."""
    data = parse_measurement_data(ABSORBANCE_BLOCK)
    at_450, at_600 = compute_optical_densities(data, 0), compute_optical_densities(data, 1)
    self.assertAlmostEqual(statistics.mean(at_450), 0.0522, places=4)
    self.assertAlmostEqual(statistics.mean(at_600), 0.0469, places=4)
    self.assertAlmostEqual(at_450[0], 0.048, places=3)  # A1
    self.assertAlmostEqual(at_450[6 * 12 + 8], 0.069, places=3)  # G9, the highest
    self.assertAlmostEqual(at_600[95], 0.046, places=3)  # H12

  def test_optical_density_is_capped(self):
    """A well that lets no light through, or one above 3.5, reads 3.5, as in Voyager."""
    data = parse_measurement_data(ABSORBANCE_BLOCK)
    values = list(data.values)
    values[0] = 0
    values[1] = values[1] // 10**5
    dark = MeasurementData(
      total_values=data.total_values,
      valid_values=data.valid_values,
      overflow=data.overflow,
      chromatics=data.chromatics,
      wells=data.wells,
      temperature=None,
      values=values,
    )
    densities = compute_optical_densities(dark, 0)
    self.assertEqual(densities[0], MAXIMUM_OPTICAL_DENSITY)
    self.assertEqual(densities[1], MAXIMUM_OPTICAL_DENSITY)

  def test_block_without_humidity(self):
    """Without the humidity flag the temperature sits right before the values."""
    _, flags, payload = split_reply(ABSORBANCE_BLOCK)
    payload = bytearray(payload)
    payload[1] &= ~0x08
    # The temperature (payload bytes 39-40) reads 37.0 C; the humidity (41-42) is dropped.
    payload[39:41] = bytes.fromhex("0172")
    reply = ABSORBANCE_BLOCK[:2] + flags + bytes(payload[:41]) + bytes(payload[43:])
    data = parse_measurement_data(reply)
    self.assertEqual(data.temperature, 37.0)
    self.assertIsNone(data.humidity)
    self.assertEqual(data.values, parse_measurement_data(ABSORBANCE_BLOCK).values)

  def test_invalid_block_raises(self):
    """A block the reader marks invalid is refused."""
    reply = bytearray(ABSORBANCE_BLOCK)
    reply[7] |= 0x40
    with self.assertRaises(ValueError):
      parse_measurement_data(bytes(reply))


class ReadOnlyReplyTests(unittest.TestCase):
  """The replies Voyager reads after INIT."""

  def test_eeprom(self):
    """1056 bytes from address 0."""
    address, data = parse_eeprom_data(EEPROM_REPLY)
    self.assertEqual(address, 0)
    self.assertEqual(len(data), 1056)

  def test_firmware_limits(self):
    """The limits of the tested reader."""
    limits = parse_firmware_limits(FIRMWARE_LIMITS_REPLY)
    self.assertEqual(limits.kinetic_windows, 4)
    self.assertEqual(limits.kinetic_points, 1000)
    self.assertEqual(limits.discrete_chromatics, 5)
    self.assertEqual(limits.scan_chromatics, 1000)
    self.assertEqual(limits.flashes, 500)
    self.assertEqual(limits.temperature_range, (25.0, 45.0))
    self.assertEqual(limits.shake_speed, {"orbital": 700, "linear": 700, "double_orbital": 700})
    self.assertEqual(limits.shake_duration_range, (1, 3600))
    self.assertEqual(limits.plate_size, (134.0, 90.0))
    self.assertEqual(limits.plate_grid, (24, 16))
    self.assertEqual(limits.gain, 4095)

  def test_firmware_limits_round_trip_through_json(self):
    """``to_json`` and ``from_json`` give the same limits back."""
    limits = parse_firmware_limits(FIRMWARE_LIMITS_REPLY)
    self.assertEqual(type(limits).from_json(json.loads(json.dumps(limits.to_json()))), limits)


if __name__ == "__main__":
  unittest.main()
