"""Ensure validation cannot launch an existing transport."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pylabrobot.io.command_line import CommandLineTransport
from pylabrobot.io.errors import ValidationError
from pylabrobot.io.validation import end_validation, validate


class TestIsolation(unittest.IsolatedAsyncioTestCase):
  async def test_caught_mismatch_still_fails_session(self):
    import json

    from pylabrobot.io.http import HTTPValidator

    with tempfile.TemporaryDirectory() as d:
      log = Path(d) / "capture.json"
      log.write_text(
        json.dumps(
          {
            "commands": [
              dict(
                module="http",
                device_id="http://device.local",
                action="GET",
                path="/a",
                status=200,
                request_base64=None,
                response_base64="",
              )
            ]
          }
        )
      )
      reader = validate(str(log))
      try:
        with self.assertRaises(ValidationError):
          await HTTPValidator(reader, "test", "http://device.local").request_raw("GET", "/b")
      finally:
        with self.assertRaises(ValidationError):
          end_validation()

  async def test_existing_transport_blocked(self):
    runner = CommandLineTransport("mock", "mock")
    with patch("shutil.which", return_value="/nonexistent/mock"):
      await runner.setup()
    with tempfile.TemporaryDirectory() as d:
      log = Path(d) / "capture.json"
      log.write_text('{"commands":[]}')
      with patch(
        "asyncio.create_subprocess_exec", side_effect=AssertionError("live call")
      ) as launch:
        validate(str(log))
        try:
          with self.assertRaises(ValidationError):
            await runner.run([], timeout=1)
        finally:
          with self.assertRaises(ValidationError):
            end_validation()
        launch.assert_not_called()

  async def test_explicit_replay_can_be_built_after_validation_starts(self):
    import json

    from pylabrobot.io.socket import SocketValidator

    with tempfile.TemporaryDirectory() as d:
      log = Path(d) / "capture.json"
      log.write_text(
        json.dumps(
          {
            "commands": [
              {"module": "socket", "device_id": "memory:0", "action": "read_exact", "data": "4142"}
            ]
          }
        )
      )
      reader = validate(str(log))
      try:
        socket = SocketValidator(reader, "mock", "memory", 0)
        self.assertEqual(await socket.read_exact(2), b"AB")
      finally:
        end_validation()
