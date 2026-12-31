import asyncio
import base64
import io
import json
import threading
import unittest
import urllib.error
from email.message import Message
from unittest.mock import Mock, patch

from pylabrobot.io.errors import ValidationError
from pylabrobot.io.http import HTTP, HTTPError, HTTPValidator


class _Response:
  def __init__(self, body: bytes):
    self.body = body
    self.status = 200

  def __enter__(self):
    return self

  def __exit__(self, exc_type, exc_value, traceback):
    return False

  def read(self) -> bytes:
    return self.body


class HTTPTests(unittest.IsolatedAsyncioTestCase):
  async def test_request_sends_and_decodes_json_off_event_loop(self) -> None:
    transport = HTTP(
      human_readable_device_name="test device",
      base_url="http://device.local:1234",
      headers={"X-API-Version": "3"},
    )
    await transport.setup()
    with patch(
      "urllib.request.urlopen", return_value=_Response(b'{"data":{"id":"run"}}')
    ) as urlopen:
      response = await transport.request("post", "/runs", {"value": 1})
    await transport.stop()

    self.assertEqual(response, {"data": {"id": "run"}})
    request = urlopen.call_args.args[0]
    self.assertEqual(request.full_url, "http://device.local:1234/runs")
    self.assertEqual(request.method, "POST")
    self.assertEqual(json.loads(request.data), {"value": 1})
    self.assertEqual(request.headers["X-api-version"], "3")
    self.assertEqual(request.headers["Content-type"], "application/json")

  async def test_http_error_includes_response_body(self) -> None:
    transport = HTTP(
      human_readable_device_name="test device",
      base_url="http://device.local:1234",
    )
    await transport.setup()
    error = urllib.error.HTTPError(
      url="http://device.local:1234/runs",
      code=400,
      msg="Bad Request",
      hdrs=Message(),
      fp=io.BytesIO(b'{"message":"bad run"}'),
    )
    with patch("urllib.request.urlopen", side_effect=error):
      with self.assertRaisesRegex(HTTPError, "bad run"):
        await transport.request("POST", "/runs")
    await transport.stop()


if __name__ == "__main__":
  unittest.main()


class _RawResponse(_Response):
  def __init__(self, body: bytes, code: int = 200, headers=None):
    super().__init__(body)
    self.code = code
    self.headers = headers or {}


class HTTPRawTests(unittest.IsolatedAsyncioTestCase):
  async def asyncSetUp(self):
    self.transport = HTTP(
      "raw test", "http://device.local:80", headers={"Authorization": "Basic secret"}
    )
    await self.transport.setup()

  async def asyncTearDown(self):
    await self.transport.stop()

  async def test_raw_post_preserves_form_status_and_headers(self):
    with patch("urllib.request.build_opener") as build:
      build.return_value.open.return_value = _RawResponse(b"redirect", 302, {"Location": "/next"})
      response = await self.transport.request_raw(
        "POST",
        "/configure",
        b"scan=a+name&channel=x",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        allow_redirects=False,
      )
    request = build.return_value.open.call_args.args[0]
    self.assertEqual(request.data, b"scan=a+name&channel=x")
    self.assertEqual(request.headers["Authorization"], "Basic secret")
    self.assertEqual(request.headers["Content-type"], "application/x-www-form-urlencoded")
    self.assertEqual(response.status, 302)
    self.assertEqual(response.headers, {"location": "/next"})
    self.assertFalse(build.call_args.args[0].allow_redirects)

  async def test_raw_response_retains_non_utf8_bytes(self):
    data = b"II*\x00\xff\xfe"
    with patch("urllib.request.build_opener") as build:
      build.return_value.open.return_value = _RawResponse(data)
      response = await self.transport.request_raw("GET", "/scan.tif")
    self.assertEqual(response.body, data)

  async def test_inactive_capture_does_not_encode_binary_payloads(self):
    with (
      patch("urllib.request.build_opener") as build,
      patch("pylabrobot.io.http.capturer") as capture,
      patch("pylabrobot.io.http.base64.b64encode") as encode,
    ):
      capture.capture_active = False
      build.return_value.open.return_value = _RawResponse(b"TIFF bytes")
      response = await self.transport.request_raw("POST", "/scan.tif", b"request")

    self.assertEqual(response.body, b"TIFF bytes")
    encode.assert_not_called()
    capture.record.assert_not_called()

  async def test_active_capture_encodes_binary_payloads_off_event_loop(self):
    event_loop_thread = threading.get_ident()
    encode_command = self.transport._encode_raw_capture
    encoding_threads = []

    def encode(*args):
      encoding_threads.append(threading.get_ident())
      return encode_command(*args)

    with (
      patch("urllib.request.build_opener") as build,
      patch("pylabrobot.io.http.capturer") as capture,
      patch.object(self.transport, "_encode_raw_capture", side_effect=encode),
    ):
      capture.capture_active = True
      build.return_value.open.return_value = _RawResponse(b"\xff\xfe", 200)
      await self.transport.request_raw("POST", "/scan.tif", b"request")

    self.assertEqual(len(encoding_threads), 1)
    self.assertTrue(all(thread != event_loop_thread for thread in encoding_threads))
    capture.record.assert_called_once()
    command = capture.record.call_args.args[0]
    self.assertEqual(base64.b64decode(command.request_base64), b"request")
    self.assertEqual(base64.b64decode(command.response_base64), b"\xff\xfe")
    self.assertEqual((command.action, command.path, command.status), ("POST", "/scan.tif", 200))

  async def test_raw_request_returns_http_error_body_for_device_parser(self):
    error = urllib.error.HTTPError(
      "http://device.local/status", 401, "Denied", Message(), io.BytesIO(b"denied")
    )
    with patch("urllib.request.build_opener") as build:
      build.return_value.open.side_effect = error
      response = await self.transport.request_raw("GET", "/status")
    self.assertEqual((response.status, response.body), (401, b"denied"))

  async def test_raw_request_does_not_retry_connection_failure(self):
    with patch("urllib.request.build_opener") as build:
      build.return_value.open.side_effect = OSError("lost connection")
      with self.assertRaises(OSError):
        await self.transport.request_raw("POST", "/configure")
    build.return_value.open.assert_called_once()

  async def test_cross_origin_request_is_rejected_before_sending_credentials(self):
    with patch("urllib.request.build_opener") as build:
      with self.assertRaises(ValueError):
        await self.transport.request_raw("GET", "http://another-device/path")
    build.assert_not_called()

  async def test_same_origin_absolute_url_accepts_implicit_default_port(self):
    with patch("urllib.request.build_opener") as build:
      build.return_value.open.return_value = _RawResponse(b"ok")
      await self.transport.request_raw("GET", "http://device.local/path")
    self.assertEqual(build.return_value.open.call_args.args[0].full_url, "http://device.local/path")

  async def test_redirect_policy_blocks_cross_origin_and_allows_relative_redirect(self):
    with patch("urllib.request.build_opener") as build:
      build.return_value.open.return_value = _RawResponse(b"ok")
      await self.transport.request_raw("GET", "/status")
    handler = build.call_args.args[0]
    request = urllib.request.Request(
      "http://device.local:80/status", headers={"Authorization": "Basic secret"}
    )
    with self.assertRaises(ValueError):
      handler.redirect_request(request, None, 302, "Found", {}, "http://another-device/path")
    redirected = handler.redirect_request(
      request, None, 302, "Found", {}, "http://device.local/path"
    )
    self.assertEqual(redirected.full_url, "http://device.local/path")

  async def test_raw_request_requires_setup(self):
    await self.transport.stop()
    with self.assertRaisesRegex(RuntimeError, "setup"):
      await self.transport.request_raw("GET", "/status")


class HTTPConstructionTests(unittest.TestCase):
  """Building a transport, which happens in ordinary synchronous code."""

  def test_can_be_built_without_a_running_loop(self) -> None:
    """A device object is built before anything is set up, and often outside a coroutine. On
    Python 3.9 an asyncio primitive constructed there looks for a loop to bind to and raises when
    there is none - which there is not, once anything has run and closed one."""
    asyncio.run(asyncio.sleep(0))
    HTTP(human_readable_device_name="test device", base_url="http://device.invalid")

  def test_a_request_before_setup_says_to_set_up(self) -> None:
    """Rather than failing on the lock that setup would have built."""
    transport = HTTP(human_readable_device_name="test device", base_url="http://device.invalid")
    with self.assertRaises(RuntimeError) as caught:
      asyncio.run(transport.request("GET", "/x"))
    self.assertIn("setup() first", str(caught.exception))


class HTTPValidatorRawTests(unittest.IsolatedAsyncioTestCase):
  """A raw exchange replays from its capture record instead of reaching the device."""

  def setUp(self) -> None:
    self.reader = Mock()
    self.reader.next_command.return_value = {
      "module": "http",
      "device_id": "http://device.local",
      "action": "POST",
      "path": "/scan.tif",
      "request_base64": base64.b64encode(b"request").decode("ascii"),
      "status": 200,
      "response_base64": base64.b64encode(b"\xff\xfe").decode("ascii"),
    }
    self.transport = HTTPValidator(self.reader, "test", "http://device.local")

  async def test_recorded_raw_exchange_replays_while_validation_is_active(self) -> None:
    with (
      patch("pylabrobot.io.capture._capture_or_validation_active", True),
      patch("urllib.request.build_opener") as build,
    ):
      response = await self.transport.request_raw("post", "/scan.tif", b"request")
    build.assert_not_called()
    self.assertEqual((response.status, response.body), (200, b"\xff\xfe"))

  async def test_replay_retains_required_headers_only(self):
    from dataclasses import asdict

    from pylabrobot.io.http import HTTPResponse

    response = HTTPResponse(
      status=302,
      body=b"abc",
      headers={"location": "/next", "content-length": "3", "set-cookie": "private"},
    )
    record = HTTP("test", "http://device.local")._encode_raw_capture("GET", "/test", None, response)
    self.reader.next_command.return_value = asdict(record)
    replay = await self.transport.request_raw("GET", "/test", allow_redirects=False)
    self.assertEqual(replay.headers, {"location": "/next", "content-length": "3"})
    self.assertNotIn("private", str(asdict(record)))

  async def test_different_raw_request_is_refused(self) -> None:
    with self.assertRaises(ValidationError):
      await self.transport.request_raw("POST", "/scan.tif", b"another request")
    with self.assertRaises(ValidationError):
      await self.transport.request_raw("GET", "/scan.tif", b"request")
