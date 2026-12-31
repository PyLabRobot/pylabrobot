import asyncio
import logging
import ssl
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from pylabrobot.io.capture import (
  Command,
  capturer,
  get_capture_or_validation_active,
  replay_error,
  require_live_io,
)
from pylabrobot.io.io import IOBase
from pylabrobot.io.validation_utils import LOG_LEVEL_IO, align_sequences

if TYPE_CHECKING:
  from pylabrobot.io.capture import CaptureReader


logger = logging.getLogger(__name__)


async def _cancel_and_wait(task: asyncio.Task[None]) -> None:
  """Cancel and join a task without replacing the error that triggered cleanup.

  A further cancellation of the caller is propagated after the task finishes.
  Waiting for completion separately from reading the exception distinguishes
  caller cancellation from the task's expected cancellation during cleanup.
  """
  task.cancel()
  caller_cancelled = False
  while not task.done():
    try:
      await asyncio.wait({task})
    except asyncio.CancelledError:
      caller_cancelled = True
      task.cancel()
  if not task.cancelled():
    task.exception()
  if caller_cancelled:
    raise asyncio.CancelledError()


@dataclass
class SocketCommand(Command):
  data: str

  def __init__(self, device_id: str, action: str, data: str, module: str = "socket"):
    super().__init__(module=module, device_id=device_id, action=action)
    self.data = data


class Socket(IOBase):
  """IO for reading/writing to a TCP socket."""

  def __init__(
    self,
    human_readable_device_name: str,
    host: str,
    port: int,
    read_timeout: float = 30,
    write_timeout: float = 30,
    ssl_context: Optional[ssl.SSLContext] = None,
    server_hostname: Optional[str] = None,
    source_ip: Optional[str] = None,
  ):
    self.human_readable_device_name = human_readable_device_name
    self._host = host
    self._port = port
    self._reader: Optional[asyncio.StreamReader] = None
    self._writer: Optional[asyncio.StreamWriter] = None
    self._read_timeout = read_timeout
    self._write_timeout = write_timeout
    self._ssl_context = ssl_context
    self._server_hostname = server_hostname
    self._source_ip = source_ip
    self._unique_id = f"{self._host}:{self._port}"
    self._read_lock = asyncio.Lock()
    self._write_lock = asyncio.Lock()
    self._ssl = ssl

    if get_capture_or_validation_active() and not isinstance(self, SocketValidator):
      raise RuntimeError("Cannot create a new Socket object while capture or validation is active")

  async def setup(self):
    require_live_io()
    await self._connect()

  async def _connect(self):
    require_live_io()
    local_addr = (self._source_ip, 0) if self._source_ip is not None else None
    self._reader, self._writer = await asyncio.open_connection(
      host=self._host,
      port=self._port,
      ssl=self._ssl_context,
      server_hostname=self._server_hostname,
      local_addr=local_addr,
    )

  async def stop(self):
    await self._disconnect()

  async def _disconnect(self):
    async with self._read_lock, self._write_lock:
      self._reader = None
      if self._writer is None:
        return

      logger.info("Closing connection to socket %s:%s", self._host, self._port)

      try:
        self._writer.close()
        await self._writer.wait_closed()
      except OSError as e:
        logger.warning("Error while closing socket connection: %s", e)
      finally:
        self._writer = None

  async def reconnect(self):
    require_live_io()
    await self._disconnect()
    await self._connect()

  def serialize(self):
    return {
      "human_readable_device_name": self.human_readable_device_name,
      "host": self._host,
      "port": self._port,
      "type": "Socket",
      "read_timeout": self._read_timeout,
      "write_timeout": self._write_timeout,
      "source_ip": self._source_ip,
    }

  async def write(self, data: bytes, timeout: Optional[float] = None) -> None:
    """Wrapper around StreamWriter.write with lock and io logging.
    Does not retry on timeouts.
    """
    require_live_io()
    if self._writer is None:
      raise RuntimeError(
        f"Socket for '{self.human_readable_device_name}' not set up; call setup() first"
      )
    timeout = self._write_timeout if timeout is None else timeout
    async with self._write_lock:
      self._writer.write(data)
      logger.log(LOG_LEVEL_IO, "[%s:%d] write %s", self._host, self._port, data)
      capturer.record(
        SocketCommand(
          device_id=self._unique_id,
          action="write",
          data=data.hex(),
        )
      )
      drain_task = asyncio.create_task(self._writer.drain())
      try:
        if timeout <= 0:
          raise asyncio.TimeoutError()
        # Keep caller cancellation distinct from completion of the drain task.
        # wait_for() can swallow cancellation when its inner task has finished.
        done, _ = await asyncio.wait({drain_task}, timeout=timeout)
        if not done:
          raise asyncio.TimeoutError()
        drain_task.result()
      except asyncio.TimeoutError as exc:
        logger.error("write timeout: %r", exc)
        raise TimeoutError(f"Timeout while writing to socket after {timeout} seconds") from exc
      except (ConnectionResetError, OSError) as e:
        logger.error("write error: %r", e)
        raise
      finally:
        await _cancel_and_wait(drain_task)

  async def read(self, num_bytes: int = 128, timeout: Optional[float] = None) -> bytes:
    """Wrapper around StreamReader.read with lock and io logging.

    Args:
      num_bytes: The maximum number of bytes to read from the socket.
        If fewer bytes are available, the method may return less than `num_bytes`.
        If the end of the stream is reached before `num_bytes` bytes are read, only the available bytes are returned.
      timeout: Maximum time to wait for data before raising a timeout.

    Returns:
      The data read from the socket, which may be fewer than `num_bytes` bytes.
    """
    require_live_io()
    if self._reader is None:
      raise RuntimeError(
        f"Socket for '{self.human_readable_device_name}' not set up; call setup() first"
      )
    timeout = self._read_timeout if timeout is None else timeout
    async with self._read_lock:
      try:
        data = await asyncio.wait_for(self._reader.read(num_bytes), timeout=timeout)
      except asyncio.TimeoutError as exc:
        logger.error("read timeout: %r", exc)
        raise TimeoutError(f"Timeout while reading from socket after {timeout} seconds") from exc
      logger.log(LOG_LEVEL_IO, "[%s:%d] read %s", self._host, self._port, data)
      capturer.record(
        SocketCommand(
          device_id=self._unique_id,
          action="read",
          data=data.hex(),
        )
      )
      return data

  async def readline(self, timeout: Optional[float] = None) -> bytes:
    """Wrapper around StreamReader.readline with lock and io logging."""
    require_live_io()
    if self._reader is None:
      raise RuntimeError(
        f"Socket for '{self.human_readable_device_name}' not set up; call setup() first"
      )
    timeout = self._read_timeout if timeout is None else timeout
    async with self._read_lock:
      try:
        data = await asyncio.wait_for(self._reader.readline(), timeout=timeout)
      except asyncio.TimeoutError as exc:
        logger.error("readline timeout: %r", exc)
        raise TimeoutError(f"Timeout while reading from socket after {timeout} seconds") from exc
      logger.log(LOG_LEVEL_IO, "[%s:%d] readline %s", self._host, self._port, data)
      capturer.record(
        SocketCommand(
          device_id=self._unique_id,
          action="readline",
          data=data.hex(),
        )
      )
      return data

  async def readuntil(self, separator: bytes = b"\n", timeout: Optional[float] = None) -> bytes:
    """Wrapper around StreamReader.readuntil with lock and io logging.
    Do not retry on timeouts."""
    require_live_io()
    if self._reader is None:
      raise RuntimeError(
        f"Socket for '{self.human_readable_device_name}' not set up; call setup() first"
      )
    timeout = self._read_timeout if timeout is None else timeout
    async with self._read_lock:
      try:
        data = await asyncio.wait_for(self._reader.readuntil(separator), timeout=timeout)
      except asyncio.TimeoutError as exc:
        logger.error("readuntil timeout: %r", exc)
        raise TimeoutError(f"Timeout while reading from socket after {timeout} seconds") from exc
      logger.log(LOG_LEVEL_IO, "[%s:%d] readuntil %s", self._host, self._port, data)
      capturer.record(
        SocketCommand(
          device_id=self._unique_id,
          action="readuntil:" + separator.hex(),
          data=data.hex(),
        )
      )
      return data

  async def read_exact(self, num_bytes: int, timeout: Optional[float] = None) -> bytes:
    """Read exactly num_bytes, blocking until all bytes are received.

    Args:
      num_bytes: The exact number of bytes to read.
      timeout: Maximum time to wait for data before raising a timeout.
        Note: The timeout is applied per-chunk read operation, not cumulatively
        for the entire read. For small reads (typical use case), this is acceptable.
        For large reads, consider that the total time may exceed the timeout value.

    Returns:
      Exactly num_bytes of data.

    Raises:
      ConnectionError: If the connection is closed before num_bytes are read.
      TimeoutError: If timeout is reached before num_bytes are read.
    """
    require_live_io()
    if self._reader is None:
      raise RuntimeError(
        f"Socket for '{self.human_readable_device_name}' not set up; call setup() first"
      )
    timeout = self._read_timeout if timeout is None else timeout
    data = bytearray()
    async with self._read_lock:
      while len(data) < num_bytes:
        remaining = num_bytes - len(data)
        try:
          chunk = await asyncio.wait_for(self._reader.read(remaining), timeout=timeout)
        except asyncio.TimeoutError as exc:
          logger.error("read_exact timeout: %r", exc)
          raise TimeoutError(f"Timeout while reading from socket after {timeout} seconds") from exc
        if len(chunk) == 0:
          raise ConnectionError("Connection closed before num_bytes are read")
        data.extend(chunk)

      result = bytes(data)
      logger.log(LOG_LEVEL_IO, "[%s:%d] read_exact %s", self._host, self._port, result.hex())
      capturer.record(
        SocketCommand(
          device_id=self._unique_id,
          action="read_exact",
          data=result.hex(),
        )
      )
      return result

  async def read_until_eof(self, chunk_size: int = 1024, timeout: Optional[float] = None) -> bytes:
    """Read until EOF is reached.
    Do not retry on timeouts.
    """
    require_live_io()
    buf = bytearray()
    timeout = self._read_timeout if timeout is None else timeout

    async with self._read_lock:
      while True:
        if self._reader is None:
          raise RuntimeError(
            f"Socket for '{self.human_readable_device_name}' not set up; call setup() first"
          )
        try:
          chunk = await asyncio.wait_for(self._reader.read(chunk_size), timeout=timeout)
        except asyncio.TimeoutError as exc:
          # if some previous read attempts already return some data, we should consider this a success
          if len(buf) > 0:
            break
          logger.error("read_until_eof timeout: %r", exc)
          raise TimeoutError(f"Timeout while reading from socket after {timeout} seconds") from exc
        if len(chunk) == 0:
          break

        logger.debug("read_until_eof: got %d bytes", len(chunk))
        buf.extend(chunk)

      line = bytes(buf)
      logger.log(LOG_LEVEL_IO, "[%s:%d] read_until_eof %s", self._host, self._port, line)
      capturer.record(
        SocketCommand(
          device_id=self._unique_id,
          action="read_until_eof",
          data=line.hex(),
        )
      )
      return line


class SocketValidator(Socket):
  """Socket validator for testing/validation purposes."""

  def __init__(
    self,
    cr: "CaptureReader",
    human_readable_device_name: str,
    host: str,
    port: int,
    read_timeout: float = 30,
    write_timeout: float = 30,
  ):
    super().__init__(
      human_readable_device_name=human_readable_device_name,
      host=host,
      port=port,
      read_timeout=read_timeout,
      write_timeout=write_timeout,
    )
    self.cr = cr

  async def setup(self):
    """Mock setup for validation."""

  async def stop(self):
    """Mock stop for validation."""
    return

  async def _connect(self):
    """Mock connect for validation."""

  async def reconnect(self):
    """No connection to reopen."""

  async def _disconnect(self):
    """Mock disconnect for validation."""

  async def write(self, data: bytes, *args, **kwargs):
    """Validate write command against captured data."""
    next_command = SocketCommand(**self.cr.next_command())
    if not (
      next_command.module == "socket"
      and next_command.device_id == self._unique_id
      and next_command.action == "write"
    ):
      raise replay_error(
        self.cr,
        f"Expected socket write command to {self._unique_id}, "
        f"got {next_command.module} {next_command.action} to {next_command.device_id}",
      )
    expected = bytes.fromhex(next_command.data)
    if not expected == data:
      align_sequences(expected=expected.decode("latin-1"), actual=data.decode("latin-1"))
      raise replay_error(self.cr, "Data mismatch: difference was written to stdout.")

  async def read(self, *args, **kwargs) -> bytes:
    """Return captured read data for validation."""
    next_command = SocketCommand(**self.cr.next_command())
    if not (
      next_command.module == "socket"
      and next_command.device_id == self._unique_id
      and next_command.action == "read"
    ):
      raise replay_error(
        self.cr,
        f"Expected socket read command from {self._unique_id}, "
        f"got {next_command.module} {next_command.action} from {next_command.device_id}",
      )
    return bytes.fromhex(next_command.data)

  async def readline(self, *args, **kwargs) -> bytes:
    """Return captured readline data for validation."""
    next_command = SocketCommand(**self.cr.next_command())
    if not (
      next_command.module == "socket"
      and next_command.device_id == self._unique_id
      and next_command.action == "readline"
    ):
      raise replay_error(
        self.cr,
        f"Expected socket readline command from {self._unique_id}, "
        f"got {next_command.module} {next_command.action} from {next_command.device_id}",
      )
    return bytes.fromhex(next_command.data)

  async def readuntil(self, separator: bytes = b"\n", *args, **kwargs) -> bytes:
    """Return captured readuntil data for validation."""
    next_command = SocketCommand(**self.cr.next_command())
    if not (
      next_command.module == "socket"
      and next_command.device_id == self._unique_id
      and next_command.action == "readuntil:" + separator.hex()
    ):
      expected_sep: Optional[bytes]
      if "readuntil:" in next_command.action:
        expected_sep = bytes.fromhex(next_command.action.split("readuntil:")[1])
      else:
        expected_sep = None
      raise replay_error(
        self.cr,
        f"Expected socket readuntil command from {self._unique_id}, "
        f"got {next_command.module} {next_command.action} from {next_command.device_id}"
        f" (expected separator {expected_sep!r}, got {separator!r})",
      )
    return bytes.fromhex(next_command.data)

  async def read_exact(self, num_bytes: int, timeout: Optional[float] = None) -> bytes:
    """Return captured read_exact data for validation."""
    next_command = SocketCommand(**self.cr.next_command())
    if not (
      next_command.module == "socket"
      and next_command.device_id == self._unique_id
      and next_command.action == "read_exact"
    ):
      raise replay_error(
        self.cr,
        f"Expected socket read_exact command from {self._unique_id}, "
        f"got {next_command.module} {next_command.action} from {next_command.device_id}",
      )
    data = bytes.fromhex(next_command.data)
    if len(data) != num_bytes:
      raise replay_error(self.cr, f"Expected {num_bytes} bytes, capture contains {len(data)}")
    return data

  async def read_until_eof(self, *args, **kwargs) -> bytes:
    """Return captured read_until_eof data for validation."""
    next_command = SocketCommand(**self.cr.next_command())
    if not (
      next_command.module == "socket"
      and next_command.device_id == self._unique_id
      and next_command.action == "read_until_eof"
    ):
      raise replay_error(
        self.cr,
        f"Expected socket read_until_eof command from {self._unique_id}, "
        f"got {next_command.module} {next_command.action} from {next_command.device_id}",
      )
    return bytes.fromhex(next_command.data)
