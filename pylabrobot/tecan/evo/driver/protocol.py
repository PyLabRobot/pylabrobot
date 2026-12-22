"""Framing of the EVO's text protocol.

A command is `<STX><module><command><parameters><NUL>`, its parameters separated by commas and an
empty one left out. A reply is `<STX><module><status><values><NUL>`; the status byte is the error
code with its high bit inverted, so 0x80 is success.
"""

import re
from typing import List, Optional, Sequence, Tuple, Union

from pylabrobot.tecan.evo.driver.errors import error_from_code

Value = Union[int, str]

_INTEGER = re.compile(r"-?\d+")


def assemble_command(module: str, command: str, params: Sequence[Optional[int]] = ()) -> bytes:
  """The bytes of a command.

  Args:
    module: two-character address of the module.
    command: three-character firmware command.
    params: its parameters. None leaves one empty, which the firmware reads as "unchanged".
  """
  values = ",".join("" if p is None else str(p) for p in params)
  return f"\x02{module}{command}{values}\x00".encode("ascii")


def parse_reply(reply: bytes) -> Tuple[str, List[Value]]:
  """The module that answered, and the values in its reply.

  Raises:
    ValueError: If the reply is not framed as one.
    EVOError: If the module reports an error.
  """
  if len(reply) < 5 or reply[0] != 0x02:
    raise ValueError(f"not an EVO reply: {reply!r}")
  module = reply[1:3].decode("ascii")
  code = reply[3] ^ 0x80
  if code != 0:
    raise error_from_code(module, code)
  texts = [text for text in reply[4:-1].decode("ascii").split(",") if text]
  return module, [int(text) if _INTEGER.fullmatch(text) else text for text in texts]
