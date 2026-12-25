import asyncio
import datetime
import math
import re
import unittest
import unittest.mock
from typing import Any, Dict, List, Literal, Mapping, Optional, Set, Tuple, Union, cast

from pylabrobot.hamilton.protocol.text.framing import assemble_command, parse_fw_string
from pylabrobot.hamilton.star.device import RECORDING_STAR
from pylabrobot.hamilton.star.driver.configuration import EXTENDED_PIP_PARAMETERS_SINCE
from pylabrobot.hamilton.star.driver.errors import STARFirmwareError, check_fw_string_error
from pylabrobot.hamilton.star.driver.features.pipettes import (
  Pipettes,
  PipettesConfiguration,
  TADMCurve,
  _get_channels_that_met_no_tip,
)
from pylabrobot.hamilton.star.driver.simulator import STARSimulationDriver
from pylabrobot.lib.liquid_handling.pipette_batch_scheduling import plan_batches
from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.resources.corning.axygen.plates import cor_axy_96_wellplate_500uL_Ub
from pylabrobot.resources.errors import NoTipError
from pylabrobot.resources.hamilton import STARDeck


async def channels(width: float, positions: List[float]) -> Tuple[Pipettes, List[str]]:
  """The channels of a simulated device, of one width and at known Y positions.

  Both are what the tests vary: the width decides the minimum spacing a pair must keep, and the
  positions are what the device answers `C0 RY` with. Everything else is the driver's own.

  Args:
    width: what every channel reports its width to be, in mm.
    positions: where each channel is along Y, in mm, back to front.

  Returns:
    The feature, and the list its commands are recorded in.
  """
  driver = STARSimulationDriver(deck=STARDeck(), declared_configuration_json=RECORDING_STAR)
  await driver.setup()
  pipettes = driver.pipettes
  assert pipettes is not None

  for channel in pipettes.configuration.channels:
    channel.width = width

  sent: List[str] = []
  answer = driver.send_command

  async def recorded(
    module: str,
    command: str,
    fmt: Optional[Any] = None,
    subsystem: Optional[str] = None,
    **kwargs: Any,
  ):
    # `fmt` and `subsystem` are the driver's own, not firmware parameters: taken exactly as
    # `send_command` takes them, so they never reach the assembler.
    sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
    return await answer(module=module, command=command, fmt=fmt, subsystem=subsystem, **kwargs)

  async def reported_positions() -> List[float]:
    return list(positions)

  driver.send_command = recorded  # type: ignore[assignment]
  # The simulated channels answer this from their own model rather than from the wire, so the
  # starting positions are set here, as legacy sets them on its backend.
  pipettes.request_y_positions = reported_positions  # type: ignore[assignment]
  return pipettes, sent


def jy(yp: str) -> str:
  """The Y positioning command carrying `yp`."""
  return assemble_command(module="C0", command="JY", id_=None, yp=yp)


# The two extremes of 160 distinct `C0 JY` payloads recorded across three years of runs: the
# tightest adjacent gap ever commanded, and the frontmost a channel has ever been sent. Both sit
# exactly on a limit the driver enforces, and nothing recorded goes past either.
TIGHTEST_GAP = [529.8, 520.8, 511.8, 502.8, 493.8, 484.8, 459.0, 338.0]
FRONTMOST = [130.0, 100.0, 91.0, 82.0, 73.0, 64.0, 15.0, 6.0]

# What a channel reports its width to be, in mm: `PxVY` answers 194 increments. Not a round
# number, so the rounding up to 0.1 mm is exercised rather than assumed.
REPORTED_WIDTH = 8.9826


class TestPositionInYDirection(unittest.IsolatedAsyncioTestCase):
  """What the channels' minimum spacing does to a Y positioning command."""

  async def test_the_limits_accept_what_the_device_has_been_commanded(self):
    """The driver's minimum spacing and front limit against the extremes of real runs.

    A minimum wider than 9.0 mm fails on the first, a front limit behind 6.0 mm on the second.
    """
    for payload in (TIGHTEST_GAP, FRONTMOST):
      pipettes, sent = await channels(width=REPORTED_WIDTH, positions=payload)
      await pipettes.move_to_y_positions(dict(enumerate(payload)), make_space=False)
      self.assertEqual(sent[-1], jy(" ".join(f"{round(y * 10):04}" for y in payload)))

  async def test_a_gap_that_is_wide_enough_at_9mm_is_refused_at_18mm(self):
    spread = [100.0, 91.0, 82.0, 73.0, 64.0, 55.0, 46.0, 37.0]

    at_9, sent_9 = await channels(width=9.0, positions=spread)
    await at_9.move_to_y_positions(dict(enumerate(spread)), make_space=False)
    self.assertEqual(sent_9[-1], jy("1000 0910 0820 0730 0640 0550 0460 0370"))

    at_18, _ = await channels(width=18.0, positions=spread)
    with self.assertRaises(ValueError):
      await at_18.move_to_y_positions(dict(enumerate(spread)), make_space=False)

  async def test_make_space_moves_the_channel_in_front_by_the_minimum(self):
    # Already 18mm apart, so the reading needs no conforming and only make_space moves anything.
    current = [400.0, 300.0, 200.0, 160.0, 142.0, 124.0, 106.0, 88.0]

    at_9, sent_9 = await channels(width=9.0, positions=current)
    await at_9.move_to_y_positions({3: 150.0}, make_space=True)
    self.assertEqual(sent_9[-1], jy("4000 3000 2000 1500 1410 1240 1060 0880"))

    at_18, sent_18 = await channels(width=18.0, positions=current)
    await at_18.move_to_y_positions({3: 150.0}, make_space=True)
    self.assertEqual(sent_18[-1], jy("4000 3000 2000 1500 1320 1140 0960 0780"))


class TestMinimumYSpacings(unittest.IsolatedAsyncioTestCase):
  """What `plan_batches` is told about how close two channels may stand."""

  async def test_every_pair_takes_the_channels_own_width(self):
    pipettes, _ = await channels(width=9.0, positions=TestXYMove.SPREAD)
    self.assertEqual(pipettes.minimum_y_spacings, [9.0] * 7 + [0.0])

  async def test_a_wider_channel_widens_the_pairs_it_is_in(self):
    pipettes, _ = await channels(width=9.0, positions=TestXYMove.SPREAD)
    pipettes.configuration.channels[3].width = 12.0

    self.assertEqual(pipettes.minimum_y_spacings, [9.0, 9.0, 12.0, 12.0, 9.0, 9.0, 9.0, 0.0])

  async def test_a_width_the_device_has_not_reported_is_refused(self):
    pipettes, _ = await channels(width=9.0, positions=TestXYMove.SPREAD)
    pipettes.configuration.channels[0].width = None

    with self.assertRaises(RuntimeError):
      _ = pipettes.minimum_y_spacings


class TestXYMove(unittest.IsolatedAsyncioTestCase):
  """`move_to_xy_positions`: checked first, the low channels up, then X and Y together."""

  SPREAD = [400.0, 300.0, 200.0, 160.0, 142.0, 124.0, 106.0, 88.0]

  async def asyncSetUp(self):
    self.pipettes, self.sent = await channels(width=9.0, positions=self.SPREAD)
    await self.pipettes.move_stop_disc_to_z_positions({0: 200.0, 1: 250.0})
    self.sent.clear()

  def _first(self, prefix: str) -> int:
    return next(i for i, command in enumerate(self.sent) if command.startswith(prefix))

  async def test_only_the_low_channels_rise_and_before_x_and_y(self):
    await self.pipettes.move_to_xy_positions(500.0, {0: 420.0})
    raised = [command[:4] for command in self.sent if command[2:4] == "ZA"]
    self.assertEqual(raised, ["P1ZA"])
    self.assertIn("P1ZAza22838", self.sent[self._first("P1ZA")])
    self.assertLess(self._first("P1ZA"), self._first("X0XP"))
    self.assertLess(self._first("P1ZA"), self._first("C0JY"))

  async def test_a_height_of_0_raises_nothing(self):
    await self.pipettes.move_to_xy_positions(500.0, {0: 420.0}, minimum_traverse_height_start=0)
    self.assertFalse([command for command in self.sent if command[2:4] == "ZA"])
    self.assertTrue(any(command.startswith("X0XP") for command in self.sent))

  async def test_a_refused_x_or_y_moves_nothing(self):
    for x, ys in ((5000.0, {0: 420.0}), (500.0, {1: 399.0})):
      with self.assertRaises(ValueError):
        await self.pipettes.move_to_xy_positions(x, ys)
    moves = [command for command in self.sent if command[2:4] in ("ZA", "XP", "JY")]
    self.assertEqual(moves, [])

  async def test_x_and_y_go_out_together(self):
    """X waits for Y to be sent: moved one after the other, this would time out."""
    recorded = self.pipettes._driver.send_command
    y_sent = asyncio.Event()

    async def x_waits_for_y(module: str, command: str, **kwargs: Any):
      if command == "JY":
        y_sent.set()
      if command == "XP":
        await asyncio.wait_for(y_sent.wait(), timeout=2)
      return await recorded(module=module, command=command, **kwargs)

    self.pipettes._driver.send_command = x_waits_for_y  # type: ignore[assignment]
    await self.pipettes.move_to_xy_positions(500.0, {0: 420.0})
    self.assertTrue(y_sent.is_set())

  async def test_two_low_channels_rise_together_then_x_and_y(self):
    """Both raises go out before either answers: sent one after the other, this would time out."""
    await self.pipettes.move_stop_disc_to_z_positions({1: 220.0})
    self.sent.clear()
    recorded = self.pipettes._driver.send_command
    both_sent = asyncio.Event()
    raising: List[str] = []

    async def raises_wait_for_each_other(module: str, command: str, **kwargs: Any):
      if command == "ZA" and module != "C0":
        raising.append(module)
        if len(raising) == 2:
          both_sent.set()
        await asyncio.wait_for(both_sent.wait(), timeout=2)
      return await recorded(module=module, command=command, **kwargs)

    self.pipettes._driver.send_command = raises_wait_for_each_other  # type: ignore[assignment]
    await self.pipettes.move_to_xy_positions(500.0, {0: 420.0})
    self.assertEqual(raising, ["P1", "P2"])
    moves = [command for command in self.sent if command[2:4] in ("ZA", "XP", "JY")]
    # The raises answer in whichever order the drives finish; X and Y follow both.
    self.assertEqual(
      sorted(moves[:2]), ["P1ZAza22838zv11652zr075zw3", "P2ZAza22838zv11652zr075zw3"]
    )
    self.assertEqual(
      moves[2:], ["X0XPla05000lr3lw7", jy("4200 3000 2000 1600 1420 1240 1060 0880")]
    )

  async def test_a_given_speed_and_levels_reach_x_and_y(self):
    await self.pipettes.move_to_xy_positions(
      500.0, {0: 420.0}, x_acceleration_level=1, y_speed=100.0, y_acceleration_level=1
    )
    self.assertIn("X0XPla05000lr1lw7", self.sent)
    move = self._first("C0JY")
    self.assertIn("P1AAyv2160", self.sent[:move])
    self.assertIn("P1AAyr1", self.sent[:move])

  async def test_an_out_of_range_speed_or_level_moves_nothing(self):
    for given in ({"x_acceleration_level": 9}, {"y_speed": 1000.0}, {"y_acceleration_level": 9}):
      with self.assertRaises(ValueError):
        await self.pipettes.move_to_xy_positions(500.0, {0: 420.0}, **given)
    moves = [command for command in self.sent if command[2:4] in ("ZA", "XP", "JY", "AA")]
    self.assertEqual(moves, [])

  async def test_a_raise_out_of_reach_moves_nothing(self):
    with self.assertRaises(ValueError):
      await self.pipettes.move_to_xy_positions(500.0, {0: 420.0}, minimum_traverse_height_start=400)
    moves = [command for command in self.sent if command[2:4] in ("ZA", "XP", "JY")]
    self.assertEqual(moves, [])

  async def test_a_failed_x_is_raised_once_y_has_gone_out(self):
    recorded = self.pipettes._driver.send_command

    async def x_fails(module: str, command: str, **kwargs: Any):
      if command == "XP":
        raise RuntimeError("X refused")
      return await recorded(module=module, command=command, **kwargs)

    self.pipettes._driver.send_command = x_fails  # type: ignore[assignment]
    with self.assertRaisesRegex(RuntimeError, "X refused"):
      await self.pipettes.move_to_xy_positions(500.0, {0: 420.0})
    self.assertEqual(self.sent[-1], jy("4200 3000 2000 1600 1420 1240 1060 0880"))


class TestXMove(unittest.IsolatedAsyncioTestCase):
  """`move_to_x_position`: checked first, the low channels and head up, then the arm."""

  async def asyncSetUp(self):
    self.pipettes, self.sent = await channels(width=9.0, positions=TestXYMove.SPREAD)
    await self.pipettes.move_stop_disc_to_z_positions({0: 200.0, 1: 250.0})
    self.sent.clear()

  def _moves(self) -> List[str]:
    return [command for command in self.sent if command[2:4] in ("ZA", "XP")]

  async def test_only_the_low_channels_rise_and_before_x(self):
    await self.pipettes.move_to_x_position(x=500.0)
    self.assertEqual(self._moves(), ["P1ZAza22838zv11652zr075zw3", "X0XPla05000lr3lw7"])

  async def test_a_refused_x_or_raise_moves_nothing(self):
    with self.assertRaises(ValueError):
      await self.pipettes.move_to_x_position(x=5000.0)
    with self.assertRaises(ValueError):
      await self.pipettes.move_to_x_position(x=500.0, minimum_traverse_height_start=400)
    self.assertEqual(self._moves(), [])

  async def test_moving_x_with_y_raises_only_once(self):
    await self.pipettes.move_to_xy_positions(500.0, {0: 420.0})
    raised = [command for command in self.sent if command[2:4] == "ZA"]
    self.assertEqual(raised, ["P1ZAza22838zv11652zr075zw3"])

  def _low_head(self) -> None:
    """Put the 96-head below every traverse height; its safe-Z moves are recorded as sent."""
    head = self.pipettes.arm.head96
    assert head is not None

    async def low() -> float:
      return 150.0

    async def to_safe_z(*args: Any, **kwargs: Any) -> float:
      self.sent.append("head to safe Z")
      return 300.0

    head.request_z_position = low  # type: ignore[method-assign]
    head.move_to_safe_z = to_safe_z  # type: ignore[method-assign]

  async def test_a_low_head_rises_before_x(self):
    self._low_head()
    await self.pipettes.move_to_x_position(x=500.0)
    x_move = next(i for i, command in enumerate(self.sent) if command.startswith("X0XP"))
    self.assertLess(self.sent.index("head to safe Z"), x_move)

  async def test_a_height_of_0_raises_neither_channels_nor_head(self):
    self._low_head()
    await self.pipettes.move_to_x_position(x=500.0, minimum_traverse_height_start=0)
    self.assertEqual(self._moves(), ["X0XPla05000lr3lw7"])
    await self.pipettes.move_to_xy_positions(500.0, {0: 420.0}, minimum_traverse_height_start=0)
    self.assertNotIn("head to safe Z", self.sent)

  async def test_without_safety_checks_only_the_arm_moves(self):
    await self.pipettes.move_to_x_position(x=500.0, perform_safety_checks=False)
    self.assertTrue(self.sent)
    self.assertEqual([command for command in self.sent if not command.startswith("X0")], [])


async def simulated_channels() -> Pipettes:
  """The channels of a simulated device, as setup leaves them.

  Returns:
    The feature.

  Raises:
    RuntimeError: If the simulated device reports no channels.
  """
  driver = STARSimulationDriver(deck=STARDeck(), declared_configuration_json=RECORDING_STAR)
  await driver.setup()
  if driver.pipettes is None:
    raise RuntimeError("the simulated device reports no pipetting channels")
  return driver.pipettes


class TestPositionInZDirection(unittest.IsolatedAsyncioTestCase):
  """What the channels' Z window does to a Z positioning command.

  The window is taken from the configuration rather than written out here: what the drive counts
  differs by arm, so a test that named the millimetres would be testing this generation only.
  """

  async def test_a_z_outside_the_window_is_refused_and_one_inside_is_not(self):
    """The floor is the deck surface, so a Z below it would drive a stop disc into the deck."""
    pipettes = await simulated_channels()
    c = pipettes.configuration
    low, high = c.z_range or c.z_range

    for z in (low - 0.1, high + 0.1):
      with self.assertRaises(ValueError):
        await pipettes.move_stop_disc_to_z_position(0, z)

    await pipettes.move_stop_disc_to_z_position(0, round((low + high) / 2, 1))

  async def test_setup_takes_the_ceiling_from_what_the_channels_reached(self):
    """The probe says how high these channels reach, and setup makes that the ceiling. The floor
    is left as it stands: nothing measures how low they go."""
    pipettes = await simulated_channels()
    floor, ceiling = pipettes.configuration.z_range

    self.assertEqual(ceiling, min(await pipettes.probe_z_max()))
    self.assertEqual(floor, PipettesConfiguration().z_range[0])

  async def test_probing_reads_the_channels_and_changes_nothing(self):
    """It is called for the raise as much as for the reading, so it leaves the window alone: what
    is done with what it read is setup's to decide."""
    pipettes = await simulated_channels()
    floor, _ = pipettes.configuration.z_range
    # A window that is not the one probing would arrive at, so a probe that set it would show.
    pipettes.configuration.z_range = (floor + 10.0, 300.0)

    reached = await pipettes.probe_z_max()

    self.assertEqual(pipettes.configuration.z_range, (floor + 10.0, 300.0))
    self.assertEqual(len(reached), len(pipettes.configuration.channels))

  async def test_the_z_reads_answer_a_list_by_channel(self):
    """Each read answers one position per channel, back to front."""
    pipettes = await simulated_channels()
    stop_discs = await pipettes.request_stop_disc_z_positions()
    lowest = await pipettes._unchecked_fw_request_lowest_z_positions()
    for reached in (stop_discs, lowest, await pipettes.probe_z_max()):
      self.assertIsInstance(reached, list)
      self.assertEqual(len(reached), pipettes.num_channels)
    self.assertEqual(stop_discs[3], await pipettes.request_stop_disc_z_position(3))


class TestDriveParameters(unittest.IsolatedAsyncioTestCase):
  """A channel's stored Y/Z speed and acceleration: read with `Px RA`, written with `Px AA`."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []

    async def recorded(module: str, command: str, fmt: Optional[Any] = None, **kwargs: Any):
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
      return {"zr": 75, "zv": 12000, "yv": 6000, "yr": 4} if command == "RA" else None

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_request(self):
    self.assertEqual(await self.pipettes.request_z_acceleration(0), 804.6)
    self.assertEqual(await self.pipettes.request_z_speed(0), 128.73)
    self.assertEqual(self.sent, ["P1RArazr", "P1RArazv"])

  async def test_set(self):
    await self.pipettes._set_z_acceleration(1, 800.0)
    await self.pipettes._set_z_speed(1, 50.0)
    self.assertEqual(self.sent, ["P2AAzr075", "P2AAzv04661"])

  async def test_refused_sends_nothing(self):
    with self.assertRaises(ValueError):
      await self.pipettes._set_drive_parameter(0, "xv", 100.0)
    with self.assertRaises(ValueError):
      await self.pipettes._set_z_acceleration(0, 2000.0)
    with self.assertRaises(ValueError):
      await self.pipettes._set_z_speed(0, 200.0)
    with self.assertRaises(ValueError):
      await self.pipettes._set_z_speed(8, 100.0)
    self.assertEqual(self.sent, [])

  async def test_the_allowed_ranges_are_the_drives_in_mm(self):
    c = self.pipettes.configuration
    self.assertEqual(c.y_speed_range, (0.93, 370.42))
    self.assertEqual(c.z_speed_range, (0.21, 160.91))
    self.assertEqual(c.z_acceleration_range, (53.6, 1609.1))
    self.assertEqual(c.y_drive_acceleration_level_range, (1, 4))

  async def test_profile_sets_then_puts_back_the_defaults(self):
    async with self.pipettes._temporary_z_drive_profile(
      speed=50.0, acceleration=150.0, channels=[7]
    ):
      self.assertEqual(self.sent, ["P8AAzv04661", "P8AAzr014"])
    self.assertEqual(self.sent[2:], ["P8AAzv11652", "P8AAzr075"])

  async def test_profile_puts_back_when_the_block_raises(self):
    with self.assertRaises(RuntimeError):
      async with self.pipettes._temporary_z_drive_profile(acceleration=150.0, channels=[7]):
        raise RuntimeError("the block")
    self.assertEqual(self.sent, ["P8AAzr014", "P8AAzr075"])

  async def test_request_y(self):
    self.assertEqual(await self.pipettes.request_y_speed(7), 277.81)
    self.assertEqual(await self.pipettes.request_y_acceleration_level(7), 4)
    self.assertEqual(self.sent, ["P8RArayv", "P8RArayr"])

  async def test_set_y(self):
    await self.pipettes._set_y_speed(7, 250.0)
    await self.pipettes._set_y_acceleration_level(7, 1)
    self.assertEqual(self.sent, ["P8AAyv5399", "P8AAyr1"])

  async def test_refused_y_sends_nothing(self):
    with self.assertRaises(ValueError):
      await self.pipettes._set_y_acceleration_level(7, 5)
    with self.assertRaises(ValueError):
      await self.pipettes._set_y_speed(7, 400.0)
    self.assertEqual(self.sent, [])

  async def test_y_profile_sets_then_puts_back_the_defaults(self):
    async with self.pipettes._temporary_y_drive_profile(
      speed=46.3, acceleration_level=1, channels=[7]
    ):
      self.assertEqual(self.sent, ["P8AAyv1000", "P8AAyr1"])
    self.assertEqual(self.sent[2:], ["P8AAyv5939", "P8AAyr4"])

  async def test_profile_touches_only_the_named_channels(self):
    async with self.pipettes._temporary_y_drive_profile(acceleration_level=1, channels=[6, 7]):
      pass
    self.assertEqual(self.sent, ["P7AAyr1", "P8AAyr1", "P7AAyr4", "P8AAyr4"])


class TestDriveParametersAtSetup(unittest.IsolatedAsyncioTestCase):
  """Setup gives every channel the driver's defaults, whatever an earlier session left."""

  async def test_every_channel_holds_the_defaults_after_setup(self):
    pipettes = await simulated_channels()
    for channel in range(pipettes.num_channels):
      self.assertEqual(await pipettes.request_y_speed(channel), 274.99)
      self.assertEqual(await pipettes.request_y_acceleration_level(channel), 4)
      self.assertEqual(await pipettes.request_z_speed(channel), 125.0)
      self.assertEqual(await pipettes.request_z_acceleration(channel), 804.6)

  async def test_setup_writes_z_per_channel_and_y_only_where_it_differs(self):
    driver = STARSimulationDriver(deck=STARDeck(), declared_configuration_json=RECORDING_STAR)
    sent: List[str] = []
    answer = driver.send_command

    async def recorded(module: str, command: str, **kwargs: Any):
      if command == "AA":
        sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
      return await answer(module=module, command=command, **kwargs)

    driver.send_command = recorded  # type: ignore[assignment]
    await driver.setup()
    written = [command for command in sent if command[0] == "P"]
    # the simulated drives start at the firmware's 6000 steps/s and level 4: only the speed differs
    self.assertEqual(len(written), 24)
    self.assertEqual(written[:2], ["P1AAyv5939", "P2AAyv5939"])

  async def test_setup_does_not_take_what_every_channel_holds_as_the_default(self):
    pipettes = await simulated_channels()
    for channel in range(pipettes.num_channels):
      await pipettes._set_y_speed(channel=channel, speed=350.0)
    await pipettes._driver.setup()
    for channel in range(pipettes.num_channels):
      self.assertEqual(await pipettes.request_y_speed(channel), 274.99)

  async def test_a_repeated_setup_puts_back_what_a_session_changed(self):
    pipettes = await simulated_channels()
    await pipettes._set_z_speed(2, 50.0)
    await pipettes._set_y_acceleration_level(2, 1)
    await pipettes._driver.setup()
    self.assertEqual(await pipettes.request_z_speed(2), 125.0)
    self.assertEqual(await pipettes.request_y_acceleration_level(2), 4)

  async def recorded_y_moves(self, pipettes: Pipettes) -> List[str]:
    """Record every `AA` and `JY` the channels are sent, answered as before."""
    sent: List[str] = []
    answer = pipettes._driver.send_command

    async def recorded(module: str, command: str, **kwargs: Any):
      if command in ("AA", "JY"):
        fields = {key: value for key, value in kwargs.items() if key != "subsystem"}
        sent.append(assemble_command(module=module, command=command, id_=None, **fields))
      return await answer(module=module, command=command, **kwargs)

    pipettes._driver.send_command = recorded  # type: ignore[assignment]
    return sent

  async def test_a_y_move_first_gives_a_channel_left_at_another_speed_the_default(self):
    pipettes = await simulated_channels()
    await pipettes._set_y_speed(channel=7, speed=10.0)
    await pipettes._set_y_acceleration_level(channel=7, level=1)
    sent = await self.recorded_y_moves(pipettes)
    ys = await pipettes.request_y_positions()
    await pipettes.move_to_y_positions(ys={7: ys[7] - 5.0})
    self.assertEqual(sent[:2], ["P8AAyv5939", "P8AAyr4"])
    self.assertTrue(sent[2].startswith("C0JY"))
    self.assertEqual(len(sent), 3)

  async def test_a_y_move_never_sends_one_channel_two_commands_at_once(self):
    pipettes = await simulated_channels()
    await pipettes._set_y_speed(channel=7, speed=10.0)
    await pipettes._set_y_acceleration_level(channel=7, level=1)
    answer = pipettes._driver.send_command
    in_flight: Set[str] = set()
    overlaps: List[str] = []

    async def one_at_a_time(module: str, command: str, **kwargs: Any):
      if module != "C0" and module in in_flight:
        overlaps.append(f"{module}{command}")
      in_flight.add(module)
      try:
        await asyncio.sleep(0)
        return await answer(module=module, command=command, **kwargs)
      finally:
        in_flight.discard(module)

    pipettes._driver.send_command = one_at_a_time  # type: ignore[assignment]
    ys = await pipettes.request_y_positions()
    await pipettes.move_to_y_position(channel=7, y=ys[7] - 5.0, speed=100.0, acceleration_level=1)
    self.assertEqual(overlaps, [])

  async def test_a_y_move_given_a_speed_holds_it_for_that_move_only(self):
    pipettes = await simulated_channels()
    sent = await self.recorded_y_moves(pipettes)
    ys = await pipettes.request_y_positions()
    await pipettes.move_to_y_position(channel=7, y=ys[7] - 5.0, speed=100.0, acceleration_level=1)
    move = next(index for index, command in enumerate(sent) if command.startswith("C0JY"))
    channels = range(1, pipettes.num_channels + 1)
    given = {f"P{n}AAyv2160" for n in channels} | {f"P{n}AAyr1" for n in channels}
    default = {f"P{n}AAyv5939" for n in channels} | {f"P{n}AAyr4" for n in channels}
    self.assertEqual(set(sent[:move]), given)
    self.assertEqual(set(sent[move + 1 :]), default)
    for channel in range(pipettes.num_channels):
      self.assertEqual(await pipettes.request_y_speed(channel), 274.99)
      self.assertEqual(await pipettes.request_y_acceleration_level(channel), 4)

  async def test_a_failed_y_move_given_a_speed_still_puts_the_default_back(self):
    pipettes = await simulated_channels()
    sent = await self.recorded_y_moves(pipettes)
    recording = pipettes._driver.send_command

    async def failing(module: str, command: str, **kwargs: Any):
      answer = await recording(module=module, command=command, **kwargs)
      if command == "JY":
        raise RuntimeError("the move")
      return answer

    pipettes._driver.send_command = failing  # type: ignore[assignment]
    ys = await pipettes.request_y_positions()
    with self.assertRaises(RuntimeError):
      await pipettes.move_to_y_position(channel=7, y=ys[7] - 5.0, speed=100.0)
    move = next(index for index, command in enumerate(sent) if command.startswith("C0JY"))
    self.assertEqual(
      set(sent[move + 1 :]), {f"P{n}AAyv5939" for n in range(1, pipettes.num_channels + 1)}
    )

  async def test_a_channel_move_writes_what_it_moved_with(self):
    pipettes = await simulated_channels()
    z = pipettes.configuration.z_range[1]
    await pipettes.move_stop_disc_to_z_position(0, z, speed=100.0, acceleration=300.0)
    self.assertEqual(await pipettes.request_z_speed(0), 100.0)
    self.assertEqual(await pipettes.request_z_acceleration(0), 300.4)


class TestRequireISWAPParked(unittest.IsolatedAsyncioTestCase):
  """The CoRe gripper commands refuse unless the iSWAP is parked; the check only reads."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []
    answer = self.pipettes._driver.send_command

    async def recorded(module: str, command: str, **kwargs: Any):
      self.sent.append(module + command)
      return await answer(module=module, command=command, **kwargs)

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_parked_reads_only(self):
    await self.pipettes._require_iswap_parked()
    self.assertEqual(self.sent, ["R0RY", "R0RZ", "R0RW", "R0RT", "R0RG"])

  async def test_not_parked_refuses(self):
    iswap = self.pipettes.arm.iswap
    assert iswap is not None

    async def not_parked(*args: Any, **kwargs: Any) -> bool:
      return False

    iswap.request_is_parked = not_parked  # type: ignore[method-assign]
    with self.assertRaises(RuntimeError):
      await self.pipettes._require_iswap_parked()

  async def test_no_iswap_sends_nothing(self):
    self.pipettes.arm.iswap = None
    await self.pipettes._require_iswap_parked()
    self.assertEqual(self.sent, [])


class TestSafeZAndStopDiscMoves(unittest.IsolatedAsyncioTestCase):
  """Safe Z is the firmware's own move under a Z profile; stop-disc moves go out together."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []
    answer = self.pipettes._driver.send_command

    async def recorded(module: str, command: str, **kwargs: Any):
      wire = {k: v for k, v in kwargs.items() if len(k) == 2 and not isinstance(v, list)}
      if command in ("ZA", "AA"):
        self.sent.append(assemble_command(module=module, command=command, id_=None, **wire))
      return await answer(module=module, command=command, **kwargs)

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_safe_z_is_one_command(self):
    await self.pipettes.move_to_safe_z()
    self.assertEqual(self.sent, ["C0ZA"])

  async def test_safe_z_at_a_speed_holds_it_for_the_move(self):
    await self.pipettes.move_to_safe_z(speed=50.0)
    self.assertEqual(
      self.sent,
      [f"P{i}AAzv04661" for i in "12345678"] + ["C0ZA"] + [f"P{i}AAzv11652" for i in "12345678"],
    )

  async def test_a_failed_safe_z_still_puts_back_the_speed(self):
    async def refused() -> List[float]:
      raise RuntimeError("the probe")

    self.pipettes.probe_z_max = refused  # type: ignore[method-assign]
    with self.assertRaises(RuntimeError):
      await self.pipettes.move_to_safe_z(speed=50.0)
    self.assertEqual(
      self.sent, [f"P{i}AAzv04661" for i in "12345678"] + [f"P{i}AAzv11652" for i in "12345678"]
    )

  async def test_stop_disc_moves_are_checked_before_any_is_sent(self):
    with self.assertRaises(ValueError):
      await self.pipettes.move_stop_disc_to_z_positions({0: 300.0, 3: 50.0})
    self.assertEqual(self.sent, [])

  async def test_a_failing_channel_does_not_stop_the_others(self):
    moved: List[int] = []
    move = self.pipettes.move_stop_disc_to_z_position

    async def one(channel: int, z: float, **kwargs: Any):
      if channel == 2:
        raise RuntimeError("channel 2")
      moved.append(channel)
      return await move(channel, z, **kwargs)

    self.pipettes.move_stop_disc_to_z_position = one  # type: ignore[method-assign, assignment]
    with self.assertRaises(RuntimeError):
      await self.pipettes.move_stop_disc_to_z_positions({ch: 300.0 for ch in range(8)})
    self.assertEqual(sorted(moved), [0, 1, 3, 4, 5, 6, 7])


class TestCLLDProbing(unittest.IsolatedAsyncioTestCase):
  """`C0 XL` and `Px YL` as legacy sends them, and what the probes make of the positions read."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []

    async def recorded(
      module: str, command: str, fmt: Optional[Any] = None, read_timeout: float = 0, **kwargs: Any
    ):
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]
    self._carry_tips(True)
    self.moves = unittest.mock.AsyncMock()
    self.ys = [400.0, 300.0, 200.0, 100.0, 90.0, 80.0, 70.0, 60.0][: self.pipettes.num_channels]

  def _carry_tips(self, carried: bool):
    self.pipettes.sense_tip_presence = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=[int(carried)] * self.pipettes.num_channels
    )

  def _answer_the_search_with(self, command: str, reply: str):
    """Answer `command` with the firmware error `reply` parses to; record everything."""
    recorded = self.pipettes._driver.send_command
    searched = command

    async def answering(module: str, command: str, **kwargs: Any):
      await recorded(module=module, command=command, **kwargs)
      if command == searched:
        check_fw_string_error(reply)

    self.pipettes._driver.send_command = answering  # type: ignore[assignment]

  def _stand_at_x(self, *xs: float):
    reads = unittest.mock.AsyncMock(side_effect=list(xs))
    self.pipettes.request_x_position = reads  # type: ignore[method-assign]
    self.pipettes.move_to_x_position = self.moves  # type: ignore[method-assign]

  def _stand_at_y(self, *ys: List[float]):
    reads = unittest.mock.AsyncMock(side_effect=list(ys))
    self.pipettes.request_y_positions = reads  # type: ignore[method-assign]
    self.pipettes.move_to_y_position = self.moves  # type: ignore[method-assign]

  async def test_dispensing_drive_read(self):
    reads = unittest.mock.AsyncMock(return_value={"rd": 1067})
    self.pipettes._driver.send_command = reads  # type: ignore[method-assign]
    self.assertEqual(await self.pipettes.dispensing_drive_request_uL_position(2), 50.0)
    reads.assert_awaited_once_with(module="P3", command="RD", fmt="rd#####")

  async def test_x_firmware(self):
    await self.pipettes._unchecked_fw_probe_x_using_clld(channel=4, end_position=134.0)
    self.assertEqual(self.sent, ["C0XLpn05xs01340"])

  async def test_y_firmware(self):
    await self.pipettes._unchecked_fw_probe_y_using_clld(0, 2160, 10, 216, 4, 7)
    self.assertEqual(self.sent, ["P1YLya02160gt0010gl0000yv0216yr4yw7"])

  async def test_move_y_relative_firmware(self):
    for channel, distance_increments in ((0, 43), (2, -11)):
      await self.pipettes._unchecked_fw_move_y_relative(
        channel=channel,
        distance_increments=distance_increments,
        speed_increments=216,
        acceleration_level=4,
        current_limit=7,
      )
    self.assertEqual(self.sent, ["P1YSys00043yt0yv0216yr4yw7", "P3YSys00011yt1yv0216yr4yw7"])

  async def test_x_probe_searches_backs_away_and_corrects_for_the_tip(self):
    self._stand_at_x(300.0, 250.04)
    x = await self.pipettes.probe_x_using_clld(0, "left", search_end_position=200.0)
    self.assertEqual(self.sent, ["C0XLpn01xs02000"])
    self.moves.assert_awaited_once_with(x=252.0, perform_safety_checks=False)
    self.assertEqual(x, 249.4)

  async def test_x_probe_with_no_post_detection_distance_sends_only_the_search(self):
    self._stand_at_x(300.0, 250.04)
    x = await self.pipettes.probe_x_using_clld(
      channel=0, direction="left", search_end_position=200.0, post_detection_distance=0
    )
    self.assertEqual(self.sent, ["C0XLpn01xs02000"])
    self.moves.assert_not_awaited()
    self.assertEqual(x, 249.4)

  async def test_x_probe_searches_to_the_end_of_its_reach_by_default(self):
    device = self.pipettes._driver.configuration
    assert device is not None
    high = device.instrument_size_slots * 22.5 + 125.0
    self._stand_at_x(300.0, 400.0)
    x = await self.pipettes.probe_x_using_clld(0, "right")
    self.assertEqual(self.sent, [f"C0XLpn01xs{round(high * 10):05}"])
    self.moves.assert_awaited_once_with(x=398.0, perform_safety_checks=False)
    self.assertEqual(x, 400.6)

  async def test_x_probe_refuses_an_end_behind_the_arm_or_out_of_reach(self):
    searches: List[Tuple[Literal["left", "right"], float]] = [("right", 200.0), ("left", 94.9)]
    for direction, end in searches:
      self._stand_at_x(300.0)
      with self.assertRaises(ValueError):
        await self.pipettes.probe_x_using_clld(0, direction, search_end_position=end)
    self.assertEqual(self.sent, [])

  async def test_y_probe_searches_to_the_neighbour_by_default(self):
    after = list(self.ys)
    after[1] = 250.0
    self._stand_at_y(self.ys, self.ys, after, after)
    front = 200.0 + self.pipettes._min_spacing_between(1, 2)
    y = await self.pipettes.probe_y_using_clld(1, "forward")
    end = self.pipettes.configuration.y_drive_mm_to_increments(front)
    self.assertEqual(
      self.sent,
      [f"P2YLya{end:05}gt0010gl0000yv0216yr4yw7", "P2YSys00043yt0yv0216yr4yw7", "P2AAyv5939"],
    )
    self.moves.assert_not_awaited()
    self.assertEqual(y, 249.4)

  async def test_y_probe_post_detection_move_stays_within_the_searched_path(self):
    back = 300.0 - self.pipettes._min_spacing_between(1, 2)
    after = list(self.ys)
    after[2] = 200.5
    self._stand_at_y(self.ys, self.ys, after, after)
    y = await self.pipettes.probe_y_using_clld(2, "backward")
    end = self.pipettes.configuration.y_drive_mm_to_increments(back)
    self.assertEqual(
      self.sent,
      [f"P3YLya{end:05}gt0010gl0000yv0216yr4yw7", "P3YSys00011yt1yv0216yr4yw7", "P3AAyv5939"],
    )
    self.moves.assert_not_awaited()
    self.assertEqual(y, 201.1)

  async def test_y_probe_with_no_post_detection_distance_sends_only_the_search(self):
    after = list(self.ys)
    after[1] = 250.0
    self._stand_at_y(self.ys, self.ys, after)
    y = await self.pipettes.probe_y_using_clld(
      channel=1, direction="forward", post_detection_distance=0
    )
    self.assertEqual([command[2:4] for command in self.sent], ["YL", "AA"])
    self.moves.assert_not_awaited()
    self.assertEqual(y, 249.4)

  async def test_y_probe_that_fails_still_reads_where_it_stopped_and_puts_the_default_back(self):
    after = list(self.ys)
    after[1] = 250.0
    sending = self.pipettes._driver.send_command
    # The search fails after 2 reads, the post-detection move after 3: each adds one read.
    for command, read_count in (("YL", 3), ("YS", 4)):
      self.pipettes._driver.send_command = sending  # type: ignore[method-assign]
      self._answer_the_search_with(command, f"P2{command}id0001er99")
      reads = unittest.mock.AsyncMock(side_effect=[self.ys, self.ys, after, after])
      self.pipettes.request_y_positions = reads  # type: ignore[method-assign]
      self.sent.clear()
      with self.assertRaises(STARFirmwareError):
        await self.pipettes.probe_y_using_clld(1, "forward")
      self.assertEqual(reads.await_count, read_count)
      # and the default speed is back in the drive
      self.assertEqual(self.sent[-1], "P2AAyv5939")

  async def test_y_probe_refuses_a_start_or_end_past_the_neighbour(self):
    for kwargs in ({"search_start_position": 399.0}, {"search_end_position": 150.0}):
      self._stand_at_y(self.ys)
      with self.assertRaises(ValueError):
        await self.pipettes.probe_y_using_clld(1, "forward", **kwargs)  # type: ignore[arg-type]
    self.assertEqual(self.sent, [])

  async def test_y_probe_refuses_a_drive_setting_out_of_range(self):
    for kwargs in ({"acceleration_level": 5}, {"current_limit": 8}, {"detection_edge": 1024}):
      self._stand_at_y(self.ys, self.ys)
      with self.assertRaises(ValueError):
        await self.pipettes.probe_y_using_clld(1, "forward", **kwargs)  # type: ignore[arg-type]
    self.assertEqual(self.sent, [])

  async def test_x_probe_that_finds_nothing_backs_away_and_answers_none(self):
    self._answer_the_search_with("XL", "C0XLid0001er12/00")
    self._stand_at_x(300.0, 200.0)
    self.assertIsNone(await self.pipettes.probe_x_using_clld(0, "left", search_end_position=200.0))
    self.moves.assert_awaited_once_with(x=202.0, perform_safety_checks=False)

  async def test_y_probe_that_finds_nothing_makes_its_post_detection_move_and_answers_none(self):
    for trace in (70, 73):
      self.moves.reset_mock()
      self._answer_the_search_with("YL", f"P2YLid0001er{trace}")
      self.sent.clear()
      after = list(self.ys)
      after[1] = 200.0 + self.pipettes._min_spacing_between(1, 2)
      self._stand_at_y(self.ys, self.ys, after, after)
      self.assertIsNone(await self.pipettes.probe_y_using_clld(1, "forward"))
      self.assertEqual(self.sent[-2:], ["P2YSys00043yt0yv0216yr4yw7", "P2AAyv5939"])
      self.moves.assert_not_awaited()

  async def test_any_other_error_is_raised_and_nothing_backs_away(self):
    self._answer_the_search_with("XL", "C0XLid0001er02/00")
    self._stand_at_x(300.0, 250.0)
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.probe_x_using_clld(0, "left", search_end_position=200.0)
    # A trace 70 on another channel is not this search finding nothing.
    for reply in ("P2YLid0001er99", "P3YLid0001er70"):
      self._answer_the_search_with("YL", reply)
      self._stand_at_y(self.ys, self.ys, self.ys)
      with self.assertRaises(STARFirmwareError):
        await self.pipettes.probe_y_using_clld(1, "forward")
    self.moves.assert_not_awaited()

  async def test_a_bare_channel_probes_on_its_stop_disc_only_when_allowed(self):
    self._carry_tips(False)
    self._stand_at_x(300.0, 250.0)
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_x_using_clld(0, "left", search_end_position=200.0)
    self._stand_at_y(self.ys)
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_y_using_clld(1, "forward")
    self.assertEqual(self.sent, [])

    x = await self.pipettes.probe_x_using_clld(
      0, "left", search_end_position=200.0, allow_without_tip=True
    )
    self.assertEqual(x, 250.0 - 7.0 / 2)
    after = list(self.ys)
    after[1] = 250.0
    self._stand_at_y(self.ys, self.ys, after)
    y = await self.pipettes.probe_y_using_clld(1, "forward", allow_without_tip=True)
    self.assertEqual(y, 250.0 - 7.0 / 2)

  def _mount_a_tip(self, overhang: float):
    self._carry_tips(True)
    self.pipettes.request_tip_overhang = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=overhang
    )
    self.pipettes.move_to_safe_z = self.moves  # type: ignore[method-assign]

  def _model_no_tip(self):
    """The model holds no tip, so a pressure search takes the tip for one without a filter."""
    self.pipettes.get_mounted_tip = unittest.mock.Mock(  # type: ignore[method-assign]
      return_value=None
    )

  def _answer_the_heights_with(self, reply: Any):
    """Record everything, and answer every command with `reply`."""
    recorded = self.pipettes._driver.send_command

    async def answering(module: str, command: str, **kwargs: Any):
      await recorded(module=module, command=command, **kwargs)
      return reply

    self.pipettes._driver.send_command = answering  # type: ignore[assignment]

  async def test_z_firmware(self):
    await self.pipettes._unchecked_fw_probe_z_using_clld(0, 9320, 31200, 932, 75, 10, 2, 1, 186)
    self.assertEqual(self.sent, ["P1ZLzh09320zc31200zl00932zr075gt0010gl0002zj1zi0186"])

  async def test_z_probe_searches_from_the_top_on_the_stop_disc_and_reads_the_height(self):
    self._mount_a_tip(51.9)
    self._answer_the_heights_with({"lh": [1234] * self.pipettes.num_channels})
    z = await self.pipettes.probe_z_using_clld(1)
    end = self.pipettes.configuration.z_range_increments[0]  # the drive's floor, on the stop disc
    self.assertEqual(self.sent, [f"P2ZLzh{end:05}zc31200zl00932zr075gt0010gl0002zj1zi0186", "C0RL"])
    self.assertEqual(z, 123.4)
    self.moves.assert_not_awaited()

  async def test_z_probe_window_is_in_tip_bottom_heights_and_sent_on_the_stop_disc(self):
    self._mount_a_tip(51.9)
    self._answer_the_heights_with({"lh": [1234] * self.pipettes.num_channels})
    await self.pipettes.probe_z_using_clld(
      2,
      search_start_position=250.0,
      search_end_position=150.0,
      move_to_safe_z_position_after=True,
    )
    c = self.pipettes.configuration
    start, end = c.z_drive_mm_to_increments(301.9), c.z_drive_mm_to_increments(201.9)
    self.assertEqual(
      self.sent, [f"P3ZLzh{end:05}zc{start:05}zl00932zr075gt0010gl0002zj1zi0186", "C0RL"]
    )
    self.moves.assert_awaited_once()

  async def test_z_probe_refuses_a_window_or_a_setting_out_of_range(self):
    self._mount_a_tip(51.9)
    for kwargs in (
      {"search_end_position": 40.0},
      {"search_start_position": 300.0},
      {"search_start_position": 150.0, "search_end_position": 200.0},
      {"detection_drop": 1024},
      {"post_detection_distance": 110.0},
      {"post_detection_trajectory": 2},
    ):
      with self.assertRaises(ValueError):
        await self.pipettes.probe_z_using_clld(0, **kwargs)  # type: ignore[arg-type]
    self.assertEqual(self.sent, [])
    self.moves.assert_not_awaited()

  async def test_z_probe_goes_to_safe_z_on_a_firmware_error(self):
    self._mount_a_tip(51.9)

    async def failing(module: str, command: str, **kwargs: Any):
      raise STARFirmwareError(errors={}, raw_response="")

    self.pipettes._driver.send_command = failing  # type: ignore[assignment]
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.probe_z_using_clld(0)
    self.moves.assert_awaited_once()

  async def test_z_probe_that_finds_nothing_goes_to_safe_z_and_answers_none(self):
    self._mount_a_tip(51.9)
    self._answer_the_search_with("ZL", "P2ZLid0001er70")
    self.assertIsNone(await self.pipettes.probe_z_using_clld(1))
    self.moves.assert_awaited_once()
    self.assertNotIn("C0RL", self.sent)

  async def test_z_probe_raises_any_other_channel_error(self):
    self._mount_a_tip(51.9)
    self._answer_the_search_with("ZL", "P2ZLid0001er99")
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.probe_z_using_clld(1)
    self.moves.assert_awaited_once()

  async def test_z_probe_refuses_a_channel_without_a_tip(self):
    self._carry_tips(False)
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_z_using_clld(0)
    self.assertEqual(self.sent, [])

  async def test_a_bare_channel_z_probes_on_its_stop_disc_when_allowed(self):
    self._carry_tips(False)
    self.pipettes.move_to_safe_z = self.moves  # type: ignore[method-assign]
    c = self.pipettes.configuration
    self._answer_the_heights_with({"rh": c.z_drive_mm_to_increments(234.74)})
    z = await self.pipettes.probe_z_using_clld(1, allow_without_tip=True)
    # No overhang: the window is the drive's own, floor to top, and the height the stop disc's,
    # from the channel: the master's `C0 RL` can still subtract a tool put back since.
    floor, top = c.z_range_increments
    self.assertEqual(
      self.sent, [f"P2ZLzh{floor:05}zc{top:05}zl00932zr075gt0010gl0002zj1zi0186", "P2RH"]
    )
    assert z is not None
    self.assertAlmostEqual(z, 234.74, delta=0.01)

  async def test_plld_firmware(self):
    self._answer_the_heights_with({"if": [22964, 0]})
    found = await self.pipettes._unchecked_fw_probe_z_using_plld(
      1,
      9320,
      31200,
      186,
      1,
      True,
      10,
      2,
      30,
      10,
      False,
      466,
      0,
      30,
      30,
      30,
      932,
      0,
      0,
      11186,
      932,
      75,
      3,
      1829,
      73,
      5303,
      3,
    )
    self.assertEqual(
      self.sent,
      [
        "P2ZEzh09320zc31200zi0186zj1gf1gt0010gl0002gu0030gn0010gm0gz0466cj0co0030cp0030cq0030"
        "cl00932cc0cd00000zv11186zl00932zr075zw3dl01829dr073dv05303dw3"
      ],
    )
    self.assertEqual(found, [22964, 0])

  async def test_pressure_probe_searches_from_the_top_and_answers_the_tip_bottom(self):
    self._mount_a_tip(51.9)
    self._answer_the_heights_with({"if": [22964, 0]})
    self._model_no_tip()
    heights = await self.pipettes.probe_z_using_plld(1, search_speed=5.0)
    end = self.pipettes.configuration.z_range_increments[0]  # the drive's floor, on the stop disc
    self.assertEqual(
      self.sent,
      [
        f"P2ZEzh{end:05}zc31200zi0186zj1gf0gt0010gl0002gu0030gn0010gm0gz0466cj0co0030cp0030"
        "cq0030cl00932cc0cd00000zv11186zl00466zr075zw3dl01829dr073dv05303dw3"
      ],
    )
    stop_disc = self.pipettes.configuration.z_drive_increments_to_mm(22964)
    self.assertEqual(heights, [round(stop_disc - 51.9, 2)])
    self.moves.assert_not_awaited()

  async def test_pressure_probe_in_foam_mode_answers_the_foam_and_then_the_liquid(self):
    self._mount_a_tip(51.9)
    self._answer_the_heights_with({"if": [22964, 20000]})
    self.pipettes.get_mounted_tip = unittest.mock.Mock(  # type: ignore[method-assign]
      return_value=unittest.mock.Mock(has_filter=True)
    )
    heights = await self.pipettes.probe_z_using_plld(
      2,
      search_start_position=250.0,
      search_end_position=150.0,
      pressure_mode=Pipettes.PressureLLDMode.FOAM,
      dispense_back_volume=10.0,
      move_to_safe_z_position_after=True,
    )
    c = self.pipettes.configuration
    start, end = c.z_drive_mm_to_increments(301.9), c.z_drive_mm_to_increments(201.9)
    back = c.dispensing_drive_uL_to_increments(10.0)
    self.assertEqual(
      self.sent,
      [
        f"P3ZEzh{end:05}zc{start:05}zi0186zj1gf1gt0010gl0002gu0030gn0010gm0gz0466cj1co0030cp0030"
        f"cq0030cl00932cc1cd{back:05}zv11186zl00932zr075zw3dl01829dr073dv05303dw3"
      ],
    )
    self.assertEqual(
      heights,
      [round(c.z_drive_increments_to_mm(i) - 51.9, 2) for i in (22964, 20000)],
    )
    self.moves.assert_awaited_once()

  async def test_pressure_probe_refuses_a_setting_out_of_range_before_anything_is_sent(self):
    self._mount_a_tip(51.9)
    self._model_no_tip()
    for kwargs in (
      {"search_end_position": 40.0},
      {"foam_ad_values": 5000},
      {"dispensing_current_limit": 8},
      {"z_current_limit": 8},
      {"max_delta_plld_clld": 110.0},
      {"dispense_back_volume": 1300.0},
      {"post_detection_trajectory": 2},
    ):
      with self.assertRaises(ValueError):
        await self.pipettes.probe_z_using_plld(0, **kwargs)  # type: ignore[arg-type]
    self.assertEqual(self.sent, [])
    self.moves.assert_not_awaited()

  async def test_pressure_probe_that_finds_nothing_goes_to_safe_z_and_answers_none(self):
    self._mount_a_tip(51.9)
    self._model_no_tip()
    self._answer_the_search_with("ZE", "P2ZEid0001er70")
    self.assertIsNone(await self.pipettes.probe_z_using_plld(1))
    self.moves.assert_awaited_once()

  async def test_pressure_probe_raises_any_other_channel_error_after_safe_z(self):
    self._mount_a_tip(51.9)
    self._model_no_tip()
    self._answer_the_search_with("ZE", "P2ZEid0001er99")
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.probe_z_using_plld(1)
    self.moves.assert_awaited_once()

  async def test_pressure_probe_refuses_a_channel_without_a_tip(self):
    self._carry_tips(False)
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_z_using_plld(0)
    self.assertEqual(self.sent, [])


class TestZTouchFirmware(unittest.IsolatedAsyncioTestCase):
  """`Px ZH` as it goes on the wire, byte for byte as legacy sends it."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []

    async def recorded(module: str, command: str, fmt: Optional[Any] = None, **kwargs: Any):
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
      return {"rz": 20000}

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_legacys_defaults(self):
    rz = await self.pipettes._unchecked_fw_probe_z_using_ztouch(
      7, 31200, 9320, 932, 11652, 75, 1, 0
    )
    self.assertEqual(self.sent, ["P8ZHzb31200za09320zv11652zr075zu00932cg001cf000"])
    self.assertEqual(rz, 20000)

  async def test_a_window_a_speed_and_a_push_force(self):
    await self.pipettes._unchecked_fw_probe_z_using_ztouch(0, 28142, 13983, 466, 11652, 75, 1, 10)
    self.assertEqual(self.sent, ["P1ZHzb28142za13983zv11652zr075zu00466cg001cf010"])


class TestZTouchProbing(unittest.IsolatedAsyncioTestCase):
  """The z-touch probe: `Px ZH` on the stop disc, the tip bottom answered, then a back-off."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []
    self.rz = 20000

    async def recorded(module: str, command: str, fmt: Optional[Any] = None, **kwargs: Any):
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
      return {"rz": self.rz}

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]
    self.pipettes.sense_tip_presence = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=[1] * self.pipettes.num_channels
    )
    self.pipettes.request_tip_overhang = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=51.9
    )
    self.recorded_z = unittest.mock.AsyncMock()
    self.back_off = unittest.mock.AsyncMock()
    self.safe_z = unittest.mock.AsyncMock()
    self.pipettes._record_where_they_stopped = self.recorded_z  # type: ignore[method-assign]
    self.pipettes.move_stop_disc_to_z_position = self.back_off  # type: ignore[method-assign]
    self.pipettes.move_to_safe_z = self.safe_z  # type: ignore[method-assign]

  async def test_it_searches_from_the_top_to_the_floor_and_answers_the_tip_bottom(self):
    touched = await self.pipettes.probe_z_using_ztouch(0)
    self.assertEqual(self.sent, ["P1ZHzb31200za09320zv11652zr075zu00932cg001cf000"])
    stop_disc = self.pipettes.configuration.z_drive_increments_to_mm(20000)
    self.assertEqual(touched, round(stop_disc - 51.9, 2))
    self.recorded_z.assert_awaited_once_with("z")
    self.back_off.assert_awaited_once_with(0, round(stop_disc + 2.0, 2))
    self.safe_z.assert_not_awaited()

  async def test_a_window_is_given_in_tip_bottom_heights_and_sent_on_the_stop_disc(self):
    await self.pipettes.probe_z_using_ztouch(
      2, search_start_position=250.0, search_end_position=150.0, post_detection_distance=0
    )
    c = self.pipettes.configuration
    start, end = c.z_drive_mm_to_increments(301.9), c.z_drive_mm_to_increments(201.9)
    self.assertEqual(self.sent, [f"P3ZHzb{start:05}za{end:05}zv11652zr075zu00932cg001cf000"])
    self.back_off.assert_not_awaited()

  async def test_safe_z_afterwards_instead_of_a_back_off(self):
    await self.pipettes.probe_z_using_ztouch(0, move_to_safe_z_position_after=True)
    self.safe_z.assert_awaited_once()
    self.back_off.assert_not_awaited()

  async def test_reaching_the_end_is_none(self):
    # The drive lands a few hundredths off the end it ran to.
    self.rz = self.pipettes.configuration.z_drive_mm_to_increments(100.05)
    self.assertIsNone(await self.pipettes.probe_z_using_ztouch(0))
    self.back_off.assert_awaited_once()

  def _answer_with_recorded_replies(self, ztouch_reply: str, position_reply: str) -> None:
    """Answer `Px ZH` and `Px RZ` with the replies a device gave."""

    async def recorded(module: str, command: str, fmt: str = "", **kwargs: Any):
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
      reply = ztouch_reply if command == "ZH" else position_reply
      check_fw_string_error(reply)
      return parse_fw_string(reply, fmt)

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def _touch_over_an_empty_site(self, end: float, **kwargs: Any) -> Optional[float]:
    """Channel 7's z-touch over an empty NTR carrier site, from stop disc 277.0 mm to `end`."""
    return await self.pipettes.probe_z_using_ztouch(
      7,
      search_start_position=round(277.0 - 51.9, 2),
      search_end_position=round(end - 51.9, 2),
      **kwargs,
    )

  async def test_a_search_that_stopped_just_above_its_end_met_nothing(self):
    self._answer_with_recorded_replies("P8ZHid0317er00rz+15046", "P8RZid0325rz+14946 +15046")
    self.assertIsNone(await self._touch_over_an_empty_site(161.0, search_speed=15.0))
    self.assertEqual(self.sent, ["P8ZHzb25821za15008zv11652zr075zu01398cg001cf000"])

  async def test_error_63_with_the_channel_at_the_end_met_nothing(self):
    # 1.06, 0.14 and 0.13 mm past the end.
    search_to_171 = {"search_speed": 20.0, "acceleration": 200.0, "detection_limiter_pwm": 5}
    for end, kwargs, ztouch, position in (
      (161.0, {"search_speed": 15.0}, "P8ZHid0442er63rz+00000", "P8RZid0450rz+14909 +14914"),
      (171.0, search_to_171, "P8ZHid0565er63rz+00000", "P8RZid0573rz+15927 +15927"),
      (171.0, search_to_171, "P8ZHid0472er63rz+00000", "P8RZid0480rz+15928 +15928"),
    ):
      self.sent.clear()
      self.back_off.reset_mock()
      self._answer_with_recorded_replies(ztouch, position)
      self.assertIsNone(await self._touch_over_an_empty_site(end, **kwargs))
      # Where it stands is read before anything moves; the back-off starts from there.
      self.assertEqual([command[:4] for command in self.sent], ["P8ZH", "P8RZ"])
      read = self.pipettes.configuration.z_drive_increments_to_mm(
        parse_fw_string(position, "rz######")["rz"]
      )
      self.back_off.assert_awaited_once_with(7, round(read + 2.0, 2))
    self.assertEqual(self.sent[0], "P8ZHzb25821za15940zv11652zr019zu01864cg005cf000")
    self.safe_z.assert_not_awaited()

  async def test_error_63_with_the_channel_above_the_end_is_raised(self):
    # The channel stands 2.41 mm above the end: it stopped mid-search.
    self._answer_with_recorded_replies("P8ZHid0442er63rz+00000", "P8RZid0327rz+15233 +15233")
    with self.assertRaises(STARFirmwareError):
      await self._touch_over_an_empty_site(161.0, search_speed=15.0)
    self.safe_z.assert_awaited_once()

  async def test_a_50_uL_tip_under_a_z_touch_is_a_warning(self):
    from pylabrobot.resources.hamilton.tip_creators import hamilton_tip_50uL

    self.pipettes.get_mounted_tip = unittest.mock.Mock(  # type: ignore[method-assign]
      return_value=hamilton_tip_50uL("soft")
    )
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes.probe_z_using_ztouch(2)
    self.assertEqual(len(logs.output), 1)
    self.assertIn("channels [2] carry 50 uL tips, which bend", logs.output[0])

  async def test_old_firmware_and_a_bare_channel_are_refused_before_anything_is_sent(self):
    recorded = self.pipettes.configuration.channels[0].firmware_version
    self.pipettes.configuration.channels[0].firmware_version = "4.0S 2012-04-25"
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_z_using_ztouch(0)
    self.pipettes.configuration.channels[0].firmware_version = recorded
    self.pipettes.sense_tip_presence = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=[0] * self.pipettes.num_channels
    )
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_z_using_ztouch(0)
    self.assertEqual(self.sent, [])

  async def test_an_argument_out_of_range_is_refused_before_anything_is_sent(self):
    for kwargs in (
      {"search_speed": 999.0},
      {"search_end_position": 40.0},
      {"search_start_position": 150.0, "search_end_position": 200.0},
      {"detection_limiter_pwm": 126},
      {"push_force_pwm": -1},
    ):
      with self.assertRaises(ValueError):
        await self.pipettes.probe_z_using_ztouch(0, **kwargs)  # type: ignore[arg-type]
    self.assertEqual(self.sent, [])
    self.recorded_z.assert_not_awaited()
    self.back_off.assert_not_awaited()

  async def test_a_firmware_error_goes_to_safe_z(self):
    async def failing(module: str, command: str, **kwargs: Any):
      raise STARFirmwareError(errors={}, raw_response="")

    self.pipettes._driver.send_command = failing  # type: ignore[assignment]
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.probe_z_using_ztouch(0)
    self.safe_z.assert_awaited_once()
    self.recorded_z.assert_awaited_once()


class TestLiquidProbingInSimulation(unittest.IsolatedAsyncioTestCase):
  """The simulator answers the Z searches from the model, through the real path.

  A tip on channel 0 and an Azenta plate with water in A1 and none in D1. The liquid comes from
  the trackers and a touch stops on the cavity bottom. The plate knows volume from height only,
  so the simulator inverts it.
  """

  async def asyncSetUp(self):
    from pylabrobot.resources import set_volume_tracking
    from pylabrobot.resources.azenta.plates import azenta_96_wellplate_200uL_Vb_4titudeframestar
    from pylabrobot.resources.hamilton import PLT_CAR_L5AC_A00, hamilton_tip_300uL
    from pylabrobot.resources.n_channel_pipettes import TipMountingShaft

    set_volume_tracking(True)
    self.addCleanup(set_volume_tracking, False)
    self.deck = STARDeck()
    plates = PLT_CAR_L5AC_A00(name="plates")
    plates[0] = self.plate = azenta_96_wellplate_200uL_Vb_4titudeframestar(name="plate")
    self.deck.assign_child_resource(plates, track=30)
    self.driver = STARSimulationDriver(deck=self.deck, declared_configuration_json=RECORDING_STAR)
    await self.driver.setup()
    assert self.driver.pipettes is not None
    self.pipettes = self.driver.pipettes
    self.a1, self.d1 = self.plate.get_well("A1"), self.plate.get_well("D1")
    self.a1.tracker.set_volume(150.0)
    shaft = next(
      child for child in self.pipettes.resources[0].children if isinstance(child, TipMountingShaft)
    )
    shaft.mount_tip(hamilton_tip_300uL(name="tip"))

  async def asyncTearDown(self):
    await self.driver.stop()

  async def test_the_pistons_stand_where_the_simulator_has_them(self):
    # Initialization read them once already.
    self.assertEqual(self.pipettes.piston_positions, [0.0] * 8)
    self.assertEqual(await self.pipettes.dispensing_drives_request_uL_positions(), [0.0] * 8)
    self.driver.dispensing_drive_uL[0] = 50.0
    self.driver.dispensing_drive_uL[1] = 20.0
    self.assertEqual(await self.pipettes.dispensing_drive_request_uL_position(0), 50.0)
    self.assertEqual(self.pipettes.piston_positions[0], 50.0)
    # Asking for some channels answers None for the others and leaves their record alone.
    self.pipettes.piston_positions[0] = 99.0
    self.assertEqual(
      await self.pipettes.dispensing_drives_request_uL_positions([1, 3]),
      [None, 20.0, None, 0.0, None, None, None, None],
    )
    self.assertEqual(self.pipettes.piston_positions[:2], [99.0, 20.0])

  def _surface(self, well) -> float:
    """Where the tracker's water stands in `well`, in mm on the deck, by the well's own model."""
    volume = well.tracker.get_used_volume()
    low, high = 0.0, well.get_size_z()
    for _ in range(40):
      mid = (low + high) / 2
      low, high = (mid, high) if well.compute_volume_from_height(mid) < volume else (low, mid)
    return round(float(well.get_location_wrt(self.deck, "c", "c", "cavity_bottom").z) + low, 2)

  async def _over(self, well) -> float:
    """Put channel 0 over `well`; the well's cavity bottom height, in mm."""
    centre = well.get_location_wrt(self.deck, "c", "c", "cavity_bottom")
    await self.pipettes.move_to_x_position(centre.x)
    await self.pipettes.move_to_y_position(0, centre.y, make_space=True)
    return float(centre.z)

  async def test_the_clld_probe_finds_the_water_under_the_tip(self):
    floor = await self._over(self.a1)
    found = await self.pipettes.probe_z_using_clld(0, search_end_position=floor)
    assert found is not None
    self.assertAlmostEqual(found, self._surface(self.a1), delta=0.1)
    self.assertAlmostEqual((await self.pipettes.request_last_lld_z_positions())[0], found)

  async def test_a_clld_miss_answers_none_zeroes_the_latch_and_comes_up(self):
    floor = await self._over(self.d1)
    self.assertIsNone(await self.pipettes.probe_z_using_clld(0, search_end_position=floor))
    self.assertEqual((await self.pipettes.request_last_lld_z_positions())[0], 0.0)
    top = self.pipettes.configuration.z_range[1]
    self.assertEqual((await self.pipettes.request_stop_disc_z_positions())[0], top)

  async def test_the_pressure_probe_finds_what_the_clld_probe_finds(self):
    floor = await self._over(self.a1)
    capacitive = await self.pipettes.probe_z_using_clld(0, search_end_position=floor)
    pressure = await self.pipettes.probe_z_using_plld(0, search_end_position=floor)
    assert capacitive is not None and pressure is not None
    self.assertEqual(len(pressure), 1)
    self.assertAlmostEqual(pressure[0], capacitive, delta=0.1)

  async def test_a_pressure_miss_answers_none_and_comes_up(self):
    floor = await self._over(self.d1)
    self.assertIsNone(await self.pipettes.probe_z_using_plld(0, search_end_position=floor))
    top = self.pipettes.configuration.z_range[1]
    self.assertEqual((await self.pipettes.request_stop_disc_z_positions())[0], top)

  async def test_the_ztouch_probe_stops_on_the_floor_of_the_well(self):
    floor = await self._over(self.d1)
    touched = await self.pipettes.probe_z_using_ztouch(0)
    assert touched is not None
    self.assertAlmostEqual(touched, floor, delta=0.1)
    stop_disc = (await self.pipettes.request_stop_disc_z_positions())[0]
    overhang = await self.pipettes.request_tip_overhang(0)
    self.assertAlmostEqual(stop_disc, touched + overhang + 2.0, delta=0.1)

  async def test_a_ztouch_over_nothing_runs_to_the_end_and_answers_none(self):
    await self._over(self.d1)
    await self.pipettes.move_to_x_position(200.0)
    self.assertIsNone(await self.pipettes.probe_z_using_ztouch(0))


class TestZTouchOnSolidsInSimulation(unittest.IsolatedAsyncioTestCase):
  """A simulated touch stops on the highest surface under the tip, as a device's does.

  A tip on channel 0 over an NTR carrier: site 0 empty, site 1 an empty rack, site 2 a stack of
  three nested empty racks.
  """

  async def asyncSetUp(self):
    from pylabrobot.resources import ResourceStack
    from pylabrobot.resources.hamilton import (
      hamilton_96_tiprack_300uL_NTR,
      hamilton_tip_300uL,
      hamilton_tip_carrier_L5_ntr_a00,
    )
    from pylabrobot.resources.n_channel_pipettes import TipMountingShaft

    self.deck = STARDeck()
    self.carrier = hamilton_tip_carrier_L5_ntr_a00(name="ntr_carrier")
    self.deck.assign_child_resource(self.carrier, track=30)
    self.rack = hamilton_96_tiprack_300uL_NTR(name="rack", with_tips=False)
    self.carrier[1] = self.rack
    self.stack = ResourceStack(name="stack", direction="z")
    for index in range(3):
      self.stack.assign_child_resource(
        resource=hamilton_96_tiprack_300uL_NTR(name=f"nested_{index}", with_tips=False)
      )
    self.carrier[2] = self.stack
    self.driver = STARSimulationDriver(deck=self.deck, declared_configuration_json=RECORDING_STAR)
    await self.driver.setup()
    assert self.driver.pipettes is not None
    self.pipettes = self.driver.pipettes
    shaft = next(
      child for child in self.pipettes.resources[0].children if isinstance(child, TipMountingShaft)
    )
    shaft.mount_tip(hamilton_tip_300uL(name="tip"))

  async def asyncTearDown(self):
    await self.driver.stop()

  async def _touch_over_centre_of(
    self, resource, search_start_position: Optional[float] = None
  ) -> Optional[float]:
    """Put channel 0 over `resource`'s centre and touch down, from the top of its range if None."""
    centre = resource.get_location_wrt(self.deck, x="c", y="c", z="t")
    await self.pipettes.move_to_x_position(x=centre.x)
    await self.pipettes.move_to_y_position(channel=0, y=centre.y, make_space=True)
    return await self.pipettes.probe_z_using_ztouch(
      channel=0, search_start_position=search_start_position
    )

  async def test_an_empty_site_is_touched_on_its_surface(self):
    site = self.carrier.sites[0]
    touched = await self._touch_over_centre_of(resource=site)
    assert touched is not None
    self.assertAlmostEqual(touched, site.get_location_wrt(self.deck).z, delta=0.1)

  async def test_an_empty_rack_is_touched_on_its_top(self):
    touched = await self._touch_over_centre_of(resource=self.rack)
    assert touched is not None
    self.assertAlmostEqual(touched, self.rack.get_location_wrt(self.deck, z="t").z, delta=0.1)

  async def test_a_stack_of_nested_racks_is_touched_on_the_top_rack(self):
    top_rack = self.stack.get_top_item()
    touched = await self._touch_over_centre_of(resource=self.stack)
    assert touched is not None
    self.assertAlmostEqual(touched, top_rack.get_location_wrt(self.deck, z="t").z, delta=0.1)

  async def test_a_search_starting_inside_a_rack_meets_nothing_of_it(self):
    top = self.rack.get_location_wrt(self.deck, z="t").z
    touched = await self._touch_over_centre_of(resource=self.rack, search_start_position=top - 5.0)
    self.assertIsNone(touched)


class TestLiquidHeightProbing(unittest.IsolatedAsyncioTestCase):
  """Containers are batched, every batch searched at once, and the heights read in one `C0 RL`.

  The moves are mocked away: what is checked is the searches sent, what the heights come out as,
  and that the channels come up when they must.
  """

  async def asyncSetUp(self):
    deck = STARDeck()
    self.plate = cor_axy_96_wellplate_500uL_Ub("plate")
    deck.assign_child_resource(self.plate, location=Coordinate(400, 100, 100))
    self.driver = STARSimulationDriver(deck=deck, declared_configuration_json=RECORDING_STAR)
    await self.driver.setup()
    assert self.driver.pipettes is not None
    self.pipettes = self.driver.pipettes
    self.deck = deck
    self.sent: List[str] = []
    self.lh = [1100] * self.pipettes.num_channels
    # Where a z-touch stops, in stop disc increments; a list gives one reply per search.
    self.rz: Union[int, List[int]] = 22300
    self.fail_with: dict = {}  # module -> list of error strings, one per search, in order

    async def answering(
      module: str, command: str, fmt: Optional[Any] = None, read_timeout: float = 0, **kwargs: Any
    ):
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
      if command in ("ZL", "ZE", "ZH") and self.fail_with.get(module):
        reply = self.fail_with[module].pop(0)
        if reply is not None:
          check_fw_string_error(reply)
      if command == "RL":
        return {"lh": list(self.lh)}
      if command == "ZE":
        return {"if": [12345, 0]}
      if command == "ZH":
        return {"rz": self.rz.pop(0) if isinstance(self.rz, list) else self.rz}
      return None

    self.pipettes._driver.send_command = answering  # type: ignore[assignment]
    n = self.pipettes.num_channels
    self.pipettes.sense_tip_presence = unittest.mock.AsyncMock(return_value=[1] * n)  # type: ignore[method-assign]
    self.pipettes._unchecked_fw_request_lowest_z_positions = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=[282.8] * n
    )
    self.pipettes.request_stop_disc_z_position = unittest.mock.AsyncMock(return_value=334.7)  # type: ignore[method-assign]
    self.safe_z = unittest.mock.AsyncMock()
    self.xy = unittest.mock.AsyncMock()
    self.stop_discs = unittest.mock.AsyncMock()
    self.tool_bottoms = unittest.mock.AsyncMock()
    self.pipettes.move_to_safe_z = self.safe_z  # type: ignore[method-assign]
    self.pipettes.move_to_xy_positions = self.xy  # type: ignore[method-assign]
    self.pipettes.move_stop_disc_to_z_positions = self.stop_discs  # type: ignore[method-assign]
    self.pipettes.move_tool_bottom_to_z_positions = self.tool_bottoms  # type: ignore[method-assign]

  async def asyncTearDown(self):
    await self.driver.stop()

  def _wells(self, *names: str):
    return [self.plate.get_well(name) for name in names]

  def _window(self, well) -> Tuple[int, int]:
    """The stop disc increments a search of `well` runs between, with a 51.9 mm overhang: from
    5 mm above the top to 1 mm below the cavity bottom."""
    c = self.pipettes.configuration
    bottom = well.get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    top = well.get_location_wrt(self.deck, "c", "c", "t").z
    return (
      c.z_drive_mm_to_increments(round(bottom - 1.0 + 51.9, 2)),
      c.z_drive_mm_to_increments(round(top + 51.9 + 5.0, 2)),
    )

  async def test_one_column_is_searched_at_once_and_read_in_one_go(self):
    wells = self._wells("A1", "B1", "C1", "D1")
    heights = await self.pipettes.probe_liquid_heights(wells)

    end, start = self._window(wells[0])
    self.assertEqual(
      self.sent,
      [
        f"P{channel + 1}ZLzh{end:05}zc{start:05}zl00932zr075gt0010gl0002zj1zi0000"
        for channel in range(4)
      ]
      + ["C0RL"],
    )
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    self.assertEqual(heights, [round(110.0 - bottom, 2)] * 4)
    self.xy.assert_awaited_once()
    assert self.xy.await_args is not None
    x, ys = self.xy.await_args.args
    self.assertAlmostEqual(x, wells[0].get_location_wrt(self.deck, "c", "c", "b").x)
    self.assertEqual(sorted(ys)[:4], [0, 1, 2, 3])
    self.assertEqual(self.safe_z.await_count, 2, "up before the first batch and at the end")

  async def test_two_columns_are_two_batches_with_safe_z_between(self):
    # A search leaves its channel down and, as with the real driver, nothing records it: the model
    # still has the channel up, and the lift before the next column must not trust it.
    order: List[str] = []
    self.safe_z.side_effect = lambda *args, **kwargs: order.append("safe_z")
    self.xy.side_effect = lambda *args, **kwargs: order.append("xy")
    await self.pipettes.probe_liquid_heights(self._wells("A1", "A2"))
    self.assertEqual([c[:4] for c in self.sent], ["P1ZL", "C0RL", "P2ZL", "C0RL"])
    self.assertEqual(order, ["safe_z", "xy", "safe_z", "xy", "safe_z"], "up before each column")

  async def test_a_search_leaves_the_model_where_the_channels_stopped(self):
    # From what the device answered, with no read: the surface found plus the overhang, or the
    # window's end for a channel that found nothing. Not still up at the start of the search.
    self.fail_with["P2"] = ["P2ZLid0001er70"]
    wells = self._wells("A1", "B1")
    await self.pipettes.probe_liquid_heights(wells)
    overhang = 334.7 - 282.8
    found, nothing = (self.pipettes.get_reference_point_location(ch) for ch in (0, 1))
    assert found is not None and nothing is not None
    self.assertAlmostEqual(found.z, 110.0 + overhang)
    bottom = wells[1].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    self.assertAlmostEqual(nothing.z, bottom - 1.0 + overhang, places=1)

  async def test_a_traverse_height_raises_the_low_channels_instead_of_safe_z(self):
    self.pipettes._traverse_raise_targets = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value={0: 300.0}
    )
    await self.pipettes.probe_liquid_heights(
      self._wells("A1", "A2"),
      minimum_traverse_height_start=250.0,
      minimum_traverse_height_during=250.0,
      minimum_traverse_height_end=200.0,
    )
    self.assertEqual(self.stop_discs.await_count, 2, "before the first batch and between")
    self.tool_bottoms.assert_awaited_once_with({0: 200.0, 1: 200.0})
    self.safe_z.assert_not_awaited()

  async def test_a_channel_that_finds_nothing_stands_at_zero_and_the_rest_are_read(self):
    self.fail_with["P2"] = ["P2ZLid0001er70"]
    heights = await self.pipettes.probe_liquid_heights(self._wells("A1", "B1"))
    self.assertEqual(heights[1], 0.0)
    self.assertGreater(heights[0], 0.0)
    self.assertIn("C0RL", self.sent)

  async def test_a_container_where_nothing_was_found_holds_0_uL(self):
    # A trough's data can start above its floor; nothing found is no liquid, not a height to look
    # up in it.
    self.fail_with["P2"] = ["P2ZLid0001er70"]
    wells = self._wells("A1", "B1")

    def starts_above_the_floor(height: float) -> float:
      if height < 1.0:
        raise ValueError(f"x={height} below range 1.0-40.0")
      return height * 10

    for well in wells:
      well._compute_volume_from_height = starts_above_the_floor  # type: ignore[method-assign]
      well._compute_height_from_volume = lambda volume: volume / 10  # type: ignore[method-assign]
    volumes = await self.pipettes.probe_liquid_volumes(wells)
    self.assertEqual(volumes[1], 0.0)
    self.assertGreater(volumes[0], 0.0)

  async def test_a_dual_search_that_finds_nothing_stands_at_zero_too(self):
    self.fail_with["P1"] = ["P1ZLid0001er73"]
    self.assertEqual(await self.pipettes.probe_liquid_heights(self._wells("A1")), [0.0])

  async def test_found_in_one_round_but_not_the_other_raises_and_comes_up(self):
    self.fail_with["P2"] = ["P2ZLid0001er70", None]
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_liquid_heights(self._wells("A1", "B1"), n_replicates=2)
    self.assertEqual(self.sent.count("C0RL"), 2)
    self.assertEqual(self.safe_z.await_count, 2, "up before the first batch and after the failure")

  async def test_replicates_are_averaged(self):
    self.lh = [1100] * self.pipettes.num_channels
    calls = {"n": 0}
    original = self.pipettes._driver.send_command

    async def varying(module: str, command: str, **kwargs: Any):
      result = await original(module=module, command=command, **kwargs)
      if command == "RL":
        calls["n"] += 1
        result["lh"] = [1100 + 10 * calls["n"]] * self.pipettes.num_channels
      return result

    self.pipettes._driver.send_command = varying  # type: ignore[assignment]
    wells = self._wells("A1")
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    heights = await self.pipettes.probe_liquid_heights(wells, n_replicates=3)
    self.assertEqual(heights, [round(112.0 - bottom, 2)])

  async def test_a_surface_above_the_top_raises_naming_every_channel_and_comes_up(self):
    # Sensors that trigger as the search begins answer a height above the wells searched.
    wells = self._wells("A1", "B1", "C1")
    top = wells[0].get_location_wrt(self.deck, "c", "c", "t").z
    surface = round(top + 3.0, 1)
    self.lh[0] = self.lh[1] = round(surface * 10)
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.probe_liquid_heights(wells)
    message = str(refused.exception)
    self.assertIn("cannot be a liquid surface", message)
    self.assertIn(f"channel 0 in {wells[0].name}: {surface:.1f} mm", message)
    self.assertIn(f"channel 1 in {wells[1].name}", message)
    self.assertIn(f"its top is at {top:.2f} mm", message)
    self.assertNotIn("channel 2", message)
    self.assertEqual(self.safe_z.await_count, 2, "up before the first batch and after the failure")

  async def test_a_surface_above_the_top_in_one_round_is_not_averaged_away(self):
    wells = self._wells("A1")
    top = wells[0].get_location_wrt(self.deck, "c", "c", "t").z
    n = self.pipettes.num_channels
    reads = [[1100] * n, [round((top + 3.0) * 10)] * n]
    original = self.pipettes._driver.send_command

    async def varying(module: str, command: str, **kwargs: Any):
      result = await original(module=module, command=command, **kwargs)
      if command == "RL":
        result["lh"] = reads.pop(0)
      return result

    self.pipettes._driver.send_command = varying  # type: ignore[assignment]
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.probe_liquid_heights(wells, n_replicates=3)
    self.assertIn("cannot be a liquid surface", str(refused.exception))
    self.assertEqual(self.sent.count("C0RL"), 2, "the third round is not searched")

  async def test_a_surface_up_to_a_seating_error_above_the_top_is_liquid(self):
    wells = self._wells("A1")
    surface = round(wells[0].get_location_wrt(self.deck, "c", "c", "t").z + 1.0, 1)
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    self.lh = [round(surface * 10)] * self.pipettes.num_channels
    self.assertEqual(await self.pipettes.probe_liquid_heights(wells), [round(surface - bottom, 2)])

  async def test_any_other_channel_error_is_raised_after_coming_up(self):
    self.fail_with["P1"] = ["P1ZLid0001er99"]
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.probe_liquid_heights(self._wells("A1"))
    self.assertEqual(self.safe_z.await_count, 2)

  async def test_pressure_mode_sends_the_pressure_search(self):
    wells = self._wells("A1", "B1")
    modes = [self.pipettes.LLDMode.PRESSURE, self.pipettes.LLDMode.CAPACITIVE]
    await self.pipettes.probe_liquid_heights(wells, lld_mode=modes)
    end, start = self._window(wells[0])
    self.assertEqual(
      self.sent[0],
      f"P1ZEzh{end:05}zc{start:05}zi0000zj1gf0gt0010gl0002gu0030gn0010gm0gz0466cj0co0030cp0030"
      "cq0030cl00932cc0cd00000zv11186zl00932zr075zw3dl01829dr073dv05303dw3",
    )
    self.assertTrue(self.sent[1].startswith("P2ZL"))

  async def test_the_filter_flag_comes_from_the_mounted_tip(self):
    from pylabrobot.resources.hamilton import hamilton_tip_300uL_filter

    filtered = hamilton_tip_300uL_filter("filtered")
    self.pipettes.get_mounted_tip = unittest.mock.Mock(  # type: ignore[method-assign]
      side_effect=lambda channel: filtered if channel == 0 else None
    )
    await self.pipettes.probe_liquid_heights(
      self._wells("A1", "B1"), lld_mode=self.pipettes.LLDMode.PRESSURE
    )
    self.assertIn("gf1", self.sent[0])
    self.assertIn("gf0", self.sent[1])

  async def test_an_off_mode_is_refused_before_anything_moves(self):
    with self.assertRaises(ValueError):
      await self.pipettes.probe_liquid_heights(
        self._wells("A1"), lld_mode=self.pipettes.LLDMode.OFF
      )
    self.assertEqual(self.sent, [])
    self.safe_z.assert_not_awaited()

  async def test_a_channel_without_a_tip_is_refused_before_anything_moves(self):
    self.pipettes.sense_tip_presence = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=[1, 0] + [1] * (self.pipettes.num_channels - 2)
    )
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_liquid_heights(self._wells("A1", "B1"))
    self.assertEqual(self.sent, [])
    self.safe_z.assert_not_awaited()

  async def test_floors_are_touched_at_once_and_read_against_the_model(self):
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    wells = self._wells("A1", "B1", "C1", "D1")
    floors = await self.pipettes.probe_z_heights_using_ztouch(wells)

    c = self.pipettes.configuration
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    top = wells[0].get_location_wrt(self.deck, "c", "c", "t").z
    end = c.z_drive_mm_to_increments(round(bottom - 10.0 + 51.9, 2))
    start = c.z_drive_mm_to_increments(round(top + 51.9, 2))
    self.assertEqual(
      self.sent,
      [f"P{ch + 1}ZHzb{start:05}za{end:05}zv11652zr075zu00932cg001cf000" for ch in range(4)],
    )
    assert isinstance(self.rz, int)
    stop_disc = c.z_drive_increments_to_mm(self.rz)
    self.assertEqual(floors, [round(stop_disc - 51.9 - bottom, 2)] * 4)
    # The approach to the starts at the approach speed; the channels stay where they touched.
    self.stop_discs.assert_awaited_once_with(
      {ch: round(top + 51.9, 2) for ch in range(4)}, speed=125.0
    )
    self.tool_bottoms.assert_not_awaited()
    self.assertEqual(self.safe_z.await_count, 2)

  async def test_with_tracking_an_empty_well_is_touched_from_half_its_depth(self):
    from pylabrobot.resources import set_volume_tracking

    set_volume_tracking(True)
    self.addCleanup(set_volume_tracking, False)
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    wells = self._wells("A1", "B1")
    wells[1].tracker.set_volume(450.0)
    await self.pipettes.probe_z_heights_using_ztouch(wells)

    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    top = wells[0].get_location_wrt(self.deck, "c", "c", "t").z
    # The empty well from half its depth; the one holding liquid this plate cannot place, from
    # the top.
    half_way = round(bottom + 0.5 * (top - bottom), 2)
    self.assertFalse(wells[1].supports_compute_height_volume_functions())
    self.stop_discs.assert_awaited_once_with(
      {0: round(half_way + 51.9, 2), 1: round(top + 51.9, 2)}, speed=125.0
    )

  async def test_a_floor_search_ends_no_lower_than_the_drive_reaches(self):
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    wells = self._wells("A1")
    c = self.pipettes.configuration
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    lowest = round(bottom - 3.0 + 51.9, 2)
    c.z_range = (lowest, c.z_range[1])
    await self.pipettes.probe_z_heights_using_ztouch(wells)
    self.assertIn(f"za{c.z_drive_mm_to_increments(lowest):05}", self.sent[0])

  async def test_floors_set_off_in_a_cascade_from_the_back(self):
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    slept: List[float] = []

    async def sleeping(seconds: float) -> None:
      slept.append(seconds)

    with unittest.mock.patch("asyncio.sleep", sleeping):
      await self.pipettes.probe_z_heights_using_ztouch(self._wells("A1", "B1", "C1", "D1"))
      self.assertEqual(slept, [0.25, 0.5, 0.75], "channel 0 at once, the rest 0.25 s apart")
      self.assertEqual([c[:4] for c in self.sent], ["P1ZH", "P2ZH", "P3ZH", "P4ZH"])
      slept.clear()
      self.sent.clear()
      self.pipettes.ztouch_cascade_interval = 0.0
      await self.pipettes.probe_z_heights_using_ztouch(self._wells("A1", "B1"))
      self.assertEqual(slept, [], "0 starts them all at once")

  async def test_a_50_uL_tip_under_a_z_touch_is_a_warning(self):
    from pylabrobot.resources.hamilton.tip_creators import hamilton_tip_50uL

    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    mounted = self.pipettes.get_mounted_tip
    self.pipettes.get_mounted_tip = unittest.mock.Mock(  # type: ignore[method-assign]
      side_effect=lambda channel: hamilton_tip_50uL("soft") if channel == 1 else mounted(channel)
    )
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes.probe_z_heights_using_ztouch(self._wells("A1", "B1"))
    self.assertEqual(len(logs.output), 1)
    self.assertIn("channels [1] carry 50 uL tips, which bend", logs.output[0])

  async def test_a_floor_out_of_reach_is_none(self):
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    wells = self._wells("A1")
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    self.rz = self.pipettes.configuration.z_drive_mm_to_increments(round(bottom - 10.0 + 51.9, 2))
    self.assertEqual(await self.pipettes.probe_z_heights_using_ztouch(wells), [None])

  async def test_error_63_with_the_channel_at_the_end_is_a_floor_out_of_reach(self):
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    wells = self._wells("A1")
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    c = self.pipettes.configuration
    end = c.z_drive_mm_to_increments(round(bottom - 10.0 + 51.9, 2))
    self.fail_with["P1"] = ["P1ZHid0615er63rz+00000"]
    # Once searched, 8 increments past the end, as the channel stood after that reply.
    self.pipettes.request_stop_disc_z_position = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      side_effect=lambda channel: (
        c.z_drive_increments_to_mm(end - 8) if "P1ZH" in (sent[:4] for sent in self.sent) else 334.7
      )
    )
    self.assertEqual(await self.pipettes.probe_z_heights_using_ztouch(wells), [None])

  async def test_error_63_with_the_channel_above_the_end_is_raised_after_coming_up(self):
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    self.fail_with["P1"] = ["P1ZHid0615er63rz+00000"]
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.probe_z_heights_using_ztouch(self._wells("A1"))
    self.assertEqual(self.safe_z.await_count, 2)

  async def test_an_interrupted_batch_brings_the_channels_up_before_it_propagates(self):
    self.pipettes._probe_batch_liquid_heights = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      side_effect=asyncio.CancelledError()
    )
    with self.assertRaises(asyncio.CancelledError):
      await self.pipettes.probe_liquid_heights(self._wells("A1"))
    self.assertEqual(
      self.safe_z.await_count, 2, "up before the first batch, and up again on the way out"
    )

  async def test_a_floor_touched_in_one_round_but_not_the_other_raises_and_comes_up(self):
    self.pipettes._record_where_they_stopped = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    wells = self._wells("A1")
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    at_the_end = self.pipettes.configuration.z_drive_mm_to_increments(
      round(bottom - 10.0 + 51.9, 2)
    )
    self.rz = [at_the_end, 22300]
    with self.assertRaises(RuntimeError):
      await self.pipettes.probe_z_heights_using_ztouch(wells, n_replicates=2)
    self.assertEqual(
      self.safe_z.await_count, 2, "up before the first batch, and up after the failure"
    )

  async def test_an_end_height_a_tip_cannot_reach_is_refused_before_any_batch(self):
    with self.assertRaises(ValueError):
      await self.pipettes.probe_liquid_heights(self._wells("A1"), minimum_traverse_height_end=290.0)
    self.assertEqual(self.sent, [])
    self.xy.assert_not_awaited()

  async def test_more_containers_than_channels_are_dealt_in_cycles(self):
    wells = self._wells("A1", "B1", "C1", "D1", "A2", "B2")
    heights = await self.pipettes.probe_liquid_heights(wells, use_channels=[0, 1, 2, 3])
    self.assertEqual(
      [c[:4] for c in self.sent],
      ["P1ZL", "P2ZL", "P3ZL", "P4ZL", "C0RL", "P1ZL", "P2ZL", "C0RL"],
      "the first cycle on four channels, the second on channels 0 and 1",
    )
    self.assertEqual(self.xy.await_count, 2)
    bottom = wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    self.assertEqual(heights, [round(110.0 - bottom, 2)] * 6)

  async def test_a_turned_plate_is_searched_where_its_wells_stand(self):
    turned = cor_axy_96_wellplate_500uL_Ub("turned")
    turned.rotate(z=90)
    self.deck.assign_child_resource(turned, location=Coordinate(700, 200, 100))
    wells = [turned.get_well(name) for name in ("A2", "A1")]
    await self.pipettes.probe_liquid_heights(wells)

    # Turned a quarter, a row runs along Y: one X, so one batch.
    end, start = self._window(wells[0])
    self.assertEqual(
      self.sent,
      [f"P{ch + 1}ZLzh{end:05}zc{start:05}zl00932zr075gt0010gl0002zj1zi0000" for ch in range(2)]
      + ["C0RL"],
    )
    self.xy.assert_awaited_once()
    assert self.xy.await_args is not None
    x, ys = self.xy.await_args.args
    centres = [well.get_location_wrt(self.deck, "c", "c", "b") for well in wells]
    self.assertAlmostEqual(x, centres[0].x)
    self.assertAlmostEqual(ys[0], centres[0].y)
    self.assertAlmostEqual(ys[1], centres[1].y)

  async def test_an_offset_moves_the_channel_within_its_container(self):
    wells = self._wells("A1")
    offset = Coordinate(1.0, -2.0, 0)
    await self.pipettes.probe_liquid_heights(wells, offsets=[offset])
    assert self.xy.await_args is not None
    x, ys = self.xy.await_args.args
    centre = wells[0].get_location_wrt(self.deck, "c", "c", "b")
    self.assertAlmostEqual(x, centre.x + 1.0)
    self.assertAlmostEqual(ys[0], centre.y - 2.0)
    # The deprecated `resource_offsets` warns and moves the channel as `offsets` does.
    for probe in (self.pipettes.probe_liquid_heights, self.pipettes.probe_z_heights_using_ztouch):
      self.xy.reset_mock()
      with self.assertWarns(DeprecationWarning):
        await probe(wells, resource_offsets=[offset])
      self.assertEqual(self.xy.await_args.args, (x, ys), probe.__name__)

  async def test_offsets_must_match_the_containers(self):
    with self.assertRaises(ValueError):
      await self.pipettes.probe_liquid_heights(self._wells("A1", "B1"), offsets=[Coordinate.zero()])
    self.assertEqual(self.sent, [])

  async def test_volumes_come_from_each_containers_own_function(self):
    from pylabrobot.resources.container import Container

    tubes = [
      Container(
        f"tube_{i}",
        8,
        8,
        40,
        compute_volume_from_height=lambda height: round(height * 10.0, 1),
        compute_height_from_volume=lambda volume: volume / 10.0,
      )
      for i in range(2)
    ]
    for i, tube in enumerate(tubes):
      self.deck.assign_child_resource(tube, location=Coordinate(600, 100 + 9 * i, 100))
    heights = unittest.mock.AsyncMock(return_value=[12.5, 0.0])
    self.pipettes.probe_liquid_heights = heights  # type: ignore[method-assign]
    self.assertEqual(await self.pipettes.probe_liquid_volumes(tubes), [125.0, 0.0])
    # The deprecated `resource_offsets` warns and reaches the search as `offsets`.
    offsets = [Coordinate(1.0, 0, 0)] * 2
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.probe_liquid_volumes(tubes, resource_offsets=offsets)
    assert heights.await_args is not None
    self.assertEqual(heights.await_args.args[2], offsets)

  async def test_volumes_refuse_a_container_without_the_function(self):
    with self.assertRaises(ValueError):
      await self.pipettes.probe_liquid_volumes(self._wells("A1"))
    self.assertEqual(self.sent, [])


class TestBatchProbingInSimulation(unittest.IsolatedAsyncioTestCase):
  """The simulator answers `ZL`, `ZE` and `RL` from the containers' trackers, through the real path.

  Tips on four channels, an Azenta plate with water in three wells of a column and none in the
  fourth, as the device notebook has it. The plate knows volume from height only, so the simulator
  inverts it.
  """

  async def asyncSetUp(self):
    from pylabrobot.resources import set_tip_tracking, set_volume_tracking
    from pylabrobot.resources.azenta.plates import azenta_96_wellplate_200uL_Vb_4titudeframestar
    from pylabrobot.resources.hamilton import (
      PLT_CAR_L5AC_A00,
      TIP_CAR_480_A00,
      hamilton_96_tiprack_300uL,
    )

    set_tip_tracking(True)
    set_volume_tracking(True)
    self.addCleanup(set_tip_tracking, False)
    self.addCleanup(set_volume_tracking, False)
    self.deck = STARDeck()
    tips = TIP_CAR_480_A00(name="tips")
    tips[1] = self.rack = hamilton_96_tiprack_300uL(name="rack")
    self.deck.assign_child_resource(tips, track=22)
    plates = PLT_CAR_L5AC_A00(name="plates")
    plates[0] = self.plate = azenta_96_wellplate_200uL_Vb_4titudeframestar(name="plate")
    self.deck.assign_child_resource(plates, track=30)
    self.driver = STARSimulationDriver(deck=self.deck, declared_configuration_json=RECORDING_STAR)
    await self.driver.setup()
    assert self.driver.pipettes is not None
    self.pipettes = self.driver.pipettes
    self.wells = [self.plate.get_well(name) for name in ("A1", "B1", "C1", "D1")]
    for well, volume in zip(self.wells, (150.0, 100.0, 50.0, 0.0)):
      well.tracker.set_volume(volume)
    await self.pipettes.pick_up_tips([self.rack.get_item(f"{row}1") for row in "ABCD"])

  async def asyncTearDown(self):
    await self.driver.stop()

  async def test_a_batch_search_reads_the_water_and_comes_up(self):
    heights = await self.pipettes.probe_liquid_heights(self.wells)
    for well, height in zip(self.wells, heights):
      self.assertAlmostEqual(
        well.compute_volume_from_height(height), well.tracker.get_used_volume(), delta=1.0
      )
    self.assertEqual(heights[3], 0.0)
    top = self.pipettes.configuration.z_range[1]
    discs = await self.pipettes.request_stop_disc_z_positions()
    self.assertEqual([discs[channel] for channel in range(4)], [top] * 4)

  async def test_the_floors_are_where_the_model_has_them(self):
    floors = await self.pipettes.probe_z_heights_using_ztouch(self.wells)
    self.assertEqual(floors, [0.0] * 4)
    top = self.pipettes.configuration.z_range[1]
    discs = await self.pipettes.request_stop_disc_z_positions()
    self.assertEqual([discs[channel] for channel in range(4)], [top] * 4)

  async def test_a_whole_plate_on_four_tips(self):
    wells = [self.plate.get_well(f"{row}{col}") for col in range(1, 13) for row in "ABCDEFGH"]
    heights = await self.pipettes.probe_liquid_heights(wells, use_channels=[0, 1, 2, 3])
    self.assertEqual(len(heights), 96)
    with_water = {well.name: height for well, height in zip(wells, heights) if height}
    self.assertEqual(sorted(with_water), sorted(w.name for w in self.wells[:3]))
    for well in self.wells[:3]:
      self.assertAlmostEqual(
        well.compute_volume_from_height(with_water[well.name]),
        well.tracker.get_used_volume(),
        delta=1.0,
      )

  async def test_a_miss_zeroes_the_channels_latched_height(self):
    a1, d1 = self.wells[0], self.wells[3]
    await self.pipettes.probe_liquid_heights([a1], use_channels=[0])
    self.assertGreater((await self.pipettes.request_last_lld_z_positions())[0], 0.0)
    await self.pipettes.probe_liquid_heights([d1], use_channels=[0])
    self.assertEqual((await self.pipettes.request_last_lld_z_positions())[0], 0.0)

  async def test_a_container_without_volume_functions_says_what_it_needs(self):
    from pylabrobot.resources.container import Container

    tube = Container("bare_tube", 8, 8, 40, material_z_thickness=1.0)
    self.deck.assign_child_resource(tube, location=Coordinate(1000, 300, 100))
    tube.tracker.set_volume(50.0)
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.probe_liquid_heights([tube])
    self.assertIn("bare_tube", str(refused.exception))
    self.assertIn("height_volume_data", str(refused.exception))
    top = self.pipettes.configuration.z_range[1]
    self.assertEqual((await self.pipettes.request_stop_disc_z_positions())[0], top)

  async def test_the_pressure_search_is_answered_too(self):
    capacitive = await self.pipettes.probe_liquid_heights(self.wells[:2])
    pressure = await self.pipettes.probe_liquid_heights(
      self.wells[:2], lld_mode=self.pipettes.LLDMode.PRESSURE
    )
    self.assertEqual(pressure, capacitive)

  async def test_a_container_that_knows_height_from_volume_answers_from_it(self):
    from pylabrobot.resources.container import Container

    tube = Container(
      "tube",
      8,
      8,
      40,
      material_z_thickness=1.0,
      compute_volume_from_height=lambda height: height * 10.0,
      compute_height_from_volume=lambda volume: volume / 10.0,
    )
    self.deck.assign_child_resource(tube, location=Coordinate(1000, 300, 100))
    tube.tracker.set_volume(50.0)
    self.assertEqual(await self.pipettes.probe_liquid_heights([tube]), [5.0])


class TestEachTipsWaterClass(unittest.IsolatedAsyncioTestCase):
  """`volumes` without a class: the tip's water class, looked up with jet and blow_out False."""

  async def _channels_carrying(self, rack_factory) -> Tuple[STARSimulationDriver, Any, List[str]]:
    from pylabrobot.resources.corning.plates import cor_96_wellplate_360uL_Fb
    from pylabrobot.resources.hamilton import PLT_CAR_L5AC_A00, TIP_CAR_480_A00

    deck = STARDeck()
    tips = TIP_CAR_480_A00(name="tips")
    tips[1] = rack = rack_factory(name="rack")
    deck.assign_child_resource(tips, track=22)
    plates = PLT_CAR_L5AC_A00(name="plates")
    plates[0] = plate = cor_96_wellplate_360uL_Fb(name="plate")
    deck.assign_child_resource(plates, track=30)
    driver = STARSimulationDriver(deck=deck, declared_configuration_json=RECORDING_STAR)
    await driver.setup()
    self.addAsyncCleanup(driver.stop)
    assert driver.pipettes is not None
    await driver.pipettes.pick_up_tips([rack.get_item("A1"), rack.get_item("B1")])
    sent: List[str] = []
    log = driver._log_exchange

    def recorded(written: str, read: Optional[str]) -> None:
      if written.startswith(("C0AS", "C0DS")):
        sent.append(written)
      log(written, read)

    driver._log_exchange = recorded  # type: ignore[method-assign]
    return driver, plate, sent

  @staticmethod
  def _field(command: str, name: str) -> List[int]:
    """The two channels' values of a field, in the firmware's units."""
    found = re.search(rf"{name}(\d+(?: \d+)*)&", command)
    assert found is not None, name
    return [int(value) for value in found.group(1).split()[:2]]

  async def test_300_and_1000_uL_tips_draw_and_dispense_by_their_class(self):
    from pylabrobot.hamilton.star.liquid_classes import get_star_liquid_class
    from pylabrobot.resources.hamilton import hamilton_96_tiprack_300uL, hamilton_96_tiprack_1000uL
    from pylabrobot.resources.liquid import Liquid

    for rack_factory in (hamilton_96_tiprack_300uL, hamilton_96_tiprack_1000uL):
      with self.subTest(rack=rack_factory.__name__):
        driver, plate, sent = await self._channels_carrying(rack_factory)
        pipettes = driver.pipettes
        assert pipettes is not None
        tip = pipettes.get_mounted_tip(0)
        assert tip is not None
        water = get_star_liquid_class(
          tip.maximal_volume, False, True, tip.has_filter, Liquid.WATER, False, False
        )
        assert water is not None
        volumes = [20.0, 100.0]
        wells = [plate.get_well(name) for name in ("A1", "B1", "C1", "D1")]
        await pipettes.aspirate(wells[:2], volumes, liquid_heights=[3.0, 3.0])
        drawn = [round(water.compute_corrected_volume(v) * 10) for v in volumes]
        self.assertEqual(self._field(sent[0], "av"), drawn)
        for name, value in (
          ("as", water.aspiration_flow_rate),
          ("ta", water.aspiration_air_transport_volume),
          ("ba", water.aspiration_blow_out_volume),
          ("de", water.aspiration_swap_speed),
          ("wt", water.aspiration_settling_time),
          ("ch", water.aspiration_clot_retract_height),
          ("oa", water.aspiration_over_aspirate_volume),
        ):
          self.assertEqual(self._field(sent[0], name), [round(value * 10)] * 2, name)
        # The class's dispense transport air is more than its aspiration's: travel for it first.
        await pipettes.aspirate(wells[:2], piston_volumes=[100.0, 100.0], liquid_heights=[3.0, 3.0])
        await pipettes.dispense(wells[2:4], volumes)
        self.assertEqual(self._field(sent[2], "dv"), drawn)
        for name, value in (
          ("ds", water.dispense_flow_rate),
          ("ta", water.dispense_air_transport_volume),
          ("rv", water.dispense_stop_back_volume),
          ("ba", water.dispense_blow_out_volume),
          ("de", water.dispense_swap_speed),
          ("wt", water.dispense_settling_time),
        ):
          self.assertEqual(self._field(sent[2], name), [round(value * 10)] * 2, name)

  async def test_the_cut_off_speed_is_the_class_s_unless_given(self):
    from pylabrobot.hamilton.star.liquid_classes import get_star_liquid_class
    from pylabrobot.resources.hamilton import hamilton_96_tiprack_1000uL
    from pylabrobot.resources.liquid import Liquid

    driver, plate, sent = await self._channels_carrying(hamilton_96_tiprack_1000uL)
    pipettes = driver.pipettes
    assert pipettes is not None
    jet = get_star_liquid_class(1000.0, False, True, False, Liquid.WATER, True, True)
    assert jet is not None and jet.dispense_stop_flow_rate != 5.0
    wells = [plate.get_well("A1"), plate.get_well("B1")]
    await pipettes.aspirate(wells, piston_volumes=[300.0, 300.0], liquid_heights=[3.0, 3.0])
    await pipettes.dispense(
      wells, [50.0, 50.0], hamilton_liquid_classes=[jet] * 2, jets=[True, True]
    )
    self.assertEqual(self._field(sent[1], "ss"), [round(jet.dispense_stop_flow_rate * 10)] * 2)
    await pipettes.dispense(
      wells,
      [50.0, 50.0],
      hamilton_liquid_classes=[jet] * 2,
      jets=[True, True],
      cut_off_speeds=[4.5, 4.5],
    )
    self.assertEqual(self._field(sent[2], "ss"), [45, 45])

  async def test_a_50_uL_tip_has_no_class_without_blow_out(self):
    from pylabrobot.resources.hamilton import hamilton_96_tiprack_50uL

    driver, plate, sent = await self._channels_carrying(hamilton_96_tiprack_50uL)
    assert driver.pipettes is not None
    wells = [plate.get_well("A1"), plate.get_well("B1")]
    refusal = r"no liquid class is known for channel 0's tip.*blow_out=True, which has one"
    with self.assertRaisesRegex(ValueError, refusal):
      await driver.pipettes.aspirate(wells, [10.0, 10.0], liquid_heights=[3.0, 3.0])
    with self.assertRaisesRegex(ValueError, refusal):
      await driver.pipettes.dispense(wells, [10.0, 10.0])
    self.assertEqual(sent, [])


class TestBatchPlanning(unittest.IsolatedAsyncioTestCase):
  """A v1 device plans with `pylabrobot.lib.liquid_handling`, from its own minimum channel
  spacing."""

  async def test_one_column_is_one_move_and_two_columns_are_two(self):
    """Four wells down one column fit one X/Y move at the channels' spacing; spread across
    columns they do not."""
    deck = STARDeck()
    plate = cor_axy_96_wellplate_500uL_Ub("plate")
    deck.assign_child_resource(plate, location=Coordinate(400, 100, 100))
    driver = STARSimulationDriver(deck=deck, declared_configuration_json=RECORDING_STAR)
    await driver.setup()
    pipettes = driver.pipettes
    assert pipettes is not None
    gap = pipettes._min_spacing_between(0, 1)
    spacings = [gap] * pipettes.num_channels

    one_column = plan_batches(
      use_channels=[0, 1, 2, 3],
      containers=[plate.get_well(name) for name in ("A1", "B1", "C1", "D1")],
      channel_spacings=spacings,
      wrt_resource=deck,
      x_tolerance=0.1,
    )
    self.assertEqual(len(one_column), 1)
    ys = one_column[0].y_positions
    for back, front in ((0, 1), (1, 2), (2, 3)):
      self.assertGreaterEqual(ys[back] - ys[front], gap - 1e-6)

    two_columns = plan_batches(
      use_channels=[0, 1],
      containers=[plate.get_well("A1"), plate.get_well("A2")],
      channel_spacings=spacings,
      wrt_resource=deck,
      x_tolerance=0.1,
    )
    self.assertEqual(len(two_columns), 2)
    await driver.stop()


class TestWhatTheChannelsCarry(unittest.IsolatedAsyncioTestCase):
  """A simulated channel answers for the tip on its mounting shaft.

  The master reports the bottom of what a channel carries and the channel reports its stop disc, so
  a tip on a shaft has to show up in both reads, a stop disc apart, the way it does on a device.
  """

  async def asyncSetUp(self):
    from pylabrobot.resources.hamilton import hamilton_tip_300uL
    from pylabrobot.resources.n_channel_pipettes import TipMountingShaft

    self.pipettes = await simulated_channels()
    self.shaft = next(
      child for child in self.pipettes.resources[0].children if isinstance(child, TipMountingShaft)
    )
    self.tip = hamilton_tip_300uL(name="tip")

  async def test_the_model_answers_for_each_channel_s_shaft_and_tip(self):
    """What the model holds, read without asking the device."""
    self.assertIs(self.pipettes.shaft(0), self.shaft)
    self.assertIsNone(self.pipettes.shaft(len(self.pipettes.resources)))
    self.assertIsNone(self.pipettes.get_mounted_tip(0))
    self.shaft.mount_tip(self.tip)
    self.assertIs(self.pipettes.get_mounted_tip(0), self.tip)
    self.assertIsNone(self.pipettes.get_mounted_tip(1))

  async def test_a_tip_on_a_shaft_is_sensed_on_that_channel_only(self):
    self.assertEqual(await self.pipettes.sense_tip_presence(), [0] * self.pipettes.num_channels)
    self.shaft.mount_tip(self.tip)
    presence = await self.pipettes.sense_tip_presence()
    self.assertEqual(presence[0], 1)
    self.assertEqual(presence[1:], [0] * (self.pipettes.num_channels - 1))

  async def test_the_overhang_is_how_far_the_tip_reaches_below_the_channel(self):
    """Part of a tip is up inside the channel, so the overhang is its length less its fitting."""
    self.shaft.mount_tip(self.tip)
    overhang = await self.pipettes.request_tip_overhang(0)
    self.assertAlmostEqual(overhang, self.tip.get_size_z() - self.tip.fitting_depth, places=1)

  async def test_the_grip_tool_is_positioned_by_its_grip_line(self):
    """The grip line sits 2 mm above the bottom of the 32 mm body."""
    from pylabrobot.resources.hamilton import hamilton_core_gripper_tool

    self.shaft.mount_tip(hamilton_core_gripper_tool(name="grip"))
    self.assertAlmostEqual(await self.pipettes.request_tip_overhang(0), 22.0, places=1)
    await self.pipettes.move_tool_bottom_to_z_positions({0: 200.0})
    self.assertAlmostEqual(await self.pipettes.request_stop_disc_z_position(0), 222.0, places=1)
    self.assertAlmostEqual(await self.pipettes.request_tool_bottom_z_position(0), 200.0, places=1)

  async def test_the_tip_bottoms_answer_a_list_by_channel(self):
    from pylabrobot.resources.hamilton import hamilton_tip_300uL
    from pylabrobot.resources.n_channel_pipettes import TipMountingShaft

    for channel, resource in enumerate(self.pipettes.resources):
      shaft = next(child for child in resource.children if isinstance(child, TipMountingShaft))
      shaft.mount_tip(hamilton_tip_300uL(name=f"tip_{channel}"))
    bottoms = await self.pipettes.request_tool_bottom_z_positions()
    self.assertIsInstance(bottoms, list)
    self.assertEqual(len(bottoms), self.pipettes.num_channels)
    self.assertEqual(bottoms[5], await self.pipettes.request_tool_bottom_z_position(5))

  async def test_moving_the_tip_end_puts_the_stop_disc_an_overhang_higher(self):
    self.shaft.mount_tip(self.tip)
    low, high = self.pipettes.configuration.z_range
    z = (low + high) / 2 - 20
    await self.pipettes.move_tool_bottom_to_z_positions({0: z})
    stop_disc = await self.pipettes.request_stop_disc_z_position(0)
    self.assertAlmostEqual(stop_disc - z, self.tip.get_size_z() - self.tip.fitting_depth, places=1)


async def channels_over_a_rack() -> Tuple[Pipettes, Any, List[str]]:
  """Simulated channels, a 300 uL rack on track 16, and every tip command sent from here on.

  Returns:
    The feature, the rack, and the `C0 TT`, `TP`, `TR`, `EP` and `ER` commands as sent, without
    their ids.
  """
  from pylabrobot.resources.hamilton import TIP_CAR_480_A00, hamilton_96_tiprack_300uL

  pipettes = await simulated_channels()
  deck = pipettes._driver.deck
  assert deck is not None
  carrier = TIP_CAR_480_A00(name="tip_carrier")
  carrier[0] = rack = hamilton_96_tiprack_300uL(name="rack")
  deck.assign_child_resource(carrier, track=16)

  sent: List[str] = []
  log = pipettes._driver._log_exchange  # type: ignore[attr-defined]

  def recorded(written: str, read: Optional[str]) -> None:
    if written[:4] in ("C0TT", "C0TP", "C0TR", "C0EP", "C0ER"):
      sent.append(written)
    log(written, read)

  pipettes._driver._log_exchange = recorded  # type: ignore[attr-defined]
  return pipettes, rack, sent


class TestTipHandling(unittest.IsolatedAsyncioTestCase):
  """A tip is a resource: picked up, it moves from its spot onto the channel's shaft, and back.

  With tip tracking on, which is what makes a spot give up its tip.
  """

  def setUp(self):
    from pylabrobot.resources import set_tip_tracking

    set_tip_tracking(True)
    self.addCleanup(set_tip_tracking, False)

  async def test_a_pickup_sends_what_legacy_sends(self):
    pipettes, rack, sent = await channels_over_a_rack()
    await pipettes.pick_up_tips([rack.get_item("A1"), rack.get_item("B1")])
    self.assertEqual(
      sent,
      [
        "C0TTtt01tf0tl0519tv04000tg2tu0",
        "C0TPxp04554 04554 00000&yp1458 1368 0000&tm1 1 0&tt01tp2244tz2164th2828td0",
      ],
    )

  async def test_a_picked_up_tip_is_on_the_shaft_and_not_in_the_spot(self):
    pipettes, rack, _ = await channels_over_a_rack()
    spot = rack.get_item("A1")
    tip = spot.tip
    await pipettes.pick_up_tips([spot])
    self.assertIs(pipettes.get_mounted_tip(0), tip)
    self.assertIs(tip.parent, pipettes.shaft(0))
    self.assertIsNone(spot.tip)
    self.assertEqual((await pipettes.sense_tip_presence())[0], 1)

  async def test_the_tip_bottom_is_its_overhang_below_the_stop_disc(self):
    pipettes, rack, _ = await channels_over_a_rack()
    tip = rack.get_item("A1").tip
    await pipettes.pick_up_tips([rack.get_item("A1")])
    bottom = await pipettes.request_tool_bottom_z_position(0)
    stop_disc = await pipettes.request_stop_disc_z_position(0)
    self.assertAlmostEqual(stop_disc - bottom, tip.get_size_z() - tip.fitting_depth, places=1)

  async def test_a_returned_tip_is_back_in_its_spot(self):
    pipettes, rack, sent = await channels_over_a_rack()
    spot = rack.get_item("A1")
    tip = spot.tip
    await pipettes.pick_up_tips([spot])
    await pipettes.return_tips()
    self.assertIs(tip.parent, spot)
    self.assertIsNotNone(spot.tip)
    self.assertIsNone(pipettes.get_mounted_tip(0))
    self.assertEqual(sent[-1], "C0TRxp04554 00000&yp1458 0000&tm1 0&tp2244tz2164th2828te2828ti1")

  async def test_a_tip_moved_to_another_channel_returns_to_its_own_spot(self):
    """Where a tip goes back to is the tip's, not the channel's: it follows the tip across."""
    pipettes, rack, sent = await channels_over_a_rack()
    spot = rack.get_item("A1")
    tip = spot.tip
    await pipettes.pick_up_tips([spot])
    shaft = pipettes.shaft(1)
    assert shaft is not None
    shaft.mount_tip(tip)
    await pipettes.return_tips()
    self.assertIs(tip.parent, spot)
    self.assertEqual(
      sent[-1], "C0TRxp00000 04554 00000&yp0000 1458 0000&tm0 1 0&tp2244tz2164th2828te2828ti1"
    )

  async def test_a_sorted_tip_returns_to_the_spot_it_was_last_picked_up_from(self):
    """Moved to another spot, a tip keeps the name of the spot that made it; picked up again by
    another channel, what the first channel remembers of it is out of date."""
    pipettes, rack, _ = await channels_over_a_rack()
    source, destination = rack.get_item("A1"), rack.get_item("A2")
    destination.unassign_tip()
    tip = source.tip
    await pipettes.pick_up_tips([source], use_channels=[0])
    await pipettes.drop_tips([destination], use_channels=[0])
    await pipettes.pick_up_tips([destination], use_channels=[1])
    await pipettes.return_tips()
    self.assertIs(tip.parent, destination)
    self.assertIsNone(source.tip)

  async def test_returning_only_some_channels_leaves_the_others_carrying(self):
    pipettes, rack, _ = await channels_over_a_rack()
    spots = [rack.get_item("A1"), rack.get_item("B1")]
    tips = [spot.tip for spot in spots]
    await pipettes.pick_up_tips(spots)
    await pipettes.return_tips(use_channels=[1])
    self.assertIs(tips[1].parent, spots[1])
    self.assertIs(pipettes.get_mounted_tip(0), tips[0])

  async def test_returning_with_no_tips_or_a_tip_from_no_spot_is_refused(self):
    from pylabrobot.resources.hamilton import hamilton_tip_300uL

    pipettes, _, _ = await channels_over_a_rack()
    with self.assertRaises(RuntimeError):
      await pipettes.return_tips()
    shaft = pipettes.shaft(0)
    assert shaft is not None
    shaft.mount_tip(hamilton_tip_300uL(name="loose"))
    with self.assertRaises(RuntimeError):
      await pipettes.return_tips()

  async def test_a_discarded_tip_belongs_to_nothing(self):
    pipettes, rack, sent = await channels_over_a_rack()
    tip = rack.get_item("A1").tip
    await pipettes.pick_up_tips([rack.get_item("A1")])
    await pipettes.discard_tips()
    self.assertIsNone(tip.parent)
    self.assertIsNone(pipettes.get_mounted_tip(0))
    self.assertTrue(sent[-1].startswith("C0TR") and sent[-1].endswith("ti0"))

  async def test_consolidating_moves_the_last_tips_into_the_first_empty_spots(self):
    """Ported from legacy's `test_consolidate_tip_inventory`: planned [1, 3, 5] x3 then [1].

    Channels 1, 3 and 5 stand too far apart for spots 9 mm apart, so each tip goes alone.
    """
    pipettes, rack, sent = await channels_over_a_rack()
    rack.set_tip_state([index >= 86 for index in range(96)])
    tips = [spot.tip for spot in rack.get_all_items()[86:]]
    await pipettes.consolidate_tip_inventory([rack], use_channels=[1, 3, 5])
    self.assertEqual([spot.has_tip() for spot in rack.get_all_items()], [True] * 10 + [False] * 86)
    self.assertEqual([spot.tip for spot in rack.get_all_items()[:10]], tips)
    self.assertTrue(
      all(pipettes.get_mounted_tip(ch) is None for ch in range(pipettes.num_channels))
    )

    def channels(prefix: str) -> List[int]:
      masks = [c.split("&tm")[1].split("&")[0].split() for c in sent if c.startswith(prefix)]
      return [mask.index("1") for mask in masks]

    self.assertEqual(channels("C0TP"), [1, 3, 5] * 3 + [1])
    self.assertEqual(channels("C0TR"), [1, 3, 5] * 3 + [1])

  async def test_channels_that_are_not_neighbours_discard_as_legacy_does(self):
    """Three tips on channels 0, 2 and 5 are packed 9 mm apart in the waste, as legacy packs them.

    Channel 1 cannot fit between 0 and 2 there, and the firmware arranges that, so the command is
    sent rather than refused: each pair taking part is checked by itself, as legacy checks it.
    """
    pipettes, rack, sent = await channels_over_a_rack()
    spots = [rack.get_item(w) for w in ("A1", "C1", "F1")]
    await pipettes.pick_up_tips(spots, use_channels=[0, 2, 5])
    await pipettes.discard_tips()
    self.assertEqual(
      sent[-1],
      "C0TRxp13400 00000 13400 00000 00000 13400 00000&yp3202 0000 3112 0000 0000 3022 0000"
      "&tm1 0 1 0 0 1 0&tp1970tz1870th2828te2828ti0",
    )

  async def test_two_spots_in_one_column_too_close_go_in_separate_commands(self):
    """The channels cannot stand that close, so the spots are taken one command after the other."""
    pipettes, rack, sent = await channels_over_a_rack()
    spots = [rack.get_item("A1"), rack.get_item("B1")]

    await pipettes.pick_up_tips(
      spots, use_channels=[0, 3], offsets=[Coordinate.zero(), Coordinate(y=4)]
    )

    picked_up = [command for command in sent if command.startswith("C0TP")]
    self.assertEqual(len(picked_up), 2)
    self.assertIn("tm1 0&", picked_up[0])
    self.assertIn("tm0 0 0 1 0&", picked_up[1])
    self.assertEqual(
      [pipettes.get_mounted_tip(channel) is not None for channel in (0, 3)], [True, True]
    )

  async def test_spots_in_different_columns_still_go_in_one_command(self):
    """As legacy sends them: the firmware works through the columns itself."""
    pipettes, rack, sent = await channels_over_a_rack()
    spots = [rack.get_item("A1"), rack.get_item("B2")]

    await pipettes.pick_up_tips(spots, use_channels=[0, 1])

    picked_up = [command for command in sent if command.startswith("C0TP")]
    self.assertEqual(len(picked_up), 1)
    self.assertIn("tm1 1 0&", picked_up[0])

  async def test_two_tips_going_into_one_column_too_close_go_in_separate_commands(self):
    pipettes, rack, sent = await channels_over_a_rack()
    spots = [rack.get_item("A1"), rack.get_item("B1")]
    await pipettes.pick_up_tips(
      spots, use_channels=[0, 3], offsets=[Coordinate.zero(), Coordinate(y=4)]
    )
    sent.clear()

    await pipettes.drop_tips(
      spots, use_channels=[0, 3], offsets=[Coordinate.zero(), Coordinate(y=4)]
    )

    self.assertEqual(len([command for command in sent if command.startswith("C0TR")]), 2)
    self.assertEqual([pipettes.get_mounted_tip(channel) for channel in (0, 3)], [None, None])
    self.assertTrue(all(spot.tip is not None for spot in spots))

  async def test_a_tip_dropped_at_a_place_belongs_to_nothing(self):
    """A coordinate is somewhere on the deck, not a spot: one command, and the tip is let go."""
    pipettes, rack, sent = await channels_over_a_rack()
    await pipettes.pick_up_tips([rack.get_item("A1")], use_channels=[0])
    sent.clear()
    deck = pipettes._driver.deck
    assert deck is not None
    over_the_waste = deck.get_trash_area().get_location_wrt(deck, x="c", y="c", z="b")

    await pipettes.drop_tips([over_the_waste], use_channels=[0])

    self.assertEqual(len([command for command in sent if command.startswith("C0TR")]), 1)
    self.assertIsNone(pipettes.get_mounted_tip(0))
    self.assertIsNone(rack.get_item("A1").tip)

  async def test_a_traverse_height_the_tip_cannot_reach_is_refused(self):
    """The command ends with the tip bottom at that height, so the stop disc ends an overhang up."""
    pipettes, rack, sent = await channels_over_a_rack()
    spot = rack.get_item("A1")
    ceiling = round(pipettes.configuration.z_range[1] - 51.9, 2)  # a 300 uL tip's overhang

    with self.assertRaises(ValueError):
      await pipettes.pick_up_tips(
        [spot], use_channels=[0], minimum_traverse_height_start=ceiling + 1
      )
    self.assertEqual(sent, [])

    await pipettes.pick_up_tips([spot], use_channels=[0], minimum_traverse_height_start=ceiling)
    self.assertTrue(any(command.startswith("C0TP") for command in sent))

  async def test_a_drop_refuses_the_same_height_while_the_tip_is_still_on(self):
    pipettes, rack, sent = await channels_over_a_rack()
    spot = rack.get_item("A1")
    await pipettes.pick_up_tips([spot], use_channels=[0])
    sent.clear()
    ceiling = round(pipettes.configuration.z_range[1] - 51.9, 2)

    with self.assertRaises(ValueError):
      await pipettes.drop_tips([spot], use_channels=[0], minimum_traverse_height_start=ceiling + 1)
    self.assertEqual(sent, [])
    self.assertIsNotNone(pipettes.get_mounted_tip(0))

  async def test_a_model_that_cannot_be_updated_does_not_hide_the_devices_error(self):
    """What the device said is the error worth having; a stale model is only logged."""
    from unittest.mock import AsyncMock, patch

    pipettes, rack, _ = await channels_over_a_rack()
    spot = rack.get_item("A1")
    with (
      patch.object(
        pipettes, "_unchecked_fw_pick_up_tips", AsyncMock(side_effect=RuntimeError("the device"))
      ),
      patch.object(pipettes, "sense_tip_presence", AsyncMock(return_value=[1] + [0] * 7)),
      patch.object(
        pipettes.shaft(0), "mount_tip", unittest.mock.Mock(side_effect=RuntimeError("the model"))
      ),
    ):
      with self.assertRaisesRegex(RuntimeError, "the device"):
        await pipettes.pick_up_tips([spot])

  async def test_a_channel_with_nothing_modelling_it_is_refused(self):
    """A deck given after setup leaves the channels unmodelled: the tip would belong to nothing."""
    pipettes, rack, sent = await channels_over_a_rack()
    pipettes.resources = []
    with self.assertRaises(RuntimeError):
      await pipettes.pick_up_tips([rack.get_item("A1")])
    self.assertIsNotNone(rack.get_item("A1").tip)
    self.assertEqual(sent, [])

  async def test_a_channel_carrying_a_tip_is_refused_another(self):
    from pylabrobot.resources.errors import HasTipError

    pipettes, rack, _ = await channels_over_a_rack()
    await pipettes.pick_up_tips([rack.get_item("A1")])
    with self.assertRaises(HasTipError):
      await pipettes.pick_up_tips([rack.get_item("B1")])

  async def test_a_failed_pickup_moves_only_the_tips_the_channels_sense(self):
    from unittest.mock import AsyncMock, patch

    pipettes, rack, _ = await channels_over_a_rack()
    spots = [rack.get_item("A1"), rack.get_item("B1")]
    tips = [spot.tip for spot in spots]
    with (
      patch.object(pipettes, "_unchecked_fw_pick_up_tips", AsyncMock(side_effect=RuntimeError)),
      patch.object(pipettes, "sense_tip_presence", AsyncMock(return_value=[1, 0] + [0] * 6)),
    ):
      with self.assertRaises(RuntimeError):
        await pipettes.pick_up_tips(spots)
    self.assertIs(pipettes.get_mounted_tip(0), tips[0])
    self.assertIsNone(pipettes.get_mounted_tip(1))
    self.assertIs(tips[1].parent, spots[1])

  async def test_a_failed_pickup_lifts_the_channels_out_of_the_rack(self):
    """A channel a failure leaves below the traverse height comes up to it."""
    from unittest.mock import AsyncMock, patch

    pipettes, rack, _ = await channels_over_a_rack()
    await pipettes.move_stop_disc_to_z_position(0, 250.0)
    with patch.object(pipettes, "_unchecked_fw_pick_up_tips", AsyncMock(side_effect=RuntimeError)):
      with self.assertRaises(RuntimeError):
        await pipettes.pick_up_tips([rack.get_item("A1")])
    # The height the command would have travelled at: as high as a 300 uL tip goes.
    self.assertAlmostEqual(await pipettes.request_stop_disc_z_position(0), 282.8, places=1)

  async def test_a_failed_pickup_leaves_a_channel_above_the_traverse_height_where_it_is(self):
    """The traverse height is a minimum: a channel already above it is not taken down to it."""
    from unittest.mock import AsyncMock, patch

    pipettes, rack, _ = await channels_over_a_rack()
    await pipettes.move_to_safe_z()
    safe = await pipettes.request_stop_disc_z_position(0)
    with patch.object(pipettes, "_unchecked_fw_pick_up_tips", AsyncMock(side_effect=RuntimeError)):
      with self.assertRaises(RuntimeError):
        await pipettes.pick_up_tips([rack.get_item("A1")])
    self.assertAlmostEqual(await pipettes.request_stop_disc_z_position(0), safe, places=1)

  async def test_a_failed_drop_leaves_a_channel_above_the_traverse_height_where_it_is(self):
    from unittest.mock import AsyncMock, patch

    pipettes, rack, _ = await channels_over_a_rack()
    spot = rack.get_item("A1")
    await pipettes.pick_up_tips([spot])
    await pipettes.move_to_safe_z()
    safe = await pipettes.request_stop_disc_z_position(0)
    with patch.object(pipettes, "_unchecked_fw_drop_tips", AsyncMock(side_effect=RuntimeError)):
      with self.assertRaises(RuntimeError):
        await pipettes.drop_tips([spot])
    self.assertAlmostEqual(await pipettes.request_stop_disc_z_position(0), safe, places=1)

  async def test_a_pickup_that_faults_on_one_channel_keeps_the_others_tips(self):
    """Not every pick-up uses every channel: the error names the ones that faulted, by channel.

    The channels cannot be asked here, so what the error says is what the model takes.
    """
    from unittest.mock import AsyncMock, patch

    from pylabrobot.hamilton.star.driver.errors import HardwareError, STARFirmwareError

    pipettes, rack, _ = await channels_over_a_rack()
    spots = [rack.get_item("A1"), rack.get_item("C1")]
    tips = [spot.tip for spot in spots]
    failure = STARFirmwareError(
      errors={
        "Pipetting channel 3": HardwareError(
          message="no tip picked up", trace_information=75, raw_response="", raw_module="P3"
        )
      },
      raw_response="C0TPid0001er99/00 P3/75",
    )
    with (
      patch.object(pipettes, "_unchecked_fw_pick_up_tips", AsyncMock(side_effect=failure)),
      patch.object(pipettes, "sense_tip_presence", AsyncMock(side_effect=RuntimeError)),
    ):
      with self.assertRaises(RuntimeError):
        await pipettes.pick_up_tips(spots, use_channels=[0, 2])
    self.assertIs(pipettes.get_mounted_tip(0), tips[0])
    self.assertIsNone(pipettes.get_mounted_tip(2))
    self.assertIs(tips[1].parent, spots[1])

  async def test_a_cancelled_pickup_moves_only_the_tips_the_channels_sense(self):
    """A cancellation is not an answer: what the channels carry is, and here they carry nothing."""
    import asyncio
    from unittest.mock import AsyncMock, patch

    pipettes, rack, _ = await channels_over_a_rack()
    spots = [rack.get_item("A1"), rack.get_item("B1")]
    tips = [spot.tip for spot in spots]
    with patch.object(
      pipettes, "_unchecked_fw_pick_up_tips", AsyncMock(side_effect=asyncio.CancelledError)
    ):
      with self.assertRaises(asyncio.CancelledError):
        await pipettes.pick_up_tips(spots)
    self.assertIsNone(pipettes.get_mounted_tip(0))
    self.assertIs(tips[0].parent, spots[0])
    self.assertIs(tips[1].parent, spots[1])

  async def test_a_cancelled_drop_leaves_the_tips_the_channels_still_carry(self):
    import asyncio
    from unittest.mock import AsyncMock, patch

    pipettes, rack, _ = await channels_over_a_rack()
    spot = rack.get_item("A1")
    tip = spot.tip
    await pipettes.pick_up_tips([spot])
    with patch.object(
      pipettes, "_unchecked_fw_drop_tips", AsyncMock(side_effect=asyncio.CancelledError)
    ):
      with self.assertRaises(asyncio.CancelledError):
        await pipettes.drop_tips([spot])
    self.assertIs(pipettes.get_mounted_tip(0), tip)
    self.assertIs(tip.parent, pipettes.shaft(0))
    self.assertIsNone(spot.tip)

  async def test_initialization_leaves_no_tips_on_the_channels(self):
    pipettes, rack, _ = await channels_over_a_rack()
    tip = rack.get_item("A1").tip
    await pipettes.pick_up_tips([rack.get_item("A1")])
    await pipettes.initialize()
    self.assertIsNone(pipettes.get_mounted_tip(0))
    self.assertIsNone(tip.parent)

  async def test_initialize_leaves_the_channels_at_minimum_traverse_height_end(self):
    pipettes, _, _ = await channels_over_a_rack()
    send = unittest.mock.AsyncMock(wraps=pipettes._driver.send_command)
    with unittest.mock.patch.object(pipettes._driver, "send_command", send):
      await pipettes.initialize(minimum_traverse_height_end=200.0)
      with self.assertWarns(DeprecationWarning):
        await pipettes.initialize(z_position_at_end_of_a_command=210.0)
    sent = [call.kwargs["te"] for call in send.call_args_list if call.kwargs.get("command") == "DI"]
    self.assertEqual(sent, ["2000", "2100"])


def _answer_pick_ups_as_the_device(pipettes: Pipettes, rack: Any, empty: List[str], other=""):
  """Answer `C0 TP` over the `empty` spots as the device does, `P<n>08/75`, or with `other` in
  their place; the other channels pick their tips up and sense them, until a drop takes them."""
  driver = cast(Any, pipettes._driver)
  answer, deck = driver._answer, driver.deck
  centres = [
    spot.get_location_wrt(deck, "c", "c", "b")
    for spot in rack.get_all_items()
    if spot.name in empty
  ]

  async def answered(module: str, command: str, **kwargs: Any):
    involved = [ch for ch, on in enumerate(kwargs.get("tm", [])) if int(on)]
    if module == "C0" and command == "TP":
      missed = [
        ch
        for ch in involved
        for c in centres
        if abs(int(kwargs["xp"][ch]) / 10 - c.x) < 0.2
        and abs(int(kwargs["yp"][ch]) / 10 - c.y) < 0.2
      ]
      if missed:
        for ch in involved:
          driver.tips_mounted[ch] = ch not in missed
        check_fw_string_error(
          "C0TPid0000er99/00 " + " ".join(f"P{ch + 1}{other or '08/75'}" for ch in missed)
        )
    if module == "C0" and command == "TR":
      for ch in involved:
        driver.tips_mounted[ch] = False
    return await answer(module, command, **kwargs)

  driver._answer = answered


class TestChannelsArePlacedBeforeATipCommand(unittest.IsolatedAsyncioTestCase):
  """Every channel is placed in Y by its width before a `C0 TP` or `C0 TR` into spots, so the
  device moves none aside itself."""

  async def asyncSetUp(self):
    self.pipettes, self.rack, _ = await channels_over_a_rack()
    self.order: List[str] = []
    log = self.pipettes._driver._log_exchange  # type: ignore[attr-defined]

    def recorded(written: str, read: Optional[str]) -> None:
      if written[:4] in ("X0XP", "C0JY", "C0TP", "C0TR"):
        self.order.append(written[:4])
      log(written, read)

    self.pipettes._driver._log_exchange = recorded  # type: ignore[attr-defined]

  async def test_channels_behind_the_batch_are_placed_in_front_of_it_first(self):
    """Channels 6 and 7 stand behind where channel 5 is going; they are moved out first."""
    await self.pipettes.move_to_y_positions(
      {0: 470.0, 1: 400.0, 2: 380.0, 3: 360.0, 4: 340.0, 5: 320.0, 6: 300.0, 7: 290.0}
    )
    self.order.clear()
    spots = [self.rack.get_item(f"{row}1") for row in "ABCDEF"]
    await self.pipettes.pick_up_tips(spots, use_channels=[0, 1, 2, 3, 4, 5])
    self.assertEqual(self.order, ["X0XP", "C0JY", "C0TP"])

  async def test_a_drop_with_a_channel_without_a_tip_moves_nothing(self):
    await self.pipettes.pick_up_tips([self.rack.get_item("A1")], use_channels=[0])
    self.order.clear()
    with self.assertRaises(NoTipError):
      await self.pipettes.drop_tips([self.rack.get_item("D1")], use_channels=[3])
    self.assertEqual(self.order, [])

  async def test_a_drop_into_spots_is_placed_first(self):
    spots = [self.rack.get_item(row + "1") for row in "AB"]
    await self.pipettes.pick_up_tips(spots, use_channels=[0, 1])
    self.order.clear()
    await self.pipettes.drop_tips(spots, use_channels=[0, 1])
    self.assertEqual(self.order, ["X0XP", "C0JY", "C0TR"])


class TestTipCommandsRefuseARackNoHeadCanReach(unittest.IsolatedAsyncioTestCase):
  """A rack under a lid is not picked up from, nor dropped into, and nothing is sent."""

  def setUp(self):
    from pylabrobot.resources import set_tip_tracking

    set_tip_tracking(True)
    self.addCleanup(set_tip_tracking, False)

  async def test_a_pickup_from_a_covered_rack_is_refused(self):
    from pylabrobot.resources.lid import Lid

    pipettes, rack, sent = await channels_over_a_rack()
    rack.lid = Lid("lid", size_x=127.0, size_y=86.0, size_z=10.0, nesting_z_height=2.0)
    with self.assertRaisesRegex(ValueError, "pick up tips from 'rack': it is not available"):
      await pipettes.pick_up_tips(rack["A1:H1"])
    self.assertEqual(sent, [])

  async def test_a_drop_into_a_covered_rack_is_refused(self):
    from pylabrobot.resources.lid import Lid

    pipettes, rack, sent = await channels_over_a_rack()
    await pipettes.pick_up_tips(rack["A1:H1"])
    rack.lid = Lid("lid", size_x=127.0, size_y=86.0, size_z=10.0, nesting_z_height=2.0)
    sent.clear()
    with self.assertRaisesRegex(ValueError, "drop tips into 'rack': it is not available"):
      await pipettes.drop_tips(rack["A1:H1"])
    self.assertEqual(sent, [])


class TestProbeTipPresenceViaPickup(unittest.IsolatedAsyncioTestCase):
  """Spots probed by picking their tips up and putting them back; empty ones answer as a device."""

  async def test_full_spots_are_picked_up_and_put_back(self):
    pipettes, rack, sent = await channels_over_a_rack()
    spots = [rack.get_item(w) for w in ("A1", "B1")]
    found = await pipettes.probe_tip_presence_via_pickup(spots, use_channels=[0, 1])
    self.assertEqual(found, {spot.name: True for spot in spots})
    self.assertEqual([c[:4] for c in sent], ["C0TT", "C0TP", "C0TR"])
    self.assertTrue(all(spot.has_tip() for spot in spots))
    self.assertEqual([pipettes.get_mounted_tip(ch) for ch in (0, 1)], [None, None])

  async def test_an_empty_spot_is_found_and_the_other_tip_goes_back(self):
    pipettes, rack, sent = await channels_over_a_rack()
    spots = [rack.get_item(w) for w in ("A1", "B1")]
    _answer_pick_ups_as_the_device(pipettes, rack, empty=["rack_tipspot_B1"])
    found = await pipettes.probe_tip_presence_via_pickup(spots, use_channels=[0, 1])
    self.assertEqual(found, {spots[0].name: True, spots[1].name: False})
    drop = [c for c in sent if c.startswith("C0TR")]
    self.assertEqual(len(drop), 1)
    self.assertEqual(drop[0].split("&tm")[1].split("&")[0].split()[:2], ["1", "0"])
    self.assertEqual([pipettes.get_mounted_tip(ch) for ch in (0, 1)], [None, None])
    # The model is the caller's to correct: the missed spot still holds its tip there.
    self.assertTrue(spots[1].has_tip())

  async def test_any_other_pick_up_error_is_raised(self):
    pipettes, rack, sent = await channels_over_a_rack()
    spots = [rack.get_item(w) for w in ("A1", "B1")]
    _answer_pick_ups_as_the_device(pipettes, rack, empty=["rack_tipspot_B1"], other="07/76")
    with self.assertRaises(STARFirmwareError):
      await pipettes.probe_tip_presence_via_pickup(spots, use_channels=[0, 1])
    self.assertFalse(any(c.startswith("C0TR") for c in sent))

  async def test_refusals_come_before_anything_moves(self):
    from pylabrobot.resources.errors import HasTipError

    pipettes, rack, sent = await channels_over_a_rack()
    rack.get_item("B1").tracker.remove_tip()
    with self.assertRaisesRegex(ValueError, "holds no tip in"):
      await pipettes.probe_tip_presence_via_pickup([rack.get_item("B1")], use_channels=[0])
    await pipettes.pick_up_tips([rack.get_item("C1")], use_channels=[1])
    sent.clear()
    with self.assertRaises(HasTipError):
      await pipettes.probe_tip_presence_via_pickup([rack.get_item("A1")], use_channels=[1])
    self.assertEqual(sent, [])

  async def test_the_inventory_deals_a_column_two_channels_at_a_time(self):
    pipettes, rack, sent = await channels_over_a_rack()
    column = [rack.get_item(f"{row}1") for row in "ABCDEFGH"]
    _answer_pick_ups_as_the_device(pipettes, rack, empty=["rack_tipspot_F1"])
    found = await pipettes.probe_tip_inventory(column, use_channels=[0, 1])
    self.assertEqual(found, {spot.name: spot.name != "rack_tipspot_F1" for spot in column})
    # Four pick-ups of two; the third's rear tip alone goes back. A refused command is not logged.
    drops = [c.split("&tm")[1].split("&")[0].split()[:2] for c in sent if c.startswith("C0TR")]
    self.assertEqual(drops, [["1", "1"], ["1", "1"], ["1", "0"], ["1", "1"]])
    self.assertEqual([pipettes.get_mounted_tip(ch) for ch in (0, 1)], [None, None])

  def test_only_no_tip_picked_up_on_every_channel_named_is_a_miss(self):
    def raised(response: str) -> Exception:
      try:
        check_fw_string_error(response)
      except Exception as error:
        return error
      raise AssertionError("no error raised")

    self.assertEqual(
      _get_channels_that_met_no_tip(raised("C0TPid0001er99/00 P108/75 P308/75")), [0, 2]
    )
    self.assertIsNone(_get_channels_that_met_no_tip(raised("C0TPid0001er99/00 P108/75 P207/76")))
    self.assertIsNone(_get_channels_that_met_no_tip(raised("C0TPid0001er08/00")))
    self.assertIsNone(_get_channels_that_met_no_tip(RuntimeError("the link dropped")))


class TestWhereATipCommandLeavesTheChannels(unittest.IsolatedAsyncioTestCase):
  """Only the channels a tip command names move, in Z as in Y.

  As the device answers: `C0 TP` on one channel is followed by `rz +2450 +3343 +3343 ...` - the
  traverse height for that channel, and the rest where they already stood.
  """

  def setUp(self):
    from pylabrobot.resources import set_tip_tracking

    set_tip_tracking(True)
    self.addCleanup(set_tip_tracking, False)

  async def test_a_pickup_moves_only_its_own_channel_in_z(self):
    pipettes, rack, _ = await channels_over_a_rack()
    before = await pipettes.request_stop_disc_z_positions()
    tip = rack.get_item("A1").tip
    overhang = tip.get_size_z() - tip.fitting_depth

    await pipettes.pick_up_tips([rack.get_item("A1")])

    # No height given, so it travels as high as this tip can: the disc ends at the drive's top.
    after = await pipettes.request_stop_disc_z_positions()
    self.assertAlmostEqual(
      after[0],
      pipettes.configuration.z_range[1],
      places=1,
      msg="the command ends with the tip's end at the traverse height, so the disc is above it",
    )
    lowest = await pipettes._unchecked_fw_request_lowest_z_positions()
    self.assertAlmostEqual(lowest[0], pipettes.configuration.z_range[1] - overhang, places=1)
    self.assertEqual(
      [after[channel] for channel in range(1, 8)],
      [before[channel] for channel in range(1, 8)],
      "the channels the command does not name stay where they were",
    )

  async def test_a_pickup_brings_the_other_channels_along_in_y(self):
    """The channels share a rail: sent `yp 2418 0000`, a device answers `ry +2418 +2328 ...`."""
    pipettes, rack, _ = await channels_over_a_rack()

    await pipettes.pick_up_tips([rack.get_item("A1")])

    ys = await pipettes.request_y_positions()
    order = [ys[channel] for channel in range(8)]
    for channel in range(7):
      self.assertGreaterEqual(
        round(order[channel] - order[channel + 1], 2),
        pipettes._min_spacing_between(channel, channel + 1),
        f"channels {channel} and {channel + 1} stand too close: {order}",
      )

  async def test_spots_a_pitch_apart_in_floating_point_are_accepted(self):
    # 130.7 - 121.7 is 8.999999999999986 in floating point; the command carries 9.0 mm.
    pipettes, _, _ = await channels_over_a_rack()
    _, ys, _ = pipettes._tip_command_positions(
      {0: Coordinate(300.0, 130.7, 150.0), 1: Coordinate(300.0, 121.7, 150.0)}
    )
    self.assertEqual(ys[:2], [1307, 1217])


class TestTipsOfDifferentKinds(unittest.IsolatedAsyncioTestCase):
  """A command names one tip type, so spots holding different tips go out in separate commands."""

  def setUp(self):
    from pylabrobot.resources import set_tip_tracking

    set_tip_tracking(True)
    self.addCleanup(set_tip_tracking, False)

  async def two_racks(self) -> Tuple[Pipettes, Any, Any, List[str]]:
    """Channels, a 1000 uL rack on track 6, a 300 uL rack on track 16, and the tip commands."""
    from pylabrobot.resources.hamilton import (
      TIP_CAR_480_A00,
      hamilton_96_tiprack_1000uL,
    )

    pipettes, near, sent = await channels_over_a_rack()
    deck = pipettes._driver.deck
    assert deck is not None
    carrier = TIP_CAR_480_A00(name="far_carrier")
    carrier[0] = far = hamilton_96_tiprack_1000uL(name="far_rack")
    deck.assign_child_resource(carrier, track=6)
    return pipettes, far, near, sent

  @staticmethod
  def pickups(sent: List[str]) -> List[str]:
    return [command for command in sent if command.startswith("C0TP")]

  async def test_two_kinds_go_out_as_two_commands_in_ascending_x(self):
    pipettes, far, near, sent = await self.two_racks()
    await pipettes.pick_up_tips(
      [near.get_item("A1"), near.get_item("B1"), far.get_item("C1"), far.get_item("D1")]
    )
    pickups = self.pickups(sent)
    self.assertEqual(len(pickups), 2)
    xs = [int(command[6:11]) for command in pickups]
    self.assertLess(xs[0], xs[1], "the farther left rack is collected first")
    tip_types = [command.split("tt")[1][:2] for command in pickups]
    self.assertNotEqual(tip_types[0], tip_types[1])
    patterns = [re.search(r"tm([01 ]+)", command).group(1) for command in pickups]  # type: ignore
    self.assertEqual(patterns, ["0 0 1 1 0", "1 1 0"], "the 1000 uL spots are on channels 2 and 3")

  async def test_each_channel_carries_the_tip_from_its_own_spot(self):
    pipettes, far, near, _ = await self.two_racks()
    spots = [near.get_item("A1"), far.get_item("C1")]
    tips = [spot.tip for spot in spots]
    await pipettes.pick_up_tips(spots, use_channels=[0, 2])
    self.assertIs(pipettes.get_mounted_tip(0), tips[0])
    self.assertIs(pipettes.get_mounted_tip(2), tips[1])
    self.assertIsNone(pipettes.get_mounted_tip(1))

  async def test_tips_of_two_kinds_are_returned_in_two_commands(self):
    """A `DROP` lowers every tip to one height, so collars that differ cannot share a command."""
    pipettes, far, near, sent = await self.two_racks()
    await pipettes.pick_up_tips([near.get_item("A1"), far.get_item("C1")])
    sent.clear()
    await pipettes.return_tips()
    drops = [command for command in sent if command.startswith("C0TR")]
    self.assertEqual(len(drops), 2)
    self.assertNotEqual(*[re.search(r"tp(\d+)", command).group(1) for command in drops])  # type: ignore

  async def test_tips_of_two_kinds_are_discarded_in_one_command(self):
    """A discard lets go from a height of its own, so the collars need not match."""
    pipettes, far, near, sent = await self.two_racks()
    await pipettes.pick_up_tips([near.get_item("A1"), far.get_item("C1")])
    sent.clear()
    await pipettes.discard_tips()
    drops = [command for command in sent if command.startswith("C0TR")]
    self.assertEqual(len(drops), 1)
    self.assertTrue(drops[0].endswith("ti0"), "let go, rather than dropped into a spot")

  async def test_one_kind_across_two_racks_still_goes_out_as_one_command(self):
    """X alone never splits a command, as legacy sends them."""
    from pylabrobot.resources.hamilton import TIP_CAR_480_A00, hamilton_96_tiprack_300uL

    pipettes, near, sent = await channels_over_a_rack()
    deck = pipettes._driver.deck
    assert deck is not None
    carrier = TIP_CAR_480_A00(name="second_carrier")
    carrier[0] = far = hamilton_96_tiprack_300uL(name="second_rack")
    deck.assign_child_resource(carrier, track=6)

    await pipettes.pick_up_tips([near.get_item("A1"), far.get_item("C1")])
    self.assertEqual(len(self.pickups(sent)), 1)


class TestTipHandlingUntracked(unittest.IsolatedAsyncioTestCase):
  """With tip tracking off a spot is left as it is: a channel collects a fresh tip from it."""

  async def test_an_untracked_spot_keeps_its_tip(self):
    pipettes, rack, _ = await channels_over_a_rack()
    spot = rack.get_item("A1")
    await pipettes.pick_up_tips([spot])
    mounted = pipettes.get_mounted_tip(0)
    self.assertIsNotNone(mounted)
    self.assertIsNotNone(spot.tip)
    self.assertIsNot(spot.tip, mounted)
    await pipettes.return_tips()
    self.assertIsNone(pipettes.get_mounted_tip(0))
    self.assertEqual(len(spot.children), 1)


class TestNestedTipRacksGroundTruth(unittest.IsolatedAsyncioTestCase):
  """The commands for Hamilton's tip racks match recorded runs.

  Each rack on the holders the recordings picked up from, with the channels and with the 96-head,
  as recorded, but for `td`: the recordings carry `td1`, and PyLabRobot sends `td0`, letting the
  firmware take the pick-up process from the tip type. Tip tracking is on, so each tip goes back
  into its spot.
  """

  def setUp(self):
    from pylabrobot.resources import set_tip_tracking

    set_tip_tracking(True)
    self.addCleanup(set_tip_tracking, False)

  async def test_nested_tip_racks_ground_truth(self):
    from pylabrobot.resources.hamilton import (
      hamilton_96_tiprack_10uL_NTR,
      hamilton_96_tiprack_50uL_NTR,
      hamilton_96_tiprack_300uL_NTR,
      hamilton_mfx_carrier_L5_base,
      hamilton_mfx_resourceholder_ntr,
      hamilton_tip_carrier_L5_ntr_a00,
    )

    # rack, tip definition (without its index), pick-up tp, drop tp/tz (stop disc, ti1), NTR site
    tips = {
      "10uL": (hamilton_96_tiprack_10uL_NTR, "tf0tl0219tv00150tg1tu0", "1900", "tp1900tz1820", 0),
      "50uL": (hamilton_96_tiprack_50uL_NTR, "tf0tl0424tv00650tg2tu0", "1920", "tp1920tz1840", 1),
      "300uL": (hamilton_96_tiprack_300uL_NTR, "tf0tl0519tv04000tg2tu0", "1920", "tp1920tz1840", 2),
    }
    # holder, A1 x (0.1 mm), A1 y (0.1 mm) per rack
    holders = {
      "ntr4_module": ("09505", {"10uL": 4340, "50uL": 4340, "300uL": 4340}),
      "ntr_carrier": ("07704", {"10uL": 1458, "50uL": 2418, "300uL": 3378}),
    }

    for holder_name, (xs, a1_y) in holders.items():
      for size, (rack_fn, definition, tp, drop, site) in tips.items():
        with self.subTest(holder=holder_name, tip=size):
          pipettes, _, sent = await channels_over_a_rack()
          deck = pipettes._driver.deck
          assert deck is not None
          module = hamilton_mfx_resourceholder_ntr("ntr4_module")
          deck.assign_child_resource(
            hamilton_mfx_carrier_L5_base("mfx_carrier", modules={3: module}),
            location=Coordinate(932.5, 63, 100),
          )
          ntr_carrier = hamilton_tip_carrier_L5_ntr_a00("ntr_carrier")
          deck.assign_child_resource(ntr_carrier, location=Coordinate(752.5, 63, 100))
          rack = rack_fn(f"{holder_name}_{size}")
          if holder_name == "ntr4_module":
            module.assign_child_resource(resource=rack)
          else:
            ntr_carrier[site] = rack
          sent.clear()

          spots = rack["A1:H1"]
          await pipettes.pick_up_tips(spots)
          await pipettes.drop_tips(spots)
          head96 = pipettes._driver.head96
          assert head96 is not None
          await head96.pick_up_tips(rack)
          await head96.drop_tips(rack)

          tt = sent[0][4:8]
          # As high as this tip can go: the ceiling less its length, from its definition.
          length = re.search(r"tl(\d{4})", definition)
          assert length is not None
          th = 3347 - int(length.group(1))
          xp = " ".join([xs] * 8)
          yp = " ".join(f"{a1_y[size] - 90 * row:04}" for row in range(8))
          self.assertEqual(
            sent,
            [
              f"C0TT{tt}{definition}",
              f"C0TPxp{xp}yp{yp}tm1 1 1 1 1 1 1 1{tt}tp{tp}tz1840th{th}td0",
              f"C0TRxp{xp}yp{yp}tm1 1 1 1 1 1 1 1{drop}th{th}te{th}ti1",
              f"C0EPxs{xs}xd0yh{a1_y[size]}{tt}wu0za1840zh2450ze2450",
              f"C0ERxs{xs}xd0yh{a1_y[size]}za1840zh2450ze2450",
            ],
          )

  async def test_framed_tip_racks_on_tip_carrier_ground_truth(self):
    from pylabrobot.resources.hamilton import (
      TIP_CAR_480BC_A00,
      hamilton_96_tiprack_10uL,
      hamilton_96_tiprack_50uL,
      hamilton_96_tiprack_300uL,
      hamilton_96_tiprack_300uL_filter_slim,
      hamilton_96_tiprack_1000uL_filter,
    )

    # rack, carrier x, site, tip definition (without its index), pick-up tp, drop tp/tz (stop disc,
    # ti1)
    tips = [
      (hamilton_96_tiprack_10uL, 437.5, 0, "tf0tl0219tv00150tg1tu0", "2224", "tp2224tz2144"),
      (hamilton_96_tiprack_50uL, 437.5, 1, "tf0tl0424tv00650tg2tu0", "2244", "tp2244tz2164"),
      (hamilton_96_tiprack_300uL, 572.5, 0, "tf0tl0519tv04000tg2tu0", "2244", "tp2244tz2164"),
      (
        hamilton_96_tiprack_1000uL_filter,
        572.5,
        1,
        "tf1tl0871tv10650tg3tu0",
        "2264",
        "tp2264tz2184",
      ),
      (
        hamilton_96_tiprack_300uL_filter_slim,
        572.5,
        2,
        "tf1tl0870tv03450tg3tu0",
        "2264",
        "tp2264tz2184",
      ),
    ]

    for rack_fn, carrier_x, site, definition, tp, drop in tips:
      with self.subTest(tip=rack_fn.__name__):
        pipettes, _, sent = await channels_over_a_rack()
        deck = pipettes._driver.deck
        assert deck is not None
        deck.unassign_child_resource(deck.get_resource("tip_carrier"))  # where this carrier goes
        carrier = TIP_CAR_480BC_A00("ground_truth_carrier")
        deck.assign_child_resource(carrier, location=Coordinate(carrier_x, 63, 100))
        carrier[site] = rack = rack_fn(rack_fn.__name__)
        sent.clear()

        spots = rack["A1:H1"]
        await pipettes.pick_up_tips(spots)
        await pipettes.drop_tips(spots)
        head96 = pipettes._driver.head96
        assert head96 is not None
        await head96.pick_up_tips(rack)
        await head96.drop_tips(rack)

        tt = sent[0][4:8]
        # As high as this tip can go: the ceiling less its length, from its definition.
        length = re.search(r"tl(\d{4})", definition)
        assert length is not None
        th = 3347 - int(length.group(1))
        # A1 17.9 mm right of the carrier, 145.8 mm back on site 0, sites 96 mm apart (0.1 mm)
        xs, a1_y = f"{round(carrier_x * 10) + 179:05}", 1458 + 960 * site
        xp = " ".join([xs] * 8)
        yp = " ".join(f"{a1_y - 90 * row:04}" for row in range(8))
        self.assertEqual(
          sent,
          [
            f"C0TT{tt}{definition}",
            f"C0TPxp{xp}yp{yp}tm1 1 1 1 1 1 1 1{tt}tp{tp}tz2164th{th}td0",
            f"C0TRxp{xp}yp{yp}tm1 1 1 1 1 1 1 1{drop}th{th}te{th}ti1",
            f"C0EPxs{xs}xd0yh{a1_y}{tt}wu0za2164zh2450ze2450",
            f"C0ERxs{xs}xd0yh{a1_y}za2164zh2450ze2450",
          ],
        )

  async def test_framed_tip_racks_on_mfx_tip_module_ground_truth(self):
    from pylabrobot.resources.hamilton import (
      hamilton_96_tiprack_10uL,
      hamilton_96_tiprack_50uL,
      hamilton_96_tiprack_300uL,
      hamilton_96_tiprack_300uL_filter_slim,
      hamilton_96_tiprack_1000uL_filter,
      hamilton_mfx_carrier_L5_base,
      hamilton_mfx_tiprackholder_standard,
    )

    # rack, MFX slot, tip definition (without its index), pick-up tp, drop tp/tz (stop disc, ti1)
    tips = [
      (hamilton_96_tiprack_10uL, 0, "tf0tl0219tv00150tg1tu0", "2222", "tp2222tz2142"),
      (hamilton_96_tiprack_50uL, 1, "tf0tl0424tv00650tg2tu0", "2242", "tp2242tz2162"),
      (hamilton_96_tiprack_300uL, 4, "tf0tl0519tv04000tg2tu0", "2242", "tp2242tz2162"),
      (hamilton_96_tiprack_1000uL_filter, 0, "tf1tl0871tv10650tg3tu0", "2262", "tp2262tz2182"),
      (hamilton_96_tiprack_300uL_filter_slim, 1, "tf1tl0870tv03450tg3tu0", "2262", "tp2262tz2182"),
    ]

    for rack_fn, slot, definition, tp, drop in tips:
      with self.subTest(tip=rack_fn.__name__):
        pipettes, _, sent = await channels_over_a_rack()
        deck = pipettes._driver.deck
        assert deck is not None
        module = hamilton_mfx_tiprackholder_standard("tip_module")
        deck.assign_child_resource(
          hamilton_mfx_carrier_L5_base("mfx_carrier", modules={slot: module}),
          location=Coordinate(752.5, 63, 100),
        )
        rack = rack_fn(rack_fn.__name__)
        module.assign_child_resource(rack)
        sent.clear()

        spots = rack["A1:H1"]
        await pipettes.pick_up_tips(spots)
        await pipettes.drop_tips(spots)
        head96 = pipettes._driver.head96
        assert head96 is not None
        await head96.pick_up_tips(rack)
        await head96.drop_tips(rack)

        tt = sent[0][4:8]
        # As high as this tip can go: the ceiling less its length, from its definition.
        length = re.search(r"tl(\d{4})", definition)
        assert length is not None
        th = 3347 - int(length.group(1))
        # A1 146.0 mm back on slot 0, slots 96 mm apart (0.1 mm)
        xs, a1_y = "07705", 1460 + 960 * slot
        xp = " ".join([xs] * 8)
        yp = " ".join(f"{a1_y - 90 * row:04}" for row in range(8))
        self.assertEqual(
          sent,
          [
            f"C0TT{tt}{definition}",
            f"C0TPxp{xp}yp{yp}tm1 1 1 1 1 1 1 1{tt}tp{tp}tz2162th{th}td0",
            f"C0TRxp{xp}yp{yp}tm1 1 1 1 1 1 1 1{drop}th{th}te{th}ti1",
            f"C0EPxs{xs}xd0yh{a1_y}{tt}wu0za2162zh2450ze2450",
            f"C0ERxs{xs}xd0yh{a1_y}za2162zh2450ze2450",
          ],
        )


def travel_time(distance: float, speed: float, acceleration: float) -> float:
  """How long a trapezoidal move takes, in seconds: the simulator's timing, worked independently."""
  if distance * acceleration < speed * speed:
    return 2 * math.sqrt(distance / acceleration)
  return distance / speed + speed / acceleration


class TestSimulatedMotionTime(unittest.IsolatedAsyncioTestCase):
  """A simulated move owes the time its drives would take, and the next command waits it out.

  The clock is a mock, so what is checked is what would have been waited, not how long it took.
  """

  async def asyncSetUp(self):
    patcher = unittest.mock.patch("asyncio.sleep", new_callable=unittest.mock.AsyncMock)
    self.sleep = patcher.start()
    self.addCleanup(patcher.stop)

  async def timed_channels(self, simulate_motion_time: bool) -> Pipettes:
    """The channels of a simulated device keeping time at its full rate, with nothing owed."""
    driver = STARSimulationDriver(
      deck=STARDeck(),
      declared_configuration_json=RECORDING_STAR,
      simulate_motion_time=simulate_motion_time,
      motion_time_scale=1.0,
    )
    await driver.setup()
    assert driver.pipettes is not None
    await driver.pay_motion_time()
    self.sleep.reset_mock()
    return driver.pipettes

  async def test_a_z_move_is_waited_out_before_the_next_command(self):
    pipettes = await self.timed_channels(simulate_motion_time=True)
    z = await pipettes.request_stop_disc_z_position(0)
    await pipettes.move_stop_disc_to_z_position(0, z - 50.0)
    self.sleep.assert_not_awaited()

    await pipettes.request_stop_disc_z_position(0)
    self.sleep.assert_awaited_once()
    waited = self.sleep.await_args_list[0].args[0]
    expected = travel_time(50.0, pipettes.default_z_speed, pipettes.default_z_acceleration)
    self.assertAlmostEqual(waited, expected, places=3)

  async def test_channels_moving_together_take_as_long_as_the_farthest(self):
    pipettes = await self.timed_channels(simulate_motion_time=True)
    last = pipettes.num_channels - 1
    ys = await pipettes.request_y_positions()
    await pipettes.move_to_y_positions({0: ys[0] + 30.0, last: ys[last] - 10.0})
    await pipettes.request_y_positions()
    self.sleep.assert_awaited_once()
    self.assertAlmostEqual(
      self.sleep.await_args_list[0].args[0],
      30.0 / pipettes.default_y_speed,
      places=3,
    )

  async def test_nothing_is_waited_when_the_device_keeps_no_time(self):
    pipettes = await self.timed_channels(simulate_motion_time=False)
    z = await pipettes.request_stop_disc_z_position(0)
    await pipettes.move_stop_disc_to_z_position(0, z - 50.0)
    await pipettes.request_stop_disc_z_position(0)
    self.sleep.assert_not_awaited()

  async def test_the_default_is_a_quarter_of_the_device_time(self):
    driver = STARSimulationDriver(
      deck=STARDeck(), declared_configuration_json=RECORDING_STAR, simulate_motion_time=True
    )
    driver.owe_motion_time(2.0)
    await driver.pay_motion_time()
    self.sleep.assert_awaited_once_with(0.5)


class TestPressureMonitoring(unittest.IsolatedAsyncioTestCase):
  """The pressure sensor and TADM commands, answered with replies recorded from a device."""

  async def asyncSetUp(self):
    self.pipettes, _ = await channels(width=REPORTED_WIDTH, positions=FRONTMOST)
    self.send = unittest.mock.AsyncMock(return_value="")
    self.pipettes._driver.send_command = self.send  # type: ignore[assignment]

  def answer(self, *replies: str) -> None:
    self.send.side_effect = list(replies)

  async def test_request_channel_pressure(self):
    self.answer("P8RPid0001rp-0123")
    self.assertEqual(await self.pipettes.request_channel_pressure(7), -123)
    self.assertEqual(self.send.call_args.kwargs, {"module": "P8", "command": "RP"})

  async def test_auto_adjust_pressure_sensors(self):
    await self.pipettes.auto_adjust_pressure_sensors(use_channels=[6, 7])
    self.assertEqual(
      [c.kwargs for c in self.send.call_args_list],
      [{"module": "P7", "command": "AC"}, {"module": "P8", "command": "AC"}],
    )

  async def test_set_tadm_limit_curves(self):
    # the band a device stored and read back with `QR`, and its `QQ` reply: index 1
    lower = "0000 -0064 0010 -0108 0021 -0196 0032 -0211 0043 -0216 0053 -0201 0064 -0226 0075 -0230 0086 -0240 0097 -0250 0107 -0206 0118 -0211 0129 -0216 0140 -0226 0151 -0226 0161 -0230 0172 -0240 0183 -0201 0194 -0191 0205 -0191"
    upper = "0000 +0056 0010 +0012 0021 -0076 0032 -0091 0043 -0096 0053 -0081 0064 -0106 0075 -0110 0086 -0120 0097 -0130 0107 -0086 0118 -0091 0129 -0096 0140 -0106 0151 -0106 0161 -0110 0172 -0120 0183 -0081 0194 -0071 0205 -0071"
    self.answer("", "", "", "", "", "P6QQid0260qq0020 0020 0001")
    indices = await self.pipettes.set_tadm_limit_curves(
      use_channels=[5],
      name="TIGHTBAND",
      sample_indices=[int(v) for v in lower.split()[::2]],
      lower_pressures=[float(v) for v in lower.split()[1::2]],
      upper_pressures=[float(v) for v in upper.split()[1::2]],
    )
    self.assertEqual(indices, [1])
    sent = [c.kwargs for c in self.send.call_args_list]
    name = "TIGHTBAND000000000000000000000000000"
    self.assertEqual(
      sent[0], {"module": "P6", "command": "AG", "gd": name, "gb": "0020", "gc": "0020"}
    )
    writes = [(c["ga"], c["ll"]) for c in sent if c["command"] == "AR"]
    self.assertEqual(writes, [("0", "0000"), ("0", "0018"), ("1", "0000"), ("1", "0018")])
    for edge, band in (("0", lower), ("1", upper)):
      self.assertEqual(" ".join(c["gr"] for c in sent if c.get("ga") == edge), band)
    self.assertEqual(sent[-1], {"module": "P6", "command": "QQ", "gd": name})

  async def test_set_tadm_limit_curves_refuses_a_bad_band(self):
    good: Dict[str, Any] = {"use_channels": [5], "name": "BAND", "sample_indices": [0, 10]}
    bad_bands: List[Dict[str, Any]] = [
      {**good, "name": "band", "lower_pressures": [0.0, 0.0], "upper_pressures": [1.0, 1.0]},
      {
        **good,
        "sample_indices": [10, 0],
        "lower_pressures": [0.0, 0.0],
        "upper_pressures": [1.0, 1.0],
      },
      {**good, "lower_pressures": [0.0], "upper_pressures": [1.0, 1.0]},
      {**good, "lower_pressures": [2.0, 0.0], "upper_pressures": [1.0, 1.0]},
      {**good, "lower_pressures": [0.0, 0.0], "upper_pressures": [1.0, 10000.0]},
    ]
    for bad in bad_bands:
      with self.subTest(bad=bad), self.assertRaises(ValueError):
        await self.pipettes.set_tadm_limit_curves(**bad)
    self.send.assert_not_called()

  async def test_set_tadm_modes_takes_a_mode_per_channel(self):
    await self.pipettes.set_tadm_modes([0, 1], [True, False])
    sent = [(c.kwargs["module"], c.kwargs["af"]) for c in self.send.call_args_list]
    self.assertEqual(sent, [("P1", "1"), ("P2", "0")])
    with self.assertRaises(ValueError):
      await self.pipettes.set_tadm_modes([0, 1], [True])

  async def test_set_tadm_mode_is_deprecated(self):
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.set_tadm_mode(7)
    self.assertEqual(self.send.call_args.kwargs, {"module": "P8", "command": "AF", "af": "1"})

  async def test_set_and_request_tadm_modes(self):
    await self.pipettes.set_tadm_modes([7], [True])
    self.assertEqual(self.send.call_args.kwargs, {"module": "P8", "command": "AF", "af": "1"})
    await self.pipettes.set_tadm_modes([7], [False])
    self.assertEqual(self.send.call_args.kwargs["af"], "0")
    self.answer("P7QFid0001qf1", "P8QFid0002qf0")
    self.assertEqual(await self.pipettes.request_tadm_modes(use_channels=[6, 7]), [True, False])

  async def test_fifos_and_limit_curves_take_a_list_of_channels(self):
    await self.pipettes.clear_tadm_fifos(use_channels=[0, 7])
    sent = [c.kwargs for c in self.send.call_args_list]
    self.assertEqual(sent, [{"module": "P1", "command": "AN"}, {"module": "P8", "command": "AN"}])
    self.send.reset_mock()
    await self.pipettes.reset_tadm_limit_curves(use_channels=[0, 7])
    sent = [c.kwargs for c in self.send.call_args_list]
    self.assertEqual(sent, [{"module": "P1", "command": "AQ"}, {"module": "P8", "command": "AQ"}])
    with self.assertRaises(ValueError):
      await self.pipettes.reset_tadm_limit_curves(use_channels=[7, 7])

  async def test_one_channel_tadm_helpers_are_deprecated(self):
    self.answer("P8QFid0001qf1")
    with self.assertWarns(DeprecationWarning):
      self.assertTrue(await self.pipettes.request_tadm_mode(7))
    self.send.side_effect = None
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.clear_tadm_fifo(7)
    self.assertEqual(self.send.call_args.kwargs, {"module": "P8", "command": "AN"})
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.reset_tadm_limit_curves(7)
    self.assertEqual(self.send.call_args.kwargs, {"module": "P8", "command": "AQ"})
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.reset_tadm_limit_curves(channel=6)
    self.assertEqual(self.send.call_args.kwargs, {"module": "P7", "command": "AQ"})
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.auto_adjust_pressure_sensor(7)
    self.assertEqual(self.send.call_args.kwargs, {"module": "P8", "command": "AC"})
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.start_tadm_monitoring(
        7, storage_level="errors_only", limit_curve_index=5, measurement_id="REF0"
      )
    self.assertEqual(
      self.send.call_args.kwargs,
      {"module": "P8", "command": "BG", "gi": "005", "gj": "1", "gk": "1", "nr": "REF0"},
    )
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.stop_tadm_monitoring(7)
    self.assertEqual(self.send.call_args.kwargs, {"module": "P8", "command": "BH"})

  async def test_a_list_and_the_deprecated_channel_together_are_refused(self):
    for method in (
      self.pipettes.reset_tadm_limit_curves,
      self.pipettes.start_tadm_monitoring,
      self.pipettes.stop_tadm_monitoring,
    ):
      with self.subTest(method=method.__name__), self.assertRaises(ValueError):
        await method(use_channels=[6], channel=7)
    self.send.assert_not_called()

  async def test_monitoring_session(self):
    await self.pipettes.start_tadm_monitoring(use_channels=[6, 7])
    self.assertEqual(
      [c.kwargs for c in self.send.call_args_list],
      [
        {"module": "P7", "command": "BG", "gi": "000", "gj": "1", "gk": "2"},
        {"module": "P8", "command": "BG", "gi": "000", "gj": "1", "gk": "2"},
      ],
    )
    self.send.reset_mock()
    await self.pipettes.start_tadm_monitoring(
      use_channels=[6, 7],
      tadm_storage_level="errors_only",
      limit_curve_indices=[5, 0],
      measurement_ids=["REF0", "REF1"],
    )
    self.assertEqual(
      [c.kwargs for c in self.send.call_args_list],
      [
        {"module": "P7", "command": "BG", "gi": "005", "gj": "1", "gk": "1", "nr": "REF0"},
        {"module": "P8", "command": "BG", "gi": "000", "gj": "1", "gk": "1", "nr": "REF1"},
      ],
    )
    self.send.reset_mock()
    await self.pipettes.stop_tadm_monitoring(use_channels=[6, 7])
    self.assertEqual(
      [c.kwargs for c in self.send.call_args_list],
      [{"module": "P7", "command": "BH"}, {"module": "P8", "command": "BH"}],
    )

  async def test_monitoring_rejects_what_the_firmware_cannot_do(self):
    for kwargs in (
      {"limit_curve_indices": [1000]},
      {"measurement_ids": ["TOOLONG"]},
      {"tadm_monitoring": False, "tadm_storage_level": "errors_only"},
      {"tadm_monitoring": False, "tadm_storage_level": "all"},
    ):
      with self.subTest(**kwargs), self.assertRaises(ValueError):
        await self.pipettes.start_tadm_monitoring(use_channels=[7], **kwargs)
    self.send.assert_not_called()

  async def test_read_tadm_curves(self):
    self.answer(
      "P8QMid0001qm1",
      "P8QLid0002qm1ql0003 0001 0000 0000 0000nrMHD0gd00000000-0000-0000-0000-000000000000",
      "P8QNid0003qn-0439",
      "P8QNid0004qn-0434",
      "P8QNid0005qn+0012",
    )
    (curve,) = await self.pipettes.read_tadm_curves([7], points_per_read=1)
    self.assertEqual(curve, TADMCurve("MHD0", "dispense", False, [-439, -434, 12]))

  async def test_read_tadm_curves_in_batches(self):
    self.answer(
      "P8QMid1qm1",
      "P8QLid2qm1ql0005 0000 0000 0000 0000nrAAAAgd00000000-0000-0000-0000-000000000000",
      "P8QNid3qn-0439 -0434 -0434",
      "P8QNid4qn-0439 +0012",
    )
    (curve,) = await self.pipettes.read_tadm_curves([7], points_per_read=3)
    self.assertEqual(curve, TADMCurve("AAAA", "aspirate", False, [-439, -434, -434, -439, 12]))
    qn = [call.kwargs for call in self.send.call_args_list if call.kwargs["command"] == "QN"]
    self.assertEqual([(c["li"], c["ln"]) for c in qn], [("0000", "03"), ("0003", "02")])

  async def test_read_tadm_curves_from_an_empty_fifo(self):
    self.answer("P8QMid0001qm0")
    self.assertEqual(await self.pipettes.read_tadm_curves([7]), [None])

  async def test_read_tadm_curve_is_deprecated(self):
    self.answer("P8QMid0001qm0")
    with self.assertWarns(DeprecationWarning):
      self.assertIsNone(await self.pipettes.read_tadm_curve(7))


class TestAspirateFirmware(unittest.IsolatedAsyncioTestCase):
  """`C0 AS` as legacy sends it: every field in the same order, at the same width."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []

    async def recorded(module: str, command: str, **kwargs: Any):
      for swallowed in ("fmt", "read_timeout", "subsystem", "tip_pattern"):
        kwargs.pop(swallowed, None)
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_the_raw_aspirate_is_legacy_aspirate_pip_to_the_character(self):
    n = 2
    await self.pipettes._unchecked_fw_aspirate(
      tip_pattern=[True, True],
      aspiration_type=[0] * n,
      x_positions=[1234] * n,
      y_positions=[2160, 1980],
      minimum_traverse_height_start=2450,
      minimum_z_end_position=2450,
      lld_search_height=[1500] * n,
      clot_detection_height=[60] * n,
      liquid_surface_no_lld=[1200] * n,
      pull_out_distance_transport_air=[100] * n,
      second_section_height=[32] * n,
      second_section_ratio=[6180] * n,
      minimum_height=[1000] * n,
      immersion_depth=[0] * n,
      immersion_depth_direction=[0] * n,
      surface_following_distance=[0] * n,
      aspiration_volumes=[1000] * n,
      aspiration_speed=[1000] * n,
      transport_air_volume=[0] * n,
      blow_out_air_volume=[0] * n,
      pre_wetting_volume=[0] * n,
      lld_mode=[0] * n,
      clld_sensitivity=[1] * n,
      plld_sensitivity=[1] * n,
      aspirate_position_above_z_touch_off=[0] * n,
      detection_height_difference_for_dual_lld=[0] * n,
      swap_speed=[1000] * n,
      settling_time=[0] * n,
      mix_volume=[0] * n,
      mix_cycles=[0] * n,
      mix_position_from_liquid_surface=[0] * n,
      mix_speed=[1000] * n,
      mix_surface_following_distance=[0] * n,
      limit_curve_index=[0] * n,
      tadm_algorithm=False,
      recording_mode=0,
      use_2nd_section_aspiration=[False] * n,
      retract_height_over_2nd_section_to_empty_tip=[60] * n,
      dispensation_speed_during_emptying_tip=[500] * n,
      dosing_drive_speed_during_2nd_section_search=[500] * n,
      z_drive_speed_during_2nd_section_search=[300] * n,
      cup_upper_edge=[0] * n,
    )
    self.assertEqual(
      self.sent,
      [
        "C0ASat0 0tmTrue Truexp01234 01234yp2160 1980th2450te2450lp1500 1500ch060 060zl1200 1200"
        "po0100 0100zu0032 0032zr06180 06180zx1000 1000ip0000 0000it0 0fp0000 0000av01000 01000"
        "as1000 1000ta000 000ba0000 0000oa000 000lm0 0ll1 1lv1 1zo000 000ld00 00de1000 1000wt00 00"
        "mv00000 00000mc00 00mp000 000ms1000 1000mh0000 0000gi000 000gj0gk0lk0 0ik0060 0060"
        "sd0500 0500se0500 0500sz0300 0300io0000 0000"
      ],
    )

  def test_z_touch_is_the_firmwares_fourth_lld_mode(self):
    self.assertEqual(Pipettes.LLDMode.ZTOUCH.value, 4)


class TestLiquidClassLookup(unittest.TestCase):
  """Every Hamilton tip finds its class, the ones without a filter included."""

  def test_every_tip_size_maps_to_a_class(self):
    from pylabrobot.hamilton.star.liquid_classes import get_star_liquid_class
    from pylabrobot.resources.hamilton import tip_creators
    from pylabrobot.resources.liquid import Liquid

    # The 50 uL tips have water classes with a blow-out only; the rest have the plain surface one.
    for creator, blow_out in (
      (tip_creators.hamilton_tip_10uL, False),
      (tip_creators.hamilton_tip_10uL_filter, False),
      (tip_creators.hamilton_tip_50uL, True),
      (tip_creators.hamilton_tip_50uL_filter, True),
      (tip_creators.hamilton_tip_300uL, False),
      (tip_creators.hamilton_tip_300uL_filter, False),
      (tip_creators.hamilton_tip_300uL_filter_slim, False),
      (tip_creators.hamilton_tip_300uL_filter_ultrawide, False),
      (tip_creators.hamilton_tip_1000uL, False),
      (tip_creators.hamilton_tip_1000uL_filter, False),
      (tip_creators.hamilton_tip_1000uL_filter_wide, False),
      (tip_creators.hamilton_tip_1000uL_filter_ultrawide, False),
    ):
      tip = creator("tip")
      with self.subTest(tip=creator.__name__):
        found = get_star_liquid_class(
          tip_volume=tip.maximal_volume,
          is_core=False,
          is_tip=True,
          has_filter=tip.has_filter,
          liquid=Liquid.WATER,
          jet=False,
          blow_out=blow_out,
        )
        self.assertIsNotNone(found)


class TestAspirateInOneMove(unittest.IsolatedAsyncioTestCase):
  """One `C0 AS` from mm and uL: the fields it fills, the defaults it takes, what it refuses."""

  async def asyncSetUp(self):
    from pylabrobot.resources.hamilton.tip_creators import hamilton_tip_300uL_filter

    self.pipettes = await simulated_channels()
    self.tip = hamilton_tip_300uL_filter("tip")
    self.pipettes.get_mounted_tip = unittest.mock.Mock(return_value=self.tip)  # type: ignore[method-assign]
    self.fw = unittest.mock.AsyncMock()
    self.pipettes._unchecked_fw_aspirate = self.fw  # type: ignore[method-assign]
    self.pipettes._record_after_command = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    self.locations = [Coordinate(300.0, 300.0, 150.0), Coordinate(300.0, 291.0, 150.0)]
    self.floors = [120.0, 120.0]
    self.searches = [180.0, 180.0]

  def sent(self) -> Mapping[str, Any]:
    """The fields of the one command sent."""
    assert self.fw.await_args is not None
    return self.fw.await_args.kwargs

  async def test_defaults_are_legacys_but_the_swap_speed_and_the_fields_are_tenths(self):
    await self.pipettes._aspirate_in_one_move(
      [0, 1], self.locations, self.searches, self.floors, [100.0, 50.0]
    )
    self.fw.assert_awaited_once()
    sent = self.sent()
    traverse = round(self.pipettes.default_minimum_traverse_height * 10)
    # Laid out as legacy lays them out: one trailing unused entry when not every channel is listed.
    self.assertEqual(sent["tip_pattern"], [True, True, False])
    self.assertEqual((sent["x_positions"], sent["y_positions"]), ([3000, 3000, 0], [3000, 2910, 0]))
    self.assertEqual(sent["aspiration_volumes"], [1000, 500])
    self.assertEqual(sent["aspiration_speed"], [1000, 1000])
    self.assertEqual(sent["liquid_surface_no_lld"], [1500, 1500])
    self.assertEqual(sent["minimum_height"], [1200, 1200])
    self.assertEqual(sent["lld_search_height"], [1800, 1800])
    self.assertEqual(sent["lld_mode"], [0, 0])
    self.assertEqual(
      (sent["minimum_traverse_height_start"], sent["minimum_z_end_position"]), (traverse, traverse)
    )
    self.assertEqual(sent["pull_out_distance_transport_air"], [100, 100])
    self.assertEqual(
      (sent["second_section_height"], sent["second_section_ratio"]), ([32, 32], [6180, 6180])
    )
    self.assertEqual((sent["swap_speed"], sent["settling_time"]), ([40, 40], [0, 0]))
    self.assertEqual((sent["immersion_depth"], sent["immersion_depth_direction"]), ([0, 0], [0, 0]))
    self.assertEqual(sent["use_2nd_section_aspiration"], [False, False])
    self.assertEqual(
      (
        sent["dispensation_speed_during_emptying_tip"],
        sent["z_drive_speed_during_2nd_section_search"],
      ),
      ([500, 500], [300, 300]),
    )
    self.pipettes._record_after_command.assert_awaited_once()  # type: ignore[attr-defined]

  async def test_a_mix_with_auto_surface_following_is_refused_unresolved(self):
    from pylabrobot.lib.liquid_handling.mix import Mix

    auto_mix = Mix(volume=10.0, repetitions=2, flow_rate=50.0, auto_surface_following=True)
    with self.assertRaises(ValueError):
      await self.pipettes._aspirate_in_one_move(
        [0, 1], self.locations, self.searches, self.floors, [10.0, 10.0], pre_mixes=[auto_mix, None]
      )
    self.fw.assert_not_awaited()

  async def test_tadm_storage_without_tadm_monitoring_is_refused(self):
    with self.assertRaises(ValueError):
      await self.pipettes._aspirate_in_one_move(
        [0, 1], self.locations, self.searches, self.floors, [10.0, 10.0], tadm_storage_level="all"
      )
    self.fw.assert_not_awaited()

  async def test_wells_a_pitch_apart_in_floating_point_are_accepted(self):
    # 145.7 - 136.7 is 8.999999999999986 in floating point; the firmware gets 9.0 mm.
    locations = [Coordinate(300.0, 145.7, 150.0), Coordinate(300.0, 136.7, 150.0)]
    await self.pipettes._aspirate_in_one_move(
      [0, 1], locations, self.searches, self.floors, [10.0, 10.0]
    )
    self.assertEqual(self.sent()["y_positions"], [1457, 1367, 0])

  async def test_both_traverse_heights_are_any_the_tips_reach(self):
    await self.pipettes._aspirate_in_one_move(
      [0, 1],
      self.locations,
      self.searches,
      self.floors,
      [10.0, 10.0],
      minimum_traverse_height_start=150.0,
      minimum_traverse_height_end=180.0,
    )
    sent = self.sent()
    self.assertEqual(
      (sent["minimum_traverse_height_start"], sent["minimum_z_end_position"]), (1500, 1800)
    )
    with self.assertRaises(ValueError):
      await self.pipettes._aspirate_in_one_move(
        [0, 1],
        self.locations,
        self.searches,
        self.floors,
        [10.0, 10.0],
        minimum_traverse_height_end=400.0,
      )

  async def test_a_negative_immersion_depth_is_sent_as_a_direction(self):
    await self.pipettes._aspirate_in_one_move(
      [0, 1],
      self.locations,
      self.searches,
      self.floors,
      [10.0, 10.0],
      immersion_depths=[-1.5, 2.0],
    )
    sent = self.sent()
    self.assertEqual(
      (sent["immersion_depth"], sent["immersion_depth_direction"]), ([15, 20], [1, 0])
    )

  async def test_z_touch_is_sent_with_a_warning(self):
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes._aspirate_in_one_move(
        [0, 1],
        self.locations,
        self.searches,
        self.floors,
        [10.0, 10.0],
        lld_modes=[Pipettes.LLDMode.ZTOUCH, Pipettes.LLDMode.OFF],
      )
    self.assertIn("channels [0]", logs.output[0])
    self.assertEqual(self.sent()["lld_mode"], [4, 0])

  async def test_what_the_tip_holds_counts_towards_its_capacity(self):
    self.tip.tracker.set_volume(310.0)
    with self.assertRaises(ValueError) as refused:
      await self.pipettes._aspirate_in_one_move(
        [0, 1],
        self.locations,
        self.searches,
        self.floors,
        [40.0, 10.0],
        transport_air_volumes=[20.0, 0.0],
      )
    self.assertIn(
      "370.0 uL with its transport air, 310.0 uL in the tip already", str(refused.exception)
    )
    self.fw.assert_not_awaited()

  async def test_refusals_come_before_anything_is_sent(self):
    over = self.tip.maximal_volume
    ten = [10.0, 10.0]
    refusals: List[Tuple[List[float], Dict[str, Any], str]] = [
      ([over, 10.0], {"transport_air_volumes": [5.0, 0.0]}, "over its tip's"),
      ([10.0], {}, "one entry per channel"),
      (ten, {"flow_rates": [0.0, 10.0]}, "flow_rates"),
      (ten, {"clld_sensitivities": [5, 1]}, "clld_sensitivities"),
    ]
    for volumes, kwargs, message in refusals:
      with self.assertRaises(ValueError, msg=message) as refused:
        await self.pipettes._aspirate_in_one_move(
          [0, 1], self.locations, self.searches, self.floors, volumes, **kwargs
        )
      self.assertIn(message, str(refused.exception))
    self.pipettes.get_mounted_tip = unittest.mock.Mock(return_value=None)  # type: ignore[method-assign]
    with self.assertRaises(RuntimeError):
      await self.pipettes._aspirate_in_one_move(
        [0, 1], self.locations, self.searches, self.floors, [10.0, 10.0]
      )
    self.fw.assert_not_awaited()


class TestBlowOutAirDraw(unittest.IsolatedAsyncioTestCase):
  """`Px DC`: the raw command as the firmware takes it, the checked layer from uL."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []

    async def recorded(module: str, command: str, **kwargs: Any):
      for swallowed in ("fmt", "read_timeout", "subsystem", "tip_pattern"):
        kwargs.pop(swallowed, None)
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_the_raw_draw_carries_the_five_fields(self):
    await self.pipettes._unchecked_fw_aspirate_blow_out_air(0, 640, 100, 5303, 73, 5)
    self.assertEqual(self.sent, ["P1DCdh0640de100dv05303dr073dw5"])

  async def test_the_checked_draw_converts_and_moves_the_piston_model(self):
    self.pipettes.piston_positions = [0.0] * self.pipettes.num_channels
    drawn = await self.pipettes._aspirate_blow_out_air(1, 30.0)
    # 30 uL is 640 increments of the dispensing drive, at 14.5 mm/s and the drive's defaults.
    self.assertEqual(self.sent, ["P2DCdh0640de100dv05303dr073dw5"])
    self.assertEqual(drawn, 30.0)
    self.assertEqual(self.pipettes.piston_positions[1], 30.0)

  async def test_more_than_one_draw_takes_is_refused_before_anything_is_sent(self):
    with self.assertRaises(ValueError):
      await self.pipettes._aspirate_blow_out_air(0, 500.0)
    with self.assertRaises(ValueError):
      await self.pipettes._aspirate_blow_out_air(0, 10.0, current_limit=8)
    self.assertEqual(self.sent, [])


class TestEmptyTip(unittest.IsolatedAsyncioTestCase):
  """`Px DS`: the piston moved where the tip stands, read before and after each move."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.driver = cast(STARSimulationDriver, self.pipettes._driver)
    self.sent: List[str] = []
    answer = self.pipettes._driver.send_command

    async def recorded(module: str, command: str, **kwargs: Any):
      shown = {k: v for k, v in kwargs.items() if k not in ("fmt", "read_timeout", "subsystem")}
      self.sent.append(assemble_command(module=module, command=command, id_=None, **shown))
      await asyncio.sleep(0)  # a reply takes time, so the other channels' commands go meanwhile
      return await answer(module=module, command=command, **kwargs)

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_the_raw_move_carries_the_five_fields(self):
    await self.pipettes._unchecked_fw_dispensing_drive_move(0, -960, 4267, 64, 5)
    await self.pipettes._unchecked_fw_dispensing_drive_move(1, 960, 4267, 64, 5)
    self.assertEqual(self.sent, ["P1DSds00960dt1dv04267dr064dw5", "P2DSds00960dt0dv04267dr064dw5"])

  async def test_the_moves_are_the_ones_legacy_sends(self):
    from pylabrobot.legacy.liquid_handling.backends.hamilton.STAR_backend import STARBackend

    legacy = STARBackend()
    legacy._num_channels = 8
    legacy_sent: List[str] = []
    standing = {"rd": 0}

    async def legacy_send(module: str, command: str, **kwargs: Any):
      kwargs.pop("fmt", None)
      legacy_sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))
      if command == "DS":
        moved = int(kwargs["ds"]) * (1 if kwargs["dt"] == "0" else -1)
        standing["rd"] += moved
      return dict(standing)

    legacy.send_command = legacy_send  # type: ignore[method-assign, assignment]
    await legacy.empty_tip(channel_idx=2)
    await self.pipettes.empty_tip(2)
    self.assertEqual([s for s in self.sent if "DS" in s], [s for s in legacy_sent if "DS" in s])
    self.assertEqual(
      [s for s in self.sent if "DS" in s],
      ["P3DSds00960dt1dv04267dr064dw5", "P3DSds00960dt0dv04267dr064dw5"],
    )

  async def test_an_empty_returns_the_piston_to_rest_by_default(self):
    await self.pipettes.empty_tip(0)
    self.assertEqual([s[:4] for s in self.sent], ["P1RD", "P1DS", "P1RD", "P1RD", "P1DS", "P1RD"])
    self.assertEqual(self.pipettes.piston_positions[0], 0.0)
    self.assertEqual(self.driver.dispensing_drive_uL[0], 0.0)

  async def test_without_the_reset_the_piston_stays_at_the_bottom(self):
    self.driver.dispensing_drive_uL[0] = 100.0
    await self.pipettes.empty_tip(0, reset_dispensing_drive_after=False)
    # From 100 uL down to -45 uL is 145 uL, 3093 increments.
    self.assertIn("P1DSds03093dt1dv04267dr064dw5", self.sent)
    self.assertEqual(self.pipettes.piston_positions[0], -45.0)
    self.assertEqual(self.driver.dispensing_drive_uL[0], -45.0)
    self.assertEqual(await self.pipettes.dispensing_drive_request_uL_position(0), -45.0)

  async def test_a_field_out_of_range_is_refused_before_anything_is_sent(self):
    for kwargs in (
      {"flow_rate": 700.0},
      {"flow_rate": 0.5},
      {"acceleration": 30_000.0},
      {"acceleration": 200.0},
      {"current_limit": 8},
    ):
      with self.assertRaises(ValueError):
        await self.pipettes.empty_tip(0, **kwargs)
    with self.assertRaises(ValueError):
      await self.pipettes.dispensing_drive_move_to_uL_position(
        0, -46.0, flow_rate=200.0, acceleration=3000.0, current_limit=5
      )
    with self.assertRaises(ValueError):
      await self.pipettes.empty_tips([0, 99])
    with self.assertRaises(ValueError):
      await self.pipettes.empty_tips([1, 1])
    with self.assertRaises(ValueError):
      await self.pipettes.empty_tip(0, 10.0)
    self.assertEqual(self.sent, [])

  async def test_a_partial_push_keeps_the_rest_of_the_held_air(self):
    self.driver.dispensing_drive_uL[0] = 50.0
    self.driver.transport_air_uL[0] = 5.0
    self.pipettes._held_transport_air[0] = 5.0
    await self.pipettes.dispensing_drive_move_to_uL_position(0, 47.0)
    self.assertEqual(self.pipettes._held_transport_air, {0: 2.0})
    self.assertEqual(self.driver.transport_air_uL, {0: 2.0})
    self.assertEqual(self.pipettes.piston_positions[0], 47.0)

  async def test_the_channels_empty_in_parallel(self):
    for channel in (0, 3):
      self.driver.dispensing_drive_uL[channel] = 50.0
    await self.pipettes.empty_tips([0, 3], reset_dispensing_drive_after=False)
    moves = [s[:4] for s in self.sent if s[2:4] == "DS"]
    self.assertEqual(sorted(moves), ["P1DS", "P4DS"])
    # Both channels read before either moves: the two run together.
    self.assertEqual([s[:4] for s in self.sent[:2]], ["P1RD", "P4RD"])
    self.assertEqual([self.pipettes.piston_positions[c] for c in (0, 3)], [-45.0, -45.0])


def _get_fields(command: str, name: str) -> List[int]:
  """The values of one field of a sent firmware command."""
  found = re.search(rf"&{name}(\d+(?: \d+)*)", command)
  assert found is not None, f"no {name} in {command}"
  return [int(v) for v in found.group(1).split()]


class _SimulatedPlateWithWater(unittest.IsolatedAsyncioTestCase):
  """300 uL filter tips on four channels, a Corning plate with water in three wells of a column and
  none in the fourth. The plate knows height and volume both ways. Tracking is on for tips and
  volumes."""

  async def asyncSetUp(self):
    from pylabrobot.resources import set_tip_tracking, set_volume_tracking
    from pylabrobot.resources.corning.plates import cor_96_wellplate_360uL_Fb
    from pylabrobot.resources.hamilton import (
      PLT_CAR_L5AC_A00,
      TIP_CAR_480_A00,
      hamilton_96_tiprack_300uL_filter,
    )

    set_tip_tracking(True)
    set_volume_tracking(True)
    self.addCleanup(set_tip_tracking, False)
    self.addCleanup(set_volume_tracking, False)
    self.deck = STARDeck()
    tips = TIP_CAR_480_A00(name="tips")
    tips[1] = self.rack = hamilton_96_tiprack_300uL_filter(name="rack")
    self.deck.assign_child_resource(tips, track=22)
    plates = PLT_CAR_L5AC_A00(name="plates")
    plates[0] = self.plate = cor_96_wellplate_360uL_Fb(name="plate")
    self.deck.assign_child_resource(plates, track=30)
    self.driver = STARSimulationDriver(deck=self.deck, declared_configuration_json=RECORDING_STAR)
    await self.driver.setup()
    assert self.driver.pipettes is not None
    self.pipettes = self.driver.pipettes
    self.wells = [self.plate.get_well(name) for name in ("A1", "B1", "C1", "D1")]
    for well, volume in zip(self.wells, (150.0, 100.0, 50.0, 0.0)):
      well.tracker.set_volume(volume)
    await self.pipettes.pick_up_tips([self.rack.get_item(f"{row}1") for row in "ABCD"])

  async def asyncTearDown(self):
    await self.driver.stop()


class TestAspirateInSimulation(_SimulatedPlateWithWater):
  """`aspirate` over containers: one `C0 AS` per batch, the model giving what the device draws."""

  def _record_aspirations(self, *also: str) -> List[str]:
    sent: List[str] = []
    log = self.driver._log_exchange

    def recorded(written: str, read: Optional[str]) -> None:
      if written.startswith(("C0AS",) + also):
        sent.append(written)
      log(written, read)

    self.driver._log_exchange = recorded  # type: ignore[method-assign]
    return sent

  def _surface_field(self, well, volume: float) -> str:
    bottom = well.get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    height = round(well.compute_height_from_volume(volume), 2) if volume > 0 else 0.0
    return f"{round((bottom + height) * 10):04}"

  async def test_the_wells_give_and_the_tips_take_in_one_command(self):
    from pylabrobot.hamilton.star.liquid_classes.mapping import (
      StandardVolumeFilter_Water_DispenseSurface as water,
    )

    sent = self._record_aspirations()
    await self.pipettes.aspirate(self.wells[:2], [50.0, 20.0])
    self.assertEqual(len(sent), 1)
    # No height given: both draws at the cavity bottom.
    self.assertIn(
      f"zl{self._surface_field(self.wells[0], 0.0)} {self._surface_field(self.wells[1], 0.0)}",
      sent[0],
    )
    # A well's LLD search starts 2 mm above its top.
    top = self.wells[0].get_location_wrt(self.deck, "c", "c", "t").z
    self.assertIn(f"lp{round((top + 2.0) * 10):04}", sent[0])
    # The 300 uL filter tip's water class, looked up as legacy looks it up: the piston draws the
    # corrected volume at the class's flow rate, and the wells give what was asked.
    drawn = [round(water.compute_corrected_volume(v) * 10) for v in (50.0, 20.0)]
    self.assertIn(f"av{drawn[0]:05} {drawn[1]:05}", sent[0])
    self.assertIn(f"as{round(water.aspiration_flow_rate * 10):04}", sent[0])
    self.assertEqual([w.tracker.get_used_volume() for w in self.wells[:2]], [100.0, 80.0])
    tips = [self.pipettes.get_mounted_tip(channel) for channel in (0, 1)]
    self.assertEqual(
      [tip.tracker.get_used_volume() for tip in tips if tip is not None], [50.0, 20.0]
    )
    # The tips used end at the default traverse height, as legacy leaves them.
    bottoms = [await self.pipettes.request_tool_bottom_z_position(channel) for channel in (0, 1)]
    self.assertEqual(bottoms, [self.pipettes.default_minimum_traverse_height] * 2)

  async def test_the_pistons_stand_at_what_they_drew(self):
    # Initialization read them once already.
    self.assertEqual(self.pipettes.piston_positions, [0.0] * 8)
    self.assertEqual(await self.pipettes.dispensing_drives_request_uL_positions(), [0.0] * 8)
    await self.pipettes.aspirate(self.wells[:2], piston_volumes=[50.0, 20.0])
    # Read once at the start, then moved on by what each command drew, without a read.
    self.assertEqual(self.pipettes.piston_positions, [50.0, 20.0] + [0.0] * 6)
    positions = await self.pipettes.dispensing_drives_request_uL_positions()
    self.assertEqual(positions[:2], [50.0, 20.0])
    self.assertEqual(positions[2:], [0.0] * 6)
    self.assertEqual(await self.pipettes.dispensing_drive_request_uL_position(0), 50.0)
    self.assertEqual(self.pipettes.piston_positions, positions)
    # Asking for some channels answers None for the others and leaves their record alone.
    self.pipettes.piston_positions[0] = 99.0
    self.assertEqual(
      await self.pipettes.dispensing_drives_request_uL_positions([1, 3]),
      [None, 20.0, None, 0.0, None, None, None, None],
    )
    self.assertEqual(self.pipettes.piston_positions[:2], [99.0, 20.0])

  async def test_a_piston_without_room_is_refused_before_anything_moves(self):
    sent = self._record_aspirations()
    # The device's piston stands near the end of its travel from earlier draws.
    self.driver.dispensing_drive_uL[1] = 1200.0
    with self.assertRaises(ValueError) as refused:
      await self.pipettes.aspirate(self.wells[:2], piston_volumes=[10.0, 100.0])
    self.assertIn("channel 1's piston would stand at 1300.0 uL", str(refused.exception))
    self.assertIn("past its drive's 1250.0 uL", str(refused.exception))
    self.assertEqual(sent, [])
    self.assertEqual(self.wells[1].tracker.get_used_volume(), 100.0)

  async def test_a_tip_without_room_over_the_cycles_is_refused_before_anything_moves(self):
    sent = self._record_aspirations()
    # One channel, two cycles into a 360 uL tip: 200 fits, the 200 after it does not.
    with self.assertRaises(ValueError) as refused:
      await self.pipettes.aspirate(
        self.wells[:2], piston_volumes=[200.0, 200.0], use_channels=[0], liquid_heights=[1.0, 1.0]
      )
    self.assertIn("channel 0's tip would hold 400.0 uL", str(refused.exception))
    self.assertIn("over its 360.0 uL; it holds 0.0 uL now", str(refused.exception))
    self.assertEqual(sent, [])
    self.assertEqual([w.tracker.get_used_volume() for w in self.wells[:2]], [150.0, 100.0])

  async def test_the_first_batch_starts_from_where_it_was_raised_to(self):
    sent = self._record_aspirations()
    await self.pipettes.aspirate(
      [self.wells[0], self.plate.get_well("A2")],
      piston_volumes=[10.0, 10.0],
      use_channels=[0],
      minimum_traverse_height_start=200.0,
      minimum_traverse_height_during=230.0,
    )
    # Raised to 200 before the first batch: its command starts there, not at 230, which would
    # raise the tips a second time; the second batch starts from the 230 it was raised to.
    self.assertIn("th2000te2300", sent[0])
    self.assertIn("th2300te2450", sent[1])

  async def test_two_cycles_are_two_commands_and_one_raise(self):
    for row in "EFGH":
      self.plate.get_well(f"{row}1").tracker.set_volume(100.0)
    wells = [self.plate.get_well(f"{row}1") for row in "ABCEFGH"]
    sent = self._record_aspirations("C0ZA", "C0JZ")
    await self.pipettes.aspirate(wells, [10.0] * 7, use_channels=[0, 1, 2, 3])
    # The tips stand above the traverse height after the pick-up and each command ends them at
    # it, so no Z command is sent before, between or after the aspirations.
    self.assertEqual([c[:4] for c in sent], ["C0AS", "C0AS"])
    self.assertEqual([w.tracker.get_used_volume() for w in wells], [140.0, 90.0, 40.0] + [90.0] * 4)

  async def test_piston_volumes_are_drawn_as_given_and_never_with_a_class(self):
    from pylabrobot.hamilton.star.liquid_classes.mapping import (
      StandardVolumeFilter_Water_DispenseSurface as water,
    )

    sent = self._record_aspirations()
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0])
    self.assertIn("av00500", sent[0])
    self.assertIn("as1000", sent[0])
    self.assertEqual(self.wells[0].tracker.get_used_volume(), 100.0)
    # No height given: the draw is at the cavity bottom and follows nothing.
    self.assertIn(f"zl{self._surface_field(self.wells[0], 0.0)}", sent[0])
    self.assertIn("fp0000", sent[0])
    await self.pipettes.aspirate(
      self.wells[:1], piston_volumes=[10.0], surface_following_distances=[0.3]
    )
    self.assertIn("fp0003", sent[1])
    for kwargs in (
      {},
      {"volumes": [10.0], "piston_volumes": [10.0]},
      {"piston_volumes": [10.0], "hamilton_liquid_classes": [water]},
    ):
      with self.assertRaises(ValueError):
        await self.pipettes.aspirate(self.wells[:1], **kwargs)
    self.assertEqual(len(sent), 2)

  async def test_a_given_class_corrects_and_fills_what_is_not_given(self):
    from pylabrobot.hamilton.star.liquid_classes.mapping import (
      StandardVolumeFilter_Water_DispenseJet_Empty as jet_empty,
    )

    sent = self._record_aspirations()
    await self.pipettes.aspirate(
      self.wells[:1], [50.0], hamilton_liquid_classes=[jet_empty], flow_rates=[42.0]
    )
    self.assertIn(f"av{round(jet_empty.compute_corrected_volume(50.0) * 10):05}", sent[0])
    self.assertIn("as0420", sent[0])
    self.assertIn(f"ta{round(jet_empty.aspiration_air_transport_volume * 10):03}", sent[0])
    self.assertIn(f"de{round(jet_empty.aspiration_swap_speed * 10):04}", sent[0])

  async def test_a_pre_mix_reaches_the_four_mixing_fields(self):
    from pylabrobot.lib.liquid_handling.mix import Mix

    sent = self._record_aspirations()
    await self.pipettes.aspirate(self.wells[:2], piston_volumes=[10.0, 10.0])
    self.assertIn(
      "mv00000 00000 00000&mc00 00 00&mp000 000 000&ms1000 1000 1000&mh0000 0000 0000&", sent[0]
    )
    await self.pipettes.aspirate(
      self.wells[:2],
      piston_volumes=[10.0, 10.0],
      pre_mixes=[
        Mix(volume=30.0, repetitions=3, flow_rate=50.0, surface_following_distance=1.5),
        None,
      ],
    )
    self.assertIn(
      "mv00300 00000 00300&mc03 00 03&mp000 000 000&ms0500 1000 0500&mh0015 0000 0015&", sent[1]
    )

  async def test_auto_surface_following_searches_capacitive_and_follows_each_draw(self):
    sent = self._record_aspirations("P1ZL", "P2ZL")
    await self.pipettes.aspirate(
      self.wells[:2], piston_volumes=[50.0, 20.0], auto_surface_following=True
    )
    self.assertEqual([c[:4] for c in sent], ["P1ZL", "P2ZL", "C0AS"])
    a1, b1 = self.wells[0], self.wells[1]
    drops = [
      a1.compute_height_from_volume(150.0) - a1.compute_height_from_volume(100.0),
      b1.compute_height_from_volume(100.0) - b1.compute_height_from_volume(80.0),
    ]
    for tenths, drop in zip(_get_fields(sent[-1], "fp"), drops):
      self.assertAlmostEqual(tenths, drop * 10, delta=1)

  async def test_auto_surface_following_under_off_follows_from_the_liquid_height(self):
    sent = self._record_aspirations()
    well = self.wells[0]
    await self.pipettes.aspirate(
      [well],
      piston_volumes=[30.0],
      liquid_heights=[3.0],
      lld_mode=Pipettes.LLDMode.OFF,
      auto_surface_following=True,
    )
    drop = 3.0 - well.compute_height_from_volume(well.compute_volume_from_height(3.0) - 30.0)
    self.assertAlmostEqual(_get_fields(sent[0], "fp")[0], drop * 10, delta=1)

  async def test_two_channels_in_one_container_follow_what_both_draw(self):
    from pylabrobot.resources import PetriDish

    area = math.pi * 15.0**2
    dish = PetriDish(
      name="dish",
      diameter=30.0,
      height=15.0,
      material_z_thickness=2.0,
      compute_volume_from_height=lambda h: h * area,
      compute_height_from_volume=lambda v: v / area,
    )
    self.deck.assign_child_resource(dish, location=Coordinate(250.0, 200.0, 100.0))
    dish.tracker.set_volume(2_000.0)
    sent = self._record_aspirations()
    await self.pipettes.aspirate(
      [dish, dish],
      piston_volumes=[100.0, 100.0],
      use_channels=[0, 1],
      lld_mode=Pipettes.LLDMode.OFF,
      liquid_heights=[5.0, 5.0],
      auto_surface_following=True,
    )
    # Both draws lower the one surface: 200 uL over the dish's area, not 100.
    self.assertEqual(_get_fields(sent[0], "fp")[:2], [round(200.0 / area * 10)] * 2)

  async def test_a_pre_mix_auto_follows_what_one_mixing_draw_takes(self):
    from pylabrobot.lib.liquid_handling.mix import Mix

    sent = self._record_aspirations()
    well = self.wells[0]
    await self.pipettes.aspirate(
      [well],
      piston_volumes=[10.0],
      lld_mode=Pipettes.LLDMode.CAPACITIVE,
      pre_mixes=[Mix(volume=30.0, repetitions=3, flow_rate=50.0, auto_surface_following=True)],
    )
    drop = well.compute_height_from_volume(150.0) - well.compute_height_from_volume(120.0)
    self.assertAlmostEqual(_get_fields(sent[-1], "mh")[0], drop * 10, delta=1)
    self.assertEqual(_get_fields(sent[-1], "fp")[0], 0)

  async def test_auto_surface_following_refused_beside_a_distance_or_without_a_surface(self):
    from pylabrobot.lib.liquid_handling.mix import Mix

    sent = self._record_aspirations("P1ZL", "C0DS")
    auto_mix = Mix(volume=10.0, repetitions=2, flow_rate=50.0, auto_surface_following=True)
    refused: List[Dict[str, Any]] = [
      {"auto_surface_following": True, "surface_following_distances": [1.0]},
      {"auto_surface_following": True, "lld_mode": Pipettes.LLDMode.OFF},
    ]
    for call, mixes in (
      (self.pipettes.aspirate, "pre_mixes"),
      (self.pipettes.dispense, "post_mixes"),
    ):
      for kwargs in refused + [{mixes: [auto_mix]}]:
        with (
          self.subTest(call=call.__name__, refused=sorted(kwargs)),
          self.assertRaises(ValueError),
        ):
          await call(self.wells[:1], piston_volumes=[10.0], **kwargs)
    self.assertEqual(sent, [])

  async def test_a_bare_channel_is_refused_before_anything_else(self):
    # Channel 4 has no tip; the sensed refusal comes before the class lookup or any command.
    sent = self._record_aspirations("C0RT", "C0RZ", "C0ZA")
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.aspirate(self.wells[:1], [10.0], use_channels=[4])
    self.assertIn("channels [4] carry no tip", str(refused.exception))
    self.assertEqual([c[:4] for c in sent], ["C0RT"])

  async def test_the_floor_can_be_set_below_the_cavity_bottom(self):
    sent = self._record_aspirations()
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    await self.pipettes.aspirate(
      self.wells[:1], piston_volumes=[50.0], minimum_allowed_z_positions_during=[bottom - 1.0]
    )
    # zx a millimetre under the floor, the tip pressing onto it; the draw still at the floor.
    self.assertIn(f"zx{round((bottom - 1.0) * 10):04}", sent[0])
    self.assertIn(f"zl{self._surface_field(self.wells[0], 0.0)}", sent[0])

  async def test_a_capacitive_aspiration_searches_first_and_takes_what_it_measured(self):
    sent = self._record_aspirations("P1ZL", "P2ZL", "C0RL")
    self.wells[0].tracker.set_volume(120.0)  # The model is wrong; the search will say 150 is 120.
    await self.pipettes.aspirate(self.wells[:2], [50.0, 20.0], lld_mode=Pipettes.LLDMode.CAPACITIVE)
    self.assertEqual([c[:4] for c in sent], ["P1ZL", "P2ZL", "C0RL", "C0AS"])
    # The command starts where the tips rest, 2 mm under the lower surface, with the LLD off.
    lowest = min(
      self._surface_field(self.wells[0], 120.0), self._surface_field(self.wells[1], 100.0)
    )
    self.assertIn(f"th{int(lowest) - 20:04}te2450", sent[-1])
    self.assertIn("lm0 0", sent[-1])
    # Each tip goes 2 mm under the surface it found, by the start height, with no immersion sent.
    a1 = int(self._surface_field(self.wells[0], 120.0)) - 20
    b1 = int(self._surface_field(self.wells[1], 100.0)) - 20
    self.assertIn(f"zl{a1:04} {b1:04}", sent[-1])
    self.assertIn("ip0000 0000", sent[-1])
    # The tips follow nothing unless told to, as legacy sends it.
    self.assertIn("fp0000 0000", sent[-1])
    # Measured volume less what was drawn, to the resolution of the well's height-volume model.
    self.assertAlmostEqual(self.wells[0].tracker.get_used_volume(), 70.0, delta=2.0)
    self.assertAlmostEqual(self.wells[1].tracker.get_used_volume(), 80.0, delta=2.0)

  async def test_a_searched_tip_starts_its_immersion_under_the_surface_above_the_floor(self):
    sent = self._record_aspirations("P1ZA", "P2ZA", "P3ZA", "P1AA", "P2AA", "P3AA")
    modes = [Pipettes.LLDMode.CAPACITIVE, Pipettes.LLDMode.CAPACITIVE, Pipettes.LLDMode.OFF]
    with self.assertLogs("pylabrobot.hamilton.star.driver.features.pipettes", "WARNING") as logs:
      await self.pipettes.aspirate(
        self.wells[:3], [10.0] * 3, lld_mode=modes, immersion_depths=[3.0, 50.0, 1.5]
      )
    # The firmware immerses only after a search of its own: every tip is sent its immersion in
    # the start height, no lower than the floor, and 0 as ip. Depths past the floor warn.
    self.assertEqual(len(logs.output), 2)
    a1 = int(self._surface_field(self.wells[0], 150.0)) - 30
    b1 = self._surface_field(self.wells[1], 0.0)
    c1 = self._surface_field(self.wells[2], 0.0)
    self.assertIn(f"zl{a1:04} {b1} {c1}", sent[-1])
    self.assertIn("ip0000 0000 0000", sent[-1])
    # After their approach moves, the two searched tips are taken there at the water class's
    # 2 mm/s swap speed; the OFF tip is not.
    speed = self.pipettes.configuration.z_drive_mm_to_increments(2.0)
    default = self.pipettes.configuration.z_drive_mm_to_increments(self.pipettes.default_z_speed)
    self.assertEqual(
      [c[:4] for c in sent],
      ["P1ZA", "P2ZA", "P1AA", "P2AA", "P1ZA", "P2ZA", "P1AA", "P2AA", "C0AS"],
    )
    for command in sent[4:6]:
      self.assertIn(f"zv{speed:05}", command)
    # A `Px ZA` keeps its speed as the drive's, so the default goes back before the command.
    for command in sent[6:8]:
      self.assertIn(f"zv{default:05}", command)

  async def test_a_container_without_height_volume_functions_is_refused_before_any_batch(self):
    for row in "EFGH":
      self.plate.get_well(f"{row}1").tracker.set_volume(100.0)
    wells = [self.plate.get_well(f"{row}1") for row in "ABCEFGH"]
    wells[5].supports_compute_height_volume_functions = unittest.mock.Mock(return_value=False)  # type: ignore[method-assign]
    sent = self._record_aspirations("P1ZL", "C0RL")
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.aspirate(
        wells, [10.0] * 7, use_channels=[0, 1, 2, 3], lld_mode=Pipettes.LLDMode.CAPACITIVE
      )
    self.assertIn("height_volume_data", str(refused.exception))
    self.assertEqual(sent, [])
    self.assertEqual(wells[0].tracker.get_used_volume(), 150.0)

  async def test_a_surface_outside_the_height_volume_data_is_a_warning_not_a_refusal(self):
    sent = self._record_aspirations()
    # The plate modelled 1 mm lower than it sits: the 350 uL well's surface is found higher above
    # its modelled cavity bottom than the data reaches.
    self.wells[0].tracker.set_volume(350.0)
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes.aspirate(
        self.wells[:1],
        [10.0],
        offsets=[Coordinate(0.0, 0.0, -1.0)],
        lld_mode=Pipettes.LLDMode.CAPACITIVE,
      )
    self.assertEqual(len(sent), 1)
    self.assertEqual(len(logs.output), 1)
    self.assertIn("outside its height-volume data", logs.output[0])
    self.assertEqual(self.wells[0].tracker.get_used_volume(), 340.0)

  async def test_a_measurement_far_off_the_model_is_a_warning_not_a_refusal(self):
    # The simulator answers the search from the tracker itself, so the search is stood in for:
    # it reports 100 uL where the model has 150.
    surface = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    surface += self.wells[0].compute_height_from_volume(100.0)
    self.pipettes._probe_batch_liquid_heights = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value={0: [round(surface, 1)]}
    )
    sent = self._record_aspirations()
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes.aspirate(self.wells[:1], [10.0], lld_mode=Pipettes.LLDMode.CAPACITIVE)
    self.assertIn("measured", logs.output[0])
    self.assertIn("150.0 uL", logs.output[0])
    self.assertEqual(len(sent), 1)
    self.assertAlmostEqual(self.wells[0].tracker.get_used_volume(), 90.0, delta=2.0)

  async def test_modes_mix_within_one_batch(self):
    sent = self._record_aspirations(
      "P2ZA", "P3ZA", "P4ZA", "P1ZL", "P2ZL", "P3ZE", "P4ZL", "P4ZH", "C0RL"
    )
    modes = [
      Pipettes.LLDMode.OFF,
      Pipettes.LLDMode.CAPACITIVE,
      Pipettes.LLDMode.PRESSURE,
      Pipettes.LLDMode.ZTOUCH,
    ]
    await self.pipettes.aspirate(self.wells, piston_volumes=[10.0] * 4, lld_mode=modes)
    # The touch, then the two searches, each its own way; then one command for all four, LLD off,
    # from the lowest height any tip rests at: 0.2 mm off the floor touched.
    self.assertEqual(
      [c[:4] for c in sent],
      ["P4ZA", "P4ZH", "P2ZA", "P3ZA", "P2ZL", "P3ZE", "C0RL", "P2ZA", "P3ZA", "C0AS"],
    )
    self.assertIn("lm0 0 0 0", sent[-1])
    # The approach takes the two searching tips to the command's lp, 2 mm above the well, and the
    # searches start there.
    top = self.wells[1].get_location_wrt(self.deck, "c", "c", "t").z
    overhang = await self.pipettes.request_tip_overhang(1)
    start = self.pipettes.configuration.z_drive_mm_to_increments(round(top + 2.0 + overhang, 2))
    self.assertIn(f"zc{start:05}", sent[4])
    self.assertIn(f"lp{round((top + 2.0) * 10):04}", sent[-1])
    floor = f"{int(self._surface_field(self.wells[3], 0.0)) + 2:04}"
    # The lowest tip is C1's, immersed to its floor, under the one that touched.
    self.assertIn(f"th{self._surface_field(self.wells[2], 0.0)}te2450", sent[-1])
    # The OFF channel draws at the cavity bottom, the searched ones 2 mm under the liquid found,
    # C1's 50 uL standing less than that, so at its floor.
    bottom = self._surface_field(self.wells[0], 0.0)
    b1 = int(self._surface_field(self.wells[1], 100.0)) - 20
    self.assertIn(f"zl{bottom} {b1:04} {bottom} {floor}", sent[-1])

  async def test_a_z_touch_starts_above_the_liquid_a_well_holds(self):
    sent = self._record_aspirations("P1ZH")
    well = self.wells[0]
    await self.pipettes.aspirate([well], [10.0], lld_mode=Pipettes.LLDMode.ZTOUCH)
    bottom = well.get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    top = well.get_location_wrt(self.deck, "c", "c", "t").z
    # Half its depth would be in A1's 150 uL: the touch starts 2 mm over the liquid instead.
    above_liquid = round(bottom + well.compute_height_from_volume(150.0) + 2.0, 2)
    self.assertGreater(above_liquid, bottom + 0.5 * (top - bottom))
    overhang = await self.pipettes.request_tip_overhang(0)
    start = self.pipettes.configuration.z_drive_mm_to_increments(round(above_liquid + overhang, 2))
    self.assertIn(f"zb{start:05}", sent[0])

  async def test_a_z_touch_draws_just_off_the_floor(self):
    sent = self._record_aspirations("P1ZA", "P1ZH")
    with self.assertLogs("pylabrobot.hamilton.star.driver.features.pipettes", level="INFO") as logs:
      await self.pipettes.aspirate(
        self.wells[3:4], piston_volumes=[10.0], lld_mode=Pipettes.LLDMode.ZTOUCH
      )
    # Approach to the top, the touch, the draw 0.2 mm off the floor with zx there and the LLD off;
    # the empty well gives nothing and the air is an info line, not a warning.
    self.assertEqual([c[:4] for c in sent], ["P1ZA", "P1ZH", "C0AS"])
    floor = f"{int(self._surface_field(self.wells[3], 0.0)) + 2:04}"
    self.assertIn(f"th{floor}te2450", sent[-1])
    self.assertIn(f"zl{floor}", sent[-1])
    self.assertIn(f"zx{floor}", sent[-1])
    self.assertIn("lm0", sent[-1])
    self.assertTrue(any("Z touch" in line and "WARNING" in line for line in logs.output))
    self.assertTrue(any("rest is air" in line and "INFO" in line for line in logs.output))

  async def test_dual_is_not_implemented(self):
    with self.assertRaises(NotImplementedError):
      await self.pipettes.aspirate(self.wells[:1], [10.0], lld_mode=Pipettes.LLDMode.DUAL)

  async def test_no_floor_met_is_refused(self):
    self.pipettes._probe_batch_floors = unittest.mock.AsyncMock(return_value={0: [None]})  # type: ignore[method-assign]
    sent = self._record_aspirations()
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.aspirate(
        self.wells[:1], piston_volumes=[10.0], lld_mode=Pipettes.LLDMode.ZTOUCH
      )
    self.assertIn("met no floor", str(refused.exception))
    self.assertEqual(sent, [])

  async def test_a_surface_found_above_the_top_is_refused_before_the_command(self):
    # The simulator answers a search from the tracker, so the read is stood in for: every channel
    # answers the height the search of a well starts from.
    top = self.wells[0].get_location_wrt(self.deck, "c", "c", "t").z
    start = round(top + self.pipettes.well_search_start_clearance, 1)
    self.pipettes.request_last_lld_z_positions = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value=[start] * self.pipettes.num_channels
    )
    sent = self._record_aspirations()
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.aspirate(self.wells[:2], [10.0] * 2, lld_mode=Pipettes.LLDMode.CAPACITIVE)
    message = str(refused.exception)
    self.assertIn("cannot be a liquid surface", message)
    self.assertIn(f"channel 0 in {self.wells[0].name}", message)
    self.assertIn(f"channel 1 in {self.wells[1].name}", message)
    self.assertEqual(sent, [])
    self.assertEqual(self.wells[0].tracker.get_used_volume(), 150.0)

  async def test_no_liquid_found_is_refused_and_earlier_batches_stand(self):
    for row in "EFGH":
      self.plate.get_well(f"{row}1").tracker.set_volume(100.0)
    self.plate.get_well("F1").tracker.set_volume(0.0)
    wells = [self.plate.get_well(f"{row}1") for row in "ABCEFGH"]
    sent = self._record_aspirations()
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.aspirate(
        wells, [10.0] * 7, use_channels=[0, 1, 2, 3], lld_mode=Pipettes.LLDMode.CAPACITIVE
      )
    self.assertIn("no liquid", str(refused.exception))
    # The first batch, A1 to E1 on the four channels, searched, drew and is committed. The second
    # was refused at its first well and never sent its command; its other wells are untouched.
    self.assertEqual(len(sent), 1)
    self.assertAlmostEqual(wells[0].tracker.get_used_volume(), 140.0, delta=2.0)
    self.assertAlmostEqual(wells[3].tracker.get_used_volume(), 90.0, delta=2.0)
    self.assertEqual(wells[5].tracker.get_used_volume(), 100.0)

  async def test_a_draw_past_what_the_well_holds_takes_air_with_a_warning(self):
    sent = self._record_aspirations()
    self.wells[2].tracker.set_volume(30.0)
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes.aspirate(self.wells[2:4], piston_volumes=[50.0, 10.0])
    # Both draws go: the well with 30 uL gives its 30, the empty one nothing, the tips take what
    # moved; the pistons still draw the full 50 and 10.
    self.assertEqual(len(sent), 1)
    self.assertIn("av00500 00100", sent[0])
    self.assertEqual(len(logs.output), 2)
    self.assertIn("holds 30.0 uL", logs.output[0])
    self.assertEqual([w.tracker.get_used_volume() for w in self.wells[2:4]], [0.0, 0.0])
    tips = [self.pipettes.get_mounted_tip(channel) for channel in (0, 1)]
    self.assertEqual(
      [tip.tracker.get_used_volume() for tip in tips if tip is not None], [30.0, 0.0]
    )

  async def test_a_full_tip_is_refused_before_anything_moves(self):
    sent = self._record_aspirations()
    full = self.pipettes.get_mounted_tip(1)
    assert full is not None
    full.tracker.set_volume(300.0)
    with self.assertRaises(ValueError) as refused:
      await self.pipettes.aspirate(self.wells[:2], piston_volumes=[10.0, 100.0])
    self.assertIn("channel 1's tip would hold 400.0 uL", str(refused.exception))
    # Refused before any booking: every well and tip stands as before, pending included.
    self.assertEqual(sent, [])
    self.assertEqual([w.tracker.get_used_volume() for w in self.wells[:2]], [150.0, 100.0])
    self.assertEqual([w.tracker.volume for w in self.wells[:2]], [150.0, 100.0])
    first = self.pipettes.get_mounted_tip(0)
    assert first is not None
    self.assertEqual(
      (first.tracker.get_used_volume(), full.tracker.get_used_volume()), (0.0, 300.0)
    )

  async def test_a_failed_command_books_what_the_pistons_drew(self):
    original = self.driver.send_command

    async def failing_after_channel_0_drew(module: str, command: str, **kwargs: Any):
      result = await original(module=module, command=command, **kwargs)
      if command == "AS":
        # The simulator drew on both channels; the device stopped before channel 1 did.
        self.driver.dispensing_drive_uL[1] = 0.0
        raise STARFirmwareError(errors={}, raw_response="")
      return result

    self.driver.send_command = failing_after_channel_0_drew  # type: ignore[assignment]
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      with self.assertRaises(STARFirmwareError):
        await self.pipettes.aspirate(self.wells[:2], piston_volumes=[50.0, 20.0])
    self.assertEqual(len(logs.output), 1)
    self.assertIn("channel 0 drew 50.0 uL", logs.output[0])
    self.assertEqual([w.tracker.get_used_volume() for w in self.wells[:2]], [100.0, 100.0])
    self.assertEqual([w.tracker.volume for w in self.wells[:2]], [100.0, 100.0])
    tips = [self.pipettes.get_mounted_tip(channel) for channel in (0, 1)]
    self.assertEqual([tip.tracker.volume for tip in tips if tip is not None], [50.0, 0.0])

  async def test_without_tracking_off_draws_at_the_bottom_or_where_told_and_a_search_finds(self):
    from pylabrobot.resources import set_volume_tracking

    set_volume_tracking(False)
    sent = self._record_aspirations()
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    await self.pipettes.aspirate(self.wells[:1], [10.0])
    self.assertIn(f"zl{round(bottom * 10):04}", sent[0])
    await self.pipettes.aspirate(self.wells[:1], [10.0], liquid_heights=[5.0])
    self.assertIn(f"zl{round((bottom + 3.0) * 10):04}", sent[1])
    # A capacitive search first: the simulator answers it from the tracker, the surface it found
    # is sent, and with tracking off the tracker is left alone.
    await self.pipettes.aspirate(self.wells[:1], [10.0], lld_mode=Pipettes.LLDMode.CAPACITIVE)
    surface = self._surface_field(self.wells[0], 150.0)
    self.assertIn(f"th{int(surface) - 20:04}te2450", sent[2])
    self.assertIn(f"zl{int(surface) - 20:04}", sent[2])
    self.assertIn("lm0", sent[2])
    self.assertEqual(self.wells[0].tracker.get_used_volume(), 150.0)

  async def test_a_liquid_height_beside_an_lld_mode_is_refused(self):
    sent = self._record_aspirations()
    with self.assertRaises(ValueError) as refused:
      await self.pipettes.aspirate(
        self.wells[:1], [10.0], liquid_heights=[2.0], lld_mode=Pipettes.LLDMode.CAPACITIVE
      )
    self.assertIn("finds the surface itself", str(refused.exception))
    self.assertEqual(sent, [])

  async def test_a_surface_found_below_the_modelled_floor_moves_the_floor_sent(self):
    sent = self._record_aspirations("P1ZL")
    # The plate modelled 2 mm higher than it sits: the 50 uL well's surface, 1.69 mm up, is found
    # a third of a millimetre below the modelled cavity bottom, within the 1 mm the search runs
    # past it; the read is in tenths.
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes.aspirate(
        self.wells[2:3],
        [10.0],
        offsets=[Coordinate(0.0, 0.0, 2.0)],
        lld_mode=Pipettes.LLDMode.CAPACITIVE,
      )
    self.assertEqual([c[:4] for c in sent], ["P1ZL", "C0AS"])
    # That floor leaves no room to go under the surface, which is warned about as well.
    self.assertEqual(len(logs.output), 2)
    self.assertIn("0.35 mm below its modelled cavity bottom; the floor sent", logs.output[0])
    self.assertIn("immersion depth 2.00 -> 0.00 mm", logs.output[1])
    surface = self._surface_field(self.wells[2], 50.0)
    self.assertIn(f"zl{surface}", sent[1])
    self.assertIn(f"zx{surface}", sent[1])
    self.assertEqual(self.wells[2].tracker.get_used_volume(), 40.0)

  async def test_a_given_floor_over_the_surface_found_holds_the_tip_there(self):
    sent = self._record_aspirations()
    floor = int(self._surface_field(self.wells[0], 150.0)) + 10
    with self.assertLogs("pylabrobot.hamilton.star.driver.features.pipettes", "WARNING"):
      await self.pipettes.aspirate(
        self.wells[:1],
        [10.0],
        lld_mode=Pipettes.LLDMode.CAPACITIVE,
        minimum_allowed_z_positions_during=[floor / 10],
      )
    self.assertIn(f"zl{floor:04}", sent[-1])

  async def test_a_minimum_height_over_an_off_surface_is_refused_before_moving(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0])
    exchanged = unittest.mock.Mock()
    self.driver._log_exchange = exchanged  # type: ignore[method-assign]
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    for command, code in ((self.pipettes.aspirate, "C0AS"), (self.pipettes.dispense, "C0DS")):
      with self.subTest(command=command.__name__):
        exchanged.reset_mock()
        with self.assertRaisesRegex(ValueError, "holds the tip over the surface"):
          await command(
            self.wells[:1],
            piston_volumes=[10.0],
            liquid_heights=[1.0],
            minimum_allowed_z_positions_during=[bottom + 1.5],
          )
        # The tip and piston reads, and nothing that moves.
        self.assertEqual([call.args[0] for call in exchanged.mock_calls], ["C0RT", "P1RD"])
        # A negative immersion depth holds it over the surface on purpose.
        await command(
          self.wells[:1],
          piston_volumes=[1.0],
          liquid_heights=[1.0],
          immersion_depths=[-1.0],
          minimum_allowed_z_positions_during=[bottom + 1.5],
        )
        sent = [call.args[0] for call in exchanged.mock_calls if call.args[0].startswith(code)]
        self.assertIn(f"zl{round((bottom + 2.0) * 10):04}", sent[0])

  async def test_a_start_at_the_minimum_height_is_not_sent_under_it(self):
    sent = self._record_aspirations("C0DS")
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    for command in (self.pipettes.aspirate, self.pipettes.dispense):
      with self.subTest(command=command.__name__):
        # Over half a tenth of a millimetre, and under it once rounded to hundredths.
        await command(
          self.wells[:1], piston_volumes=[10.0], minimum_allowed_z_positions_during=[bottom + 0.004]
        )
        self.assertIn(f"zl{round(bottom * 10):04}", sent[-1])
        self.assertIn(f"zx{round(bottom * 10):04}", sent[-1])

  async def test_a_following_distance_past_the_floor_is_capped_with_a_warning(self):
    sent = self._record_aspirations()
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    with self.assertLogs("pylabrobot.hamilton.star.driver.features.pipettes", "WARNING"):
      await self.pipettes.aspirate(
        self.wells[:1],
        piston_volumes=[10.0],
        liquid_heights=[5.0],
        surface_following_distances=[4.0],
        minimum_allowed_z_positions_during=[bottom],
      )
    self.assertIn("fp0030", sent[-1])

  async def test_a_lower_minimum_height_given_is_room_for_the_immersion(self):
    sent = self._record_aspirations()
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    for lowest, start in ((0.0, 0.0), (-1.0, -1.0), (-3.0, -1.5)):
      with self.subTest(lowest=lowest):
        # 2 mm under a surface 0.5 mm up, no lower than the minimum height.
        await self.pipettes.aspirate(
          self.wells[:1],
          piston_volumes=[10.0],
          liquid_heights=[0.5],
          minimum_allowed_z_positions_during=[bottom + lowest],
        )
        self.assertIn(f"zl{round((bottom + start) * 10):04}", sent[-1])

  async def test_searched_tips_go_in_together_at_the_slowest_of_their_swap_speeds(self):
    sent = self._record_aspirations("P1ZA", "P2ZA")
    await self.pipettes.aspirate(
      self.wells[:2],
      piston_volumes=[10.0, 10.0],
      lld_mode=Pipettes.LLDMode.CAPACITIVE,
      swap_speeds=[6.0, 3.0],
    )
    moves = [command for command in sent if command[2:4] == "ZA"]
    speed = self.pipettes.configuration.z_drive_mm_to_increments(3.0)
    for command in moves[-2:]:
      self.assertIn(f"zv{speed:05}", command)

  async def test_a_liquid_height_under_the_bottom_is_not_immersed(self):
    sent = self._record_aspirations()
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    await self.pipettes.aspirate(
      self.wells[:1],
      piston_volumes=[10.0],
      liquid_heights=[-0.5],
      minimum_allowed_z_positions_during=[bottom - 1.0],
    )
    self.assertIn(f"zl{round((bottom - 0.5) * 10):04}", sent[-1])

  async def test_a_z_touch_ignores_an_immersion_depth_with_a_warning(self):
    sent = self._record_aspirations()
    with self.assertLogs("pylabrobot.hamilton.star.driver.features.pipettes", "WARNING") as logs:
      await self.pipettes.aspirate(
        self.wells[3:4],
        piston_volumes=[10.0],
        lld_mode=Pipettes.LLDMode.ZTOUCH,
        immersion_depths=[1.0],
      )
    self.assertTrue(any("cannot be executed together" in line for line in logs.output))
    floor = f"{int(self._surface_field(self.wells[3], 0.0)) + 2:04}"
    self.assertIn(f"zl{floor}", sent[-1])
    self.assertIn("ip0000", sent[-1])

  async def test_default_swap_speed_is_checked_against_the_channels_range_on_assignment(self):
    self.pipettes.default_swap_speed = 160.0
    for speed in (0.2, 160.1):
      with self.subTest(speed=speed), self.assertRaises(ValueError):
        self.pipettes.default_swap_speed = speed
    self.assertEqual(self.pipettes.default_swap_speed, 160.0)

  async def test_default_search_and_approach_speeds_are_checked_against_the_channels_range(self):
    low, high = self.pipettes.configuration.z_speed_range
    for name in ("default_lld_search_speed", "default_approach_speed"):
      setattr(self.pipettes, name, high)
      for speed in (low - 0.1, high + 0.1):
        with self.subTest(name=name, speed=speed), self.assertRaisesRegex(ValueError, name):
          setattr(self.pipettes, name, speed)
      self.assertEqual(getattr(self.pipettes, name), high)

  async def test_the_channels_go_down_to_every_search_at_the_default_approach_speed(self):
    self.pipettes.default_approach_speed = 50.0
    sent = self._record_aspirations("P1ZA")
    increments = self.pipettes.configuration.z_drive_mm_to_increments
    for command, mode in (
      (self.pipettes.aspirate, Pipettes.LLDMode.CAPACITIVE),
      (self.pipettes.aspirate, Pipettes.LLDMode.ZTOUCH),
      (self.pipettes.dispense, Pipettes.LLDMode.CAPACITIVE),
      (self.pipettes.dispense, Pipettes.LLDMode.ZTOUCH),
    ):
      for given, speed in ((None, 50.0), (80.0, 80.0)):
        with self.subTest(command=command.__name__, mode=mode.name, given=given):
          sent.clear()
          await command(self.wells[:1], piston_volumes=[0.0], lld_mode=mode, approach_speed=given)
          down = next(written for written in sent if written.startswith("P1ZA"))
          self.assertIn(f"zv{increments(speed):05}", down)

  async def test_every_search_goes_at_the_default_lld_search_speed_unless_given(self):
    self.pipettes.default_lld_search_speed = 5.0
    sent = self._record_aspirations("P1ZL", "P1ZE", "P1ZH")
    increments = self.pipettes.configuration.z_drive_mm_to_increments
    for command, mode, search, field in (
      (self.pipettes.aspirate, Pipettes.LLDMode.CAPACITIVE, "P1ZL", "zl"),
      (self.pipettes.aspirate, Pipettes.LLDMode.PRESSURE, "P1ZE", "zl"),
      (self.pipettes.aspirate, Pipettes.LLDMode.ZTOUCH, "P1ZH", "zu"),
      (self.pipettes.dispense, Pipettes.LLDMode.CAPACITIVE, "P1ZL", "zl"),
      (self.pipettes.dispense, Pipettes.LLDMode.ZTOUCH, "P1ZH", "zu"),
    ):
      for given, speed in ((None, 5.0), (8.0, 8.0)):
        with self.subTest(command=command.__name__, mode=mode.name, given=given):
          sent.clear()
          await command(self.wells[:1], piston_volumes=[0.0], lld_mode=mode, search_speed=given)
          (searched,) = [written for written in sent if written.startswith(search)]
          self.assertIn(f"{field}{increments(speed):05}", searched)


class TestEmptyTipsInSimulation(_SimulatedPlateWithWater):
  """`empty_tips` after an aspirate: the pistons, the held air and the tips' trackers."""

  async def asyncSetUp(self):
    await super().asyncSetUp()
    self.written: List[str] = []
    log = self.driver._log_exchange

    def recorded(written: str, read: Optional[str]) -> None:
      self.written.append(written)
      log(written, read)

    self.driver._log_exchange = recorded  # type: ignore[method-assign]

  def _get_sent_moves(self) -> List[str]:
    return [s for s in self.written if s[2:4] == "DS"]

  async def test_emptying_forgets_the_air_and_the_liquid_the_tips_held(self):
    await self.pipettes.aspirate(
      self.wells[:2], [50.0, 20.0], use_channels=[0, 1], transport_air_volumes=[5.0, 5.0]
    )
    self.assertEqual(self.pipettes._held_transport_air, {0: 5.0, 1: 5.0})
    tips = [self.pipettes.get_mounted_tip(channel) for channel in (0, 1)]
    await self.pipettes.empty_tips([0, 1], reset_dispensing_drive_after=False)
    self.assertEqual(self.pipettes.piston_positions[:2], [-45.0, -45.0])
    self.assertEqual(self.pipettes._held_transport_air, {})
    self.assertEqual(self.driver.transport_air_uL, {})
    for tip in tips:
      assert tip is not None
      self.assertEqual(tip.tracker.get_used_volume(), 0.0)
    await self.pipettes.empty_tips(use_channels=[0, 1])
    read = await self.pipettes.dispensing_drives_request_uL_positions([0, 1])
    self.assertEqual(read[:2], [0.0, 0.0])
    self.assertEqual(self.pipettes.piston_positions[:2], [0.0, 0.0])

  async def test_with_no_channels_named_the_ones_carrying_tips_are_emptied(self):
    await self.pipettes.empty_tips()
    modules = sorted({s[:2] for s in self._get_sent_moves()})
    self.assertEqual(modules, ["P1", "P2", "P3", "P4"])


class TestBlowOutAirBeforeTheSearch(_SimulatedPlateWithWater):
  """A searched or touched aspiration draws its blow-out air before the search, in air, and its
  `C0 AS` carries none; an OFF aspiration keeps it in the command."""

  def _jet_class(self):
    from pylabrobot.hamilton.star.liquid_classes.mapping import get_star_liquid_class
    from pylabrobot.resources.liquid import Liquid

    tip = self.pipettes.get_mounted_tip(0)
    assert tip is not None
    found = get_star_liquid_class(
      tip_volume=tip.maximal_volume,
      is_core=False,
      is_tip=True,
      has_filter=tip.has_filter,
      liquid=Liquid.WATER,
      jet=True,
      blow_out=True,
    )
    assert found is not None and found.aspiration_blow_out_volume > 0
    return found

  def _record(self, *also: str) -> List[str]:
    sent: List[str] = []
    log = self.driver._log_exchange

    def recorded(written: str, read: Optional[str]) -> None:
      if written.startswith(("C0AS",) + also):
        sent.append(written)
      log(written, read)

    self.driver._log_exchange = recorded  # type: ignore[method-assign]
    return sent

  async def test_a_searched_aspiration_draws_its_air_first_and_sends_none(self):
    jet = self._jet_class()
    sent = self._record("P1DC", "P1ZL", "C0RL")
    await self.pipettes.aspirate(
      self.wells[:1], [50.0], jet=[True], blow_out=[True], lld_mode=Pipettes.LLDMode.CAPACITIVE
    )
    self.assertEqual([c[:4] for c in sent], ["P1DC", "P1ZL", "C0RL", "C0AS"])
    increments = self.pipettes.configuration.dispensing_drive_uL_to_increments(
      jet.aspiration_blow_out_volume
    )
    self.assertIn(f"dh{increments:04}", sent[0])
    self.assertIn("ba0000", sent[-1])
    # The piston model has the air, the corrected volume and the transport air; the drive agrees.
    expected = round(
      jet.aspiration_blow_out_volume
      + jet.compute_corrected_volume(50.0)
      + jet.aspiration_air_transport_volume,
      1,
    )
    self.assertAlmostEqual(self.pipettes.piston_positions[0], expected, delta=0.1)
    read = await self.pipettes.dispensing_drives_request_uL_positions()
    self.assertEqual(read[0], self.pipettes.piston_positions[0])

  async def test_in_a_mixed_batch_only_the_searched_channel_draws_beforehand(self):
    jet = self._jet_class()
    sent = self._record("P1DC", "P2DC", "P2ZL")
    await self.pipettes.aspirate(
      self.wells[:2],
      [50.0, 20.0],
      jet=[True, True],
      blow_out=[True, True],
      lld_mode=[Pipettes.LLDMode.OFF, Pipettes.LLDMode.CAPACITIVE],
    )
    self.assertEqual([c[:4] for c in sent], ["P2DC", "P2ZL", "C0AS"])
    air = round(jet.aspiration_blow_out_volume * 10)
    self.assertIn(f"ba{air:04} 0000", sent[-1])
    read = await self.pipettes.dispensing_drives_request_uL_positions()
    self.assertEqual(read[:2], self.pipettes.piston_positions[:2])

  async def test_a_touched_aspiration_draws_its_air_beforehand_too(self):
    self._jet_class()
    sent = self._record("P1DC", "P1ZH")
    await self.pipettes.aspirate(
      self.wells[3:4], [10.0], jet=[True], blow_out=[True], lld_mode=Pipettes.LLDMode.ZTOUCH
    )
    self.assertEqual([c[:4] for c in sent], ["P1DC", "P1ZH", "C0AS"])
    self.assertIn("ba0000", sent[-1])

  async def test_a_failed_air_draw_reads_the_pistons_back_and_moves_nothing_else(self):
    self._jet_class()
    original = self.driver.send_command

    async def failing_on_the_draw(module: str, command: str, **kwargs: Any):
      if command == "DC":
        raise STARFirmwareError(errors={}, raw_response="")
      return await original(module=module, command=command, **kwargs)

    self.driver.send_command = failing_on_the_draw  # type: ignore[assignment]
    sent = self._record("P1ZL")
    with self.assertRaises(STARFirmwareError):
      await self.pipettes.aspirate(
        self.wells[:1], [50.0], jet=[True], blow_out=[True], lld_mode=Pipettes.LLDMode.CAPACITIVE
      )
    self.assertEqual(sent, [])
    self.assertEqual(self.wells[0].tracker.get_used_volume(), 150.0)
    read = await self.pipettes.dispensing_drives_request_uL_positions()
    self.assertEqual(read[0], self.pipettes.piston_positions[0])
    discs = await self.pipettes.request_stop_disc_z_positions()
    self.assertAlmostEqual(discs[0], self.pipettes.configuration.z_range[1], delta=0.5)

  async def test_a_failed_command_after_the_draw_books_the_liquid_not_the_air(self):
    self._jet_class()
    original = self.driver.send_command

    async def failing_after_the_draw(module: str, command: str, **kwargs: Any):
      result = await original(module=module, command=command, **kwargs)
      if command == "AS":
        raise STARFirmwareError(errors={}, raw_response="")
      return result

    self.driver.send_command = failing_after_the_draw  # type: ignore[assignment]
    with self.assertLogs("pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"):
      with self.assertRaises(STARFirmwareError):
        await self.pipettes.aspirate(
          self.wells[:1], [50.0], jet=[True], blow_out=[True], lld_mode=Pipettes.LLDMode.CAPACITIVE
        )
    # The air was in the baseline already: the 50 uL of liquid is what the failure books.
    self.assertAlmostEqual(self.wells[0].tracker.volume, 100.0, delta=2.0)


class TestDispenseFirmware(unittest.IsolatedAsyncioTestCase):
  """`C0 DS` as legacy sends it: every field in the same order, at the same width."""

  async def asyncSetUp(self):
    self.pipettes = await simulated_channels()
    self.sent: List[str] = []

    async def recorded(module: str, command: str, **kwargs: Any):
      for swallowed in ("fmt", "read_timeout", "subsystem", "tip_pattern"):
        kwargs.pop(swallowed, None)
      self.sent.append(assemble_command(module=module, command=command, id_=None, **kwargs))

    self.pipettes._driver.send_command = recorded  # type: ignore[assignment]

  async def test_the_raw_dispense_is_legacy_dispense_pip_to_the_character(self):
    n = 2
    await self.pipettes._unchecked_fw_dispense(
      tip_pattern=[True, True],
      dispensing_mode=[2, 1],
      x_positions=[1234] * n,
      y_positions=[2160, 1980],
      minimum_height=[1000] * n,
      lld_search_height=[1500] * n,
      liquid_surface_no_lld=[1200] * n,
      pull_out_distance_transport_air=[100] * n,
      immersion_depth=[0] * n,
      immersion_depth_direction=[0] * n,
      surface_following_distance=[0] * n,
      second_section_height=[32] * n,
      second_section_ratio=[6180] * n,
      minimum_traverse_height_start=2450,
      minimum_z_end_position=2450,
      dispense_volumes=[1000] * n,
      dispense_speed=[1200] * n,
      cut_off_speed=[50] * n,
      stop_back_volume=[0] * n,
      transport_air_volume=[0] * n,
      blow_out_air_volume=[0] * n,
      lld_mode=[0] * n,
      side_touch_off_distance=0,
      dispense_position_above_z_touch_off=[0] * n,
      clld_sensitivity=[1] * n,
      plld_sensitivity=[1] * n,
      swap_speed=[100] * n,
      settling_time=[0] * n,
      mix_volume=[0] * n,
      mix_cycles=[0] * n,
      mix_position_from_liquid_surface=[0] * n,
      mix_speed=[1000] * n,
      mix_surface_following_distance=[0] * n,
      limit_curve_index=[0] * n,
      tadm_algorithm=False,
      recording_mode=0,
    )
    self.assertEqual(
      self.sent,
      [
        "C0DSdm2 1tmTrue Truexp01234 01234yp2160 1980zx1000 1000lp1500 1500zl1200 1200po0100 0100"
        "ip0000 0000it0 0fp0000 0000zu0032 0032zr06180 06180th2450te2450dv01000 01000ds1200 1200"
        "ss0050 0050rv000 000ta000 000ba0000 0000lm0 0dj00zo000 000ll1 1lv1 1de0100 0100wt00 00"
        "mv00000 00000mc00 00mp000 000ms1000 1000mh0000 0000gi000 000gj0gk0"
      ],
    )


class TestAMasterOlderThanTheExtendedPipParameters(unittest.IsolatedAsyncioTestCase):
  """A master built before them is sent none of them, on the commands that carry them."""

  async def asyncSetUp(self):
    self.pipettes, self.rack, _ = await channels_over_a_rack()
    device = cast(Any, self.pipettes._driver.configuration)
    device.firmware_date = EXTENDED_PIP_PARAMETERS_SINCE - datetime.timedelta(days=1)
    self.send = unittest.mock.AsyncMock(wraps=self.pipettes._driver.send_command)
    self.pipettes._driver.send_command = self.send  # type: ignore[method-assign]

  def sent(self, command: str) -> Mapping[str, Any]:
    return next(c.kwargs for c in self.send.call_args_list if c.kwargs.get("command") == command)

  async def test_the_tip_commands(self):
    await self.pipettes.initialize()
    await self.pipettes.pick_up_tips([self.rack.get_item("A1")])
    await self.pipettes.drop_tips([self.rack.get_item("A1")])
    self.assertNotIn("ti", self.sent("DI"))
    self.assertNotIn("td", self.sent("TP"))
    self.assertNotIn("ti", self.sent("TR"))

  async def test_aspirate_and_dispense(self):
    self.pipettes.get_mounted_tip = unittest.mock.Mock(  # type: ignore[method-assign]
      return_value=self.rack.get_item("A1").tip
    )
    self.pipettes._record_after_command = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    places = [Coordinate(300.0, 300.0, 150.0)]
    await self.pipettes._aspirate_in_one_move([0], places, [180.0], [120.0], [100.0])
    await self.pipettes._dispense_in_one_move([0], places, [180.0], [120.0], [100.0])
    for parameter in ("po", "gi", "gj", "gk", "lk", "ik", "sd", "se", "sz", "io"):
      self.assertNotIn(parameter, self.sent("AS"))
    for parameter in ("gi", "gj", "gk", "po"):
      self.assertNotIn(parameter, self.sent("DS"))


class TestDispenseInOneMove(unittest.IsolatedAsyncioTestCase):
  """One `C0 DS` from mm and uL: the fields it fills, the defaults it takes, what it refuses."""

  async def asyncSetUp(self):
    from pylabrobot.resources.hamilton.tip_creators import hamilton_tip_300uL_filter

    self.pipettes = await simulated_channels()
    self.tip = hamilton_tip_300uL_filter("tip")
    self.pipettes.get_mounted_tip = unittest.mock.Mock(return_value=self.tip)  # type: ignore[method-assign]
    self.fw = unittest.mock.AsyncMock()
    self.pipettes._unchecked_fw_dispense = self.fw  # type: ignore[method-assign]
    self.pipettes._record_after_command = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    self.locations = [Coordinate(300.0, 300.0, 150.0), Coordinate(300.0, 291.0, 150.0)]
    self.floors = [120.0, 120.0]
    self.searches = [180.0, 180.0]

  def sent(self) -> Mapping[str, Any]:
    assert self.fw.await_args is not None
    return self.fw.await_args.kwargs

  async def test_tadm_storage_without_tadm_monitoring_is_refused(self):
    with self.assertRaises(ValueError):
      await self.pipettes._dispense_in_one_move(
        [0, 1], self.locations, self.searches, self.floors, [10.0, 10.0], tadm_storage_level="all"
      )
    self.fw.assert_not_awaited()

  async def test_defaults_are_legacys_but_the_swap_speed_and_the_fields_are_tenths(self):
    await self.pipettes._dispense_in_one_move(
      [0, 1], self.locations, self.searches, self.floors, [100.0, 50.0]
    )
    self.fw.assert_awaited_once()
    sent = self.sent()
    traverse = round(self.pipettes.default_minimum_traverse_height * 10)
    self.assertEqual(sent["tip_pattern"], [True, True, False])
    self.assertEqual(sent["dispensing_mode"], [2, 2])
    self.assertEqual(sent["dispense_volumes"], [1000, 500])
    self.assertEqual(sent["dispense_speed"], [1200, 1200])
    self.assertEqual((sent["cut_off_speed"], sent["stop_back_volume"]), ([50, 50], [0, 0]))
    self.assertEqual(sent["liquid_surface_no_lld"], [1500, 1500])
    self.assertEqual(sent["minimum_height"], [1200, 1200])
    self.assertEqual(sent["lld_mode"], [0, 0])
    self.assertEqual(
      (sent["minimum_traverse_height_start"], sent["minimum_z_end_position"]), (traverse, traverse)
    )
    self.assertEqual((sent["swap_speed"], sent["settling_time"]), ([40, 40], [0, 0]))
    self.assertEqual(sent["side_touch_off_distance"], 0)
    self.assertEqual((sent["mix_cycles"], sent["mix_speed"]), ([0, 0], [10, 10]))
    self.assertEqual((sent["tadm_algorithm"], sent["recording_mode"]), (False, 0))
    self.pipettes._record_after_command.assert_awaited_once()  # type: ignore[attr-defined]

  async def test_jet_blow_out_and_empty_pick_the_firmwares_mode(self):
    for flags, mode in (
      ((False, False, False), 2),
      ((False, True, False), 3),
      ((True, False, False), 0),
      ((True, True, False), 1),
      ((False, False, True), 4),
    ):
      jet, blow_out, empty = flags
      await self.pipettes._dispense_in_one_move(
        [0],
        self.locations[:1],
        self.searches[:1],
        self.floors[:1],
        [10.0],
        jets=[jet],
        blow_outs=[blow_out],
        empties=[empty],
      )
      self.assertEqual(self.sent()["dispensing_mode"], [mode], flags)

  async def test_pressure_lld_is_for_aspirating(self):
    with self.assertRaises(ValueError) as refused:
      await self.pipettes._dispense_in_one_move(
        [0],
        self.locations[:1],
        self.searches[:1],
        self.floors[:1],
        [10.0],
        lld_modes=[Pipettes.LLDMode.PRESSURE],
      )
    self.assertIn("pressure LLD is for aspirating", str(refused.exception))
    self.fw.assert_not_awaited()

  async def test_refusals_come_before_anything_is_sent(self):
    with self.assertRaises(ValueError):
      await self.pipettes._dispense_in_one_move(
        [0, 1], self.locations, self.searches, self.floors, [10.0]
      )
    with self.assertRaises(ValueError):
      await self.pipettes._dispense_in_one_move(
        [0, 1],
        self.locations,
        self.searches,
        self.floors,
        [10.0, 10.0],
        stop_back_volumes=[20.0, 0.0],
      )
    self.fw.assert_not_awaited()


class TestDispenseInSimulation(_SimulatedPlateWithWater):
  """`dispense` over wells, the simulator answering the searches and moving the pistons."""

  def _record(self, *also: str) -> List[str]:
    sent: List[str] = []
    log = self.driver._log_exchange

    def recorded(written: str, read: Optional[str]) -> None:
      if written.startswith(("C0DS",) + also):
        sent.append(written)
      log(written, read)

    self.driver._log_exchange = recorded  # type: ignore[method-assign]
    return sent

  def _field(self, well, height: float) -> str:
    bottom = well.get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    return f"{round((bottom + height) * 10):04}"

  async def test_the_aspirate_and_the_dispense_carry_the_tadm_settings(self):
    sent = self._record("C0AS")
    await self.pipettes.aspirate(
      self.wells[:2], piston_volumes=[50.0, 20.0], tadm_monitoring=True, tadm_storage_level="all"
    )
    await self.pipettes.dispense(
      self.wells[2:4], piston_volumes=[50.0, 20.0], tadm_monitoring=True, tadm_storage_level="all"
    )
    self.assertEqual([c[:4] for c in sent], ["C0AS", "C0DS"])
    for command in sent:
      self.assertIn("gj1gk2", command)

  async def test_a_limit_curve_index_is_sent_with_tadm_monitoring(self):
    sent = self._record("C0AS")
    await self.pipettes.aspirate(
      self.wells[:2], piston_volumes=[50.0, 20.0], limit_curve_indices=[3, 4], tadm_monitoring=True
    )
    self.assertIn("gi003 004 003&gj1gk0", sent[0])

  async def test_tadm_storage_without_tadm_monitoring_is_refused(self):
    sent = self._record("C0AS")
    for step in (self.pipettes.aspirate, self.pipettes.dispense):
      for level in ("errors_only", "all"):
        with self.subTest(step=step.__name__, level=level), self.assertRaises(ValueError):
          await step(self.wells[:2], piston_volumes=[20.0, 20.0], tadm_storage_level=level)
    self.assertEqual(sent, [])

  async def test_the_tips_give_and_the_wells_take_in_one_command(self):
    await self.pipettes.aspirate(self.wells[:2], piston_volumes=[50.0, 20.0])
    sent = self._record()
    await self.pipettes.dispense(self.wells[2:4], piston_volumes=[50.0, 20.0])
    self.assertEqual(len(sent), 1)
    # At the surface, at the cavity bottom, LLD off, from 245 down and back.
    self.assertIn("dm2 2", sent[0])
    self.assertIn(f"zl{self._field(self.wells[2], 0.0)} {self._field(self.wells[3], 0.0)}", sent[0])
    self.assertIn("th2450te2450", sent[0])
    self.assertIn("dv00500 00200", sent[0])
    self.assertEqual([w.tracker.get_used_volume() for w in self.wells], [100.0, 80.0, 100.0, 20.0])
    tips = [self.pipettes.get_mounted_tip(channel) for channel in (0, 1)]
    self.assertEqual([tip.tracker.get_used_volume() for tip in tips if tip is not None], [0.0, 0.0])
    self.assertEqual(self.pipettes.piston_positions[:2], [0.0, 0.0])
    self.assertEqual((await self.pipettes.dispensing_drives_request_uL_positions())[:2], [0.0, 0.0])

  async def test_auto_surface_following_follows_what_each_dispense_adds(self):
    from pylabrobot.lib.liquid_handling.mix import Mix

    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0])
    sent = self._record("P1ZL")
    b1 = self.wells[1]
    await self.pipettes.dispense(
      [b1],
      piston_volumes=[50.0],
      auto_surface_following=True,
      post_mixes=[Mix(volume=20.0, repetitions=2, flow_rate=50.0, auto_surface_following=True)],
    )
    self.assertEqual([c[:4] for c in sent], ["P1ZL", "C0DS"])
    rise = b1.compute_height_from_volume(150.0) - b1.compute_height_from_volume(100.0)
    drop = b1.compute_height_from_volume(150.0) - b1.compute_height_from_volume(130.0)
    self.assertAlmostEqual(_get_fields(sent[-1], "fp")[0], rise * 10, delta=1)
    self.assertAlmostEqual(_get_fields(sent[-1], "mh")[0], drop * 10, delta=1)

  async def test_a_following_post_mix_beside_a_container_without_a_model(self):
    from pylabrobot.lib.liquid_handling.mix import Mix
    from pylabrobot.resources import PetriDish

    area = math.pi * 15.0**2
    modelled = PetriDish(
      name="modelled",
      diameter=30.0,
      height=15.0,
      material_z_thickness=2.0,
      compute_volume_from_height=lambda h: h * area,
      compute_height_from_volume=lambda v: v / area,
    )
    plain = PetriDish(name="plain", diameter=30.0, height=15.0, material_z_thickness=2.0)
    self.deck.assign_child_resource(modelled, location=Coordinate(250.0, 250.0, 100.0))
    self.deck.assign_child_resource(plain, location=Coordinate(250.0, 150.0, 100.0))
    modelled.tracker.set_volume(2_000.0)
    await self.pipettes.aspirate(self.wells[:2], piston_volumes=[50.0, 50.0])
    sent = self._record()
    await self.pipettes.dispense(
      [modelled, plain],
      piston_volumes=[50.0, 50.0],
      use_channels=[0, 1],
      liquid_heights=[5.0, 5.0],
      post_mixes=[
        Mix(volume=20.0, repetitions=2, flow_rate=50.0, auto_surface_following=True),
        None,
      ],
    )
    # Only the mixing channel's container is read; one draw of 20 uL lowers the risen surface.
    self.assertEqual(_get_fields(sent[-1], "mh")[:2], [round(20.0 / area * 10), 0])

  async def test_resource_offsets_and_jet_warn_and_send_what_offsets_and_jets_do(self):
    offset = Coordinate(1.0, 0.0, 0.0)
    sent = self._record("C0AS")
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0], offsets=[offset])
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0], resource_offsets=[offset])
    await self.pipettes.dispense(
      self.wells[3:4], piston_volumes=[50.0], offsets=[offset], jets=[True]
    )
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.dispense(
        self.wells[3:4], piston_volumes=[50.0], resource_offsets=[offset], jet=[True]
      )
    self.assertEqual([command[:4] for command in sent], ["C0AS", "C0AS", "C0DS", "C0DS"])
    self.assertEqual(sent[0], sent[1])
    self.assertEqual(sent[2], sent[3])

  async def test_the_mode_follows_the_blow_out_air_and_an_empty_wins(self):
    await self.pipettes.aspirate(
      self.wells[:3], piston_volumes=[30.0] * 3, blow_out_air_volumes=[10.0] * 3
    )
    before = self.pipettes.piston_positions[:2]
    sent = self._record()
    await self.pipettes.dispense(
      self.wells[:3],
      piston_volumes=[10.0] * 3,
      blow_out_air_volumes=[0.0, 5.0, 5.0],
      empty=[False, False, True],
    )
    self.assertIn("dm2 3 4", sent[0])
    # Only the blow-out mode pushes its air out after the liquid.
    after = self.pipettes.piston_positions[:2]
    self.assertEqual([b - a for b, a in zip(before, after)], [10.0, 15.0])
    self.assertEqual((await self.pipettes.dispensing_drives_request_uL_positions())[:2], after)
    await self.pipettes.dispense(
      self.wells[:2], piston_volumes=[10.0] * 2, jets=[True] * 2, blow_out_air_volumes=[0.0, 5.0]
    )
    self.assertIn("dm0 1", sent[1])

  async def test_a_deprecated_blow_out_warns_and_picks_the_mode_unless_the_air_contradicts_it(self):
    from pylabrobot.hamilton.star.liquid_classes.mapping import (
      StandardVolumeFilter_Water_DispenseJet_Empty as jet,
    )

    await self.pipettes.aspirate(self.wells[:2], piston_volumes=[100.0] * 2)
    sent = self._record()
    # The class's air is over 0: the flag still decides where it is given and the air is not.
    with self.assertWarns(DeprecationWarning):
      await self.pipettes.dispense(
        self.wells[2:4],
        [10.0] * 2,
        hamilton_liquid_classes=[jet] * 2,
        jets=[True] * 2,
        blow_out=[True, False],
      )
    self.assertIn("dm1 0", sent[0])
    sent = self._record("C0", "P")
    for flag, air in ((True, 0.0), (False, 5.0)):
      with self.assertWarns(DeprecationWarning), self.assertRaisesRegex(ValueError, "contradicts"):
        await self.pipettes.dispense(
          self.wells[2:4],
          piston_volumes=[10.0] * 2,
          blow_out=[True, flag],
          blow_out_air_volumes=[5.0, air],
        )
    self.assertEqual(sent, [])

  async def test_a_jet_with_blow_out_takes_the_liquid_class_fields_and_the_pistons_rest(self):
    from pylabrobot.hamilton.star.liquid_classes.mapping import get_star_liquid_class
    from pylabrobot.resources.liquid import Liquid

    await self.pipettes.aspirate(self.wells[:1], [50.0], jet=[True], blow_out=[True])
    tip = self.pipettes.get_mounted_tip(0)
    assert tip is not None
    water = get_star_liquid_class(
      tip_volume=tip.maximal_volume,
      is_core=False,
      is_tip=True,
      has_filter=tip.has_filter,
      liquid=Liquid.WATER,
      jet=True,
      blow_out=True,
    )
    assert water is not None
    sent = self._record()
    await self.pipettes.dispense(
      self.wells[3:4], [50.0], hamilton_liquid_classes=[water], jets=[True]
    )
    self.assertIn("dm1", sent[0])
    self.assertIn(f"dv{round(water.compute_corrected_volume(50.0) * 10):05}", sent[0])
    self.assertIn(f"ds{round(water.dispense_flow_rate * 10):04}", sent[0])
    self.assertIn(f"ba{round(water.dispense_blow_out_volume * 10):04}", sent[0])
    self.assertEqual(self.wells[3].tracker.get_used_volume(), 50.0)
    # Drawn with the aspiration class's air, pushed out with the dispense class's: the read is
    # the authority on what is left, and the model agrees with it.
    read = await self.pipettes.dispensing_drives_request_uL_positions()
    self.assertEqual(self.pipettes.piston_positions[0], read[0])

  async def test_a_capacitive_dispense_searches_first_and_dispenses_at_the_surface(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0])
    sent = self._record("P1ZL", "C0RL")
    await self.pipettes.dispense(
      self.wells[1:2], piston_volumes=[10.0], lld_mode=Pipettes.LLDMode.CAPACITIVE
    )
    self.assertEqual([c[:4] for c in sent], ["P1ZL", "C0RL", "C0DS"])
    surface = self._field(self.wells[1], self.wells[1].compute_height_from_volume(100.0))
    self.assertIn(f"th{int(surface) - 20:04}te2450", sent[-1])
    self.assertIn(f"zl{int(surface) - 20:04}", sent[-1])
    self.assertIn("lm0", sent[-1])
    # The tracker takes the measured volume, read in tenths of a millimetre, then the 10 given.
    self.assertAlmostEqual(self.wells[1].tracker.get_used_volume(), 110.0, delta=2.0)

  async def test_a_well_the_search_finds_fuller_than_the_model_is_refused_before_booking(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[100.0])
    # The model has 100 uL in B1; the search answers 300, leaving room for 60, not 100.
    full = self.wells[1].compute_height_from_volume(300.0)
    bottom = self.wells[1].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    self.pipettes._probe_batch_liquid_heights = unittest.mock.AsyncMock(  # type: ignore[method-assign]
      return_value={0: [round(bottom + full, 2)]}
    )
    sent = self._record()
    with self.assertRaises(RuntimeError) as refused:
      await self.pipettes.dispense(
        self.wells[1:2], piston_volumes=[100.0], lld_mode=Pipettes.LLDMode.CAPACITIVE
      )
    self.assertIn("room for", str(refused.exception))
    self.assertEqual(sent, [])
    self.assertAlmostEqual(self.wells[1].tracker.get_used_volume(), 300.0, delta=2.0)

  async def test_pressure_lld_is_refused_for_a_dispense(self):
    sent = self._record()
    with self.assertRaises(ValueError) as refused:
      await self.pipettes.dispense(
        self.wells[1:2], piston_volumes=[10.0], lld_mode=Pipettes.LLDMode.PRESSURE
      )
    self.assertIn("pressure LLD is for aspirating", str(refused.exception))
    self.assertEqual(sent, [])

  async def test_a_z_touch_dispenses_just_above_the_bottom_it_touched(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0])
    sent = self._record("P1ZH")
    await self.pipettes.dispense(
      self.wells[3:4], piston_volumes=[10.0], lld_mode=Pipettes.LLDMode.ZTOUCH
    )
    self.assertEqual([c[:4] for c in sent], ["P1ZH", "C0DS"])
    # 0.2 mm above the bottom touched, which stays the floor the command may not go below.
    self.assertIn(f"th{self._field(self.wells[3], 0.2)}te2450", sent[-1])
    self.assertIn(f"zl{self._field(self.wells[3], 0.2)}", sent[-1])
    self.assertIn(f"zx{self._field(self.wells[3], 0.0)}", sent[-1])
    self.assertEqual(self.wells[3].tracker.get_used_volume(), 10.0)

  async def test_a_channel_the_device_does_not_have_is_refused(self):
    sent = self._record()
    with self.assertRaises(ValueError):
      await self.pipettes.dispense(self.wells[:1], piston_volumes=[10.0], use_channels=[9])
    self.assertEqual(sent, [])

  async def test_what_the_firmware_does_not_take_is_refused_before_anything_moves(self):
    from pylabrobot.lib.liquid_handling.mix import Mix

    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[30.0])
    searching: Dict[str, Any] = {
      "piston_volumes": [2.0],
      "lld_mode": self.pipettes.LLDMode.CAPACITIVE,
    }
    mix = Mix(volume=2.0, repetitions=100, flow_rate=50.0)
    refused: List[Tuple[Any, Dict[str, Any], str]] = [
      (self.pipettes.aspirate, {**searching, "swap_speeds": [9999.0]}, "swap_speeds"),
      (self.pipettes.aspirate, {**searching, "piston_volumes": [-2.0]}, "piston_volumes"),
      (self.pipettes.aspirate, {**searching, "blow_out_air_volumes": [-1.0]}, "blow_out_air"),
      (self.pipettes.aspirate, {**searching, "pre_mixes": [mix]}, "mix_cycles"),
      (self.pipettes.dispense, {**searching, "swap_speeds": [9999.0]}, "swap_speeds"),
      (self.pipettes.dispense, {**searching, "piston_volumes": [-2.0]}, "piston_volumes"),
      (self.pipettes.dispense, {**searching, "post_mixes": [mix]}, "mix_cycles"),
    ]
    sent = self._record("")
    for command, kwargs, named in refused:
      with self.subTest(command=command.__name__, named=named):
        sent.clear()
        with self.assertRaisesRegex(ValueError, named):
          await command(self.wells[1:2], **kwargs)
        # Only reads of the tips and pistons go out.
        self.assertEqual([written for written in sent if written[2] not in "RQ"], [])

  async def test_off_dispenses_the_default_immersion_under_the_liquid_height(self):
    sent = self._record("C0DS")
    await self.pipettes.dispense(self.wells[:1], piston_volumes=[2.0], liquid_heights=[5.0])
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    self.assertIn(f"zl{round((bottom + 3.0) * 10):04}", sent[-1])
    self.assertIn("ip0000", sent[-1])

  async def test_a_none_among_immersion_depths_is_the_default(self):
    sent = self._record("C0AS")
    depths: Any = [None, 1.5]
    await self.pipettes.aspirate(
      self.wells[:2], [2.0, 2.0], liquid_heights=[5.0, 5.0], immersion_depths=depths
    )
    bottom = self.wells[0].get_location_wrt(self.deck, "c", "c", "cavity_bottom").z
    under = self.pipettes.default_immersion_depth
    starts = [round((bottom + 5.0 - depth) * 10) for depth in (under, 1.5)]
    self.assertIn(f"zl{starts[0]:04} {starts[1]:04}", sent[-1])

  async def test_a_piston_pushed_past_its_bottom_limit_is_refused_before_anything_moves(self):
    sent = self._record()
    with self.assertRaises(ValueError) as refused:
      await self.pipettes.dispense(self.wells[3:4], piston_volumes=[50.0])
    self.assertIn("stands at 0.0 uL and cannot push out 50.0 uL", str(refused.exception))
    self.assertIn("past its -45.0 uL limit", str(refused.exception))
    self.assertEqual(sent, [])

  async def test_a_well_without_room_is_refused_before_anything_moves(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0])
    self.wells[3].tracker.set_volume(355.0)
    sent = self._record()
    with self.assertRaises(ValueError) as refused:
      await self.pipettes.dispense(self.wells[3:4], piston_volumes=[10.0])
    self.assertIn("has room for 5.0 uL", str(refused.exception))
    self.assertEqual(sent, [])
    self.assertEqual(self.wells[3].tracker.get_used_volume(), 355.0)

  async def test_a_tip_holding_less_gives_what_it_holds_with_a_warning(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0])
    tip = self.pipettes.get_mounted_tip(0)
    assert tip is not None
    tip.tracker.set_volume(5.0)
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      await self.pipettes.dispense(self.wells[3:4], piston_volumes=[10.0])
    self.assertIn("from a tip holding 5.0 uL; the rest is air", logs.output[0])
    self.assertEqual(self.wells[3].tracker.get_used_volume(), 5.0)
    self.assertEqual(tip.tracker.get_used_volume(), 0.0)
    self.assertEqual(self.pipettes.piston_positions[0], 10.0)

  async def test_an_empty_takes_the_piston_to_rest_and_books_what_the_tip_held(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0])
    sent = self._record()
    await self.pipettes.dispense(self.wells[3:4], piston_volumes=[20.0], empty=[True])
    self.assertIn("dm4", sent[0])
    self.assertIn("dv00200", sent[0])
    self.assertEqual(self.pipettes.piston_positions[0], 0.0)
    self.assertEqual((await self.pipettes.dispensing_drives_request_uL_positions())[0], 0.0)
    # The tip is emptied whatever was asked: the well takes the 50 the tip held.
    self.assertEqual(self.wells[3].tracker.get_used_volume(), 50.0)
    tip = self.pipettes.get_mounted_tip(0)
    assert tip is not None
    self.assertEqual(tip.tracker.get_used_volume(), 0.0)

  async def test_the_stop_back_leaves_the_piston_where_the_dispense_did(self):
    # As a device showed: a 5 uL stop-back after 10 uL moved the piston by the 10 and the air held.
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0])
    sent = self._record()
    await self.pipettes.dispense(self.wells[3:4], piston_volumes=[30.0], stop_back_volumes=[5.0])
    self.assertIn("rv050", sent[0])
    self.assertEqual(self.pipettes.piston_positions[0], 20.0)
    self.assertEqual((await self.pipettes.dispensing_drives_request_uL_positions())[0], 20.0)

  async def test_an_empty_draws_its_transport_air_and_the_next_dispense_pushes_it(self):
    # As a device showed three times: an empty with 5 uL of transport air leaves the piston at 5.
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0])
    await self.pipettes.dispense(
      self.wells[3:4], piston_volumes=[20.0], empty=[True], transport_air_volumes=[5.0]
    )
    self.assertEqual(self.pipettes.piston_positions[0], 5.0)
    self.assertEqual((await self.pipettes.dispensing_drives_request_uL_positions())[0], 5.0)
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0])
    await self.pipettes.dispense(self.wells[3:4], piston_volumes=[10.0])
    self.assertEqual(self.pipettes.piston_positions[0], 10.0)
    self.assertEqual((await self.pipettes.dispensing_drives_request_uL_positions())[0], 10.0)

  async def test_the_transport_air_a_tip_holds_goes_out_ahead_of_the_next_dispense(self):
    # As a device showed: an aspirate's `ta` stays in the tip through later aspirates; a dispense
    # pushes it out ahead of its liquid, then draws its own `ta`, which the next one pushes out.
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[50.0], transport_air_volumes=[5.0])
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[10.0])
    self.assertEqual(self.pipettes.piston_positions[0], 65.0)
    for volume, air, standing in ((20.0, 0.0, 40.0), (10.0, 5.0, 35.0), (10.0, 0.0, 20.0)):
      await self.pipettes.dispense(
        self.wells[3:4], piston_volumes=[volume], transport_air_volumes=[air]
      )
      self.assertEqual(self.pipettes.piston_positions[0], standing)
      self.assertEqual((await self.pipettes.dispensing_drives_request_uL_positions())[0], standing)

  async def test_the_air_a_piston_holds_counts_toward_its_bottom_limit(self):
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[19.0], transport_air_volumes=[5.0])
    sent = self._record()
    with self.assertRaisesRegex(ValueError, "stands at 24.0 uL and cannot push out 70.0 uL"):
      await self.pipettes.dispense(self.wells[3:4], piston_volumes=[65.0])
    self.assertEqual(sent, [])

  async def test_a_tip_command_leaves_the_pistons_where_a_device_did(self):
    # A drop leaves each piston 10 uL up, a pick-up takes it to 0; the old tip's air goes with it.
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0], transport_air_volumes=[5.0])
    await self.pipettes.drop_tips([self.rack.get_item("A1")], use_channels=[0])
    self.assertEqual(self.pipettes.piston_positions[0], 35.0)
    await self.pipettes.pick_up_tips([self.rack.get_item("A2")], use_channels=[0])
    self.assertEqual(self.pipettes.piston_positions[0], 0.0)
    await self.pipettes.aspirate(self.wells[:1], piston_volumes=[20.0])
    await self.pipettes.dispense(self.wells[3:4], piston_volumes=[20.0])
    self.assertEqual(self.pipettes.piston_positions[0], 0.0)

  async def test_a_failed_command_books_what_the_pistons_gave(self):
    await self.pipettes.aspirate(self.wells[:2], piston_volumes=[50.0, 20.0])
    original = self.driver.send_command

    async def failing_after_channel_0_gave(module: str, command: str, **kwargs: Any):
      result = await original(module=module, command=command, **kwargs)
      if command == "DS":
        # The simulator pushed on both channels; the device stopped before channel 1 did.
        self.driver.dispensing_drive_uL[1] = 20.0
        raise STARFirmwareError(errors={}, raw_response="")
      return result

    self.driver.send_command = failing_after_channel_0_gave  # type: ignore[assignment]
    with self.assertLogs(
      "pylabrobot.hamilton.star.driver.features.pipettes", level="WARNING"
    ) as logs:
      with self.assertRaises(STARFirmwareError):
        await self.pipettes.dispense(self.wells[2:4], piston_volumes=[50.0, 20.0])
    self.assertEqual(len(logs.output), 1)
    self.assertIn("channel 0 gave 50.0 uL", logs.output[0])
    self.assertEqual([w.tracker.volume for w in self.wells[2:4]], [100.0, 0.0])
    tips = [self.pipettes.get_mounted_tip(channel) for channel in (0, 1)]
    self.assertEqual([tip.tracker.volume for tip in tips if tip is not None], [0.0, 20.0])


class TestJetDispenseOfWhatTheAspirateDrew(unittest.IsolatedAsyncioTestCase):
  """1000 uL filter tips over a 2 mL plate: a jet dispense pushes what the same class drew."""

  async def asyncSetUp(self):
    from pylabrobot.resources import set_tip_tracking, set_volume_tracking
    from pylabrobot.resources.corning.plates import cor_96_wellplate_2mL_Vb
    from pylabrobot.resources.hamilton import (
      PLT_CAR_L5AC_A00,
      TIP_CAR_480_A00,
      hamilton_96_tiprack_1000uL_filter,
    )

    set_tip_tracking(True)
    set_volume_tracking(True)
    self.addCleanup(set_tip_tracking, False)
    self.addCleanup(set_volume_tracking, False)
    self.deck = STARDeck()
    tips = TIP_CAR_480_A00(name="tips")
    tips[1] = self.rack = hamilton_96_tiprack_1000uL_filter(name="rack")
    self.deck.assign_child_resource(tips, track=22)
    plates = PLT_CAR_L5AC_A00(name="plates")
    plates[0] = self.plate = cor_96_wellplate_2mL_Vb(name="plate")
    self.deck.assign_child_resource(plates, track=30)
    self.driver = STARSimulationDriver(deck=self.deck, declared_configuration_json=RECORDING_STAR)
    await self.driver.setup()
    assert self.driver.pipettes is not None
    self.pipettes = self.driver.pipettes
    self.source, self.target = self.plate.get_well("A1"), self.plate.get_well("B1")
    self.source.tracker.set_volume(1500.0)
    await self.pipettes.pick_up_tips([self.rack.get_item("A1")])

  async def asyncTearDown(self):
    await self.driver.stop()

  def _jet_water(self):
    """The jet water class for the mounted tip, as a protocol looks it up."""
    from pylabrobot.hamilton.star.liquid_classes import get_star_liquid_class
    from pylabrobot.resources.liquid import Liquid

    tip = self.pipettes.get_mounted_tip(0)
    assert tip is not None
    water = get_star_liquid_class(
      tip_volume=tip.maximal_volume,
      is_core=False,
      is_tip=True,
      has_filter=tip.has_filter,
      liquid=Liquid.WATER,
      jet=True,
      blow_out=False,
    )
    assert water is not None
    return water

  async def test_321_uL_of_water_drawn_is_dispensed(self):
    # The class corrects 321 uL to 337.449 uL: kept as 337.4 once drawn, pushed as 337.45. The
    # 0.05 uL between them is rounding alone, and the dispense goes ahead.
    water = self._jet_water()
    await self.pipettes.aspirate([self.source], volumes=[321.0], hamilton_liquid_classes=[water])
    await self.pipettes.dispense(
      [self.target], volumes=[321.0], hamilton_liquid_classes=[water], jets=[True]
    )
    self.assertAlmostEqual(self.target.tracker.get_used_volume(), 321.0)

  async def test_a_drive_resting_below_zero_dispenses_what_it_drew(self):
    # As a device reads after a reset: 2 increments under zero. The 889.8 uL drawn then pushes out
    # 0.1 uL past where the piston stood, which is air, not a reason to refuse.
    water = self._jet_water()
    c = self.pipettes.configuration
    self.driver.dispensing_drive_uL[0] = 2 * -c.dispensing_drive_uL_per_increment
    await self.pipettes.dispensing_drive_request_uL_position(0)
    await self.pipettes.aspirate([self.source], volumes=[889.8], hamilton_liquid_classes=[water])
    await self.pipettes.dispense(
      [self.target], volumes=[889.8], hamilton_liquid_classes=[water], jets=[True]
    )
    self.assertAlmostEqual(self.target.tracker.get_used_volume(), 889.8)
