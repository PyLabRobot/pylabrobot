"""Unit tests for AirLiHa, against a mocked USB connection."""

import unittest
import unittest.mock
from typing import List
from unittest.mock import AsyncMock, call

from pylabrobot.legacy.liquid_handling.backends.tecan.errors import TecanError
from pylabrobot.legacy.liquid_handling.backends.tecan.EVO_backend import (
  AirLiHa,
  EVOArm,
  EVOBackend,
  LiHa,
  ZaapMotion,
)
from pylabrobot.legacy.liquid_handling.liquid_handler import compute_channel_offsets
from pylabrobot.legacy.liquid_handling.standard import (
  Drop,
  Pickup,
  SingleChannelAspiration,
  SingleChannelDispense,
)
from pylabrobot.resources import (
  Coordinate,
  EVO150Deck,
)
from pylabrobot.resources.tecan.plate_carriers import MP_3Pos
from pylabrobot.resources.tecan.plates import Microplate_96_Well
from pylabrobot.resources.tecan.tip_carriers import DiTi_3Pos
from pylabrobot.resources.tecan.tip_creators import TecanTip, TipType
from pylabrobot.resources.tecan.tip_racks import TecanTipRack
from pylabrobot.resources.tecan.trash import Trash_Container
from pylabrobot.resources.tip_rack import TipSpot
from pylabrobot.resources.utils import create_ordered_items_2d


def _tip(name: str) -> TecanTip:
  return TecanTip(
    name=name,
    diameter=7.9,
    has_filter=False,
    size_z=30.0,
    maximal_volume=55.0,
    tip_type=TipType.DITI,
  )


def _tip_rack(name: str) -> TecanTipRack:
  """A rack with the geometry of `DiTi_50ul_SBS_LiHa`. The library's Tecan tips have no
  diameter and cannot be built."""
  return TecanTipRack(
    name=name,
    size_x=128.2,
    size_y=86.8,
    size_z=30.0,
    z_start=1360.0,
    z_dispense=1360.0,
    z_max=1660.0,
    area=33.2,
    ordered_items=create_ordered_items_2d(
      TipSpot,
      num_items_x=12,
      num_items_y=8,
      dx=10.1,
      dy=7.0,
      dz=-5.3,
      item_dx=9.0,
      item_dy=9.0,
      size_x=9.0,
      size_y=9.0,
      make_tip=_tip,
      name_prefix=name,
    ),
  )


class AirLiHaTestBase(unittest.IsolatedAsyncioTestCase):
  """Base class with a mocked EVOBackend + AirLiHa driver."""

  def setUp(self):
    super().setUp()

    self.evo = EVOBackend(diti_count=8, liha="air")
    self.mock_send = AsyncMock()
    self.evo.send_command = self.mock_send  # type: ignore[method-assign]

    async def send_command(module, command, params=None, **kwargs):
      if command == "RPX":
        return {"data": [9000]}
      if command == "RPY":
        return {"data": [90]}
      if command == "RPZ":
        return {"data": [2100]}
      if command == "RNT":
        return {"data": [8]}
      if command.startswith("T2") and "RFV" in command:
        return {"data": ["XP2000-V1.20-02/2015", "1.2.0.10946", "ZMA"]}
      if command.startswith("T2") and "RCS" in command:
        return {"data": []}
      return {"data": []}

    self.mock_send.side_effect = send_command

    self.deck = EVO150Deck()
    self.evo.set_deck(self.deck)

    self.evo.setup = AsyncMock()  # type: ignore[method-assign]
    self.evo._num_channels = 8
    self.evo._x_range = 9866
    self.evo._y_range = 2833
    self.evo._z_range = 2100
    self.evo._liha_connected = True
    self.evo._roma_connected = False
    self.evo._mca_connected = False
    self.air_liha = AirLiHa(self.evo, EVOBackend.LIHA)
    self.evo.liha = self.air_liha

    # Deck setup
    self.tip_carrier = DiTi_3Pos(name="tip_carrier")
    self.tip_carrier[0] = self.tip_rack = _tip_rack(name="tips")
    self.deck.assign_child_resource(self.tip_carrier, rails=15)

    self.plate_carrier = MP_3Pos(name="plate_carrier")
    self.plate_carrier[0] = self.plate = Microplate_96_Well(name="plate")
    self.deck.assign_child_resource(self.plate_carrier, rails=25)

    self.mock_send.reset_mock()


class ConversionFactorTests(AirLiHaTestBase):
  """Test that Air LiHa uses correct conversion factors (106.4/213)."""

  def test_steps_per_ul(self):
    self.assertEqual(AirLiHa.STEPS_PER_UL, 106.4)

  def test_speed_factor(self):
    self.assertEqual(AirLiHa.SPEED_FACTOR, 213.0)

  def test_aspirate_airgap_uses_air_factors(self):
    """Verify airgap calculation uses 106.4 steps/uL and 213 speed factor."""
    from pylabrobot.legacy.liquid_handling.liquid_classes.tecan import TecanLiquidClass

    tlc = TecanLiquidClass(
      lld_mode=7,
      lld_conductivity=1,
      lld_speed=60,
      lld_distance=4,
      clot_speed=50,
      clot_limit=4,
      pmp_sensitivity=1,
      pmp_viscosity=1,
      pmp_character=0,
      density=1,
      calibration_factor=1.0,
      calibration_offset=0,
      aspirate_speed=50,
      aspirate_delay=200,
      aspirate_stag_volume=0,
      aspirate_stag_speed=20,
      aspirate_lag_volume=10,
      aspirate_lag_speed=70,
      aspirate_tag_volume=5,
      aspirate_tag_speed=20,
      aspirate_excess=0,
      aspirate_conditioning=0,
      aspirate_pinch_valve=False,
      aspirate_lld=False,
      aspirate_lld_position=3,
      aspirate_lld_offset=0,
      aspirate_mix=False,
      aspirate_mix_volume=100,
      aspirate_mix_cycles=1,
      aspirate_retract_position=4,
      aspirate_retract_speed=5,
      aspirate_retract_offset=-5,
      dispense_speed=600,
      dispense_breakoff=400,
      dispense_delay=0,
      dispense_tag=False,
      dispense_pinch_valve=False,
      dispense_lld=False,
      dispense_lld_position=7,
      dispense_lld_offset=0,
      dispense_touching_direction=0,
      dispense_touching_speed=10,
      dispense_touching_delay=100,
      dispense_mix=False,
      dispense_mix_volume=100,
      dispense_mix_cycles=1,
      dispense_retract_position=1,
      dispense_retract_speed=50,
      dispense_retract_offset=0,
    )

    # Leading airgap: 10uL at 70uL/s
    pvl, sep, ppr = self.air_liha._aspirate_airgap([0], [tlc], "lag")
    self.assertEqual(sep[0], int(70 * 213))  # 14910
    self.assertEqual(ppr[0], int(10 * 106.4))  # 1064

    # Trailing airgap: 5uL at 20uL/s
    pvl, sep, ppr = self.air_liha._aspirate_airgap([0], [tlc], "tag")
    self.assertEqual(sep[0], int(20 * 213))  # 4260
    self.assertEqual(ppr[0], int(5 * 106.4))  # 532


class ForceModeSFRTests(AirLiHaTestBase):
  """Test that force mode commands are sent correctly."""

  def test_sfr_constants(self):
    self.assertEqual(ZaapMotion.SFR_ACTIVE, 133120)
    self.assertEqual(ZaapMotion.SFR_IDLE, 3752)
    self.assertEqual(ZaapMotion.SDP_DEFAULT, 1400)

  async def test_force_on_sends_sfr_and_sfp(self):
    await self.air_liha.zaapmotion.force_on()

    # Should send SFR to all 8 tips, then SFP1 to all 8 tips
    sfr_calls = [c for c in self.mock_send.call_args_list if "SFR133120" in str(c)]
    sfp_calls = [c for c in self.mock_send.call_args_list if "SFP1" in str(c)]
    self.assertEqual(len(sfr_calls), 8)
    self.assertEqual(len(sfp_calls), 8)

  async def test_force_off_sends_sfr_and_sdp(self):
    await self.air_liha.zaapmotion.force_off()

    sfr_calls = [c for c in self.mock_send.call_args_list if "SFR3752" in str(c)]
    sdp_calls = [c for c in self.mock_send.call_args_list if "SDP1400" in str(c)]
    self.assertEqual(len(sfr_calls), 8)
    self.assertEqual(len(sdp_calls), 8)


class ZaapMotionConfigTests(AirLiHaTestBase):
  """Test ZaapMotion boot exit and motor configuration."""

  def test_config_sequence_length(self):
    """Verify all 33 config commands are defined."""
    self.assertEqual(len(ZaapMotion.CONFIG_COMMANDS), 33)

  def test_config_starts_with_cfe(self):
    self.assertEqual(ZaapMotion.CONFIG_COMMANDS[0], "CFE 255,500")

  def test_config_ends_with_wrp(self):
    self.assertEqual(ZaapMotion.CONFIG_COMMANDS[-1], "WRP")

  async def test_configure_skips_when_rcs_ok(self):
    """If RCS returns OK, skip motor config (already configured)."""
    await self.air_liha.zaapmotion.configure()

    # RCS returned OK for all tips, so no config commands should be sent
    config_calls = [
      c
      for c in self.mock_send.call_args_list
      if any(cfg_cmd in str(c) for cfg_cmd in ["CFE", "CMTBLDC", "WRP"])
    ]
    self.assertEqual(len(config_calls), 0)

  async def test_safety_module_sends_spn_sps3(self):
    await self.air_liha.zaapmotion.enable_safety_module()

    self.mock_send.assert_any_call("O1", command="SPN")
    self.mock_send.assert_any_call("O1", command="SPS3")


class AirLiHaSetupTests(AirLiHaTestBase):
  """`AirLiHa.setup` runs ZaapMotion config, safety module and SDO before
  PIA, then PIX: the controllers reject axis init while in the bootloader.
  """

  async def test_configures_zaapmotion_before_pia_then_sends_pix(self):
    connected = await self.air_liha.setup()

    self.assertTrue(connected)
    calls = self.mock_send.call_args_list
    sdo_call = call(EVOBackend.LIHA, command="T23SDO11,1")
    pia_call = call(EVOBackend.LIHA, command="PIA")
    pix_call = call(module=EVOBackend.LIHA, command="PIX")
    self.assertIn(sdo_call, calls)
    self.assertIn(pia_call, calls)
    self.assertIn(pix_call, calls)
    self.mock_send.assert_any_call("O1", command="SPN")
    self.mock_send.assert_any_call("O1", command="SPS3")

    # ZaapMotion setup (SDO) before PIA before PIX, matching hardware
    # sequencing: the controllers reject axis init while still booting.
    self.assertLess(calls.index(sdo_call), calls.index(pia_call))
    self.assertLess(calls.index(pia_call), calls.index(pix_call))

  async def test_tolerates_sdo_failure(self):
    base = self.mock_send.side_effect

    async def send_cmd(module, command, params=None, **kwargs):
      if command.startswith("T23SDO"):
        raise TecanError("already in app mode", module, 1)
      return await base(module, command, params, **kwargs)

    self.mock_send.side_effect = send_cmd
    await self.air_liha.setup()  # must not raise

  async def test_not_present_returns_false_without_anything_else(self):
    async def send_cmd(module, command, params=None, **kwargs):
      if command == "REE":
        raise TecanError("not present", module, 5)
      return {"data": []}

    self.mock_send.side_effect = send_cmd
    connected = await self.air_liha.setup()

    self.assertFalse(connected)
    self.assertEqual([c.kwargs.get("command") for c in self.mock_send.call_args_list], ["REE"])

  async def test_initialized_liha_skips_zaapmotion_homing_and_plungers(self):
    base = self.mock_send.side_effect

    async def send_cmd(module, command, params=None, **kwargs):
      if command == "REE":
        return {"data": ["@@@@@@@@@@@"]}
      return await base(module, command, params, **kwargs)

    self.mock_send.side_effect = send_cmd
    self.assertTrue(await self.air_liha.setup())
    self.assertEqual([c.kwargs.get("command") for c in self.mock_send.call_args_list], ["REE"])

  async def test_full_bring_up_primes_the_plungers_after_homing(self):
    await self.air_liha.setup()
    sent = [str(c.kwargs.get("command")) for c in self.mock_send.call_args_list]
    self.assertLess(sent.index("PIX"), sent.index("PID"))


class PositionInitializationXTests(AirLiHaTestBase):
  """`position_initialization_x` sends PIX and nothing else."""

  async def test_sends_only_pix(self):
    await self.air_liha.position_initialization_x()

    self.mock_send.assert_any_call(module=EVOBackend.LIHA, command="PIX")
    zaap_calls = [c for c in self.mock_send.call_args_list if "T2" in str(c)]
    self.assertEqual(len(zaap_calls), 0)


class PickUpTipsAirTests(AirLiHaTestBase):
  """Test Air LiHa tip pickup uses correct conversion factors."""

  async def test_tip_pickup_uses_air_speed_factor(self):
    op = Pickup(
      resource=self.tip_rack.get_item("A1"),
      offset=Coordinate.zero(),
      tip=self.tip_rack.get_tip("A1"),
    )
    await self.air_liha.pick_up_tips([op], use_channels=[0])

    # Check that SEP used Air LiHa speed factor (70 * 213 = 14910)
    sep_calls = [
      c
      for c in self.mock_send.call_args_list
      if c
      == call(module="C5", command="SEP", params=[14910, None, None, None, None, None, None, None])
    ]
    self.assertEqual(len(sep_calls), 1)

    # Check that PPR used Air LiHa steps/uL (10 * 106.4 = 1064)
    ppr_calls = [
      c
      for c in self.mock_send.call_args_list
      if c
      == call(module="C5", command="PPR", params=[1064, None, None, None, None, None, None, None])
    ]
    self.assertEqual(len(ppr_calls), 1)


class InheritanceTests(AirLiHaTestBase):
  """`AirLiHa` is an `EVOArm` but not a `LiHa`: `LiHa` is the syringe driver,
  not a contract shared by both."""

  def test_is_an_evo_arm(self):
    self.assertTrue(issubclass(AirLiHa, EVOArm))

  def test_not_a_liha_subclass(self):
    self.assertFalse(issubclass(AirLiHa, LiHa))

  async def test_inherits_report_x_param_from_evo_arm(self):
    await self.air_liha.report_x_param(5)
    self.mock_send.assert_any_call(module="C5", command="RPX", params=[5])

  async def test_position_valve_logical_is_own_implementation(self):
    await self.air_liha.position_valve_logical([0] * 8)
    self.mock_send.assert_any_call(module="C5", command="PVL", params=[0] * 8)


class ZPositionTests(AirLiHaTestBase):
  """Resource z heights are Tecan's: measured downwards (`z_max` is the
  deepest point) for a reference tip. `_liha_positions` turns them into
  firmware z, which counts up from the worktable, adding the carrier height
  and the offset of whatever is on the channel: the mounted DiTi for
  aspirate/dispense, the bare cone when picking tips up or setting them back.
  """

  def _ops(self, cls):
    return [
      cls(resource=ts, offset=Coordinate.zero(), tip=ts.make_tip()) for ts in self.tip_rack["A1:H1"]
    ]

  def _rack_z(self, key: str) -> int:
    """Firmware z of a tip rack height for the bare cone."""
    lib = {"start": self.tip_rack.z_start, "max": self.tip_rack.z_max}[key]
    carrier_z = self.tip_rack.get_location_wrt(self.deck).z
    return int(self.evo._z_range - lib + carrier_z * 10 + AirLiHa.CONE_Z_OFFSET)

  def _sent(self, command: str):
    return [c for c in self.mock_send.call_args_list if c.kwargs.get("command") == command]

  def test_resource_z_heights_are_measured_downwards(self):
    self.assertGreater(self.tip_rack.z_max, self.tip_rack.z_start)
    self.assertGreater(self.plate.z_max, self.plate.z_start)

  def test_cone_offset_is_reference_tip_minus_fitting_depth(self):
    # A DiTi's offset is its length - 63.5 mm; 11.0 mm of the DiTi sits on the cone.
    self.assertEqual(AirLiHa.CONE_Z_OFFSET, -round((63.5 - 11.0) * 10))

  async def test_pick_up_tips_descends_to_z_start_for_the_bare_cone(self):
    await self.air_liha.pick_up_tips(self._ops(Pickup), list(range(8)))

    maz = self._sent("MAZ")
    self.assertEqual(len(maz), 1)
    self.assertEqual(maz[0].kwargs["params"], [self._rack_z("start")] * 8)

  async def test_pick_up_tips_does_not_use_the_tip_offset(self):
    """No tip is mounted during pickup, so the DiTi's own offset must not move the cone."""
    ops = self._ops(Pickup)
    _, _, with_tip_offset = self.evo._liha_positions(ops, list(range(8)))
    await self.air_liha.pick_up_tips(ops, list(range(8)))

    sent_z = self._sent("MAZ")[0].kwargs["params"][0]
    tip_offset = int(ops[0].tip.get_size_z() * 10)
    z_with_tip = with_tip_offset["start"][0]
    assert z_with_tip is not None
    self.assertEqual(sent_z, z_with_tip - tip_offset + AirLiHa.CONE_Z_OFFSET)

  async def test_agt_searches_from_z_start_down_to_z_max(self):
    self.tip_rack.z_max = self.tip_rack.z_start + 100
    await self.air_liha.pick_up_tips(self._ops(Pickup), list(range(8)))

    agt = self._sent("AGT")
    self.assertEqual(len(agt), 1)
    _, z_start, z_search, _ = agt[0].kwargs["params"]
    self.assertEqual(z_start, self._rack_z("start"))
    self.assertEqual(z_search, self._rack_z("start") - self._rack_z("max"))
    self.assertEqual(z_search, int(self.tip_rack.z_max - self.tip_rack.z_start))

  async def test_agt_search_stops_at_the_bottom_of_z_travel(self):
    self.tip_rack.z_max = self.tip_rack.z_start + 5000
    await self.air_liha.pick_up_tips(self._ops(Pickup), list(range(8)))

    _, z_start, z_search, _ = self._sent("AGT")[0].kwargs["params"]
    self.assertEqual(z_search, z_start)

  async def test_drop_tips_returns_the_cone_to_z_start(self):
    await self.air_liha.drop_tips(self._ops(Drop), list(range(8)))

    maz = self._sent("MAZ")
    self.assertEqual(len(maz), 1)
    self.assertEqual(maz[0].kwargs["params"], [self._rack_z("start")] * 8)

  async def test_aspirate_and_dispense_use_the_mounted_tip_offset(self):
    wells = self.plate["A1:H1"]
    tip = self.tip_rack.get_item("A1").make_tip()
    carrier_z = self.plate.get_location_wrt(self.deck).z
    tip_offset = int(tip.get_size_z() * 10)

    def expected(lib_z: float) -> int:
      return int(self.evo._z_range - lib_z + carrier_z * 10 + tip_offset)

    asp = [
      SingleChannelAspiration(
        resource=w,
        offset=Coordinate.zero(),
        tip=tip,
        volume=20,
        flow_rate=None,
        liquid_height=None,
        blow_out_air_volume=None,
        mix=None,
      )
      for w in wells
    ]
    await self.air_liha.aspirate(asp, list(range(8)))
    self.assertEqual(self._sent("STL")[0].kwargs["params"], [expected(self.plate.z_start)] * 8)
    self.assertEqual(self._sent("SML")[0].kwargs["params"], [expected(self.plate.z_max)] * 8)

    self.mock_send.reset_mock()
    disp = [
      SingleChannelDispense(
        resource=w,
        offset=Coordinate.zero(),
        tip=tip,
        volume=20,
        flow_rate=None,
        liquid_height=None,
        blow_out_air_volume=None,
        mix=None,
      )
      for w in wells
    ]
    await self.air_liha.dispense(disp, list(range(8)))
    paa = self._sent("PAA")[0].kwargs["params"]
    self.assertEqual(paa[3:], [expected(self.plate.z_dispense)] * 8)


class LiHaOffsetDirectionTests(AirLiHaTestBase):
  """An op offset moves the channel the same way on the deck as it would move the resource."""

  def test_y_offset_towards_the_back_lowers_firmware_y(self):
    spot = self.tip_rack.get_item("A1")
    tip = spot.make_tip()
    _, (y_plain, *_), _ = self.evo._liha_positions(
      [Pickup(resource=spot, offset=Coordinate.zero(), tip=tip)], [0]
    )
    _, (y_back, *_), _ = self.evo._liha_positions(
      [Pickup(resource=spot, offset=Coordinate(0, 10, 0), tip=tip)], [0]
    )
    assert y_plain is not None and y_back is not None
    self.assertEqual(y_back, y_plain - 100)

  def test_x_offset_to_the_right_raises_firmware_x(self):
    spot = self.tip_rack.get_item("A1")
    tip = spot.make_tip()
    (x_plain, *_), _, _ = self.evo._liha_positions(
      [Pickup(resource=spot, offset=Coordinate.zero(), tip=tip)], [0]
    )
    (x_right, *_), _, _ = self.evo._liha_positions(
      [Pickup(resource=spot, offset=Coordinate(10, 0, 0), tip=tip)], [0]
    )
    assert x_plain is not None and x_right is not None
    self.assertEqual(x_right, x_plain + 100)


class DropTipsInTrashTests(AirLiHaTestBase):
  """Tips dropped on a trash are ejected with ADT over it, at travel height, not set into a rack."""

  def setUp(self):
    super().setUp()
    self.trash = Trash_Container(name="trash")
    self.deck.assign_child_resource(self.trash, rails=40)
    # _pos_cache is shared by all EVOArm instances, including other tests'.
    EVOArm._pos_cache.clear()
    self.mock_send.reset_mock()

  def _drop_ops(self) -> List[Drop]:
    offsets = compute_channel_offsets(self.trash, num_channels=8, spread="tight")
    return [
      Drop(resource=self.trash, offset=o, tip=ts.make_tip())
      for o, ts in zip(offsets, self.tip_rack["A1:H1"])
    ]

  def _commands(self) -> List[str]:
    return [str(c.kwargs.get("command")) for c in self.mock_send.call_args_list]

  async def test_moves_over_the_trash_at_travel_height(self):
    await self.air_liha.drop_tips(self._drop_ops(), list(range(8)))

    paa = [c for c in self.mock_send.call_args_list if c.kwargs.get("command") == "PAA"]
    self.assertEqual(len(paa), 1)
    x, y, ys, *z = paa[0].kwargs["params"]
    center = self.trash.get_location_wrt(self.deck) + self.trash.center()
    self.assertEqual(x, int((center.x - 100) * 10))
    self.assertEqual(ys, 90)
    self.assertEqual(y + 3.5 * ys, (346.5 - center.y) * 10)
    self.assertEqual(z, [self.evo._z_range] * 8)

  async def test_empties_plungers_then_ejects_with_adt(self):
    await self.air_liha.drop_tips(self._drop_ops(), list(range(8)))

    commands = self._commands()
    self.assertIn("ADT", commands)
    self.assertLess(commands.index("PPA"), commands.index("ADT"))
    self.mock_send.assert_any_call(module="C5", command="ADT", params=[255])
    for rack_only in ("AST", "SDT", "MAZ"):
      self.assertNotIn(rack_only, commands)

  async def test_rejects_a_mix_of_trash_and_rack(self):
    ops = self._drop_ops()
    ops[1] = Drop(resource=self.tip_rack.get_item("B1"), offset=Coordinate.zero(), tip=ops[1].tip)
    with self.assertRaises(AssertionError):
      await self.air_liha.drop_tips(ops, list(range(8)))
