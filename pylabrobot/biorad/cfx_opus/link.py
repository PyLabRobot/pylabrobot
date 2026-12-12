"""Packet framing of the CFX Opus USB link.

The instrument's FTDI FT232H runs as a plain UART at 12,000,000 baud, 8N1, with RTS/CTS flow
control. Every exchange is one request from the host and one reply from the instrument.

Request::

  [0x80 | L >> 8] [L & 0xFF] [channel] [0x00] [function] [arguments...] [CRC hi] [CRC lo]

Reply::

  [0x80 | L >> 8] [L & 0xFF] [status] [function or 0xFF] [data...] [CRC hi] [CRC lo]

``L`` counts the bytes after the two length bytes, up to the CRC. A request the instrument cannot
process is answered with the short form ``02 <status> FF <CRC hi> <CRC lo>``. Integers are
big-endian. The CRC is CRC-16/ARC over the length bytes and the body, sent high byte first.

Channels: 0 is the instrument's application, 1 the optical scanner and lid board, 2 the thermal
cycler board.
"""

import struct
from dataclasses import dataclass
from typing import Dict

APPLICATION = 0
SCANNER = 1
CYCLER = 2

# Channel 0 function that carries an ASCII application command, and the reply size the
# instrument is told to allow for.
APPLICATION_COMMAND = 0x02
APPLICATION_REPLY_LIMIT = 32000

LINK_STATUS: Dict[int, str] = {
  0x01: "bad parameters in link call",
  0x02: "bad command packet",
  0x03: "badly formatted link packet",
  0x05: "bad channel index",
  0x06: "too many bytes returned by board",
  0x13: "bad command CRC at instrument",
  0x15: "bad reply CRC from instrument",
  0x19: "bad command format at instrument",
  0x1D: "bad function code at master",
  0x1E: "bad function code at board",
  0x25: "board did not answer",
  0x26: "instrument did not answer",
  0x28: "short command at instrument",
  0x2B: "parameter out of range",
  0x2C: "call not allowed in the current state",
  0x2D: "board reported a fault condition",
}


class CFXOpusError(Exception):
  """An error reported by, or about, a CFX Opus."""


class CFXOpusLinkError(CFXOpusError):
  """A link-level failure: no reply, a corrupt reply, or the reply to another request. Whether the
  instrument ran the request is not known."""


class CFXOpusRefusedError(CFXOpusError):
  """The instrument answered a request with a non-zero link status, such as 0x2C, call not allowed
  in the current state. The reply is complete and its CRC checks out, so this is the instrument's
  answer and not a link failure: sending the request again would get the same answer.

  Attributes:
    status: the link status of the reply.
  """

  def __init__(self, status: int):
    """
    Args:
      status: the link status of the reply.
    """
    meaning = LINK_STATUS.get(status, "unknown link status")
    super().__init__(f"the instrument answered link status 0x{status:02X}: {meaning}")
    self.status = status


def crc16(data: bytes) -> int:
  """CRC-16/ARC: reflected polynomial 0xA001, initial value 0, no final XOR."""
  crc = 0
  for byte in data:
    crc ^= byte
    for _ in range(8):
      crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
  return crc


def build_request(channel: int, function: int, arguments: bytes = b"") -> bytes:
  """Frame a request for ``function`` on ``channel`` with its encoded arguments."""
  length = 3 + len(arguments)
  if length > 0x7FFF:
    raise ValueError(f"request of {length} bytes is too long")
  body = bytes([0x80 | length >> 8, length & 0xFF, channel, 0, function]) + arguments
  return body + crc16(body).to_bytes(2, "big")


def build_application_request(command: str) -> bytes:
  """Frame an ASCII application command (channel 0, function 0x02)."""
  text = command.encode("ascii")
  header = struct.pack(">III", 0, len(text), APPLICATION_REPLY_LIMIT)
  return build_request(APPLICATION, APPLICATION_COMMAND, header + text)


def reply_length(header: bytes) -> int:
  """Number of bytes that follow the first two bytes of a reply, CRC included."""
  if header[0] & 0x80:
    return ((header[0] & 0x7F) << 8 | header[1]) + 2
  return header[0] + 1


@dataclass(frozen=True)
class Reply:
  """A reply whose CRC checked out.

  Attributes:
    status: link status; 0 means the function ran.
    check: echo of the request's function code, or 0xFF.
    data: return value and output arrays.
  """

  status: int
  check: int
  data: bytes


def parse_reply(raw: bytes) -> Reply:
  """Split a complete reply into its fields.

  Raises:
    CFXOpusLinkError: if the reply is truncated or its CRC is wrong.
  """
  if len(raw) < 5 or len(raw) != 2 + reply_length(raw[:2]):
    raise CFXOpusLinkError(f"truncated reply: {raw.hex(' ')}")
  if crc16(raw[:-2]) != int.from_bytes(raw[-2:], "big"):
    raise CFXOpusLinkError(f"reply CRC mismatch: {raw.hex(' ')}")
  if raw[0] & 0x80:
    return Reply(status=raw[2], check=raw[3], data=raw[4:-2])
  return Reply(status=raw[1], check=raw[2], data=raw[3:-2])


def check_reply(reply: Reply, function: int) -> bytes:
  """The reply's data, after checking its status and function echo.

  Raises:
    CFXOpusRefusedError: for a non-zero link status.
    CFXOpusLinkError: for a wrong function echo, which is the reply to an earlier request.
  """
  if reply.status != 0:
    raise CFXOpusRefusedError(reply.status)
  if reply.check not in (function, 0xFF):
    raise CFXOpusLinkError(
      f"reply echoes function 0x{reply.check:02X}, request was 0x{function:02X}"
    )
  return reply.data
