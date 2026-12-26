import unittest

from pylabrobot.biorad.cfx_opus.link import (
  CYCLER,
  SCANNER,
  CFXOpusLinkError,
  CFXOpusRefusedError,
  build_application_request,
  build_request,
  check_reply,
  crc16,
  parse_reply,
  reply_length,
)

H = bytes.fromhex


class TestFraming(unittest.TestCase):
  """Requests and replies exchanged with a CFX Opus 96."""

  def test_crc_check_value(self) -> None:
    self.assertEqual(crc16(b"123456789"), 0xBB3D)

  def test_identity_request(self) -> None:
    request = build_request(0, 0x03, H("000003F7 00000000"))
    self.assertEqual(request, H("800B0000030000 03F7000000000CFB"))

  def test_lid_open_request(self) -> None:
    request = build_request(SCANNER, 0x05, H("0071 0000 0000"))
    self.assertEqual(request, H("8009010005007100000000765D"))

  def test_cancel_request(self) -> None:
    self.assertEqual(build_request(CYCLER, 0x46), H("8003020046A821"))

  def test_fault_clearing_requests(self) -> None:
    """Computed from the framing; none has been exchanged with an instrument yet."""
    self.assertEqual(
      build_request(CYCLER, 0x05, H("0069 0000 0000")), H("80090200050069000000008469")
    )
    self.assertEqual(
      build_request(CYCLER, 0x05, H("0054 0000 0000")), H("80090200050054000000004104")
    )
    self.assertEqual(build_request(SCANNER, 0x21), H("80030100214290"))
    self.assertEqual(
      build_request(SCANNER, 0x05, H("001F 0000 0000")), H("8009010005001F00000000BFB4")
    )

  def test_application_request(self) -> None:
    self.assertEqual(
      build_application_request("STATUS?"),
      H("80160000020000000000000007 00007D00 5354415455533F 0D9E"),
    )

  def test_identity_reply(self) -> None:
    raw = H("80060003000005965EA9")
    self.assertEqual(reply_length(raw[:2]), 8)
    self.assertEqual(check_reply(parse_reply(raw), 0x03), H("00000596"))

  def test_application_reply(self) -> None:
    raw = H("8014000200000000000000 0A 304031392E34333B3230 8D01")
    data = check_reply(parse_reply(raw), 0x02)
    self.assertEqual(data[8:], b"0@19.43;20")

  def test_error_reply(self) -> None:
    raw = H("0213FF") + crc16(H("0213FF")).to_bytes(2, "big")
    self.assertEqual(reply_length(raw[:2]), 3)
    reply = parse_reply(raw)
    self.assertEqual(reply.status, 0x13)
    with self.assertRaisesRegex(CFXOpusRefusedError, "0x13: bad command CRC") as raised:
      check_reply(reply, 0x02)
    self.assertEqual(raised.exception.status, 0x13)
    # The instrument's answer, not a failure of the link.
    self.assertNotIsInstance(raised.exception, CFXOpusLinkError)

  def test_corrupt_reply(self) -> None:
    with self.assertRaisesRegex(CFXOpusLinkError, "CRC mismatch"):
      parse_reply(H("80060003000005965EAA"))

  def test_truncated_reply(self) -> None:
    with self.assertRaisesRegex(CFXOpusLinkError, "truncated"):
      parse_reply(H("8006000300000596"))

  def test_wrong_echo(self) -> None:
    with self.assertRaisesRegex(CFXOpusLinkError, "echoes function"):
      check_reply(parse_reply(H("80060003000005965EA9")), 0x04)
