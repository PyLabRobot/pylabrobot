"""Ziath DataPaq 2D rack scanner, driven through the DataPaq remote-control server.

Ziath's camera rack scanners (Express, Express 2, Mirage, Cube and older flatbeds) take an image of
the underside of a tube rack; the DataPaq PC software decodes the 2D (Data Matrix) codes. DataPaq
ships ``Server.exe``, a headless build that accepts text commands over TCP::

  "C:\\Program Files\\Ziath\\DataPaq\\Server.exe" -s            # listens on port 8888
  "C:\\Program Files\\Ziath\\DataPaq\\Server.exe" -s -p 8899    # custom port

Protocol (DataPaq Remote Control User Guide v3.18):

* Commands are ASCII lines terminated by ``\\r\\n``; every response line ends in ``\\r\\n``.
* A successful response is zero or more data lines followed by ``OK``.
* A failure is two lines: ``ERR<n>`` and a description, e.g. ``ERR8`` / ``Failed to scan: ...``.
* ``SCAN`` and ``SCAN_IMAGE`` first acknowledge with ``OK``, then run the scanner, then send the
  results followed by another ``OK``.
* Images come back as base64 lines, then an empty line, then ``OK``.

Racks are addressed by a *UID*: the "unique ID" given to a plate group in the DataPaq GUI
(Configure > Add Rack). Use :meth:`ZiathDataPaq.get_uids` to list them.

DataPaq in trial (unlicensed) mode replaces barcodes at random positions with ``TRIAL``. Those
positions are reported with status ``"TRIAL"`` rather than as real barcodes.
"""

from __future__ import annotations

import base64
import csv
import io
import logging
import re
from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Sequence

from pylabrobot.io.socket import Socket
from pylabrobot.resources.barcode import Barcode

logger = logging.getLogger(__name__)

DEFAULT_COMMAND_PORT = 8888

ScanStatus = Literal["OK", "EMPTY", "NOREAD", "TRIAL"]
DataPaqStatus = Literal["IDLE", "BUSY", "ERROR"]
ImageFormat = Literal["png", "jpeg", "bmp"]

_ROWS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ERROR_LINE = re.compile(r"^ERR\d*$")

# Error codes from the DataPaq Remote Control User Guide v3.18.
ERROR_CODES: Dict[str, str] = {
  "ERR1": "The unique ID and the export method must be supplied on a scan",
  "ERR2": "The export methods can only be xml, text, json or excel",
  "ERR3": "The unique ID must be supplied on a calibrate",
  "ERR4": "Failed to cleanly shut down",
  "ERR6": "Unknown Command",
  "ERR7": "Server busy",
  "ERR8": "Failed to scan",
  "ERR9": "Please provide image number to return",
  "ERR10": "Image number is not numerical",
  "ERR11": "Error writing image to client",
  "ERR12": "No image available to return",
  "ERR13": "Linear barcode not read",
  "ERR14": "Cannot communicate to linear barcode scanner",
  "ERR15": "Linear barcode scanner not enabled",
  "ERR16": "To save an image provide the scan position and save location",
  "ERR17": "Save image failed",
  "ERR22": "Please provide an integer as a scale factor",
  "ERR23": "Too many connections",
  "ERR24": "Cannot set hardware port while hardware linear scanner not used",
  "ERR25": "Acceptable image formats are png, jpeg or bmp",
  "ERR26": "Uid not known",
  "ERR27": "Uid must be provided",
  "ERR28": "Uid must be provided on scan image",
  "ERR29": "Duplicate wait value must be a positive number",
  "ERR30": "Activator Uid not set",
  "ERR31": "Cannot activate while processing command",
  "ERR32": "Ziath linear scanner must be enabled to use the activator",
  "ERR33": "Failed to get connected scanners",
  "ERR34": "Activator uid not set",
}


class ZiathDataPaqError(RuntimeError):
  """An ``ERR`` response from the DataPaq server.

  Attributes:
    code: The error code line, e.g. ``"ERR8"`` (``"ERR"`` when the server sends no number).
    description: The description line sent by the server.
  """

  def __init__(self, code: str, description: str) -> None:
    super().__init__(f"{code}: {description}")
    self.code = code
    self.description = description


@dataclass(frozen=True)
class RackGroup:
  """A rack (plate group) configured in DataPaq.

  Attributes:
    uid: Remote identifier passed to :meth:`ZiathDataPaq.scan`.
    scanner_name: Name of the scanner the group uses.
    name: Name of the plate group.
  """

  uid: str
  scanner_name: str
  name: str


@dataclass
class TubeScanEntry:
  """One rack position.

  Attributes:
    position: Rack position such as ``"A1"``.
    barcode: Decoded tube barcode, or ``None`` when no code was read.
    status: ``"OK"`` when decoded, ``"EMPTY"`` for no tube, ``"NOREAD"`` for a tube whose code
      could not be decoded, ``"TRIAL"`` for a position masked by unlicensed DataPaq.
    raw: The cell exactly as DataPaq reported it.
  """

  position: str
  barcode: Optional[Barcode]
  status: ScanStatus
  raw: str


@dataclass
class RackScanResult:
  """Decoded contents of one rack.

  Attributes:
    rack_barcode: The rack's 1D barcode as reported by DataPaq (``None`` if unknown).
    entries: One entry per position, in the order DataPaq reported them.
    scan_id: DataPaq's scan identifier.
    date: Scan timestamp as reported by DataPaq.
  """

  rack_barcode: Optional[str]
  entries: List[TubeScanEntry] = field(default_factory=list)
  scan_id: Optional[str] = None
  date: Optional[str] = None

  def barcodes(self) -> Dict[str, Optional[str]]:
    """Map each position to its decoded barcode (``None`` when not decoded)."""
    return {e.position: (e.barcode.data if e.barcode else None) for e in self.entries}


def _classify(cell: str) -> ScanStatus:
  value = cell.strip().upper()
  if value in {"", "EMPTY", "NO TUBE", "NO_TUBE"}:
    return "EMPTY"
  if value == "TRIAL":
    return "TRIAL"
  if value in {"NOREAD", "NO READ", "NO_READ", "ERROR", "DECODE ERROR"} or "FAIL" in value:
    return "NOREAD"
  return "OK"


def _position(row: str, col: str) -> str:
  row, col = row.strip(), col.strip()
  if row.isdigit():  # some export templates number rows from 1
    row = _ROWS[int(row) - 1]
  return f"{row.upper()}{int(col)}"


def parse_text_scan(text: str) -> List[RackScanResult]:
  """Parse DataPaq's ``text`` export into one result per rack.

  The default template is a CSV with header ``ScanID,Date,RackBarcode,Row,Col,tubeBarcode``.
  Columns are found by header name (case-insensitive), so reordered templates still parse.

  Raises:
    ValueError: If the header lacks the row, column or tube barcode columns.
  """
  rows = [r for r in csv.reader(io.StringIO(text.strip())) if any(c.strip() for c in r)]
  if not rows:
    return []
  header = [h.strip().lower() for h in rows[0]]

  def col(*names: str) -> Optional[int]:
    for n in names:
      if n in header:
        return header.index(n)
    return None

  i_row, i_col = col("row"), col("col", "column")
  i_tube = col("tubebarcode", "tube barcode", "barcode")
  i_rack = col("rackbarcode", "rack barcode", "containerid", "containerbarcode")
  i_scan, i_date = col("scanid"), col("date")
  if i_row is None or i_col is None or i_tube is None:
    raise ValueError(f"Unrecognised DataPaq text export header: {rows[0]!r}")

  racks: Dict[Optional[str], RackScanResult] = {}
  for r in rows[1:]:
    rack = r[i_rack].strip() if i_rack is not None else None
    result = racks.get(rack)
    if result is None:
      result = racks[rack] = RackScanResult(
        rack_barcode=rack or None,
        scan_id=r[i_scan].strip() if i_scan is not None else None,
        date=r[i_date].strip() if i_date is not None else None,
      )
    raw = r[i_tube] if i_tube < len(r) else ""
    status = _classify(raw)
    barcode = (
      Barcode(data=raw.strip(), symbology="Data Matrix", position_on_resource="bottom")
      if status == "OK"
      else None
    )
    result.entries.append(
      TubeScanEntry(position=_position(r[i_row], r[i_col]), barcode=barcode, status=status, raw=raw)
    )
  return list(racks.values())


class ZiathDataPaq:
  """Ziath 2D rack scanner controlled through the DataPaq remote-control TCP server.

  DataPaq ``Server.exe -s`` must be running (on this PC or another one) with the scanner and the
  rack (UID) configured in the DataPaq GUI.

  Args:
    host: Host running DataPaq ``Server.exe``.
    port: Command port (``-p``; DataPaq default 8888).
    scan_timeout: Seconds to wait for a scan to finish.
    read_timeout: Seconds to wait for replies to non-scan commands.

  Example::

    scanner = ZiathDataPaq()
    await scanner.setup()
    groups = await scanner.get_uids()
    racks = await scanner.scan(groups[0].uid)
    print(racks[0].barcodes())
  """

  def __init__(
    self,
    host: str = "localhost",
    port: int = DEFAULT_COMMAND_PORT,
    scan_timeout: float = 120.0,
    read_timeout: float = 10.0,
  ) -> None:
    self.scan_timeout = scan_timeout
    self._connected = False
    self.io = Socket(
      human_readable_device_name="Ziath DataPaq server",
      host=host,
      port=port,
      read_timeout=read_timeout,
    )

  async def setup(self) -> None:
    """Connect to the DataPaq server and log its version."""
    if self._connected:
      return
    logger.warning(
      "The Ziath DataPaq driver has not been verified against a live scanner yet. "
      "Please report results so this warning can be removed."
    )
    try:
      await self.io.setup()
      version = await self.get_version()
    except BaseException:
      await self.io.stop()
      raise
    self._connected = True
    logger.info("Connected to Ziath DataPaq server version %s", version)

  async def stop(self) -> None:
    """Disconnect this client (``CLOSE``); the DataPaq server keeps running."""
    if not self._connected:
      return
    self._connected = False
    try:
      await self.io.write(b"CLOSE\r\n")
      await self._read_response()
    except Exception:  # the server may close first; we are disconnecting anyway
      logger.debug("CLOSE was not acknowledged", exc_info=True)
    finally:
      await self.io.stop()

  # -- protocol ---------------------------------------------------------------------------------

  async def _readline(self, timeout: Optional[float] = None) -> str:
    data = await self.io.readline(timeout=timeout)
    if not data:
      raise ConnectionError("DataPaq server closed the connection")
    return data.decode("latin-1").rstrip("\r\n")

  async def _read_response(self, timeout: Optional[float] = None) -> List[str]:
    """Read data lines up to the terminating ``OK``; raise on ``ERR``."""
    lines: List[str] = []
    while True:
      line = await self._readline(timeout)
      if line.strip() == "OK":
        return lines
      if _ERROR_LINE.match(line.strip()):
        code = line.strip()
        description = await self._readline(timeout)
        raise ZiathDataPaqError(code, description or ERROR_CODES.get(code, ""))
      lines.append(line)

  async def _send_command(self, command: str, timeout: Optional[float] = None) -> List[str]:
    """Send one raw command line and return the data lines before ``OK``."""
    if "\r" in command or "\n" in command:
      raise ValueError("DataPaq commands must be a single line")
    logger.debug("DataPaq <- %s", command)
    await self.io.write(command.encode("latin-1") + b"\r\n")
    lines = await self._read_response(timeout)
    logger.debug("DataPaq -> %d line(s)", len(lines))
    return lines

  async def _query(self, command: str) -> str:
    lines = await self._send_command(command)
    return "\n".join(lines).strip()

  async def _query_bool(self, command: str) -> bool:
    return (await self._query(command)).upper() == "TRUE"

  async def _two_phase(self, command: str) -> List[str]:
    """Commands that acknowledge with ``OK``, run the scanner, then answer and ``OK`` again."""
    ack = await self._send_command(command)
    if ack:
      logger.debug("Unexpected lines before scan acknowledgement: %r", ack)
    return await self._read_response(timeout=self.scan_timeout)

  # -- system -----------------------------------------------------------------------------------

  async def get_version(self) -> str:
    """DataPaq software version."""
    return await self._query("VERSION")

  async def get_status(self) -> DataPaqStatus:
    """``IDLE``, ``BUSY`` or ``ERROR`` (kept until a command succeeds)."""
    return await self._query("STATUS")  # type: ignore[return-value]

  async def get_licence_details(self) -> str:
    """``OWNER|COMPANY|KEY|IS_TRIAL`` as reported by DataPaq."""
    return await self._query("GET_LICENCE_DETAILS")

  async def get_connected_scanners(self) -> List[str]:
    """Scanner types attached to the DataPaq PC, e.g. ``["CAMERA"]`` for an Express.

    Possible values: ``DEEP_FOCUS``, ``HIGH_SPEED``, ``HIGH_SPEED_2``, ``MULTIRACK_8800``,
    ``MULTIRACK_9000``, ``CUBE``, ``CUBE_V2``, ``MIRAGE``, ``PLUSTEC_A3``, ``CAMERA`` (Express).
    """
    text = await self._query("GET_CONNECTED_SCANNERS")
    return [s for s in text.split("|") if s.strip() and s.strip() != "NONE"]

  async def get_uids(self) -> List[RackGroup]:
    """Racks (plate groups) configured in DataPaq."""
    groups = []
    for line in await self._send_command("GET_UIDS"):
      parts = [p.strip() for p in line.split("|")]
      if len(parts) >= 3:
        groups.append(RackGroup(uid=parts[0], scanner_name=parts[1], name="|".join(parts[2:])))
      elif line.strip():
        groups.append(RackGroup(uid=parts[0], scanner_name="", name="|".join(parts[1:])))
    return groups

  async def get_rack_group_info(self) -> Dict[str, str]:
    """``GET_DETAILED_RACK_GROUP_INFO`` parsed into a dict (``UID``, ``NAME``, ``CALIBRATED`` ...)."""
    text = await self._query("GET_DETAILED_RACK_GROUP_INFO")
    info: Dict[str, str] = {}
    for part in text.split("|"):
      if "=" in part:
        key, value = part.split("=", 1)
        info[key.strip()] = value.strip()
    return info

  async def is_scanner_connected_for_uid(self, uid: str) -> bool:
    """Whether the scanner needed for rack ``uid`` is plugged in."""
    return await self._query_bool(f"IS_SCANNER_CONNECTED_FOR_UID {uid}")

  async def get_last_detailed_exception(self) -> Optional[str]:
    """Last detailed scan exception (see guide appendix), or ``None``."""
    text = await self._query("GET_LAST_DETAILED_EXCEPTION")
    return None if text in ("", "NONE") else text

  async def clear_last_detailed_exception(self) -> None:
    await self._send_command("CLEAR_LAST_DETAILED_EXCEPTION")

  # -- scanning ---------------------------------------------------------------------------------

  async def scan(
    self, uid: str, rack_barcodes: Optional[Sequence[str]] = None
  ) -> List[RackScanResult]:
    """Image and decode the rack(s) configured as ``uid``.

    Args:
      uid: DataPaq unique ID of the plate group.
      rack_barcodes: Rack barcodes to label the results with. Ignored by DataPaq when a rack
        barcode reader is fitted.

    Returns:
      One :class:`RackScanResult` per rack in the plate group.
    """
    command = f"SCAN {uid} text"
    if rack_barcodes:
      if any("," in b or " " in b for b in rack_barcodes):
        raise ValueError("rack barcodes must not contain commas or spaces")
      command += " " + ",".join(rack_barcodes)
    logger.info("Scanning rack group %s", uid)
    lines = await self._two_phase(command)
    results = parse_text_scan("\n".join(lines))
    for r in results:
      counts: Dict[str, int] = {}
      for e in r.entries:
        counts[e.status] = counts.get(e.status, 0) + 1
      logger.info("Rack %s: %s", r.rack_barcode, counts)
      if counts.get("TRIAL"):
        logger.warning("DataPaq is unlicensed: %d positions masked as TRIAL", counts["TRIAL"])
    return results

  async def scan_image(self, uid: str) -> bytes:
    """Acquire a raw image for rack ``uid`` without decoding it."""
    lines = await self._two_phase(f"SCAN_IMAGE {uid}")
    return base64.b64decode("".join(line.strip() for line in lines))

  async def get_last_image(
    self, position: int = 0, scale: float = 1.0, image_format: ImageFormat = "png"
  ) -> bytes:
    """Annotated image of the last scan at ``position`` (0-based), as encoded image bytes."""
    lines = await self._send_command(f"LAST_IMAGE {position} {scale:g} {image_format}")
    return base64.b64decode("".join(line.strip() for line in lines))

  async def get_last_raw_image(self, position: int = 0) -> bytes:
    """Raw (unannotated) PNG image of the last scan at ``position``."""
    lines = await self._send_command(f"LAST_RAW_IMAGE {position}")
    return base64.b64decode("".join(line.strip() for line in lines))

  # -- rack barcode reader ----------------------------------------------------------------------

  async def scan_rack_barcode(self) -> str:
    """Read the rack's 1D barcode with the Ziath linear reader (ZTS-1DR)."""
    return await self._query("SCAN_LINEAR_BARCODE")

  async def get_rack_barcode_reader(self) -> str:
    """Configured linear reader: ``MANUAL``, ``OPTICAL``, ``ZIATH_HARDWARE``, ``NO_SCANNER``..."""
    return await self._query("GET_CONFIGURED_LINEAR_SCANNER")

  async def enable_rack_barcode_reader(self) -> None:
    await self._send_command("ENABLE_BARCODE_SCANNER")

  async def disable_rack_barcode_reader(self) -> None:
    await self._send_command("DISABLE_BARCODE_SCANNER")
