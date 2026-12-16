import asyncio
import base64
import unittest
from typing import Dict, List, Union
from unittest.mock import AsyncMock

from pylabrobot.ziath import ZiathDataPaq, ZiathDataPaqError, parse_text_scan

# Responses taken from the DataPaq Remote Control User Guide v3.18 examples.
SCAN_TEXT = (
  "ScanID,Date,RackBarcode,Row,Col,tubeBarcode\r\n"
  "1,13-Nov-2008 22:06:18,CODE1,A,1,1013587786\r\n"
  "1,13-Nov-2008 22:06:18,CODE1,A,2, 1013586701\r\n"
  "1,13-Nov-2008 22:06:18,CODE1,A,3,EMPTY\r\n"
  "1,13-Nov-2008 22:06:18,CODE1,A,4,TRIAL\r\n"
  "1,13-Nov-2008 22:06:18,CODE1,A,5,DECODE FAILURE\r\n"
  "1,13-Nov-2008 22:06:18,CODE3,H,12,1013588208\r\n"
)
PNG = b"\x89PNG\r\n\x1a\nfake"
B64 = base64.b64encode(PNG).decode()

Reply = Union[str, List[str]]
RESPONSES: Dict[str, Reply] = {
  "VERSION": "3.18\r\nOK\r\n",
  "STATUS": "IDLE\r\nOK\r\n",
  "GET_UIDS": "1|Single Plate Standard Focus |96 Well Plate\r\n"
  "5|Single Deep Standard Focus|96 Well Plate\r\nOK\r\n",
  "GET_CONNECTED_SCANNERS": "|CAMERA|DEEP_FOCUS|\r\nOK\r\n",
  "GET_DETAILED_RACK_GROUP_INFO": "UID=1|NAME=96 vial SBS rack|NUMBER_OF_PLATES=1|CALIBRATED =true"
  "|NUMBER_OF_COLUMNS-1=12|NUMBER_OF_ROWS-1=8\r\nOK\r\n",
  "IS_SCANNER_CONNECTED_FOR_UID 96deep": "TRUE\r\nOK\r\n",
  "SCAN 1 text": ["OK\r\n", SCAN_TEXT + "OK\r\n"],
  "SCAN 1 text CODE1,CODE3": ["OK\r\n", SCAN_TEXT + "OK\r\n"],
  "SCAN 9 text": ["OK\r\n", "ERR8\r\nFailed to scan: Cannot communicate to scanner\r\n"],
  "SCAN_IMAGE 1": ["OK\r\n", B64[:8] + "\r\n" + B64[8:] + "\r\n\r\nOK\r\n"],
  "LAST_IMAGE 0 0.5 jpeg": B64 + "\r\n\r\nOK\r\n",
  "LAST_IMAGE 0 1 png": "ERR12\r\nNo image available to return\r\n",
  "SCAN_LINEAR_BARCODE": "B1268FR\r\nOK\r\n",
  "GET_LAST_DETAILED_EXCEPTION": "NONE\r\nOK\r\n",
  "CLOSE": "OK\r\n",
}


class FakeDataPaqServer:
  def __init__(self) -> None:
    self.received: List[str] = []
    self.server: asyncio.AbstractServer
    self.port = 0

  async def start(self) -> None:
    self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
    self.port = self.server.sockets[0].getsockname()[1]

  async def close(self) -> None:
    self.server.close()
    await self.server.wait_closed()

  async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while True:
      line = await reader.readline()
      if not line:
        break
      assert line.endswith(b"\r\n"), line
      command = line[:-2].decode()
      self.received.append(command)
      reply = RESPONSES.get(command, "ERR6\r\nUnknown Command\r\n")
      for chunk in [reply] if isinstance(reply, str) else reply:
        writer.write(chunk.encode())
        await writer.drain()
        await asyncio.sleep(0.01)  # the scan happens between the two replies
      if command == "CLOSE":
        break
    writer.close()


class ZiathDataPaqTests(unittest.IsolatedAsyncioTestCase):
  async def asyncSetUp(self) -> None:
    self.fake = FakeDataPaqServer()
    await self.fake.start()
    self.scanner = ZiathDataPaq(host="127.0.0.1", port=self.fake.port, read_timeout=2)
    await self.scanner.setup()

  async def asyncTearDown(self) -> None:
    await self.scanner.stop()
    await self.fake.close()

  async def test_setup_and_stop_send_version_and_close(self):
    self.assertEqual(self.fake.received, ["VERSION"])
    await self.scanner.setup()
    await self.scanner.stop()
    await self.scanner.stop()
    self.assertEqual(self.fake.received, ["VERSION", "CLOSE"])

  async def test_setup_disconnects_when_version_query_fails(self):
    await self.scanner.stop()
    for failure in (TimeoutError(), asyncio.CancelledError()):
      with self.subTest(failure=type(failure).__name__):
        with unittest.mock.patch.object(
          self.scanner, "get_version", new=AsyncMock(side_effect=failure)
        ):
          with self.assertRaises(type(failure)):
            await self.scanner.setup()
        with self.assertRaisesRegex(RuntimeError, "not set up"):
          await self.scanner.get_version()
    await self.scanner.setup()
    self.assertEqual(await self.scanner.get_version(), "3.18")

  async def test_system_queries(self):
    self.assertEqual(await self.scanner.get_status(), "IDLE")
    self.assertEqual(await self.scanner.get_connected_scanners(), ["CAMERA", "DEEP_FOCUS"])
    groups = await self.scanner.get_uids()
    self.assertEqual([g.uid for g in groups], ["1", "5"])
    self.assertEqual(groups[0].scanner_name, "Single Plate Standard Focus")
    self.assertEqual(groups[0].name, "96 Well Plate")
    info = await self.scanner.get_rack_group_info()
    self.assertEqual(info["NUMBER_OF_COLUMNS-1"], "12")
    self.assertTrue(await self.scanner.is_scanner_connected_for_uid("96deep"))
    self.assertIsNone(await self.scanner.get_last_detailed_exception())

  async def test_scan_two_phase_and_parse(self):
    racks = await self.scanner.scan("1", rack_barcodes=["CODE1", "CODE3"])
    self.assertEqual(self.fake.received[-1], "SCAN 1 text CODE1,CODE3")
    self.assertEqual([r.rack_barcode for r in racks], ["CODE1", "CODE3"])
    by_pos = {e.position: e for e in racks[0].entries}
    self.assertEqual(racks[0].barcodes()["A1"], "1013587786")
    self.assertEqual(racks[0].barcodes()["A2"], "1013586701")  # leading space stripped
    self.assertEqual(by_pos["A3"].status, "EMPTY")
    self.assertEqual(by_pos["A4"].status, "TRIAL")
    self.assertEqual(by_pos["A5"].status, "NOREAD")
    self.assertIsNone(racks[0].barcodes()["A3"])
    self.assertEqual(racks[1].barcodes(), {"H12": "1013588208"})
    # connection still in sync after a two-phase command
    self.assertEqual(await self.scanner.get_status(), "IDLE")

  async def test_scan_error(self):
    with self.assertRaises(ZiathDataPaqError) as ctx:
      await self.scanner.scan("9")
    self.assertEqual(ctx.exception.code, "ERR8")
    self.assertIn("Cannot communicate", ctx.exception.description)
    self.assertEqual(await self.scanner.get_status(), "IDLE")

  async def test_images(self):
    self.assertEqual(await self.scanner.scan_image("1"), PNG)
    self.assertEqual(await self.scanner.get_last_image(0, 0.5, "jpeg"), PNG)
    with self.assertRaises(ZiathDataPaqError) as ctx:
      await self.scanner.get_last_image()
    self.assertEqual(ctx.exception.code, "ERR12")

  async def test_rack_barcode_and_unknown_command(self):
    self.assertEqual(await self.scanner.scan_rack_barcode(), "B1268FR")
    with self.assertRaises(ZiathDataPaqError) as ctx:
      await self.scanner.get_rack_barcode_reader()
    self.assertEqual(ctx.exception.code, "ERR6")

  async def test_scan_rejects_command_line_breaks(self):
    with self.assertRaisesRegex(ValueError, "single line"):
      await self.scanner.scan("1", rack_barcodes=["CODE1\r\nCODE2"])
    self.assertEqual(self.fake.received, ["VERSION"])

  def test_scan_rejects_bad_rack_barcode(self):
    with self.assertRaises(ValueError):
      asyncio.run(ZiathDataPaq().scan("1", rack_barcodes=["A,B"]))


class ParseTextScanTests(unittest.TestCase):
  def test_numeric_rows_and_reordered_columns(self):
    text = "Date,ContainerId,Row,Column,TubeBarcode\n2022-09-13 13:33:22,BARCODE1,2,3,TUBE-1\n"
    (rack,) = parse_text_scan(text)
    self.assertEqual(rack.rack_barcode, "BARCODE1")
    self.assertEqual(rack.entries[0].position, "B3")

  def test_unknown_header(self):
    with self.assertRaises(ValueError):
      parse_text_scan("foo,bar\n1,2\n")


if __name__ == "__main__":
  unittest.main()
