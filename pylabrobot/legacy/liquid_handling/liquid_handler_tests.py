import asyncio
import itertools
import tempfile
import unittest
import unittest.mock
from typing import Any, List, Union, cast
from unittest.mock import PropertyMock

import pytest

from pylabrobot.events import EventBus, PLREvent, use_event_bus
from pylabrobot.legacy.liquid_handling.backends.backend import LiquidHandlerBackend
from pylabrobot.legacy.liquid_handling.backends.chatterbox import LiquidHandlerChatterboxBackend
from pylabrobot.legacy.liquid_handling.errors import ChannelizedError
from pylabrobot.legacy.liquid_handling.strictness import (
  Strictness,
  set_strictness,
)
from pylabrobot.lib.liquid_handling.channel_positioning import (
  get_tight_single_resource_liquid_op_offsets,
)
from pylabrobot.resources import (
  PLT_CAR_L5AC_A00,
  TIP_CAR_480_A00,
  Container,
  Coordinate,
  Deck,
  Lid,
  PetriDish,
  Plate,
  Resource,
  ResourceHolder,
  ResourceNotFoundError,
  ResourceStack,
  StandingTipRack,
  TipRack,
  TipSpot,
  cor_96_wellplate_360uL_Fb,
  hamilton_1_trough_200mL_Vb,
  nest_1_troughplate_195000uL_Vb,
  no_tip_tracking,
  set_tip_tracking,
)
from pylabrobot.resources.carrier import PlateHolder
from pylabrobot.resources.errors import (
  HasTipError,
  NoTipError,
  TooLittleLiquidError,
  TooLittleVolumeError,
)
from pylabrobot.resources.hamilton import (
  STARLetDeck,
  hamilton_96_tiprack_300uL_filter,
  hamilton_96_tiprack_1000uL_filter,
  hamilton_tip_50uL,
)
from pylabrobot.resources.revvity.plates import Revvity_384_wellplate_28ul_Ub
from pylabrobot.resources.utils import create_ordered_items_2d
from pylabrobot.resources.volume_tracker import (
  no_volume_tracking,
  set_volume_tracking,
)
from pylabrobot.resources.well import Well
from pylabrobot.serializer import serialize

from .liquid_handler import LiquidHandler
from .standard import (
  Drop,
  DropTipRack,
  GripDirection,
  MultiHeadAspirationPlate,
  MultiHeadDispensePlate,
  Pickup,
  ResourcePickup,
  SingleChannelAspiration,
  SingleChannelDispense,
)


def _create_mock_backend(num_channels: int = 8):
  """Create a mock LiquidHandlerBackend with the specified number of channels."""
  mock = unittest.mock.create_autospec(LiquidHandlerBackend, instance=True)
  type(mock).num_channels = PropertyMock(return_value=num_channels)
  type(mock).num_arms = PropertyMock(return_value=1)
  type(mock).head96_installed = PropertyMock(return_value=True)
  mock.can_pick_up_tip.return_value = True
  mock.get_channel_spacings.side_effect = lambda channels: [9.0] * len(channels)
  return mock


def _make_asp(
  r: Container,
  vol: float,
  tip: Any,
  offset: Coordinate = Coordinate.zero(),
) -> SingleChannelAspiration:
  return SingleChannelAspiration(
    resource=r,
    volume=vol,
    tip=tip,
    offset=offset,
    flow_rate=None,
    liquid_height=None,
    blow_out_air_volume=None,
    mix=None,
  )


def _make_disp(
  r: Container,
  vol: float,
  tip: Any,
  offset: Coordinate = Coordinate.zero(),
) -> SingleChannelDispense:
  return SingleChannelDispense(
    resource=r,
    volume=vol,
    tip=tip,
    offset=offset,
    flow_rate=None,
    liquid_height=None,
    blow_out_air_volume=None,
    mix=None,
  )


class TestLiquidHandlerLayout(unittest.IsolatedAsyncioTestCase):
  def setUp(self):
    self.backend = _create_mock_backend(num_channels=8)
    self.deck = STARLetDeck()
    self.lh = LiquidHandler(self.backend, deck=self.deck)

  def test_resource_assignment(self):
    tip_car = TIP_CAR_480_A00(name="tip_carrier")
    tip_car[0] = hamilton_96_tiprack_300uL_filter(name="tip_rack_01")
    tip_car[1] = hamilton_96_tiprack_300uL_filter(name="tip_rack_02")
    tip_car[3] = hamilton_96_tiprack_1000uL_filter("tip_rack_04")

    plt_car = PLT_CAR_L5AC_A00(name="plate carrier")
    plt_car[0] = cor_96_wellplate_360uL_Fb(name="aspiration plate")
    plt_car[2] = cor_96_wellplate_360uL_Fb(name="dispense plate")

    self.deck.assign_child_resource(tip_car, track=1)
    self.deck.assign_child_resource(plt_car, track=21)

    # Test placing a carrier at a location where another carrier is located.
    with self.assertRaises(ValueError):
      dbl_plt_car_1 = PLT_CAR_L5AC_A00(name="double placed carrier 1")
      self.deck.assign_child_resource(dbl_plt_car_1, track=1)

    with self.assertRaises(ValueError):
      dbl_plt_car_2 = PLT_CAR_L5AC_A00(name="double placed carrier 2")
      self.deck.assign_child_resource(dbl_plt_car_2, track=2)

    with self.assertRaises(ValueError):
      dbl_plt_car_3 = PLT_CAR_L5AC_A00(name="double placed carrier 3")
      self.deck.assign_child_resource(dbl_plt_car_3, track=20)

    # Test invalid rails.
    with self.assertRaises(ValueError):
      self.deck.assign_child_resource(plt_car, track=-1)
    with self.assertRaises(ValueError):
      self.deck.assign_child_resource(plt_car, track=42)
    with self.assertRaises(ValueError):
      self.deck.assign_child_resource(plt_car, track=27)

  def test_get_resource(self):
    tip_car = TIP_CAR_480_A00(name="tip_carrier")
    tip_car[0] = hamilton_96_tiprack_300uL_filter(name="tip_rack_01")
    plt_car = PLT_CAR_L5AC_A00(name="plate carrier")
    plt_car[0] = cor_96_wellplate_360uL_Fb(name="aspiration plate")
    self.deck.assign_child_resource(tip_car, track=1)
    self.deck.assign_child_resource(plt_car, track=10)

    # Get resource.
    self.assertEqual(self.lh.deck.get_resource("tip_carrier").name, "tip_carrier")
    self.assertEqual(self.lh.deck.get_resource("plate carrier").name, "plate carrier")

    # Get subresource.
    self.assertEqual(self.lh.deck.get_resource("tip_rack_01").name, "tip_rack_01")
    self.assertEqual(
      self.lh.deck.get_resource("aspiration plate").name,
      "aspiration plate",
    )

    # Get unknown resource.
    with self.assertRaises(ResourceNotFoundError):
      self.lh.deck.get_resource("unknown resource")

  def test_name_parameter(self):
    # Default name is derived from deck name
    deck = STARLetDeck()
    lh = LiquidHandler(_create_mock_backend(), deck=deck)
    self.assertEqual(lh.name, f"lh_{deck.name}")

    # Custom name
    deck2 = STARLetDeck()
    lh2 = LiquidHandler(_create_mock_backend(), deck=deck2, name="my_liquid_handler")
    self.assertEqual(lh2.name, "my_liquid_handler")

  def test_subcoordinates(self):
    tip_car = TIP_CAR_480_A00(name="tip_carrier")
    tip_car[0] = hamilton_96_tiprack_300uL_filter(name="tip_rack_01")
    tip_car[3] = hamilton_96_tiprack_1000uL_filter(name="tip_rack_04")
    plt_car = PLT_CAR_L5AC_A00(name="plate carrier")
    plt_car[0] = cor_96_wellplate_360uL_Fb(name="aspiration plate")
    plt_car[2] = cor_96_wellplate_360uL_Fb(name="dispense plate")
    self.deck.assign_child_resource(tip_car, track=1)
    self.deck.assign_child_resource(plt_car, track=10)

    # Rails 10 should be left of rails 1.
    self.assertGreater(
      self.lh.deck.get_resource("plate carrier").get_absolute_location().x,
      self.lh.deck.get_resource("tip_carrier").get_absolute_location().x,
    )

    # Verified with Hamilton Method Editor.
    # Carriers.
    self.assertEqual(
      self.lh.deck.get_resource("tip_carrier").get_absolute_location(),
      Coordinate(100.0, 63.0, 100.0),
    )
    self.assertEqual(
      self.lh.deck.get_resource("plate carrier").get_absolute_location(),
      Coordinate(302.5, 63.0, 100.0),
    )

    # Tip spots are at the support height: 100 + 114.95 - 6 + 7.5 = 216.45 mm.
    self.assertEqual(
      cast(TipRack, self.lh.deck.get_resource("tip_rack_01")).get_item("A1").get_absolute_location()
      + cast(TipRack, self.lh.deck.get_resource("tip_rack_01")).get_item("A1").center(),
      Coordinate(117.900, 145.800, 216.450),
    )
    self.assertEqual(
      cast(TipRack, self.lh.deck.get_resource("tip_rack_04")).get_item("A1").get_absolute_location()
      + cast(TipRack, self.lh.deck.get_resource("tip_rack_04")).get_item("A1").center(),
      Coordinate(117.900, 433.800, 216.450),
    )

    self.assertEqual(
      cast(Plate, self.lh.deck.get_resource("aspiration plate"))
      .get_item("A1")
      .get_absolute_location()
      + cast(Plate, self.lh.deck.get_resource("aspiration plate")).get_item("A1").center(),
      Coordinate(x=320.8, y=145.7, z=186.15),
    )

  def test_illegal_subresource_assignment_before(self):
    # Test assigning subresource with the same name as another resource in another carrier. This
    # should raise an ValueError when the carrier is assigned to the liquid handler.
    tip_car = TIP_CAR_480_A00(name="tip_carrier")
    tip_car[0] = hamilton_96_tiprack_300uL_filter(name="sub")
    plt_car = PLT_CAR_L5AC_A00(name="plate carrier")
    plt_car[0] = cor_96_wellplate_360uL_Fb(name="sub")
    self.deck.assign_child_resource(tip_car, track=1)
    with self.assertRaises(ValueError):
      self.deck.assign_child_resource(plt_car, track=10)

  def test_illegal_subresource_assignment_after(self):
    # Test assigning subresource with the same name as another resource in another carrier, after
    # the carrier has been assigned. This should raise an error.
    tip_car = TIP_CAR_480_A00(name="tip_carrier")
    tip_car[0] = hamilton_96_tiprack_300uL_filter(name="sub")
    plt_car = PLT_CAR_L5AC_A00(name="plate carrier")
    plt_car[0] = cor_96_wellplate_360uL_Fb(name="ok")
    self.deck.assign_child_resource(tip_car, track=1)
    self.deck.assign_child_resource(plt_car, track=10)
    with self.assertRaises(ValueError):
      plt_car[1] = cor_96_wellplate_360uL_Fb(name="sub")

  async def test_move_plate_to_site(self):
    plt_car = PLT_CAR_L5AC_A00(name="plate carrier")
    plt_car[0] = plate = cor_96_wellplate_360uL_Fb(name="plate")
    self.deck.assign_child_resource(plt_car, track=21)

    await self.lh.move_plate(plate, plt_car[2])
    self.assertIsNotNone(plt_car[2].resource)
    self.assertIsNone(plt_car[0].resource)
    self.assertEqual(plt_car[2].resource, self.lh.deck.get_resource("plate"))
    self.assertEqual(
      plate.get_item("A1").get_absolute_location() + plate.get_item("A1").center(),
      Coordinate(x=568.3, y=337.7, z=186.15),
    )

  async def test_move_plate_free(self):
    plt_car = PLT_CAR_L5AC_A00(name="plate carrier")
    plt_car[0] = plate = cor_96_wellplate_360uL_Fb(name="plate")
    self.deck.assign_child_resource(plt_car, track=1)

    await self.lh.move_plate(plate, Coordinate(1000, 1000, 1000))
    self.assertIsNotNone(self.lh.deck.get_resource("plate"))
    self.assertIsNone(plt_car[0].resource)
    self.assertEqual(plate.get_absolute_location(), Coordinate(1000, 1000, 1000))

  async def test_move_lid(self):
    plate = Plate("plate", size_x=100, size_y=100, size_z=15, ordered_items={})
    self.deck.assign_child_resource(plate, location=Coordinate(0, 0, 100))
    lid_height = 10
    lid = Lid(
      name="lid",
      size_x=plate.get_absolute_size_x(),
      size_y=plate.get_absolute_size_y(),
      size_z=lid_height,
      nesting_z_height=lid_height,
    )
    self.deck.assign_child_resource(lid, location=Coordinate(100, 100, 200))

    assert plate.get_absolute_location().x != lid.get_absolute_location().x
    assert plate.get_absolute_location().y != lid.get_absolute_location().y
    assert (
      plate.get_absolute_location().z + plate.get_absolute_size_z() - lid_height
      != lid.get_absolute_location().z
    )

    await self.lh.move_lid(lid, plate)

    assert plate.get_absolute_location().x == lid.get_absolute_location().x
    assert plate.get_absolute_location().y == lid.get_absolute_location().y
    assert (
      plate.get_absolute_location().z + plate.get_absolute_size_z() - lid_height
      == lid.get_absolute_location().z
    )

  async def test_move_lid_to_trash(self):
    # a lid moved to the trash is discarded, not seated on it
    plate = Plate("plate", size_x=100, size_y=100, size_z=15, ordered_items={})
    self.deck.assign_child_resource(plate, location=Coordinate(0, 0, 100))
    lid = Lid(name="lid", size_x=100, size_y=100, size_z=10, nesting_z_height=10)
    plate.assign_child_resource(lid)
    trash = self.deck.get_trash_area()

    with unittest.mock.patch.object(
      self.lh.backend, "drop_resource", wraps=self.lh.backend.drop_resource
    ) as mock_drop:
      await self.lh.move_lid(lid, trash)

    self.assertEqual(
      mock_drop.call_args.kwargs["drop"].destination,
      trash.get_location_wrt(self.deck),
    )
    self.assertFalse(plate.has_lid())
    self.assertIsNone(lid.parent)
    self.assertNotIn(lid, trash.children)

  async def test_move_plate_onto_resource_stack_with_lid(self):
    plate = Plate("plate", size_x=100, size_y=100, size_z=15, ordered_items={})
    lid = Lid(
      name="lid",
      size_x=plate.get_absolute_size_x(),
      size_y=plate.get_absolute_size_y(),
      size_z=10,
      nesting_z_height=4,
    )

    stack = ResourceStack("stack", direction="z")
    self.deck.assign_child_resource(stack, location=Coordinate(100, 100, 0))

    await self.lh.move_plate(plate, stack)
    await self.lh.move_lid(lid, plate)

    assert plate.location is not None
    self.assertEqual(plate.location.z, 0)
    assert lid.location is not None
    self.assertEqual(lid.location.z, 11)
    self.assertEqual(plate.lid, lid)
    self.assertEqual(stack.get_absolute_size_z(), 21)

  async def test_move_plate_onto_resource_stack_with_plate(self):
    plate1 = Plate("plate1", size_x=100, size_y=100, size_z=15, ordered_items={})
    plate2 = Plate("plate2", size_x=100, size_y=100, size_z=15, ordered_items={})

    stack = ResourceStack("stack", direction="z")

    self.deck.assign_child_resource(stack, location=Coordinate(100, 100, 0))
    await self.lh.move_plate(plate1, stack)
    await self.lh.move_plate(plate2, stack)

    assert plate1.location is not None and plate2.location is not None
    self.assertEqual(plate1.location.z, 0)
    self.assertEqual(plate2.location.z, 15)
    self.assertEqual(stack.get_absolute_size_z(), 30)

  async def test_move_plate_rotation(self):
    rotations = [0, 180, 360]  # rotation wrt site before AND after move
    grip_directions = [
      (GripDirection.LEFT, GripDirection.RIGHT),
      (GripDirection.FRONT, GripDirection.BACK),
    ]
    sites: List[Union[ResourceStack, PlateHolder]] = [
      ResourceStack(name="stack", direction="z"),
      PlateHolder(
        name="site",
        size_x=100,
        size_y=100,
        size_z=15,
        pedestal_size_z=1,
      ),
    ]

    test_cases = itertools.product(sites, rotations, grip_directions)

    for site, rotation, (pickup_direction, drop_direction) in test_cases:
      with self.subTest(
        stack_type=site.__class__.__name__,
        rotation=rotation,
        pickup_direction=pickup_direction,
        drop_direction=drop_direction,
      ):
        self.deck.assign_child_resource(site, location=Coordinate(100, 100, 0))

        plate = Plate(
          "plate",
          size_x=200,
          size_y=100,
          size_z=15,
          ordered_items=create_ordered_items_2d(
            Well,
            num_items_x=1,
            num_items_y=1,
            dx=0,
            dy=0,
            dz=0,
            item_dx=10,
            item_dy=10,
            size_x=10,
            size_y=10,
            size_z=10,
            name_prefix="plate",
          ),
        )
        plate.rotate(z=rotation)
        site.assign_child_resource(plate)
        original_center = plate.get_absolute_location(x="c", y="c", z="c")
        await self.lh.move_plate(
          plate,
          site,
          pickup_direction=pickup_direction,
          drop_direction=drop_direction,
        )
        new_center = plate.get_absolute_location(x="c", y="c", z="c")
        assert plate.rotation.z == (rotation + 180) % 360

        self.assertEqual(
          new_center,
          original_center,
          f"Center mismatch for {site.__class__.__name__}, rotation {rotation}, "
          f"pickup_direction {pickup_direction}, "
          f"drop_direction {drop_direction}",
        )
        plate.unassign()
        self.deck.unassign_child_resource(site)

  async def test_move_lid_rotation(self):
    rotations = [0, 90, 270, 360]
    grip_directions = [
      (GripDirection.LEFT, GripDirection.RIGHT),
      (GripDirection.FRONT, GripDirection.BACK),
    ]

    test_cases = itertools.product(rotations, grip_directions)

    plate = Plate("plate", size_x=200, size_y=100, size_z=15, ordered_items={})
    lid = Lid(
      name="lid",
      size_x=plate.get_absolute_size_x(),
      size_y=plate.get_absolute_size_y(),
      size_z=10,
      nesting_z_height=4,
    )
    self.deck.assign_child_resource(plate, location=Coordinate(100, 100, 0))
    for rot, (pickup_direction, drop_direction) in test_cases:
      with self.subTest(
        rotation=rot,
        pickup_direction=pickup_direction,
        drop_direction=drop_direction,
      ):
        plate.rotate(z=rot)
        plate.assign_child_resource(lid)
        original_center = lid.get_absolute_location(x="c", y="c", z="c")
        await self.lh.move_lid(
          lid,
          plate,
          pickup_direction=pickup_direction,
          drop_direction=drop_direction,
        )
        new_center = lid.get_absolute_location(x="c", y="c", z="c")
        self.assertEqual(
          new_center,
          original_center,
          f"Center mismatch for rotation {rot}, pickup_direction {pickup_direction}, "
          f"drop_direction {drop_direction}",
        )
        lid.unassign()
        # reset rotations
        plate.rotation.z = 0
        lid.rotation.z = 0

  def test_serialize(self):
    # Use a real backend for serialization test since mocks can't be deserialized
    backend = LiquidHandlerChatterboxBackend(num_channels=8)
    lh = LiquidHandler(backend, deck=STARLetDeck())

    serialized = lh.serialize()
    deserialized = LiquidHandler.deserialize(serialized)

    self.assertEqual(deserialized.deck, lh.deck)
    self.assertEqual(
      deserialized.backend.__class__.__name__,
      lh.backend.__class__.__name__,
    )


class TestLiquidHandlerCommands(unittest.IsolatedAsyncioTestCase):
  async def asyncSetUp(self):
    self.maxDiff = None

    self.backend = _create_mock_backend(num_channels=8)
    self.deck = STARLetDeck()
    self.lh = LiquidHandler(backend=self.backend, deck=self.deck)

    self.tip_rack = hamilton_96_tiprack_300uL_filter(name="tip_rack")
    self.plate = cor_96_wellplate_360uL_Fb(name="plate")
    self.deck.assign_child_resource(self.tip_rack, location=Coordinate(0, 0, 0))
    self.deck.assign_child_resource(self.plate, location=Coordinate(100, 100, 0))
    await self.lh.setup()

  async def test_probe_tip_presence_via_pickup(self):
    """Probed through the library's runner: a channel the ChannelizedError names found no tip."""
    self.backend.request_tip_presence.side_effect = NotImplementedError()
    # Unspecced, so they take the STAR's heights the probe passes, as the STAR backend does.
    self.backend.pick_up_tips = unittest.mock.AsyncMock(
      side_effect=[ChannelizedError(errors={1: RuntimeError("no tip")}), None]
    )
    self.backend.drop_tips = unittest.mock.AsyncMock()
    spots = [self.tip_rack.get_item(well) for well in ("A1", "B1", "A2")]
    found = await self.lh.probe_tip_presence_via_pickup(spots, use_channels=[0, 1, 2])
    self.assertEqual(found, {spots[0].name: True, spots[1].name: False, spots[2].name: True})
    self.assertEqual(
      [call.kwargs["use_channels"] for call in self.backend.pick_up_tips.call_args_list],
      [[0, 1], [2]],
    )
    self.assertEqual(
      [call.kwargs["use_channels"] for call in self.backend.drop_tips.call_args_list],
      [[0], [2]],
    )
    self.assertFalse(any(tracker.has_tip for tracker in self.lh.head.values()))

  async def test_consolidate_tip_inventory(self):
    """Execute library-planned transfers through the normal tracked tip operations."""
    self.tip_rack.set_tip_state([index >= 86 for index in range(96)])
    self.backend.can_pick_up_tip.side_effect = lambda channel, tip: channel in [1, 3, 5]
    tips = [spot.tracker.get_tip() for spot in self.tip_rack.get_all_items()[86:]]
    set_tip_tracking(True)
    try:
      await self.lh.consolidate_tip_inventory([self.tip_rack])
      self.assertEqual(
        [spot.has_tip() for spot in self.tip_rack.get_all_items()],
        [True] * 10 + [False] * 86,
      )
      self.assertEqual(
        [spot.tracker.get_tip() for spot in self.tip_rack.get_all_items()[:10]], tips
      )
      self.assertFalse(any(tracker.has_tip for tracker in self.lh.head.values()))
      self.assertEqual(self.backend.pick_up_tips.call_count, 4)
      self.assertEqual(self.backend.drop_tips.call_count, 4)
      self.assertEqual(
        [call.kwargs["use_channels"] for call in self.backend.pick_up_tips.call_args_list],
        [[1, 3, 5], [1, 3, 5], [1, 3, 5], [1]],
      )
    finally:
      set_tip_tracking(False)

  async def test_offsets_tips(self):
    tip_spot = self.tip_rack.get_item("A1")
    tip = tip_spot.get_tip()
    await self.lh.pick_up_tips([tip_spot], offsets=[Coordinate(x=1, y=1, z=1)])
    await self.lh.drop_tips([tip_spot], offsets=[Coordinate(x=1, y=1, z=1)])

    self.backend.pick_up_tips.assert_called_once_with(
      use_channels=[0],
      ops=[Pickup(tip_spot, tip=tip, offset=Coordinate(x=1, y=1, z=1))],
    )
    self.backend.drop_tips.assert_called_once_with(
      use_channels=[0],
      ops=[Drop(tip_spot, tip=tip, offset=Coordinate(x=1, y=1, z=1))],
    )

  async def test_default_offset_head96(self):
    self.lh.default_offset_head96 = Coordinate(1, 2, 3)

    await self.lh.pick_up_tips96(self.tip_rack)
    self.backend.pick_up_tips96.assert_called_once()
    call_kwargs = self.backend.pick_up_tips96.call_args.kwargs
    self.assertEqual(call_kwargs["pickup"].offset, Coordinate(1, 2, 3))
    self.backend.pick_up_tips96.reset_mock()

    # aspirate with extra offset; effective offset should be default + provided
    await self.lh.aspirate96(self.plate, volume=10, offset=Coordinate(1, 0, 0))
    self.backend.aspirate96.assert_called_once()
    call_kwargs = self.backend.aspirate96.call_args.kwargs
    self.assertEqual(call_kwargs["aspiration"].offset, Coordinate(2, 2, 3))
    self.backend.aspirate96.reset_mock()

    # dispense without providing offset uses default
    await self.lh.dispense96(self.plate, volume=10)
    self.backend.dispense96.assert_called_once()
    call_kwargs = self.backend.dispense96.call_args.kwargs
    self.assertEqual(call_kwargs["dispense"].offset, Coordinate(1, 2, 3))
    self.backend.dispense96.reset_mock()

    await self.lh.drop_tips96(self.tip_rack, offset=Coordinate(0, 1, 0))
    self.backend.drop_tips96.assert_called_once()
    call_kwargs = self.backend.drop_tips96.call_args.kwargs
    self.assertEqual(call_kwargs["drop"].offset, Coordinate(1, 3, 3))

  async def test_aspirate96_tip_tracker_respects_volume_tracking_off(self):
    """With volume tracking off, aspirate96 leaves the 96-head tip trackers untouched, matching
    single-channel aspirate (the global flag governs the tip side, not just the source)."""
    await self.lh.pick_up_tips96(self.tip_rack)
    tip = self.lh.head96[0].get_tip()
    with no_volume_tracking():
      await self.lh.aspirate96(self.plate, volume=10)
    self.assertEqual(tip.tracker.get_used_volume(), 0)

  async def test_default_offset_head96_initializer(self):
    backend = _create_mock_backend(num_channels=8)
    deck = STARLetDeck()
    lh = LiquidHandler(
      backend=backend,
      deck=deck,
      default_offset_head96=Coordinate(1, 2, 3),
    )
    self.assertEqual(lh.default_offset_head96, Coordinate(1, 2, 3))

  async def test_default_offset_head96_serialization(self):
    # Use a real backend for serialization test since mocks can't be deserialized
    backend = LiquidHandlerChatterboxBackend(num_channels=8)
    lh = LiquidHandler(backend=backend, deck=STARLetDeck())
    lh.default_offset_head96 = Coordinate(1, 2, 3)
    data = lh.serialize()
    self.assertEqual(data["default_offset_head96"], serialize(Coordinate(1, 2, 3)))
    new_lh = LiquidHandler.deserialize(data)
    self.assertEqual(new_lh.default_offset_head96, Coordinate(1, 2, 3))

  async def test_with_use_channels(self):
    tip_spot = self.tip_rack.get_item("A1")
    tip = tip_spot.get_tip()
    with self.lh.use_channels([2]):
      await self.lh.pick_up_tips([tip_spot])
      await self.lh.drop_tips([tip_spot])

    self.backend.pick_up_tips.assert_called_once_with(
      use_channels=[2],
      ops=[Pickup(tip_spot, tip=tip, offset=Coordinate.zero())],
    )
    self.backend.drop_tips.assert_called_once_with(
      use_channels=[2],
      ops=[Drop(tip_spot, tip=tip, offset=Coordinate.zero())],
    )

  async def test_offsets_asp_disp(self):
    well = self.plate.get_item("A1")
    self.plate.get_item("A1").tracker.set_volume(10)
    t = self.tip_rack.get_item("A1").get_tip()
    self.lh.update_head_state({0: t})
    await self.lh.aspirate([well], vols=[10], offsets=[Coordinate(x=1, y=1, z=1)])
    await self.lh.dispense([well], vols=[10], offsets=[Coordinate(x=1, y=1, z=1)])

    self.backend.aspirate.assert_called_once_with(
      use_channels=[0],
      ops=[_make_asp(well, vol=10, offset=Coordinate(x=1, y=1, z=1), tip=t)],
    )
    self.backend.dispense.assert_called_once_with(
      use_channels=[0],
      ops=[_make_disp(well, vol=10, offset=Coordinate(x=1, y=1, z=1), tip=t)],
    )

  async def test_aspirate_and_dispense_emit_well_accurate_events(self):
    well = self.plate.get_item("A1")
    well.tracker.set_volume(20)
    self.lh.update_head_state({0: self.tip_rack.get_item("A1").get_tip()})
    events: list[PLREvent] = []
    event_bus = EventBus()
    event_bus.subscribe(events.append)

    with use_event_bus(event_bus):
      await self.lh.aspirate([well], vols=[10])
      await self.lh.dispense([well], vols=[10])

    self.assertEqual(
      [event.name for event in events],
      [
        "liquid_handler.aspirate.started",
        "liquid_handler.aspirate.completed",
        "liquid_handler.dispense.started",
        "liquid_handler.dispense.completed",
      ],
    )
    context = events[0].context
    self.assertEqual([resource["name"] for resource in context["resources"]], [well.name])
    self.assertEqual(context["resources"][0]["type"], "Well")
    self.assertTrue(
      any(
        ancestor["name"] == "plate" and ancestor["type"] == "Plate"
        for ancestor in context["resources"][0]["ancestors"]
      )
    )
    operation = context["liquid_operations"][0]
    self.assertEqual(operation["channel"], 0)
    self.assertEqual(operation["resource"]["name"], well.name)
    self.assertEqual(operation["plate"]["name"], "plate")
    self.assertEqual(operation["volume"], 10.0)
    self.assertNotIn("volume_ul", operation)

  async def test_tip_pickup_and_discard_emit_direct_tip_resources(self):
    tip_spot = self.tip_rack.get_item("A1")
    trash = self.deck.get_trash_area()
    events: list[PLREvent] = []
    event_bus = EventBus()
    event_bus.subscribe(events.append)

    with use_event_bus(event_bus):
      await self.lh.pick_up_tips([tip_spot])
      await self.lh.discard_tips()

    self.assertEqual(
      [event.name for event in events],
      [
        "liquid_handler.tip_pickup.started",
        "liquid_handler.tip_pickup.completed",
        "liquid_handler.tip_drop.started",
        "liquid_handler.tip_drop.completed",
      ],
    )
    pickup = events[0].context
    self.assertEqual(pickup["resources"][0]["name"], tip_spot.name)
    self.assertEqual(pickup["resources"][0]["type"], "TipSpot")
    self.assertTrue(
      any(
        ancestor["name"] == self.tip_rack.name and ancestor["type"] == "EmbeddedTipRack"
        for ancestor in pickup["resources"][0]["ancestors"]
      )
    )
    self.assertEqual(pickup["tip_operations"], [{"channel": 0, "resource": pickup["resources"][0]}])
    discard = events[2].context
    self.assertEqual(discard["resources"][0]["name"], trash.name)
    self.assertEqual(discard["resources"][0]["type"], "Trash")
    self.assertEqual(discard["tip_operations"][0]["resource"], discard["resources"][0])

  async def test_resource_pickup_emits_source_holder(self):
    source = ResourceHolder("source", size_x=130, size_y=90, size_z=0)
    self.plate.unassign()
    self.deck.assign_child_resource(source, location=Coordinate(100, 100, 0))
    source.assign_child_resource(self.plate, location=Coordinate.zero())
    events: list[PLREvent] = []
    event_bus = EventBus()
    event_bus.subscribe(events.append)

    with use_event_bus(event_bus):
      await self.lh.pick_up_resource(self.plate)

    self.assertEqual(events[0].name, "liquid_handler.resource_pickup.started")
    self.assertEqual(events[0].context["resources"][0]["name"], self.plate.name)
    self.assertEqual(events[0].context["source"]["name"], "source")
    self.assertIs(self.plate.parent, source)

  async def test_96_head_tip_operations_emit_direct_rack_resources(self):
    events: list[PLREvent] = []
    event_bus = EventBus()
    event_bus.subscribe(events.append)

    with use_event_bus(event_bus):
      await self.lh.pick_up_tips96(self.tip_rack)
      await self.lh.drop_tips96(self.tip_rack)

    self.assertEqual(
      [event.name for event in events],
      [
        "liquid_handler.tip_pickup_96.started",
        "liquid_handler.tip_pickup_96.completed",
        "liquid_handler.tip_drop_96.started",
        "liquid_handler.tip_drop_96.completed",
      ],
    )
    self.assertEqual(events[0].context["resources"][0]["name"], self.tip_rack.name)
    self.assertEqual(events[0].context["resources"][0]["type"], "EmbeddedTipRack")

  async def _exercise_evented_operations_with_argument_style(
    self, *, use_keywords: bool
  ) -> list[PLREvent]:
    tip_spot = self.tip_rack.get_item("A1")
    well = self.plate.get_item("A1")
    well.tracker.set_volume(10)
    zero = Coordinate.zero()
    destination = ResourceHolder("destination", size_x=200, size_y=200, size_z=0)
    self.deck.assign_child_resource(
      destination, location=Coordinate(600, 100, 0), ignore_collision=True
    )
    events: list[PLREvent] = []
    event_bus = EventBus()
    event_bus.subscribe(events.append)

    with use_event_bus(event_bus):
      if use_keywords:
        await self.lh.pick_up_tips(tip_spots=[tip_spot], use_channels=[0], offsets=[zero])
        await self.lh.aspirate(
          resources=[well],
          vols=[1],
          use_channels=[0],
          flow_rates=[None],
          offsets=[zero],
          liquid_height=[None],
          blow_out_air_volume=[None],
          spread="wide",
          mix=None,
        )
        await self.lh.dispense(
          resources=[well],
          vols=[1],
          use_channels=[0],
          flow_rates=[None],
          offsets=[zero],
          liquid_height=[None],
          blow_out_air_volume=[None],
          spread="wide",
          mix=None,
        )
        await self.lh.drop_tips(
          tip_spots=[tip_spot],
          use_channels=[0],
          offsets=[zero],
          allow_nonzero_volume=False,
        )
        await self.lh.pick_up_tips96(tip_rack=self.tip_rack, offset=zero)
        await self.lh.drop_tips96(resource=self.tip_rack, offset=zero, allow_nonzero_volume=False)
        await self.lh.pick_up_resource(
          resource=self.plate,
          offset=zero,
          pickup_distance_from_top=5.0,
          direction=GripDirection.FRONT,
        )
        await self.lh.move_picked_up_resource(
          to=Coordinate(500, 100, 100), offset=zero, direction=GripDirection.FRONT
        )
        await self.lh.drop_resource(
          destination=destination, offset=zero, direction=GripDirection.FRONT
        )
      else:
        await self.lh.pick_up_tips([tip_spot], [0], [zero])
        await self.lh.aspirate([well], [1], [0], [None], [zero], [None], [None], "wide", None)
        await self.lh.dispense([well], [1], [0], [None], [zero], [None], [None], "wide", None)
        await self.lh.drop_tips([tip_spot], [0], [zero], False)
        await self.lh.pick_up_tips96(self.tip_rack, zero)
        await self.lh.drop_tips96(self.tip_rack, zero, False)
        await self.lh.pick_up_resource(self.plate, zero, 5.0, GripDirection.FRONT)
        await self.lh.move_picked_up_resource(Coordinate(500, 100, 100), zero, GripDirection.FRONT)
        await self.lh.drop_resource(destination, zero, GripDirection.FRONT)

    return events

  async def test_evented_operations_accept_positional_arguments(self):
    events = await self._exercise_evented_operations_with_argument_style(use_keywords=False)
    self._assert_evented_operation_argument_test_events(events)

  async def test_evented_operations_accept_keyword_arguments(self):
    events = await self._exercise_evented_operations_with_argument_style(use_keywords=True)
    self._assert_evented_operation_argument_test_events(events)

  def _assert_evented_operation_argument_test_events(self, events: list[PLREvent]) -> None:
    started = [event for event in events if event.name.endswith(".started")]
    self.assertEqual(
      [event.name for event in started],
      [
        "liquid_handler.tip_pickup.started",
        "liquid_handler.aspirate.started",
        "liquid_handler.dispense.started",
        "liquid_handler.tip_drop.started",
        "liquid_handler.tip_pickup_96.started",
        "liquid_handler.tip_drop_96.started",
        "liquid_handler.resource_pickup.started",
        "liquid_handler.resource_move.started",
        "liquid_handler.resource_drop.started",
      ],
    )
    self.assertEqual(started[0].context["tip_operations"][0]["channel"], 0)
    self.assertEqual(started[1].context["liquid_operations"][0]["volume"], 1.0)
    self.assertEqual(started[4].context["resources"][0]["name"], self.tip_rack.name)
    self.assertEqual(started[5].context["resources"][0]["name"], self.tip_rack.name)
    self.assertEqual(started[6].context["resources"][0]["name"], self.plate.name)
    self.assertEqual(started[7].context["resources"][0]["name"], self.plate.name)
    self.assertEqual(started[8].context["destination"]["name"], "destination")

  async def test_return_tips(self):
    tip_spot = self.tip_rack.get_item("A1")
    tip = tip_spot.get_tip()
    await self.lh.pick_up_tips([tip_spot])
    await self.lh.return_tips()

    self.backend.drop_tips.assert_called_once_with(
      use_channels=[0],
      ops=[Drop(tip_spot, tip=tip, offset=Coordinate.zero())],
    )

    with self.assertRaises(RuntimeError):
      await self.lh.return_tips()

  async def test_return_tips96(self):
    for i in range(96):
      assert not self.lh.head96[i].has_tip, f"Channel head {i} is not empty."
    await self.lh.pick_up_tips96(self.tip_rack)
    for i in range(96):
      assert self.lh.head96[i].has_tip, f"Channel head {i} is empty."
    await self.lh.return_tips96()
    for i in range(96):
      assert not self.lh.head96[i].has_tip, f"Channel head {i} is not empty."

    self.backend.drop_tips96.assert_called_once_with(
      drop=DropTipRack(resource=self.tip_rack, offset=Coordinate.zero())
    )

    with self.assertRaises(RuntimeError):
      await self.lh.return_tips()

  async def test_aspirate_dispense96(self):
    await self.lh.pick_up_tips96(self.tip_rack)
    await self.lh.aspirate96(self.plate, volume=10)
    await self.lh.dispense96(self.plate, 10)
    self.backend.dispense96.assert_called_with(
      dispense=MultiHeadDispensePlate(
        wells=self.plate.get_all_items(),
        offset=Coordinate.zero(),
        tips=[self.lh.head96[i].get_tip() for i in range(96)],
        volume=10,
        flow_rate=None,
        liquid_height=None,
        blow_out_air_volume=None,
        mix=None,
      )
    )

  async def test_dispense96_with_quadrant_well_list(self):
    plate_384 = Revvity_384_wellplate_28ul_Ub(name="plate_384")
    self.deck.assign_child_resource(plate_384, location=Coordinate(400, 100, 0))
    quadrant_wells = plate_384.get_quadrant("tl")

    await self.lh.pick_up_tips96(self.tip_rack)
    await self.lh.aspirate96(self.plate, volume=10)

    self.lh.backend.dispense96 = unittest.mock.AsyncMock()  # type: ignore
    await self.lh.dispense96(quadrant_wells, 10)
    self.lh.backend.dispense96.assert_called_with(  # type: ignore
      dispense=MultiHeadDispensePlate(
        wells=quadrant_wells,
        offset=Coordinate.zero(),
        tips=[self.lh.head96[i].get_tip() for i in range(96)],
        volume=10,
        flow_rate=None,
        liquid_height=None,
        blow_out_air_volume=None,
        mix=None,
      )
    )

  async def test_dispense96_well_list_mixed_parents(self):
    plate2 = cor_96_wellplate_360uL_Fb(name="plate2")
    self.deck.assign_child_resource(plate2, location=Coordinate(400, 100, 0))
    mixed = self.plate.get_all_items()[:48] + plate2.get_all_items()[:48]
    await self.lh.pick_up_tips96(self.tip_rack)
    with self.assertRaises(ValueError):
      await self.lh.dispense96(mixed, 10)

  async def test_transfer_preserves_selected_channel(self):
    """Each dispense uses the same tip that aspirated the liquid."""
    await self.lh.pick_up_tips(self.tip_rack["A1"], use_channels=[2])
    with self.lh.use_channels([2]):
      await self.lh.transfer(self.plate.get_item("A1"), self.plate["A2:A3"], source_vol=10)
    self.assertEqual(self.backend.aspirate.call_args.kwargs["use_channels"], [2])
    self.assertEqual(
      [c.kwargs["use_channels"] for c in self.backend.dispense.call_args_list], [[2], [2]]
    )

  async def test_transfer_rejects_mismatched_lists_before_aspiration(self):
    """A destination requires one value from each supplied list."""
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    cases: list[dict[str, Any]] = [
      {"target_vols": [5]},
      {"source_vol": 10, "ratios": [1, 1, 1]},
      {"source_vol": 10, "dispense_flow_rates": [1]},
    ]
    for options in cases:
      with self.subTest(options=options), self.assertRaises(ValueError):
        await self.lh.transfer(self.plate.get_item("A1"), self.plate["A2:A3"], **options)
    self.backend.aspirate.assert_not_called()
    self.backend.dispense.assert_not_called()

  async def test_duplicate_channels(self):
    """Operational preconditions must also hold under optimized Python."""
    with self.assertRaises(ValueError):
      await self.lh.pick_up_tips(self.tip_rack["A1:B1"], use_channels=[0, 0])
    self.backend.pick_up_tips.assert_not_called()

  async def test_incompatible_stamp_shape(self):
    """Reject incompatible plate shapes before moving liquid."""
    with self.assertRaises(ValueError):
      await self.lh.stamp(self.plate, Revvity_384_wellplate_28ul_Ub(name="other"), volume=1)
    self.backend.aspirate96.assert_not_called()

  async def test_transfer_rejects_invalid_components(self):
    """Invalid destination volumes cannot be hidden by a valid sum."""
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    with self.assertRaises(ValueError):
      await self.lh.transfer(self.plate.get_item("A1"), self.plate["A2:A3"], target_vols=[-1, 10])
    self.backend.aspirate.assert_not_called()

  async def test_transfer(self):
    t = self.tip_rack.get_item("A1").get_tip()
    self.lh.update_head_state({0: t})

    # Simple transfer
    self.plate.get_item("A1").tracker.set_volume(10)
    await self.lh.transfer(self.plate.get_well("A1"), self.plate["A2"], source_vol=10)

    self.backend.aspirate.assert_called_once_with(
      use_channels=[0],
      ops=[_make_asp(self.plate.get_item("A1"), vol=10.0, tip=t)],
    )
    self.backend.dispense.assert_called_once_with(
      use_channels=[0],
      ops=[_make_disp(self.plate.get_item("A2"), vol=10.0, tip=t)],
    )
    self.backend.aspirate.reset_mock()
    self.backend.dispense.reset_mock()

    # Transfer to multiple wells
    self.plate.get_item("A1").tracker.set_volume(80)
    await self.lh.transfer(self.plate.get_well("A1"), self.plate["A1:H1"], source_vol=80)
    self.backend.aspirate.assert_called_once_with(
      use_channels=[0],
      ops=[_make_asp(self.plate.get_item("A1"), vol=80.0, tip=t)],
    )

    dispense_calls = self.backend.dispense.call_args_list
    expected_dispenses = [
      unittest.mock.call(use_channels=[0], ops=[_make_disp(well, vol=10.0, tip=t)])
      for well in self.plate["A1:H1"]
    ]
    self.assertEqual(dispense_calls, expected_dispenses)
    self.backend.aspirate.reset_mock()
    self.backend.dispense.reset_mock()

    # Transfer with ratios
    self.plate.get_item("A1").tracker.set_volume(60)
    await self.lh.transfer(
      self.plate.get_well("A1"),
      self.plate["B1:C1"],
      source_vol=60,
      ratios=[2, 1],
    )
    self.backend.aspirate.assert_called_once_with(
      use_channels=[0],
      ops=[_make_asp(self.plate.get_item("A1"), vol=60.0, tip=t)],
    )
    dispense_calls = self.backend.dispense.call_args_list
    expected_dispenses = [
      unittest.mock.call(use_channels=[0], ops=[_make_disp(well, vol=vol, tip=t)])
      for well, vol in zip(self.plate["B1:C1"], [40, 20])
    ]
    self.assertEqual(dispense_calls, expected_dispenses)
    self.backend.aspirate.reset_mock()
    self.backend.dispense.reset_mock()

    # Transfer with target_vols
    vols: List[float] = [3, 1, 4, 1, 5, 9, 6, 2]
    self.plate.get_item("A1").tracker.set_volume(sum(vols))
    await self.lh.transfer(self.plate.get_well("A1"), self.plate["A1:H1"], target_vols=vols)
    self.backend.aspirate.assert_called_once_with(
      use_channels=[0],
      ops=[_make_asp(self.plate.get_well("A1"), vol=sum(vols), tip=t)],
    )
    dispense_calls = self.backend.dispense.call_args_list
    expected_dispenses = [
      unittest.mock.call(use_channels=[0], ops=[_make_disp(well, vol=vol, tip=t)])
      for well, vol in zip(self.plate["A1:H1"], vols)
    ]
    self.assertEqual(dispense_calls, expected_dispenses)
    self.backend.aspirate.reset_mock()
    self.backend.dispense.reset_mock()

    # target_vols and source_vol specified
    with self.assertRaises(TypeError):
      await self.lh.transfer(
        self.plate.get_well("A1"),
        self.plate["A1:H1"],
        source_vol=100,
        target_vols=vols,
      )

    # target_vols and ratios specified
    with self.assertRaises(TypeError):
      await self.lh.transfer(
        self.plate.get_well("A1"),
        self.plate["A1:H1"],
        ratios=[1] * 8,
        target_vols=vols,
      )

  async def test_stamp(self):
    # Simple transfer
    await self.lh.pick_up_tips96(self.tip_rack)  # pick up tips first.
    target = cor_96_wellplate_360uL_Fb(name="target")
    self.deck.assign_child_resource(target, location=Coordinate(300, 100, 0))
    await self.lh.stamp(self.plate, target, volume=10)
    ts = self.tip_rack.get_all_tips()

    self.backend.aspirate96.assert_called_once_with(
      aspiration=MultiHeadAspirationPlate(
        wells=self.plate.get_all_items(),
        volume=10.0,
        tips=ts,
        offset=Coordinate.zero(),
        flow_rate=None,
        liquid_height=None,
        blow_out_air_volume=None,
        mix=None,
      )
    )
    self.backend.dispense96.assert_called_once_with(
      dispense=MultiHeadDispensePlate(
        wells=target.get_all_items(),
        volume=10.0,
        tips=ts,
        offset=Coordinate.zero(),
        flow_rate=None,
        liquid_height=None,
        blow_out_air_volume=None,
        mix=None,
      )
    )

  async def test_tip_tracking_double_pickup(self):
    set_tip_tracking(enabled=True)
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    with self.assertRaises(HasTipError):
      await self.lh.pick_up_tips(self.tip_rack["A2"])
    await self.lh.drop_tips(self.tip_rack["A1"])
    # pick_up_tips should work even after causing a HasTipError
    await self.lh.pick_up_tips(self.tip_rack["A2"])
    await self.lh.drop_tips(self.tip_rack["A2"])
    set_tip_tracking(enabled=False)

    self.lh.clear_head_state()
    with no_tip_tracking():
      await self.lh.pick_up_tips(self.tip_rack["A2"])

  async def test_tip_tracking_empty_drop(self):
    with self.assertRaises(NoTipError):
      await self.lh.drop_tips(self.tip_rack["A1"])

    await self.lh.pick_up_tips(self.tip_rack["A2"])
    set_tip_tracking(enabled=True)
    with self.assertRaises(HasTipError):
      await self.lh.drop_tips(self.tip_rack["A3"])
    set_tip_tracking(enabled=False)

  async def test_tip_tracking_empty_pickup(self):
    self.tip_rack.get_item("A1").empty()

    set_tip_tracking(enabled=True)
    with self.assertRaises(NoTipError):
      await self.lh.pick_up_tips(self.tip_rack["A1"])
    set_tip_tracking(enabled=False)

  async def test_get_mounted_tips(self):
    self.assertEqual(self.lh.get_mounted_tips(), [None] * 8)
    await self.lh.pick_up_tips(self.tip_rack["A1", "B1", "C1"])
    mounted = self.lh.get_mounted_tips()
    self.assertIsNotNone(self.tip_rack.get_item("A1").get_tip())
    self.assertIsNotNone(self.tip_rack.get_item("B1").get_tip())
    self.assertIsNotNone(self.tip_rack.get_item("C1").get_tip())
    self.assertIsNone(mounted[3])
    self.assertIsNone(mounted[4])
    self.assertIsNone(mounted[5])
    self.assertIsNone(mounted[6])
    self.assertIsNone(mounted[7])

  async def test_tip_tracking_full_spot(self):
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    with self.assertRaises(HasTipError):
      set_tip_tracking(enabled=True)
      await self.lh.drop_tips(self.tip_rack["A2"])
      set_tip_tracking(enabled=False)

  async def test_tip_tracking_double_pickup_single_command(self):
    set_tip_tracking(enabled=True)
    with self.assertRaises(NoTipError):
      await self.lh.pick_up_tips(self.tip_rack["A1", "A1"])
    set_tip_tracking(enabled=False)

  async def test_discard_tips(self):
    tips = self.tip_rack.get_tips("A1:D1")
    await self.lh.pick_up_tips(self.tip_rack["A1", "B1", "C1", "D1"], use_channels=[0, 1, 3, 4])
    await self.lh.discard_tips()
    trash = self.deck.get_trash_area()
    offsets = get_tight_single_resource_liquid_op_offsets(trash, num_channels=4)

    # drop_tips is called twice: once for pick_up, so check the second call
    drop_tips_calls = self.backend.drop_tips.call_args_list
    self.assertEqual(len(drop_tips_calls), 1)
    self.assertEqual(
      drop_tips_calls[0],
      unittest.mock.call(
        use_channels=[0, 1, 3, 4],
        ops=[
          Drop(
            self.deck.get_trash_area(),
            tip=tips[0],
            offset=offsets[0],
          ),
          Drop(
            self.deck.get_trash_area(),
            tip=tips[1],
            offset=offsets[1],
          ),
          Drop(
            self.deck.get_trash_area(),
            tip=tips[2],
            offset=offsets[2],
          ),
          Drop(
            self.deck.get_trash_area(),
            tip=tips[3],
            offset=offsets[3],
          ),
        ],
      ),
    )

    # test tip tracking
    with self.assertRaises(RuntimeError):
      await self.lh.discard_tips()

  async def test_aspirate_with_lid(self):
    lid = Lid(
      "lid",
      size_x=self.plate.get_size_x(),
      size_y=self.plate.get_size_y(),
      size_z=10,
      nesting_z_height=self.plate.get_size_z(),
    )
    self.plate.assign_child_resource(lid)
    well = self.plate.get_item("A1")
    t = self.tip_rack.get_item("A1").get_tip()
    self.lh.update_head_state({0: t})
    with self.assertRaises(ValueError):
      await self.lh.aspirate([well], vols=[10])

  async def test_aspirate_from_trough_with_lid(self):
    trough = hamilton_1_trough_200mL_Vb(name="trough")
    trough.lid = Lid(
      "trough_lid",
      size_x=trough.get_size_x() + 2,
      size_y=trough.get_size_y() + 2,
      size_z=10,
      nesting_z_height=4,
    )
    t = self.tip_rack.get_item("A1").get_tip()
    self.lh.update_head_state({0: t})
    with self.assertRaises(ValueError):
      await self.lh.aspirate([trough], vols=[10])

  async def test_aspirate_from_petri_dish_with_lid(self):
    dish = PetriDish("petri_dish", diameter=90, height=15)
    dish.lid = Lid(
      "petri_dish_lid",
      size_x=dish.get_size_x() + 4,
      size_y=dish.get_size_y() + 4,
      size_z=10,
      nesting_z_height=4,
    )
    t = self.tip_rack.get_item("A1").get_tip()
    self.lh.update_head_state({0: t})
    with self.assertRaises(ValueError):
      await self.lh.aspirate([dish], vols=[10])

  async def test_lidded_ancestor_walks_full_chain(self):
    # A lid on any ancestor blocks pipetting, not just the direct parent: nest a target two levels
    # under a lidded container and check the walk finds it.
    from pylabrobot.legacy.liquid_handling.liquid_handler import _lidded_ancestor

    trough = hamilton_1_trough_200mL_Vb(name="trough")
    trough.lid = Lid(
      "trough_lid",
      size_x=trough.get_size_x() + 2,
      size_y=trough.get_size_y() + 2,
      size_z=10,
      nesting_z_height=4,
    )
    middle = Resource("middle", size_x=1, size_y=1, size_z=1)
    target = Resource("target", size_x=1, size_y=1, size_z=1)
    trough.assign_child_resource(middle, location=Coordinate.zero())
    middle.assign_child_resource(target, location=Coordinate.zero())

    self.assertIs(_lidded_ancestor(target), trough)
    self.assertIs(_lidded_ancestor(middle), trough)
    trough.lid = None
    self.assertIsNone(_lidded_ancestor(target))

  @pytest.mark.filterwarnings("ignore:Extra arguments to backend")
  async def test_strictness(self):
    # Create a mock backend with a custom pick_up_tips that checks arguments
    async def custom_pick_up_tips(ops, use_channels, non_default, default=True):
      assert non_default == default

    self.backend = _create_mock_backend(num_channels=16)
    self.backend.pick_up_tips = custom_pick_up_tips
    self.lh = LiquidHandler(self.backend, deck=self.deck)
    await self.lh.setup()

    with no_tip_tracking():
      set_strictness(Strictness.IGNORE)
      await self.lh.pick_up_tips(self.tip_rack["A1"], non_default=True)
      await self.lh.pick_up_tips(
        self.tip_rack["A1"],
        use_channels=[1],
        non_default=True,
        does_not_exist=True,
      )
      with self.assertRaises(TypeError):  # missing non_default
        await self.lh.pick_up_tips(self.tip_rack["A1"], use_channels=[2])

      set_strictness(Strictness.WARN)
      await self.lh.pick_up_tips(self.tip_rack["A1"], non_default=True, use_channels=[3])
      with self.assertWarns(UserWarning):  # extra kwargs should warn
        await self.lh.pick_up_tips(
          self.tip_rack["A1"],
          use_channels=[4],
          non_default=True,
          does_not_exist=True,
        )
      self.lh.clear_head_state()
      # We override default to False, so this should raise an assertion error. To test whether
      # overriding default to True works.
      with self.assertRaises(AssertionError):
        await self.lh.pick_up_tips(
          self.tip_rack["A1"],
          use_channels=[4],
          non_default=True,
          does_not_exist=True,
          default=False,
        )
      with self.assertRaises(TypeError):  # missing non_default
        await self.lh.pick_up_tips(self.tip_rack["A1"], use_channels=[5])

      set_strictness(Strictness.STRICT)
      self.lh.clear_head_state()
      await self.lh.pick_up_tips(self.tip_rack["A1"], non_default=True, use_channels=[6])
      with self.assertRaises(TypeError):  # cannot have extra kwargs
        await self.lh.pick_up_tips(
          self.tip_rack["A1"],
          use_channels=[7],
          non_default=True,
          does_not_exist=True,
        )
      with self.assertRaises(TypeError):  # missing non_default
        await self.lh.pick_up_tips(self.tip_rack["A1"], use_channels=[8])

      set_strictness(Strictness.WARN)

  async def test_save_state(self):
    set_volume_tracking(enabled=True)

    # set and save the state
    self.plate.get_item("A2").tracker.set_volume(10)
    state_filename = tempfile.mktemp()
    self.lh.deck.save_state_to_file(fn=state_filename)

    # save the deck
    deck_filename = tempfile.mktemp()
    self.lh.deck.save(fn=deck_filename)

    # create a new liquid handler, load the state and the deck
    backend2 = _create_mock_backend(num_channels=8)
    lh2 = LiquidHandler(backend2, deck=STARLetDeck())
    lh2.deck = Deck.load_from_json_file(json_file=deck_filename)
    lh2.deck.load_state_from_file(fn=state_filename)

    # assert that the state is the same
    well_a1 = lh2.deck.get_resource("plate").get_item("A1")  # type: ignore
    self.assertEqual(well_a1.tracker.volume, 0)
    well_a2 = lh2.deck.get_resource("plate").get_item("A2")  # type: ignore
    self.assertEqual(well_a2.tracker.volume, 10)

    set_volume_tracking(enabled=False)

  async def test_pick_up_tips96_incomplete_rack(self):
    set_tip_tracking(enabled=True)

    # Test that picking up tips from an incomplete rack works
    self.tip_rack.fill()
    self.tip_rack.get_item("A1").tracker.remove_tip()

    await self.lh.pick_up_tips96(self.tip_rack)

    # Check that the tips were picked up correctly
    self.assertFalse(self.lh.head96[0].has_tip)
    for i in range(1, 96):
      self.assertTrue(self.lh.head96[i].has_tip)

    set_tip_tracking(enabled=False)


def _standing_tip_rack(name: str) -> StandingTipRack:
  return StandingTipRack(
    name=name,
    size_x=127.76,
    size_y=85.48,
    size_z=55.0,
    ordered_items=create_ordered_items_2d(
      TipSpot,
      num_items_x=12,
      num_items_y=8,
      dx=10.0,
      dy=7.0,
      dz=55.0,
      item_dx=9.0,
      item_dy=9.0,
      size_x=7.2,
      size_y=7.2,
      make_tip=hamilton_tip_50uL,
      name_prefix=name,
    ),
    stacking_z_height=16.0,
  )


class TestCoveredTipRacks(unittest.IsolatedAsyncioTestCase):
  """A tip rack with a lid, or another rack stacked on it, cannot be reached."""

  async def asyncSetUp(self):
    self.backend = _create_mock_backend(num_channels=8)
    self.deck = STARLetDeck()
    self.lh = LiquidHandler(backend=self.backend, deck=self.deck)
    self.stack = ResourceStack("stack", direction="z")
    self.bottom = _standing_tip_rack("bottom")
    self.top = _standing_tip_rack("top")
    self.stack.assign_child_resource(self.bottom)
    self.stack.assign_child_resource(self.top)
    self.deck.assign_child_resource(self.stack, location=Coordinate(100, 100, 0))
    await self.lh.setup()

  async def test_only_the_top_rack_of_a_stack_can_be_picked_up_from(self):
    with self.assertRaisesRegex(ValueError, "'bottom': it is not available for tip handling"):
      await self.lh.pick_up_tips([self.bottom.get_item("A1")])
    self.backend.pick_up_tips.assert_not_called()
    await self.lh.pick_up_tips([self.top.get_item("A1")])
    self.backend.pick_up_tips.assert_called_once()

  async def test_tips_are_not_dropped_into_a_covered_rack(self):
    with self.assertRaisesRegex(ValueError, "'bottom': it is not available for tip handling"):
      await self.lh.drop_tips([self.bottom.get_item("A1")])
    self.backend.drop_tips.assert_not_called()

  async def test_a_lid_covers_a_rack_for_the_96_head(self):
    self.top.lid = Lid("lid", size_x=127.76, size_y=85.48, size_z=10.0, nesting_z_height=2.0)
    with self.assertRaisesRegex(ValueError, "'top': it is not available for tip handling"):
      await self.lh.pick_up_tips96(self.top)
    with self.assertRaisesRegex(ValueError, "'top': it is not available for tip handling"):
      await self.lh.drop_tips96(self.top)
    self.backend.pick_up_tips96.assert_not_called()
    self.backend.drop_tips96.assert_not_called()


class TestLiquidHandlerTrackerRollback(unittest.IsolatedAsyncioTestCase):
  """A rejected operation must not leave earlier tracker changes pending."""

  async def asyncSetUp(self):
    self.backend = _create_mock_backend(num_channels=8)
    self.deck = STARLetDeck()
    self.lh = LiquidHandler(backend=self.backend, deck=self.deck)
    self.tip_rack = hamilton_96_tiprack_300uL_filter(name="tip_rack")
    self.source = cor_96_wellplate_360uL_Fb(name="source")
    self.destination = cor_96_wellplate_360uL_Fb(name="destination")
    self.deck.assign_child_resource(self.tip_rack, location=Coordinate(0, 0, 0))
    self.deck.assign_child_resource(self.source, location=Coordinate(100, 100, 0))
    self.deck.assign_child_resource(self.destination, location=Coordinate(300, 100, 0))
    await self.lh.setup()
    set_tip_tracking(True)
    set_volume_tracking(True)

  async def asyncTearDown(self):
    set_tip_tracking(False)
    set_volume_tracking(False)

  def assert_no_pending_tip_changes(self, trackers):
    for tracker in trackers:
      state = tracker.serialize()
      self.assertEqual(state["pending_tip"], state["tip"])

  def assert_no_pending_volume_changes(self, trackers):
    for tracker in trackers:
      self.assertEqual(tracker.pending_volume, tracker.volume)

  async def test_pick_up_tips96_rolls_back_when_a_later_channel_has_a_tip(self):
    spare = hamilton_96_tiprack_300uL_filter(name="spare").get_item(0).get_tip()
    self.lh.head96[10].add_tip(spare, commit=True)

    with self.assertRaises(HasTipError):
      await self.lh.pick_up_tips96(self.tip_rack)

    self.assertFalse(self.lh.head96[0].has_tip)
    self.assertTrue(self.lh.head96[10].has_tip)
    self.assertTrue(self.tip_rack.get_item(0).has_tip())
    self.assert_no_pending_tip_changes(
      [self.lh.head96[i] for i in range(96)]
      + [spot.tracker for spot in self.tip_rack.get_all_items()]
    )
    self.backend.pick_up_tips96.assert_not_called()

  async def test_drop_tips96_rolls_back_when_a_later_tip_contains_liquid(self):
    await self.lh.pick_up_tips96(self.tip_rack)
    self.lh.head96[10].get_tip().tracker.set_volume(5)

    with self.assertRaisesRegex(RuntimeError, "Cannot drop tip with volume"):
      await self.lh.drop_tips96(self.tip_rack)

    self.assertTrue(self.lh.head96[0].has_tip)
    self.assertFalse(self.tip_rack.get_item(0).has_tip())
    self.assert_no_pending_tip_changes(
      [self.lh.head96[i] for i in range(96)]
      + [spot.tracker for spot in self.tip_rack.get_all_items()]
    )
    self.backend.drop_tips96.assert_not_called()

  async def test_aspirate96_rolls_back_when_a_later_well_is_empty(self):
    await self.lh.pick_up_tips96(self.tip_rack)
    for well in self.source.get_all_items():
      well.tracker.set_volume(100)
    self.source.get_item(10).tracker.set_volume(0)
    tip_trackers = [self.lh.head96[i].get_tip().tracker for i in range(96)]

    with self.assertRaises(TooLittleLiquidError):
      await self.lh.aspirate96(self.source, volume=50)

    self.assert_no_pending_volume_changes(tip_trackers)
    self.assert_no_pending_volume_changes([well.tracker for well in self.source.get_all_items()])
    self.backend.aspirate96.assert_not_called()

  async def test_dispense96_rolls_back_when_a_later_tip_has_too_little_liquid(self):
    await self.lh.pick_up_tips96(self.tip_rack)
    tip_trackers = [self.lh.head96[i].get_tip().tracker for i in range(96)]
    for tracker in tip_trackers:
      tracker.set_volume(50)
    tip_trackers[10].set_volume(5)

    with self.assertRaises(TooLittleLiquidError):
      await self.lh.dispense96(self.destination, volume=20)

    self.assert_no_pending_volume_changes(tip_trackers)
    self.assert_no_pending_volume_changes(
      [well.tracker for well in self.destination.get_all_items()]
    )
    self.backend.dispense96.assert_not_called()

  async def test_pick_up_tips_rolls_back_when_a_later_channel_has_a_tip(self):
    spare = hamilton_96_tiprack_300uL_filter(name="spare").get_item(0).get_tip()
    self.lh.head[1].add_tip(spare, commit=True)
    spots = [self.tip_rack.get_item("A1"), self.tip_rack.get_item("B1")]

    with self.assertRaises(HasTipError):
      await self.lh.pick_up_tips(spots, use_channels=[0, 1])

    self.assertFalse(self.lh.head[0].has_tip)
    self.assertTrue(self.lh.head[1].has_tip)
    self.assertTrue(spots[0].has_tip())
    self.assert_no_pending_tip_changes(
      [self.lh.head[0], self.lh.head[1], spots[0].tracker, spots[1].tracker]
    )
    self.backend.pick_up_tips.assert_not_called()

  async def test_drop_tips_rolls_back_when_a_later_destination_is_occupied(self):
    await self.lh.pick_up_tips(
      [self.tip_rack.get_item("A1"), self.tip_rack.get_item("B1")], use_channels=[0, 1]
    )
    destinations = [self.tip_rack.get_item("A1"), self.tip_rack.get_item("C1")]

    with self.assertRaises(HasTipError):
      await self.lh.drop_tips(destinations, use_channels=[0, 1])

    self.assertTrue(self.lh.head[0].has_tip)
    self.assertFalse(destinations[0].has_tip())
    self.assert_no_pending_tip_changes(
      [self.lh.head[0], self.lh.head[1]] + [spot.tracker for spot in destinations]
    )
    self.backend.drop_tips.assert_not_called()


class TestLiquidHandlerVolumeTracking(unittest.IsolatedAsyncioTestCase):
  async def asyncSetUp(self):
    self.backend = _create_mock_backend(num_channels=8)
    self.deck = STARLetDeck()
    self.lh = LiquidHandler(backend=self.backend, deck=self.deck)
    self.tip_rack = hamilton_96_tiprack_300uL_filter(name="tip_rack")
    self.deck.assign_child_resource(self.tip_rack, location=Coordinate(0, 0, 0))
    self.plate = cor_96_wellplate_360uL_Fb(name="plate")
    self.deck.assign_child_resource(self.plate, location=Coordinate(100, 100, 0))
    self.single_well_plate = nest_1_troughplate_195000uL_Vb(name="single_well_plate")
    self.deck.assign_child_resource(self.single_well_plate, location=Coordinate(300, 100, 0))
    await self.lh.setup()
    set_volume_tracking(enabled=True)

  async def asyncTearDown(self):
    set_volume_tracking(enabled=False)

  async def test_partial_failure_shared_container(self):
    """Only successful channels contribute to a shared reservoir, in either order."""
    well = self.single_well_plate.get_item(0)
    channels = [1, 3]
    await self.lh.pick_up_tips(self.tip_rack["A1:B1"], use_channels=channels)
    tips = [self.lh.head[c].get_tip().tracker for c in channels]
    for aspirating in (True, False):
      method = self.lh.aspirate if aspirating else self.lh.dispense
      backend = self.backend.aspirate if aspirating else self.backend.dispense
      for failed in channels:
        with self.subTest(aspirating=aspirating, failed=failed):
          well.tracker.set_volume(100)
          for tip in tips:
            tip.set_volume(0 if aspirating else 20)
          backend.side_effect = ChannelizedError(errors={failed: RuntimeError()})
          with self.assertRaises(ChannelizedError):
            await method([well, well], vols=[10, 20], use_channels=channels)
          moved = 20 if failed == 1 else 10
          self.assertEqual(well.tracker.volume, 100 - moved if aspirating else 100 + moved)
          self.assertEqual(sum(t.volume for t in tips), moved if aspirating else 40 - moved)
          for tracker in [well.tracker, *tips]:
            self.assertEqual(tracker.pending_volume, tracker.volume)

  async def test_channel_contexts_are_task_local(self):
    entered, exit_second = asyncio.Event(), asyncio.Event()

    async def overlap():
      with self.lh.use_channels([2]):
        entered.set()
        await exit_second.wait()

    with self.lh.use_channels([1]):
      task = asyncio.create_task(overlap())
      await entered.wait()
      selected = self.lh._default_use_channels
    exit_second.set()
    await task
    self.assertEqual(selected, [1])
    self.assertIsNone(self.lh._default_use_channels)

  async def test_use_tips_preserves_cancellation_until_reconciled(self):
    set_volume_tracking(True)
    self.plate.get_item(0).tracker.set_volume(50)
    self.backend.aspirate.side_effect = asyncio.CancelledError()
    with self.assertRaises(asyncio.CancelledError):
      async with self.lh.use_tips(self.tip_rack["A1"], channels=[2]):
        await self.lh.aspirate(self.plate["A1"], vols=[10])
    self.backend.drop_tips.assert_not_awaited()
    with self.assertRaisesRegex(RuntimeError, "Unknown volume"):
      await self.lh.discard_tips(use_channels=[2], allow_nonzero_volume=True)
    self.lh.head[2].get_tip().tracker.set_volume(0)
    await self.lh.discard_tips(use_channels=[2])
    self.backend.drop_tips.assert_awaited_once()

  async def test_cancelled_rack_drop_requires_confirmation(self):
    set_tip_tracking(True)
    await self.lh.pick_up_tips96(self.tip_rack)
    self.backend.drop_tips96.side_effect = asyncio.CancelledError()
    with self.assertRaises(asyncio.CancelledError):
      await self.lh.drop_tips96(self.tip_rack)
    self.assertTrue(all(t.has_tip for t in self.lh.head96.values()))
    with self.assertRaisesRegex(RuntimeError, "reconcile"):
      await self.lh.drop_tips96(self.tip_rack)
    self.backend.drop_tips96.side_effect = None
    self.lh.confirm_head96_state()
    await self.lh.drop_tips96(self.tip_rack)

  async def test_use_tips_selects_channels(self):
    async with self.lh.use_tips(self.tip_rack["A1"], channels=[2]):
      self.assertEqual(self.lh._default_use_channels, [2])

  async def test_head_file_round_trip(self):
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    with tempfile.TemporaryDirectory() as d:
      self.lh.save_state_to_file(d + "/state.json")
      self.lh.load_state_from_file(d + "/state.json")
    self.assertTrue(self.lh.head[0].has_tip)

  async def test_foreign_well_rejected(self):
    other = TestLiquidHandlerCommands()
    await other.asyncSetUp()
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    other.plate.get_item(0).tracker.set_volume(100)
    with self.assertRaises(ValueError):
      await self.lh.aspirate(other.plate["A1"], vols=[10])
    self.backend.aspirate.assert_not_awaited()

  async def test_transfer_accumulates_target_capacity(self):
    set_volume_tracking(True)
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    source, target = self.plate.get_item(0), self.plate.get_item(1)
    source.tracker.set_volume(100)
    target.tracker.set_volume(target.tracker.max_volume - 15)
    with self.assertRaises(TooLittleVolumeError):
      await self.lh.transfer(source, [target, target], target_vols=[10, 10])
    self.backend.aspirate.assert_not_awaited()

  async def test_cancelled_rack_pickup_blocks_retry(self):
    set_tip_tracking(True)
    self.backend.pick_up_tips96.side_effect = asyncio.CancelledError()
    with self.assertRaises(asyncio.CancelledError):
      await self.lh.pick_up_tips96(self.tip_rack)
    self.assertFalse(any(t.has_tip for t in self.lh.head96.values()))
    self.assertTrue(all(s.has_tip() for s in self.tip_rack.get_all_items()))
    with self.assertRaisesRegex(RuntimeError, "reconcile"):
      await self.lh.pick_up_tips96(self.tip_rack)

  async def test_cancelled_transfer_requires_reconciliation(self):
    """Discard pending changes, propagate cancellation and guard uncertain volumes."""
    well = self.plate.get_item(0)
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    tip = self.lh.head[0].get_tip().tracker
    for aspirating in (True, False):
      with self.subTest(aspirating=aspirating):
        well.tracker.set_volume(100)
        tip.set_volume(10)
        backend = self.backend.aspirate if aspirating else self.backend.dispense
        backend.side_effect = asyncio.CancelledError()
        method = self.lh.aspirate if aspirating else self.lh.dispense
        with self.assertRaises(asyncio.CancelledError):
          await method([well], vols=[5])
        for tracker in (well.tracker, tip):
          self.assertEqual(tracker.pending_volume, tracker.volume)
          with self.assertRaises(RuntimeError):
            tracker.get_used_volume()
          tracker.set_volume(10)
          self.assertEqual(tracker.get_used_volume(), 10)

  async def test_head96_settles_under_starting_policy(self):
    """A settings change on another thread must not strand pending changes."""
    await self.lh.pick_up_tips96(self.tip_rack)
    for well in self.plate.get_all_items():
      well.tracker.set_volume(50)

    async def change_policy(**kwargs):
      await asyncio.to_thread(set_volume_tracking, False)

    self.backend.aspirate96.side_effect = change_policy
    try:
      await self.lh.aspirate96(self.plate, volume=5)
      self.assertEqual(self.plate.get_item(0).tracker.volume, 45)
    finally:
      set_volume_tracking(True)

  async def test_cancelled_head96_requires_reconciliation(self):
    """A cancelled plate operation leaves both tips and wells uncertain."""
    await self.lh.pick_up_tips96(self.tip_rack)
    for aspirating in (True, False):
      with self.subTest(aspirating=aspirating):
        for well in self.plate.get_all_items():
          well.tracker.set_volume(50)
        for channel in self.lh.head96.values():
          channel.get_tip().tracker.set_volume(10)
        backend = self.backend.aspirate96 if aspirating else self.backend.dispense96
        backend.side_effect = asyncio.CancelledError()
        method = self.lh.aspirate96 if aspirating else self.lh.dispense96
        with self.assertRaises(asyncio.CancelledError):
          await method(self.plate, volume=5)
        for tracker in (self.plate.get_item(0).tracker, self.lh.head96[0].get_tip().tracker):
          self.assertEqual(tracker.pending_volume, tracker.volume)
          with self.assertRaises(RuntimeError):
            tracker.get_used_volume()
          state = tracker.serialize()
          tracker.set_volume(0)
          tracker.load_state(state)
          with self.assertRaises(RuntimeError):
            tracker.get_used_volume()

  async def test_dispense_with_volume_tracking(self):
    well = self.plate.get_item("A1")
    await self.lh.pick_up_tips(self.tip_rack["A1"])
    well.tracker.set_volume(10)
    await self.lh.aspirate([well], vols=[10])
    await self.lh.dispense([well], vols=[10])
    self.assertEqual(well.tracker.volume, 10)

  async def test_aspirate_refused_by_one_tracker_leaves_no_channel_queued(self):
    wells = self.plate["A1:D1"]
    for well, volume in zip(wells, [30, 30, 30, 21]):
      well.tracker.set_volume(volume)
    await self.lh.pick_up_tips(self.tip_rack["A1:D1"], use_channels=[0, 1, 2, 3])

    with self.assertRaises(TooLittleLiquidError):
      await self.lh.aspirate(wells, vols=[10, 10, 10, 21.5], use_channels=[0, 1, 2, 3])

    self.assertEqual([w.tracker.get_used_volume() for w in wells], [30, 30, 30, 21])
    self.assertEqual(
      [self.lh.head[c].get_tip().tracker.get_used_volume() for c in range(4)], [0] * 4
    )
    self.backend.aspirate.assert_not_called()

  async def test_dispense_refused_by_one_tracker_leaves_no_channel_queued(self):
    sources, destinations = self.plate["A1:D1"], self.plate["A2:D2"]
    for well in sources:
      well.tracker.set_volume(30)
    destinations[3].tracker.set_volume(355)
    await self.lh.pick_up_tips(self.tip_rack["A1:D1"], use_channels=[0, 1, 2, 3])
    await self.lh.aspirate(sources, vols=[10] * 4, use_channels=[0, 1, 2, 3])

    with self.assertRaises(TooLittleVolumeError):
      await self.lh.dispense(destinations, vols=[10] * 4, use_channels=[0, 1, 2, 3])

    self.assertEqual([w.tracker.get_used_volume() for w in destinations], [0, 0, 0, 355])
    self.assertEqual(
      [self.lh.head[c].get_tip().tracker.get_used_volume() for c in range(4)], [10] * 4
    )
    self.backend.dispense.assert_not_called()

  async def test_mix_volume_tracking(self):
    for i in range(8):
      self.plate.get_item(i).set_volume(55)

    await self.lh.pick_up_tips(self.tip_rack[0:8])
    for _ in range(10):
      await self.lh.aspirate(self.plate[0:8], vols=[45] * 8)
      await self.lh.dispense(self.plate[0:8], vols=[45] * 8)

  async def test_channel_1_liquid_tracking(self):
    self.plate.get_item("A1").tracker.set_volume(10)
    with self.lh.use_channels([1]):
      await self.lh.pick_up_tips(self.tip_rack["A1"])
      await self.lh.aspirate([self.plate.get_item("A1")], vols=[10])
      await self.lh.dispense([self.plate.get_item("A2")], vols=[10])

  async def test_dispense_fails(self):
    well = self.plate.get_item("A1")
    await self.lh.pick_up_tips(self.tip_rack["A1"])

    async def error_func(*args, **kwargs):
      raise ChannelizedError(errors={0: Exception("This is an error")})

    self.backend.dispense = error_func  # type: ignore
    well.tracker.set_volume(200)

    await self.lh.aspirate([well], vols=[200])
    assert self.lh.head[0].get_tip().tracker.get_used_volume() == 200
    with self.assertRaises(ChannelizedError):
      await self.lh.dispense([well], vols=[60])
    # test volume doesn't change on failed dispense
    assert self.lh.head[0].get_tip().tracker.get_used_volume() == 200

  async def test_96_head_volume_tracking_multi_container(self):
    for item in self.plate.get_all_items():
      item.tracker.set_volume(10)
    await self.lh.pick_up_tips96(self.tip_rack)
    await self.lh.aspirate96(self.plate, volume=10)
    for i in range(96):
      self.assertEqual(self.lh.head96[i].get_tip().tracker.get_used_volume(), 10)
      self.plate.get_item(i).tracker.get_used_volume() == 0
    await self.lh.dispense96(self.plate, volume=10)
    for i in range(96):
      self.assertEqual(self.lh.head96[i].get_tip().tracker.get_used_volume(), 0)
      self.plate.get_item(i).tracker.get_used_volume() == 10
    await self.lh.return_tips96()

  async def test_96_head_volume_tracking_single_container(self):
    well = self.single_well_plate.get_item(0)
    well.tracker.set_volume(10 * 96)
    await self.lh.pick_up_tips96(self.tip_rack)

    await self.lh.aspirate96(self.single_well_plate, volume=10)
    assert all(self.lh.head96[i].get_tip().tracker.get_used_volume() == 10 for i in range(96))
    assert all(self.lh.head96[i].get_tip().tracker.volume == 10 for i in range(96))
    assert well.tracker.get_used_volume() == 0

    await self.lh.dispense96(self.single_well_plate, volume=10)
    assert all(self.lh.head96[i].get_tip().tracker.get_used_volume() == 0 for i in range(96))
    assert all(self.lh.head96[i].get_tip().tracker.volume == 0 for i in range(96))
    assert well.tracker.get_used_volume() == 10 * 96

    await self.lh.return_tips96()

  async def test_96_head_volume_tracking_well_list(self):
    plate_384 = Revvity_384_wellplate_28ul_Ub(name="plate_384")
    self.deck.assign_child_resource(plate_384, location=Coordinate(600, 100, 0))
    quadrant_wells = plate_384.get_quadrant("tl")
    for well in quadrant_wells:
      well.tracker.set_volume(10)

    await self.lh.pick_up_tips96(self.tip_rack)
    await self.lh.aspirate96(quadrant_wells, volume=10)
    assert all(self.lh.head96[i].get_tip().tracker.get_used_volume() == 10 for i in range(96))
    assert all(w.tracker.get_used_volume() == 0 for w in quadrant_wells)

    await self.lh.dispense96(quadrant_wells, volume=10)
    assert all(self.lh.head96[i].get_tip().tracker.get_used_volume() == 0 for i in range(96))
    assert all(w.tracker.get_used_volume() == 10 for w in quadrant_wells)
    await self.lh.return_tips96()


class TestLiquidHandlerSerializeState(unittest.IsolatedAsyncioTestCase):
  """Tests for LiquidHandler.serialize_state() and load_state()."""

  async def asyncSetUp(self):
    self.backend = _create_mock_backend(num_channels=8)
    self.deck = STARLetDeck()
    self.lh = LiquidHandler(backend=self.backend, deck=self.deck)
    self.tip_rack = hamilton_96_tiprack_300uL_filter(name="tip_rack")
    self.plate = cor_96_wellplate_360uL_Fb(name="plate")
    self.deck.assign_child_resource(self.tip_rack, location=Coordinate(0, 0, 0))
    self.deck.assign_child_resource(self.plate, location=Coordinate(100, 100, 0))
    await self.lh.setup()

  async def test_serialize_state_after_setup(self):
    state = self.lh.serialize_state()
    self.assertIn("head_state", state)
    self.assertIn("head96_state", state)
    self.assertIn("arm_state", state)

    # 8 channels, all without tips
    self.assertEqual(len(state["head_state"]), 8)
    for channel_state in state["head_state"].values():
      self.assertIsNone(channel_state["tip"])

    # 96 channels for head96
    self.assertEqual(len(state["head96_state"]), 96)

    # 1 arm, no resource picked up
    self.assertEqual(state["arm_state"], {0: None})

  async def test_serialize_state_no_head96(self):
    backend = _create_mock_backend(num_channels=8)
    type(backend).head96_installed = PropertyMock(return_value=False)
    deck = STARLetDeck()
    lh = LiquidHandler(backend=backend, deck=deck)
    await lh.setup()

    state = lh.serialize_state()
    self.assertIsNone(state["head96_state"])

  async def test_serialize_state_no_arms(self):
    backend = _create_mock_backend(num_channels=8)
    type(backend).num_arms = PropertyMock(return_value=0)
    deck = STARLetDeck()
    lh = LiquidHandler(backend=backend, deck=deck)
    await lh.setup()

    state = lh.serialize_state()
    self.assertIsNone(state["arm_state"])

  async def test_serialize_state_with_resource_pickup(self):
    resource = self.plate
    pickup = ResourcePickup(
      resource=resource,
      offset=Coordinate.zero(),
      pickup_distance_from_top=5.0,
      direction=GripDirection.FRONT,
    )
    self.lh._resource_pickup = pickup

    state = self.lh.serialize_state()
    arm_state = state["arm_state"]
    self.assertIsNotNone(arm_state[0])

    serialized_pickup = arm_state[0]
    self.assertEqual(serialized_pickup["type"], "ResourcePickup")
    self.assertEqual(serialized_pickup["pickup_distance_from_top"], 5.0)
    self.assertEqual(serialized_pickup["direction"], "FRONT")
    self.assertIn("resource", serialized_pickup)
    self.assertEqual(serialized_pickup["resource"]["name"], "plate")

  async def test_serialize_state_arm_none_after_drop(self):
    self.lh._resource_pickup = ResourcePickup(
      resource=self.plate,
      offset=Coordinate.zero(),
      pickup_distance_from_top=5.0,
      direction=GripDirection.LEFT,
    )
    self.assertIsNotNone(self.lh.serialize_state()["arm_state"][0])

    self.lh._resource_pickup = None
    self.assertEqual(self.lh.serialize_state()["arm_state"], {0: None})

  async def test_load_state_head(self):
    state = self.lh.serialize_state()
    # Modify a tracker, load old state, verify it's restored
    self.lh.head[0]._tip = hamilton_96_tiprack_300uL_filter(name="tmp").get_item("A1").get_tip()
    self.lh.load_state(state)
    self.assertIsNone(self.lh.head[0]._tip)

  async def test_load_state_backward_compatible(self):
    # Old state format without head96_state or arm_state
    old_state = {"head_state": {c: self.lh.head[c].serialize() for c in self.lh.head}}
    self.lh.load_state(old_state)  # should not raise


class TestNoGoZoneIntegration(unittest.IsolatedAsyncioTestCase):
  """Integration tests for no-go zone channel distribution through LiquidHandler."""

  async def asyncSetUp(self):
    self.backend = _create_mock_backend(num_channels=8)
    self.backend.get_channel_spacings.side_effect = lambda channels: [9.0] * len(channels)
    self.deck = STARLetDeck()
    self.lh = LiquidHandler(backend=self.backend, deck=self.deck)

    # A trough-like container with a center divider
    from pylabrobot.resources.trough import Trough

    self.trough = Trough(
      name="trough",
      size_x=19.0,
      size_y=90.0,
      size_z=65.0,
      max_volume=60_000,
      no_go_zones=[(Coordinate(0, 44, 0), Coordinate(19, 46, 65))],
    )
    self.deck.assign_child_resource(self.trough, location=Coordinate(100, 100, 0))

    self.tip_rack = hamilton_96_tiprack_300uL_filter(name="tip_rack")
    self.deck.assign_child_resource(self.tip_rack, location=Coordinate(0, 0, 0))
    await self.lh.setup()

  async def test_aspirate_2_channels_avoids_no_go_zone(self):
    """2 channels on a trough with a center divider should be placed in separate compartments."""
    t0 = self.tip_rack.get_item("A1").get_tip()
    t1 = self.tip_rack.get_item("B1").get_tip()
    self.lh.update_head_state({0: t0, 1: t1})
    self.trough.tracker.set_volume(50_000)

    await self.lh.aspirate([self.trough] * 2, vols=[100, 100], use_channels=[0, 1])

    ops = self.backend.aspirate.call_args.kwargs["ops"]
    y_offsets = [op.offset.y for op in ops]
    # Both offsets should be non-zero (not centered) and in opposite compartments
    self.assertEqual(len(y_offsets), 2)
    # One positive (back compartment), one negative (front compartment)
    self.assertTrue(y_offsets[0] > 0 and y_offsets[1] < 0, f"offsets: {y_offsets}")
    # Neither should be near the divider (Y=44-46, container center=45, so offset ~0 is bad)
    for y in y_offsets:
      self.assertGreater(abs(y), 5, f"offset {y} too close to divider")

  async def test_single_channel_respects_no_go_zone(self):
    """Single channel on a container with no-go zones should be placed in a safe compartment."""
    t = self.tip_rack.get_item("A1").get_tip()
    self.lh.update_head_state({0: t})
    self.trough.tracker.set_volume(50_000)

    await self.lh.aspirate([self.trough], vols=[100], use_channels=[0])

    ops = self.backend.aspirate.call_args.kwargs["ops"]
    # Single channel should be placed in a compartment, not at container center
    # (container center Y=45 is inside the no-go zone at Y=44-46)
    self.assertNotAlmostEqual(ops[0].offset.y, 0.0)
    # Should be in the back compartment center: (48+88)/2 = 68, offset = 68-45 = 23
    self.assertAlmostEqual(ops[0].offset.y, 23.0)

  async def test_dispense_uses_no_go_zones(self):
    """Dispense should also use no-go zone logic."""
    t0 = self.tip_rack.get_item("A1").get_tip()
    t1 = self.tip_rack.get_item("B1").get_tip()
    self.lh.update_head_state({0: t0, 1: t1})
    t0.tracker.add_liquid(volume=100)
    t1.tracker.add_liquid(volume=100)

    await self.lh.dispense([self.trough] * 2, vols=[100, 100], use_channels=[0, 1])

    ops = self.backend.dispense.call_args.kwargs["ops"]
    y_offsets = [op.offset.y for op in ops]
    self.assertTrue(y_offsets[0] > 0 and y_offsets[1] < 0, f"offsets: {y_offsets}")

  async def test_no_go_zones_skipped_for_custom_spread(self):
    """spread='custom' should bypass no-go zone logic."""
    t0 = self.tip_rack.get_item("A1").get_tip()
    t1 = self.tip_rack.get_item("B1").get_tip()
    self.lh.update_head_state({0: t0, 1: t1})
    self.trough.tracker.set_volume(50_000)

    await self.lh.aspirate([self.trough] * 2, vols=[100, 100], use_channels=[0, 1], spread="custom")

    ops = self.backend.aspirate.call_args.kwargs["ops"]
    # Custom spread: offsets should be zero (user controls positioning)
    for op in ops:
      self.assertAlmostEqual(op.offset.y, 0.0)

  async def test_no_go_zones_tight_vs_wide(self):
    """spread='tight' should pack channels closer than spread='wide' within compartments."""
    tips = [self.tip_rack.get_item(f"{chr(65 + i)}1").get_tip() for i in range(4)]
    self.lh.update_head_state({i: t for i, t in enumerate(tips)})
    self.trough.tracker.set_volume(50_000)
    self.backend.get_channel_spacings.side_effect = lambda channels: [9.0] * len(channels)

    # wide (default): channels spread far apart within each compartment
    await self.lh.aspirate(
      [self.trough] * 4, vols=[100] * 4, use_channels=[0, 1, 2, 3], spread="wide"
    )
    wide_ops = self.backend.aspirate.call_args.kwargs["ops"]
    wide_offsets = sorted([op.offset.y for op in wide_ops])

    self.lh.update_head_state({i: t for i, t in enumerate(tips)})
    self.trough.tracker.set_volume(50_000)

    # tight: channels packed at minimum spacing within each compartment
    await self.lh.aspirate(
      [self.trough] * 4, vols=[100] * 4, use_channels=[0, 1, 2, 3], spread="tight"
    )
    tight_ops = self.backend.aspirate.call_args.kwargs["ops"]
    tight_offsets = sorted([op.offset.y for op in tight_ops])

    # within each compartment, wide channels should be further apart than tight
    wide_gap_lower = abs(wide_offsets[1] - wide_offsets[0])
    tight_gap_lower = abs(tight_offsets[1] - tight_offsets[0])
    self.assertGreater(wide_gap_lower, tight_gap_lower)
