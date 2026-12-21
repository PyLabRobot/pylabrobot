import unittest
import unittest.mock
from unittest.mock import call

from pylabrobot.legacy.liquid_handling.backends.tecan.errors import TecanError
from pylabrobot.legacy.liquid_handling.backends.tecan.EVO_backend import (
  EVOBackend,
  LiHa,
  RoMa,
)
from pylabrobot.legacy.liquid_handling.liquid_handler import LiquidHandler
from pylabrobot.legacy.liquid_handling.standard import (
  GripDirection,
  Pickup,
  ResourceDrop,
  ResourcePickup,
  SingleChannelAspiration,
  SingleChannelDispense,
)
from pylabrobot.resources import (
  Coordinate,
  DeepWell_96_Well,
  DiTi_100ul_Te_MO,
  DiTi_SBS_3_Pos_MCA96,
  EVO150Deck,
  MP_3Pos_PCR,
)
from pylabrobot.resources.rotation import Rotation
from pylabrobot.resources.tecan.tip_creators import TecanTip, TipType


class EVOTests(unittest.IsolatedAsyncioTestCase):
  """Test that the EVO backend is calling `send_command` correctly."""

  def setUp(self) -> None:
    super().setUp()

    # mock the EVO
    self.evo = EVOBackend(diti_count=8)
    self.evo.send_command = unittest.mock.AsyncMock()  # type: ignore[method-assign]

    async def send_command(module, command, params=None):
      if command == "RPX":  # report_x_param
        return {"data": [9000]}  # park position roma
      if command == "RPY":  # report_y_param
        return {"data": [90]}  # park position roma
      if command == "RPZ":  # report_z_param
        return {"data": [2000]}  # dummy value
      return {"data": None}

    self.evo.send_command.side_effect = send_command  # type: ignore[method-assign]

    self.deck = EVO150Deck()
    self.evo.set_deck(self.deck)

    # setup
    self.evo.setup = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    self.evo._num_channels = 8
    self.evo._x_range = 2000  # TODO: override report_x_param
    self.evo._y_range = 2000
    self.evo._z_range = 2000
    self.evo._roma_connected = True
    self.evo._liha_connected = True
    self.evo.liha = LiHa(self.evo, EVOBackend.LIHA)
    self.evo.roma = RoMa(self.evo, EVOBackend.ROMA)

    # deck setup
    self.tr_carrier = DiTi_SBS_3_Pos_MCA96(name="tip_rack_carrier")
    try:
      self.tr_carrier[0] = self.tr = DiTi_100ul_Te_MO(name="tip_rack")
    except NotImplementedError as exc:
      self.skipTest(str(exc))
    self.deck.assign_child_resource(self.tr_carrier, rails=10)

    self.plate_carrier = MP_3Pos_PCR(name="plate_carrier")
    self.plate_carrier[0] = self.plate = DeepWell_96_Well(name="plate")
    self.deck.assign_child_resource(self.plate_carrier, rails=16)

    self.evo.send_command.reset_mock()

  async def test_pick_up_tip(self):
    op = Pickup(
      resource=self.tr.get_item("A1"),
      offset=Coordinate.zero(),
      tip=self.tr.get_tip("A1"),
    )
    await self.evo.pick_up_tips([op], use_channels=[0])

    self.evo.send_command.assert_has_calls(  # type: ignore[attr-defined]
      [
        call(
          module="C5",
          command="SHZ",
          params=[2000, 2000, 2000, 2000, 2000, 2000, 2000, 2000],
        ),
        call(module="C5", command="RPX", params=[0]),
        call(
          module="C5",
          command="PAA",
          params=[
            2380,
            1991,
            90,
            2000,
            2000,
            2000,
            2000,
            2000,
            2000,
            2000,
            2000,
          ],
        ),
        call(
          module="C5",
          command="PVL",
          params=[0, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SEP",
          params=[420, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="PPR",
          params=[30, None, None, None, None, None, None, None],
        ),
        call(module="C5", command="AGT", params=[1, 1023, 210, 0]),
      ]
    )

  # TODO: add Trash to Tecan deck or allow dropping tips in a non-Trash area
  # async def test_drop_tip(self):
  #   op = Drop(
  #     resource=self.deck.get_trash_area(),
  #     offset=None,
  #     tip=self.tr.get_tip("A1")
  #   )
  #   await self.evo.drop_tips([op], use_channels=[0])
  #   self.evo.send_command.assert_has_calls([])

  async def test_aspirate(self):
    op = SingleChannelAspiration(
      resource=self.plate.get_item("A1"),
      offset=Coordinate.zero(),
      tip=self.tr.get_tip("A1"),
      volume=100,
      flow_rate=100,
      liquid_height=10,
      blow_out_air_volume=0,
      mix=None,
    )
    await self.evo.aspirate([op], use_channels=[0])
    self.evo.send_command.assert_has_calls(  # type: ignore[attr-defined]
      [
        call(
          module="C5",
          command="SHZ",
          params=[2000, 2000, 2000, 2000, 2000, 2000, 2000, 2000],
        ),
        call(module="C5", command="RPX", params=[0]),
        call(
          module="C5",
          command="PAA",
          params=[
            3829,
            2051,
            90,
            2100,
            2000,
            2000,
            2000,
            2000,
            2000,
            2000,
            2000,
          ],
        ),
        call(
          module="C5",
          command="PVL",
          params=[0, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SEP",
          params=[420, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="PPR",
          params=[15, None, None, None, None, None, None, None],
        ),
        call(module="C5", command="SDM", params=[7, 1]),
        call(
          module="C5",
          command="SSL",
          params=[600, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SDL",
          params=[40, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="STL",
          params=[1375, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SML",
          params=[985, 2000, 2000, 2000, 2000, 2000, 2000, 2000],
        ),
        call(
          module="C5",
          command="SBL",
          params=[20, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SHZ",
          params=[2100, 2100, 2100, 2100, 2100, 2100, 2100, 2100],
        ),
        call(
          module="C5",
          command="MDT",
          params=[1, None, None, None, 30, 0, 0, 0, 0, 0, 0, 0],
        ),
        call(
          module="C5",
          command="SHZ",
          params=[2000, 2000, 2000, 2000, 2000, 2000, 2000, 2000],
        ),
        call(
          module="C5",
          command="SSZ",
          params=[30, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SEP",
          params=[600, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="STZ",
          params=[-30, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="MTR",
          params=[313, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SSZ",
          params=[200, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="MAZ",
          params=[1375, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="PVL",
          params=[0, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SEP",
          params=[420, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="PPR",
          params=[30, None, None, None, None, None, None, None],
        ),
      ]
    )

  async def test_dispense(self):
    op = SingleChannelDispense(
      resource=self.plate.get_item("A1"),
      offset=Coordinate.zero(),
      tip=self.tr.get_tip("A1"),
      volume=100,
      flow_rate=100,
      liquid_height=10,
      blow_out_air_volume=0,
      mix=None,
    )
    await self.evo.dispense([op], use_channels=[0])
    self.evo.send_command.assert_has_calls(  # type: ignore[attr-defined]
      [
        call(module="C5", command="RPX", params=[0]),
        call(
          module="C5",
          command="PAA",
          params=[
            3829,
            2051,
            90,
            1355,
            2000,
            2000,
            2000,
            2000,
            2000,
            2000,
            2000,
          ],
        ),
        call(
          module="C5",
          command="SEP",
          params=[600, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="SPP",
          params=[2400, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="STZ",
          params=[0, None, None, None, None, None, None, None],
        ),
        call(
          module="C5",
          command="MTR",
          params=[-358, None, None, None, None, None, None, None],
        ),
      ]
    )

  # async def test_aspirate_custom_flow_rate(self):
  #   op = SingleChannelAspiration(
  #     resource=self.plate.get_item("A1"),
  #     offset=Coordinate.zero(),
  #     tip=self.tr.get_tip("A1"),
  #     volume=100,
  #     flow_rate=200,
  #     liquid_height=10,
  #     blow_out_air_volume=0,
  #     liquids=[(None, 100)],
  #   )
  #   await self.evo.aspirate([op], use_channels=[0])
  #   self.evo.send_command.assert_any_call(  # type: ignore[attr-defined]
  #     module="C5",
  #     command="SSZ",
  #     params=[60, None, None, None, None, None, None, None],
  #   )
  #   self.evo.send_command.assert_any_call(  # type: ignore[attr-defined]
  #     module="C5",
  #     command="SEP",
  #     params=[2400, None, None, None, None, None, None, None],
  #   )

  # async def test_dispense_custom_flow_rate(self):
  #   op = SingleChannelDispense(
  #     resource=self.plate.get_item("A1"),
  #     offset=Coordinate.zero(),
  #     tip=self.tr.get_tip("A1"),
  #     volume=100,
  #     flow_rate=200,
  #     liquid_height=10,
  #     blow_out_air_volume=0,
  #     liquids=[(None, 100)],
  #   )
  #   await self.evo.dispense([op], use_channels=[0])
  #   self.evo.send_command.assert_any_call(  # type: ignore[attr-defined]
  #     module="C5",
  #     command="SEP",
  #     params=[2400, None, None, None, None, None, None, None],
  #   )

  async def test_move_resource(self):
    pickup = ResourcePickup(
      resource=self.plate,
      offset=Coordinate.zero(),
      pickup_distance_from_top=13.2,
      direction=GripDirection.FRONT,
    )
    drop = ResourceDrop(
      resource=self.plate,
      destination=self.plate_carrier[0].get_location_wrt(self.deck),
      destination_absolute_rotation=Rotation(0, 0, 0),
      offset=Coordinate.zero(),
      pickup_distance_from_top=13.2,
      pickup_direction=GripDirection.FRONT,
      direction=GripDirection.FRONT,
      rotation=0,
    )

    await self.evo.pick_up_resource(pickup)
    await self.evo.drop_resource(drop)

    self.evo.send_command.assert_has_calls(  # type: ignore[attr-defined]
      [
        call(module="C1", command="RPZ", params=[5]),
        call(module="C1", command="SSM", params=[1]),
        call(module="C1", command="SFX", params=[10000, None]),
        call(module="C1", command="SFY", params=[5000, 1500]),
        call(module="C1", command="SFZ", params=[1300, None]),
        call(module="C1", command="SFR", params=[5000, 1500]),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[1, 5561, 2368, 1054, 900, None, 1, 0, 0],
        ),
        call(module="C1", command="AAC"),
        call(module="C1", command="RPX", params=[0]),
        call(module="C1", command="SSM", params=[0]),
        call(module="C1", command="PAG", params=[900]),
        call(module="C1", command="STW", params=[1, 0, 0, 0, 135, 0]),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[1, 5561, 2368, 687, 900, None, 1, 0, 1],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[1, 5561, 2368, 59, 900, None, 1, 0, 0],
        ),
        call(module="C1", command="AAC"),
        call(module="C1", command="RPX", params=[0]),
        call(module="C1", command="SFY", params=[3500, 1000]),
        call(module="C1", command="SFR", params=[2000, 600]),
        call(module="C1", command="SGG", params=[100, 75, None]),
        call(module="C1", command="AGR", params=[754]),
        call(module="C1", command="RPZ", params=[5]),
        call(module="C1", command="STW", params=[1, 0, 0, 0, 135, 0]),
        call(module="C1", command="STW", params=[2, 0, 0, 0, 53, 0]),
        call(module="C1", command="STW", params=[3, 0, 0, 0, 55, 0]),
        call(module="C1", command="STW", params=[4, 45, 0, 0, 0, 0]),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[1, 5561, 2368, 59, 900, None, 1, 0, 1],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[2, 5561, 2368, 687, 900, None, 1, 0, 2],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[3, 5561, 2368, 1054, 900, None, 1, 0, 3],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[4, 5561, 2368, 1054, 900, None, 1, 0, 4],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[5, 5561, 2368, 687, 900, None, 1, 0, 3],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[6, 5561, 2368, 59, 900, None, 1, 0, 0],
        ),
        call(module="C1", command="AAC"),
        call(module="C1", command="RPX", params=[0]),
        call(module="C1", command="PAG", params=[900]),
        call(module="C1", command="SFY", params=[5000, 1500]),
        call(module="C1", command="SFR", params=[5000, 1500]),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[1, 5561, 2368, 59, 900, None, 1, 0, 1],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[2, 5561, 2368, 687, 900, None, 1, 0, 2],
        ),
        call(module="C1", command="RPX", params=[0]),
        call(
          module="C1",
          command="SAA",
          params=[3, 5561, 2368, 1054, 900, None, 1, 0, 0],
        ),
        call(module="C1", command="AAC"),
        call(module="C1", command="RPX", params=[0]),
        call(module="C1", command="SFY", params=[3500, 1000]),
        call(module="C1", command="SFR", params=[2000, 600]),
      ]
    )


class RoMaAsArmTests(unittest.IsolatedAsyncioTestCase):
  """A connected RoMa is the robotic arm `LiquidHandler` moves resources with."""

  def _evo(self, roma_present: bool) -> EVOBackend:
    evo = EVOBackend(diti_count=8)
    absent = {EVOBackend.MCA} | (set() if roma_present else {EVOBackend.ROMA})

    async def send_command(module, command, params=None):
      if module in absent and command in ("PIA", "PIB"):
        raise TecanError("Device not implemented", module, 5)
      return {"data": [8] if command == "RNT" else [2100]}

    evo.send_command = send_command  # type: ignore[method-assign,assignment]
    evo.io.setup = unittest.mock.AsyncMock()  # type: ignore[method-assign]
    return evo

  async def test_connected_roma_is_one_arm(self):
    lh = LiquidHandler(backend=self._evo(roma_present=True), deck=EVO150Deck())
    await lh.setup()
    self.assertEqual(lh.backend.num_arms, 1)

  async def test_without_roma_there_is_no_arm(self):
    lh = LiquidHandler(backend=self._evo(roma_present=False), deck=EVO150Deck())
    await lh.setup()
    self.assertEqual(lh.backend.num_arms, 0)
    with self.assertRaisesRegex(RuntimeError, "No robotic arm"):
      await lh.pick_up_resource(lh.deck.get_resource("wash_station"))


class LiHaOffsetDirectionTests(unittest.TestCase):
  """An op offset moves the channel the same way on the deck as it would move the resource."""

  def setUp(self) -> None:
    self.evo = EVOBackend(diti_count=8)
    self.evo._num_channels = 8
    self.evo._z_range = 2000
    deck = EVO150Deck()
    self.evo.set_deck(deck)
    carrier = MP_3Pos_PCR(name="plate_carrier")
    deck.assign_child_resource(carrier, rails=16)
    carrier[0] = self.plate = DeepWell_96_Well(name="plate")
    self.tip = TecanTip(
      name="tip",
      diameter=7.9,
      has_filter=False,
      size_z=-5.0,
      maximal_volume=210.0,
      tip_type=TipType.DITI,
    )

  def _position(self, offset: Coordinate):
    op = SingleChannelAspiration(
      resource=self.plate.get_item("A1"),
      offset=offset,
      tip=self.tip,
      volume=10,
      flow_rate=None,
      liquid_height=None,
      blow_out_air_volume=None,
      mix=None,
    )
    xs, ys, _ = self.evo._liha_positions([op], [0])
    return xs[0], ys[0]

  def test_y_offset_towards_the_back_lowers_firmware_y(self):
    _, y_plain = self._position(Coordinate.zero())
    _, y_back = self._position(Coordinate(0, 10, 0))
    assert y_plain is not None and y_back is not None
    self.assertEqual(y_back, y_plain - 100)

  def test_x_offset_to_the_right_raises_firmware_x(self):
    x_plain, _ = self._position(Coordinate.zero())
    x_right, _ = self._position(Coordinate(10, 0, 0))
    assert x_plain is not None and x_right is not None
    self.assertEqual(x_right, x_plain + 100)
