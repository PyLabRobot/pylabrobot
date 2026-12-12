import asyncio
import errno
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, List, Optional, Union

from pylabrobot.events import emit_event
from pylabrobot.io.capture import Command, capturer, get_capture_or_validation_active
from pylabrobot.io.errors import ValidationError
from pylabrobot.io.io import IOBase
from pylabrobot.io.validation_utils import LOG_LEVEL_IO, align_sequences

try:
  import libusb_package  # type: ignore[import-not-found]
  import usb.core
  import usb.util

  USE_USB = True
except ImportError as e:
  USE_USB = False
  _USB_IMPORT_ERROR = e


if TYPE_CHECKING:
  import usb.core

  from pylabrobot.io.capture import CaptureReader


logger = logging.getLogger(__name__)

_DEFAULT_READ_TRANSFER_SIZE = 4000

# A stalled IN endpoint fails every read at once until its halt is cleared. One clear ends a
# passing stall, and a second covers a stall that raced the first; a third stall in a row with
# no transfer between them means the device keeps stalling, so the read raises it rather than
# clearing and reading again without end.
_MAX_CONSECUTIVE_STALLS = 3


@dataclass
class USBCommand(Command):
  data: str

  def __init__(self, device_id: str, action: str, data: str, module: str = "usb"):
    super().__init__(module=module, device_id=device_id, action=action)
    self.data = data


class USB(IOBase):
  """IO for reading/writing to a USB device."""

  def __init__(
    self,
    id_vendor: int,
    id_product: int,
    human_readable_device_name: str,
    device_address: Optional[int] = None,
    serial_number: Optional[str] = None,
    packet_read_timeout: float = 3,
    read_timeout: int = 30,
    write_timeout: int = 30,
    configuration_callback: Optional[Callable[["usb.core.Device"], None]] = None,
    max_workers: int = 1,
    read_endpoint_address: Optional[int] = None,
    write_endpoint_address: Optional[int] = None,
    zero_length_packets: bool = True,
  ):
    """Initialize an io.USB object.

    Args:
      id_vendor: The USB vendor ID of the machine.
      id_product: The USB product ID of the machine.
      human_readable_device_name: A human-readable name for the device, used in error messages.
      device_address: The USB device_address of the machine. If `None`, use the first device found.
        This is useful for machines that have no unique serial number, such as the Hamilton STAR.
      serial_number: The serial number of the machine. If `None`, use the first device found.
      packet_read_timeout: The timeout for reading packets from the machine in seconds.
      read_timeout: The timeout for reading from the machine in seconds.
      write_timeout: The timeout for writing to the machine in seconds.
      read_endpoint_address: The address of the read endpoint. If `None`, find the first IN endpoint.
      write_endpoint_address: The address of the write endpoint. If `None`, find the first OUT endpoint.
      configuration_callback: A callback that takes the device object as an argument and performs
        any necessary configuration. If `None`, `dev.set_configuration()` is called.
      max_workers: The maximum number of worker threads for USB I/O operations.
      zero_length_packets: End a write whose length is a multiple of the write endpoint's packet
        size with a zero-length packet. Some devices reject the extra packet.
    """

    super().__init__()

    if get_capture_or_validation_active():
      raise RuntimeError("Cannot create a new USB object while capture or validation is active")

    assert packet_read_timeout < read_timeout, (
      "packet_read_timeout must be smaller than read_timeout."
    )

    self._id_vendor = id_vendor
    self._id_product = id_product
    self._device_address = device_address
    self._serial_number = serial_number

    self.packet_read_timeout = packet_read_timeout
    self.read_timeout = read_timeout
    self.write_timeout = write_timeout
    self.read_endpoint_address = read_endpoint_address
    self.write_endpoint_address = write_endpoint_address
    self.configuration_callback = configuration_callback
    self.max_workers = max_workers
    self.zero_length_packets = zero_length_packets

    self.dev: Optional[usb.core.Device] = None  # TODO: make this a property
    self.read_endpoint: Optional[usb.core.Endpoint] = None
    self.write_endpoint: Optional[usb.core.Endpoint] = None
    self._consecutive_stalls = 0

    # Reads and writes use separate single-worker executors. The reader thread parks a long
    # blocking read on its worker; sharing one worker with writes would let that read starve
    # (and deadlock against) the write whose response the read is waiting for.
    self._read_executor: Optional[ThreadPoolExecutor] = None
    self._write_executor: Optional[ThreadPoolExecutor] = None

    # unique id in the logs
    self._unique_id = f"[{hex(self._id_vendor)}:{hex(self._id_product)}][{self._serial_number or ''}][{self._device_address or ''}]"
    self.human_readable_device_name = human_readable_device_name

  @property
  def read_executor(self) -> ThreadPoolExecutor:
    if self._read_executor is None:
      raise RuntimeError("Read executor not initialized. Call setup() first.")
    return self._read_executor

  async def write(self, data: bytes, timeout: Optional[float] = None):
    """Write data to the device.

    Args:
      data: The data to write.
      timeout: The timeout for writing to the device in seconds. If `None`, use the default timeout
        (specified by the `write_timeout` attribute).
    """

    if self.dev is None or self.read_endpoint is None:
      raise RuntimeError(f"USB device for '{self.human_readable_device_name}' is not connected.")

    if timeout is None:
      timeout = self.write_timeout

    # write command to endpoint
    loop = asyncio.get_running_loop()
    write_endpoint = self.write_endpoint
    dev = self.dev
    if self._write_executor is None or dev is None or write_endpoint is None:
      raise RuntimeError(f"Call setup() first for USB device '{self.human_readable_device_name}'.")
    await loop.run_in_executor(
      self._write_executor,
      lambda: dev.write(
        write_endpoint, data, timeout=int(timeout * 1000)
      ),  # PyUSB expects timeout in milliseconds
    )
    if self.zero_length_packets and len(data) % write_endpoint.wMaxPacketSize == 0:
      # send a zero-length packet to indicate the end of the transfer
      await loop.run_in_executor(
        self._write_executor,
        lambda: dev.write(write_endpoint, b"", timeout=int(timeout * 1000)),
      )
    logger.log(LOG_LEVEL_IO, "%s write: %s", self._unique_id, data)
    capturer.record(
      USBCommand(
        device_id=self._unique_id,
        action="write",
        data=data.decode("unicode_escape", errors="backslashreplace"),
      )
    )
    emit_event(
      "io.write",
      transport="usb",
      device=self.human_readable_device_name,
      device_id=self._unique_id,
      data=data.decode("utf-8", errors="backslashreplace"),
    )

  def _read_size(self, size: Optional[int], endpoint: Optional[int]) -> int:
    """Use the caller's byte limit or a default buffer rounded up to whole endpoint packets."""
    if size is not None:
      return size
    if self.dev is None or self.read_endpoint is None:
      raise RuntimeError(f"USB device for '{self.human_readable_device_name}' is not connected.")
    packet_size: int = self.read_endpoint.wMaxPacketSize
    if endpoint is not None:
      interface = self.dev.get_active_configuration()[(0, 0)]
      ep = usb.util.find_descriptor(interface, bEndpointAddress=endpoint)
      if ep is None:
        raise ValueError(f"Endpoint 0x{endpoint:02x} not found.")
      packet_size = ep.wMaxPacketSize
    return ((_DEFAULT_READ_TRANSFER_SIZE + packet_size - 1) // packet_size) * packet_size

  def _read_packet(
    self,
    size: Optional[int] = None,
    timeout: Optional[float] = None,
    endpoint: Optional[int] = None,
  ) -> Optional[bytearray]:
    """Read one USB transfer, which can contain multiple endpoint packets.

    Args:
      size: The maximum number of bytes to read. If `None`, use the default transfer size.
      timeout: The timeout for reading from the device in seconds. If `None`, use the default
        timeout (specified by the `packet_read_timeout` attribute).
      endpoint: The endpoint address to read from. If `None`, use the default read endpoint.

    Returns:
      A bytearray containing the data read, or None if no data was received: the read timed
      out, or the endpoint had stalled and its halt was cleared.

    Raises:
      usb.core.USBError: any other failure, such as a device that is gone, or an endpoint that
        stalls `_MAX_CONSECUTIVE_STALLS` times in a row with no transfer between. Such a read
        fails at once, so returning None would have callers retry it in a tight loop.
    """

    if self.dev is None or self.read_endpoint is None:
      raise RuntimeError(f"USB device for '{self.human_readable_device_name}' is not connected.")

    ep = endpoint if endpoint is not None else self.read_endpoint
    if ep is None:
      raise RuntimeError("Read endpoint not found. Call setup() first.")

    read_size = self._read_size(size, endpoint)

    if timeout is None:
      timeout = self.packet_read_timeout

    try:
      res = self.dev.read(
        ep,
        read_size,
        timeout=int(timeout * 1000),  # timeout in ms
      )
    except usb.core.USBTimeoutError:
      return None  # No data available (yet).
    except usb.core.USBError as error:
      if error.errno != errno.EPIPE:
        raise
      self._consecutive_stalls += 1
      if self._consecutive_stalls >= _MAX_CONSECUTIVE_STALLS:
        self._consecutive_stalls = 0
        raise
      logger.warning("%s read endpoint stalled; clearing its halt: %s", self._unique_id, error)
      self.dev.clear_halt(ep)
      return None

    self._consecutive_stalls = 0
    if res is not None:
      return bytearray(res)
    return None

  async def read(
    self,
    timeout: Optional[int] = None,
    size: Optional[int] = None,
    endpoint: Optional[int] = None,
  ) -> bytes:
    """Read a response from the device.

    Args:
      timeout: The timeout for reading from the device in seconds. If `None`, use the default
        timeout (specified by the `read_timeout` attribute).
      size: The maximum number of bytes to read. If `None`, read until a short transfer or
        timeout, using a 4,000-byte buffer rounded up to a multiple of the endpoint packet size.
      endpoint: The endpoint address to read from. If `None`, use the configured read endpoint.

    Raises:
      TimeoutError: no response arrived within the timeout.
      usb.core.USBError: the read failed, as `_read_packet` raises it.
    """

    if self.dev is None or self.read_endpoint is None:
      raise RuntimeError(f"USB device for '{self.human_readable_device_name}' is not connected.")

    if timeout is None:
      timeout = self.read_timeout

    def read_or_timeout() -> bytes:
      """Read through the terminating short transfer or the caller's explicit byte limit."""
      timeout_time = time.time() + timeout
      transfer_size = self._read_size(size, endpoint)

      while time.time() < timeout_time:
        resp = bytearray()
        last_packet: Optional[bytearray] = None
        while True:
          remaining = size - len(resp) if size is not None else transfer_size
          last_packet = self._read_packet(size=remaining, endpoint=endpoint)
          if last_packet is not None:
            resp += last_packet
          # A transfer shorter than requested has consumed the short packet (including a ZLP).
          # Its data length can still be an exact multiple of the endpoint packet size.
          if last_packet is None or len(last_packet) < remaining:
            break
          if size is not None and len(resp) >= size:
            break

        if len(resp) == 0:
          continue

        logger.log(LOG_LEVEL_IO, "%s read: %s", self._unique_id, resp)
        capturer.record(
          USBCommand(
            device_id=self._unique_id,
            action="read",
            data=resp.decode("unicode_escape", errors="backslashreplace"),
          )
        )
        return bytes(resp)

      raise TimeoutError(
        f"Timeout while reading from USB device '{self.human_readable_device_name}'."
      )

    loop = asyncio.get_running_loop()
    if self._read_executor is None or self.dev is None:
      raise RuntimeError(f"Call setup() first for USB device '{self.human_readable_device_name}'.")
    response = await loop.run_in_executor(self._read_executor, read_or_timeout)
    # Emit on the calling task, not the executor thread, so the operation context survives.
    emit_event(
      "io.read",
      transport="usb",
      device=self.human_readable_device_name,
      device_id=self._unique_id,
      data=response.decode("utf-8", errors="backslashreplace"),
    )
    return response

  async def drain(
    self,
    endpoint: Optional[int] = None,
    timeout: float = 0.05,
    size: Optional[int] = None,
    max_duration: float = 1,
  ) -> None:
    """Discard queued input from an endpoint until no packet arrives before the timeout."""
    if self.dev is None or self.read_endpoint is None:
      raise RuntimeError(f"USB device for '{self.human_readable_device_name}' is not connected.")

    deadline = time.monotonic() + max_duration
    loop = asyncio.get_running_loop()
    while time.monotonic() < deadline:
      packet = await loop.run_in_executor(
        self.read_executor,
        lambda: self._read_packet(size=size, timeout=timeout, endpoint=endpoint),
      )
      if packet is None:
        return

    raise TimeoutError(f"Timed out draining USB device '{self.human_readable_device_name}'.")

  def get_available_devices(self) -> List["usb.core.Device"]:
    """Get a list of available devices that match the specified vendor and product IDs, and serial
    number and device_address if specified."""

    found_devices = libusb_package.find(
      idVendor=self._id_vendor,
      idProduct=self._id_product,
      find_all=True,
    )
    devices: List["usb.core.Device"] = []
    for dev in found_devices:
      if self._device_address is not None:
        if dev.address is None:
          raise RuntimeError(
            f"A device address was specified for '{self.human_readable_device_name}', but the backend used for PyUSB does "
            "not support device addresses."
          )

        if dev.address != self._device_address:
          continue

      if self._serial_number is not None:
        # PyUSB reads the serial number descriptor on first access; `_serial_number` is only its
        # cache, empty until then.
        if dev.iSerialNumber == 0 or dev.serial_number is None:
          raise RuntimeError(
            f"A serial number was specified for '{self.human_readable_device_name}', but the device does not have a serial number."
          )

        if dev.serial_number != self._serial_number:
          continue

      devices.append(dev)

    return devices

  def list_available_devices(self) -> None:
    """Utility to list all devices that match the specified vendor and product IDs, and serial
    number and address if specified. You can use this to discover the serial number and address of
    your device, if using multiple. Note that devices may not have a unique serial number."""

    for dev in self.get_available_devices():
      print(dev)

  def _serialize_ctrl_transfer_request(
    self,
    bmRequestType: int,
    bRequest: int,
    wValue: int,
    wIndex: int,
    data_or_wLength: Union[int, bytes],
  ) -> str:
    return " ".join(map(str, [bmRequestType, bRequest, wValue, wIndex, data_or_wLength]))

  def ctrl_transfer(
    self,
    bmRequestType: int,
    bRequest: int,
    wValue: int,
    wIndex: int,
    data_or_wLength: Union[int, bytes],
    timeout: Optional[int] = None,
  ) -> bytearray:
    """Send a control transfer: a read of ``data_or_wLength`` bytes, or a write of the bytes given.

    Returns:
      The bytes read; empty for a write.
    """
    if self.dev is None:
      raise RuntimeError(f"USB device for '{self.human_readable_device_name}' is not connected.")

    if timeout is None:
      timeout = self.read_timeout

    res = self.dev.ctrl_transfer(
      bmRequestType=bmRequestType,
      bRequest=bRequest,
      wValue=wValue,
      wIndex=wIndex,
      data_or_wLength=data_or_wLength,
      timeout=timeout * 1000,  # timeout in ms
    )
    # pyusb returns the data of a read, and the number of bytes sent for a write.
    response = bytearray() if isinstance(res, int) else bytearray(res)

    logger.log(
      LOG_LEVEL_IO,
      "%s ctrl_transfer: %s",
      self._unique_id,
      self._serialize_ctrl_transfer_request(
        bmRequestType, bRequest, wValue, wIndex, data_or_wLength
      ),
    )

    capturer.record(
      USBCommand(
        device_id=self._unique_id,
        action="ctrl_transfer_request",
        data=self._serialize_ctrl_transfer_request(
          bmRequestType, bRequest, wValue, wIndex, data_or_wLength
        ),
      )
    )
    capturer.record(
      USBCommand(
        device_id=self._unique_id,
        action="ctrl_transfer_response",
        data=" ".join(map(str, response)),
      )
    )

    return response

  def _setup_sync(self, empty_buffer: bool) -> None:
    """Open the device, resolve the endpoints and drain stale packets. Runs off the event loop."""

    logger.info("Finding USB device...")

    devices = self.get_available_devices()
    if len(devices) == 0:
      raise RuntimeError("USB device not found.")
    if len(devices) > 1:
      logger.warning("Multiple devices found. Using the first one.")
    self.dev = devices[0]
    self._consecutive_stalls = 0

    logger.info("Found USB device.")

    # set the active configuration. With no arguments, the first
    # configuration will be the active one
    if self.configuration_callback is not None:
      self.configuration_callback(self.dev)
    else:
      self.dev.set_configuration()

    cfg = self.dev.get_active_configuration()
    intf = cfg[(0, 0)]

    if self.write_endpoint_address is not None:
      self.write_endpoint = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: e.bEndpointAddress == self.write_endpoint_address,
      )
    else:
      self.write_endpoint = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: (
          usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
        ),
      )

    if self.read_endpoint_address is not None:
      self.read_endpoint = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: e.bEndpointAddress == self.read_endpoint_address,
      )
    else:
      self.read_endpoint = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: (
          usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN
        ),
      )

    logger.info(
      "Found endpoints. \nWrite:\n %s \nRead:\n %s",
      self.write_endpoint,
      self.read_endpoint,
    )

    # Empty the read buffer.
    if empty_buffer:
      while self._read_packet() is not None:
        pass

  async def setup(self, empty_buffer=True):
    """Initialize the USB connection to the machine."""

    if self.dev is not None:
      # previous setup did not properly finish,
      # or we are re-initializing the device.
      logger.warning("USB device already connected. Closing previous connection.")
      await self.stop()

    if not USE_USB:
      raise RuntimeError(
        "pyusb/libusb is not installed. Install with: pip install pylabrobot[usb]. "
        f"Import error: {_USB_IMPORT_ERROR}. "
        "https://docs.pylabrobot.org/installation.html"
      )

    self._read_executor = ThreadPoolExecutor(max_workers=self.max_workers)
    self._write_executor = ThreadPoolExecutor(max_workers=self.max_workers)

    loop = asyncio.get_running_loop()
    setup_future = loop.run_in_executor(self._read_executor, self._setup_sync, empty_buffer)
    try:
      await asyncio.shield(setup_future)
    except BaseException as exc:
      if isinstance(exc, asyncio.CancelledError):
        try:
          await setup_future
        except BaseException:
          pass
      if self.dev is not None:
        dev = self.dev
        try:
          await loop.run_in_executor(self._read_executor, lambda: usb.util.dispose_resources(dev))
        except Exception:
          logger.warning("Failed to dispose USB device after setup failure", exc_info=True)
        self.dev = None
        self.read_endpoint = None
        self.write_endpoint = None
      self._shutdown_executors()
      raise

  def _shutdown_executors(self) -> None:
    for executor in (self._read_executor, self._write_executor):
      if executor is not None:
        # the workers are idle here, so this does not block the event loop
        executor.shutdown(wait=False, cancel_futures=True)
    self._read_executor = self._write_executor = None

  async def stop(self):
    """Close the USB connection to the machine. Safe to call multiple times."""

    if self.dev is None:
      self._shutdown_executors()
      return
    logger.warning("Closing connection to USB device.")
    loop = asyncio.get_running_loop()
    dev = self.dev
    await loop.run_in_executor(self._read_executor, lambda: usb.util.dispose_resources(dev))
    self.dev = None

    self._shutdown_executors()

  def serialize(self) -> dict:
    """Serialize the backend to a dictionary."""

    d = {
      **super().serialize(),
      "human_readable_device_name": self.human_readable_device_name,
      "id_vendor": self._id_vendor,
      "id_product": self._id_product,
      "device_address": self._device_address,
      "serial_number": self._serial_number,
      "packet_read_timeout": self.packet_read_timeout,
      "read_timeout": self.read_timeout,
      "write_timeout": self.write_timeout,
    }
    if self.read_endpoint_address is not None:
      d["read_endpoint_address"] = self.read_endpoint_address
    if self.write_endpoint_address is not None:
      d["write_endpoint_address"] = self.write_endpoint_address
    if not self.zero_length_packets:
      d["zero_length_packets"] = False
    return d


class USBValidator(USB):
  def __init__(
    self,
    cr: "CaptureReader",
    human_readable_device_name: str,
    id_vendor: int,
    id_product: int,
    device_address: Optional[int] = None,
    serial_number: Optional[str] = None,
    packet_read_timeout: int = 3,
    read_timeout: int = 30,
    write_timeout: int = 30,
    read_endpoint_address: Optional[int] = None,
    write_endpoint_address: Optional[int] = None,
    configuration_callback: Optional[Callable[["usb.core.Device"], None]] = None,
    max_workers: int = 1,
    zero_length_packets: bool = True,
  ):
    super().__init__(
      human_readable_device_name=human_readable_device_name,
      id_vendor=id_vendor,
      id_product=id_product,
      device_address=device_address,
      serial_number=serial_number,
      packet_read_timeout=packet_read_timeout,
      read_timeout=read_timeout,
      write_timeout=write_timeout,
      read_endpoint_address=read_endpoint_address,
      write_endpoint_address=write_endpoint_address,
      configuration_callback=configuration_callback,
      max_workers=max_workers,
      zero_length_packets=zero_length_packets,
    )
    self.cr = cr

  async def setup(self, empty_buffer=True):
    pass

  async def write(self, data: bytes, timeout: Optional[float] = None):
    next_command = USBCommand(**self.cr.next_command())
    if not (
      next_command.module == "usb"
      and next_command.device_id == self._unique_id
      and next_command.action == "write"
    ):
      raise ValidationError("next command is not write")
    decoded = data.decode("unicode_escape", errors="backslashreplace")
    if not next_command.data == decoded:
      align_sequences(expected=next_command.data, actual=decoded)
      raise ValidationError("Data mismatch: difference was written to stdout.")

  async def read(
    self,
    timeout: Optional[float] = None,
    size: Optional[int] = None,
    endpoint: Optional[int] = None,
  ) -> bytes:
    next_command = USBCommand(**self.cr.next_command())
    if not (
      next_command.module == "usb"
      and next_command.device_id == self._unique_id
      and next_command.action == "read"
    ):
      raise ValidationError("next command is not read")
    data = next_command.data.encode()
    if size is not None:
      data = data[:size]
    return data

  async def drain(
    self,
    endpoint: Optional[int] = None,
    timeout: float = 0.05,
    size: Optional[int] = None,
    max_duration: float = 1,
  ) -> None:
    pass

  def ctrl_transfer(
    self,
    bmRequestType: int,
    bRequest: int,
    wValue: int,
    wIndex: int,
    data_or_wLength: Union[int, bytes],
    timeout: Optional[int] = None,
  ) -> bytearray:
    next_command = USBCommand(**self.cr.next_command())
    if not (
      next_command.module == "usb"
      and next_command.device_id == self._unique_id
      and next_command.action == "ctrl_transfer_request"
    ):
      raise ValidationError("next command is not ctrl_transfer_request")

    if not next_command.data == self._serialize_ctrl_transfer_request(
      bmRequestType, bRequest, wValue, wIndex, data_or_wLength
    ):
      align_sequences(
        expected=next_command.data,
        actual=self._serialize_ctrl_transfer_request(
          bmRequestType, bRequest, wValue, wIndex, data_or_wLength
        ),
      )
      raise ValidationError("Data mismatch: difference was written to stdout.")

    next_command = USBCommand(**self.cr.next_command())
    if not (
      next_command.module == "usb"
      and next_command.device_id == self._unique_id
      and next_command.action == "ctrl_transfer_response"
    ):
      raise ValidationError("next command is not ctrl_transfer_response")
    return bytearray(map(int, next_command.data.split()))
