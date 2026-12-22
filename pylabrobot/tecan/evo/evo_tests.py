"""Tests of the EVO driver against the simulated device."""

import dataclasses
import unittest
from typing import List, Tuple

from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.resources.liquid import Liquid
from pylabrobot.resources.tecan.plate_carriers import MP_3Pos
from pylabrobot.resources.tecan.plates import DeepWell_96_Well, Microplate_96_Well, TecanPlate
from pylabrobot.resources.tecan.tecan_decks import EVO150Deck, EVO200Deck
from pylabrobot.resources.tecan.tip_carriers import DiTi_SBS_4_Pos_MCA96
from pylabrobot.resources.tecan.tip_creators import TecanTip, TipType
from pylabrobot.resources.tecan.tip_racks import DiTi_1000ul_LiHa, TecanTipRack
from pylabrobot.resources.tip_rack import TipSpot
from pylabrobot.resources.utils import create_ordered_items_2d
from pylabrobot.resources.well import Well
from pylabrobot.tecan.evo import (
  EVO,
  EVOSimulationDriver,
  LiHaSettings,
  MCA96Settings,
  get_liha_liquid_class,
)
from pylabrobot.tecan.evo.driver.errors import (
  EVOCrashError,
  EVODoorOpenError,
  EVOError,
  EVONoLiquidError,
  EVONotFittedError,
  EVOPlateNotGrippedError,
  EVOTipNotFetchedError,
  error_from_code,
)
from pylabrobot.tecan.evo.driver.protocol import assemble_command, parse_reply
from pylabrobot.tecan.evo.driver.simulator import _SimulatedError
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

  async def test_the_gripper_is_centred_on_the_plate(self):
    deck = EVO200Deck()
    driver = EVOSimulationDriver(deck=deck, initialized=True)
    carrier = MP_3Pos("carrier")
    deck.assign_child_resource(carrier, rails=21)
    carrier[0] = plate = Microplate_96_Well("plate")
    await driver.setup()
    assert driver.roma is not None
    driver.sent.clear()
    await driver.roma.pick_up_resource(plate)
    vectors = [text for text in motion(driver) if text.startswith("C1SAA")]
    # X 681.3, Y 234.6, Z 62.8 mm: where Tecan's definition of this carrier puts the gripper.
    # The plate is 0.1 mm less deep than the site.
    self.assertEqual(vectors[-1], "C1SAA2,6813,2346,628,900,,1,0,0")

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


def make_mca96_tip(name: str) -> TecanTip:
  """A tip like those of the MCA96."""
  return TecanTip(
    name=name,
    diameter=6.0,
    has_filter=False,
    size_z=43.1,
    maximal_volume=220.0,
    tip_type=TipType.MCADITI,
  )


def make_mca96_rack(name: str) -> TecanTipRack:
  """A rack of 96 such tips."""
  spots = create_ordered_items_2d(
    TipSpot,
    num_items_x=12,
    num_items_y=8,
    dx=9.4,
    dy=6.0,
    dz=20.0,
    item_dx=9.0,
    item_dy=9.0,
    size_x=9.0,
    size_y=9.0,
    make_tip=make_mca96_tip,
    name_prefix=name,
  )
  return TecanTipRack(
    name,
    size_x=127.8,
    size_y=85.5,
    size_z=60.0,
    z_start=1541.0,
    z_dispense=1531.0,
    z_max=1735.0,
    area=33.2,
    ordered_items=spots,
  )


class MCA96TipTests(unittest.IsolatedAsyncioTestCase):
  """Tips and liquid with the MCA96."""

  async def asyncSetUp(self):
    deck = EVO200Deck()
    carrier, plates = DiTi_SBS_4_Pos_MCA96("tips"), MP_3Pos("plates")
    deck.assign_child_resource(carrier, rails=40)
    deck.assign_child_resource(plates, rails=16)
    carrier[0] = self.rack = make_mca96_rack("rack")
    self.rack.fill()
    plates[0] = self.plate = Microplate_96_Well("plate")
    self.driver = EVOSimulationDriver(
      deck=deck,
      initialized=True,
      x_separations=SEPARATIONS,
      mca96=MCA96Settings(deck_origin=(49.8, 30.5, 210.5)),
    )
    await self.driver.setup(skip_initialization=True)
    assert self.driver.mca96 is not None
    self.mca = self.driver.mca96
    self.mca._settling_time = 0.0
    self.driver.sent.clear()

  async def test_places_follow_the_deck(self):
    x, y = self.mca.get_position_over(self.plate)
    await self.mca.move_to_resource(self.plate)
    self.assertEqual(motion(self.driver)[-1], f"W1PAA{round(x * 10)},{round(y * 10)}")
    moved = self.mca.get_position_over(self.plate, Coordinate(2, 3, 0))
    self.assertAlmostEqual(moved[0] - x, 2.0)
    self.assertAlmostEqual(moved[1] - y, -3.0)

  async def test_the_plunger_stays_in_its_range(self):
    await self.mca.move_plunger(100, flow_rate=50)
    self.assertEqual(await self.mca.request_plunger_position(), 30000)
    with self.assertRaises(ValueError):
      await self.mca.move_plunger(200, flow_rate=50)
    with self.assertRaises(ValueError):
      await self.mca.move_plunger(10, flow_rate=500)
    await self.mca.empty_plunger()
    self.assertEqual(await self.mca.request_plunger_position(), 50000)

  async def test_tips_come_and_go(self):
    tip = self.rack.get_item("A1").tip
    await self.mca.pick_up_tips(self.rack)
    self.assertTrue(self.mca.has_tips)
    self.assertTrue(all(spot.tip is None for spot in self.rack.get_all_items()))
    pickup = next(text for text in self.driver.sent if text.startswith("W1ATF"))
    start, end = [int(value) for value in pickup[5:].split(",")[:2]]
    self.assertEqual(start - end, 194)
    with self.assertRaises(RuntimeError):
      await self.mca.pick_up_tips(self.rack)
    await self.mca.drop_tips(self.rack)
    self.assertFalse(self.mca.has_tips)
    self.assertIs(self.rack.get_item("A1").tip, tip)
    drop = self.driver.sent.index("W1ATD")
    modes = [text for text in self.driver.sent if text.startswith("W1SSM")]
    self.assertEqual(modes, ["W1SSM1", "W1SSM0"] * 2)
    lowered = [text for text in self.driver.sent[:drop] if text.startswith("W1PAA,,")][-2:]
    self.assertIn(f"W1PAA,,{start + 110}", lowered)
    # it wiggles by 1 mm where the tips were let go, and ends where it began, before it goes up
    x, y = [round(value * 10) for value in self.mca.get_position_over(self.rack)]
    steps = ((10, 0), (10, 10), (-10, 10), (-10, -10), (10, -10), (0, 0))
    self.assertEqual(
      [text.rstrip(",") for text in self.driver.sent[drop:] if text.startswith("W1PAA")],
      [f"W1PAA{x + dx},{y + dy}" for dx, dy in steps] + ["W1PAA,,2370"],
    )

  async def test_mixing_draws_the_air_above_the_plate(self):
    await self.mca.pick_up_tips(self.rack)
    self.driver.sent.clear()
    await self.mca.mix(self.plate, volume=100, repetitions=2)
    strokes = [text for text in motion(self.driver) if text.startswith(("W1PPR", "W1PAA,,"))]
    z = self.mca._get_z(self.plate, self.plate.z_max)
    self.assertEqual(
      [text for text in strokes if not text.startswith("W1PAA,,,")],
      ["W1PPR-4000", f"W1PAA,,{round(z * 10)}"]
      + ["W1PPR-20000", "W1PPR20000"] * 2
      + ["W1PAA,,2370"],
    )
    self.assertEqual(await self.mca.request_plunger_position(), 50000)

  async def test_what_does_not_fit_moves_nothing(self):
    with self.assertRaises(RuntimeError):
      await self.mca.mix(self.plate, volume=100, repetitions=1)
    with self.assertRaises(RuntimeError):
      await self.mca.drop_tips(self.rack)
    with self.assertRaises(ValueError):
      await self.mca.move_plunger(300, flow_rate=50)
    self.assertEqual([text for text in motion(self.driver) if text != "W1T40RDP4"], [])
    await self.mca.pick_up_tips(self.rack)
    self.driver.sent.clear()
    with self.assertRaisesRegex(ValueError, "fit"):
      await self.mca.mix(self.plate, volume=210, repetitions=1)
    self.assertEqual(motion(self.driver), [])

  async def test_resources_need_the_settings(self):
    self.mca.settings = None
    with self.assertRaisesRegex(RuntimeError, "MCA96Settings"):
      await self.mca.move_to_resource(self.rack)

  async def test_missing_tips_stop_the_rail(self):
    exchange = self.driver._exchange

    async def missing(module, command, timeout):
      reply = await exchange(module, command, timeout)
      return b"\x02W1\x99\x00" if command[3:6] == b"ATF" else reply

    self.driver._exchange = missing  # type: ignore[method-assign]
    with self.assertRaises(EVOTipNotFetchedError):
      await self.mca.pick_up_tips(self.rack)
    self.assertFalse(self.mca.has_tips)
    self.assertTrue(all(spot.tip is not None for spot in self.rack.get_all_items()))
    with self.assertRaisesRegex(RuntimeError, "earlier move"):
      await self.mca.move_to(1000.0, 100.0)

  async def test_a_crash_on_the_way_down_leaves_the_smooth_mode(self):
    exchange = self.driver._exchange

    async def crash(module, command, timeout):
      reply = await exchange(module, command, timeout)
      return b"\x02W1\x8a\x00" if command[1:8] == b"W1PAA,," and command[8:9] != b"," else reply

    self.driver._exchange = crash  # type: ignore[method-assign]
    with self.assertRaises(EVOCrashError):
      await self.mca.pick_up_tips(self.rack)
    self.assertEqual(motion(self.driver)[-1], "W1SSM0")


class MCA96GripperTests(unittest.IsolatedAsyncioTestCase):
  """The MCA96's plate gripper."""

  async def asyncSetUp(self):
    deck = EVO150Deck()
    self.carrier = DiTi_SBS_4_Pos_MCA96("carrier")
    deck.assign_child_resource(self.carrier, rails=32)
    self.carrier[2] = self.plate = DeepWell_96_Well("plate")
    self.driver = EVOSimulationDriver(
      deck=deck,
      initialized=True,
      firmware={"C5": "LIHACU-V1.80-02/2016", "W1": "MCA-V1.21-04/2012"},
      ranges={"C5": (8849, 2841, 2100), "W1": (10669, 2957, 2373, 1280)},
      positions={"C5": (1795, 1031, 2100), "W1": (9169, 1000, 2373, 690)},
      mca96=MCA96Settings(deck_origin=(49.0, 30.5, 209.2), gripper_offset=(5.4, 2.0)),
    )
    await self.driver.setup(skip_initialization=True)
    assert self.driver.mca96 is not None
    self.mca = self.driver.mca96
    self.driver.sent.clear()

  def test_the_arm_stands_centred_over_each_site(self):
    places = [self.mca.get_grip_position(self.plate, self.carrier[i])[:2] for i in range(4)]
    for (x, y), expected in zip(places, (283.8, 187.8, 91.8, -4.2)):
      self.assertAlmostEqual(x, 841.3, delta=0.11)
      self.assertAlmostEqual(y, expected, delta=0.11)

  async def test_a_plate_moves_to_another_site(self):
    z = self.mca.get_grip_position(self.plate)[2]
    await self.mca.pick_up_resource(self.plate)
    self.assertIs(self.mca.held_resource, self.plate)
    sent = motion(self.driver)
    grip = next(i for i, text in enumerate(sent) if text.startswith("W1AGR"))
    self.assertEqual(sent[grip], "W1AGR749,100,75")
    self.assertEqual(sent[grip - 3 : grip], ["W1PAA,,,950", f"W1PAA,,{round(z * 10)}", "W1SSM0"])
    self.driver.sent.clear()
    await self.mca.drop_resource(self.carrier[3])
    self.assertIs(self.plate.parent, self.carrier[3])
    self.assertIsNone(self.mca.held_resource)
    self.assertEqual(
      motion(self.driver)[-4:],
      [f"W1PAA,,{round(z * 10) + 2}", "W1SSM0", "W1PAA,,,950", "W1PAA,,2373"],
    )

  async def test_a_held_plate_is_not_let_go_by_other_operations(self):
    await self.mca.pick_up_resource(self.plate)
    self.driver.sent.clear()
    with self.assertRaisesRegex(RuntimeError, "holds plate"):
      await self.mca.pick_up_resource(self.plate)
    with self.assertRaisesRegex(RuntimeError, "holds plate"):
      await self.mca.initialize_plunger()
    self.carrier[0] = make_mca96_rack("rack")
    with self.assertRaisesRegex(RuntimeError, "holds plate"):
      await self.mca.pick_up_tips(self.carrier[0].resource)
    with self.assertRaisesRegex(ValueError, "taken"):
      await self.mca.drop_resource(self.carrier[0])
    self.assertEqual(motion(self.driver), [])

  async def test_no_plate_leaves_the_gripper_open_and_raised(self):
    exchange = self.driver._exchange

    async def missing(module, command, timeout):
      if b"AGR" in command:
        self.driver.sent.append("W1AGR")
        return self.driver._reply(module, error=9)
      return await exchange(module, command, timeout)

    self.driver._exchange = missing  # type: ignore[method-assign]
    with self.assertRaises(EVOPlateNotGrippedError):
      await self.mca.pick_up_resource(self.plate)
    self.assertIsNone(self.mca.held_resource)
    self.assertEqual(motion(self.driver)[-2:], ["W1PAA,,,950", "W1PAA,,2373"])
    # The rail is free again.
    await self.mca.move_to(1000.0, 100.0)

  async def test_gripping_needs_a_calibrated_gripper(self):
    self.mca.settings = MCA96Settings(deck_origin=(49.0, 30.5, 209.2))
    with self.assertRaisesRegex(RuntimeError, "gripper_offset"):
      await self.mca.pick_up_resource(self.plate)
    with self.assertRaisesRegex(RuntimeError, "holds no plate"):
      await self.mca.drop_resource(self.carrier[0])


class LiHaPipettingTests(unittest.IsolatedAsyncioTestCase):
  """Pipetting with fixed tips in a plate and a trough."""

  async def asyncSetUp(self):
    self.deck = EVO200Deck()
    carrier = MP_3Pos("carrier")
    self.deck.assign_child_resource(carrier, rails=16)
    carrier[2] = self.plate = Microplate_96_Well("plate")
    well = Well("reservoir", size_x=120.0, size_y=80.0, size_z=39.0, max_volume=300000)
    well.location = Coordinate(3.9, 2.7, 1.0)
    carrier[1] = self.trough = TecanPlate(
      "trough", 127.8, 85.4, 40.0, 1791.0, 1857.0, 2034.0, 9760.0, ordered_items={"A1": well}
    )
    settings = LiHaSettings((4.5, 103.1, 120.0), 500, channel_offset=39.0, fixed_tips=True)
    self.driver = EVOSimulationDriver(deck=self.deck, liha=settings, initialized=True)
    self.liha = await self.start(self.driver)
    self.column = self.plate.get_items([f"{row}1" for row in "ABCDEFGH"])

  @staticmethod
  async def start(driver: EVOSimulationDriver):
    """The LiHa of a driver that is set up, with nothing sent yet."""
    await driver.setup()
    assert driver.liha is not None
    driver.liquid_z = [1145] * 8
    driver.sent.clear()
    return driver.liha

  def params(self, command: str) -> List[List[str]]:
    """The parameters of every time a command was sent to the LiHa."""
    prefix = f"C5{command}"
    return [text[5:].split(",") for text in self.driver.sent if text.startswith(prefix)]

  async def test_flushing_moves_whole_syringes(self):
    await self.liha.flush(1500.0)
    self.assertEqual(self.params("PPR"), [["3000"] * 8] * 3)
    self.assertEqual(self.params("PVL"), [["0"] * 8, *[["1"] * 8, ["0"] * 8] * 3])
    self.assertEqual(self.params("SEP"), [["5004"] * 8])
    self.assertEqual(self.params("PAA"), [["45", "1031", "90", *["1200"] * 8]])
    with self.assertRaises(ValueError):
      await self.liha.flush(700.0)

  async def test_channels_stand_over_a_column_and_centred_in_a_trough(self):
    column = self.liha._get_place(self.column, range(8))
    self.assertEqual(column.y_spacing, 9.0)
    some = self.liha._get_place(self.column[2:4], [2, 3])
    self.assertEqual(some, column)
    trough = self.liha._get_place([self.trough.get_item(0)] * 8, range(8))
    alone = self.liha._get_place([self.trough.get_item(0)], [0])
    self.assertAlmostEqual(alone.y - trough.y, 31.5)
    spread = self.liha._get_place([self.column[0], self.column[2]], [0, 1])
    self.assertEqual(spread.y_spacing, 18.0)

  async def test_places_the_channels_cannot_reach_together(self):
    row = self.plate.get_items(["A1", "A2"])
    for wells, channels in (
      (row, [0, 1]),
      ([self.column[1], self.column[0]], [0, 1]),
      (self.column[:2], [1, 0]),
      (self.column[:2], [7, 8]),
      (self.column[:2], [0]),
    ):
      with self.assertRaises(ValueError):
        await self.liha.aspirate(wells, [10.0] * len(wells), channels)
    self.assertEqual(motion(self.driver), [])

  async def test_a_volume_is_drawn_and_leaves_with_its_air(self):
    volumes = [10.0 * n for n in range(1, 9)]
    await self.liha.aspirate(self.column, volumes)
    self.assertEqual(self.params("MTR"), [[str(60 * n) for n in range(1, 9)]])
    self.assertEqual(
      await self.liha.request_plunger_volumes(), [volume + 30.0 for volume in volumes]
    )
    await self.liha.dispense(self.column, volumes)
    self.assertEqual(await self.liha.request_plunger_volumes(), [20.0] * 8)
    await self.liha.aspirate(self.column, volumes)
    self.assertEqual(self.params("PPR")[2], ["0"] * 8)
    await self.liha.dispense(self.column, volumes, blow_out=True)
    self.assertEqual(await self.liha.request_plunger_volumes(), [0.0] * 8)

  async def test_two_portions(self):
    await self.liha.aspirate(self.column, [100.0] * 8)
    for left in (70.0, 20.0):
      await self.liha.dispense(self.column, [50.0] * 8)
      self.assertEqual(await self.liha.request_plunger_volumes(), [left] * 8)
    with self.assertRaises(ValueError):
      await self.liha.dispense(self.column, [50.0] * 8)

  async def test_idle_channels_stay_raised(self):
    await self.liha.aspirate(self.column[1:3], [10.0, 20.0], [1, 2])
    self.assertEqual(self.params("PAA")[0][3:4] + self.params("PAA")[0][6:], ["2100"] * 6)
    self.assertEqual(self.params("MDT")[0][0], "6")
    self.assertEqual(self.params("MTR"), [["", "60", "120", "", "", "", "", ""]])

  async def test_the_search_ends_above_the_bottom(self):
    well = self.trough.get_item(0)
    bottom = self.liha._get_z(self.trough, self.trough.z_max, 39.0)
    heights = await self.liha.probe_liquid_heights([well] * 8, minimum_height=5.0)
    self.assertEqual(heights, [round(114.5 - bottom, 1)] * 8)
    self.assertEqual(self.params("SML"), [[str(round(10 * bottom) + 50)] * 8])

  async def test_a_channel_without_liquid(self):
    well = self.trough.get_item(0)
    self.driver.liquid_z = [1145] * 3 + [None] + [1145] * 4
    heights = await self.liha.probe_liquid_heights([well] * 8)
    self.assertEqual([height is None for height in heights], [c == 3 for c in range(8)])
    with self.assertRaises(EVONoLiquidError):
      await self.liha.aspirate([well] * 8, [10.0] * 8)
    self.assertEqual(self.params("MTR"), [])
    self.assertEqual(await self.liha.request_z_positions(), [210.0] * 8)
    self.driver.liquid_z = None
    await self.liha.aspirate([well] * 8, [10.0] * 8)

  async def test_a_given_height_needs_no_detection(self):
    well = self.trough.get_item(0)
    bottom = round(10 * self.liha._get_z(self.trough, self.trough.z_max, 39.0))
    await self.liha.aspirate([well], [10.0], liquid_height=10.0)
    await self.liha.dispense([well], [10.0], height=12.0)
    self.assertEqual(self.params("MDT"), [])
    self.assertEqual(self.params("MAZ")[0][0], str(bottom + 80))
    self.assertEqual(self.params("PAA")[1][3], str(bottom + 120))
    with self.assertRaises(ValueError):
      await self.liha.aspirate([well], [10.0], liquid_height=1.0)

  async def test_touching_the_liquid(self):
    well = self.trough.get_item(0)
    await self.liha.aspirate([well], [100.0])
    await self.liha.dispense([well], [100.0], touch_liquid=True)
    self.assertEqual(self.params("SBL")[1][0], "-10")
    self.assertEqual([p[0] for p in self.params("STZ")], ["-1", "1"])

  async def test_mixing_leaves_only_the_leading_air(self):
    await self.liha.mix(self.column, [50.0] * 8, 2, settling_time=0.0)
    self.assertEqual([p[0] for p in self.params("MTR")], ["300", "-300"] * 2)
    self.assertEqual(await self.liha.request_plunger_volumes(), [20.0] * 8)

  async def test_a_liquid_class_corrects_volumes_and_sets_the_speeds(self):
    water = get_liha_liquid_class(Liquid.WATER, TipType.STANDARD, 100.0)
    await self.liha.aspirate(self.column, [100.0] * 8, liquid_class=water)
    await self.liha.dispense(self.column, [100.0] * 8, liquid_class=water)
    self.assertEqual([p[0] for p in self.params("PPR")], ["120", "60"])
    self.assertEqual([p[0] for p in self.params("MTR")], ["625", "-685"])
    # 600 uL/s is more than a 500 uL syringe may do
    self.assertEqual([p[0] for p in self.params("SEP")], ["840", "1800", "840", "5004"])
    self.assertEqual([p[0] for p in self.params("SPP")], ["1800"])
    with self.assertRaises(ValueError):
      await self.liha.aspirate(self.column, [10.0] * 8, liquid_class=water)

  async def test_the_leading_air_leaves_with_the_last_liquid(self):
    water = get_liha_liquid_class(Liquid.WATER, TipType.STANDARD, 10.0)
    volume = water.compute_corrected_volume(10.0)
    await self.liha.aspirate(self.column, [10.0] * 8, liquid_class=water)
    held = (await self.liha.request_plunger_volumes())[0]
    self.assertAlmostEqual(held, 10.0 + 10.0 + volume + 5.0, delta=0.2)
    await self.liha.dispense(self.column, [volume / 2] * 8)
    held = (await self.liha.request_plunger_volumes())[0]
    self.assertAlmostEqual(held, 20.0 + volume / 2, delta=0.2)
    await self.liha.dispense(self.column, [volume / 2] * 8)
    self.assertEqual(await self.liha.request_plunger_volumes(), [10.0] * 8)

  async def test_a_class_can_touch_the_liquid_and_set_the_sensitivity(self):
    dmso = get_liha_liquid_class(Liquid.DMSO, TipType.STANDARD, 100.0)
    wet = dataclasses.replace(dmso, touch_liquid=True)
    well = self.trough.get_item(0)
    await self.liha.aspirate([well], [100.0], liquid_class=wet)
    await self.liha.dispense([well], [100.0], liquid_class=wet)
    self.assertEqual(self.params("SDM"), [["7", "2"]] * 2)
    with self.assertRaises(ValueError):
      get_liha_liquid_class(Liquid.WATER, TipType.STANDARD, 1.0)

  async def test_volumes_and_speeds_out_of_range_move_nothing(self):
    with self.assertRaises(ValueError):
      await self.liha.aspirate(self.column, [480.0] * 8)
    with self.assertRaises(ValueError):
      await self.liha.aspirate(self.column, [10.0] * 8, flow_rate=500.0)
    with self.assertRaises(ValueError):
      await self.liha.dispense(self.column, [10.0] * 8)
    self.assertEqual(motion(self.driver), [])

  async def test_pipetting_writes_no_flash_or_calibration(self):
    await self.liha.flush(500.0)
    await self.liha.mix(self.column, [10.0] * 8, 1, settling_time=0.0)
    await self.liha.aspirate(self.column, [10.0] * 8)
    await self.liha.dispense(self.column, [10.0] * 8, touch_liquid=True)
    self.assertEqual({text[2:5] for text in self.driver.sent} & FORBIDDEN, set())


class LiHaTipTests(unittest.IsolatedAsyncioTestCase):
  """Disposable tips on the LiHa."""

  async def asyncSetUp(self):
    self.deck = EVO200Deck()
    carrier = MP_3Pos("carrier")
    self.deck.assign_child_resource(carrier, rails=16)
    carrier[2] = self.rack = DiTi_1000ul_LiHa("tips")
    self.rack.fill()
    settings = LiHaSettings((4.5, 103.1, 120.0), 1000, channel_offset=-50.0)
    self.driver = EVOSimulationDriver(deck=self.deck, liha=settings, initialized=True)
    self.liha = await LiHaPipettingTests.start(self.driver)
    self.column = self.rack.get_items([f"{row}1" for row in "ABCDEFGH"])

  async def test_tips_come_and_go(self):
    await self.liha.pick_up_tips(self.column)
    self.assertEqual(sorted(self.liha.mounted_tips), list(range(8)))
    self.assertTrue(all(spot.tip is None for spot in self.column))
    with self.assertRaises(RuntimeError):
      await self.liha.pick_up_tips(self.column)
    with self.assertRaises(RuntimeError):
      await self.liha.flush(1000.0)
    await self.liha.drop_tips(self.column)
    self.assertEqual(self.liha.mounted_tips, {})
    self.assertTrue(all(spot.tip is not None for spot in self.column))
    self.assertIn("C5AST255,0", self.driver.sent)

  def miss(self, channel: int, times: int) -> None:
    """Let a channel get no tip the next times it is sent for one."""
    act, left = self.driver._act_channels, [times]

    def act_or_miss(liha, name, params):
      if name == "AGT" and params[0] >> channel & 1 and left[0] > 0:
        left[0] -= 1
        act(liha, name, [params[0] & ~(1 << channel), *params[1:]])
        raise _SimulatedError(26)
      act(liha, name, params)

    self.driver._act_channels = act_or_miss  # type: ignore[method-assign]

  def fetches(self) -> List[str]:
    """Which channels were sent for tips, one bit each."""
    return [text[5:].split(",")[0] for text in self.driver.sent if text.startswith("C5AGT")]

  async def test_only_a_channel_that_got_no_tip_tries_again(self):
    self.miss(1, times=2)
    await self.liha.pick_up_tips(self.column)
    self.assertEqual(self.fetches(), ["255", "2", "2"])
    self.assertEqual(sorted(self.liha.mounted_tips), list(range(8)))
    self.assertTrue(all(spot.tip is None for spot in self.column))

  async def test_a_missing_tip_is_reported_and_can_be_fetched_alone(self):
    self.miss(1, times=3)
    with self.assertRaises(EVOTipNotFetchedError):
      await self.liha.pick_up_tips(self.column)
    self.assertEqual(self.fetches(), ["255", "2", "2"])
    self.assertEqual(sorted(self.liha.mounted_tips), [0, 2, 3, 4, 5, 6, 7])
    self.assertIsNotNone(self.column[1].tip)
    await self.liha.pick_up_tips(self.column[1:2], [1])
    self.assertEqual(len(self.liha.mounted_tips), 8)

  async def test_the_retries_can_be_left_out(self):
    self.miss(1, times=1)
    with self.assertRaises(EVOTipNotFetchedError):
      await self.liha.pick_up_tips(self.column, retries=0)
    self.assertEqual(self.fetches(), ["255"])
    with self.assertRaises(ValueError):
      await self.liha.pick_up_tips(self.column[1:2], [1], retries=-1)

  async def test_pipetting_needs_tips(self):
    plate = Microplate_96_Well("plate")
    self.deck.get_resource("carrier")[1] = plate  # type: ignore[index]
    with self.assertRaises(RuntimeError):
      await self.liha.aspirate([plate.get_item("A1")], [10.0])

    self.assertEqual(motion(self.driver), [])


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
