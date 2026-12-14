import unittest
import unittest.mock
from typing import Dict
from unittest.mock import call

from pylabrobot.legacy.liquid_handling.backends.tecan.EVO_backend import (
  EVOArm,
  EVOBackend,
  LiHa,
  Mca,
  RoMa,
)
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


class ParkPositionGeneralizationTests(unittest.IsolatedAsyncioTestCase):
  """`_park_roma`/`_park_mca` order the arms by their firmware-reported X range, park the
  rightmost short of its range and each arm to its left next to its right neighbour."""

  def setUp(self) -> None:
    super().setUp()
    self.evo = EVOBackend(diti_count=8)
    self.mock_send = unittest.mock.AsyncMock()
    self.evo.send_command = self.mock_send  # type: ignore[method-assign]
    self.evo._num_channels = 8
    self.evo.liha = LiHa(self.evo, EVOBackend.LIHA)
    self.evo.roma = RoMa(self.evo, EVOBackend.ROMA)
    self.evo.mca = Mca(self.evo, EVOBackend.MCA)
    # _pos_cache is shared by all EVOArm instances, including other tests'.
    EVOArm._pos_cache.clear()

  def _mock_ranges(self, ranges: Dict[str, int]) -> None:
    """Connect the arms in `ranges`; RPX5 reports each arm's X range."""
    self.evo._liha_connected = EVOBackend.LIHA in ranges
    self.evo._mca_connected = EVOBackend.MCA in ranges
    self.evo._roma_connected = EVOBackend.ROMA in ranges

    async def send_command(module, command, params=None):
      if command == "RPX":
        return {"data": [ranges[module]]}
      return {"data": None}

    self.mock_send.side_effect = send_command

  async def _roma_park_x(self) -> int:
    self.mock_send.reset_mock()
    await self.evo._park_roma()
    saa = [c for c in self.mock_send.call_args_list if c.kwargs.get("command") == "SAA"]
    return int(saa[0].kwargs["params"][1])

  async def _mca_park_x(self) -> int:
    self.mock_send.reset_mock()
    await self.evo._park_mca()
    paa = [
      c
      for c in self.mock_send.call_args_list
      if c.args == (EVOBackend.MCA,) and c.kwargs.get("command") == "PAA"
    ]
    return int(paa[1].kwargs["params"][0])  # the first PAA raises the Z-axis

  async def test_rightmost_arm_parks_short_of_its_range(self):
    for x_range in (4000, 9866, 19000):
      with self.subTest(x_range=x_range):
        self._mock_ranges({EVOBackend.LIHA: 1000, EVOBackend.ROMA: x_range})
        self.assertEqual(await self._roma_park_x(), x_range - 1500)
        self._mock_ranges({EVOBackend.LIHA: 1000, EVOBackend.MCA: x_range})
        self.assertEqual(await self._mca_park_x(), x_range - 1500)

  async def test_mca_parks_next_to_roma_on_its_right(self):
    # Freedom EVO 200 with LiHa, MCA96 and RoMa: RoMa range 17288, MCA range 15371.
    self._mock_ranges({EVOBackend.LIHA: 13000, EVOBackend.MCA: 15371, EVOBackend.ROMA: 17288})
    self.assertEqual(await self._roma_park_x(), 17288 - 1500)
    self.assertEqual(await self._mca_park_x(), 17288 - 1500 - 2300 - 150)

  async def test_roma_parks_next_to_mca_on_its_right(self):
    self._mock_ranges({EVOBackend.LIHA: 13000, EVOBackend.ROMA: 16500, EVOBackend.MCA: 17000})
    self.assertEqual(await self._mca_park_x(), 17000 - 1500)
    self.assertEqual(await self._roma_park_x(), 17000 - 1500 - 1300 - 150)

  async def test_refuses_when_liha_is_not_leftmost(self):
    self._mock_ranges({EVOBackend.ROMA: 5000, EVOBackend.LIHA: 7000})
    with self.assertRaises(NotImplementedError):
      await self.evo._park_roma()

  async def test_refuses_without_room_and_does_not_move(self):
    self._mock_ranges({EVOBackend.LIHA: 1000, EVOBackend.MCA: 3000, EVOBackend.ROMA: 3000})
    with self.assertRaises(RuntimeError):
      await self.evo._park_mca()
    commands = [c.kwargs.get("command") for c in self.mock_send.call_args_list]
    self.assertEqual(set(commands), {"RPX"})

  async def test_roma_park_x_margin_is_configurable(self):
    self.evo._roma_park_x_margin = 500
    self._mock_ranges({EVOBackend.LIHA: 6106, EVOBackend.ROMA: 9866})
    self.assertEqual(await self._roma_park_x(), 9866 - 500)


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
