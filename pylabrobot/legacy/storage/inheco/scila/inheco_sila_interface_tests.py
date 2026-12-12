"""Loopback tests for the SiLA HTTP callback bridge."""

import asyncio
import threading
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

from . import inheco_sila_interface
from .inheco_sila_interface import InhecoSiLAInterface


class TestCallbackReceipt(unittest.IsolatedAsyncioTestCase):
  async def test_receipt_precedes_delivery_to_the_event_loop(self) -> None:
    """Record the incoming body on the worker before handing it to asyncio."""
    loop_thread = threading.get_ident()
    order = []
    interface = InhecoSiLAInterface("127.0.0.1", client_ip="127.0.0.1")

    def sample() -> int:
      order.append(("sample", threading.get_ident()))
      return 1_700_000_000_123_456_789

    async def on_http(request: InhecoSiLAInterface._HTTPRequest) -> bytes:
      order.append(("delivery", threading.get_ident()))
      self.assertEqual(request.body, b"callback")
      self.assertEqual(request.received_at_us, 1_700_000_000_123_456)
      return b"ack"

    def post() -> bytes:
      client = HTTPConnection("127.0.0.1", interface.bound_port, timeout=5)
      try:
        client.request("POST", "/callback", body=b"callback")
        return client.getresponse().read()
      finally:
        client.close()

    with (
      patch.object(inheco_sila_interface, "time") as clock,
      patch.object(interface, "_on_http", side_effect=on_http),
    ):
      clock.time_ns.side_effect = sample
      await interface.start()
      try:
        self.assertEqual(await asyncio.to_thread(post), b"ack")
      finally:
        await interface.close()
    self.assertEqual([step for step, _ in order], ["sample", "delivery"])
    self.assertNotEqual(order[0][1], loop_thread)
    self.assertEqual(order[1][1], loop_thread)
