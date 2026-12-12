"""Tests for the configuration of a CLARIOstar on firmware 2.x: the INIT reply and the EEPROM of
the tested reader (CLARIOstar Plus, firmware 2.11), and the recording saved from them."""

import unittest

from pylabrobot.bmg_labtech.clariostar.firmware2.driver.configuration import (
  EEPROM_LOW_SIZE,
  SERIAL_NUMBER_PLACEHOLDER,
  CLARIOstarFirmware2Configuration,
  compute_recording_name,
  configuration_from_json,
  configuration_to_json,
  parse_fixed_filters,
  parse_hardware_info,
  read_configuration,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import RECORDING
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses import parse_eeprom_data
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses_tests import (
  EEPROM_REPLY,
  HARDWARE_INFO,
  READER_SERIAL,
)


def filter_record(
  excitation: str,
  excitation_text: str,
  dichroic: str,
  dichroic_text: str,
  emission: str,
  emission_text: str,
) -> bytes:
  """One valid 76-byte filter-set record as Voyager writes it."""

  def field(text: str, length: int) -> bytes:
    return text.encode("ascii").ljust(length, b"\x00")

  return (
    b"1"
    + field(excitation, 12)
    + field(excitation_text, 9)
    + field(dichroic, 12)
    + field(dichroic_text, 21)
    + field(emission, 12)
    + field(emission_text, 9)
  )


class HardwareInfoTests(unittest.TestCase):
  """The INIT reply."""

  def test_mainboard(self):
    """Firmware 2.11 build 1, package 11, protocol version 2, the serial number."""
    c = parse_hardware_info(HARDWARE_INFO)
    self.assertEqual((c.firmware_version, c.firmware_build, c.firmware_package), (2110, 1, 11))
    self.assertEqual(c.protocol_version, 2)
    self.assertEqual(c.serial_number, READER_SERIAL)

  def test_fitted_hardware(self):
    """What BMG's parser reads from the same reply."""
    c = parse_hardware_info(HARDWARE_INFO)
    self.assertEqual(c.photomultipliers, "single")
    self.assertTrue(c.temperature_controller)
    self.assertEqual(c.temperature_controller_channels, 2)
    self.assertTrue(c.humidity_sensor)
    self.assertEqual(c.pumps, (None, None))
    self.assertTrue(c.spectrometer)
    self.assertEqual(c.spectrometer_maximum_wavelength, 1050)
    self.assertTrue(c.linear_variable_filters)
    assert c.monochromator_slides is not None
    self.assertEqual(c.monochromator_slides["BSP"][4], "Filter 3")
    self.assertEqual(c.monochromator_slides["EM_SLIT"][6], "LUM lense")
    self.assertFalse(c.stacker_connected)
    self.assertEqual(c.barcode_readers, {})


class EepromTests(unittest.TestCase):
  """The EEPROM's low part."""

  def test_modes_and_no_filters(self):
    """Every mode but AlphaScreen, the bottom optic; no filters entered."""
    _, eeprom = parse_eeprom_data(EEPROM_REPLY)
    c = CLARIOstarFirmware2Configuration()
    c.update_from_eeprom(eeprom)
    self.assertEqual(
      (c.absorbance, c.fluorescence, c.luminescence, c.alpha_screen, c.bottom_optic),
      (True, True, True, False, True),
    )
    self.assertEqual((c.time_resolved_fluorescence, c.fluorescence_polarization), (True, True))
    self.assertEqual(c.fixed_filters, {"excitation": {}, "dichroic": {}, "emission": {}})

  def test_filter_names(self):
    """Records Voyager wrote: 4 excitation, 3 dichroic and 4 emission positions."""
    _, eeprom = parse_eeprom_data(EEPROM_REPLY)
    records = b"".join(
      filter_record(
        f"E{k}", f"{400 + k}-10;0", f"D{k}", f"{450 + k};380-497;508-850;1", f"M{k}", ""
      )
      for k in range(1, 5)
    )
    filled = eeprom[:600] + records + eeprom[600 + len(records) :]
    filters = parse_fixed_filters(filled)
    self.assertEqual(filters["excitation"][1], "E1 401-10;0")
    self.assertEqual(sorted(filters["dichroic"]), [1, 2, 3])
    self.assertEqual(filters["emission"][4], "M4")

  def test_an_invalid_record_invalidates_the_list(self):
    """Voyager takes the list as valid only if each of the first four records is."""
    _, eeprom = parse_eeprom_data(EEPROM_REPLY)
    records = filter_record("E1", "", "D1", "", "M1", "") * 3
    filled = eeprom[:600] + records + eeprom[600 + len(records) :]
    self.assertEqual(parse_fixed_filters(filled)["excitation"], {})

  def test_short_reads_are_refused(self):
    """The low part is 1056 bytes."""
    with self.assertRaises(ValueError):
      CLARIOstarFirmware2Configuration().update_from_eeprom(bytes(EEPROM_LOW_SIZE - 1))


class RecordingTests(unittest.TestCase):
  """The saved configuration."""

  def test_round_trip(self):
    """The recording reads back to the configuration it was written from."""
    fields = read_configuration(RECORDING)["device"]
    configuration = configuration_from_json(fields)
    self.assertEqual(configuration.serial_number, SERIAL_NUMBER_PLACEHOLDER)
    self.assertEqual(configuration_to_json(configuration), fields)
    self.assertEqual(
      compute_recording_name(configuration), "clariostar_plus_2_11_temperature_controller.json"
    )


if __name__ == "__main__":
  unittest.main()
