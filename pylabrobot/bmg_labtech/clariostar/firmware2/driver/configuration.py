"""CLARIOstar firmware 2.x device configuration: the HardwareInfoResponse (INIT reply, id 0x13) and
the EEPROM's low part.

The HardwareInfoResponse payload is a sequence of modules, each a module number (u8), the module's
length (u16) and its fields.  Module 2 describes the mainboard and its firmware; the others describe
the fitted hardware (photomultipliers, temperature controller, pumps, spectrometer, monochromator,
...).  The EEPROM, read as Voyager reads it after INIT (bytes 0-1055), adds what the modules do not
say: which measurement modes are enabled, whether the bottom optic is fitted, and the names of the
fixed filters (as entered in Voyager).  The layouts are BMG's for the CLARIOstar; they were checked
against a CLARIOstar Plus on firmware 2.11 (version 2110, firmware package 11).
"""

import dataclasses
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, Optional, Tuple

from .responses import get_reply_modules

logger = logging.getLogger(__name__)

# The 2.x firmware this driver talks to, as (lowest, highest) firmware number x 1000, beside the
# firmware 1.x driver's ``FIRMWARE_1_RANGE``; from 2.101 build 6, the oldest Voyager reads spectra
# well by well from and shakes linearly with the idle move on.
FIRMWARE_2_RANGE = (2000, 2999)
OLDEST_FIRMWARE_2 = (2101, 6)
# The firmware versions the driver was checked against on a reader (firmware number x 1000).
CONFIRMED_FIRMWARE_VERSIONS: FrozenSet[int] = frozenset({2110})

HARDWARE_INFO_ID = 0x13

_MAINBOARD_MODULE = 2
# Module 2 field offsets, from the start of the module's fields.
_OFF_FW_VERSION = 0  # u16, e.g. 2110 for firmware 2.11
_OFF_FW_BUILD = 2  # u16
_OFF_PROTOCOL_VERSION = 4  # u8
_OFF_MAINBOARD_VERSION = 5  # u8
_OFF_CPU_BOARD_VERSION = 6  # u8
_OFF_SERIAL_STRING = 12  # null-terminated ASCII; the firmware package number (u16) follows a byte
# after the terminator

# The modules of the fitted hardware, by number.
_DETECTORS_MODULE = 9
_TEMPERATURE_CONTROLLER_MODULE = 14
_PUMPS_MODULE = 15
_STACKER_MODULE = 17
_BARCODE_READERS_MODULE = 18
_SPECTROMETER_MODULE = 31
_MONOCHROMATOR_MODULE = 47
_ATMOSPHERIC_CONTROL_UNIT_MODULE = 49
_STIRRER_MODULE = 98

# Module 9's photomultiplier configuration (bits 1-2), module 15's pump types (two bits each) and
# module 18's barcode reader types (two bits each), as the reader names them.
_PHOTOMULTIPLIERS = {0: "single", 1: "single extended infrared", 2: "dual"}
_PUMP_TYPES = {1: "XP3000", 2: "XCalibur"}
_BARCODE_READER_TYPES = {0: "SE 923", 1: "CSE 600", 2: "SE 955", 3: "SE 965"}

# The EEPROM's low part, as Voyager reads it after INIT: bytes 0-1055.
EEPROM_LOW_SIZE = 1056
# EEPROM bytes Voyager reads the measurement modes and the bottom optic from: non-zero is enabled.
_EEPROM_MODES = {
  "luminescence": 128,
  "fluorescence": 132,
  "absorbance": 133,
  "alpha_screen": 135,
  "bottom_optic": 141,
  "time_resolved_fluorescence": 142,
  "fluorescence_polarization": 143,
}
# The fixed filter sets: six records of 76 bytes from address 600, the first byte "1" when the record
# is valid; then ASCII fields (NUL-padded): excitation name (12) and text (9), dichroic name (12) and
# text (21), emission name (12) and text (9).  On a reader with seven monochromator slides Voyager
# reads 4 excitation, 3 dichroic and 4 emission positions, and takes the list as valid only if
# each of the first four records is.
_FILTER_SETS_ADDRESS = 600
_FILTER_SET_SIZE = 76
_FILTER_SET_VALID = ord("1")
_FILTER_FIELDS = {
  "excitation": ((1, 12), (13, 9)),
  "dichroic": ((22, 12), (34, 21)),
  "emission": ((55, 12), (67, 9)),
}
_FIXED_FILTER_POSITIONS = {"excitation": 4, "dichroic": 3, "emission": 4}


def _bit(value: int, bit: int) -> bool:
  """Whether bit ``bit`` of ``value`` is set."""
  return bool(value >> bit & 1)


def _parse_monochromator_slides(text: str) -> Dict[str, Dict[int, str]]:
  """Parse `NAME:1=open,2=Filter 1,...` lines into {slide: {position: name}}.

  An entry without a whole position number (the slide's `LV_Range`) is left out.
  """
  slides: Dict[str, Dict[int, str]] = {}
  for line in text.splitlines():
    name, _, positions = line.partition(":")
    if positions:
      entries = (entry.partition("=") for entry in positions.split(","))
      slides[name.strip()] = {
        int(number): label for number, _, label in entries if number.strip().isdigit()
      }
  return slides


def _ascii(record: bytes, offset: int, length: int) -> str:
  """An EEPROM text field: ASCII with its NUL padding removed."""
  return record[offset : offset + length].replace(b"\x00", b"").decode("ascii", errors="replace")


def parse_fixed_filters(eeprom: bytes) -> Dict[str, Dict[int, str]]:
  """The fixed filters the EEPROM names, as Voyager reads them: {"excitation" | "dichroic" |
  "emission": {position: "name text"}}, positions from 1; every path empty when the list is not
  valid (no filters were ever entered in Voyager).

  Raises:
    ValueError: if ``eeprom`` does not reach the filter records.
  """
  last = _FILTER_SETS_ADDRESS + _FILTER_SET_SIZE * max(_FIXED_FILTER_POSITIONS.values())
  if len(eeprom) < last:
    raise ValueError(f"the EEPROM read ends at {len(eeprom)}, before the filter records ({last})")
  filters: Dict[str, Dict[int, str]] = {path: {} for path in _FILTER_FIELDS}
  for index in range(max(_FIXED_FILTER_POSITIONS.values())):
    start = _FILTER_SETS_ADDRESS + _FILTER_SET_SIZE * index
    record = eeprom[start : start + _FILTER_SET_SIZE]
    if record[0] != _FILTER_SET_VALID:
      return {path: {} for path in _FILTER_FIELDS}
    for path, ((name_at, name_length), (text_at, text_length)) in _FILTER_FIELDS.items():
      if index < _FIXED_FILTER_POSITIONS[path]:
        label = " ".join(
          part
          for part in (_ascii(record, name_at, name_length), _ascii(record, text_at, text_length))
          if part
        )
        if label:
          filters[path][index + 1] = label
  return filters


@dataclass
class CLARIOstarFirmware2Configuration:
  """What the reader reported about itself.

  The firmware and the serial number come from module 2; the fitted hardware from the other
  modules, one by one (``update_from_modules``); the measurement modes, the bottom optic and the
  fixed filters from the EEPROM (``update_from_eeprom``).  A field is None until read, or when its
  module is missing from the reply.  The tested reader (CLARIOstar Plus, firmware 2.11) reported a
  single standard photomultiplier, a temperature controller of 2 channels with a humidity sensor,
  no pumps, a spectrometer up to 1050 nm, 7 monochromator slides with linear variable filters, no
  atmospheric control unit, stacker or barcode reader, every measurement mode but AlphaScreen, the
  bottom optic, and no fixed filters named.

  Attributes:
    firmware_version: the firmware version number, e.g. 2110 for firmware 2.11.
    firmware_build: the firmware build number.
    firmware_package: the firmware package number (Voyager shows it as "FWP").
    protocol_version: the communication protocol version the reader supports.
    mainboard_version: the mainboard version.
    cpu_board_version: the CPU board version.
    serial_number: the reader's serial number; a saved file holds ``SERIAL_NUMBER_PLACEHOLDER``.
    modules: every module's fields, by module number; not saved.
    photomultipliers: "single", "single extended infrared" or "dual".
    temperature_controller: whether a temperature controller (incubator) is built in.
    temperature_controller_channels: its channels (bottom and top: 2).
    humidity_sensor: whether a humidity sensor is built in.
    pumps: the type of injector pumps 1 and 2, "XP3000" or "XCalibur"; None where not built in.
    spectrometer: whether the absorbance spectrometer is built in.
    spectrometer_maximum_wavelength: its longest wavelength, nm.
    monochromator_slides: the monochromator's slides by name, each with its positions:
      {slide: {position: name}}.
    linear_variable_filters: whether the monochromator holds linear variable filters.
    atmospheric_control_unit_connected: whether an atmospheric control unit is connected.
    stirrer: whether a stirrer is connected.
    stacker_connected: whether a stacker is connected.
    barcode_readers: {reader 1-4: scanner type} for the barcode readers built in.
    absorbance, fluorescence, luminescence, time_resolved_fluorescence, fluorescence_polarization,
      alpha_screen: whether the measurement mode is enabled (EEPROM).
    bottom_optic: whether the reader reads from below (EEPROM).
    fixed_filters: the fixed filters named in the EEPROM ({path: {position: name}},
      ``parse_fixed_filters``); empty paths when none were entered.
  """

  firmware_version: Optional[int] = None
  firmware_build: Optional[int] = None
  firmware_package: Optional[int] = None
  protocol_version: Optional[int] = None
  mainboard_version: Optional[int] = None
  cpu_board_version: Optional[int] = None
  serial_number: Optional[str] = None
  modules: Optional[Dict[int, bytes]] = None
  photomultipliers: Optional[str] = None
  temperature_controller: Optional[bool] = None
  temperature_controller_channels: Optional[int] = None
  humidity_sensor: Optional[bool] = None
  pumps: Optional[Tuple[Optional[str], Optional[str]]] = None
  spectrometer: Optional[bool] = None
  spectrometer_maximum_wavelength: Optional[int] = None
  monochromator_slides: Optional[Dict[str, Dict[int, str]]] = None
  linear_variable_filters: Optional[bool] = None
  atmospheric_control_unit_connected: Optional[bool] = None
  stirrer: Optional[bool] = None
  stacker_connected: Optional[bool] = None
  barcode_readers: Optional[Dict[int, str]] = None
  absorbance: Optional[bool] = None
  fluorescence: Optional[bool] = None
  luminescence: Optional[bool] = None
  time_resolved_fluorescence: Optional[bool] = None
  fluorescence_polarization: Optional[bool] = None
  alpha_screen: Optional[bool] = None
  bottom_optic: Optional[bool] = None
  fixed_filters: Optional[Dict[str, Dict[int, str]]] = None

  def _update_from_detectors(self, data: bytes) -> None:
    """The photomultipliers, from module 9's last byte, bits 1-2."""
    configuration = data[-1] >> 1 & 0x03
    if configuration not in _PHOTOMULTIPLIERS:
      raise ValueError(f"photomultiplier configuration {configuration} is not known")
    self.photomultipliers = _PHOTOMULTIPLIERS[configuration]

  def _update_from_temperature_controller(self, data: bytes) -> None:
    """The temperature controller, its channels and the humidity sensor, from module 14's first
    byte (bit 0, bits 1-3, bit 7)."""
    self.temperature_controller = _bit(data[0], 0)
    self.temperature_controller_channels = data[0] >> 1 & 0x07
    self.humidity_sensor = _bit(data[0], 7)

  def _update_from_pumps(self, data: bytes) -> None:
    """The injector pumps 1 and 2 and their types, from module 15's first byte."""
    pump_1, pump_2 = (_PUMP_TYPES.get(data[0] >> (2 * pump) & 0x03) for pump in range(2))
    self.pumps = (pump_1, pump_2)

  def _update_from_stacker(self, data: bytes) -> None:
    """The stacker, from module 17's third byte from the end, bit 0."""
    self.stacker_connected = _bit(data[-3], 0)

  def _update_from_barcode_readers(self, data: bytes) -> None:
    """The barcode readers and their types, from module 18's last two bytes."""
    readers, types = data[-2], data[-1]
    self.barcode_readers = {
      reader + 1: _BARCODE_READER_TYPES[types >> (2 * reader) & 0x03]
      for reader in range(4)
      if _bit(readers, reader)
    }

  def _update_from_spectrometer(self, data: bytes) -> None:
    """The spectrometer and its longest wavelength, from module 31's last 11 bytes."""
    self.spectrometer = _bit(data[-11], 0)
    self.spectrometer_maximum_wavelength = int.from_bytes(data[-6:-4], "big")

  def _update_from_monochromator(self, data: bytes) -> None:
    """The slides' named positions and the linear variable filters, from module 47: the slides'
    text, then a byte with the linear variable filters in bit 0."""
    text, separator, rest = data.partition(b"\x00")
    if not separator or not rest:
      raise ValueError("module 47 has no slides byte after its text")
    self.monochromator_slides = _parse_monochromator_slides(text.decode("ascii", errors="replace"))
    self.linear_variable_filters = _bit(rest[0], 0)

  def _update_from_atmospheric_control_unit(self, data: bytes) -> None:
    """The atmospheric control unit, from module 49's seventh byte from the end, bit 0."""
    self.atmospheric_control_unit_connected = _bit(data[-7], 0)

  def _update_from_stirrer(self, data: bytes) -> None:
    """The stirrer, from module 98's second byte from the end, bit 0."""
    self.stirrer = _bit(data[-2], 0)

  def update_from_modules(self, modules: Dict[int, bytes]) -> None:
    """Fill the fitted-hardware fields from the reply's modules.

    Each module is decoded on its own: one missing leaves its fields None; one shorter than its
    fields leaves them None and logs a warning.
    """
    decoders: Tuple[Tuple[int, int, Callable[[bytes], None]], ...] = (
      (_DETECTORS_MODULE, 1, self._update_from_detectors),
      (_TEMPERATURE_CONTROLLER_MODULE, 1, self._update_from_temperature_controller),
      (_PUMPS_MODULE, 1, self._update_from_pumps),
      (_STACKER_MODULE, 3, self._update_from_stacker),
      (_BARCODE_READERS_MODULE, 2, self._update_from_barcode_readers),
      (_SPECTROMETER_MODULE, 11, self._update_from_spectrometer),
      (_MONOCHROMATOR_MODULE, 2, self._update_from_monochromator),
      (_ATMOSPHERIC_CONTROL_UNIT_MODULE, 7, self._update_from_atmospheric_control_unit),
      (_STIRRER_MODULE, 2, self._update_from_stirrer),
    )
    for number, length, update in decoders:
      data = modules.get(number)
      if data is None:
        continue
      try:
        if len(data) < length:
          raise ValueError(f"module {number} is {len(data)} bytes, shorter than {length}")
        update(data)
      except ValueError as error:
        logger.warning("%s; its fields stay unknown", error)

  def update_from_eeprom(self, eeprom: bytes) -> None:
    """Fill the measurement modes, the bottom optic and the fixed filters from the EEPROM's low part
    (``EEPROM_LOW_SIZE`` bytes from address 0).

    Raises:
      ValueError: if ``eeprom`` is shorter than the low part.
    """
    if len(eeprom) < EEPROM_LOW_SIZE:
      raise ValueError(f"the EEPROM's low part is {EEPROM_LOW_SIZE} bytes, got {len(eeprom)}")
    modes = {name: eeprom[address] != 0 for name, address in _EEPROM_MODES.items()}
    self.luminescence = modes["luminescence"]
    self.fluorescence = modes["fluorescence"]
    self.absorbance = modes["absorbance"]
    self.alpha_screen = modes["alpha_screen"]
    self.bottom_optic = modes["bottom_optic"]
    self.time_resolved_fluorescence = modes["time_resolved_fluorescence"]
    self.fluorescence_polarization = modes["fluorescence_polarization"]
    self.fixed_filters = parse_fixed_filters(eeprom)


def parse_hardware_info(reply: bytes) -> CLARIOstarFirmware2Configuration:
  """Parse a HardwareInfoResponse into the reader's configuration.

  Raises:
    ValueError: if ``reply`` is not a HardwareInfoResponse, is malformed, or has no module 2.
  """
  modules = get_reply_modules(reply, HARDWARE_INFO_ID, "HardwareInfoResponse")
  if _MAINBOARD_MODULE not in modules:
    raise ValueError("HardwareInfoResponse has no mainboard module")
  m = modules[_MAINBOARD_MODULE]
  if len(m) <= _OFF_SERIAL_STRING:
    raise ValueError("HardwareInfoResponse mainboard module too short")
  end = m.find(b"\x00", _OFF_SERIAL_STRING)
  if end == -1:
    end = len(m)
  serial = m[_OFF_SERIAL_STRING:end].decode("ascii", errors="replace").strip()
  package_offset = end + 2
  configuration = CLARIOstarFirmware2Configuration(
    firmware_version=int.from_bytes(m[_OFF_FW_VERSION : _OFF_FW_VERSION + 2], "big"),
    firmware_build=int.from_bytes(m[_OFF_FW_BUILD : _OFF_FW_BUILD + 2], "big"),
    firmware_package=(
      int.from_bytes(m[package_offset : package_offset + 2], "big")
      if len(m) >= package_offset + 2
      else None
    ),
    protocol_version=m[_OFF_PROTOCOL_VERSION],
    mainboard_version=m[_OFF_MAINBOARD_VERSION],
    cpu_board_version=m[_OFF_CPU_BOARD_VERSION],
    serial_number=serial or None,
    modules=modules,
  )
  configuration.update_from_modules(modules)
  return configuration


# What is fitted: compared between a declared configuration and the reader at setup.  Firmware is
# not, so a configuration taken off one reader still describes another of its build; nor are the
# fixed filters, which are swapped by hand.
FITTED_FIELDS = (
  "photomultipliers",
  "temperature_controller",
  "temperature_controller_channels",
  "humidity_sensor",
  "pumps",
  "spectrometer",
  "spectrometer_maximum_wavelength",
  "monochromator_slides",
  "linear_variable_filters",
  "atmospheric_control_unit_connected",
  "stirrer",
  "stacker_connected",
  "barcode_readers",
  "absorbance",
  "fluorescence",
  "luminescence",
  "time_resolved_fluorescence",
  "fluorescence_polarization",
  "alpha_screen",
  "bottom_optic",
)


SERIAL_NUMBER_PLACEHOLDER = "0000-000000"


def configuration_to_json(configuration: CLARIOstarFirmware2Configuration) -> Dict[str, Any]:
  """The fields as JSON values, as saved: the serial number a placeholder, the modules left out
  (they hold the serial numbers of the reader's boards)."""
  fields = dataclasses.asdict(configuration)
  fields["serial_number"] = SERIAL_NUMBER_PLACEHOLDER
  del fields["modules"]
  return dict(json.loads(json.dumps(fields)))


def configuration_from_json(fields: Dict[str, Any]) -> CLARIOstarFirmware2Configuration:
  """A configuration from saved fields, with JSON's lists and string keys turned back."""
  configuration = CLARIOstarFirmware2Configuration(**fields)
  if configuration.pumps is not None:
    pump_1, pump_2 = configuration.pumps
    configuration.pumps = (pump_1, pump_2)
  if configuration.monochromator_slides is not None:
    configuration.monochromator_slides = {
      slide: {int(position): name for position, name in positions.items()}
      for slide, positions in configuration.monochromator_slides.items()
    }
  if configuration.barcode_readers is not None:
    configuration.barcode_readers = {
      int(reader): scanner for reader, scanner in configuration.barcode_readers.items()
    }
  if configuration.fixed_filters is not None:
    configuration.fixed_filters = {
      path: {int(position): name for position, name in positions.items()}
      for path, positions in configuration.fixed_filters.items()
    }
  return configuration


def read_configuration(path: str) -> Dict[str, Any]:
  """Read a configuration written by ``CLARIOstarFirmware2Driver.save_configuration``."""
  with open(path, encoding="utf-8") as f:
    return dict(json.load(f))


def compute_recording_name(configuration: CLARIOstarFirmware2Configuration) -> str:
  """The file name a saved configuration goes by: firmware and the fitted modules.

  ``clariostar_plus_<firmware>[_temperature_controller][_pumps_N][_stacker][_atmospheric_control]
  [_stirrer].json``, e.g. ``clariostar_plus_2_11_temperature_controller.json``.

  Raises:
    ValueError: if the firmware version is not read yet.
  """
  if configuration.firmware_version is None:
    raise ValueError("the firmware version is not read yet")
  parts = ["clariostar_plus", f"{configuration.firmware_version / 1000:.2f}".replace(".", "_")]
  if configuration.temperature_controller:
    parts.append("temperature_controller")
  pumps = sum(pump is not None for pump in configuration.pumps or ())
  if pumps:
    parts.append(f"pumps_{pumps}")
  if configuration.stacker_connected:
    parts.append("stacker")
  if configuration.atmospheric_control_unit_connected:
    parts.append("atmospheric_control")
  if configuration.stirrer:
    parts.append("stirrer")
  return "_".join(parts) + ".json"
