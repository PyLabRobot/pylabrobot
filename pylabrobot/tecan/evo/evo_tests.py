"""Tests of the EVO driver against the simulated device."""

import unittest
from typing import List, Tuple

from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.resources.tecan.plate_carriers import MP_3Pos
from pylabrobot.resources.tecan.plates import Microplate_96_Well
from pylabrobot.resources.tecan.tecan_decks import EVO150Deck, EVO200Deck
from pylabrobot.tecan.evo import EVO, EVOSimulationDriver, LiHaSettings
from pylabrobot.tecan.evo.driver.errors import (
  EVOCrashError,
  EVODoorOpenError,
  EVOError,
  EVONotFittedError,
  error_from_code,
)
from pylabrobot.tecan.evo.driver.protocol import assemble_command, parse_reply
from pylabrobot.tecan.evo.driver.x_axis import plan_x_moves

FLUSH = LiHaSettings(flush_position=(4.5, 103.1, 120.0))
SEPARATIONS = {("C5", "W1"): 220.0, ("W1", "C1"): 244.0}

# Commands that write flash memory, or the calibration of an axis.
FORBIDDEN = set(
  "AWE ARE ACW SEO SGO SFV SOF SRS SKA SRX SRY SRZ SOX SOY SOZ SAX SAY SAS SLX SLY SLZ SMC ARX ARY "
  "ARZ NOC NOK CST ATP AAZ AAT WRP RAZ RAT PIF SBK SYS SED SYB SST SXT SCC SGD SBC SHS".split()
)


def motion(driver: EVOSimulationDriver) -> List[str]:
  """The commands a simulated device got that are not reports."""
  return [text for text in driver.sent if text[2] != "R"]


class ProtocolTests(unittest.TestCase):
  """The framing of commands and replies."""

  def test_command(self):
    self.assertEqual(assemble_command("C5", "PAA", [45, None, 90]), b"\x02C5PAA45,,90\x00")
    self.assertEqual(assemble_command("C1", "REE"), b"\x02C1REE\x00")

  def test_reply(self):
    self.assertEqual(parse_reply(b"\x02C5\x80-186,2825\x00"), ("C5", [-186, 2825]))
    self.assertEqual(parse_reply(b"\x02W1\x80@@@E@\x00"), ("W1", ["@@@E@"]))
    self.assertEqual(parse_reply(b"\x02C5\x80\x00"), ("C5", []))

  def test_malformed_reply(self):
    for reply in (b"", b"\x02C5\x80", b"xC5\x80\x00"):
      with self.assertRaises(ValueError):
        parse_reply(reply)

  def test_errors(self):
    with self.assertRaises(EVONotFittedError):
      parse_reply(b"\x02C7\x85\x00")
    self.assertIsInstance(error_from_code("C5", 10), EVOCrashError)
    self.assertIsInstance(error_from_code("O1", 18), EVODoorOpenError)
    self.assertEqual(error_from_code("C1", 99).message, "unknown error")
    self.assertEqual(str(error_from_code("C7", 9)), "C7 error 9: no liquid detected")


class PlanXMovesTests(unittest.TestCase):
  """Which arms are pushed aside."""

  limits = [(-140, 13559), (2060, 15371), (4500, 17288)]
  separations = [2200, 2440]

  def plan(self, positions: Tuple[int, int, int], index: int, target: int):
    return plan_x_moves(positions, self.limits, self.separations, index, target, tolerance=2)

  def test_nothing_in_the_way(self):
    self.assertEqual(self.plan((45, 13000, 15788), 0, 9000), [(0, 9000)])

  def test_a_neighbour_is_pushed_only_as_far_as_needed(self):
    self.assertEqual(self.plan((45, 9000, 15788), 0, 9000), [(1, 11200), (0, 9000)])

  def test_the_farthest_arm_moves_first(self):
    self.assertEqual(self.plan((45, 3000, 6000), 0, 9000), [(2, 13640), (1, 11200), (0, 9000)])

  def test_to_the_left(self):
    self.assertEqual(self.plan((8000, 11000, 14000), 2, 7000), [(0, 2360), (1, 4560), (2, 7000)])

  def test_no_room(self):
    with self.assertRaises(ValueError):
      self.plan((45, 13000, 15788), 0, 13000)

  def test_jitter_moves_nothing(self):
    self.assertEqual(self.plan((8999, 11199, 15788), 0, 9000), [(0, 9000)])

  def test_arms_that_are_too_close_may_only_part(self):
    self.assertEqual(self.plan((0, 1300, 15788), 1, 9000), [(1, 9000)])
    with self.assertRaises(ValueError):
      self.plan((0, 1300, 15788), 1, 2100)


class SetupTests(unittest.IsolatedAsyncioTestCase):
  """Discovery and initialization."""

  async def test_initialization_of_every_arm(self):
    driver = EVOSimulationDriver(deck=EVO200Deck(), liha=FLUSH, x_separations=SEPARATIONS)
    await driver.setup()
    eight = ",".join(["{}"] * 8)
    self.assertEqual(
      motion(driver),
      [
        "C5PIA",
        "C5BMX2",
        "W1PIB",
        "W1PIA",
        "C1PIA",
        "C1BMX2",
        "C1PIX",
        "C1SAA1,15788,2000,2464,1800,,1,0,0",
        "C1AAC",
        "W1PIA",
        "W1PAA13348,1000",
        "W1BMA0,0,0",
        "W1PAA,,,1284",
        "W1PID",
        "W1ASH0",
        "W1ASH0",
        "W1SLP1152000,80000,3200000",
        "W1PPA50000",
        "C5PIX",
        "C5SHZ" + eight.format(*[2100] * 8),
        "C5PAA45,1031,90," + eight.format(*[1200] * 8),
        "C5PID255",
        "C5PVL" + eight.format(*[1] * 8),
        "C5PPR" + eight.format(*[100] * 8),
        "C5PVL" + eight.format(*[0] * 8),
        "C5SEP" + eight.format(*[1800] * 8),
        "C5PPR" + eight.format(*[-100] * 8),
        "C5PAZ" + eight.format(*[2100] * 8),
      ],
    )
    self.assertTrue(await driver.request_initialized())

  async def test_initialized_arms_are_left_alone(self):
    driver = EVOSimulationDriver(initialized=True)
    await driver.setup()
    self.assertEqual(motion(driver), [])

  async def test_skipping_initialization(self):
    driver = EVOSimulationDriver(x_speed=100)
    await driver.setup(skip_initialization=True)
    self.assertEqual(motion(driver), [])
    self.assertFalse(await driver.request_initialized())

  async def test_two_lihas(self):
    driver = EVOSimulationDriver(
      liha=LiHaSettings(flush_position=(329.5, 103.1, 120.0)),
      liha2=LiHaSettings(flush_position=(929.5, 103.1, 120.0), out_of_service_channels=(7,)),
      firmware={
        "C5": "LIHACU-V1.60-02/2010",
        "C7": "LIHACU-V1.60-02/2010",
        "C1": "ROMACU-V2.21-09/2007",
      },
      ranges={
        "C5": (14538, 2825, 2100),
        "C7": (15864, 2825, 2100),
        "C1": (17284, 4000, 2540, 3600, 1300),
      },
      positions={
        "C5": (-186, 1031, 2100),
        "C7": (1129, 1031, 2100),
        "C1": (2540, 2000, 2464, 1800, 900),
      },
    )
    await driver.setup()
    sent = motion(driver)
    self.assertLess(sent.index("C7PIX"), sent.index("C5PIX"))
    self.assertLess(sent.index("C7PID127"), sent.index("C5PID255"))
    self.assertIn("C7PPR100,100,100,100,100,100,100,", sent)
    self.assertIn("C7PAA9295,1031,90,1200,1200,1200,1200,1200,1200,1200,2100", sent)
    self.assertIsNone(driver.mca96)

  async def test_an_mca96_without_a_gripper(self):
    firmware = {"W1": "MCA-V1.21-04/2012", "C1": "ROMACU-V2.21-09/2007"}
    driver = EVOSimulationDriver(
      firmware=firmware,
      ranges={"W1": (15377, 2942, 2368), "C1": (17270, 4000, 2540, 3600, 1300)},
      positions={"W1": (13000, 1000, 2368), "C1": (15788, 2000, 2464, 1800, 900)},
    )
    await driver.setup()
    assert driver.mca96 is not None
    self.assertIsNone(driver.mca96.configuration.gripper_max)
    self.assertIsNone(driver.liha)
    self.assertFalse(any(text.startswith("W1PAA,,,") for text in driver.sent))

  async def test_missing_settings_move_nothing(self):
    driver = EVOSimulationDriver(liha=None)
    with self.assertRaisesRegex(ValueError, "LiHaSettings"):
      await driver.setup()
    self.assertEqual(motion(driver), [])

  async def test_a_wash_station_under_the_parked_arms_moves_nothing(self):
    driver = EVOSimulationDriver(liha=LiHaSettings(flush_position=(1200.0, 103.1, 120.0)))
    with self.assertRaisesRegex(ValueError, "apart"):
      await driver.setup()
    self.assertEqual(motion(driver), [])

  async def test_a_deck_of_another_size_is_refused(self):
    driver = EVOSimulationDriver(deck=EVO150Deck())
    with self.assertRaisesRegex(ValueError, "wide"):
      await driver.setup()
    self.assertEqual(motion(driver), [])

  async def test_an_unknown_arm_is_refused(self):
    driver = EVOSimulationDriver(
      firmware={"C5": "LIHACU-V1.60-02/2010", "W1": "PNPCU-V2.10-02/2010"}
    )
    with self.assertRaisesRegex(ValueError, "not supported"):
      await driver.setup()
    self.assertEqual(motion(driver), [])

  async def test_x_speed_is_limited_and_put_back(self):
    driver = EVOSimulationDriver(x_speed=100, initialized=True)
    await driver.setup()
    limited = ["C5SFX1000,1600", "W1SPA2,1000,1000", "C1SFX1000,1600"]
    self.assertEqual(motion(driver), limited)
    await driver.stop()
    self.assertEqual(
      motion(driver)[3:], ["C5SFX10000,1600", "W1SPA2,10000,10000", "C1SFX10000,1600"]
    )

  async def test_a_failed_setup_puts_the_speeds_back(self):
    driver = EVOSimulationDriver(x_speed=100)
    exchange = driver._exchange

    async def crash(module, command, timeout):
      reply = await exchange(module, command, timeout)
      return b"\x02C5\x8a\x00" if command[1:6] == b"C5PIX" else reply

    driver._exchange = crash  # type: ignore[method-assign]
    with self.assertRaises(EVOCrashError):
      await driver.setup()
    self.assertEqual(motion(driver)[-1], "C1SFX10000,1600")

  async def test_no_command_writes_flash_or_calibration(self):
    driver = EVOSimulationDriver(x_speed=100)
    await driver.setup()
    await driver.stop()
    self.assertEqual({text[2:5] for text in driver.sent} & FORBIDDEN, set())

  async def test_a_lost_reply_stops_the_link(self):
    driver = EVOSimulationDriver(initialized=True)
    await driver.setup()

    async def lose(*args):
      raise TimeoutError

    exchange, driver._exchange = driver._exchange, lose  # type: ignore[method-assign]
    with self.assertRaises(TimeoutError):
      await driver.send_command("C5", "REE")
    driver._exchange = exchange  # type: ignore[method-assign]
    with self.assertRaisesRegex(RuntimeError, "out of step"):
      await driver.send_command("C5", "REE")
    await driver.setup()
    await driver.send_command("C5", "REE")


class MovingTests(unittest.IsolatedAsyncioTestCase):
  """Moves of an initialized device."""

  async def asyncSetUp(self):
    self.driver = EVOSimulationDriver(
      x_separations=SEPARATIONS, initialized=True, deck=EVO200Deck()
    )
    self.evo = EVO(deck=self.driver.require_deck(), driver=self.driver)
    await self.evo.setup()
    self.driver.sent.clear()

  async def test_liha_pushes_a_lowered_mca96_aside(self):
    assert self.evo.liha is not None and self.evo.mca96 is not None
    await self.evo.mca96.move_to(1000.0, 100.0)
    await self.evo.mca96.move_to_z_position(150.0)
    self.driver.sent.clear()
    await self.evo.liha.move_to(900.0, 103.1, [210.0] * 8)
    top = ",".join(["2100"] * 8)
    self.assertEqual(
      motion(self.driver),
      ["W1PAA,,2370", "W1PAA11200", f"C5SHZ{top}", f"C5PAA9000,1031,90,{top}"],
    )

  async def test_positions_out_of_reach_move_nothing(self):
    assert self.evo.liha is not None
    for x, y, z in ((1400.0, 100.0, 210.0), (100.0, 300.0, 210.0), (100.0, 100.0, 211.0)):
      with self.assertRaises(ValueError):
        await self.evo.liha.move_to(x, y, [z] * 8)
    self.assertEqual(motion(self.driver), [])
    await self.evo.liha.move_to(100.0, 100.0, [210.0] * 8)

  async def test_a_failed_move_stops_the_rail(self):
    assert self.evo.liha is not None
    exchange = self.driver._exchange

    async def crash(module, command, timeout):
      if b"PAA" in command:
        return b"\x02C5\x8a\x00"
      return await exchange(module, command, timeout)

    self.driver._exchange = crash  # type: ignore[method-assign]
    with self.assertRaises(EVOCrashError):
      await self.evo.liha.move_to(100.0, 100.0, [210.0] * 8)
    self.driver._exchange = exchange  # type: ignore[method-assign]
    with self.assertRaisesRegex(RuntimeError, "earlier move"):
      await self.evo.liha.move_to(100.0, 100.0, [210.0] * 8)
    self.driver.x_axis.acknowledge_fault()
    await self.evo.liha.move_to(100.0, 100.0, [210.0] * 8)

  async def test_doors(self):
    await self.evo.doors.lock()
    await self.evo.doors.unlock()
    self.assertEqual(motion(self.driver), ["O1ALO1,1", "O1ALO2,1", "O1ALO1,0", "O1ALO2,0"])

  async def test_unlocking_tries_both_locks(self):
    exchange = self.driver._exchange

    async def fail_first(module, command, timeout):
      reply = await exchange(module, command, timeout)
      return b"\x02O1\x81\x00" if command == b"\x02O1ALO1,0\x00" else reply

    self.driver._exchange = fail_first  # type: ignore[method-assign]
    with self.assertRaises(EVOError):
      await self.evo.doors.unlock()
    self.assertEqual(motion(self.driver), ["O1ALO1,0", "O1ALO2,0"])


class RoMaTests(unittest.IsolatedAsyncioTestCase):
  """Moving plates."""

  async def set_up(self, firmware: str):
    driver = EVOSimulationDriver(
      deck=EVO200Deck(),
      firmware={"C5": "LIHACU-V1.60-02/2010", "C1": firmware},
      initialized=True,
    )
    evo = EVO(deck=driver.require_deck(), driver=driver)
    carrier = MP_3Pos("carrier")
    evo.deck.assign_child_resource(carrier, rails=20)
    plate = Microplate_96_Well("plate")
    carrier[0] = plate
    await evo.setup()
    driver.sent.clear()
    assert evo.roma is not None
    return driver, evo.roma, carrier, plate

  async def test_moving_a_plate(self):
    driver, roma, carrier, plate = await self.set_up("ROMACU-V2.21-09/2007")
    await roma.pick_up_resource(plate)
    self.assertIs(roma.held_resource, plate)
    picked = motion(driver)
    driver.sent.clear()
    await roma.drop_resource(carrier[2])
    self.assertIs(plate.parent, carrier[2])
    self.assertIsNone(roma.held_resource)
    self.assertEqual(
      [text[2:5] for text in picked],
      [
        "SFY",
        "SFZ",
        "SFR",
        "SAA",
        "AAC",
        "PAG",
        "STW",
        "SAA",
        "SAA",
        "AAC",
        "SFY",
        "SFR",
        "SGG",
        "AGR",
      ],
    )
    vectors = [text.split(",") for text in motion(driver) if text.startswith("C1SAA")]
    self.assertEqual(
      [vector[-1] for vector in vectors], ["1", "2", "3", "4", "3", "0", "1", "2", "0"]
    )

  async def test_firmware_without_window_classes(self):
    driver, roma, carrier, plate = await self.set_up("ROMACU-V2.00-10/2003")
    await roma.pick_up_resource(plate)
    await roma.drop_resource(carrier[1])
    sent = motion(driver)
    self.assertFalse(any(text[2:5] in ("STW", "AAC") for text in sent))
    self.assertTrue(all(len(t.split(",")) == 7 for t in sent if t.startswith("C1SAA")))
    self.assertIn("C1SGG100,75", sent)

  async def test_refusals(self):
    driver, roma, carrier, plate = await self.set_up("ROMACU-V2.21-09/2007")
    with self.assertRaises(RuntimeError):
      await roma.drop_resource(carrier[1])
    loose = Microplate_96_Well("loose")
    driver.require_deck().assign_child_resource(loose, location=Coordinate(1500, 100, 0))
    with self.assertRaises(ValueError):
      await roma.pick_up_resource(loose)
    other = Microplate_96_Well("other")
    carrier[1] = other
    await roma.pick_up_resource(plate)
    with self.assertRaisesRegex(ValueError, "taken"):
      await roma.drop_resource(carrier[1])


class DeviceTests(unittest.TestCase):
  """The device resource."""

  def test_the_deck_is_a_child(self):
    deck = EVO200Deck()
    evo = EVO(deck=deck, simulation=True)
    self.assertIs(deck.parent, evo)

  def test_a_driver_or_a_simulation(self):
    with self.assertRaises(ValueError):
      EVO(deck=EVO200Deck())
    with self.assertRaises(ValueError):
      EVO(deck=EVO200Deck(), driver=EVOSimulationDriver(), simulation=True)


if __name__ == "__main__":
  unittest.main()
