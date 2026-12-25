import asyncio
import logging
import re
from typing import Dict, Literal, Optional, Sequence, Union

from pylabrobot.io.serial import Serial
from pylabrobot.resources.barcode import (
  Barcode,
  Barcode1DSymbology,
  Barcode2DSymbology,
  BarcodePosition,
)

logger = logging.getLogger(__name__)

# An AIM symbology identifier (ISO/IEC 15424): "]", a letter for the symbology, and a modifier.
_AIM_IDENTIFIER = re.compile(r"\]([A-Za-z])[0-9A-Za-z]")

# The symbology that each letter sets. C is also the letter of ISBT 128 and GS1-128, which are
# printed as Code 128. The letters of EAN and UPC (E), PDF417 and MicroPDF417 (L), and GS1 DataBar
# and composite codes (e) set none, because they do not tell the two apart.
_AIM_SYMBOLOGIES: Dict[str, Union[Barcode1DSymbology, Barcode2DSymbology]] = {
  "A": "Code 39",
  "C": "Code 128 (Subset B and C)",
  "F": "Codebar",
  "G": "Code 93",
  "I": "Code 2of5 Interleaved",
  "Q": "QR Code",
  "U": "Maxi Code",
  "d": "Data Matrix",
  "z": "Aztec",
}


class SerialBarcodeScanner:
  """Barcode scanner that returns one barcode per terminated serial line.

  This class is intended for scanners configured as RS-232 or USB virtual COM devices. It reads
  bytes from :class:`pylabrobot.io.Serial` until a configured line terminator is seen.

  A scanner can be set to put an AIM symbology identifier in front of each barcode, such as ``]C0``
  for Code 128. With ``parse_aim_identifier=True``, :meth:`scan_barcode` takes the identifier off
  and sets the barcode's symbology from it.
  """

  def __init__(
    self,
    port: Optional[str] = None,
    vid: Optional[int] = None,
    pid: Optional[int] = None,
    baudrate: int = 9600,
    bytesize: int = 8,
    parity: str = "N",
    stopbits: int = 1,
    write_timeout: float = 1,
    read_timeout: float = 1,
    rtscts: bool = False,
    dsrdtr: bool = False,
    xonxoff: bool = False,
    encoding: str = "utf-8",
    terminators: Sequence[bytes] = (b"\r", b"\n"),
    max_line_length: int = 4096,
    trigger_command: Optional[bytes] = None,
    untrigger_command: Optional[bytes] = None,
    parse_aim_identifier: bool = False,
  ) -> None:
    if len(terminators) == 0:
      raise ValueError("At least one line terminator must be configured.")
    if any(len(t) != 1 for t in terminators):
      raise ValueError("SerialBarcodeScanner only supports one-byte terminators.")
    if max_line_length <= 0:
      raise ValueError("max_line_length must be positive.")

    self.io = Serial(
      human_readable_device_name="Serial Barcode Scanner",
      port=port,
      vid=vid,
      pid=pid,
      baudrate=baudrate,
      bytesize=bytesize,
      parity=parity,
      stopbits=stopbits,
      write_timeout=write_timeout,
      timeout=read_timeout,
      rtscts=rtscts,
      dsrdtr=dsrdtr,
      xonxoff=xonxoff,
    )
    self.encoding = encoding
    self.terminators = tuple(terminators)
    self.max_line_length = max_line_length

    self.trigger_command = trigger_command
    self.untrigger_command = untrigger_command
    self.parse_aim_identifier = parse_aim_identifier

  async def setup(self) -> None:
    """Connect to the scanner's serial port."""
    await self.io.setup()
    logger.info("[Serial barcode scanner %s] connected", self.io.port)

  async def stop(self) -> None:
    """Disconnect from the scanner's serial port."""
    await self.io.stop()
    logger.info("[Serial barcode scanner %s] disconnected", self.io.port)

  async def read_line(self, timeout: Optional[float] = None) -> str:
    """Read one barcode line from the serial stream.

    Args:
      timeout: Optional total read timeout in seconds. If omitted, the
        underlying :class:`pylabrobot.io.Serial` timeout is used.

    Returns:
      The decoded line without the trailing line terminator. A terminator with
      nothing before it, such as the LF of a CR LF, is skipped but counts toward
      ``max_line_length``. If the timeout elapses or ``max_line_length`` bytes
      are read before a terminator ends the line, returns the part of the line
      read so far, which is an empty string if no byte of a line was read.
    """
    if timeout is not None and timeout < 0:
      raise ValueError("timeout must be non-negative.")

    raw = await self._read_until_terminator(timeout=timeout)
    while any(raw.endswith(terminator) for terminator in self.terminators):
      raw = raw[:-1]
    return raw.decode(self.encoding, errors="replace")

  async def write(self, data: bytes) -> None:
    """Write raw bytes to the scanner."""
    await self.io.write(data)

  async def _read_until_terminator(self, timeout: Optional[float]) -> bytes:
    """Read bytes until a terminator follows data, or the timeout or length limit is reached."""
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    buf = bytearray()
    skipped = 0  # skipped terminators count toward max_line_length, so every call returns

    while len(buf) + skipped < self.max_line_length:
      if deadline is None:
        chunk = await self.io.read(1)
      else:
        remaining = deadline - loop.time()
        if remaining <= 0:
          break
        with self.io.temporary_timeout(remaining):
          chunk = await self.io.read(1)

      if len(chunk) == 0:
        break
      if bytes(chunk) in self.terminators and len(buf) == 0:
        skipped += 1
        continue  # a terminator with nothing before it, such as the LF of a CR LF, ends no line
      buf.extend(chunk)
      if bytes(chunk) in self.terminators:
        break

    return bytes(buf)

  async def reset_input_buffer(self) -> None:
    """Clear unread bytes buffered by the serial transport."""
    await self.io.reset_input_buffer()

  async def scan_barcode(
    self,
    read_time: Optional[float] = None,
    symbology: Union[Barcode1DSymbology, Literal["unknown"]] = "unknown",
    position_on_resource: BarcodePosition = "bottom",
  ) -> Optional[Barcode]:
    """Scan one barcode from the serial stream.

    Args:
      read_time: Maximum number of seconds to wait for a barcode. If omitted, the configured serial
        read timeout is used.
      symbology: Symbology assigned to the returned barcode. With ``parse_aim_identifier``, this is
        the fallback for a barcode without an AIM identifier, or with one whose letter sets no
        symbology, such as ``]E0`` for EAN-13 and UPC.
      position_on_resource: Position assigned to the returned barcode.

    Returns:
      The scanned barcode, or ``None`` if no data is received before the timeout.
    """
    if read_time is not None and read_time < 0:
      raise ValueError("read_time must be non-negative.")

    if self.trigger_command is not None:
      await self.write(self.trigger_command)

    try:
      data = await self.read_line(timeout=read_time)
    finally:
      if self.untrigger_command is not None:
        await self.write(self.untrigger_command)

    identified_symbology: Optional[Union[Barcode1DSymbology, Barcode2DSymbology]] = None
    if self.parse_aim_identifier:
      identifier = _AIM_IDENTIFIER.match(data)
      if identifier is not None:
        identified_symbology = _AIM_SYMBOLOGIES.get(identifier.group(1))
        data = data[identifier.end() :]

    if data == "":
      return None

    logger.info("[Serial barcode scanner %s] scanned barcode: %s", self.io.port, data)
    return Barcode(
      data=data,
      symbology=identified_symbology or symbology,
      position_on_resource=position_on_resource,
    )
