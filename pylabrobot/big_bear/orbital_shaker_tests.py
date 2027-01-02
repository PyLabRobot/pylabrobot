import unittest
from typing import List, cast
from unittest.mock import AsyncMock, patch

from pylabrobot.big_bear.orbital_shaker import BigBearError, BigBearOrbitalShaker
from pylabrobot.io.serial import Serial

# What an HT-91100 (firmware 4.71) replies to the commands of
# start_shaking(rpm=750, acceleration=3), up to the status poll after "G".
PARAMETERS_SET = ["", ",A=3", "", ",V=750", "", ",?:?+++", ""]


def make_shaker(replies: List[str], unread: str = "", **kwargs) -> BigBearOrbitalShaker:
  """Build a shaker whose ``io`` is an AsyncMock replaying one reply per write.

  The reply to a command that the shaker does not answer is "". ``unread`` is what the
  shaker sent before.
  """
  io = AsyncMock(spec=Serial)
  io.port = "FAKE"

  rx = bytearray(unread.encode("ascii"))
  pending = list(replies)

  async def write(data: bytes) -> None:
    reply = pending.pop(0) if pending else ""
    if reply:
      rx.extend((reply + "\r").encode("ascii"))

  async def read(num_bytes: int = 1) -> bytes:
    out = bytes(rx[:num_bytes])
    del rx[:num_bytes]
    return out

  io.write.side_effect = write
  io.read.side_effect = read
  io.reset_input_buffer.side_effect = rx.clear

  with patch("pylabrobot.big_bear.orbital_shaker.Serial", return_value=io):
    return BigBearOrbitalShaker(port="FAKE", command_delay=0, daisy_chain_settle=0, **kwargs)


def commands(shaker: BigBearOrbitalShaker) -> List[str]:
  """Every command written, in order, without its terminator."""
  write = cast(AsyncMock, shaker.io.write)
  return [call.args[0].decode("ascii").rstrip("\r") for call in write.call_args_list]


class BigBearOrbitalShakerTests(unittest.IsolatedAsyncioTestCase):
  async def test_setup_warns_only_about_several_shakers(self):
    shaker = make_shaker(["U1", "U1"])
    with self.assertNoLogs("pylabrobot.big_bear", level="WARNING"):
      await shaker.setup()
    self.assertEqual(commands(shaker), ["U", "U", "~"])

    shaker = make_shaker(["U2", "U2"], num_shakers=2)
    with self.assertLogs("pylabrobot.big_bear", level="WARNING"):
      await shaker.setup()

  async def test_start_shaking_sets_the_parameters_then_starts(self):
    shaker = make_shaker(PARAMETERS_SET + [",RAMP+"])
    await shaker.start_shaking(rpm=750, acceleration=3)
    self.assertEqual(
      commands(shaker),
      ["@1A3", "@1?A3", "@1V750", "@1?V750", "@1+", "@1?+", "@1G", "@1Q"],
    )

  async def test_start_shaking_accepts_every_moving_status(self):
    for status in (",RAMP+", ",RAMP-", ",RAMP", ",RUN"):
      with self.subTest(status=status):
        await make_shaker(PARAMETERS_SET + [status]).start_shaking(rpm=750, acceleration=3)

  async def test_start_shaking_raises_if_the_nest_does_not_move(self):
    for status in (",STOP", ",?:Q", ""):
      shaker = make_shaker(PARAMETERS_SET + [status], num_shakers=2)
      with self.subTest(status=status), self.assertRaises(BigBearError):
        await shaker.start_shaking(rpm=750, acceleration=3, device_id=2)
      self.assertEqual(commands(shaker)[-3:], ["@2G", "@2Q", "@2S"])

  async def test_start_shaking_does_not_start_at_another_speed(self):
    for speed in (",V=3570", ""):
      shaker = make_shaker(["", ",A=3", "", speed])
      with self.subTest(speed=speed), self.assertRaises(BigBearError):
        await shaker.start_shaking(rpm=750, acceleration=3)
      self.assertEqual(commands(shaker), ["@1A3", "@1?A3", "@1V750", "@1?V750"])

  async def test_stop_shaking_and_find_home_wait_until_the_nest_is_at_rest(self):
    shaker = make_shaker(["", ",RAMP-", ",RAMP-", ",RAMP+", ",STOP", "", ",RAMP+", ",STOP"])
    await shaker.stop_shaking()
    self.assertEqual(commands(shaker), ["@1S"] + ["@1Q"] * 4)
    await shaker.find_home()
    self.assertEqual(commands(shaker)[5:], ["@1F"] + ["@1Q"] * 2)

  async def test_stop_all_and_home_all_command_every_nest_before_they_wait(self):
    waits = ["", "", ",RAMP+", ",STOP", ",STOP"]
    shaker = make_shaker(waits + waits, num_shakers=2)
    await shaker.stop_all()
    self.assertEqual(commands(shaker), ["@1S", "@2S", "@1Q", "@1Q", "@2Q"])
    await shaker.home_all()
    self.assertEqual(commands(shaker)[5:], ["@1F", "@2F", "@1Q", "@1Q", "@2Q"])

  async def test_request_status_returns_the_status_without_the_comma(self):
    for status in ("RAMP+", "RAMP-", "RAMP", "RUN", "STOP"):
      shaker = make_shaker([f",{status}", f",{status}"], num_shakers=2)
      with self.subTest(status=status):
        self.assertEqual(await shaker.request_status(), status)
        self.assertEqual(await shaker.request_status(device_id=2), status)
        self.assertEqual(commands(shaker), ["@1Q", "@2Q"])

  async def test_request_status_raises_for_any_other_reply(self):
    # "@1Q": after a power cut the shaker sends the question back until setup()
    for reply in ("@1Q", "STOP", ",RUN+", ",BUZZ", ",?:Q", ""):
      with self.subTest(reply=reply), self.assertRaises(BigBearError):
        await make_shaker([reply]).request_status()
    with self.assertRaises(ValueError):
      await make_shaker([]).request_status(device_id=2)

  async def test_an_older_reply_does_not_count(self):
    shaker = make_shaker(["", ",RAMP+", ",STOP"], unread=",STOP\r")
    await shaker.find_home()
    self.assertEqual(commands(shaker), ["@1F", "@1Q", "@1Q"])

    shaker = make_shaker(PARAMETERS_SET + [",RAMP+"], unread=",RUN\r")
    await shaker.start_shaking(rpm=750, acceleration=3)

    shaker = make_shaker([",STOP"], unread=",RUN\r")
    self.assertEqual(await shaker.request_status(), "STOP")

  async def test_the_wait_outlasts_the_longest_ramp_and_the_home_search(self):
    shaker = make_shaker(["", ",RAMP-", ",RAMP-", ",RAMP+", ",STOP"])
    with patch("pylabrobot.big_bear.orbital_shaker.time") as time:
      time.monotonic.side_effect = [0, 0, 5, 10, 12]
      await shaker.stop_shaking()
    self.assertEqual(commands(shaker), ["@1S"] + ["@1Q"] * 4)

  async def test_stop_raises_if_the_nest_does_not_stop_and_closes_the_port(self):
    for status in (",RUN", ""):
      shaker = make_shaker(["", status])
      with patch("pylabrobot.big_bear.orbital_shaker.time") as time:
        time.monotonic.side_effect = [0, 0, 17]
        with self.subTest(status=status), self.assertRaises(BigBearError):
          await shaker.stop()
      cast(AsyncMock, shaker.io.stop).assert_awaited_once()


if __name__ == "__main__":
  unittest.main()
