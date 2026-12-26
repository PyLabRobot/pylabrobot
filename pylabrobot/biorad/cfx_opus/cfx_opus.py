import asyncio
import contextlib
import functools
import logging
import operator
import re
import struct
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from pylabrobot.io.serial import Serial, find_serial_ports

from .link import (
  APPLICATION,
  APPLICATION_COMMAND,
  CYCLER,
  SCANNER,
  CFXOpusError,
  CFXOpusLinkError,
  CFXOpusRefusedError,
  build_application_request,
  build_request,
  check_reply,
  parse_reply,
  reply_length,
)
from .plate_read import CFXOpusPlateRead, parse_plate_read, plate_read_number
from .protocol import BlockType, CFXOpusProtocol, encode_protocol
from .run_info import parse_run_identity
from .status import CFXOpusStatus, LidPosition, RunState, parse_status

logger = logging.getLogger(__name__)

# The lid board reports 7 ("front") for a lid closed at the end of a run.
_LID_BOARD: Dict[int, LidPosition] = {
  1: "open",
  2: "opening",
  3: "closed",
  4: "closing",
  5: "stopped",
  6: "error",
  7: "closed",
}
_BLOCK_TYPES: Dict[int, BlockType] = {11: "96", 12: "384", 13: "96_deep_well"}

# The instrument's USB serial adapter, an FTDI FT232H.
_USB_ID = (0x0403, 0x6014)
_IDENTITY = 0x596
_GET_PARAMETER = 0x03
_BOARD_GET = 0x04
_BOARD_SET = 0x05
_CANCEL_RUN = 0x46
_LID_POSITION = 0x6C
_OPEN_LID = 0x71
_CLOSE_LID = 0x72
_STOP_LID = 0x66
_BLOCK_ID = 0x55
# What the instrument's own software clears faults with; see `CFXOpus.clear_faults`.
_CLEAR_CYCLER_FAULTS = 0x69
_CLEAR_ABORT_STATE = 0x54
_CLEAR_STEPPER_FAULT = 0x21
_CLEAR_SCANNER_FAULTS = 0x1F
_KEEP_ALIVE_INTERVAL = 30.0
_RECONNECT_ATTEMPTS = 5
# STATUS? shows a command's effect a second or two after its reply.
_STATUS_LAG = 3.0
_FILE_NAME = re.compile(r"[\w .\-]+")
_RUN_INFO = "RunInfo.xml"
_PROTOCOL_NAME = re.compile(r"[A-Za-z0-9_\-]{1,40}")


def _xor(data: bytes) -> int:
  """The XOR of all bytes of ``data``."""
  return functools.reduce(operator.xor, data, 0)


def _file_checksum(data: bytes) -> int:
  """The checksum the instrument gives for a download packet: the XOR of its even-indexed bytes
  as the high byte, of its odd-indexed bytes as the low byte."""
  return _xor(data[0::2]) << 8 | _xor(data[1::2])


def _name(command: str) -> str:
  """The command word of an application command, without its arguments, for error messages."""
  return command.partition(" ")[0]


def _fit(status: CFXOpusStatus) -> bool:
  """Whether the instrument takes a lid move or a protocol: no run is going or left aborted, and it
  reports no error."""
  return status.run_state in ("idle", "complete") and not status.errors


def _link(port: Optional[str]) -> Serial:
  """The serial link to an instrument on ``port``, not yet opened."""
  return Serial(
    human_readable_device_name="Bio-Rad CFX Opus",
    port=port,
    vid=_USB_ID[0],
    pid=_USB_ID[1],
    baudrate=12_000_000,
    rtscts=True,
    timeout=0.1,
  )


class CFXOpusStartError(CFXOpusError):
  """The request to start a protocol went out, or may have, and the instrument was not seen running
  it. It refused the protocol, which only the errors of its status show, or it has not started it
  yet. Either way the previous run's files may be gone."""


class CFXOpus:
  """Bio-Rad CFX Opus real-time PCR system, over its USB port.

  The instrument runs a whole protocol by itself, closing the lid and reading the plate where the
  protocol says, and keeps each plate read as a file until the next run starts. Download the reads
  of a run (`request_plate_reads`) before starting another.
  """

  def __init__(
    self,
    port: Optional[str] = None,
    reply_timeout: float = 3.5,
    usb_serial_number: Optional[str] = None,
  ):
    """
    Args:
      port: the instrument's serial port. When None, the port is looked up each time it is opened,
        among the connected adapters with the instrument's USB ID (0403:6014), so the instrument
        is found again after its cable moves to another USB socket. That move renames the port on
        a system that names it after the socket, as macOS does for this adapter.
      reply_timeout: seconds to wait for each reply.
      usb_serial_number: require this adapter serial number when looking up the port.
        When None, accept any matching adapter.

    Raises:
      ValueError: if both ``port`` and ``usb_serial_number`` are given.
    """
    if port is not None and usb_serial_number is not None:
      raise ValueError("give the port, or the USB serial number to look it up by, not both")
    # The port in use; one that was not given is looked up each time it is opened.
    self._port = port
    self._look_up = port is None
    self._usb_serial_number = usb_serial_number
    self.io = _link(port)
    self.reply_timeout = reply_timeout
    self._lock = asyncio.Lock()
    # The instrument has one download cursor, so a download holds it from start to end.
    self._download_lock = asyncio.Lock()
    self._block: BlockType = "96"
    # Polls while a touchscreen lock may be in effect, which is longer than it is confirmed.
    self._keep_alive: Optional["asyncio.Task[None]"] = None
    # The instrument confirmed the lock.
    self._locked = False
    # (the cycle length the status showed, the length asked for) until the status shows it.
    self._cycles_asked: Tuple[int, int] = (0, 0)

  async def _read(self, size: int, timeout: float) -> bytes:
    """Read exactly ``size`` bytes.

    Raises:
      CFXOpusLinkError: if they have not all arrived within ``timeout`` s.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    data = b""
    while len(data) < size:
      if asyncio.get_running_loop().time() > deadline:
        raise CFXOpusLinkError(f"no complete reply within {timeout} s")
      data += await self.io.read(size - len(data))
    return data

  async def _exchange(self, request: bytes, function: int, timeout: float) -> bytes:
    """Send one request and return its reply's data.

    Raises:
      CFXOpusRefusedError: if the instrument answered with a non-zero link status.
      CFXOpusLinkError: if the port failed, or the reply is late, cut short, corrupt or another
        request's.
    """
    try:
      await self.io.reset_input_buffer()
      await self.io.write(request)
      header = await self._read(2, timeout)
      raw = header + await self._read(reply_length(header), timeout)
    except CFXOpusLinkError:
      raise
    # Whatever the port raises is a link failure: pyserial's OSErrors, termios.error from flushing a
    # port that a USB reset took away, Serial's RuntimeError once a reconnect has failed.
    except Exception as error:
      raise CFXOpusLinkError(f"the port failed: {error}") from error
    return check_reply(parse_reply(raw), function)

  def _find_port(self) -> str:
    """The port of the one connected adapter that is the instrument's.

    Raises:
      CFXOpusError: if no such adapter is connected, or more than one is.
    """
    ports = find_serial_ports([_USB_ID], serial_number=self._usb_serial_number)
    if len(ports) == 1:
      return ports[0]
    adapter = f"USB adapter {_USB_ID[0]:04X}:{_USB_ID[1]:04X}"
    if self._usb_serial_number is not None:
      adapter += f" with serial number {self._usb_serial_number!r}"
    if not ports:
      raise CFXOpusError(f"no CFX Opus is connected: no serial port of a {adapter}")
    raise CFXOpusError(
      f"more than one serial port of a {adapter}: {', '.join(ports)}; give the instrument's port"
    )

  async def _open(self) -> None:
    """Open the port, looked up first unless one was given, and drop what the adapter sends by
    itself just after.

    Raises:
      CFXOpusError: if the port is looked up and not exactly one adapter is the instrument's.
    """
    if self._look_up:
      self._port = await asyncio.to_thread(self._find_port)
      self.io = _link(self._port)
    await self.io.setup()
    # The adapter can send stray bytes just after opening; let them arrive, then drop them.
    await asyncio.sleep(0.05)
    await self.io.reset_input_buffer()

  async def _reconnect(self) -> None:
    """Reopen the port; the instrument reappears a second or two after a USB reset.

    Raises:
      CFXOpusLinkError: if the port does not reopen.
    """
    for attempt in range(_RECONNECT_ATTEMPTS):
      with contextlib.suppress(Exception):
        await self.io.stop()
      try:
        await self._open()
        return
      except Exception as error:
        if attempt == _RECONNECT_ATTEMPTS - 1:
          raise CFXOpusLinkError(f"the port did not reopen: {error}") from error
        await asyncio.sleep(1.0)

  async def _transact(
    self, request: bytes, function: int, timeout: Optional[float] = None, repeatable: bool = True
  ) -> bytes:
    """Send one request and return its reply's data.

    A failed exchange reopens the port. A ``repeatable`` request is then sent once more; any other
    raises CFXOpusLinkError, as it may have run. A reply with a non-zero link status is the
    instrument's answer: the port is left open and nothing is sent again.

    Raises:
      CFXOpusRefusedError: if the instrument answered with a non-zero link status.
      CFXOpusLinkError: for every other failure, which leaves open whether the request ran.
    """
    timeout = timeout or self.reply_timeout
    async with self._lock:
      try:
        return await self._exchange(request, function, timeout)
      except CFXOpusLinkError as error:
        logger.warning("[CFX Opus %s] link failed (%s); reconnecting", self._port, error)
        await self._reconnect()
        if not repeatable:
          raise CFXOpusLinkError(f"the link failed; the request may have run: {error}") from error
        return await self._exchange(request, function, timeout)

  async def _application(
    self, command: str, timeout: Optional[float] = None, repeatable: bool = True
  ) -> bytes:
    """Run an application command; its raw reply."""
    request = build_application_request(command)
    data = await self._transact(request, APPLICATION_COMMAND, timeout, repeatable)
    status_word, length = struct.unpack_from(">II", data)
    if status_word or length != len(data) - 8:
      raise CFXOpusError(f"{_name(command)}: the instrument application did not answer")
    return data[8:]

  async def _command(
    self, command: str, timeout: Optional[float] = None, repeatable: bool = True
  ) -> str:
    """Run an application command; the payload of its ``0@<payload>`` reply."""
    raw = await self._application(command, timeout, repeatable)
    reply = raw.decode("ascii", errors="replace")
    code, _, payload = reply.partition("@")
    if code != "0":
      raise CFXOpusError(f"{_name(command)} failed: {reply}")
    return payload

  async def _board_get(self, channel: int, parameter: int, index: int = 0) -> int:
    """Read ``parameter`` of the board on ``channel``; ``index`` picks one value of a parameter
    that holds several.

    Raises:
      CFXOpusRefusedError: if the instrument answered with a non-zero link status.
      CFXOpusLinkError: if the link failed.
    """
    request = build_request(channel, _BOARD_GET, struct.pack(">HH", parameter, index))
    return int.from_bytes(await self._transact(request, _BOARD_GET), "big")

  async def _board_set(self, channel: int, parameter: int) -> None:
    """Set ``parameter`` of the board on ``channel``, without a value: how the boards are told to
    move the lid and to clear their faults.

    Raises:
      CFXOpusRefusedError: if the instrument answered with a non-zero link status.
      CFXOpusLinkError: if the link failed.
    """
    request = build_request(channel, _BOARD_SET, struct.pack(">HHH", parameter, 0, 0))
    await self._transact(request, _BOARD_SET)

  async def setup(self) -> None:
    """Open the port, check that a CFX Opus answers on it and read its reaction block type.

    Nothing on the instrument moves or changes. If any check fails, the port is closed again.

    Raises:
      CFXOpusError: if the device is not a CFX Opus, or its reaction block is not one this
        driver knows.
    """
    try:
      await self._open()
      request = build_request(APPLICATION, _GET_PARAMETER, struct.pack(">II", 0x3F7, 0))
      identity = int.from_bytes(await self._transact(request, _GET_PARAMETER), "big")
      if identity != _IDENTITY:
        raise CFXOpusError(f"device on {self._port} is not a CFX Opus (identity 0x{identity:X})")
      block_id = await self._board_get(CYCLER, _BLOCK_ID)
      if block_id not in _BLOCK_TYPES:
        raise CFXOpusError(f"unknown reaction block {block_id}")
      self._block = _BLOCK_TYPES[block_id]
      version = await self._command("OPUSVERSION?")
    except BaseException:
      with contextlib.suppress(Exception):
        await self.io.stop()
      raise
    logger.info("[CFX Opus %s] connected: %s block, version %s", self._port, self._block, version)

  async def request_status(self) -> CFXOpusStatus:
    """The instrument's status."""
    status = parse_status(await self._command("STATUS?"))
    if status.progress.cycles != self._cycles_asked[0]:
      # The cycle has taken the asked length, or another cycle runs.
      self._cycles_asked = (0, 0)
    return status

  async def _happens(
    self, done: Callable[[], Awaitable[bool]], timeout: Optional[float], interval: float
  ) -> bool:
    """Whether ``done`` comes true within ``timeout`` s, asked every ``interval`` s."""
    deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
    while not await done():
      if deadline is not None and asyncio.get_running_loop().time() > deadline:
        return False
      await asyncio.sleep(interval)
    return True

  async def _wait(
    self, done: Callable[[], Awaitable[bool]], timeout: Optional[float], what: str, interval: float
  ) -> None:
    """Wait until ``done`` comes true, asked every ``interval`` s.

    Raises:
      CFXOpusError: if it has not within ``timeout`` s, naming ``what`` was waited for.
    """
    if not await self._happens(done, timeout, interval):
      raise CFXOpusError(f"{what} did not happen within {timeout} s")

  async def _require_idle(self, action: str) -> CFXOpusStatus:
    """The status, once it shows that the instrument takes a lid move or a protocol.

    Raises:
      CFXOpusError: if a run is going or left aborted, or the instrument reports an error,
        naming the ``action`` that is refused.
    """
    status = await self.request_status()
    if not _fit(status):
      raise CFXOpusError(f"cannot {action}: run state {status.run_state}, errors {status.errors}")
    return status

  async def _require_active(self, action: str) -> CFXOpusStatus:
    """The status, once it shows a protocol running or paused.

    Raises:
      CFXOpusError: if no protocol runs, naming the ``action`` that is refused.
    """
    status = await self.request_status()
    if not status.is_active:
      raise CFXOpusError(f"cannot {action}: no protocol runs (run state {status.run_state})")
    return status

  async def request_lid_position(self) -> LidPosition:
    """The lid position, as the lid board reports it."""
    return _LID_BOARD.get(await self._board_get(SCANNER, _LID_POSITION), "unknown")

  async def _move_lid(self, target: LidPosition, parameter: int, timeout: float) -> None:
    """Move the lid to ``target`` with the lid board command ``parameter``, unless it is there.

    Raises:
      CFXOpusError: if a protocol runs or the instrument reports an error, so nothing is sent;
        or if the lid stops, reports an error or has not arrived within ``timeout`` s, after
        which the lid is told to stop.
    """
    if await self.request_lid_position() == target:
      return
    await self._require_idle(f"move the lid to {target}")
    await self._board_set(SCANNER, parameter)

    async def arrived() -> bool:
      """Whether the lid is at ``target``; raises CFXOpusError once it has stopped short."""
      position = await self.request_lid_position()
      if position in ("stopped", "error"):
        raise CFXOpusError(f"lid {position} while moving to {target}")
      return position == target

    try:
      await self._wait(arrived, timeout, f"lid {target}", interval=0.5)
    except CFXOpusError:
      await self._board_set(SCANNER, _STOP_LID)
      raise
    logger.info("[CFX Opus %s] lid %s", self._port, target)

  async def open_lid(self, timeout: float = 60) -> None:
    """Open the lid, unless it is open. Refused while a protocol runs."""
    await self._move_lid("open", _OPEN_LID, timeout)

  async def close_lid(self, timeout: float = 60) -> None:
    """Close the lid, unless it is closed. Refused while a protocol runs."""
    await self._move_lid("closed", _CLOSE_LID, timeout)

  async def clear_faults(self, timeout: float = 10) -> None:
    """Make the instrument take lid moves and protocols again after an error or an aborted run:
    clear the faults of the cycler and scanner boards and the cycler's abort state, unless the
    status already shows the instrument idle without errors. Refused while a protocol runs.

    Not verified on hardware. The four requests are those the instrument's own software clears
    faults with, and none has been sent to an instrument yet. The errors of the status are a list
    that software keeps itself, so the requests may leave them standing; a person then
    acknowledges them on the touchscreen, or restarts the instrument.

    Raises:
      CFXOpusError: if a protocol runs, or if ``timeout`` s after the requests the status still
        shows errors or a run state other than idle or complete.
    """
    status = await self.request_status()
    if status.is_active:
      raise CFXOpusError(f"cannot clear faults: a protocol runs (run state {status.run_state})")
    if _fit(status):
      return
    logger.warning(
      "[CFX Opus %s] clearing faults (run state %s, errors %s). clear_faults has not been verified "
      "on hardware. Please make a PR to remove this message once verified.",
      self._port,
      status.run_state,
      status.errors,
    )
    await self._board_set(CYCLER, _CLEAR_CYCLER_FAULTS)
    await self._board_set(CYCLER, _CLEAR_ABORT_STATE)
    await self._transact(build_request(SCANNER, _CLEAR_STEPPER_FAULT), _CLEAR_STEPPER_FAULT)
    await self._board_set(SCANNER, _CLEAR_SCANNER_FAULTS)

    async def fit() -> bool:
      """Whether the status shows the instrument idle without errors."""
      nonlocal status
      status = await self.request_status()
      return _fit(status)

    if not await self._happens(fit, timeout, interval=1.0):
      raise CFXOpusError(
        f"the instrument still reports run state {status.run_state} and errors {status.errors} "
        "after its faults were cleared; acknowledge the errors on its touchscreen or restart it"
      )
    logger.info("[CFX Opus %s] faults cleared", self._port)

  async def start_protocol(
    self, protocol: CFXOpusProtocol, name: str = "PYLABROBOT", start_timeout: float = 90
  ) -> None:
    """Start ``protocol``; returns once the instrument runs it.

    The instrument closes the lid itself and replaces the previous run's files.

    Raises:
      ValueError: if the protocol breaks a limit of the instrument.
      CFXOpusStartError: if the start request went out, or may have, and the instrument was not
        seen running the protocol within ``start_timeout`` s. That is how it refuses a protocol it
        cannot run; the previous run's files may be gone, and it may yet start the protocol.
      CFXOpusError: if the instrument is busy, reports errors or refuses the request. Nothing has
        changed then.
    """
    if not _PROTOCOL_NAME.fullmatch(name):
      raise ValueError("name must be 1 to 40 letters, digits, '_' or '-'")
    definition = encode_protocol(protocol, self._block)
    await self._require_idle("start a protocol")
    heated_lid = "True" if protocol.lid_temperature else "False"
    method = "CALC" if protocol.volume else "BLOCK"
    header = f'"A","{heated_lid}","False","{name}","","","True","{method}"'
    try:
      await self._command(f"REMOTERUN {header}@{definition}", repeatable=False)
    except CFXOpusLinkError:
      logger.warning("[CFX Opus %s] no reply to REMOTERUN; checking whether it started", self._port)
    self._cycles_asked = (0, 0)
    errors: Tuple[str, ...] = ()

    async def started() -> bool:
      """Whether the status shows the protocol running, noting the errors it lists. A previous
      run's "complete" outlasts REMOTERUN by a second or two, so only a running state counts."""
      nonlocal errors
      status = await self.request_status()
      errors = status.errors
      return status.is_active

    try:
      running = await self._happens(started, start_timeout, interval=1.0)
    except CFXOpusError as error:
      raise CFXOpusStartError(
        f"could not see whether the protocol started ({error}): {definition}"
      ) from error
    if not running:
      raise CFXOpusStartError(
        f"the instrument did not start the protocol within {start_timeout} s; it reports errors "
        f"{errors}: {definition}"
      )
    logger.info("[CFX Opus %s] started %s: %s", self._port, name, definition)

  async def list_run_files(self) -> Dict[str, int]:
    """The files of the current run and their sizes in bytes."""
    listing = await self._command("LISTALLCURRENTRUNFOLDERFILES")
    records = (record.rpartition("*") for record in listing.split("?") if record)
    return {name: int(size) for name, _, size in records}

  async def wait_for_protocol(
    self, poll_interval: float = 1.0, end_timeout: float = 60
  ) -> CFXOpusStatus:
    """Wait until the running protocol has ended and its files are written, which the instrument
    marks with a file named ``ended`` in the run's folder.

    Raises:
      CFXOpusError: if the instrument reports an error; the protocol is left as it is. Also if the
        instrument no longer runs a protocol and has written no ``ended`` file within
        ``end_timeout`` s, so its plate reads may be incomplete.
    """
    status = await self.request_status()
    stopped: Optional[float] = None

    async def ended() -> bool:
      """Whether the run has ended and its files are written; raises CFXOpusError on an error
      the instrument reports, or once it has stopped without an ``ended`` file for too long."""
      nonlocal status, stopped
      status = await self.request_status()
      if status.errors:
        raise CFXOpusError(f"the instrument reports errors: {status.errors}")
      if status.is_active:
        stopped = None
        return False
      if "ended" in await self.list_run_files():
        return True
      now = asyncio.get_running_loop().time()
      stopped = now if stopped is None else stopped
      if now - stopped > end_timeout:
        raise CFXOpusError(
          f"the instrument runs no protocol (run state {status.run_state}) and has written no "
          f"'ended' file for {end_timeout} s; the plate reads may be incomplete"
        )
      return False

    await self._wait(ended, None, "the end of the protocol", interval=poll_interval)
    return status

  async def _change(
    self,
    send: Callable[[], Awaitable[object]],
    reached: Callable[[], Awaitable[bool]],
    what: str,
    timeout: float,
  ) -> None:
    """Send a change that must not be repeated blindly, then wait until ``reached``. After a link
    failure it is sent again only if the status has not shown it within the status lag; a status
    that cannot be read raises, and nothing is sent again."""
    try:
      await send()
    except CFXOpusLinkError:
      if await self._happens(reached, _STATUS_LAG, interval=0.5):
        return
      await send()
    await self._wait(reached, timeout, what, interval=0.5)

  async def _download(self, name: str) -> bytes:
    """Download the file ``name`` of the current run, packet by packet.

    Raises:
      CFXOpusError: if the file ends early or a packet's checksum does not match.
      CFXOpusLinkError: if the link failed, which loses the instrument's place in the file.
    """
    folder = await self._command("CURRENTRUNFOLDERPATH")
    length = int((await self._command(f"GETFILE? {folder}\\{name}")).split("?")[2])
    data = b""
    while len(data) < length:
      packet = await self._application("GETFILEPACKET", repeatable=False)
      if not packet:
        raise CFXOpusError(f"{name} ended after {len(data)} of {length} bytes")
      if int(await self._command("GETFILEPACKETCRC", repeatable=False)) != _file_checksum(packet):
        raise CFXOpusError(f"checksum mismatch downloading {name}")
      data += packet
    return data[:length]

  async def download_run_file(self, name: str) -> bytes:
    """A file of the current run, checksum verified. A download the link drops starts over once."""
    if not _FILE_NAME.fullmatch(name):
      raise ValueError(f"not a run file name: {name!r}")
    async with self._download_lock:
      try:
        return await self._download(name)
      except CFXOpusLinkError:
        return await self._download(name)

  async def request_run_identity(self) -> Optional[str]:
    """The name the instrument gave the run its run folder is of, such as
    ``20261114_181325_123BR45678_QPCR.zpcr``; None while the folder holds no run information.

    Each start of a run replaces the run folder and gives a new name. The files in the folder,
    plate reads included, are therefore those of a run seen earlier only while the name is the
    one read then. The run information is asked for only when the folder lists it.

    Raises:
      CFXOpusError: if the run information cannot be read, or names no run.
    """
    if _RUN_INFO not in await self.list_run_files():
      return None
    return parse_run_identity(await self.download_run_file(_RUN_INFO))

  async def request_plate_reads(self) -> List[CFXOpusPlateRead]:
    """The plate reads of the current run, in order."""
    reads = {plate_read_number(name): name for name in await self.list_run_files()}
    numbers = sorted(number for number in reads if number is not None)
    return [parse_plate_read(await self.download_run_file(reads[number])) for number in numbers]

  async def run_protocol(
    self, protocol: CFXOpusProtocol, name: str = "PYLABROBOT"
  ) -> List[CFXOpusPlateRead]:
    """Run ``protocol`` to its end; its plate reads, in order."""
    await self.start_protocol(protocol, name)
    await self.wait_for_protocol()
    return await self.request_plate_reads()

  def _run_state_is(self, run_state: RunState) -> Callable[[], Awaitable[bool]]:
    """A check, for `_change`, of whether the status shows ``run_state``."""

    async def reached() -> bool:
      """Whether the status shows ``run_state``."""
      return (await self.request_status()).run_state == run_state

    return reached

  async def pause_protocol(self, timeout: float = 30) -> None:
    """Pause the running protocol, unless it is paused; returns once the status shows it."""
    if (await self._require_active("pause")).run_state != "paused":
      send = functools.partial(self._command, "PAUSE", repeatable=False)
      await self._change(send, self._run_state_is("paused"), "the pause", timeout)

  async def resume_protocol(self, timeout: float = 30) -> None:
    """Resume a paused protocol, unless it is running; returns once the status shows it."""
    if (await self._require_active("resume")).run_state == "paused":
      send = functools.partial(self._command, "RESUME", repeatable=False)
      await self._change(send, self._run_state_is("running"), "the resume", timeout)

  async def cancel_protocol(self, timeout: float = 60) -> bool:
    """Cancel the protocol, unless none runs; returns once the instrument no longer runs it.

    Returns:
      Whether a protocol ran and was cancelled. False means none ran, so nothing was sent: a
      protocol that had just ended by itself was not cancelled.
    """
    if not (await self.request_status()).is_active:
      return False

    async def send() -> None:
      """Ask the cycler board to cancel the run; raises CFXOpusError if it refuses."""
      request = build_request(CYCLER, _CANCEL_RUN)
      if not int.from_bytes(await self._transact(request, _CANCEL_RUN, repeatable=False), "big"):
        raise CFXOpusError("the instrument refused to cancel the protocol")

    async def idle() -> bool:
      """Whether the status shows that no protocol runs."""
      return not (await self.request_status()).is_active

    await self._change(send, idle, "the cancel", timeout)
    logger.info("[CFX Opus %s] protocol cancelled", self._port)
    return True

  async def skip_step(self, step: int, cycle: int, timeout: float = 30) -> None:
    """End the hold of ``step`` in pass ``cycle`` (see `RunProgress`), unless the run has moved
    on; returns once the status shows it. Inside a cycle, the rest of that pass is skipped."""
    progress = (await self._require_active("skip a step")).progress
    if (progress.step, progress.cycle) != (step, cycle):
      return
    definition = (await self.download_run_file("ProtocolRunDefinition.txt")).decode("ascii")
    command = f"SKIPSTEP {step}*{cycle}*{definition.strip()}"

    async def moved_on() -> bool:
      """Whether the status shows the run past ``step`` of pass ``cycle``."""
      progress = (await self.request_status()).progress
      return (progress.step, progress.cycle) != (step, cycle)

    send = functools.partial(self._command, command, timeout=90, repeatable=False)
    await self._change(send, moved_on, "the skip", timeout)

  async def set_cycles(self, cycles: int) -> None:
    """Make the running cycle ``cycles`` passes long in total; it can only grow.

    The instrument applies the change, and the status shows it, only when the cycle loops back.
    Until then this driver remembers what it asked for, so asking again adds nothing; a driver
    started meanwhile does not know of it.

    Raises:
      CFXOpusLinkError: if the link failed while asking, so the passes may have been added.
    """
    progress = (await self._require_active("set the cycles")).progress
    if progress.cycles == 1:
      raise CFXOpusError("no cycle is running")
    shown, asked = self._cycles_asked
    current = asked if progress.cycles == shown else progress.cycles
    if cycles < current:
      raise CFXOpusError(f"the cycle already runs {current} passes")
    if cycles == current:
      return
    try:
      await self._command(f"ADDCYCLES {cycles - current}", repeatable=False)
    except CFXOpusLinkError as error:
      raise CFXOpusLinkError(
        "the link failed asking for more passes; they may have been added, which the status "
        "shows once the cycle loops back"
      ) from error
    self._cycles_asked = (progress.cycles, cycles)

  async def _keep_lock_alive(self) -> None:
    """Ask for the status every 30 s, for as long as the task runs, so the instrument does not
    end a touchscreen lock, and cancel a running protocol, for want of a command."""
    while True:
      await asyncio.sleep(_KEEP_ALIVE_INTERVAL)
      try:
        await self.request_status()
      except Exception:
        logger.exception("[CFX Opus %s] keep-alive poll failed", self._port)

  async def lock_touchscreen(self, *, confirmed_unlocked: bool = False) -> None:
    """Lock the touchscreen for remote control, unless the instrument has confirmed the lock.

    Args:
      confirmed_unlocked: On the first call, confirm that the screen does not show
        "Under Remote Control" and no other controller is using it. The driver cannot
        read the initial lock state. Retries reuse the original confirmation.

    The instrument unlocks itself, and cancels a running protocol, after 120 s without a command,
    so a status poll runs every 30 s until `unlock_touchscreen`. If the reply is lost, the lock may or
    may not be in effect: the poll keeps running, and calling again asks for the lock again.
    """
    if self._locked:
      return
    first_attempt = self._keep_alive is None
    if first_attempt:
      if not confirmed_unlocked:
        raise ValueError("Check that the touchscreen is unlocked and pass confirmed_unlocked=True")
      self._keep_alive = asyncio.create_task(self._keep_lock_alive())
    try:
      # A refused retry cannot rule out a successful first request whose reply was lost.
      await self._command("FRONTENDLOCKED ON", repeatable=False)
    except CFXOpusRefusedError:
      if first_attempt and self._keep_alive is not None:
        self._keep_alive.cancel()
        self._keep_alive = None
      raise
    self._locked = True
    logger.info("[CFX Opus %s] touchscreen locked", self._port)

  async def unlock_touchscreen(self) -> None:
    """Unlock the touchscreen, unless this driver has not asked for a lock. A lock that was asked
    for and not confirmed is unlocked too."""
    if self._keep_alive is None:
      return
    # The keep-alive runs until the unlock succeeds: a locked instrument left without one cancels
    # its run after 120 s.
    await self._command("FRONTENDLOCKED OFF")
    self._locked = False
    self._keep_alive.cancel()
    self._keep_alive = None
    logger.info("[CFX Opus %s] touchscreen unlocked", self._port)

  async def stop(self) -> None:
    """Unlock the touchscreen if this driver locked it, and close the port.

    A running protocol is left running. The port is closed even if the unlock fails, which is
    then raised.
    """
    try:
      await self.unlock_touchscreen()
    finally:
      if self._keep_alive is not None:
        self._keep_alive.cancel()
        self._keep_alive = None
      self._locked = False
      await self.io.stop()
