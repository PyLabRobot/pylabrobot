import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, cast

from pylabrobot.io.capture import (
  CaptureReader,
  Command,
  capturer,
  get_capture_or_validation_active,
  replay_error,
  require_live_io,
)
from pylabrobot.io.io import IOBase
from pylabrobot.io.validation_utils import LOG_LEVEL_IO, align_sequences

try:
  import hid  # type: ignore
  from hid import HIDException

  USE_HID = True
except ImportError as e:
  USE_HID = False
  _HID_IMPORT_ERROR = e


logger = logging.getLogger(__name__)


class HIDCommand(Command):
  data: str

  def __init__(self, device_id: str, action: str, data: str):
    super().__init__(module="hid", device_id=device_id, action=action)
    self.data = data


class HID(IOBase):
  def __init__(
    self, human_readable_device_name: str, vid: int, pid: int, serial_number: Optional[str] = None
  ):
    self.human_readable_device_name = human_readable_device_name
    self.vid = vid
    self.pid = pid
    self.serial_number = serial_number
    self.device: Optional[hid.Device] = None
    self._unique_id = f"{vid}:{pid}:{serial_number}"
    self._executor: Optional[ThreadPoolExecutor] = None

    if get_capture_or_validation_active() and not isinstance(self, HIDValidator):
      raise RuntimeError("Cannot create a new HID object while capture or validation is active")

  def _setup_sync(self) -> None:
    """Enumerate, match and open the device. Runs on the executor that owns all device calls."""
    # --- 1. Enumerate all HID devices ---
    all_devices = hid.enumerate()
    candidates = [
      d
      for d in all_devices
      if (d.get("vendor_id") == self.vid) and (d.get("product_id") == self.pid)
    ]

    # --- 2. No devices found ---
    if len(candidates) == 0:
      formatted_vid = f"0x{self.vid:04X}" if self.vid is not None else "any"
      formatted_pid = f"0x{self.pid:04X}" if self.pid is not None else "any"
      raise RuntimeError(f"No HID devices found for VID={formatted_vid}, PID={formatted_pid}.")

    # --- 3. Serial number specified: must match exactly 1 ---
    if self.serial_number is not None:
      candidates = [d for d in candidates if d.get("serial_number") == self.serial_number]

      if len(candidates) == 0:
        raise RuntimeError(
          f"No HID devices found with VID=0x{self.vid:04X}, PID=0x{self.pid:04X}, "
          f"serial={self.serial_number}."
        )

      if len(candidates) > 1:
        raise RuntimeError(
          f"Multiple HID devices found with identical serial number "
          f"{self.serial_number} for VID/PID {self.vid}:{self.pid}. "
          "Ambiguous; cannot continue."
        )

      chosen = candidates[0]

    # --- 4. Serial number not specified: require exactly one device ---
    else:
      if len(candidates) > 1:
        raise RuntimeError(
          f"Multiple HID devices detected for VID=0x{self.vid:04X}, "
          f"PID=0x{self.pid:04X}.\n"
          f"Serial numbers: {[d.get('serial_number') for d in candidates]}\n"
          "Please specify `serial_number=` explicitly."
        )
      chosen = candidates[0]

    # --- 5. Open the device ---
    self.device = hid.Device(
      path=chosen["path"]  # safer than vid/pid/serial triple
    )

  async def setup(self):
    """
    Sets up the HID device by enumerating connected devices, matching the specified
    VID, PID, and optional serial number, and opening a connection to the device.
    """
    require_live_io()
    if not USE_HID:
      raise RuntimeError(
        "hid is not installed. Install with: pip install pylabrobot[hid]. "
        f"Import error: {_HID_IMPORT_ERROR}"
      )

    self._executor = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    setup_future = loop.run_in_executor(self._executor, self._setup_sync)
    try:
      await asyncio.shield(setup_future)
    except BaseException as exc:
      if isinstance(exc, asyncio.CancelledError):
        try:
          await setup_future
        except BaseException:
          pass
      if self.device is not None:
        try:
          await loop.run_in_executor(self._executor, self.device.close)
        except Exception:
          logger.warning("Failed to close HID device after setup failure", exc_info=True)
        self.device = None
      self._shutdown_executor()
      raise

    logger.log(LOG_LEVEL_IO, "Opened HID device %s", self._unique_id)
    capturer.record(HIDCommand(device_id=self._unique_id, action="open", data=""))

  def _shutdown_executor(self) -> None:
    if self._executor is not None:
      # the worker is idle here, so this does not block the event loop
      self._executor.shutdown(wait=False, cancel_futures=True)
      self._executor = None

  async def stop(self):
    if self.device is not None:
      loop = asyncio.get_running_loop()
      await loop.run_in_executor(self._executor, self.device.close)
      self.device = None
    logger.log(LOG_LEVEL_IO, "Closing HID device %s", self._unique_id)
    capturer.record(HIDCommand(device_id=self._unique_id, action="close", data=""))
    self._shutdown_executor()

  async def write(self, data: bytes, report_id: bytes = b"\x00"):
    r"""Writes data to the HID device.

    There is a non-obvious part in the HID API:

    "The first byte of \@p data[] must contain the Report ID. For
    devices which only support a single report, this must be set
    to 0x0. The remaining bytes contain the report data. Since
    the Report ID is mandatory, calls to hid_write() will always
    contain one more byte than the report contains. For example,
    if a hid report is 16 bytes long, 17 bytes must be passed to
    hid_write(), the Report ID (or 0x0, for devices with a
    single report), followed by the report data (16 bytes). In
    this example, the length passed in would be 17.
    "
    https://github.com/libusb/hidapi/blob/9904cbe/hidapi/hidapi.h#L305

    We make this explicit in our API by requiring the `report_id` parameter.

    Args:
      data: The data to write.
      report_id: The report ID to use for the write operation. Defaults to b'\x00'.
    """
    require_live_io()
    loop = asyncio.get_running_loop()
    write_data = report_id + data

    def _write():
      if self.device is None:
        raise RuntimeError(f"Call setup() first for device '{self.human_readable_device_name}'.")
      return self.device.write(write_data)

    if self._executor is None:
      raise RuntimeError("Call setup() first.")
    r = await loop.run_in_executor(self._executor, _write)
    logger.log(
      LOG_LEVEL_IO, "[%s] write %s (report_id: %s)", self._unique_id, data, report_id.hex()
    )
    capturer.record(HIDCommand(device_id=self._unique_id, action="write", data=write_data.hex()))
    return r

  async def send_feature_report(self, data: bytes, report_id: bytes = b"\x00") -> int:
    """Send a feature report, prepending its one-byte HID report ID.

    Pass only the report payload in ``data``. Unnumbered reports use ID zero,
    just like :meth:`write`. Device calls run on the transport's owning thread.
    """
    require_live_io()
    if len(report_id) != 1:
      raise ValueError("report_id must contain exactly one byte")
    if self._executor is None:
      raise RuntimeError("Call setup() first.")
    report = report_id + data

    def send() -> int:
      """Write the complete report on the HID worker."""
      if self.device is None:
        raise RuntimeError(f"Call setup() first for device '{self.human_readable_device_name}'.")
      return int(self.device.send_feature_report(report))

    written = await asyncio.get_running_loop().run_in_executor(self._executor, send)
    if written != len(report):
      raise OSError(f"Short HID feature report write: {written} of {len(report)} bytes")
    logger.log(LOG_LEVEL_IO, "[%s] feature report %s", self._unique_id, report.hex())
    capturer.record(
      HIDCommand(device_id=self._unique_id, action="send_feature_report", data=report.hex())
    )
    return written

  async def read(self, size: int, timeout: int) -> bytes:
    require_live_io()
    loop = asyncio.get_running_loop()

    def _read():
      if self.device is None:
        raise RuntimeError(f"Call setup() first for device '{self.human_readable_device_name}'.")
      try:
        return self.device.read(size, timeout=int(timeout))
      except HIDException as e:
        if str(e) == "Success":
          return b""
        raise

    if self._executor is None:
      raise RuntimeError("Call setup() first.")
    r = await loop.run_in_executor(self._executor, _read)
    if len(r) > 0:
      logger.log(LOG_LEVEL_IO, "[%s] read %s", self._unique_id, r)
      capturer.record(HIDCommand(device_id=self._unique_id, action="read", data=r.hex()))
    return cast(bytes, r)

  def serialize(self):
    return {
      "human_readable_device_name": self.human_readable_device_name,
      "vid": self.vid,
      "pid": self.pid,
      "serial_number": self.serial_number,
    }


class HIDValidator(HID):
  def __init__(
    self,
    cr: "CaptureReader",
    human_readable_device_name: str,
    vid: int = 0x03EB,
    pid: int = 0x2023,
    serial_number: Optional[str] = None,
  ):
    super().__init__(
      human_readable_device_name=human_readable_device_name,
      vid=vid,
      pid=pid,
      serial_number=serial_number,
    )
    self.cr = cr

  def _next_command(self, action: str) -> HIDCommand:
    """Consume a captured command for this device and operation."""
    command = self.cr.next_command()
    if (
      command["module"] != "hid"
      or command["device_id"] != self._unique_id
      or command["action"] != action
    ):
      raise replay_error(
        self.cr, f"Next command is {command}, expected HID {action} {self._unique_id}"
      )
    return HIDCommand(command["device_id"], command["action"], command["data"])

  async def setup(self):
    self._next_command("open")

  async def stop(self):
    self._next_command("close")

  async def write(self, data: bytes, report_id: bytes = b"\x00"):
    next_command = self._next_command("write")
    write_data = report_id + data
    if not next_command.data == write_data.hex():
      align_sequences(expected=next_command.data, actual=write_data.hex())
      raise replay_error(self.cr, "Data mismatch: difference was written to stdout.")
    return len(write_data)

  async def send_feature_report(self, data: bytes, report_id: bytes = b"\x00") -> int:
    """Validate the payload and report ID without opening hardware."""
    if len(report_id) != 1:
      raise ValueError("report_id must contain exactly one byte")
    command = self._next_command("send_feature_report")
    report = report_id + data
    if command.data != report.hex():
      raise replay_error(self.cr, f"Expected feature report {command.data}, got {report.hex()}")
    return len(report)

  async def read(self, size: int, timeout: int) -> bytes:
    command = self._next_command("read")
    data = bytes.fromhex(command.data)
    if len(data) > size:
      raise replay_error(
        self.cr, f"Captured HID read has {len(data)} bytes, requested at most {size}"
      )
    return data
