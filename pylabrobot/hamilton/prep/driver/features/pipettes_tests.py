"""PipetteChannel facade + enumeration against the simulator."""

from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
import inspect
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import AsyncMock, patch

import pytest

from pylabrobot.hamilton.liquid_classes import HamiltonLiquidClass
from pylabrobot.hamilton.prep import PrepSimulationDriver
from pylabrobot.hamilton.prep.driver import prep_commands as PrepCmd
from pylabrobot.hamilton.prep.driver.features.pipettes import (
  MAX_CONTAINER_SEGMENTS,
  Pipettes,
  _absolute_z_from_well,
  _get_container_segments,
  _get_profile_drop,
)
from pylabrobot.hamilton.prep.driver.features.pipettes import logger as pipettes_logger
from pylabrobot.hamilton.prep.driver.master import _ResolvedPrepCommand
from pylabrobot.hamilton.prep.driver.simulator import (
  FIRMWARE_TREE_V1_2_2,
  RECORDING_PREP,
  SIMULATED_TADM_PRESSURES,
  SIMULATED_X_AXIS_OFFSET,
  SIMULATED_X_SPEED,
  SIMULATED_Y_DRIVE_OFFSETS,
  SIMULATED_Z_DRIVE_OFFSETS,
  _DeviceRefuses,
  _SimulatedIO,
)
from pylabrobot.hamilton.star.driver.features.pipettes import Pipettes as STARPipettes
from pylabrobot.hamilton.star.liquid_classes.mapping import (
  StandardVolumeFilter_Water_DispenseJet_Empty as _WATER_50,
)
from pylabrobot.hamilton.star.liquid_classes.mapping import get_star_liquid_class
from pylabrobot.hamilton.transport.tcp.commands import HoiEntryError
from pylabrobot.hamilton.transport.tcp.hoi_error import HoiError
from pylabrobot.hamilton.transport.tcp.packets import Address
from pylabrobot.hamilton.transport.tcp.wire_types import HcResultEntry
from pylabrobot.legacy.liquid_handling.errors import ChannelizedError
from pylabrobot.lib.liquid_handling.mix import Mix
from pylabrobot.lib.liquid_handling.pipette_batch_scheduling import ChannelBatch
from pylabrobot.resources import Container, Coordinate, PetriDish, Resource, Well
from pylabrobot.resources.azenta.plates import azenta_96_wellplate_200uL_Vb_4titudeframestar
from pylabrobot.resources.corning.axygen.plates import cor_axy_96_wellplate_500uL_Ub
from pylabrobot.resources.corning.plates import cor_96_wellplate_360uL_Fb
from pylabrobot.resources.errors import (
  HasTipError,
  NoTipError,
  TooLittleVolumeError,
)
from pylabrobot.resources.hamilton import (
  HamiltonTip,
  PrepDeck,
  STARLetDeck,
  hamilton_96_tiprack_10uL_NTR,
  hamilton_96_tiprack_50uL_NTR,
  hamilton_96_tiprack_300uL_NTR,
  hamilton_96_tiprack_1000uL,
  hamilton_tip_50uL,
  hamilton_tip_300uL,
)
from pylabrobot.resources.hamilton.core_gripper_tools import hamilton_core_gripper_tool
from pylabrobot.resources.lid import Lid
from pylabrobot.resources.liquid import Liquid
from pylabrobot.resources.tip_tracking import set_tip_tracking
from pylabrobot.resources.volume_tracker import set_volume_tracking


def _run(coro):
  asyncio.run(coro)


def _record(p: PrepSimulationDriver, only: Any = object, names: bool = False) -> List[Any]:
  """Every command `p` sends from here on (of type `only`, when given), or its name with `names`."""
  sent: List[Any] = []
  send = p.send_command

  async def record(command, *args, **kwargs):
    if isinstance(command, only):
      sent.append(type(command).__name__ if names else command)
    return await send(command, *args, **kwargs)

  p.send_command = record  # type: ignore[method-assign]
  return sent


def _clld_setup(second_session: bool, found: Optional[float]):
  """A simulated Prep whose capacitive seeks find liquid `found` mm above the modelled bottom.

  None finds nothing. Every command is recorded with the link it went on.
  """
  deck = PrepDeck()
  rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
  plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
  p = PrepSimulationDriver(deck=deck)
  if second_session:
    p._second_io = _SimulatedIO(p)
  sent: List[Tuple[str, Any]] = []
  main_send, second_send = p.send_command, p.send_command_on_second_session

  def answer(command: Any) -> PrepCmd.PrepZAxisSeekCapacitiveLld.Response:
    if found is None:
      return PrepCmd.PrepZAxisSeekCapacitiveLld.Response(lld_detected=False, detect_position=0.0)
    # The search ends 1 mm under the modelled cavity bottom.
    return PrepCmd.PrepZAxisSeekCapacitiveLld.Response(
      lld_detected=True, detect_position=command.position + 1.0 + found
    )

  async def on_main(command, *args, **kwargs):
    sent.append(("main", command))
    if isinstance(command, PrepCmd.PrepZAxisSeekCapacitiveLld):
      return answer(command)
    return await main_send(command, *args, **kwargs)

  async def on_second(command, *args, **kwargs):
    sent.append(("second", command))
    if isinstance(command, PrepCmd.PrepZAxisSeekCapacitiveLld):
      return answer(command)
    return await second_send(command, *args, **kwargs)

  p.send_command = on_main  # type: ignore[method-assign]
  p.send_command_on_second_session = on_second  # type: ignore[method-assign]
  return p, rack, plate, sent


def _index(sent: List[Any], command_type: Any) -> int:
  """Where the first command of `command_type` is in `sent`."""
  return next(i for i, c in enumerate(sent) if isinstance(c, command_type))


def _last_before(sent: List[Any], command_type: Any, index: int, dest: Any = None) -> Any:
  """The last command of `command_type` sent before `index`, to `dest` when given."""
  return next(
    c
    for c in reversed(sent[:index])
    if isinstance(c, command_type) and (dest is None or c.dest == dest)
  )


def _last_after(sent: List[Any], command_type: Any, index: int, dest: Any = None) -> Any:
  """The last command of `command_type` sent after `index`, to `dest` when given."""
  return next(
    c
    for c in reversed(sent[index + 1 :])
    if isinstance(c, command_type) and (dest is None or c.dest == dest)
  )


def test_channels_attach_the_bounds_the_device_answers():
  """Each channel carries the Y bounds the simulated device reports for it."""

  async def _t():
    p = PrepSimulationDriver(deck=STARLetDeck())
    await p.setup()
    assert p.pipettes is not None and p.simulated_pipettes is not None
    reported = [c.y_range for c in p.simulated_pipettes.channels]
    attached = [(ch.bounds["y_min"], ch.bounds["y_max"]) for ch in p.pipettes.channels if ch.bounds]
    assert attached == reported
    await p.stop()

  _run(_t())


def test_tip_commands_refuse_a_rack_no_head_can_reach():
  """A rack under a lid is not picked up from, nor dropped into, and nothing is sent."""

  async def _t():
    set_tip_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      spots = [tip_rack.get_item("A1"), tip_rack.get_item("B1")]

      tip_rack.lid = Lid("lid", size_x=127.0, size_y=86.0, size_z=10.0, nesting_z_height=2.0)
      sent = _record(p)
      with pytest.raises(ValueError, match="pick up tips from 'ntr': it is not available"):
        await p.pipettes.pick_up_tips(spots, use_channels=[0, 1])
      assert sent == []

      tip_rack.lid.unassign()
      await p.pipettes.pick_up_tips(spots, use_channels=[0, 1])
      tip_rack.lid = Lid("lid", size_x=127.0, size_y=86.0, size_z=10.0, nesting_z_height=2.0)
      sent.clear()
      with pytest.raises(ValueError, match="drop tips into 'ntr': it is not available"):
        await p.pipettes.drop_tips(spots, use_channels=[0, 1])
      assert sent == []
      await p.stop()
    finally:
      set_tip_tracking(False)

  _run(_t())


def test_channels_tip_and_volume_trackers_follow_pick_up_aspirate_dispense_and_drop():
  """Tips move between their spots and the channels' shafts; wells and tips track the volume moved."""

  async def _t():
    set_tip_tracking(True)
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
      plate = deck[0] = cor_axy_96_wellplate_500uL_Ub("plate")
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      spots = [tip_rack.get_item("A1"), tip_rack.get_item("B1")]
      use = [0, 1]
      src = plate["A1:B1"]
      dst = plate["A7:B7"]
      vols = [20.0] * 2
      for well in src:
        well.tracker.set_volume(100.0)

      await p.pipettes.pick_up_tips(spots, use_channels=use)
      assert all(s.tip is None for s in spots)
      for i in use:
        tip = p.pipettes.get_mounted_tip(i)
        assert tip is not None and tip.parent is p.pipettes.shaft(i)
      await p.pipettes.aspirate(
        src,
        piston_volumes=vols,
        use_channels=use,
        liquid_heights=[1.0] * 2,
      )
      for well in src:
        assert well.tracker.get_used_volume() == pytest.approx(80.0)
      for ch in use:
        tip = p.pipettes.get_mounted_tip(ch)
        assert tip is not None
        assert tip.tracker.get_used_volume() == pytest.approx(20.0)

      await p.pipettes.dispense(
        dst,
        piston_volumes=vols,
        use_channels=use,
      )
      for well in dst:
        assert well.tracker.get_used_volume() == pytest.approx(20.0)
      for ch in use:
        tip = p.pipettes.get_mounted_tip(ch)
        assert tip is not None
        assert tip.tracker.get_used_volume() == pytest.approx(0.0)

      await p.pipettes.drop_tips(spots, use_channels=use)
      assert all(s.tip is not None for s in spots)
      assert all(p.pipettes.get_mounted_tip(i) is None for i in use)
      await p.stop()
    finally:
      set_tip_tracking(False)
      set_volume_tracking(False)

  _run(_t())


def _pick_up_refused_by(front_channel: bool):
  """Pick up with channels 0 and 1; one 0x0F08 entry answers, from the front's node or node 1."""

  async def _t():
    set_tip_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      front = p.pipettes.channels[1].zdrive
      assert front is not None
      node = front.node if front_channel else 0x0001
      answer = p._answer

      async def refuse_pick_up(request, path, method):
        if isinstance(request, PrepCmd.PrepPickUpTips):
          raise _DeviceRefuses(f"0x0001.0x{node:04X}.0x0100:0x01,0x0009,0x0F08")
        return await answer(request, path, method)

      spots = [tip_rack.get_item("A1"), tip_rack.get_item("B1")]
      with patch.object(p, "_answer", refuse_pick_up):
        with pytest.raises(ChannelizedError) as raised:
          await p.pipettes.pick_up_tips(spots, use_channels=[0, 1])
      tips = [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)]
      await p.stop()
      return raised.value, tips
    finally:
      set_tip_tracking(False)

  return asyncio.run(_t())


def test_a_pick_up_files_a_failure_under_the_channel_whose_node_answered():
  """Only the front meets no tip: the rear keeps its tip, and the error names channel 1."""
  error, (rear, front) = _pick_up_refused_by(front_channel=True)
  assert rear is not None and front is None
  assert list(error.errors) == [1]
  assert isinstance(error.errors[1], NoTipError)


def test_a_pick_up_leaves_an_error_from_no_channel_node_where_the_answer_put_it():
  """An entry from a node no channel has is not re-keyed nor turned into a NoTipError."""
  error, _ = _pick_up_refused_by(front_channel=False)
  assert list(error.errors) == [0]
  assert error.errors[0] is error.kwargs["hoi_exceptions"][0]
  assert not isinstance(error.errors[0], NoTipError)


_ASPIRATE_COMMANDS: Tuple[Any, ...] = tuple(Pipettes._ASPIRATE_CMD.values())


def test_aspirate_takes_a_missing_liquid_height_from_the_tracked_volume():
  """No height given: the tip goes to where the tracked volume stands; untracked, it refuses."""

  async def _t():
    set_tip_tracking(True)
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      well = plate.get_item("A1")
      well.tracker.set_volume(100.0)
      await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
      sent = _record(p)
      await p.pipettes.aspirate([well], piston_volumes=[20.0], use_channels=[0])
      entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
      bottom = well.get_location_wrt(deck, "c", "c", "cavity_bottom").z
      height = well.compute_height_from_volume(100.0)
      assert entry.no_lld.z_fluid == pytest.approx(bottom + height, abs=0.01)

      set_volume_tracking(False)
      with pytest.raises(RuntimeError, match="nothing knows where its liquid is"):
        await p.pipettes.aspirate([well], piston_volumes=[20.0], use_channels=[0])
      await p.stop()
    finally:
      set_tip_tracking(False)
      set_volume_tracking(False)

  _run(_t())


def test_aspirate_immerses_the_tip_below_the_surface_given_or_found():
  """The aspirate height drops by the depth, under a height given and under a surface found."""

  async def _t():
    p, rack, plate, sent = _clld_setup(second_session=False, found=4.0)
    await p.setup()
    assert p.pipettes is not None
    well = plate.get_item("A1")
    bottom = well.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z
    await p.pipettes.pick_up_tips([rack.get_item("A1")], use_channels=[0])
    sent.clear()
    await p.pipettes.aspirate(
      [well], piston_volumes=[0.0], use_channels=[0], liquid_heights=[5.0], immersion_depths=[2.0]
    )
    await p.pipettes.aspirate(
      [well],
      piston_volumes=[0.0],
      use_channels=[0],
      lld_mode=Pipettes.LLDMode.CAPACITIVE,
      immersion_depths=[1.5],
    )
    plain, searched = [
      c.aspirate_parameters[0] for _, c in sent if isinstance(c, _ASPIRATE_COMMANDS)
    ]
    assert plain.no_lld.z_fluid == pytest.approx(bottom + 3.0, abs=0.01)
    assert isinstance(searched, PrepCmd.AspirateParametersNoLldAndMonitoring2)
    assert searched.no_lld.z_fluid == pytest.approx(bottom + 2.5, abs=0.01)
    await p.stop()

  _run(_t())


def test_aspirate_takes_volumes_by_a_liquid_class_or_piston_volumes_as_given():
  """One of volumes and piston_volumes; a tip without a class is refused before anything moves."""

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    well = plate.get_item("A1")
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    for kwargs, match in (
      ({}, "not both and not neither"),
      ({"volumes": [5.0], "piston_volumes": [5.0]}, "not both and not neither"),
      (
        {"piston_volumes": [5.0], "hamilton_liquid_classes": [None]},
        "a liquid class would correct them",
      ),
      ({"volumes": [5.0]}, "no liquid class is known for channel 0"),
    ):
      with pytest.raises(ValueError, match=match):
        await p.pipettes.aspirate([well], use_channels=[0], liquid_heights=[2.0], **kwargs)
    sent = _record(p)
    await p.pipettes.aspirate([well], piston_volumes=[5.0], use_channels=[0], liquid_heights=[2.0])
    entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
    assert entry.common.liquid_volume == pytest.approx(5.0)
    await p.stop()

  _run(_t())


@pytest.mark.parametrize("rack", [hamilton_96_tiprack_300uL_NTR, hamilton_96_tiprack_1000uL])
def test_aspirate_and_dispense_take_the_tips_water_class(rack):
  """`volumes` without a class: the tip's water class, jet and blow_out False, as the STAR's."""

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[1] = rack(name="tips", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1"), tip_rack.get_item("B1")], [0, 1])
    tip = p.pipettes.get_mounted_tip(0)
    assert isinstance(tip, HamiltonTip)
    water = get_star_liquid_class(
      tip.maximal_volume, False, True, tip.has_filter, Liquid.WATER, False, False
    )
    assert water is not None
    volumes = [20.0, 100.0]
    sent = _record(p)
    await p.pipettes.aspirate(
      plate["A1:B1"], volumes=volumes, use_channels=[0, 1], liquid_heights=[3.0, 3.0]
    )
    (command,) = [c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)]
    by_channel = {p.pipettes.channel_of(int(e.channel)): e for e in command.aspirate_parameters}
    for channel, volume in zip((0, 1), volumes):
      entry = by_channel[channel]
      assert entry.common.liquid_volume == pytest.approx(
        water.compute_corrected_volume(volume), abs=0.01
      )
      assert entry.common.liquid_speed == pytest.approx(water.aspiration_flow_rate)
      assert entry.common.transport_air_volume == pytest.approx(
        water.aspiration_air_transport_volume
      )
      assert entry.common.z_liquid_exit_speed == pytest.approx(water.aspiration_swap_speed)
      assert entry.common.settling_time == pytest.approx(water.aspiration_settling_time)
      assert entry.aspirate.blowout_volume == pytest.approx(water.aspiration_blow_out_volume)
      assert entry.aspirate.prewet_volume == pytest.approx(water.aspiration_over_aspirate_volume)
    sent.clear()
    await p.pipettes.dispense(plate["C1:D1"], volumes=volumes, use_channels=[0, 1])
    (command,) = [c for c in sent if hasattr(c, "dispense_parameters")]
    by_channel = {p.pipettes.channel_of(int(e.channel)): e for e in command.dispense_parameters}
    for channel, volume in zip((0, 1), volumes):
      entry = by_channel[channel]
      assert entry.common.liquid_volume == pytest.approx(
        water.compute_corrected_volume(volume), abs=0.01
      )
      assert entry.common.liquid_speed == pytest.approx(water.dispense_flow_rate)
      assert entry.common.transport_air_volume == pytest.approx(water.dispense_air_transport_volume)
      assert entry.common.z_liquid_exit_speed == pytest.approx(water.dispense_swap_speed)
      assert entry.common.settling_time == pytest.approx(water.dispense_settling_time)
      assert entry.dispense.stop_back_volume == pytest.approx(water.dispense_stop_back_volume)
    await p.stop()

  _run(_t())


def test_a_driver_given_its_own_table_looks_up_there_once_per_container():
  """`liquid_class_lookup` replaces the STAR's table: its keys, one call per container."""
  fake = HamiltonLiquidClass(
    curve={0.0: 0.0, 100.0: 150.0},
    aspiration_flow_rate=11.0,
    aspiration_mix_flow_rate=12.0,
    aspiration_air_transport_volume=0.5,
    aspiration_blow_out_volume=1.5,
    aspiration_swap_speed=3.0,
    aspiration_settling_time=0.25,
    aspiration_over_aspirate_volume=2.5,
    aspiration_clot_retract_height=0.0,
    dispense_flow_rate=21.0,
    dispense_mode=2.0,
    dispense_mix_flow_rate=22.0,
    dispense_air_transport_volume=0.5,
    dispense_blow_out_volume=0.0,
    dispense_swap_speed=4.0,
    dispense_settling_time=0.75,
    dispense_stop_flow_rate=6.0,
    dispense_stop_back_volume=0.5,
  )
  calls: List[Dict[str, Any]] = []

  def lookup(**keys: Any) -> Optional[HamiltonLiquidClass]:
    calls.append(keys)
    return fake if keys["tip_volume"] == 400.0 else None

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck, liquid_class_lookup=lookup)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1"), tip_rack.get_item("B1")], [0, 1])
    sent = _record(p)
    await p.pipettes.aspirate(
      plate["A1:B1"],
      volumes=[20.0, 40.0],
      use_channels=[0, 1],
      liquid_heights=[3.0, 3.0],
      jet=[True, False],
    )
    assert [(k["tip_volume"], k["jet"], k["blow_out"], k["liquid"]) for k in calls] == [
      (400.0, True, False, Liquid.WATER),
      (400.0, False, False, Liquid.WATER),
    ]
    (command,) = [c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)]
    by_channel = {p.pipettes.channel_of(int(e.channel)): e for e in command.aspirate_parameters}
    assert [by_channel[ch].common.liquid_volume for ch in (0, 1)] == [30.0, 60.0]
    entry = by_channel[0]
    assert entry.common.liquid_speed == pytest.approx(11.0)
    assert entry.aspirate.prewet_volume == pytest.approx(2.5)
    assert entry.aspirate.blowout_volume == pytest.approx(1.5)
    calls.clear()
    await p.pipettes.dispense(plate["C1:D1"], volumes=[20.0, 40.0], use_channels=[0, 1])
    assert len(calls) == 2
    (command,) = [c for c in sent if hasattr(c, "dispense_parameters")]
    entry = next(
      e for e in command.dispense_parameters if p.pipettes.channel_of(int(e.channel)) == 0
    )
    assert entry.common.liquid_volume == pytest.approx(30.0)
    assert entry.common.liquid_speed == pytest.approx(21.0)
    assert entry.dispense.stop_back_volume == pytest.approx(0.5)
    await p.stop()

  _run(_t())


def test_the_trackers_book_the_liquid_not_the_corrected_piston_volume():
  """As the STAR: the class corrects what the piston moves; the wells and tips book the liquid."""

  async def _t():
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      plate.get_item("A1").tracker.set_volume(200.0)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], [0])
      sent = _record(p)
      await p.pipettes.aspirate([plate.get_item("A1")], volumes=[20.0], use_channels=[0])
      (command,) = [c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)]
      assert command.aspirate_parameters[0].common.liquid_volume > 20.5
      tip = p.pipettes.get_mounted_tip(0)
      assert tip is not None and tip.tracker.get_used_volume() == pytest.approx(20.0)
      assert plate.get_item("A1").tracker.get_used_volume() == pytest.approx(180.0)
      await p.pipettes.dispense([plate.get_item("B1")], volumes=[20.0], use_channels=[0])
      assert tip.tracker.get_used_volume() == pytest.approx(0.0)
      assert plate.get_item("B1").tracker.get_used_volume() == pytest.approx(20.0)
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_a_50_uL_tip_has_a_class_only_with_blow_out():
  """The STAR's table has 50 uL water classes only with blow-out: without, refused before sending,
  the refusal naming blow_out=True; with it, `Tip_50ul_Water_DispenseSurface_Empty`."""
  from pylabrobot.hamilton.star.liquid_classes.mapping import (
    Tip_50ul_Water_DispenseSurface_Empty as water,
  )

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1"), tip_rack.get_item("B1")], [0, 1])
    sent = _record(p)
    refusal = "no liquid class is known for channel 0's tip.*blow_out=True, which has one"
    with pytest.raises(ValueError, match=refusal):
      await p.pipettes.aspirate(
        plate["A1:B1"], volumes=[10.0, 10.0], use_channels=[0, 1], liquid_heights=[3.0, 3.0]
      )
    with pytest.raises(ValueError, match=refusal):
      await p.pipettes.dispense(plate["A1:B1"], volumes=[10.0, 10.0], use_channels=[0, 1])
    assert not [c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)]
    assert not [c for c in sent if hasattr(c, "dispense_parameters")]
    await p.pipettes.aspirate(
      plate["A1:B1"],
      volumes=[50.0, 10.0],
      use_channels=[0, 1],
      liquid_heights=[3.0, 3.0],
      blow_out=[True, True],
    )
    (command,) = [c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)]
    by_channel = {p.pipettes.channel_of(int(e.channel)): e for e in command.aspirate_parameters}
    assert by_channel[0].common.liquid_volume == pytest.approx(54.2)
    assert by_channel[0].aspirate.blowout_volume == pytest.approx(water.aspiration_blow_out_volume)
    await p.pipettes.dispense(
      plate["C1:D1"], volumes=[50.0, 10.0], use_channels=[0, 1], blow_out=[True, True]
    )
    (command,) = [c for c in sent if hasattr(c, "dispense_parameters")]
    by_channel = {p.pipettes.channel_of(int(e.channel)): e for e in command.dispense_parameters}
    assert by_channel[0].common.liquid_volume == pytest.approx(54.2)
    assert by_channel[1].common.liquid_volume == pytest.approx(
      round(water.compute_corrected_volume(10.0), 2)
    )
    await p.stop()

  _run(_t())


def test_aspirate_sends_an_explicit_zero_blow_out_and_refuses_a_zero_flow_rate():
  """A given 0.0 blow-out is sent over the class's; a flow rate of 0.0 is refused before sending."""

  from pylabrobot.hamilton.star.liquid_classes.mapping import (
    StandardVolumeFilter_Water_DispenseJet_Empty as water,
  )

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    well = plate.get_item("A1")
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    assert water.aspiration_blow_out_volume > 0
    classes: Dict[str, Any] = {
      "hamilton_liquid_classes": [water],
      "liquid_heights": [2.0],
      "use_channels": [0],
    }
    sent = _record(p)
    await p.pipettes.aspirate([well], volumes=[5.0], blow_out_air_volumes=[0.0], **classes)
    entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
    assert entry.aspirate.blowout_volume == 0.0
    sent.clear()
    with pytest.raises(ValueError, match="flow_rates must be above 0"):
      await p.pipettes.aspirate([well], volumes=[5.0], flow_rates=[0.0], **classes)
    assert not any(isinstance(c, _ASPIRATE_COMMANDS) for c in sent)
    await p.stop()

  _run(_t())


def test_a_tip_holding_liquid_is_dropped_with_a_warning():
  """What a tip still holds is the caller's to decide: it is dropped, and the log says so."""

  async def _t():
    set_tip_tracking(True)
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      well, spot = plate.get_item("A1"), tip_rack.get_item("A1")
      well.tracker.set_volume(100.0)
      await p.pipettes.pick_up_tips([spot], use_channels=[0])
      await p.pipettes.aspirate([well], piston_volumes=[5.0], use_channels=[0])
      with patch.object(pipettes_logger, "warning") as warning:
        await p.pipettes.return_tips()
      assert p.pipettes.get_mounted_tip(0) is None and spot.has_tip()
      assert "with 5.0 uL in it" in warning.call_args.args[0] % warning.call_args.args[1:]
      await p.stop()
    finally:
      set_volume_tracking(False)
      set_tip_tracking(False)

  _run(_t())


def test_a_sorted_tip_returns_to_the_spot_it_was_last_picked_up_from():
  """Moved to another spot, a tip keeps the name of the spot that made it; picked up again by
  another channel, what the first channel remembers of it is out of date."""

  async def _t():
    set_tip_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      source, destination = tip_rack.get_item("A1"), tip_rack.get_item("A2")
      destination.unassign_tip()
      tip = source.tip
      assert tip is not None
      await p.pipettes.pick_up_tips([source], use_channels=[0])
      await p.pipettes.drop_tips([destination], use_channels=[0])
      await p.pipettes.pick_up_tips([destination], use_channels=[1])
      await p.pipettes.return_tips()
      assert tip.parent is destination and source.tip is None
      await p.stop()
    finally:
      set_tip_tracking(False)

  _run(_t())


def test_aspirate_refuses_a_clot_check_until_it_is_verified():
  """0.0 sends the capacitive block as before; any other height is refused before sending."""

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    well = plate.get_item("A1")
    bottom = well.get_location_wrt(deck, "c", "c", "cavity_bottom")
    top = well.get_location_wrt(deck, "c", "c", "t").z
    sent = _record(p)
    await p.pipettes._aspirate_in_one_move(
      [0],
      [bottom + Coordinate(0, 0, 3.0)],
      [top],
      [bottom.z],
      [5.0],
      tube_radii=[3.0],
      lld_mode=Pipettes.LLDMode.CAPACITIVE,
      clot_detection_heights=[0.0],
    )
    c_lld = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0].c_lld
    assert (c_lld.clot_check_enable, c_lld.z_clot_check) == (False, 0.0)
    sent.clear()
    with pytest.raises(ValueError, match="clot detection is not verified"):
      await p.pipettes.aspirate(
        [well],
        piston_volumes=[5.0],
        use_channels=[0],
        liquid_heights=[3.0],
        clot_detection_heights=[1.5],
      )
    # A class's clot height is taken when none is given, and refused the same.
    clotting = copy.copy(_WATER_50)
    clotting.aspiration_clot_retract_height = 1.5
    with pytest.raises(ValueError, match="clot detection is not verified"):
      await p.pipettes.aspirate(
        [well],
        volumes=[5.0],
        hamilton_liquid_classes=[clotting],
        use_channels=[0],
        liquid_heights=[3.0],
      )
    assert not any(isinstance(c, _ASPIRATE_COMMANDS) for c in sent)
    await p.stop()

  _run(_t())


def test_aspirate_refuses_tadm_until_it_is_verified():
  """Limit curve 0 sends the monitoring variant as before; a curve or a storage level is refused."""

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    well = plate.get_item("A1")
    kwargs: Dict[str, Any] = {"piston_volumes": [5.0], "use_channels": [0], "liquid_heights": [5.0]}
    sent = _record(p)
    await p.pipettes.aspirate([well], limit_curve_indices=[0], **kwargs)
    assert any(isinstance(c, PrepCmd.PrepAspirateNoLldMonitoringV2) for c in sent)
    sent.clear()
    with pytest.raises(ValueError, match="TADM is not verified"):
      await p.pipettes.aspirate([well], limit_curve_indices=[1], **kwargs)
    with pytest.raises(ValueError, match="TADM is not verified"):
      await p.pipettes.aspirate([well], tadm_storage_level="all", **kwargs)
    assert not any(isinstance(c, _ASPIRATE_COMMANDS) for c in sent)
    await p.stop()

  _run(_t())


def test_tadm_reads_answer_each_channel():
  """Each channel reads its own Tadm object; the pipettor's TADM data is read by channel enum."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    pressures = [await ch.request_tadm_pressure() for ch in p.pipettes.channels]
    assert pressures == list(SIMULATED_TADM_PRESSURES)
    status = await p.pipettes.channels[1].request_tadm_status()
    assert (status.entries, status.buffer_size, status.sample_rate) == (0, 20000, 10)
    sent = _record(p, PrepCmd.PrepRetrieveTadmData)
    assert await p.pipettes.read_tadm_curve(1) is None
    assert [c.channel for c in sent] == [PrepCmd.ChannelIndex.FrontChannel]
    with pytest.raises(ValueError, match="channel must be between"):
      await p.pipettes.read_tadm_curve(2)
    await p.stop()

  _run(_t())


def test_aspirate_searches_with_the_clld_sensitivity_it_is_given():
  """clld_sensitivity goes to the driver's capacitive search; the draw after it has no LLD."""

  async def _t():
    p, rack, plate, sent = _clld_setup(second_session=False, found=4.0)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips([rack.get_item("A1")], use_channels=[0])
    sent.clear()
    await p.pipettes.aspirate(
      [plate.get_item("A1")],
      piston_volumes=[0.0],
      use_channels=[0],
      lld_mode=Pipettes.LLDMode.CAPACITIVE,
      clld_sensitivity=2,
    )
    (seek,) = [c for _, c in sent if isinstance(c, PrepCmd.PrepZAxisSeekCapacitiveLld)]
    assert seek.sensitivity == 2
    (draw,) = [c for _, c in sent if isinstance(c, _ASPIRATE_COMMANDS)]
    assert isinstance(draw, PrepCmd.PrepAspirateNoLldMonitoringV2)
    await p.stop()

  _run(_t())


def test_channels_sharing_a_container_spread_across_it():
  """Two channels into one dish go either side of its centre, at least their spacing apart."""

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
    dish = PetriDish(name="dish", diameter=77.0, height=30.0, material_z_thickness=2.0)
    deck[6].assign_child_by_anchor(
      dish, parent_anchor=("c", "c", "t"), child_anchor=("c", "c", "b")
    )
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(tip_rack["A1:B1"], use_channels=[0, 1])
    sent = _record(p)
    await p.pipettes.aspirate(
      [dish] * 2, piston_volumes=[5.0] * 2, use_channels=[0, 1], liquid_heights=[5.0] * 2
    )
    rear, front = [e.aspirate.y_position for e in sent[-1].aspirate_parameters]
    centre = dish.get_location_wrt(deck, "c", "c", "c").y
    assert rear - centre == pytest.approx(centre - front, abs=0.01)
    assert rear - front >= 9.0
    await p.stop()

  _run(_t())


def test_aspirate_sends_a_mix_per_container_and_the_default_block_where_none():
  """A `Mix` becomes that channel's mix block; a container without one is sent the default."""

  async def _t():
    deck = PrepDeck()
    tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(tip_rack["A1:B1"], use_channels=[0, 1])
    sent = _record(p)
    await p.pipettes.aspirate(
      plate["A1:B1"],
      piston_volumes=[10.0, 10.0],
      use_channels=[0, 1],
      liquid_heights=[2.0, 2.0],
      pre_mixes=[Mix(volume=30.0, repetitions=3, flow_rate=50.0), None],
      mix_positions_from_liquid_surface=[1.5, 1.5],
    )
    entries = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters
    mixed, plain = entries
    assert (mixed.mix.default_values, mixed.mix.volume, mixed.mix.cycles) == (False, 30.0, 3)
    assert (mixed.mix.speed, mixed.mix.z_offset) == (50.0, 1.5)
    assert plain.mix == PrepCmd.MixParameters.default()

    with pytest.raises(ValueError, match="pre_mixes length"):
      await p.pipettes.aspirate(
        plate["A1:B1"],
        piston_volumes=[10.0, 10.0],
        use_channels=[0, 1],
        liquid_heights=[2.0, 2.0],
        pre_mixes=[None],
      )
    with pytest.raises(ValueError, match="mix_positions_from_liquid_surface length"):
      await p.pipettes.aspirate(
        plate["A1:B1"],
        piston_volumes=[10.0, 10.0],
        use_channels=[0, 1],
        liquid_heights=[2.0, 2.0],
        mix_positions_from_liquid_surface=[1.5],
      )
    await p.stop()

  _run(_t())


def test_default_minimum_traverse_height_is_plrs_then_the_devices_then_the_one_setup_is_given():
  async def _t():
    p = PrepSimulationDriver(deck=STARLetDeck(), default_minimum_traverse_height=160.0)
    assert p.pipettes is not None
    assert p.pipettes.default_minimum_traverse_height == 167.5
    await p.setup()
    assert p.pipettes.default_minimum_traverse_height == 160.0
    await p.stop()
    await p.setup(default_minimum_traverse_height=150.0)
    assert p.pipettes.default_minimum_traverse_height == 150.0
    await p.stop()

  _run(_t())


def test_move_to_location_keeps_each_location_with_its_channel():
  """Locations named out of channel order still go to the channels they were named for."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_location(
      [Coordinate(150.0, 200.0, 160.0), Coordinate(150.0, 250.0, 165.0)], use_channels=[1, 0]
    )
    positions = await p.pipettes.request_locations()
    assert (positions[0].y, positions[0].z) == (250.0, 165.0)
    assert (positions[1].y, positions[1].z) == (200.0, 160.0)
    assert positions[0].x == positions[1].x == 150.0
    await p.stop()

  _run(_t())


@pytest.mark.parametrize(
  "default_x_speed, kwargs, scales",
  [
    (None, {"x_speed_scale": 25, "z_speed": 40.0}, [25, 100]),
    (None, {"x_speed": 150.0}, [25, 100]),
    (None, {}, [53, 100]),
    (60.0, {}, [10, 100]),
  ],
)
def test_move_to_location_sets_an_x_speed_scale_for_the_move_and_puts_it_back(
  default_x_speed, kwargs, scales
):
  """x_speed_scale is sent as given, x_speed in mm/s as the nearest scale, and with neither the
  default_x_speed; the descent takes z_speed in mm/s."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    if default_x_speed is not None:
      p.pipettes.default_x_speed = default_x_speed
    sent = _record(p)
    await p.pipettes.move_to_location(Coordinate(150.0, 360.0, 160.0), use_channels=0, **kwargs)
    move = _index(sent, PrepCmd.PrepMoveToPosition)
    assert [c.value for c in sent if isinstance(c, PrepCmd.PrepSetXSpeedScale)] == scales
    assert _last_before(sent, PrepCmd.PrepSetXSpeedScale, move).value == scales[0]
    descent = _last_after(sent, PrepCmd.PrepMoveZAbsolute, move)
    assert descent.velocity == kwargs.get("z_speed", p.pipettes.default_z_speed)
    await p.stop()

  _run(_t())


@pytest.mark.parametrize(
  "kwargs, refusal",
  [
    ({"x_speed_scale": 0}, "between 1 and 100"),
    ({"x_speed": 150.0, "x_speed_scale": 25}, "not both"),
    ({"x_speed": 500.0}, "between 6.0 and 400.0 mm/s"),
  ],
)
def test_move_to_location_refuses_an_x_speed_it_cannot_send(kwargs, refusal):
  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    with pytest.raises(ValueError, match=refusal):
      await p.pipettes.move_to_location(Coordinate(150.0, 360.0, 160.0), **kwargs)
    await p.stop()

  _run(_t())


def test_y_and_z_moves_send_every_channel_at_the_default_speed():
  """One-axis moves carry each channel's device ChannelIndex, the channels not named where they stand, and the
  default speed."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    before = await p.pipettes.request_locations()
    sent = _record(p)
    await p.pipettes.move_to_y_position(0, 370.0)
    await p.pipettes.move_tool_bottom_to_z_position(1, 150.0)
    y_move = next(c for c in sent if isinstance(c, PrepCmd.PrepMoveYAbsolute))
    z_move = next(c for c in sent if isinstance(c, PrepCmd.PrepMoveZAbsolute))
    rear, front = p.pipettes.channel_enum(0), p.pipettes.channel_enum(1)
    assert [(int(c.channel), c.y_position) for c in y_move.channels] == [
      (rear, 370.0),
      (front, before[1].y),
    ]
    assert y_move.velocity == p.pipettes.default_y_speed
    assert [(int(c.channel), c.z_position) for c in z_move.channels] == [
      (rear, before[0].z),
      (front, 150.0),
    ]
    assert z_move.velocity == p.pipettes.default_z_speed
    after = await p.pipettes.request_locations()
    assert (after[0].x, after[0].y, after[1].z) == (before[0].x, 370.0, 150.0)

    # Positions named out of channel order still go to the channels they were named for.
    await p.pipettes.move_to_y_positions({1: 75.0, 0: 100.0})
    await p.pipettes.move_tool_bottom_to_z_positions({1: 75.0, 0: 50.0})
    after = await p.pipettes.request_locations()
    assert [(at.y, at.z) for at in after] == [(100.0, 50.0), (75.0, 75.0)]
    with pytest.raises(ValueError, match="no channel 2 on this Prep"):
      await p.pipettes.move_to_y_positions({2: 50.0})
    with pytest.raises(ValueError, match="out of range"):
      await p.pipettes.move_tool_bottom_to_z_positions({2: 50.0})
    await p.stop()

  _run(_t())


def test_y_and_z_moves_send_the_speed_they_are_given():
  """A speed named on any of the four Y and Z moves is the velocity sent; one not above 0 is refused unsent."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    sent = _record(p)
    await p.pipettes.move_to_y_positions({0: 370.0, 1: 350.0}, speed=50.0)
    await p.pipettes.move_to_y_position(1, 340.0, speed=60.0)
    await p.pipettes.move_tool_bottom_to_z_positions({0: 150.0, 1: 140.0}, speed=30.0)
    await p.pipettes.move_tool_bottom_to_z_position(0, 160.0, speed=40.0)
    moves = [
      c for c in sent if isinstance(c, (PrepCmd.PrepMoveYAbsolute, PrepCmd.PrepMoveZAbsolute))
    ]
    assert [(type(c).__name__, c.velocity) for c in moves] == [
      ("PrepMoveYAbsolute", 50.0),
      ("PrepMoveYAbsolute", 60.0),
      ("PrepMoveZAbsolute", 30.0),
      ("PrepMoveZAbsolute", 40.0),
    ]
    sent.clear()
    for refused in (
      lambda: p.pipettes.move_to_y_positions({0: 370.0}, speed=0),
      lambda: p.pipettes.move_to_y_position(0, 370.0, speed=-5.0),
    ):
      with pytest.raises(ValueError, match="speed must be above 0 mm/s"):
        await refused()
    # Z: within the speeds the drive has been sent at and runs.
    for refused in (
      lambda: p.pipettes.move_tool_bottom_to_z_positions({0: 150.0}, speed=0),
      lambda: p.pipettes.move_tool_bottom_to_z_position(0, 150.0, speed=9.9),
      lambda: p.pipettes.move_tool_bottom_to_z_position(0, 150.0, speed=142.1),
    ):
      with pytest.raises(ValueError, match="speed must be between 10.0 and 142.0 mm/s"):
        await refused()
    assert sent == []
    await p.stop()

  _run(_t())


def test_z_moves_hold_the_acceleration_for_the_move_and_put_it_back():
  """Each Z drive moves at the given acceleration and is restored after, even when the move fails.

  With none given nothing is set; one not above 0 is refused unsent.
  """

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    drives = (await p.request_channel_drives()).zdrive_addrs
    fail_moves = False
    sent: list = []
    send = p.send_command

    async def record(command, *args, **kwargs):
      sent.append(command)
      if fail_moves and isinstance(command, PrepCmd.PrepMoveZAbsolute):
        raise RuntimeError("stuck")
      return await send(command, *args, **kwargs)

    p.send_command = record  # type: ignore[method-assign]
    await p.pipettes.move_tool_bottom_to_z_positions({0: 150.0, 1: 140.0}, acceleration=400.0)
    move = _index(sent, PrepCmd.PrepMoveZAbsolute)
    for drive in drives:
      assert _last_before(sent, PrepCmd.PrepZDriveSetAcceleration, move, drive).value == 400.0
      assert _last_after(sent, PrepCmd.PrepZDriveSetAcceleration, move, drive).value == 800.0

    sent.clear()
    await p.pipettes.move_tool_bottom_to_z_position(0, 160.0)
    assert not any(isinstance(c, PrepCmd.PrepZDriveSetAcceleration) for c in sent)

    sent.clear()
    fail_moves = True
    with pytest.raises(RuntimeError, match="stuck"):
      await p.pipettes.move_tool_bottom_to_z_position(1, 150.0, acceleration=300.0)
    fail_moves = False
    move = _index(sent, PrepCmd.PrepMoveZAbsolute)
    for drive in drives:
      assert _last_before(sent, PrepCmd.PrepZDriveSetAcceleration, move, drive).value == 300.0
      assert _last_after(sent, PrepCmd.PrepZDriveSetAcceleration, move, drive).value == 800.0

    sent.clear()
    for refused in (
      lambda: p.pipettes.move_tool_bottom_to_z_positions({0: 150.0}, acceleration=0),
      lambda: p.pipettes.move_tool_bottom_to_z_position(0, 150.0, acceleration=-100.0),
    ):
      with pytest.raises(ValueError, match="acceleration must be above 0 mm/s2"):
        await refused()
    assert not any(
      isinstance(c, (PrepCmd.PrepZDriveSetAcceleration, PrepCmd.PrepMoveZAbsolute)) for c in sent
    )
    await p.stop()

  _run(_t())


def test_probe_y_using_clld_searches_with_the_channels_own_y_axis():
  """The channel's Y axis is sent the end of the search in its drive frame; nothing detected is None."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    assert [(c.yaxis, c.ydrive) for c in p.pipettes.channels] == [
      (Address(1, node, 259), Address(1, node, 515)) for node in (236, 238)
    ]
    await p.pipettes.move_to_y_positions({0: 300.0, 1: 200.0})
    sent = _record(p)
    found = await p.pipettes.probe_y_using_clld(
      1, "forward", search_end_position=150.0, search_speed=5.0, allow_without_tip=True
    )
    assert found is None
    seek = next(c for c in sent if isinstance(c, PrepCmd.PrepYAxisSeekCapacitiveLld))
    assert seek.dest == p.pipettes.channels[1].yaxis
    assert seek.position == pytest.approx(150.0 + SIMULATED_Y_DRIVE_OFFSETS[1])
    assert (seek.velocity, seek.detect_mode, seek.sensitivity) == (
      5.0,
      2,
      p.pipettes.default_clld_sensitivity,
    )
    assert (await p.pipettes.request_locations())[1].y == pytest.approx(150.0)
    await p.stop()

  _run(_t())


def test_probe_y_using_clld_refuses_searches_it_cannot_make():
  """Out of range, into a neighbour, backwards, or without speed: refused before anything is sent."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 300.0, 1: 200.0})
    sent = _record(p, names=True)
    probe = functools.partial(p.pipettes.probe_y_using_clld, allow_without_tip=True)
    for call, message in (
      (
        lambda: probe(1, "backward", search_end_position=380.0),  # past its own window
        "outside the range channel 1 may reach",
      ),
      (lambda: probe(1, "backward", search_end_position=150.0), "cannot end at"),
      (lambda: probe(1, "sideways"), "direction"),  # type: ignore[arg-type]
      (lambda: probe(1, "forward", search_speed=0), "search_speed must be above 0"),
      (lambda: probe(2, "forward"), "channel_idx must be between"),
    ):
      with pytest.raises(ValueError, match=message):
        await call()
    assert not {"PrepYAxisSeekCapacitiveLld", "PrepMoveYAbsolute"} & set(sent)
    await p.stop()

  _run(_t())


def test_probe_x_using_clld_steps_the_arm_with_detection_on_and_puts_everything_back():
  """The arm steps 0.1 mm at a time at the probe speed with detection on; speed restored after."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    channel = p.pipettes.channels[1]
    assert (channel.calibration, channel.clld) == (Address(1, 238, 512), Address(1, 238, 261))
    here = (await p.pipettes.request_locations())[1].x
    sent = _record(p)
    # The device's search, not the simulator's lookup.
    p.pipettes._search_x_using_clld = functools.partial(  # type: ignore[method-assign]
      Pipettes._search_x_using_clld, p.pipettes
    )
    found = await p.pipettes.probe_x_using_clld(
      1, "left", search_end_position=here - 0.5, allow_without_tip=True
    )
    assert found is None
    steps = [i for i, c in enumerate(sent) if isinstance(c, PrepCmd.PrepXAxisMoveAbsolute)]
    start = _index(sent, PrepCmd.PrepChannelStartCLldDetection)
    stop = _index(sent, PrepCmd.PrepChannelStopCLldDetection)
    assert start < steps[0] and steps[-1] < stop
    assert [sent[i].position for i in steps] == pytest.approx(
      [here - 0.1 * i - SIMULATED_X_AXIS_OFFSET for i in range(1, 6)]
    )
    assert (sent[start].dest, sent[start].detect_mode, sent[start].sensitivity) == (
      channel.calibration,
      2,
      p.pipettes.default_clld_sensitivity,
    )
    assert sent[stop].dest == channel.calibration
    assert _last_before(sent, PrepCmd.PrepXAxisSetVelocity, steps[0]).value == 5.0
    assert _last_after(sent, PrepCmd.PrepXAxisSetVelocity, steps[-1]).value == SIMULATED_X_SPEED
    assert await p.x_arm.request_position() == pytest.approx(here - 0.5)
    await p.stop()

  _run(_t())


def test_probe_x_using_clld_refuses_searches_it_cannot_make():
  """Unknown direction, no speed, backwards, or no such channel: refused before anything moves."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    here = (await p.pipettes.request_locations())[1].x
    sent = _record(p, names=True)
    probe = functools.partial(p.pipettes.probe_x_using_clld, allow_without_tip=True)
    for call, message in (
      (lambda: probe(1, "up"), "direction"),  # type: ignore[arg-type]
      (lambda: probe(1, "left", search_end_position=here + 1.0), "cannot end at"),
      (lambda: probe(2, "left"), "channel_idx must be between"),
    ):
      with pytest.raises(ValueError, match=message):
        await call()
    assert not {
      "PrepChannelStartCLldDetection",
      "PrepXAxisMoveAbsolute",
      "PrepXAxisSetVelocity",
    } & set(sent)
    await p.stop()

  _run(_t())


def _deck_with_block(x: float, y: float, size_x: float = 10.0, size_y: float = 10.0) -> PrepDeck:
  """A Prep deck with a 60 mm tall block at (x, y, 0)."""
  deck = PrepDeck()
  deck.assign_child_resource(
    Resource("block", size_x=size_x, size_y=size_y, size_z=60.0), location=Coordinate(x, y, 0.0)
  )
  return deck


def test_simulated_y_probe_stops_at_the_first_resource_in_the_way():
  """The Y probe stops where the lowered channel meets a resource, and returns its face."""

  async def _t():
    p = PrepSimulationDriver(deck=_deck_with_block(285.0, 290.0))
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 340.0, 1: 320.0})
    await p.pipettes.move_tool_bottom_to_z_positions({1: 50.0})
    surface = await p.pipettes.probe_y_using_clld(
      1, "forward", search_end_position=290.0, allow_without_tip=True
    )
    assert surface == pytest.approx(300.0)
    assert (await p.pipettes.request_locations())[1].y == pytest.approx(305.5)
    # Raised above the block, the channel passes over it. The deck's own waste block is 75 mm
    # tall, so clearing it takes more than the test block's 60.
    await p.pipettes.move_tool_bottom_to_z_positions({1: 80.0})
    await p.pipettes.move_to_y_positions({1: 320.0})
    found = await p.pipettes.probe_y_using_clld(
      1, "forward", search_end_position=290.0, allow_without_tip=True
    )
    assert found is None
    # With a tip mounted, the surface is half the tip bottom beyond where the channel met the block.
    presence = AsyncMock(return_value=[False, True])
    p.pipettes.sense_tip_presence = presence  # type: ignore[method-assign]
    await p.pipettes.move_tool_bottom_to_z_positions({1: 50.0})
    await p.pipettes.move_to_y_positions({1: 320.0})
    surface = await p.pipettes.probe_y_using_clld(1, "forward", search_end_position=290.0)
    assert surface == pytest.approx(303.5 - 0.6)
    await p.stop()

  _run(_t())


def test_simulated_y_probe_backward_uses_the_stop_disc_diameter_it_is_given():
  """Probing backward, the surface is half the stop disc beyond where the channel met it."""

  async def _t():
    p = PrepSimulationDriver(deck=_deck_with_block(285.0, 350.0))
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 320.0, 1: 300.0})
    await p.pipettes.move_tool_bottom_to_z_positions({0: 50.0})
    surface = await p.pipettes.probe_y_using_clld(
      0, "backward", search_end_position=370.0, allow_without_tip=True
    )
    assert surface == pytest.approx(350.0)
    assert (await p.pipettes.request_locations())[0].y == pytest.approx(346.5 - 2.0)
    await p.pipettes.move_to_y_positions({0: 320.0})
    surface = await p.pipettes.probe_y_using_clld(
      0, "backward", search_end_position=370.0, stop_disc_diameter=2.0, allow_without_tip=True
    )
    assert surface == pytest.approx(346.5 + 1.0)
    await p.stop()

  _run(_t())


def test_simulated_x_probe_stops_the_arm_at_the_first_resource_in_the_way():
  """The X probe looks the search up in the model and moves the arm once, to the resource's face."""

  async def _t():
    p = PrepSimulationDriver(deck=_deck_with_block(270.0, 295.0, size_x=14.0))
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    await p.pipettes.move_to_y_positions({0: 340.0, 1: 300.0})
    await p.pipettes.move_tool_bottom_to_z_positions({1: 50.0})
    sent = _record(p)
    surface = await p.pipettes.probe_x_using_clld(
      1, "left", search_end_position=275.0, allow_without_tip=True
    )
    assert surface == pytest.approx(284.0)
    # One move to where the channel meets the block, and the back-off; in the axis frame.
    moves = [c.position for c in sent if isinstance(c, PrepCmd.PrepXAxisMoveAbsolute)]
    assert moves == pytest.approx(
      [287.5 - SIMULATED_X_AXIS_OFFSET, 289.5 - SIMULATED_X_AXIS_OFFSET]
    )
    assert not any(isinstance(c, PrepCmd.PrepCLldGetStatus) for c in sent)
    assert await p.x_arm.request_position() == pytest.approx(287.5 + 2.0)
    await p.stop()

  _run(_t())


@pytest.mark.parametrize("probe", ["probe_z_using_clld", "probe_z_using_ztouch"])
def test_simulated_z_probe_detects_the_top_of_a_resource_below(probe):
  """A Z probe over a resource detects its top; the channel is left 2 mm above it."""

  async def _t():
    p = PrepSimulationDriver(deck=_deck_with_block(285.0, 295.0))
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 340.0, 1: 300.0})
    found = await getattr(p.pipettes, probe)(
      1, search_start_position=160.0, search_end_position=20.0, allow_without_tip=True
    )
    assert found == pytest.approx(60.0)
    assert (await p.pipettes.request_locations())[1].z == pytest.approx(62.0)
    await p.stop()

  _run(_t())


def test_probe_z_using_clld_leaves_the_channel_where_it_detected():
  """With no post-detection distance the seek is the only move, and it ends at the surface."""

  async def _t():
    p = PrepSimulationDriver(deck=_deck_with_block(285.0, 295.0))
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 340.0, 1: 300.0})
    sent = _record(p)
    found = await p.pipettes.probe_z_using_clld(
      1,
      search_start_position=160.0,
      search_end_position=20.0,
      allow_without_tip=True,
      post_detection_distance=0,
    )
    assert found == pytest.approx(60.0)
    assert (await p.pipettes.request_locations())[1].z == pytest.approx(60.0)
    assert not {"PrepMoveZAbsolute", "PrepMoveToPosition"} & {type(c).__name__ for c in sent}
    await p.stop()

  _run(_t())


def test_probe_z_using_ztouch_seeks_with_the_channels_own_z_axis():
  """The channel's Z axis is sent start, floor and final height in its drive frame; nothing met is None."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    assert [(c.zaxis, c.zdrive) for c in p.pipettes.channels] == [
      (Address(1, node, 260), Address(1, node, 516)) for node in (236, 238)
    ]
    await p.x_arm.move_to_x_position(100.0)
    await p.pipettes.move_to_y_positions({0: 300.0, 1: 100.0})
    sent = _record(p)
    found = await p.pipettes.probe_z_using_ztouch(
      1,
      search_start_position=160.0,
      search_speed=5.0,
      search_end_position=100.0,
      allow_without_tip=True,
    )
    assert found is None
    seek = next(c for c in sent if isinstance(c, PrepCmd.PrepZAxisSeekObstacle))
    offset = SIMULATED_Z_DRIVE_OFFSETS[1]
    assert seek.dest == p.pipettes.channels[1].zaxis
    assert (seek.start_position, seek.end_position, seek.final_position, seek.velocity) == (
      pytest.approx((160.0 + offset, 100.0 + offset, 160.0 + offset, 5.0))
    )
    assert (await p.pipettes.request_locations())[1].z == pytest.approx(160.0)
    await p.stop()

  _run(_t())


def test_probe_z_using_ztouch_seeks_the_tip_bottom_and_can_end_at_z_safety():
  """Heights are of the tip bottom, by the held tip's length or `tip_len`; all channels to Z safety after."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    await p.x_arm.move_to_x_position(100.0)
    await p.pipettes.move_to_y_positions({0: 300.0, 1: 100.0})
    shaft = p.pipettes.shaft(1)
    assert shaft is not None
    shaft.mount_tip(hamilton_tip_300uL(name="tip"))
    assert await p.pipettes.request_held_tip_length() == pytest.approx(51.9)
    here = (await p.pipettes.request_locations())[1].z
    drive = await p.pipettes.channels[1]._request_z_drive_position()
    assert await p.pipettes.channels[1].request_z_drive_position() == round(drive, 2)
    sent = _record(p)
    probe = functools.partial(
      p.pipettes.probe_z_using_ztouch,
      1,
      search_start_position=100.0,
      search_end_position=70.0,  # above the spot below it, so the seek touches nothing
    )
    assert await probe() is None
    assert await probe(tip_len=70.0, move_to_safe_z_position_after=True) is None
    seeks = [c for c in sent if isinstance(c, PrepCmd.PrepZAxisSeekObstacle)]
    stop_disc_offset = drive - (here + 51.9)
    assert seeks[0].start_position == pytest.approx(100.0 + 51.9 + stop_disc_offset)
    assert seeks[1].start_position == pytest.approx(100.0 + 62.0 + stop_disc_offset)
    assert _index(sent[sent.index(seeks[1]) :], PrepCmd.PrepMoveZUpToSafe) > 0
    with pytest.raises(ValueError, match="tip_len must be between 20 and 120"):
      await probe(tip_len=10.0)
    await p.stop()

  _run(_t())


def test_probes_take_move_channels_to_safe_pos_after_deprecated():
  """The old flag name still raises the channels to Z safety, with a DeprecationWarning."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    await p.x_arm.move_to_x_position(100.0)
    await p.pipettes.move_to_y_positions({0: 300.0, 1: 100.0})
    sent = _record(p)
    with pytest.warns(DeprecationWarning, match="move_to_safe_z_position_after"):
      await p.pipettes.probe_z_using_ztouch(
        1,
        search_start_position=160.0,
        search_end_position=100.0,
        allow_without_tip=True,
        move_channels_to_safe_pos_after=True,
      )
    seek = _index(sent, PrepCmd.PrepZAxisSeekObstacle)
    assert _index(sent[seek:], PrepCmd.PrepMoveZUpToSafe) > 0
    await p.stop()

  _run(_t())


def test_probe_z_using_ztouch_holds_the_push_force_for_the_seek_and_puts_it_back():
  """push_force_pwm is set before the seek and restored after; below 40 the drive cannot lift, so it is refused."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    await p.x_arm.move_to_x_position(100.0)
    await p.pipettes.move_to_y_positions({0: 300.0, 1: 100.0})
    sent = _record(p)
    await p.pipettes.probe_z_using_ztouch(
      1,
      search_start_position=160.0,
      search_end_position=100.0,
      allow_without_tip=True,
      push_force_pwm=40,
    )
    seek = _index(sent, PrepCmd.PrepZAxisSeekObstacle)
    held = _last_before(sent, PrepCmd.PrepZDriveSetPwm, seek)
    put_back = _last_after(sent, PrepCmd.PrepZDriveSetPwm, seek)
    assert (held.value, held.dest) == (40, p.pipettes.channels[1].zdrive)
    assert put_back.value == 125
    with pytest.raises(ValueError, match="push_force_pwm must be between 40 and 125"):
      await p.pipettes.probe_z_using_ztouch(1, allow_without_tip=True, push_force_pwm=30)
    await p.stop()

  _run(_t())


def test_probe_z_using_ztouch_reads_an_untouched_search_as_nothing():
  """The firmware answers the end of an untouched search as a detection; that comes back as None."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    await p.x_arm.move_to_x_position(100.0)
    await p.pipettes.move_to_y_positions({0: 300.0, 1: 100.0})
    offset = SIMULATED_Z_DRIVE_OFFSETS[1]
    at_the_end = PrepCmd.PrepZAxisSeekObstacle.Response(
      obstacle_detected=True, position=100.0 - 0.9 + offset
    )
    p.pipettes._unchecked_fw_z_axis_seek_obstacle = AsyncMock(return_value=at_the_end)  # type: ignore[method-assign]
    found = await p.pipettes.probe_z_using_ztouch(
      1, search_start_position=160.0, search_end_position=100.0, allow_without_tip=True
    )
    assert found is None
    # A surface well above the end is a real detection.
    at_a_surface = PrepCmd.PrepZAxisSeekObstacle.Response(
      obstacle_detected=True, position=120.0 + offset
    )
    p.pipettes._unchecked_fw_z_axis_seek_obstacle = AsyncMock(return_value=at_a_surface)  # type: ignore[method-assign]
    found = await p.pipettes.probe_z_using_ztouch(
      1, search_start_position=160.0, search_end_position=100.0, allow_without_tip=True
    )
    assert found == pytest.approx(120.0)
    await p.stop()

  _run(_t())


def test_probe_z_using_ztouch_refuses_seeks_it_cannot_make():
  """No speed, the floor above the start, or outside the Z range: refused before anything is sent."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    sent = _record(p, names=True)
    probe = functools.partial(p.pipettes.probe_z_using_ztouch, 1, allow_without_tip=True)
    for kwargs, message in (
      ({"search_speed": 0}, "search_speed must be above 0"),
      ({"search_start_position": 100.0, "search_end_position": 120.0}, "must be below"),
      ({"search_end_position": 5.0}, "outside channel 1 range"),
    ):
      with pytest.raises(ValueError, match=message):
        await probe(**kwargs)
    with pytest.raises(ValueError, match="channel_idx must be between"):
      await p.pipettes.probe_z_using_ztouch(2, allow_without_tip=True)
    assert "PrepZAxisSeekObstacle" not in sent
    await p.stop()

  _run(_t())


def test_probes_check_the_tip_before_anything_else():
  """Without allow_without_tip, a probe needs a tip and refuses before moving otherwise."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    sent = _record(p, names=True)
    with pytest.raises(RuntimeError, match="no tip on channel 1"):
      await p.pipettes.probe_y_using_clld(1, "forward", search_end_position=150.0)
    with pytest.raises(RuntimeError, match="no tip on channel 1"):
      await p.pipettes.probe_x_using_clld(1, "left")
    with pytest.raises(RuntimeError, match="no tip on channel 1"):
      await p.pipettes.probe_z_using_clld(1, search_start_position=160.0, search_end_position=100.0)
    with pytest.raises(RuntimeError, match="no tip on channel 1"):
      await p.pipettes.probe_z_using_ztouch(
        1, search_start_position=160.0, search_end_position=100.0
      )
    assert not {
      "PrepYAxisSeekCapacitiveLld",
      "PrepXAxisMoveAbsolute",
      "PrepZSeekLldPosition",
      "PrepZAxisSeekObstacle",
      "PrepMoveYAbsolute",
    } & set(sent)
    await p.stop()

  _run(_t())


def test_probe_z_using_clld_seeks_where_the_channel_stands():
  """The seek is sent where the channel stands, every argument written out; a miss is raised back."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    before = (await p.pipettes.request_locations())[1]
    sent = _record(p)
    found = await p.pipettes.probe_z_using_clld(
      1, search_start_position=160.0, search_end_position=100.0, allow_without_tip=True
    )
    assert found is None  # nothing on the deck under the channel
    seeks = [c for c in sent if type(c).__name__ == "PrepZSeekLldPosition"]
    assert len(seeks) == 1
    seek = seeks[0].seek_parameters[0]
    assert int(seek.channel) == int(PrepCmd.ChannelIndex.FrontChannel)
    assert (seek.seek_position_x, seek.seek_position_y) == pytest.approx(
      (before.x, before.y), abs=1e-3
    )
    assert (seek.seek_height, seek.min_seek_height, seek.final_position_z) == (160.0, 100.0, 100.0)
    assert (seek.seek_velocity_z, seek.lld_sensitivity, seek.detect_mode) == (10.0, 3, 0)
    after = (await p.pipettes.request_locations())[1]
    assert (after.x, after.y, after.z) == pytest.approx((before.x, before.y, 160.0), abs=1e-3)
    await p.stop()

  _run(_t())


def test_probe_z_using_clld_refuses_before_sending():
  """A floor above the start, a height out of reach or an unknown channel is refused."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    p.pipettes.configuration.channels[0].z_range = (18.0, 167.5)
    with pytest.raises(ValueError, match="above search_start_position"):
      await p.pipettes.probe_z_using_clld(
        0, search_start_position=120.0, search_end_position=130.0, allow_without_tip=True
      )
    with pytest.raises(ValueError, match="search_end_position=10.0 outside channel 0"):
      await p.pipettes.probe_z_using_clld(
        0, search_start_position=160.0, search_end_position=10.0, allow_without_tip=True
      )
    with pytest.raises(ValueError, match="channel_idx must be between"):
      await p.pipettes.probe_z_using_clld(
        5, search_start_position=160.0, search_end_position=100.0, allow_without_tip=True
      )
    await p.stop()

  _run(_t())


def test_x_arm_move_sets_speed_and_acceleration_for_the_axis_move_and_puts_them_back():
  """The X axis move runs at the given (or default) speed and acceleration, restored afterwards."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.x_arm is not None and p.pipettes is not None
    await p.pipettes.move_to_safe_z()
    sent = _record(p)
    await p.x_arm.move_to_x_position(200.0)
    move = _index(sent, PrepCmd.PrepXAxisMoveAbsolute)
    assert sent[move].position == pytest.approx(200.0 - SIMULATED_X_AXIS_OFFSET, abs=1e-3)
    assert _last_before(sent, PrepCmd.PrepXAxisSetVelocity, move).value == 240.0
    assert _last_before(sent, PrepCmd.PrepXAxisSetAcceleration, move).value == 1800.0
    assert _last_after(sent, PrepCmd.PrepXAxisSetVelocity, move).value == 400.0
    assert _last_after(sent, PrepCmd.PrepXAxisSetAcceleration, move).value == 2250.0
    assert await p.x_arm.request_position() == 200.0

    sent.clear()
    await p.x_arm.move_to_x_position(150.0, speed=100.0, acceleration=500.0)
    move = _index(sent, PrepCmd.PrepXAxisMoveAbsolute)
    assert _last_before(sent, PrepCmd.PrepXAxisSetVelocity, move).value == 100.0
    assert _last_before(sent, PrepCmd.PrepXAxisSetAcceleration, move).value == 500.0
    await p.stop()

  _run(_t())


def test_x_arm_move_raises_lowered_channels_up_to_the_height_it_is_given():
  """The arm travels at the traverse height; a height of 0 raises nothing."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.x_arm is not None and p.pipettes is not None
    traverse = p.pipettes.default_minimum_traverse_height

    await p.pipettes.move_to_location(Coordinate(150.0, 200.0, 100.0), use_channels=1)
    await p.x_arm.move_to_x_position(200.0)
    assert await p.x_arm.request_position() == 200.0
    assert [at.z for at in await p.pipettes.request_locations()] == [traverse, traverse]

    await p.pipettes.move_to_location(Coordinate(200.0, 200.0, 100.0), use_channels=1)
    z_before = [at.z for at in await p.pipettes.request_locations()]
    await p.x_arm.move_to_x_position(180.0, minimum_traverse_height_start=0)
    assert [at.z for at in await p.pipettes.request_locations()] == z_before

    with pytest.raises(ValueError, match="speed must be above 0"):
      await p.x_arm.move_to_x_position(200.0, speed=500.0)
    await p.stop()

  _run(_t())


def test_x_arm_move_raises_a_channel_only_as_high_as_what_it_carries_allows():
  """A channel carrying something travels at its own ceiling, not at the traverse height."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.x_arm is not None and p.pipettes is not None
    traverse = p.pipettes.default_minimum_traverse_height
    # What the device answers for a channel holding the 51.9 mm teaching needle.
    p.pipettes.configuration.channels[1].z_range = (-33.9, 115.6)

    await p.pipettes.move_to_location(Coordinate(150.0, 200.0, 100.0), use_channels=1)
    await p.x_arm.move_to_x_position(200.0)
    assert [at.z for at in await p.pipettes.request_locations()] == [traverse, 115.6]
    await p.stop()

  _run(_t())


def test_x_arm_probe_home_flag_seeks_at_the_given_speed_and_returns_the_deck_frame():
  """The seek runs at the probe speed with its arguments written out; speed restored after."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.x_arm is not None and p.pipettes is not None
    await p.pipettes.move_to_safe_z()
    start = await p.x_arm.request_position()
    assert start is not None
    sent = _record(p)
    tripped = await p.x_arm.probe_home_flag(-30.0)
    assert tripped == pytest.approx(start, abs=1e-3)  # no flag is modelled in simulation
    seek = _index(sent, PrepCmd.PrepXAxisSeekToHomeFlag)
    assert (sent[seek].distance, sent[seek].travel_limits_enable, sent[seek].trip_sense) == (
      -30.0,
      True,
      0,
    )
    assert _last_before(sent, PrepCmd.PrepXAxisSetVelocity, seek).value == 100.0
    assert _last_after(sent, PrepCmd.PrepXAxisSetVelocity, seek).value == 400.0

    p.pipettes.configuration.channels[0].x_range = (0.0, 299.0)
    with pytest.raises(ValueError, match="outside the channels' range"):
      await p.x_arm.probe_home_flag(-1000.0)
    await p.stop()

  _run(_t())


def test_probe_z_using_clld_defaults_lowest_z_to_the_bottom_of_the_channel_z_range():
  """With no floor given, the seek goes down to the bottom of the channel's Z range."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    p.pipettes.configuration.channels[1].z_range = (18.03, 167.5)
    sent = _record(p)
    await p.pipettes.probe_z_using_clld(1, search_start_position=160.0, allow_without_tip=True)
    seek = next(c for c in sent if type(c).__name__ == "PrepZSeekLldPosition").seek_parameters[0]
    assert seek.min_seek_height == pytest.approx(18.03)

    p.pipettes.configuration.channels[1].z_range = None
    with pytest.raises(RuntimeError, match="Z range has not been read"):
      await p.pipettes.probe_z_using_clld(1, search_start_position=160.0, allow_without_tip=True)
    await p.stop()

  _run(_t())


def test_a_floor_search_under_the_channel_reach_ends_at_its_lowest_z():
  """10 mm under the modelled bottom, but no lower than the channel's Z range."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    p.pipettes.configuration.channels[0].z_range = (18.0, 167.5)
    assert p.pipettes._get_floor_search_end(0, 40.0) == pytest.approx(30.0)
    assert p.pipettes._get_floor_search_end(0, 22.0) == pytest.approx(18.0)
    await p.stop()

  _run(_t())


def test_channel_order_comes_from_the_device():
  """Channels are ordered back to front by how far back they reach; the legacy order is the fallback."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    rear, front = int(PrepCmd.ChannelIndex.RearChannel), int(PrepCmd.ChannelIndex.FrontChannel)
    assert p.pipettes.channel_order == (rear, front)
    assert p.pipettes.channel_of(front) == 1
    assert p.pipettes.channel_of(int(PrepCmd.ChannelIndex.MPHChannel)) is None
    await p.stop()

  _run(_t())

  def bounds(channel, y_max):
    return PrepCmd.ChannelBoundsParameters(channel, 0.0, 300.0, y_max - 385.0, y_max, 18.0, 167.5)

  present = [
    PrepCmd.ChannelIndex.FrontChannel,
    PrepCmd.ChannelIndex.RearChannel,
    PrepCmd.ChannelIndex.MPHChannel,
  ]
  order = Pipettes._order_channels(present, [bounds(1, 376.0), bounds(2, 385.0)])
  assert order == (2, 1)
  assert Pipettes._order_channels(None, []) == (2, 1)
  assert Pipettes._order_channels([PrepCmd.ChannelIndex.FrontChannel], []) == (1,)


def test_minimum_y_spacing_comes_from_the_channel_windows():
  """The offset between neighbouring channels' Y windows is the spacing kept between them."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    assert p.pipettes._min_spacing_between(0, 1) == 9.0
    p.pipettes.configuration.channels[0].y_range = (0.0, 380.0)
    with pytest.raises(RuntimeError, match="spacing is unknown"):
      p.pipettes._min_spacing_between(0, 1)
    await p.stop()

  _run(_t())


def test_spacing_refusals_say_what_is_wrong_and_what_would_fit():
  """Out of order and too close read differently, give both positions and where either channel could go, and
  name a channel that was not asked to move - pointing to make_space where the move offers it."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 200.0, 1: 91.0})
    here = await p.pipettes.request_locations()
    with pytest.raises(ValueError) as refused:
      await p.pipettes.move_to_y_positions({0: 80.0})
    assert str(refused.value) == (
      "Channel 0 would be 11.00 mm in front of channel 1 (y=80.00 and y=91.00 mm). Channels are numbered from "
      "the back, so channel 0 needs the larger y; they must be at least 9.0 mm apart. Send channel 0 to "
      "y >= 100.00 or channel 1 to y <= 71.00. Channel 1 was not named, so it stays at y=91.00 mm; "
      "make_space=True moves it out of the way."
    )
    with pytest.raises(ValueError) as refused:
      await p.pipettes.move_to_y_positions({0: 100.0, 1: 95.0})
    assert str(refused.value) == (
      "Channels 0 and 1 would be 5.00 mm apart (y=100.00 and y=95.00 mm); they must be at least 9.0 mm apart. "
      "Send channel 0 to y >= 104.00 or channel 1 to y <= 91.00."
    )
    with pytest.raises(
      ValueError,
      match=r"Channel 0 was not named, so it stays at y=200\.00 mm; make_space=True moves it out of "
      r"the way\.$",
    ):
      await p.pipettes.move_to_location(Coordinate(here[1].x, 195.0, here[1].z), use_channels=1)
    assert await p.pipettes.request_locations() == here  # every refusal came before a move

    # And with it, channel 0 gives way rather than the move being refused.
    await p.pipettes.move_to_location(
      Coordinate(here[1].x, 195.0, here[1].z), use_channels=1, make_space=True
    )
    after = await p.pipettes.request_locations()
    assert round(after[1].y, 2) == 195.0
    assert round(after[0].y, 2) == 204.0  # pushed back to the minimum spacing, and no further
    await p.stop()

  _run(_t())


def test_move_to_y_positions_make_space_moves_the_channel_not_named():
  """With make_space, a channel in the way is pushed just far enough, in the same single move."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    before = await p.pipettes.request_locations()
    target = before[0].y - 5.0
    with pytest.raises(ValueError, match="at least 9.0 mm apart"):
      await p.pipettes.move_to_y_positions({1: target})
    sent = _record(p, names=True)
    await p.pipettes.move_to_y_positions({1: target}, make_space=True)
    assert sent.count("PrepMoveYAbsolute") == 1
    after = await p.pipettes.request_locations()
    assert after[1].y == pytest.approx(target)
    assert after[0].y == pytest.approx(target + 9.0)
    await p.stop()

  _run(_t())


def test_a_channel_without_reported_bounds_keeps_the_default_y_window():
  """Setup replaces each channel's default Y window with the one its device reports, and keeps the default
  where the device reports none."""

  async def _t():
    # A device without an 8-channel head, whose default windows setup would apply.
    p = PrepSimulationDriver(
      deck=PrepDeck(),
      declared_configuration_json=RECORDING_PREP,
      firmware_tree_json=FIRMWARE_TREE_V1_2_2,
    )
    assert p.simulated_pipettes is not None
    p.simulated_pipettes.channels[
      0
    ].y_range = None  # the simulated device reports no bounds for the rear channel
    p.simulated_pipettes.channels[1].y_range = (-8.0, 375.0)
    await p.setup()
    assert p.pipettes is not None
    c = p.pipettes.configuration
    assert c.channels[0].y_range == c.default_y_ranges[0] == (0.0, 385.0)
    assert c.channels[1].y_range == (-8.0, 375.0)
    await p.stop()

  _run(_t())

  fresh = Pipettes.__init__.__globals__["PipettesConfiguration"]()
  fresh.resolve_channels(2)
  assert [ch.y_range for ch in fresh.channels] == [(0.0, 385.0), (-9.0, 376.0)]


def test_default_y_windows_are_not_applied_on_a_device_with_an_8_channel_head():
  """The 8-channel head rides the channels' Y rail, so a channel it reports no bounds for gets no default window."""
  from pylabrobot.hamilton.prep.driver.simulator import RECORDING_PREP_HEAD8

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck(), declared_configuration_json=RECORDING_PREP_HEAD8)
    assert p.simulated_pipettes is not None
    p.simulated_pipettes.channels[
      0
    ].y_range = None  # the simulated device reports no bounds for the rear channel
    await p.setup()
    assert p.pipettes is not None and p.head8 is not None
    assert p.pipettes.configuration.channels[0].y_range is None
    assert p.pipettes.configuration.channels[1].y_range is not None
    await p.stop()

  _run(_t())


def test_move_to_xy_positions_raises_every_low_channel_then_travels_at_that_height():
  """A channel left out of the move still rides the gantry, so it is raised with the others."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_location(
      [Coordinate(150.0, 250.0, 90.0), Coordinate(150.0, 200.0, 80.0)], use_channels=[0, 1]
    )
    sent = _record(p, names=True)
    await p.pipettes.move_to_xy_positions(200.0, {0: 300.0}, minimum_traverse_height_start=160.0)

    # up first, then across: the gantry never has a descent to blend into the lateral move
    assert sent.index("PrepMoveZAbsolute") < sent.index("PrepMoveToPosition")
    assert sent.count("PrepMoveToPosition") == 1
    at = await p.pipettes.request_locations()
    assert (at[0].x, at[0].y, at[0].z) == (200.0, 300.0, 160.0)
    assert (at[1].y, at[1].z) == (200.0, 160.0)  # not named, kept its y, raised all the same
    await p.stop()

  _run(_t())


def test_move_to_xy_positions_travels_without_raising_when_the_channels_are_high_enough():
  """Channels already at the height are not sent a Z move they do not need."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_location(
      [Coordinate(150.0, 250.0, 167.5), Coordinate(150.0, 200.0, 167.5)], use_channels=[0, 1]
    )
    sent = _record(p, names=True)
    await p.pipettes.move_to_xy_positions(200.0, {0: 300.0, 1: 250.0})
    assert "PrepMoveZAbsolute" not in sent
    assert sent.count("PrepMoveToPosition") == 1
    await p.stop()

  _run(_t())


def test_move_to_xy_positions_refuses_what_a_channel_cannot_reach():
  """The reach is checked before anything moves, the traverse height included."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    c = p.pipettes.configuration.channels[0]
    c.x_range, c.y_range, c.z_range = (0.0, 400.0), (0.0, 400.0), (0.0, 170.0)
    with pytest.raises(ValueError, match=r"x=500.0 outside channel 0"):
      await p.pipettes.move_to_xy_positions(500.0, {0: 100.0})
    with pytest.raises(ValueError, match=r"y=500.0 outside channel 0"):
      await p.pipettes.move_to_xy_positions(100.0, {0: 500.0})
    with pytest.raises(ValueError, match="no channel 5 on this Prep"):
      await p.pipettes.move_to_xy_positions(100.0, {5: 100.0})
    await p.stop()

  _run(_t())


def test_move_to_location_rises_travels_then_descends():
  """Three commands, in that order: the descent cannot be blended into the lateral move."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_location(
      [Coordinate(150.0, 250.0, 90.0), Coordinate(150.0, 200.0, 90.0)], use_channels=[0, 1]
    )
    sent = _record(p, names=True)
    await p.pipettes.move_to_location(
      [Coordinate(200.0, 300.0, 100.0), Coordinate(200.0, 250.0, 120.0)],
      use_channels=[0, 1],
      minimum_traverse_height_start=160.0,
    )
    moves = [c for c in sent if c in ("PrepMoveZAbsolute", "PrepMoveToPosition")]
    assert moves == ["PrepMoveZAbsolute", "PrepMoveToPosition", "PrepMoveZAbsolute"]
    at = await p.pipettes.request_locations()
    assert (at[0].x, at[0].y, at[0].z) == (200.0, 300.0, 100.0)
    assert (at[1].x, at[1].y, at[1].z) == (200.0, 250.0, 120.0)
    await p.stop()

  _run(_t())


def test_move_to_location_refuses_a_z_the_channel_cannot_reach_before_moving():
  """The target Z is checked with the rest, so nothing is raised for a move that cannot finish."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    p.pipettes.configuration.channels[0].z_range = (0.0, 170.0)
    sent = _record(p, names=True)
    with pytest.raises(ValueError, match=r"z=200.0 outside channel 0"):
      await p.pipettes.move_to_location(Coordinate(150.0, 250.0, 200.0), use_channels=0)
    with pytest.raises(ValueError, match="same x"):
      await p.pipettes.move_to_location(
        [Coordinate(100.0, 200.0, 100.0), Coordinate(101.0, 100.0, 100.0)], use_channels=[0, 1]
      )
    assert "PrepMoveZAbsolute" not in sent and "PrepMoveToPosition" not in sent
    await p.stop()

  _run(_t())


def test_one_channel_picks_up_a_spot_in_front_of_where_the_other_stands():
  """The channels share a gantry, so the one not picking up gives way rather than the call failing."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None

    # Channel 1 stands where channel 0 has to go: in front of the spot it is sent to.
    spot = rack.get_item("A1")
    y = spot.get_location_wrt(deck, "c", "c", "t").y
    await p.pipettes.move_to_y_positions({0: y + 30.0, 1: y + 20.0})

    await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
    standing = await p.pipettes.request_locations()
    assert round(standing[0].y, 2) == round(y, 2)  # channel 0 arrived at the spot
    assert round(standing[1].y, 2) == round(y - 9.0, 2)  # channel 1 moved just out of its way

    # The move underneath still refuses on its own, where nothing has been asked to give way.
    await p.pipettes.drop_tips(rack["A1"], use_channels=[0])
    await p.pipettes.move_to_y_positions({0: y + 30.0, 1: y + 20.0})
    with pytest.raises(ValueError):
      await p.pipettes.move_to_xy_positions(100.0, {0: y})
    await p.stop()

  _run(_t())


@pytest.mark.parametrize("known_from", ["model", "sensors"])
def test_a_channel_that_carries_a_tip_is_refused_before_anything_moves(known_from):
  """A refusal moves nothing, whether the tip is in the model or only in the sleeve sensors - one
  left on from another session."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    if known_from == "model":
      await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
    else:

      async def senses_one(*args, **kwargs):
        return [True, False]

      p.pipettes.sense_tip_presence = senses_one  # type: ignore[method-assign]
    sent = _record(p, names=True)
    with pytest.raises(HasTipError, match="senses a tip" if known_from == "sensors" else None):
      await p.pipettes.pick_up_tips(rack["A2"], use_channels=[0])
    assert "PrepMoveToPosition" not in sent  # refused where it stood
    assert "PrepPickUpTips" not in sent
    await p.stop()

  _run(_t())


def test_a_channel_the_sensors_say_lost_its_tip_is_not_asked_to_drop_one():
  """A tip knocked off on the way is in the sleeve sensors, not in the model."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
    assert p.pipettes.get_mounted_tip(0) is not None  # the model holds one

    async def senses_none(*args, **kwargs):
      return [False, False]

    p.pipettes.sense_tip_presence = senses_none  # type: ignore[method-assign]
    sent = _record(p, names=True)
    with pytest.raises(NoTipError, match="senses no tip"):
      await p.pipettes.drop_tips(rack["A1"], use_channels=[0])
    assert "PrepDropTips" not in sent
    await p.stop()

  _run(_t())


@pytest.mark.parametrize(
  "spots, picked_xs",
  [(("A1", "A2"), [[13.05], [22.05]]), (("A1", "B1"), [[13.05, 13.05]])],
)
def test_spots_are_picked_up_in_as_many_moves_as_their_x_positions_take(spots, picked_xs):
  """The channels ride one gantry: spots at two x are two moves, not a refusal, and spots in one
  column stay one move."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    sent: list = []
    send = p.send_command

    async def record(command, *args, **kwargs):
      if isinstance(command, PrepCmd.PrepPickUpTips):
        sent.append([round(t.x_position, 2) for t in command.tip_positions])
      return await send(command, *args, **kwargs)

    p.send_command = record  # type: ignore[method-assign]
    await p.pipettes.pick_up_tips(rack[spots], use_channels=[0, 1])
    assert sent == picked_xs
    assert [tip is not None for tip in p.pipettes.get_mounted_tips()] == [True, True]
    await p.pipettes.drop_tips(rack[spots], use_channels=[0, 1])
    assert p.pipettes.get_mounted_tips() == [None, None]
    await p.stop()

  _run(_t())


def test_z_positions_are_read_for_every_channel_in_one_command():
  """The same GetPositions that answers X and Y, in the deck's frame, recorded on each channel."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    sent = _record(p, names=True)
    zs = await p.pipettes.request_z_positions()
    assert sent == ["PrepGetPositions"]
    assert zs == [at.z for at in await p.pipettes.request_locations()]
    await p.stop()

  _run(_t())


def test_initializing_waits_longer_than_the_drivers_default():
  """A command that takes longer than any this device performs is one it will not answer."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    waited: list = []
    send = p.send_command

    async def record(command, *args, read_timeout=None, **kwargs):
      waited.append((type(command).__name__, read_timeout))
      return await send(command, *args, read_timeout=read_timeout, **kwargs)

    p.send_command = record  # type: ignore[method-assign]
    await p.setup(force_initialize=True)
    assert [t for name, t in waited if name == "PrepInitialize"] == [300.0]
    # Everything else names none, so it waits `default_read_timeout`.
    assert {t for name, t in waited if name != "PrepInitialize"} == {None}
    await p.stop()

  _run(_t())


def test_the_first_group_is_reached_at_the_starting_height_and_the_rest_at_the_one_between():
  """Two groups mean a raise between them, which is its own height, not the starting one."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None

    given: list = []
    one_move = p.pipettes._pick_up_tips_in_one_move

    async def record(*args, **kwargs):
      given.append(args[3] if len(args) > 3 else kwargs.get("minimum_traverse_height_start"))
      return await one_move(*args, **kwargs)

    p.pipettes._pick_up_tips_in_one_move = record  # type: ignore[method-assign]
    await p.pipettes.pick_up_tips(
      rack["A1", "A2"],
      use_channels=[0, 1],
      minimum_traverse_height_start=150.0,
      minimum_traverse_height_during=120.0,
    )
    assert given == [150.0, 120.0]  # to the first group, then between the groups
    await p.stop()

  _run(_t())


def test_the_starting_height_is_a_floor_and_leaves_a_higher_channel_where_it_is():
  """Below it is brought up; above it travels where it stands. Sending it would drive a high one down."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_tool_bottom_to_z_positions({1: 40.0})
    standing = await p.pipettes.request_locations()
    assert (round(standing[0].z, 2), round(standing[1].z, 2)) == (167.5, 40.0)

    sent: list = []
    send = p.send_command

    async def record(command, *args, **kwargs):
      if isinstance(command, PrepCmd.PrepMoveToPosition):
        sent.append(
          {a.channel: round(a.z_position, 2) for a in command.move_parameters.axis_parameters}
        )
      return await send(command, *args, **kwargs)

    p.send_command = record  # type: ignore[method-assign]
    await p.pipettes.move_to_xy_positions(
      120.0, {0: 200.0, 1: 150.0}, minimum_traverse_height_start=62.0
    )
    # Channel 0 is at 167.5, well above the floor, and stays there; channel 1 comes up to it.
    assert sent == [{2: 167.5, 1: 62.0}]
    after = await p.pipettes.request_locations()
    assert (round(after[0].z, 2), round(after[1].z, 2)) == (167.5, 62.0)
    await p.stop()

  _run(_t())


@pytest.mark.parametrize(
  "traverse, travel",
  [
    (None, ["PrepMoveZAbsolute", "PrepXAxisMoveAbsolute", "PrepMoveZAbsolute"]),
    (90.0, ["PrepXAxisMoveAbsolute"]),
  ],
)
def test_an_x_probe_given_a_start_travels_there_first_and_keeps_the_height_it_was_at(
  traverse, travel
):
  """A full arm move to the start - raising what is low unless a traverse height at the channel's
  own is given - then back down, so the search is X alone."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_location(
      Coordinate(150.0, 200.0, 90.0), use_channels=0, make_space=True
    )

    sent = _record(p, only=(PrepCmd.PrepXAxisMoveAbsolute, PrepCmd.PrepMoveZAbsolute), names=True)
    await p.pipettes.probe_x_using_clld(
      0,
      "left",
      search_start_position=200.0,
      search_end_position=190.0,
      minimum_traverse_height_start=traverse,
      allow_without_tip=True,
    )
    assert sent[: len(travel)] == travel
    standing = (await p.pipettes.request_locations())[0]
    assert round(standing.z, 1) == 90.0

    # An arm already at the start, to within what a device answers, is left where it is. Read
    # where it stands each time: the search before it left the arm where it stopped.
    for nudge in (0.0, 0.006):
      here = (await p.pipettes.request_locations())[0].x
      sent.clear()
      await p.pipettes.probe_x_using_clld(
        0,
        "left",
        search_start_position=here - nudge,
        search_end_position=here - 5.0,
        allow_without_tip=True,
      )
      assert "PrepMoveZAbsolute" not in sent
    standing = (await p.pipettes.request_locations())[0]
    assert round(standing.z, 1) == 90.0  # the height the caller had it at, not Z safety
    await p.stop()

  _run(_t())


@pytest.mark.parametrize(
  "traverse, travel",
  [
    (None, ["PrepMoveZAbsolute", "PrepMoveToPosition", "PrepMoveZAbsolute"]),
    (80.0, ["PrepMoveYAbsolute"]),
  ],
)
def test_a_y_probe_given_a_start_moves_there_first_and_makes_room_for_it(traverse, travel):
  """As the X probe travels to its start, this one moves there, its neighbour giving way; a
  traverse height at or below where the channel stands makes the step Y alone."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 340.0, 1: 320.0})
    await p.pipettes.move_tool_bottom_to_z_positions({1: 80.0})

    sent = _record(
      p,
      only=(PrepCmd.PrepMoveToPosition, PrepCmd.PrepMoveZAbsolute, PrepCmd.PrepMoveYAbsolute),
      names=True,
    )
    await p.pipettes.probe_y_using_clld(
      1,
      "forward",
      search_start_position=300.0,
      search_end_position=290.0,
      minimum_traverse_height_start=traverse,
      allow_without_tip=True,
    )
    assert sent == travel
    standing = (await p.pipettes.request_locations())[1]
    assert round(standing.z, 1) == 80.0

    # Already there: nothing is sent to move it again.
    sent.clear()
    here = (await p.pipettes.request_locations())[1].y
    await p.pipettes.probe_y_using_clld(
      1,
      "forward",
      search_start_position=here,
      search_end_position=here - 5.0,
      allow_without_tip=True,
    )
    assert sent == []
    await p.stop()

  _run(_t())


def test_probing_four_edges_comes_at_each_from_outside_and_lifts_between_them():
  """Back and front in Y, right and left in X, each approached from its own side."""

  async def _t():
    deck = PrepDeck()
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    target = Coordinate(150.0, 200.0, 60.0)

    pipettes = p.pipettes
    searched: list = []
    probe_y, probe_x = pipettes.probe_y_using_clld, pipettes.probe_x_using_clld

    async def record_y(channel, direction, **kwargs):
      standing = (await pipettes.request_locations())[channel]
      searched.append(("y", direction, round(standing.y, 1), round(standing.z, 1)))
      return await probe_y(channel, direction, **kwargs)

    async def record_x(channel, direction, **kwargs):
      standing = (await pipettes.request_locations())[channel]
      searched.append(("x", direction, round(standing.x, 1), round(standing.z, 1)))
      return await probe_x(channel, direction, **kwargs)

    pipettes.probe_y_using_clld = record_y  # type: ignore[method-assign, assignment]
    pipettes.probe_x_using_clld = record_x  # type: ignore[method-assign, assignment]
    found = await p.pipettes.probe_edges_using_clld(
      0, target, n_replicates=1, allow_without_tip=True
    )

    assert list(found) == ["back", "front", "right", "left"]
    assert all(len(measurements) == 1 for measurements in found.values())
    # Each search starts outside the target and 1 mm below its top, and none of them detects here.
    assert searched == [
      ("y", "forward", 215.0, 59.0),
      ("y", "backward", 191.0, 59.0),
      ("x", "left", 162.0, 59.0),
      ("x", "right", 138.0, 59.0),
    ]
    assert (await p.pipettes.request_locations())[0].z == pytest.approx(167.5)  # left at Z safety
    await p.stop()

  _run(_t())


def test_probing_four_edges_corrects_for_what_is_doing_the_touching():
  """The diameters reach both probes, which halve whichever of them is on the channel."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    pipettes = p.pipettes
    seen: list = []

    async def record(channel, direction, **kwargs):
      seen.append(
        (kwargs["tip_bottom_diameter"], kwargs["stop_disc_diameter"], kwargs["allow_without_tip"])
      )
      return None

    pipettes.probe_y_using_clld = record  # type: ignore[method-assign, assignment]
    pipettes.probe_x_using_clld = record  # type: ignore[method-assign, assignment]
    await pipettes.probe_edges_using_clld(
      0,
      Coordinate(150.0, 200.0, 60.0),
      n_replicates=1,
      tip_bottom_diameter=3.5,
      stop_disc_diameter=9.0,
      allow_without_tip=True,
    )

    assert seen == [(3.5, 9.0, True)] * 4  # every edge, X and Y alike
    await p.stop()

  _run(_t())


def test_probing_four_edges_refuses_a_bare_channel_before_it_moves():
  """The same refusal the searches make, made before the channel has gone anywhere; with a tip on,
  the probe runs."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    before = await p.pipettes.request_locations()
    sent = _record(p)
    with pytest.raises(RuntimeError, match="no tip on channel 0"):
      await p.pipettes.probe_edges_using_clld(0, Coordinate(150.0, 200.0, 60.0))
    assert not any(isinstance(c, PrepCmd.PrepMoveToPosition) for c in sent)
    assert await p.pipettes.request_locations() == before

    shaft = p.pipettes.shaft(0)
    assert shaft is not None
    shaft.mount_tip(hamilton_tip_300uL(name="tip"))
    found = await p.pipettes.probe_edges_using_clld(
      0, Coordinate(150.0, 200.0, 60.0), n_replicates=1
    )
    assert list(found) == ["back", "front", "right", "left"]
    await p.stop()

  _run(_t())


def test_tips_are_taken_where_their_collars_rest_not_where_their_bottoms_are():
  """A tip spot is the hole a tip hangs in, so the height sent is the spot itself: the moat floor,
  3.5, plus the rack's 55.0 to its top face, where the collars rest - probed at 58.22 to 58.42."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    sent = _record(p)

    await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
    (pick,) = [c for c in sent if isinstance(c, PrepCmd.PrepPickUpTips)]
    (at,) = pick.tip_positions
    spot = rack.get_item("A1")
    assert at.z_position == spot.get_location_wrt(deck).z == 58.5
    assert at.z_seek == 71.5  # a collar and 5 mm above, clear of the tips' tops

    await p.pipettes.drop_tips(rack["A1"], use_channels=[0])
    (drop,) = [c for c in sent if isinstance(c, PrepCmd.PrepDropTips)]
    (back,) = drop.tip_positions
    assert (back.z_position, back.z_seek) == (58.5, 68.5)
    await p.stop()

  _run(_t())


def test_the_height_tips_are_taken_at_does_not_depend_on_how_long_they_are():
  """Three racks of one body, three tip lengths: the collars rest in the same hole, so one height.

  The STAR's recorded pick-ups say the same - one rack, four tip types, tz2164 every time - and it
  is the property the old Prep formula broke, by adding the tip's length to the spot.
  """

  async def _t():
    lengths, heights = set(), set()
    for rack_fn in (
      hamilton_96_tiprack_10uL_NTR,
      hamilton_96_tiprack_50uL_NTR,
      hamilton_96_tiprack_300uL_NTR,
    ):
      deck = PrepDeck()
      rack = deck[1] = rack_fn(name="tips", with_tips=True)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      sent: list = []
      send = p.send_command

      async def record(command, _send=send, _sent=sent, **kwargs):
        _sent.append(command)
        return await _send(command, **kwargs)

      p.send_command = record  # type: ignore[method-assign]
      await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
      (pick,) = [c for c in sent if isinstance(c, PrepCmd.PrepPickUpTips)]
      lengths.add(rack.get_item("A1").make_tip().get_size_z())
      heights.add(pick.tip_positions[0].z_position)
      await p.stop()

    assert len(lengths) == 3
    assert heights == {58.5}

  _run(_t())


def test_the_teaching_needle_is_taken_where_the_device_takes_it():
  """Ground truth: 75.75 to pick up and to drop, the heights every run of the needle has used."""

  async def _t():
    deck = PrepDeck()
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    needle = deck.teaching_needle_spot
    assert needle is not None
    sent = _record(p)

    await p.pipettes.pick_up_tips([needle], use_channels=[0])
    (pick,) = [c for c in sent if isinstance(c, PrepCmd.PrepPickUpTips)]
    assert (pick.tip_positions[0].z_position, pick.tip_positions[0].z_seek) == (75.75, 88.75)

    await p.pipettes.drop_tips([needle], use_channels=[0])
    (drop,) = [c for c in sent if isinstance(c, PrepCmd.PrepDropTips)]
    assert (drop.tip_positions[0].z_position, drop.tip_positions[0].z_seek) == (75.75, 85.75)

    # And the needle stands where it stood: its body from the block's hole to 8 mm proud of its top.
    body = needle.make_tip()
    assert needle.get_location_wrt(deck).z - (body.get_size_z() - body.collar_height) == 23.85
    await p.stop()

  _run(_t())


def test_a_neighbour_in_the_way_of_a_named_search_end_stands_aside():
  """It alone goes to Z safety and moves just clear; the probing channel stays where it was put."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 290.0, 1: 275.56})
    await p.pipettes.move_tool_bottom_to_z_positions({0: 90.0})
    sent = _record(p)
    # Channel 1 sits 9 mm in front of 275.56, so the search would otherwise floor at 284.56.
    await p.pipettes.probe_y_using_clld(
      0, "forward", search_end_position=275.577, allow_without_tip=True
    )

    (raised,) = [c for c in sent if isinstance(c, PrepCmd.PrepMoveZUpToSafe)]
    assert list(raised.channels) == [p.pipettes.channel_enum(1)]  # only channel 1
    standing = await p.pipettes.request_locations()
    assert round(standing[1].y, 2) == 266.48  # just clear of the end, and no further
    assert round(standing[0].z, 2) == 90.0  # the probing channel was not lifted
    await p.stop()

  _run(_t())


def test_a_neighbour_already_clear_of_the_search_is_left_alone():
  """Room it already has is room enough: nothing is raised and nothing is moved."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 290.0, 1: 200.0})
    sent = _record(p)
    await p.pipettes.probe_y_using_clld(
      0, "forward", search_end_position=280.0, allow_without_tip=True
    )

    assert not [c for c in sent if isinstance(c, PrepCmd.PrepMoveZUpToSafe)]
    standing = await p.pipettes.request_locations()
    assert round(standing[1].y, 2) == 200.0
    await p.stop()

  _run(_t())


def test_a_neighbour_that_cannot_stand_clear_refuses_the_search():
  """It would have to leave its own Y window to make the room, so the search is refused instead."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.move_to_y_positions({0: 290.0, 1: 281.0})
    # A channel that cannot go far forward. This unit's two windows are offset by the spacing
    # itself, so no end channel 0 can reach leaves channel 1 nowhere to stand; the spacing is held
    # at 9 mm here so that a hemmed-in channel can be given one.
    p.pipettes._min_spacing_between = lambda i, j: 9.0  # type: ignore[method-assign]
    p.pipettes.configuration.channels[1].y_range = (270.0, 376.0)
    sent = _record(p)
    with pytest.raises(ValueError, match=r"y=255.9 outside channel 1 range"):
      await p.pipettes.probe_y_using_clld(
        0, "forward", search_end_position=265.0, allow_without_tip=True
      )
    assert not [c for c in sent if isinstance(c, PrepCmd.PrepMoveZUpToSafe)]
    await p.stop()

  _run(_t())


def test_a_channel_carrying_a_tip_travels_as_high_as_it_goes_not_to_the_traverse_height():
  """The tool bottom cannot reach the traverse height with a tip on: what it holds hangs below it.

  The device answers 0x0011 GenericInvalidParameter for a tool bottom of 167.5 while a 51.9 mm
  needle is on, because the drive would have to reach 219.4.
  """

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    pipettes = p.pipettes
    sent: list = []
    travelled: list = []
    send = p.send_command

    async def record(command, **kwargs):
      if isinstance(command, PrepCmd.PrepMoveZAbsolute):
        # to 0.01 mm: the device's tip lengths come back as float32, so 51.9 is 51.900001525878906
        sent.append({int(c.channel): round(c.z_position, 2) for c in command.channels})
      if isinstance(command, PrepCmd.PrepMoveToPosition):
        travelled.append(
          {int(a.channel): round(a.z_position, 2) for a in command.move_parameters.axis_parameters}
        )
      return await send(command, **kwargs)

    p.send_command = record  # type: ignore[method-assign]

    await pipettes.move_to_y_positions({0: 250.0, 1: 200.0})
    await pipettes.move_tool_bottom_to_z_positions({0: 90.0, 1: 90.0})
    sent.clear()
    await pipettes.move_to_xy_positions(150.0, {0: 250.0})
    assert sent == [{2: 167.5, 1: 167.5}]  # nothing held, so both go to the traverse height

    shaft = pipettes.shaft(0)
    assert shaft is not None
    shaft.mount_tip(hamilton_tip_300uL(name="tip"))  # 51.9 mm below the stop disc
    # A pick-up reads the windows again, and this test mounts behind the driver's back.
    await pipettes._record_channel_bounds()
    await pipettes.move_tool_bottom_to_z_positions({0: 90.0})
    sent.clear()
    travelled.clear()
    await pipettes.move_to_xy_positions(100.0, {0: 250.0})
    assert sent == [{2: 115.6, 1: 167.5}]  # 167.5 - 51.9 for the carrying channel, alone
    # The raise and the travel carry their heights separately, so both are held here. The raise
    # covers every channel below its ceiling; the travel carries only the ones moving.
    assert travelled == [{2: 115.6}]

    sent.clear()
    await pipettes.move_to_xy_positions(150.0, {0: 250.0})
    assert sent == []  # already at its ceiling, so it is not asked to move at all
    await p.stop()

  _run(_t())


def test_the_stop_disc_move_takes_off_what_the_channel_carries():
  """The firmware positions the tool bottom, so a stop-disc target is sent an overhang lower."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    pipettes = p.pipettes
    sent: list = []
    send = p.send_command

    async def record(command, **kwargs):
      if isinstance(command, PrepCmd.PrepMoveZAbsolute):
        sent.append({int(c.channel): round(c.z_position, 2) for c in command.channels})
      return await send(command, **kwargs)

    p.send_command = record  # type: ignore[method-assign]

    # Carrying nothing, the stop disc and the tool bottom are the same point.
    await pipettes.move_stop_disc_to_z_positions({0: 150.0})
    assert sent == [{2: 150.0, 1: 167.5}]

    shaft = pipettes.shaft(0)
    assert shaft is not None
    shaft.mount_tip(hamilton_tip_300uL(name="tip"))  # 51.9 mm below the stop disc
    sent.clear()
    await pipettes.move_stop_disc_to_z_positions({0: 150.0})
    assert sent == [{2: 98.1, 1: 167.5}]  # 150 - 51.9

    sent.clear()
    await pipettes.move_stop_disc_to_z_position(0, 140.0)
    assert sent == [{2: 88.1, 1: 167.5}]  # the singular is the plural with one channel

    # Every channel that does not exist is named, not just the first.
    with pytest.raises(ValueError, match=r"channels must be between 0 and 1, are \[5, 7\]"):
      await pipettes.move_stop_disc_to_z_positions({5: 100.0, 7: 100.0})
    await p.stop()

  _run(_t())


def test_setup_discards_a_tip_it_finds_already_attached():
  """A session that connects to a machine still holding a tip clears it before anything else."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    shaft = p.pipettes.shaft(0)
    assert shaft is not None
    await p.stop()
    # A crash leaves a tip on without stop() running, which would have cleared it.
    shaft.mount_tip(hamilton_tip_300uL(name="left on"))

    sent = _record(p)
    await p.setup(smart=True)  # and the next one connects, to a machine still holding it
    assert p.pipettes is not None

    assert [c for c in sent if isinstance(c, PrepCmd.PrepDropTips)]  # into the waste
    assert not (await p.pipettes.sense_tip_presence())[0]
    assert p.pipettes.get_mounted_tip(0) is None
    await p.stop()

  _run(_t())


def test_setup_discards_tips_it_finds_on_both_channels():
  """Each channel found carrying gets a tip of its own in the model, so both are dropped."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    shafts = [p.pipettes.shaft(ch) for ch in range(2)]
    await p.stop()
    for ch, shaft in enumerate(shafts):
      assert shaft is not None
      shaft.mount_tip(hamilton_tip_50uL(name=f"left on {ch}"))

    sent = _record(p)
    await p.setup(smart=True)
    assert p.pipettes is not None

    drops = [c for c in sent if isinstance(c, PrepCmd.PrepDropTips)]
    assert len(drops) == 1 and len(drops[0].tip_positions) == 2  # both, in one move
    assert await p.pipettes.sense_tip_presence() == [False, False]
    assert all(p.pipettes.get_mounted_tip(ch) is None for ch in range(2))
    await p.stop()

  _run(_t())


def _refusal(code: int, action: int) -> HoiError:
  """A device refusal carrying `code`, as the session raises it."""
  entry = HcResultEntry(
    module_id=0xE000, node_id=1, object_id=0x1000, interface_id=1, action_id=action, result=code
  )
  return HoiError(exceptions={0: RuntimeError(hex(code))}, entries=[entry], raw_response=b"")


def test_setup_treats_a_stale_tool_definition_as_the_tips_that_are_on():
  """A refused tool pickup leaves its definition behind: the device says no tool is held, and the
  Z window says what is really on, so those are dropped as tips."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.core_grippers is not None
    shafts = [p.pipettes.shaft(ch) for ch in range(2)]
    await p.stop()
    for ch, shaft in enumerate(shafts):
      assert shaft is not None
      shaft.mount_tip(hamilton_tip_50uL(name=f"left on {ch}"))

    stale = PrepCmd.TipDefinition(
      default_values=False,
      id=255,
      volume=1.0,
      length=22.9,
      tip_type=0,
      has_filter=False,
      is_needle=False,
      is_tool=True,
      label="Pipettor Custom",
    )

    async def stale_definition(channel: int):
      return stale

    async def no_tool_held(**kwargs):
      raise _refusal(0x0F07, 16)

    p.pipettes.request_attached_tip_information = stale_definition  # type: ignore[method-assign]
    p.core_grippers.drop_tools = no_tool_held  # type: ignore[method-assign]
    sent = _record(p)
    await p.setup(smart=True)
    assert p.pipettes is not None

    drops = [c for c in sent if isinstance(c, PrepCmd.PrepDropTips)]
    assert len(drops) == 1 and len(drops[0].tip_positions) == 2
    assert not [c for c in sent if isinstance(c, PrepCmd.PrepReleaseTips)]  # the drop sufficed
    assert await p.pipettes.sense_tip_presence() == [False, False]
    await p.stop()

  _run(_t())


def test_setup_releases_over_the_waste_when_the_device_refuses_to_drop():
  """Last resort: a drop the Pipettor refuses (it has forgotten the tips) ends with the squeeze
  release over the waste, after the channels were taken there."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None
    shafts = [p.pipettes.shaft(ch) for ch in range(2)]
    await p.stop()
    for ch, shaft in enumerate(shafts):
      assert shaft is not None
      shaft.mount_tip(hamilton_tip_50uL(name=f"left on {ch}"))

    async def no_tips_held(*args, **kwargs):
      raise _refusal(0x0F03, 14)

    p.pipettes.drop_tips = no_tips_held  # type: ignore[method-assign]
    sent = _record(p)
    await p.setup(smart=True)
    assert p.pipettes is not None

    names = [type(c).__name__ for c in sent]
    assert "PrepXAxisMoveAbsolute" in names and names.count("PrepYAxisMoveRelative") == 2
    assert names.count("PrepReleaseTips") == 2
    assert names.index("PrepXAxisMoveAbsolute") < names.index("PrepReleaseTips")
    assert await p.pipettes.sense_tip_presence() == [False, False]
    await p.stop()

  _run(_t())


def test_setup_puts_a_tool_it_finds_attached_back_rather_than_discarding_it():
  """A grip tool is not a tip: it goes back in its holder, and no drop into the waste is sent."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck(with_core_grippers=True))
    await p.setup()
    assert p.pipettes is not None
    shaft = p.pipettes.shaft(0)
    assert shaft is not None
    shaft.mount_tip(hamilton_core_gripper_tool(name="left on"))
    await p.stop()  # the session ends without putting it back

    sent = _record(p)
    await p.setup(smart=True)  # and the next one connects, to a machine still holding it

    assert [c for c in sent if isinstance(c, PrepCmd.PrepDropTool)]
    assert not [c for c in sent if isinstance(c, PrepCmd.PrepDropTips)]
    await p.stop()

  _run(_t())


def test_a_drop_travels_over_its_destination_before_letting_go():
  """Left to itself the gantry drives X, Y and Z at once, arcing the tips through the deck."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    pipettes = p.pipettes
    await pipettes.pick_up_tips(rack["A1", "B1"], use_channels=[0, 1])

    sent = _record(p, only=(PrepCmd.PrepMoveToPosition, PrepCmd.PrepDropTips), names=True)

    await pipettes.drop_tips(rack["A1", "B1"], use_channels=[0, 1])
    assert sent == ["PrepMoveToPosition", "PrepDropTips"]  # over them first, then straight down

    # Into the waste, which has its own position per channel and no planning.
    await pipettes.pick_up_tips(rack["A2", "B2"], use_channels=[0, 1])
    sent.clear()
    waste = deck.waste_block
    assert waste is not None
    await pipettes.drop_tips([waste, waste], use_channels=[0, 1])
    assert sent == ["PrepMoveToPosition", "PrepDropTips"]

    # Two groups, too far apart in x to share a move: each is travelled to.
    await pipettes.pick_up_tips(rack["A3", "B3"], use_channels=[0, 1])
    sent.clear()
    await pipettes.drop_tips(rack["A3", "B4"], use_channels=[0, 1])
    assert sent == [
      "PrepMoveToPosition",
      "PrepDropTips",
      "PrepMoveToPosition",
      "PrepDropTips",
    ]
    await p.stop()

  _run(_t())


def test_discard_tips_drops_what_the_channels_carry_into_the_waste():
  """Only the channels carrying a tip go, in one move; nothing carried, nothing sent."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_50uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    pipettes = p.pipettes
    sent = _record(p, only=(PrepCmd.PrepMoveToPosition, PrepCmd.PrepDropTips), names=True)

    await pipettes.discard_tips()
    assert sent == []

    await pipettes.pick_up_tips(rack["A1"], use_channels=[1])
    sent.clear()
    await pipettes.discard_tips()
    assert sent == ["PrepMoveToPosition", "PrepDropTips"]
    assert pipettes.get_mounted_tip(1) is None
    await p.stop()

  _run(_t())


def _shaft_end_z(p: PrepSimulationDriver, channel: int) -> float:
  """Where the model has the end of a channel's shaft, in mm on the deck."""
  assert p.pipettes is not None and p.pipettes.deck is not None
  resource = p.pipettes.resources[channel]
  return resource.get_location_wrt(p.pipettes.deck).z + p.pipettes._reference_anchor(resource).z


def test_z_is_where_the_device_reports_it_at_the_bottom_of_what_a_channel_carries():
  """A reported Z is the tip's bottom when there is one: the shaft ends that much higher."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    pipettes = p.pipettes

    pipettes.update_location_by_reference_point(0, z=100.0)
    assert _shaft_end_z(p, 0) == pytest.approx(100.0)

    await pipettes.pick_up_tips(rack["A1"], use_channels=[0])
    tip = pipettes.get_mounted_tip(0)
    assert tip is not None
    below = tip.get_size_z() - tip.fitting_depth
    pipettes.update_location_by_reference_point(0, z=100.0)
    assert _shaft_end_z(p, 0) == pytest.approx(100.0 + below)
    point = pipettes.get_reference_point_location(0)
    assert point is not None and point.z == pytest.approx(100.0)
    assert (await pipettes.request_locations())[0].z == pytest.approx(100.0)

    await pipettes.drop_tips(rack["A1"], use_channels=[0])
    pipettes.update_location_by_reference_point(0, z=100.0)
    assert _shaft_end_z(p, 0) == pytest.approx(100.0)
    await p.stop()

  _run(_t())


def test_every_y_and_z_move_is_recorded_from_where_the_device_says_the_channels_are():
  """Done, failed or cancelled: the model is read back from the device, never set from the target."""

  async def _t():
    p = PrepSimulationDriver(deck=PrepDeck())
    await p.setup()
    assert p.pipettes is not None and p.x_arm is not None
    pipettes = p.pipettes
    reads: List[str] = []
    record = pipettes._record_where_they_stopped

    async def recording() -> None:
      reads.append("read")
      await record()

    pipettes._record_where_they_stopped = recording  # type: ignore[method-assign]
    await pipettes.move_tool_bottom_to_z_positions({0: 150.0})
    await pipettes.move_to_y_positions({0: 370.0})
    assert reads == ["read", "read"]

    for name, move in (
      (
        "_unchecked_fw_move_z_absolute",
        lambda: pipettes.move_tool_bottom_to_z_positions({0: 140.0}),
      ),
      ("_unchecked_fw_move_y_absolute", lambda: pipettes.move_to_y_positions({0: 365.0})),
    ):
      reads.clear()

      async def cancelled(*args: Any, **kwargs: Any) -> None:
        raise asyncio.CancelledError()

      setattr(pipettes, name, cancelled)
      with pytest.raises(asyncio.CancelledError):
        await move()
      delattr(pipettes, name)
      assert reads == ["read"], name

    # The arm's move reads the channels as well as the arm: once before, to see what to raise (nothing,
    # here), and once after, where it stopped.
    await pipettes.move_to_safe_z()
    located = pipettes.request_locations
    asked: List[str] = []

    async def locations() -> List[Coordinate]:
      asked.append("pipettes")
      return await located()

    pipettes.request_locations = locations  # type: ignore[method-assign]
    await p.x_arm.move_to_x_position(150.0, minimum_traverse_height_start=0)
    assert asked == ["pipettes", "pipettes"]
    await p.stop()

  _run(_t())


def _batch_probe_setup(second_session: bool):
  """A simulated Prep with tips on both channels over a 30 mm block; each seek's link recorded."""
  deck = PrepDeck()
  tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
  block = Resource(name="block", size_x=40, size_y=40, size_z=30)
  deck[6].assign_child_resource(block, location=Coordinate(10, 10, 0))
  p = PrepSimulationDriver(deck=deck)
  if second_session:
    p._second_io = _SimulatedIO(p)
  links: List[str] = []
  main_send, second_send = p.send_command, p.send_command_on_second_session

  async def on_main(command, *args, **kwargs):
    if isinstance(command, PrepCmd.PrepZAxisSeekCapacitiveLld):
      links.append("main")
    return await main_send(command, *args, **kwargs)

  async def on_second(command, *args, **kwargs):
    links.append("second")
    return await second_send(command, *args, **kwargs)

  p.send_command = on_main  # type: ignore[method-assign]
  p.send_command_on_second_session = on_second  # type: ignore[method-assign]
  return p, tip_rack, block, links


@pytest.mark.parametrize("second_session", [False, True])
def test_probe_batch_liquid_heights_seeks_each_channel_and_stays_where_it_detects(second_session):
  """Both channels to their starts, then each one's own seek.

  Together on two sessions, in turn on one.
  """

  async def _t():
    p, tip_rack, block, links = _batch_probe_setup(second_session)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(tip_rack["A1:B1"], use_channels=[0, 1])
    top = block.get_location_wrt(p.deck, "c", "c", "t")
    await p.pipettes.move_to_safe_z()
    await p.pipettes.move_to_xy_positions(x=top.x, ys={0: top.y + 6, 1: top.y - 6}, make_space=True)
    found = await p.pipettes._probe_batch_liquid_heights(
      ChannelBatch(x_position=top.x, indices=[0, 1], channels=[0, 1]),
      [block, block],
      z_cavity_bottom=[top.z - 10] * 2,
      z_start=[top.z + 20] * 2,
      lld_modes=[Pipettes.LLDMode.CAPACITIVE] * 2,
      search_speed=5.0,
      n_replicates=2,
    )
    assert found == {0: [pytest.approx(top.z)] * 2, 1: [pytest.approx(top.z)] * 2}
    assert [loc.z for loc in await p.pipettes.request_locations()] == pytest.approx([top.z] * 2)
    assert links == (["main", "second"] * 2 if second_session else ["main"] * 4)
    await p.stop()

  _run(_t())


def test_probe_batch_liquid_heights_refuses_pressure_lld():
  """Pressure LLD has no seek of its own: refused before anything moves."""

  async def _t():
    p, _, block, links = _batch_probe_setup(second_session=False)
    await p.setup()
    assert p.pipettes is not None
    with pytest.raises(ValueError, match="only capacitive LLD has a seek"):
      await p.pipettes._probe_batch_liquid_heights(
        ChannelBatch(x_position=100.0, indices=[0], channels=[0]),
        [block],
        z_cavity_bottom=[10.0],
        z_start=[50.0],
        lld_modes=[Pipettes.LLDMode.PRESSURE],
        search_speed=5.0,
        n_replicates=1,
      )
    assert links == []
    await p.stop()

  _run(_t())


def test_container_segments_are_one_step_per_height_volume_knot():
  """Each knot interval of the data is one segment of its own dV/dh."""
  well = cor_96_wellplate_360uL_Fb(name="plate")["A1"][0]
  assert well.height_volume_data is not None
  knots = sorted(well.height_volume_data.items())
  segments = _get_container_segments(well)
  assert len(segments) == len(knots) - 1
  for segment, (h0, v0), (h1, v1) in zip(segments, knots, knots[1:]):
    assert segment.height == pytest.approx(h1 - h0)
    assert segment.area_bottom == segment.area_top == pytest.approx((v1 - v0) / (h1 - h0))


def test_container_segments_from_functions_join_steps_of_one_area():
  """Without data, steps of one area are one segment: a cylinder by functions is one cylinder."""
  container = Container(
    name="c",
    size_x=10,
    size_y=10,
    size_z=12,
    material_z_thickness=2,
    compute_volume_from_height=lambda h: 50.0 * h,
    compute_height_from_volume=lambda v: v / 50.0,
  )
  segments = _get_container_segments(container)
  assert len(segments) == 1
  assert segments[0].height == pytest.approx(10.0)
  assert segments[0].area_bottom == pytest.approx(50.0)


def test_container_segments_are_at_most_what_the_device_takes_and_keep_the_volume():
  """A cone's 0.5 mm steps become MAX_CONTAINER_SEGMENTS, holding what the functions say."""
  container = Container(
    name="cone",
    size_x=10,
    size_y=10,
    size_z=42,
    material_z_thickness=2,
    compute_volume_from_height=lambda h: 0.5 * h**2,
    compute_height_from_volume=lambda v: (2 * v) ** 0.5,
  )
  segments = _get_container_segments(container)
  assert len(segments) == MAX_CONTAINER_SEGMENTS
  assert sum(s.height for s in segments) == pytest.approx(40.0)
  assert sum(s.area_bottom * s.height for s in segments) == pytest.approx(0.5 * 40.0**2)


def test_container_segments_fall_back_to_the_footprint_and_warn_for_a_v_bottom():
  """No height-volume model: one cylinder over the cavity depth, and a V-bottom says so once."""
  well = Well(name="v_well", size_x=6, size_y=6, size_z=10, material_z_thickness=1, bottom_type="V")
  with patch.object(pipettes_logger, "warning") as warning:
    segments = _get_container_segments(well)
    _get_container_segments(well)
  assert len(segments) == 1
  assert segments[0].area_bottom == pytest.approx(3.14159 * 9, rel=1e-4)
  assert segments[0].height == pytest.approx(9.0)
  assert warning.call_count == 1


def test_profile_drop_matches_the_containers_own_height_from_volume():
  """The firmware's drop through the steps is the tracker's: height now less height after."""
  well = cor_96_wellplate_360uL_Fb(name="plate")["A1"][0]
  start = well.compute_height_from_volume(200.0)
  expected = start - well.compute_height_from_volume(175.0)
  assert _get_profile_drop(_get_container_segments(well), start, 25.0) == pytest.approx(expected)


def test_a_surface_following_distance_scales_the_profile_to_that_drop():
  """The areas are scaled so the tip sinks exactly the distance asked; 0 is not yet known."""
  well = cor_96_wellplate_360uL_Fb(name="plate")["A1"][0]
  start = well.compute_height_from_volume(200.0)
  segments = _get_container_segments(well, start, 25.0, surface_following_distance=0.3)
  assert _get_profile_drop(segments, start, 25.0) == pytest.approx(0.3, abs=1e-4)
  assert _get_container_segments(well, start, 25.0, surface_following_distance=0.0) == []
  with pytest.raises(ValueError, match="liquid height and piston volume"):
    _get_container_segments(well, surface_following_distance=0.3)


def test_container_segments_start_at_z_minimum_as_the_firmware_counts_them():
  """Segment 0 begins at z_minimum: cut inside an interval, on a knot, and extended below it."""
  well = cor_96_wellplate_360uL_Fb(name="plate")["A1"][0]
  whole = _get_container_segments(well)
  inside = _get_container_segments(well, profile_start=1.0)
  assert inside[0].height == pytest.approx(1.69 - 1.0)
  assert inside[0].area_bottom == pytest.approx(whole[1].area_bottom)
  assert len(inside) == len(whole) - 1
  on_knot = _get_container_segments(well, profile_start=1.69)
  assert on_knot[0].height == pytest.approx(whole[2].height)
  below = _get_container_segments(well, profile_start=-0.5)
  assert below[0].height == pytest.approx(whole[0].height + 0.5)
  with pytest.raises(ValueError, match="above the profile"):
    _get_container_segments(well, profile_start=20.0)


def test_a_surface_following_distance_counts_from_z_minimum():
  """Scaled from where the firmware starts the profile, the tip still sinks the distance asked."""
  well = cor_96_wellplate_360uL_Fb(name="plate")["A1"][0]
  start = well.compute_height_from_volume(200.0)
  segments = _get_container_segments(
    well, start, 25.0, surface_following_distance=0.3, profile_start=2.0
  )
  assert _get_profile_drop(segments, start - 2.0, 25.0) == pytest.approx(0.3, abs=1e-4)


def test_a_containers_top_is_its_own_top_on_the_deck():
  """The top, and z_air above it, is the container's top: its material thickness counted once."""
  deck = PrepDeck()
  glass = PetriDish(name="glass", diameter=77.0, height=86.0, material_z_thickness=11.0)
  deck[6].assign_child_by_anchor(glass, parent_anchor=("c", "c", "t"), child_anchor=("c", "c", "b"))
  plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
  azenta = deck[2] = azenta_96_wellplate_200uL_Vb_4titudeframestar(name="azenta")
  wells = [plate.get_well("A1"), azenta.get_well("A1")]
  for container in [glass, *wells]:
    top = container.get_location_wrt(deck, "c", "c", "t").z
    geometry = _absolute_z_from_well(container, deck)
    assert geometry.top_of_well == pytest.approx(top)
    assert geometry.z_air == pytest.approx(top + 2.0)
  assert _absolute_z_from_well(glass, deck).top_of_well == pytest.approx(99.5)


def _probe_liquid_setup():
  """A simulated Prep with a plate and a dish without height-volume functions.

  Both channels carry a tip.
  """
  deck = PrepDeck()
  tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
  plate = deck[4] = cor_96_wellplate_360uL_Fb(name="plate")
  dish = PetriDish(name="dish", diameter=77.0, height=20.0, material_z_thickness=2.0)
  deck[6].assign_child_resource(dish, location=Coordinate(20, 5, 0))
  return PrepSimulationDriver(deck=deck), tip_rack, plate, dish


def test_probe_liquid_heights_deals_the_containers_in_cycles_and_rises_to_safe_z():
  """Four wells on two channels: two cycles, each channel's seek in each; left at Z safety."""

  async def _t():
    p, tip_rack, plate, _ = _probe_liquid_setup()
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(tip_rack["A1:B1"], use_channels=[0, 1])
    sent: List[Any] = []
    send = p.send_command

    async def recording(command, *args, **kwargs):
      sent.append(command)
      return await send(command, *args, **kwargs)

    p.send_command = recording  # type: ignore[method-assign]
    wells = plate["A1:D1"]
    heights = await p.pipettes.probe_liquid_heights(wells)
    # The simulator meets the plate as a solid, at its top.
    top = plate.get_location_wrt(p.deck, "c", "c", "t").z
    tops = [top - w.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z for w in wells]
    assert heights == pytest.approx(tops, abs=0.01)
    seeks = [c.dest.node for c in sent if isinstance(c, PrepCmd.PrepZAxisSeekCapacitiveLld)]
    assert len(seeks) == 4 and len(set(seeks)) == 2
    assert isinstance(sent[-2], PrepCmd.PrepMoveZUpToSafe)
    # The deprecated `resource_offsets` warns and moves the channels as `offsets` does.
    offsets = [Coordinate(1.0, 0, 0)] * 4
    for probe in (p.pipettes.probe_liquid_heights, p.pipettes.probe_liquid_volumes):
      sent.clear()
      await probe(wells, offsets=offsets)
      given = [c for c in sent if isinstance(c, PrepCmd.PrepMoveToPosition)]
      sent.clear()
      with pytest.warns(DeprecationWarning):
        await probe(wells, resource_offsets=offsets)
      moves = [c for c in sent if isinstance(c, PrepCmd.PrepMoveToPosition)]
      assert moves == given, probe.__name__
    await p.stop()

  _run(_t())


def test_probe_liquid_volumes_refuses_a_container_without_height_volume_functions():
  """Refused before anything moves."""

  async def _t():
    p, tip_rack, _, dish = _probe_liquid_setup()
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(tip_rack["A1:B1"], use_channels=[0, 1])
    with pytest.raises(ValueError, match="no height-to-volume function"):
      await p.pipettes.probe_liquid_volumes([dish])
    await p.stop()

  _run(_t())


def test_probe_liquid_heights_refuses_pressure_lld():
  """Pressure LLD has no seek on the Prep: refused before anything moves."""

  async def _t():
    p, tip_rack, plate, _ = _probe_liquid_setup()
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(tip_rack["A1:B1"], use_channels=[0, 1])
    with pytest.raises(ValueError, match="capacitive"):
      await p.pipettes.probe_liquid_heights([plate["A1"][0]], lld_mode=Pipettes.LLDMode.PRESSURE)
    await p.stop()

  _run(_t())


def _aspirate_following_setup():
  """A simulated Prep with a tip on channel 0 and a Corning 3603 well of 200 uL."""
  deck = PrepDeck()
  tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
  plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
  return PrepSimulationDriver(deck=deck), tip_rack, plate


def test_aspirate_sends_the_containers_profile_from_z_minimum():
  """No segments and tube_radius 0 by default; under auto the well's own profile, from z_minimum."""

  async def _t():
    p, tip_rack, plate = _aspirate_following_setup()
    await p.setup()
    assert p.pipettes is not None
    well = plate.get_item("A1")
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    sent = _record(p)
    floor = well.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z + 1.0
    await p.pipettes.aspirate(
      [well],
      piston_volumes=[20.0],
      use_channels=[0],
      liquid_heights=[3.0],
      minimum_allowed_z_positions_during=[floor],
    )
    entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
    assert (entry.container_description, entry.common.tube_radius) == ([], 0.0)
    await p.pipettes.dispense([well], piston_volumes=[20.0], use_channels=[0], liquid_heights=[3.0])
    sent.clear()
    await p.pipettes.aspirate(
      [well],
      piston_volumes=[20.0],
      use_channels=[0],
      liquid_heights=[3.0],
      lld_mode=Pipettes.LLDMode.OFF,
      auto_surface_following=True,
      minimum_allowed_z_positions_during=[floor],
    )
    entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
    expected = _get_container_segments(well, profile_start=1.0)
    assert [(s.area_bottom, s.height) for s in entry.container_description] == [
      (pytest.approx(s.area_bottom), pytest.approx(s.height)) for s in expected
    ]
    await p.stop()

  _run(_t())


def test_aspirate_scales_the_profile_to_a_surface_following_distance():
  """A distance scales the profile so the tip sinks exactly that; 0 sends none and tube_radius 0."""

  async def _t():
    p, tip_rack, plate = _aspirate_following_setup()
    await p.setup()
    assert p.pipettes is not None
    well = plate.get_item("A1")
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    sent = _record(p)
    await p.pipettes.aspirate(
      [well],
      piston_volumes=[20.0],
      use_channels=[0],
      liquid_heights=[3.0],
      surface_following_distances=[0.5],
    )
    entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
    assert _get_profile_drop(entry.container_description, 3.0, 20.0) == pytest.approx(0.5, abs=1e-3)
    await p.pipettes.dispense([well], piston_volumes=[20.0], use_channels=[0], liquid_heights=[3.0])
    sent.clear()
    await p.pipettes.aspirate(
      [well],
      piston_volumes=[20.0],
      use_channels=[0],
      liquid_heights=[3.0],
      surface_following_distances=[0.0],
    )
    entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
    assert entry.container_description == []
    assert entry.common.tube_radius == 0.0
    with pytest.raises(ValueError, match="surface_following_distances length"):
      await p.pipettes.aspirate(
        [well],
        piston_volumes=[20.0],
        use_channels=[0],
        liquid_heights=[3.0],
        surface_following_distances=[0.5, 0.5],
      )
    await p.stop()

  _run(_t())


def test_aspirate_auto_surface_following_searches_capacitive_and_sends_the_profile():
  """lld_mode None under auto searches the surface; the draw sends the well's profile as it is."""

  async def _t():
    set_volume_tracking(True)
    try:
      p, tip_rack, plate = _aspirate_following_setup()
      await p.setup()
      assert p.pipettes is not None
      well = plate.get_item("A1")
      well.tracker.set_volume(200.0)
      await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
      sent = _record(p)
      await p.pipettes.aspirate(
        [well], piston_volumes=[20.0], use_channels=[0], auto_surface_following=True
      )
      assert any(isinstance(c, PrepCmd.PrepZAxisSeekCapacitiveLld) for c in sent)
      entry = next(c for c in sent if isinstance(c, _ASPIRATE_COMMANDS)).aspirate_parameters[0]
      assert entry.container_description != []
      assert entry.common.tube_radius > 0.0
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_auto_surface_following_refused_beside_a_distance_or_without_a_surface():
  """Beside a distance, under OFF without a liquid height, or on a pre-mix: nothing is sent."""

  async def _t():
    p, tip_rack, plate = _aspirate_following_setup()
    await p.setup()
    assert p.pipettes is not None
    well = plate.get_item("A1")
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    sent = _record(p)
    auto_mix = Mix(volume=10.0, repetitions=2, flow_rate=50.0, auto_surface_following=True)
    refused: List[Dict[str, Any]] = [
      {"auto_surface_following": True, "surface_following_distances": [1.0]},
      {"auto_surface_following": True, "lld_mode": Pipettes.LLDMode.OFF},
    ]
    for call in (p.pipettes.aspirate, p.pipettes.dispense):
      for kwargs in refused:
        with pytest.raises(ValueError, match="auto_surface_following"):
          await call([well], piston_volumes=[10.0], use_channels=[0], **kwargs)
    with pytest.raises(ValueError, match="follows no surface"):
      await p.pipettes.aspirate(
        [well], piston_volumes=[10.0], use_channels=[0], liquid_heights=[3.0], pre_mixes=[auto_mix]
      )
    assert not any(isinstance(c, _ASPIRATE_COMMANDS) for c in sent)
    await p.stop()

  _run(_t())


_ASPIRATE_TWO = {"piston_volumes": [20.0, 30.0], "liquid_heights": [3.0, 4.0]}
_ASPIRATE_SEGMENTS = [
  [
    PrepCmd.SegmentDescriptor(area_top=30.0, area_bottom=10.0, height=4.0),
    PrepCmd.SegmentDescriptor(area_top=30.0, area_bottom=30.0, height=6.0),
  ],
  [],
]

# name: (tip volume, where, use_channels, keyword arguments)
_GOLDEN_ASPIRATE_CALLS: Dict[str, Tuple[int, str, Optional[List[int]], Dict[str, Any]]] = {
  "piston volumes, heights": (300, "A1:B1", [0, 1], _ASPIRATE_TWO),
  "class volumes, tracked heights": (300, "A1:B1", [0, 1], {"volumes": [20.0, 30.0]}),
  "50 uL tips, classes given": (
    50,
    "A1:B1",
    [0, 1],
    {"volumes": [10.0, 20.0], "hamilton_liquid_classes": [_WATER_50, _WATER_50]},
  ),
  "channel 0 alone": (300, "A1", [0], {"piston_volumes": [20.0], "liquid_heights": [3.0]}),
  "channel 1 alone": (300, "B1", [1], {"piston_volumes": [20.0], "liquid_heights": [3.0]}),
  "channels given front first": (300, "B1,A1", [1, 0], _ASPIRATE_TWO),
  "use_channels None": (300, "A1:B1", None, _ASPIRATE_TWO),
  "v1": (300, "A1:B1", [0, 1], {**_ASPIRATE_TWO, "command_version": "v1"}),
  "v2 given": (300, "A1:B1", [0, 1], {**_ASPIRATE_TWO, "command_version": "v2"}),
  "capacitive LLD": (
    300,
    "A1:B1",
    [0, 1],
    {"volumes": [10.0, 10.0], "lld_mode": Pipettes.LLDMode.CAPACITIVE},
  ),
  "capacitive LLD, one per container": (
    300,
    "A1:B1",
    [0, 1],
    {"volumes": [10.0, 10.0], "lld_mode": [Pipettes.LLDMode.CAPACITIVE] * 2},
  ),
  "capacitive LLD, v1, sensitivity, immersion": (
    300,
    "A1:B1",
    [0, 1],
    {
      "volumes": [10.0, 10.0],
      "lld_mode": Pipettes.LLDMode.CAPACITIVE,
      "command_version": "v1",
      "clld_sensitivity": 2,
      "immersion_depths": [1.0, 1.5],
    },
  ),
  "mix, immersion": (
    300,
    "A1:B1",
    [0, 1],
    {
      **_ASPIRATE_TWO,
      "immersion_depths": [1.0, 1.0],
      "pre_mixes": [Mix(20.0, 2, 40.0), None],
      "mix_positions_from_liquid_surface": [1.0, 1.0],
    },
  ),
  "tadm, end height, z_air": (
    300,
    "A1:B1",
    [0, 1],
    {
      **_ASPIRATE_TWO,
      "tadm": PrepCmd.TadmParameters(
        default_values=False,
        limit_curve_index=1,
        recording_mode=PrepCmd.TadmRecordingModes.Errors,
      ),
      "minimum_traverse_height_end": 110.0,
      "z_air": [60.0, 61.0],
    },
  ),
  "z values given, v1": (
    300,
    "A1:B1",
    [0, 1],
    {
      **_ASPIRATE_TWO,
      "command_version": "v1",
      "liquid_heights": [2.97, 3.97],
      "minimum_allowed_z_positions_during": [5.0, 6.0],
    },
  ),
  "times, speeds, volumes given": (
    300,
    "A1:B1",
    [0, 1],
    {
      "volumes": [20.0, 20.0],
      "liquid_heights": [3.0, 4.0],
      "flow_rates": [50.0, None],
      "settling_times": [0.5, 0.5],
      "swap_speeds": [20.0, 20.0],
      "transport_air_volumes": [5.0, 5.0],
      "pre_wetting_volumes": [2.0, 2.0],
      "blow_out_air_volumes": [3.0, None],
    },
  ),
  "offsets of one X": (
    300,
    "A1:B1",
    [0, 1],
    {**_ASPIRATE_TWO, "offsets": [Coordinate(0.5, 0.5, 1.0), Coordinate(0.5, 0, 0)]},
  ),
  "channels sharing a dish": (
    300,
    "dish",
    [0, 1],
    {"piston_volumes": [20.0, 30.0], "liquid_heights": [5.0, 5.0]},
  ),
  "container segments given": (
    300,
    "A1:B1",
    [0, 1],
    {**_ASPIRATE_TWO, "container_segments": _ASPIRATE_SEGMENTS},
  ),
  "surface following distances": (
    300,
    "A1:B1",
    [0, 1],
    {**_ASPIRATE_TWO, "surface_following_distances": [0.0, 2.0]},
  ),
  "pull-out distances": (
    300,
    "A1:B1",
    [0, 1],
    {**_ASPIRATE_TWO, "pull_out_distances_transport_air": [5.0, 7.5]},
  ),
}


async def _capture_aspirate(name: str) -> List[str]:
  """Each aspirate frame a golden call sends: its read timeout, then its bytes as hex.

  The frame is built with source 2.1.65535 and sequence 0. Volume tracking is on, 200 uL a well.
  """
  tip_volume, where, use_channels, kwargs = _GOLDEN_ASPIRATE_CALLS[name]
  set_volume_tracking(True)
  try:
    deck = PrepDeck()
    tip_rack = hamilton_96_tiprack_300uL_NTR if tip_volume == 300 else hamilton_96_tiprack_50uL_NTR
    rack = deck[1] = tip_rack(name="tips", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    dish = PetriDish(name="dish", diameter=77.0, height=30.0, material_z_thickness=2.0)
    deck[6].assign_child_by_anchor(
      dish, parent_anchor=("c", "c", "t"), child_anchor=("c", "c", "b")
    )
    for well in plate.get_all_items():
      well.tracker.set_volume(200.0)
    dish.tracker.set_volume(20000.0)
    containers: List[Container] = (
      [dish, dish] if where == "dish" else [w for part in where.split(",") for w in plate[part]]
    )
    channels = sorted(use_channels if use_channels is not None else range(len(containers)))
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips([rack.get_item(c) for c in channels], use_channels=channels)
    session = p.io._session
    exchange = session.exchange
    frames: List[str] = []

    async def record(command, *args, **kw):
      request = command.request if isinstance(command, _ResolvedPrepCommand) else command
      if isinstance(request, _ASPIRATE_COMMANDS):
        frames.append(f"{kw.get('read_timeout')} {command.build(Address(2, 1, 65535), 0).hex()}")
      return await exchange(command, *args, **kw)

    session.exchange = record  # type: ignore[method-assign]
    await p.pipettes.aspirate(containers, use_channels=use_channels, **kwargs)
  finally:
    set_volume_tracking(False)
  return frames


# name: each aspirate frame's read timeout, then the SHA-256 of its bytes
_GOLDEN_ASPIRATE_FRAMES: Dict[str, List[str]] = {
  "piston volumes, heights": [
    "60.0 d34b19aa5026b601108b7afa88c095527969177958b636629a5b3977dca42625",
  ],
  "class volumes, tracked heights": [
    "60.0 5e4498fb6f853b0a600b987588f7079ea0356128c931a625faa1b3f0db32b3ce",
  ],
  "50 uL tips, classes given": [
    "60.0 b33da9f526a47af435d77ab9b98af04aa5143b470275cf1dbd46abb5356a0abc",
  ],
  "channel 0 alone": [
    "60.0 cd8279908de2940abac21ecb5313c23a984c141872ed5852ef63aa6e7504d0ca",
  ],
  "channel 1 alone": [
    "60.0 99ccd9d4f48d9ab8dd31b1b8f5c817701441b7fa9611ecd5b6780d39f40bb0ee",
  ],
  "channels given front first": [
    "60.0 8b836ef3f1a78450f9a144d4a0e257688eb3a1e76a625aea73264bc080fc7407",
  ],
  "use_channels None": [
    "60.0 d34b19aa5026b601108b7afa88c095527969177958b636629a5b3977dca42625",
  ],
  "v1": [
    "60.0 40061ec37ee4f8640582acbed8b42d9a9109e14f63f3faf17c51bf3f4cf4c904",
  ],
  "v2 given": [
    "60.0 d34b19aa5026b601108b7afa88c095527969177958b636629a5b3977dca42625",
  ],
  "capacitive LLD": [
    "60.0 91ecbf1bdf8e2c0c656cf9db1e64f27cbca498c5a564fd5fc0f5745898a2be87",
  ],
  "capacitive LLD, one per container": [
    "60.0 91ecbf1bdf8e2c0c656cf9db1e64f27cbca498c5a564fd5fc0f5745898a2be87",
  ],
  "capacitive LLD, v1, sensitivity, immersion": [
    "60.0 6aac55aacd4f576f737f4602a646eef0b667a662d0ebb55ed602db1fb85f2fd7",
  ],
  "mix, immersion": [
    "60.0 c521cae3a7d89e28b2c9c848dc40be9e79dfe4e901949487b82b9a68d7037276",
  ],
  "tadm, end height, z_air": [
    "60.0 18d34348c27173c450077e85e96fc74eb84bc830a620e08a6cd1421870ba1261",
  ],
  "z values given, v1": [
    "60.0 cd0e240bd6cb3167e25d1d8a2bdb1c6029e4295946046d36794eb28600384478",
  ],
  "times, speeds, volumes given": [
    "60.0 0774710227a2b858fa918190ada572df727dcc75cc0bddf45f4e42bcd05b60b6",
  ],
  "offsets of one X": [
    "60.0 f694a5e4982d7527e000f06f40f07c56ca1928d52300243cdba9cd821b169cbb",
  ],
  "channels sharing a dish": [
    "60.0 890d762cd6491f0b08e7a2fb24d5ad0269b4b5db9ec4c7cb453f2a23b0b7f667",
  ],
  "container segments given": [
    "60.0 11386713f72237cd7edf3a3edbedcad0d9b1eeace4d5f7349dc857a665789495",
  ],
  "surface following distances": [
    "60.0 22a3f422c303e40378c1229750852ff9a8df32af3ce8d7a79cfafda40d8dba3e",
  ],
  "pull-out distances": [
    "60.0 a32cb723b54718d1be61fc75eb830b91d129b38b3bb29d4b498d420565902e4e",
  ],
}


def _digest(frames: List[str]) -> List[str]:
  """Each frame's read timeout, then the SHA-256 of its bytes."""
  digests = []
  for frame in frames:
    timeout, hexed = frame.split()
    digests.append(f"{timeout} {hashlib.sha256(bytes.fromhex(hexed)).hexdigest()}")
  return digests


def test_aspirate_sends_the_golden_frames():
  """Every golden aspirate call sends exactly the frames and read timeouts recorded for it."""
  assert list(_GOLDEN_ASPIRATE_FRAMES) == list(_GOLDEN_ASPIRATE_CALLS)
  for name, frames in _GOLDEN_ASPIRATE_FRAMES.items():
    assert _digest(asyncio.run(_capture_aspirate(name))) == frames, name
  # The deprecated `resource_offsets` warns and sends what `offsets` does.
  name = "offsets of one X"
  tip_volume, where, use_channels, kwargs = _GOLDEN_ASPIRATE_CALLS[name]
  old = {"resource_offsets" if k == "offsets" else k: v for k, v in kwargs.items()}
  with patch.dict(_GOLDEN_ASPIRATE_CALLS, {name: (tip_volume, where, use_channels, old)}):
    with pytest.warns(DeprecationWarning):
      assert _digest(asyncio.run(_capture_aspirate(name))) == _GOLDEN_ASPIRATE_FRAMES[name]


def _keywords(method: Any) -> List[str]:
  """The keyword-only arguments of a method, in order."""
  parameters = inspect.signature(method).parameters.values()
  return [p.name for p in parameters if p.kind == inspect.Parameter.KEYWORD_ONLY]


def test_aspirate_keywords_are_the_stars_in_its_order_and_the_preps_own_after():
  """Every keyword the STAR's aspirate also has comes first, in the STAR's order."""
  prep, star = _keywords(Pipettes.aspirate), _keywords(STARPipettes.aspirate)
  shared = [name for name in star if name in prep]
  # auto_surface_following sits beside surface_following_distances, among the shared keywords.
  in_order = [name for name in prep if name in star or name != "auto_surface_following"]
  assert in_order[: len(shared)] == shared
  for old in (
    "minimum_allowed_z_position_during",
    "mix",
    "mix_position_from_liquid_surface",
    "z_fluid",
    "z_bottom_search_offset",
    "lld",
    "p_lld",
    "read_timeout",
  ):
    assert old not in prep


def test_aspirate_runs_one_command_per_x_and_books_each_batch_on_its_own():
  """Two X: a move before one command per X; each batch booked on its own, a failed one undone."""

  async def _t():
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      for well in plate.get_all_items():
        well.tracker.set_volume(200.0)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
      tips = [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)]
      sent: List[Any] = []
      at_second: List[float] = []
      fail_second = False
      send = p.send_command

      async def record(command, *args, **kwargs):
        if isinstance(command, _ASPIRATE_COMMANDS) and any(
          isinstance(c, _ASPIRATE_COMMANDS) for c in sent
        ):
          at_second.extend([rear.tracker.volume, front.tracker.volume])
          at_second.append(front.tracker.pending_volume)
          if fail_second:
            sent.append(command)
            raise RuntimeError("refused")
        sent.append(command)
        return await send(command, *args, **kwargs)

      p.send_command = record  # type: ignore[method-assign]
      rear, front = plate.get_item("A1"), plate.get_item("B2")
      heights: Dict[str, Any] = {"piston_volumes": [10.0, 20.0], "liquid_heights": [3.0, 3.0]}
      await p.pipettes.aspirate(
        [rear, front],
        use_channels=[0, 1],
        minimum_traverse_height_during=100.0,
        minimum_traverse_height_end=110.0,
        **heights,
      )
      first, second = [i for i, c in enumerate(sent) if isinstance(c, _ASPIRATE_COMMANDS)]
      for index, well, z_final in ((first, rear, 100.0), (second, front, 110.0)):
        (entry,) = sent[index].aspirate_parameters
        x = well.get_location_wrt(deck, "c", "c", "cavity_bottom").x
        assert entry.aspirate.x_position == pytest.approx(x)
        assert entry.common.z_final == z_final
      moves = [i for i, c in enumerate(sent) if isinstance(c, PrepCmd.PrepMoveToPosition)]
      assert len(moves) == 2 and moves[0] < first < moves[1] < second
      # At the second command the first batch is committed and the second only pending.
      assert at_second == [190.0, 200.0, 180.0]
      assert (rear.tracker.volume, front.tracker.volume) == (190.0, 180.0)

      rear, front = plate.get_item("A5"), plate.get_item("B6")
      sent.clear()
      at_second.clear()
      fail_second = True
      with pytest.raises(RuntimeError, match="refused"):
        await p.pipettes.aspirate([rear, front], use_channels=[0, 1], **heights)
      assert (rear.tracker.volume, front.tracker.volume) == (190.0, 200.0)
      assert front.tracker.pending_volume == 200.0
      assert [tip.tracker.get_used_volume() for tip in tips if tip is not None] == [20.0, 20.0]
      failed = max(i for i, c in enumerate(sent) if isinstance(c, _ASPIRATE_COMMANDS))
      assert any(isinstance(c, PrepCmd.PrepMoveZUpToSafe) for c in sent[failed + 1 :])
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_aspirate_refuses_what_the_model_decides_before_any_command():
  """Each refusal the model can decide is raised with no command sent, not a tip sense or a move."""

  async def _t():
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      rack_300 = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips_300", with_tips=True)
      rack_50 = deck[3] = hamilton_96_tiprack_50uL_NTR(name="tips_50", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      for well in plate.get_all_items():
        well.tracker.set_volume(200.0)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips([rack_300.get_item("A1")], use_channels=[0])
      two = plate["A1:B1"]
      one: Dict[str, Any] = {"use_channels": [0], "piston_volumes": [10.0], "liquid_heights": [3.0]}
      both: Dict[str, Any] = {
        "use_channels": [0, 1],
        "piston_volumes": [10.0, 10.0],
        "liquid_heights": [3.0] * 2,
      }
      searching: Dict[str, Any] = {"use_channels": [0, 1], "piston_volumes": [10.0, 10.0]}
      capacitive, pressure = Pipettes.LLDMode.CAPACITIVE, Pipettes.LLDMode.PRESSURE
      sent = _record(p)
      refusals: List[Tuple[Any, str, Sequence[Container], Dict[str, Any]]] = [
        (NoTipError, "no tip is mounted", two, both),
      ]
      for error, match, containers, kwargs in refusals:
        with pytest.raises(error, match=match):
          await p.pipettes.aspirate(containers, **kwargs)
        assert sent == [], match
      await p.pipettes.pick_up_tips([rack_50.get_item("B1")], use_channels=[1])
      sent.clear()
      refusals = [
        (ValueError, "no liquid class", two, {"use_channels": [0, 1], "volumes": [10.0, 10.0]}),
        (ValueError, "one distinct channel", two, {**both, "use_channels": [0, 0]}),
        (ValueError, "3 containers for 2 channels", plate["A1:C1"], {"piston_volumes": [1.0] * 3}),
        (ValueError, "flow_rates length", plate["A1"], {**one, "flow_rates": [50.0, 50.0]}),
        (ValueError, "flow_rates must be above 0", plate["A1"], {**one, "flow_rates": [0.0]}),
        (ValueError, "clot detection", plate["A1"], {**one, "clot_detection_heights": [1.5]}),
        (
          ValueError,
          "one of z_air and pull_out",
          plate["A1"],
          {**one, "z_air": [60.0], "pull_out_distances_transport_air": [5.0]},
        ),
        (ValueError, "outside channel", two, {**both, "minimum_traverse_height_end": 200.0}),
        (TooLittleVolumeError, "room for", two, {**both, "piston_volumes": [10.0, 70.0]}),
        (
          NotImplementedError,
          "PRESSURE LLD is not supported",
          two,
          {**searching, "lld_mode": pressure},
        ),
        (ValueError, "must be LLDMode", two, {**both, "lld_mode": [capacitive, "capacitive"]}),
        (ValueError, "1 lld modes for 2", two, {**both, "lld_mode": [capacitive]}),
        (
          ValueError,
          "finds the surface or the floor itself",
          two,
          {**both, "lld_mode": capacitive},
        ),
        (ValueError, "cannot be mixed", two, {**both, "lld_mode": [capacitive, pressure]}),
      ]
      for error, match, containers, kwargs in refusals:
        with pytest.raises(error, match=match):
          await p.pipettes.aspirate(containers, **kwargs)
        assert sent == [], match
      set_volume_tracking(False)
      with pytest.raises(RuntimeError, match="nothing knows where its liquid is"):
        await p.pipettes.aspirate(two, use_channels=[0, 1], piston_volumes=[10.0, 10.0])
      assert sent == []
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_aspirate_sends_one_command_per_lld_mode():
  """Modes OFF and CAPACITIVE at one X: one command each, both without the firmware's LLD."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    sent = _record(p, only=_ASPIRATE_COMMANDS)
    await p.pipettes.aspirate(
      plate["A1:B1"],
      use_channels=[0, 1],
      piston_volumes=[10.0, 20.0],
      liquid_heights=[3.0, None],
      lld_mode=[Pipettes.LLDMode.OFF, Pipettes.LLDMode.CAPACITIVE],
    )
    assert [type(c) for c in sent] == [PrepCmd.PrepAspirateNoLldMonitoringV2] * 2
    assert [len(c.aspirate_parameters) for c in sent] == [1, 1]
    await p.stop()

  _run(_t())


def _empty_setup(second_session: bool):
  """A simulated Prep with a 50 uL tip rack; every command recorded with the link it went on."""
  deck = PrepDeck()
  rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
  p = PrepSimulationDriver(deck=deck)
  if second_session:
    p._second_io = _SimulatedIO(p)
  sent: List[Tuple[str, Any]] = []
  main_send, second_send = p.send_command, p.send_command_on_second_session

  async def on_main(command, *args, **kwargs):
    sent.append(("main", command))
    return await main_send(command, *args, **kwargs)

  async def on_second(command, *args, **kwargs):
    sent.append(("second", command))
    return await second_send(command, *args, **kwargs)

  p.send_command = on_main  # type: ignore[method-assign]
  p.send_command_on_second_session = on_second  # type: ignore[method-assign]
  return p, rack, sent


def test_empty_tip_moves_the_piston_to_rest_on_its_own_drive_and_empties_the_tracker():
  """`DDrive.MoveAbsolute(0.0, flow_rate)` on the channel's own drive; the tip's tracker to 0."""

  async def _t():
    p, rack, sent = _empty_setup(False)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    tip = p.pipettes.get_mounted_tip(1)
    assert tip is not None
    tip.tracker.set_volume(20.0)
    sent.clear()
    await p.pipettes.empty_tip(1, flow_rate=100.0)
    (move,) = [c for _, c in sent if isinstance(c, PrepCmd.PrepDDriveMoveAbsolute)]
    assert move.dest == p.pipettes.channels[1].ddrive
    assert (move.volume, move.speed) == (0.0, 100.0)
    assert tip.tracker.get_used_volume() == 0.0
    await p.stop()

  _run(_t())


def test_empty_tip_refuses_a_position_other_than_rest_and_a_flow_rate_of_0():
  """Above 0 is not emptying; below 0 is not verified on the Prep. Nothing is sent."""

  async def _t():
    p, rack, sent = _empty_setup(False)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    sent.clear()
    for kwargs, match in (
      ({"channel": 0, "position": 5.0}, "at most 0.0"),
      ({"channel": 0, "position": -5.0}, "not verified"),
      ({"channel": 0, "flow_rate": 0.0}, "flow_rate"),
      ({"channel": 2}, "channel must be"),
    ):
      with pytest.raises(ValueError, match=match):
        await p.pipettes.empty_tip(**kwargs)
    with pytest.raises(ValueError, match="named once"):
      await p.pipettes.empty_tips([0, 0])
    assert [c for _, c in sent if isinstance(c, PrepCmd.PrepDDriveMoveAbsolute)] == []
    await p.stop()

  _run(_t())


@pytest.mark.parametrize("second_session", [False, True])
def test_empty_tips_empties_every_channel_holding_a_tip(second_session):
  """By default every channel sensing a tip; the second on the second session, if there is one."""

  async def _t():
    p, rack, sent = _empty_setup(second_session)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    sent.clear()
    with patch.object(p.pipettes, "sense_tip_presence", AsyncMock(return_value=[True, True])):
      await p.pipettes.empty_tips()
    moves = [(link, c) for link, c in sent if isinstance(c, PrepCmd.PrepDDriveMoveAbsolute)]
    links = {c.dest: link for link, c in moves}
    assert len(moves) == 2 and set(links) == {ch.ddrive for ch in p.pipettes.channels}
    assert links[p.pipettes.channels[0].ddrive] == "main"
    assert links[p.pipettes.channels[1].ddrive] == ("second" if second_session else "main")
    await p.stop()

  _run(_t())


def test_consolidating_moves_the_last_tips_into_the_first_empty_spots_two_at_a_time():
  """Ten tips at the end of a rack go to its first ten spots: five pairs, one column each.

  Spots 9 mm apart in one column are taken in one move, the channels' closest spacing.
  """

  async def _t():
    p, rack, sent = _empty_setup(False)
    set_tip_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      rack.set_tip_state([index >= 86 for index in range(96)])
      tips = [spot.tracker.get_tip() for spot in rack.get_all_items()[86:]]
      sent.clear()
      await p.pipettes.consolidate_tip_inventory([rack])
      spots = rack.get_all_items()
      assert [spot.has_tip() for spot in spots] == [True] * 10 + [False] * 86
      assert [spot.tracker.get_tip() for spot in spots[:10]] == tips
      assert all(p.pipettes.get_mounted_tip(ch) is None for ch in range(p.pipettes.num_channels))
      picked = [c for _, c in sent if isinstance(c, PrepCmd.PrepPickUpTips)]
      dropped = [c for _, c in sent if isinstance(c, PrepCmd.PrepDropTips)]
      assert [len(c.tip_positions) for c in picked] == [2] * 5
      assert [len(c.tip_positions) for c in dropped] == [2] * 5
    finally:
      set_tip_tracking(False)
    await p.stop()

  _run(_t())


def test_consolidating_a_rack_that_mixes_tip_models_is_refused_with_nothing_sent():
  """The planner refuses a rack holding two tip models; no pick-up is sent."""

  async def _t():
    p, rack, sent = _empty_setup(False)
    set_tip_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      rack.set_tip_state([index >= 90 for index in range(96)])
      rack.get_item("H12").tracker.remove_tip()
      rack.get_item("H12").tracker.add_tip(hamilton_tip_300uL("other"))
      sent.clear()
      with pytest.raises(ValueError, match="mixed tip models"):
        await p.pipettes.consolidate_tip_inventory([rack])
      assert [c for _, c in sent if isinstance(c, PrepCmd.PrepPickUpTips)] == []
    finally:
      set_tip_tracking(False)
    await p.stop()

  _run(_t())


def _probe_setup():
  """A simulated Prep over a full 50 uL rack; every pick-up and drop recorded."""
  deck = PrepDeck()
  rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
  p = PrepSimulationDriver(deck=deck)
  sent = _record(p, only=(PrepCmd.PrepPickUpTips, PrepCmd.PrepDropTips), names=True)
  return p, rack, sent


_ZTOUCH = Pipettes.LLDMode.ZTOUCH


def _ztouch_setup(second_session: bool, touch: Optional[float]):
  """A simulated Prep whose seeks for a floor answer `touch` mm under the modelled cavity bottom.

  None answers as an untouched search does: a detection about 1 mm below its end. Every command
  is recorded with the link it went on.
  """
  deck = PrepDeck()
  rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
  plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
  p = PrepSimulationDriver(deck=deck)
  if second_session:
    p._second_io = _SimulatedIO(p)
  sent: List[Tuple[str, Any]] = []
  main_send, second_send = p.send_command, p.send_command_on_second_session

  def answer(command: Any) -> PrepCmd.PrepZAxisSeekObstacle.Response:
    # The search ends 10 mm under the modelled cavity bottom.
    end = command.end_position
    met = end - 0.9 if touch is None else end + 10.0 - touch
    return PrepCmd.PrepZAxisSeekObstacle.Response(obstacle_detected=True, position=met)

  async def on_main(command, *args, **kwargs):
    sent.append(("main", command))
    if isinstance(command, PrepCmd.PrepZAxisSeekObstacle):
      return answer(command)
    return await main_send(command, *args, **kwargs)

  async def on_second(command, *args, **kwargs):
    sent.append(("second", command))
    if isinstance(command, PrepCmd.PrepZAxisSeekObstacle):
      return answer(command)
    return await second_send(command, *args, **kwargs)

  p.send_command = on_main  # type: ignore[method-assign]
  p.send_command_on_second_session = on_second  # type: ignore[method-assign]
  return p, rack, plate, sent


@pytest.mark.parametrize("second_session", [False, True])
def test_aspirate_on_ztouch_touches_each_floor_then_draws_just_off_it_without_lld(second_session):
  """Each channel's seek on its own link, both before the draw; the draw 0.2 mm off the floor."""

  async def _t():
    p, rack, plate, sent = _ztouch_setup(second_session, touch=0.3)
    set_volume_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
      wells = plate["A1:B1"]
      wells[0].tracker.set_volume(5.0)
      wells[1].tracker.set_volume(200.0)
      sent.clear()
      with (
        patch.object(pipettes_logger, "warning") as warning,
        patch.object(pipettes_logger, "info") as info,
      ):
        await p.pipettes.aspirate(
          wells, use_channels=[0, 1], piston_volumes=[10.0, 10.0], lld_mode=_ZTOUCH
        )
      warned = " ".join(str(c.args) for c in warning.call_args_list)
      assert "aspirate on Z touch" in warned and "50 uL tips" in warned
      assert any("the rest is air" in str(c.args) for c in info.call_args_list)
      seeks = [(link, c) for link, c in sent if isinstance(c, PrepCmd.PrepZAxisSeekObstacle)]
      assert [link for link, _ in seeks] == (["main", "second"] if second_session else ["main"] * 2)
      assert [c.dest for _, c in seeks] == [p.pipettes.channels[ch].zaxis for ch in (0, 1)]
      commands = [c for _, c in sent]
      (draw,) = [c for c in commands if isinstance(c, _ASPIRATE_COMMANDS)]
      assert isinstance(draw, PrepCmd.PrepAspirateNoLldMonitoringV2)
      assert commands.index(draw) > commands.index(seeks[-1][1])
      for entry, well in zip(draw.aspirate_parameters, wells):
        floor = well.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z - 0.3
        assert entry.no_lld.z_fluid == pytest.approx(floor + 0.2)
        assert entry.common.z_minimum == pytest.approx(floor + 0.2)
      # A1 held 5 uL: it gives those, and the tip takes the rest as air.
      assert [w.tracker.get_used_volume() for w in wells] == [0.0, 190.0]
      tips = [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)]
      assert [t.tracker.get_used_volume() for t in tips if t is not None] == [5.0, 10.0]
    finally:
      set_volume_tracking(False)
    await p.stop()

  _run(_t())


def test_parallel_ztouch_seeks_set_off_in_a_cascade_lowest_channel_first():
  """With a second session the seeks start `ztouch_cascade_interval` apart, channel 0 first."""

  async def _t():
    p, rack, plate, sent = _ztouch_setup(True, touch=0.3)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    p.pipettes.ztouch_cascade_interval = 0.2
    started: Dict[Any, float] = {}
    main_send, second_send = p.send_command, p.send_command_on_second_session

    async def on_main(command, *args, **kwargs):
      if isinstance(command, PrepCmd.PrepZAxisSeekObstacle):
        started[command.dest] = time.monotonic()
      return await main_send(command, *args, **kwargs)

    async def on_second(command, *args, **kwargs):
      if isinstance(command, PrepCmd.PrepZAxisSeekObstacle):
        started[command.dest] = time.monotonic()
      return await second_send(command, *args, **kwargs)

    p.send_command = on_main  # type: ignore[method-assign]
    p.send_command_on_second_session = on_second  # type: ignore[method-assign]
    floors = await p.pipettes._probe_batch_floors(
      ChannelBatch(
        x_position=plate["A1"][0].get_location_wrt(p.deck, "c", "c", "c").x,
        indices=[0, 1],
        channels=[1, 0],
      ),
      z_cavity_bottom=[
        plate[w][0].get_location_wrt(p.deck, "c", "c", "cavity_bottom").z for w in ("B1", "A1")
      ],
      z_top=[plate[w][0].get_location_wrt(p.deck, "c", "c", "t").z for w in ("B1", "A1")],
      search_speed=10.0,
    )
    rear, front = (p.pipettes.channels[ch].zaxis for ch in (0, 1))
    assert started[front] - started[rear] >= 0.19
    assert all(len(v) == 1 and v[0] is not None for v in floors.values())
    await p.stop()

  _run(_t())


def test_aspirate_on_ztouch_refuses_an_untouched_floor_with_nothing_drawn():
  """A seek that reaches its end untouched refuses the batch before its draw; a height beside
  ZTOUCH is refused before anything is sent."""

  async def _t():
    p, rack, plate, sent = _ztouch_setup(second_session=True, touch=None)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    wells = plate["A1:B1"]
    sent.clear()
    with pytest.raises(ValueError, match="finds the surface or the floor itself"):
      await p.pipettes.aspirate(
        wells, piston_volumes=[5.0, 5.0], liquid_heights=[2.0, None], lld_mode=_ZTOUCH
      )
    assert sent == []
    with pytest.raises(RuntimeError, match="channel 0 met no floor in plate_well_A1"):
      await p.pipettes.aspirate(wells, piston_volumes=[5.0, 5.0], lld_mode=_ZTOUCH)
    commands = [c for _, c in sent]
    seeks = [i for i, c in enumerate(commands) if isinstance(c, PrepCmd.PrepZAxisSeekObstacle)]
    assert len(seeks) == 2
    assert not any(isinstance(c, _ASPIRATE_COMMANDS) for c in commands)
    assert any(isinstance(c, PrepCmd.PrepMoveZUpToSafe) for c in commands[seeks[-1] :])
    tips = [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)]
    assert [t.tracker.get_used_volume() for t in tips if t is not None] == [0.0, 0.0]
    await p.stop()

  _run(_t())


def test_aspirate_runs_ztouch_and_off_in_batches_of_their_own():
  """ZTOUCH beside OFF at one X: a command each, both without LLD; only the ZTOUCH one seeks."""

  async def _t():
    p, rack, plate, sent = _ztouch_setup(second_session=False, touch=0.2)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    wells = plate["A1:B1"]
    sent.clear()
    await p.pipettes.aspirate(
      wells,
      use_channels=[0, 1],
      piston_volumes=[5.0, 5.0],
      liquid_heights=[None, 3.0],
      lld_mode=[_ZTOUCH, Pipettes.LLDMode.OFF],
    )
    commands = [c for _, c in sent]
    seeks = [c for c in commands if isinstance(c, PrepCmd.PrepZAxisSeekObstacle)]
    assert [c.dest for c in seeks] == [p.pipettes.channels[0].zaxis]
    draws = [c for c in commands if isinstance(c, _ASPIRATE_COMMANDS)]
    assert [type(c) for c in draws] == [PrepCmd.PrepAspirateNoLldMonitoringV2] * 2
    bottoms = [w.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z for w in wells]
    heights = sorted(e.no_lld.z_fluid for c in draws for e in c.aspirate_parameters)
    # The touched floor 0.2 under the model, the draw 0.2 over it.
    assert heights == pytest.approx(sorted([bottoms[0] - 0.2 + 0.2, bottoms[1] + 3.0]))
    await p.stop()

  _run(_t())


_DISPENSE_COMMANDS: Tuple[Any, ...] = (
  PrepCmd.PrepDispenseNoLld,
  PrepCmd.PrepDispenseWithLld,
  PrepCmd.PrepDispenseNoLldV2,
  PrepCmd.PrepDispenseWithLldV2,
)
_CAPACITIVE = Pipettes.LLDMode.CAPACITIVE


def test_dispense_follows_nothing_by_default_a_distance_as_scaled_and_the_profile_under_auto():
  """By default no segments and tube_radius 0; a distance scales the profile so the tip rises
  exactly that; auto sends the profile as it is."""

  async def _t():
    p, tip_rack, plate = _aspirate_following_setup()
    await p.setup()
    assert p.pipettes is not None
    well = plate.get_item("A1")
    await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
    await p.pipettes.aspirate([well], piston_volumes=[30.0], use_channels=[0], liquid_heights=[3.0])
    sent = _record(p)
    runs: List[Dict[str, Any]] = [
      {},
      {"surface_following_distances": [0.4]},
      {"lld_mode": Pipettes.LLDMode.OFF, "auto_surface_following": True},
    ]
    for kwargs in runs:
      await p.pipettes.dispense(
        [well], piston_volumes=[10.0], use_channels=[0], liquid_heights=[3.0], **kwargs
      )
    default, scaled, auto = [
      c.dispense_parameters[0] for c in sent if isinstance(c, _DISPENSE_COMMANDS)
    ]
    assert (default.container_description, default.common.tube_radius) == ([], 0.0)
    assert _get_profile_drop(scaled.container_description, 3.0 + 0.4, 10.0) == pytest.approx(
      0.4, abs=1e-3
    )
    assert auto.container_description != [] and auto.common.tube_radius > 0.0
    await p.stop()

  _run(_t())


_SEGMENTS = [
  [
    PrepCmd.SegmentDescriptor(area_top=30.0, area_bottom=10.0, height=4.0),
    PrepCmd.SegmentDescriptor(area_top=30.0, area_bottom=30.0, height=6.0),
  ],
  [],
]
_WATER_JET = get_star_liquid_class(1000, False, True, False, Liquid.WATER, True, True)
_WATER_300 = get_star_liquid_class(
  hamilton_tip_300uL("t").maximal_volume, False, True, False, Liquid.WATER, False, False
)
_TWO = [10.0, 20.0]
# A well of the golden plate; its cavity bottom is 7.03 mm above the deck
_PLATE_WELL = cor_96_wellplate_360uL_Fb(name="plate")["A1"][0]


def _as_piston_volumes(
  classes: List[Optional[HamiltonLiquidClass]], volumes: List[float], corrected: List[bool]
) -> Dict[str, List[Optional[float]]]:
  """The piston-volume dispense arguments that send what `volumes` with `classes` would."""
  return {
    "piston_volumes": [
      c.compute_corrected_volume(v) if c is not None and k else v
      for c, v, k in zip(classes, volumes, corrected)
    ],
    "flow_rates": [None if c is None else c.dispense_flow_rate for c in classes],
    "settling_times": [None if c is None else c.dispense_settling_time for c in classes],
    "swap_speeds": [None if c is None else c.dispense_swap_speed for c in classes],
    "transport_air_volumes": [
      None if c is None else c.dispense_air_transport_volume for c in classes
    ],
    "stop_back_volumes": [None if c is None else c.dispense_stop_back_volume for c in classes],
    "cut_off_speeds": [None if c is None else c.dispense_stop_flow_rate for c in classes],
  }


# name: (tip volume, where, volumes, use_channels, keyword arguments)
_GOLDEN_DISPENSE_CALLS: Dict[
  str, Tuple[int, str, Optional[List[float]], Optional[List[int]], Dict]
] = {
  "both channels, class defaults": (300, "A1:B1", _TWO, [0, 1], {}),
  "channel 0 alone": (300, "A1", [10.0], [0], {}),
  "channel 1 alone": (300, "B1", [10.0], [1], {}),
  "channels given front first": (300, "B1,A1", _TWO, [1, 0], {}),
  "use_channels None": (300, "A1:B1", _TWO, None, {}),
  "v1": (300, "A1:B1", _TWO, [0, 1], {"command_version": "v1"}),
  "v2 given": (300, "A1:B1", _TWO, [0, 1], {"command_version": "v2"}),
  "capacitive LLD": (300, "A1:B1", _TWO, [0, 1], {"lld_mode": _CAPACITIVE}),
  "capacitive LLD, v1": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"lld_mode": _CAPACITIVE, "command_version": "v1"},
  ),
  "LLD with clld_sensitivity": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"lld_mode": _CAPACITIVE, "clld_sensitivity": 2},
  ),
  "LLD with heights given, v1": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {
      "lld_mode": _CAPACITIVE,
      "minimum_allowed_z_positions_during": [5.0, 6.0],
      "minimum_traverse_height_end": 100.0,
      "z_air": [60.0, 61.0],
      "command_version": "v1",
    },
  ),
  "lld_mode all OFF": (300, "A1:B1", _TWO, [0, 1], {"lld_mode": Pipettes.LLDMode.OFF}),
  "heights, offsets, flow rates, blow-out air": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {
      "liquid_heights": [3.0, None],
      "offsets": [Coordinate(0.5, -0.5, 1.0), Coordinate.zero()],
      "flow_rates": [50.0, None],
      "blow_out_air_volumes": [0.0, None],
    },
  ),
  "heights finer than the location keeps": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"liquid_heights": [3.12345, 1.00006]},
  ),
  "immersion": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"liquid_heights": [3.0, 4.0], "immersion_depths": [1.0, 1.5]},
  ),
  "capacitive LLD, immersion": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"lld_mode": _CAPACITIVE, "immersion_depths": [1.0, 1.5]},
  ),
  "pull-out distances": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"liquid_heights": [3.0, 4.0], "pull_out_distances_transport_air": [5.0, 7.5]},
  ),
  "z values given": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {
      "minimum_traverse_height_end": 100.0,
      "liquid_heights": [2.97, 3.97],
      "z_air": [60.0, 61.0],
      "minimum_allowed_z_positions_during": [5.0, 6.0],
    },
  ),
  "times, speeds, volumes given": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {
      "settling_times": [0.5, 1.5],
      "transport_air_volumes": [2.0, 3.0],
      "swap_speeds": [20.0, 25.0],
      "stop_back_volumes": [1.0, 2.0],
      "cut_off_speeds": [30.0, 40.0],
    },
  ),
  "container segments": (300, "A1:B1", _TWO, [0, 1], {"container_segments": _SEGMENTS}),
  "container segments, v1": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"container_segments": _SEGMENTS, "command_version": "v1"},
  ),
  "container segments of the profile": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {"container_segments": [_get_container_segments(_PLATE_WELL)] * 2},
  ),
  "container segments of the profile, v1, z_minimum": (
    300,
    "A1:B1",
    _TWO,
    [0, 1],
    {
      "container_segments": [
        _get_container_segments(_PLATE_WELL, profile_start=5.0 - 7.03),
        _get_container_segments(_PLATE_WELL, profile_start=6.0 - 7.03),
      ],
      "command_version": "v1",
      "minimum_allowed_z_positions_during": [5.0, 6.0],
    },
  ),
  "liquid classes given": (
    300,
    "A1:B1",
    None,
    [0, 1],
    _as_piston_volumes([_WATER_JET, None], _TWO, [True, True]),
  ),
  "volume correction off": (
    300,
    "A1:B1",
    None,
    [0, 1],
    _as_piston_volumes([_WATER_300, _WATER_300], _TWO, [False, True]),
  ),
  "no class for the tip": (50, "A1:B1", None, [0, 1], {"piston_volumes": _TWO}),
  "piston volumes, one lld_mode": (
    50,
    "A1:B1",
    None,
    None,
    {"piston_volumes": [5.0, 10.0], "lld_mode": Pipettes.LLDMode.OFF},
  ),
  "channels sharing a dish": (300, "dish", _TWO, [0, 1], {"liquid_heights": [5.0, 5.0]}),
}


async def _capture_dispense(name: str) -> List[str]:
  """Each dispense frame a golden call sends: its read timeout, then its bytes as hex.

  The frame is built with source 2.1.65535 and sequence 0.
  """
  tip_volume, where, vols, use_channels, kwargs = _GOLDEN_DISPENSE_CALLS[name]
  deck = PrepDeck()
  tip_rack = hamilton_96_tiprack_300uL_NTR if tip_volume == 300 else hamilton_96_tiprack_50uL_NTR
  rack = deck[1] = tip_rack(name="tips", with_tips=True)
  plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
  dish = PetriDish(name="dish", diameter=77.0, height=30.0, material_z_thickness=2.0)
  deck[6].assign_child_by_anchor(dish, parent_anchor=("c", "c", "t"), child_anchor=("c", "c", "b"))
  containers: List[Container] = (
    [dish, dish] if where == "dish" else [w for part in where.split(",") for w in plate[part]]
  )
  channels = sorted(use_channels if use_channels is not None else range(len(containers)))
  p = PrepSimulationDriver(deck=deck)
  await p.setup()
  assert p.pipettes is not None
  await p.pipettes.pick_up_tips([rack.get_item(c) for c in channels], use_channels=channels)
  session = p.io._session
  exchange = session.exchange
  frames: List[str] = []

  async def record(command, *args, **kw):
    request = command.request if isinstance(command, _ResolvedPrepCommand) else command
    if isinstance(request, _DISPENSE_COMMANDS):
      frames.append(f"{kw.get('read_timeout')} {command.build(Address(2, 1, 65535), 0).hex()}")
    return await exchange(command, *args, **kw)

  session.exchange = record  # type: ignore[method-assign]
  await p.pipettes.dispense(
    containers=containers, volumes=vols, use_channels=use_channels, **kwargs
  )
  await p.stop()
  return frames


_GOLDEN_DISPENSE_FRAMES: Dict[str, List[str]] = {
  "both channels, class defaults": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "channel 0 alone": [
    "60.0 "
    "54010630000002000100ffff00e0010000100000021350010000000001032a0000011f0030011e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e0014001701020001000500020000002000040001000000",
  ],
  "channel 1 alone": [
    "60.0 "
    "54010630000002000100ffff00e0010000100000021350010000000001032a0000011f0030011e002c011701"
    "0200000020000400010000001e002600170102000000280004001f854f412800040048618542280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e0014001701020001000500020000002000040001000000",
  ],
  "channels given front first": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e7422800040000000040280004009a99b941280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "04000000004028000400cdcc4441280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "use_channels None": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "v1": [
    "60.0 "
    "7c020630000002000100ffff00e001000010000002137802000000000103050000011f0058021e0028011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "04000000004028000400cdcc4441280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e00140017010200010005000200000020000400010000001e00280117010200000020000400"
    "010000001e002600170102000000280004001f854f4128000400486185422800040000000000280004000000"
    "a0401e00640017010200000017010200010028000400c3f5e040280004003333e74228000400000000402800"
    "04009a99b941280004000000f042280004000000a04028000400000000002800040000000000280004000000"
    "0000280004000000803f06000400000000001e002c0017010200000028000400c3f5e04028000400713d8841"
    "170102000000280004000000004028000400000000001e002400170102000100280004000000000028000400"
    "000000000401020000002800040000007a431e00140017010200010017010200010028000400000090401e00"
    "14001701020001000500020000002000040001000000",
  ],
  "v2 given": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "capacitive LLD": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "9a998d41280004009a99dd41170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c00170102000000280004009a998d41"
    "280004009a99dd41170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "capacitive LLD, v1": [
    "60.0 "
    "7c020630000002000100ffff00e001000010000002137802000000000103050000011f0058021e0028011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "04000000004028000400cdcc4441280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c00170102000000280004009a998d41"
    "280004009a99dd41170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e00140017010200010005000200000020000400010000001e00280117010200000020000400"
    "010000001e002600170102000000280004001f854f4128000400486185422800040000000000280004000000"
    "a0401e00640017010200000017010200010028000400c3f5e040280004003333e74228000400000000402800"
    "04009a99b941280004000000f042280004000000a04028000400000000002800040000000000280004000000"
    "0000280004000000803f06000400000000001e002c00170102000000280004009a998d41280004009a99dd41"
    "170102000000280004000000004028000400000000001e002400170102000100280004000000000028000400"
    "000000000401020000002800040000007a431e00140017010200010017010200010028000400000090401e00"
    "14001701020001000500020000002000040001000000",
  ],
  "LLD with clld_sensitivity": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "9a998d41280004009a99dd41170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c00170102000000280004009a998d41"
    "280004009a99dd41170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "LLD with heights given, v1": [
    "60.0 "
    "7c020630000002000100ffff00e001000010000002137802000000000103050000011f0058021e0028011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401e006400170102000000170102000100280004000000a040280004000000c8422800"
    "04000000004028000400cdcc4441280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c00170102000000280004009a998d41"
    "2800040000007042170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e00140017010200010005000200000020000400010000001e00280117010200000020000400"
    "010000001e002600170102000000280004001f854f4128000400486185422800040000000000280004000000"
    "a0401e006400170102000000170102000100280004000000c040280004000000c84228000400000000402800"
    "04009a99b941280004000000f042280004000000a04028000400000000002800040000000000280004000000"
    "0000280004000000803f06000400000000001e002c00170102000000280004009a998d412800040000007442"
    "170102000000280004000000004028000400000000001e002400170102000100280004000000000028000400"
    "000000000401020000002800040000007a431e00140017010200010017010200010028000400000090401e00"
    "14001701020001000500020000002000040001000000",
  ],
  "lld_mode all OFF": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "heights, offsets, flow rates, blow-out air": [
    "60.0 "
    "54010630000002000100ffff00e0010000100000021350010000000001032a0000011f0030011e002c011701"
    "0200000020000400010000001e002600170102000000280004001f854f412800040048618542280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e7422800040000000040280004009a99b941280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e0014001701020001000500020000002000040001000000",
    "60.0 "
    "54010630000002000100ffff00e0010000100000021350010000000001032a0000011f0030011e002c011701"
    "0200000020000400020000001e002600170102000000280004001f8557412800040048619642280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400e17a0041280004003333"
    "e742280004000000004028000400cdcc44412800040000004842280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "e17a304128000400713da841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e0014001701020001000500020000002000040001000000",
  ],
  "heights finer than the location keeps": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "54742241280004002a3aa141170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c00170102000000280004004a7b0041"
    "28000400a53d9041170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "immersion": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "e17a104128000400713da041170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400e17a1841"
    "28000400713da841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "capacitive LLD, immersion": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "9a998541280004009a99dd41170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c00170102000000280004009a998141"
    "280004009a99dd41170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "pull-out distances": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "e17a204128000400e17a7041170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400e17a3041"
    "28000400713d9441170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "z values given": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e006400170102000000170102000100280004000000a040280004000000"
    "c842280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "000020412800040000007042170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e006400170102000000170102000100280004000000c040280004000000c8422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c001701020000002800040000003041"
    "2800040000007442170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "times, speeds, volumes given": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "803f280004000000f0411f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000a04128000400cdcc4441280004000000f042280004000000004028000400000000002800"
    "0400000000002800040000000000280004000000003f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000402800"
    "0400000020421f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "04000000c841280004009a99b941280004000000f04228000400000040402800040000000000280004000000"
    "00002800040000000000280004000000c03f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "container segments": [
    "60.0 "
    "bc020630000002000100ffff00e00100001000000213b8020000000001032a0000011f0098021e0064011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0038001e001800280004000000f041280004000000204128000400000080401e00"
    "1800280004000000f041280004000000f041280004000000c0401e0064001701020000001701020001002800"
    "0400c3f5e040280004003333e742280004000000004028000400cdcc4441280004000000f042280004000000"
    "a040280004000000000028000400000000002800040000000000280004000000803f06000400000000001e00"
    "2c0017010200000028000400c3f5e04028000400713d88411701020000002800040000000040280004000000"
    "00001e002400170102000100280004000000000028000400000000000401020000002800040000007a431e00"
    "140017010200010017010200010028000400000090401e001400170102000100050002000000200004000100"
    "00001e002c0117010200000020000400010000001e002600170102000000280004001f854f41280004004861"
    "85422800040000000000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5"
    "e040280004003333e7422800040000000040280004009a99b941280004000000f042280004000000a0402800"
    "04000000000028000400000000002800040000000000280004000000803f06000400000000001e002c001701"
    "0200000028000400c3f5e04028000400713d8841170102000000280004000000004028000400000000001e00"
    "2400170102000100280004000000000028000400000000000401020000002800040000007a431e0014001701"
    "0200010017010200010028000400000090401e0014001701020001000500020000002000040001000000",
  ],
  "container segments, v1": [
    "60.0 "
    "7c020630000002000100ffff00e001000010000002137802000000000103050000011f0058021e0028011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "04000000004028000400cdcc4441280004000000f042280004000000a04028000400b71d3840280004000000"
    "8040280004002e5ee43f280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e00140017010200010005000200000020000400010000001e00280117010200000020000400"
    "010000001e002600170102000000280004001f854f4128000400486185422800040000000000280004000000"
    "a0401e00640017010200000017010200010028000400c3f5e040280004003333e74228000400000000402800"
    "04009a99b941280004000000f042280004000000a04028000400000000002800040000000000280004000000"
    "0000280004000000803f06000400000000001e002c0017010200000028000400c3f5e04028000400713d8841"
    "170102000000280004000000004028000400000000001e002400170102000100280004000000000028000400"
    "000000000401020000002800040000007a431e00140017010200010017010200010028000400000090401e00"
    "14001701020001000500020000002000040001000000",
  ],
  "container segments of the profile": [
    "60.0 "
    "7c040630000002000100ffff00e0010000100000021378040000000001032a0000011f0058041e0028021701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f00fc001e001800280004001cc73142280004001cc73142280004006666e63e1e00"
    "180028000400638cc14128000400638cc1412800040052b89e3f1e001800280004000db80242280004000db8"
    "0242280004000ad7c33f1e00180028000400555505422800040055550542280004000000c03f1e0018002800"
    "0400ef0d084228000400ef0d084228000400f628bc3f1e001800280004000db80242280004000db802422800"
    "04000ad7c33f1e00180028000400f67a1d4228000400f67a1d42280004005c8fa23f1e001800280004001666"
    "f541280004001666f54128000400d7a3d03f1e001800280004009b6cf241280004009b6cf24128000400c3f5"
    "a83e1e00640017010200000017010200010028000400c3f5e040280004003333e74228000400000000402800"
    "0400cdcc4441280004000000f042280004000000a04028000400000000002800040000000000280004000000"
    "0000280004000000803f06000400000000001e002c0017010200000028000400c3f5e04028000400713d8841"
    "170102000000280004000000004028000400000000001e002400170102000100280004000000000028000400"
    "000000000401020000002800040000007a431e00140017010200010017010200010028000400000090401e00"
    "140017010200010005000200000020000400010000001e00280217010200000020000400010000001e002600"
    "170102000000280004001f854f4128000400486185422800040000000000280004000000a0401f00fc001e00"
    "1800280004001cc73142280004001cc73142280004006666e63e1e00180028000400638cc14128000400638c"
    "c1412800040052b89e3f1e001800280004000db80242280004000db80242280004000ad7c33f1e0018002800"
    "0400555505422800040055550542280004000000c03f1e00180028000400ef0d084228000400ef0d08422800"
    "0400f628bc3f1e001800280004000db80242280004000db80242280004000ad7c33f1e00180028000400f67a"
    "1d4228000400f67a1d42280004005c8fa23f1e001800280004001666f541280004001666f54128000400d7a3"
    "d03f1e001800280004009b6cf241280004009b6cf24128000400c3f5a83e1e00640017010200000017010200"
    "010028000400c3f5e040280004003333e7422800040000000040280004009a99b941280004000000f0422800"
    "04000000a040280004000000000028000400000000002800040000000000280004000000803f060004000000"
    "00001e002c0017010200000028000400c3f5e04028000400713d884117010200000028000400000000402800"
    "0400000000001e00240017010200010028000400000000002800040000000000040102000000280004000000"
    "7a431e00140017010200010017010200010028000400000090401e0014001701020001000500020000002000"
    "040001000000",
  ],
  "container segments of the profile, v1, z_minimum": [
    "60.0 "
    "7c020630000002000100ffff00e001000010000002137802000000000103050000011f0058021e0028011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401e006400170102000000170102000100280004000000a040280004003333e7422800"
    "04000000004028000400cdcc4441280004000000f042280004000000a0402800040060a85440280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e00140017010200010005000200000020000400010000001e00280117010200000020000400"
    "010000001e002600170102000000280004001f854f4128000400486185422800040000000000280004000000"
    "a0401e006400170102000000170102000100280004000000c040280004003333e74228000400000000402800"
    "04009a99b941280004000000f042280004000000a04028000400552552402800040000000000280004000000"
    "0000280004000000803f06000400000000001e002c0017010200000028000400c3f5e04028000400713d8841"
    "170102000000280004000000004028000400000000001e002400170102000100280004000000000028000400"
    "000000000401020000002800040000007a431e00140017010200010017010200010028000400000090401e00"
    "14001701020001000500020000002000040001000000",
  ],
  "liquid classes given": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "00002800040000007a431f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e742280004000000803f28000400cdcc5441280004000000c843280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000000006000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000002041280004000000a041280004000000f04228000400000000002800040000000000280004000000"
    "00002800040000000000280004000000000006000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "volume correction off": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "e74228000400000000402800040000002041280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "no class for the tip": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "fa4228000400000020412800040000002041280004000000f042280004000000000028000400000000002800"
    "0400000000002800040000000000280004000000000006000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333fa422800"
    "040000002041280004000000a041280004000000f04228000400000000002800040000000000280004000000"
    "00002800040000000000280004000000000006000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "piston volumes, one lld_mode": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e002600170102000000280004001f854f412800040048619742280004000000"
    "0000280004000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333"
    "fa422800040000002041280004000000a040280004000000f042280004000000000028000400000000002800"
    "0400000000002800040000000000280004000000000006000400000000001e002c0017010200000028000400"
    "c3f5e04028000400713d8841170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e002600170102000000280004001f854f41280004004861854228000400000000002800"
    "04000000a0401f0000001e00640017010200000017010200010028000400c3f5e040280004003333fa422800"
    "0400000020412800040000002041280004000000f04228000400000000002800040000000000280004000000"
    "00002800040000000000280004000000000006000400000000001e002c0017010200000028000400c3f5e040"
    "28000400713d8841170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
  "channels sharing a dish": [
    "60.0 "
    "84020630000002000100ffff00e0010000100000021380020000000001032a0000011f0060021e002c011701"
    "0200000020000400020000001e00260017010200000028000400cd8c4a432800040034107743280004000000"
    "0000280004000000a0401f0000001e0064001701020000001701020001002800040000007841280004003333"
    "e742280004000000004028000400cdcc4441280004000000f042280004000000a04028000400000000002800"
    "0400000000002800040000000000280004000000803f06000400000000001e002c0017010200000028000400"
    "0000a441280004000000f441170102000000280004000000004028000400000000001e002400170102000100"
    "280004000000000028000400000000000401020000002800040000007a431e00140017010200010017010200"
    "010028000400000090401e00140017010200010005000200000020000400010000001e002c01170102000000"
    "20000400010000001e00260017010200000028000400cd8c4a43280004008e655d4328000400000000002800"
    "04000000a0401f0000001e0064001701020000001701020001002800040000007841280004003333e7422800"
    "040000000040280004009a99b941280004000000f042280004000000a0402800040000000000280004000000"
    "00002800040000000000280004000000803f06000400000000001e002c00170102000000280004000000a441"
    "280004000000f441170102000000280004000000004028000400000000001e00240017010200010028000400"
    "0000000028000400000000000401020000002800040000007a431e0014001701020001001701020001002800"
    "0400000090401e0014001701020001000500020000002000040001000000",
  ],
}


def test_dispense_sends_the_golden_frames():
  """Every golden dispense call sends exactly the frames and read timeouts recorded for it."""
  assert list(_GOLDEN_DISPENSE_FRAMES) == list(_GOLDEN_DISPENSE_CALLS)
  for name, frames in _GOLDEN_DISPENSE_FRAMES.items():
    assert asyncio.run(_capture_dispense(name)) == frames, name
  # The deprecated `resource_offsets` warns and sends what `offsets` does.
  name = "heights, offsets, flow rates, blow-out air"
  tip_volume, where, vols, use_channels, kwargs = _GOLDEN_DISPENSE_CALLS[name]
  old = {"resource_offsets" if k == "offsets" else k: v for k, v in kwargs.items()}
  with patch.dict(_GOLDEN_DISPENSE_CALLS, {name: (tip_volume, where, vols, use_channels, old)}):
    with pytest.warns(DeprecationWarning):
      assert asyncio.run(_capture_dispense(name)) == _GOLDEN_DISPENSE_FRAMES[name]


@pytest.mark.parametrize(
  "prep_method, star_method",
  [
    (Pipettes._aspirate_in_one_move, STARPipettes._aspirate_in_one_move),
  ],
)
def test_one_move_keywords_are_the_stars_in_its_order_and_the_preps_own_after(
  prep_method, star_method
):
  """The STAR's one-move keywords come first, in its order; `lld_mode` is one for all channels."""
  singular = {"lld_mode": "lld_modes", "clld_sensitivity": "clld_sensitivities"}
  prep = [singular.get(k, k) for k in _keywords(prep_method)]
  shared = [k for k in _keywords(star_method) if k in prep]
  assert prep[: len(shared)] == shared


def test_dispense_of_one_batch_senses_the_tips_and_moves_over_it_before_its_command():
  """One X: the tips sensed, Z safety, one move over the batch at its X speed, then the command."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    sent = _record(p, names=True)
    await p.pipettes.dispense(
      plate["A1:B1"], piston_volumes=[10.0, 10.0], use_channels=[0, 1], liquid_heights=[3.0] * 2
    )
    assert sent == [
      "PrepProbeRequest",
      "PrepProbeRequest",
      "PrepMoveZUpToSafe",
      "PrepGetPositions",
      "PrepGetPositions",
      "PrepGetXSpeedScale",
      "PrepSetXSpeedScale",
      "PrepMoveToPosition",
      "PrepSetXSpeedScale",
      "PrepGetPositions",
      "PrepDispenseNoLldV2",
    ]
    await p.stop()

  _run(_t())


def test_dispense_runs_one_command_per_x_and_books_each_batch_on_its_own():
  """Two X: a move before one command per X, each leaving the tips where told; each booked."""

  async def _t():
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
      tips = [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)]
      for tip in tips:
        assert tip is not None
        tip.tracker.set_volume(50.0)
      rear, front = plate.get_item("A1"), plate.get_item("B2")
      sent = _record(p)
      await p.pipettes.dispense(
        [rear, front],
        use_channels=[0, 1],
        piston_volumes=[10.0, 20.0],
        liquid_heights=[3.0, 3.0],
        minimum_traverse_height_during=100.0,
        minimum_traverse_height_end=110.0,
      )
      first, second = [i for i, c in enumerate(sent) if isinstance(c, _DISPENSE_COMMANDS)]
      for index, well, z_final in ((first, rear, 100.0), (second, front, 110.0)):
        (entry,) = sent[index].dispense_parameters
        x = well.get_location_wrt(deck, "c", "c", "cavity_bottom").x
        assert entry.dispense.x_position == pytest.approx(x)
        assert entry.common.z_final == z_final
      moves = [i for i, c in enumerate(sent) if isinstance(c, PrepCmd.PrepMoveToPosition)]
      assert len(moves) == 2 and moves[0] < first < moves[1] < second
      assert (rear.tracker.volume, front.tracker.volume) == (10.0, 20.0)
      assert [t.tracker.get_used_volume() for t in tips if t is not None] == [40.0, 30.0]
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_dispense_refuses_before_booking_or_sending():
  """No class for volumes, a flow rate of 0, blow-out air and unverified slots refused; no move."""

  async def _t():
    set_volume_tracking(True)
    try:
      deck = PrepDeck()
      tip_rack = deck[3] = hamilton_96_tiprack_50uL_NTR(name="ntr", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      well = plate.get_item("A1")
      await p.pipettes.pick_up_tips([tip_rack.get_item("A1")], use_channels=[0])
      sent = _record(p)
      for kwargs, match in (
        ({"volumes": [5.0]}, "no liquid class is known for channel 0"),
        ({"piston_volumes": [5.0], "flow_rates": [0.0]}, "flow_rates must be above 0"),
        ({"piston_volumes": [5.0], "blow_out_air_volumes": [1.0]}, "blow-out air on aspirate"),
        ({"piston_volumes": [5.0], "swap_speeds": [1.0, 1.0]}, "swap_speeds length"),
        (
          {"piston_volumes": [5.0], "z_air": [60.0], "pull_out_distances_transport_air": [5.0]},
          "one of z_air and pull_out",
        ),
        ({"piston_volumes": [5.0], "side_touch_off_distance": 1.0}, "no side touch-off"),
        ({"piston_volumes": [5.0], "post_mixes": [Mix(5.0, 2, 50.0)]}, "post-mixing"),
        ({"piston_volumes": [5.0], "mix_positions_from_liquid_surface": [1.0]}, "post-mixing"),
        ({"piston_volumes": [5.0], "limit_curve_indices": [1]}, "limit curve 0"),
        ({"piston_volumes": [5.0], "post_mixes": [None, None]}, "post_mixes length"),
        ({"piston_volumes": [5.0], "minimum_traverse_height_end": 500.0}, "outside channel"),
        (
          {"piston_volumes": [5.0], "lld_mode": _CAPACITIVE},
          "finds the surface or the floor itself",
        ),
      ):
        with pytest.raises(ValueError, match=match):
          await p.pipettes.dispense([well], use_channels=[0], liquid_heights=[2.0], **kwargs)
      assert sent == []
      assert well.tracker.get_used_volume() == 0.0
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


@pytest.mark.parametrize("second_session", [False, True])
def test_dispense_on_ztouch_touches_each_floor_then_dispenses_just_above_it_without_lld(
  second_session,
):
  """Each channel's seek on its own link before the dispense, which goes 0.2 mm off the floor."""

  async def _t():
    p, rack, plate, sent = _ztouch_setup(second_session, touch=0.3)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    wells = plate["A1:B1"]
    sent.clear()
    with patch.object(pipettes_logger, "warning") as warning:
      await p.pipettes.dispense(wells, piston_volumes=[5.0, 5.0], lld_mode=_ZTOUCH)
    assert "dispense on Z touch" in " ".join(str(c.args) for c in warning.call_args_list)
    seeks = [(link, c) for link, c in sent if isinstance(c, PrepCmd.PrepZAxisSeekObstacle)]
    assert [link for link, _ in seeks] == (["main", "second"] if second_session else ["main"] * 2)
    assert [c.dest for _, c in seeks] == [p.pipettes.channels[ch].zaxis for ch in (0, 1)]
    commands = [c for _, c in sent]
    (push,) = [c for c in commands if isinstance(c, _DISPENSE_COMMANDS)]
    assert isinstance(push, PrepCmd.PrepDispenseNoLldV2)
    assert commands.index(push) > commands.index(seeks[-1][1])
    for entry, well in zip(push.dispense_parameters, wells):
      floor = well.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z - 0.3
      assert entry.no_lld.z_fluid == pytest.approx(floor + 0.2)
      assert entry.common.z_minimum == pytest.approx(floor)
    await p.stop()

  _run(_t())


def test_dispense_on_ztouch_refuses_an_untouched_floor_with_nothing_dispensed():
  """A seek that reaches its end untouched refuses the batch before its dispense."""

  async def _t():
    p, rack, plate, sent = _ztouch_setup(second_session=True, touch=None)
    set_volume_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
      tips = [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)]
      for tip in tips:
        assert tip is not None
        tip.tracker.set_volume(20.0)
      wells = plate["A1:B1"]
      sent.clear()
      with pytest.raises(RuntimeError, match="channel 0 met no floor in plate_well_A1"):
        await p.pipettes.dispense(wells, piston_volumes=[5.0, 5.0], lld_mode=_ZTOUCH)
      commands = [c for _, c in sent]
      seeks = [i for i, c in enumerate(commands) if isinstance(c, PrepCmd.PrepZAxisSeekObstacle)]
      assert len(seeks) == 2
      assert not any(isinstance(c, _DISPENSE_COMMANDS) for c in commands)
      assert any(isinstance(c, PrepCmd.PrepMoveZUpToSafe) for c in commands[seeks[-1] :])
      assert [t.tracker.get_used_volume() for t in tips if t is not None] == [20.0, 20.0]
      assert [w.tracker.get_used_volume() for w in wells] == [0.0, 0.0]
    finally:
      set_volume_tracking(False)
    await p.stop()

  _run(_t())


def test_dispense_runs_ztouch_and_off_in_batches_of_their_own():
  """ZTOUCH beside OFF at one X: a command each, both without LLD; only the ZTOUCH one seeks."""

  async def _t():
    p, rack, plate, sent = _ztouch_setup(second_session=False, touch=0.0)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
    wells = plate["A1:B1"]
    sent.clear()
    await p.pipettes.dispense(
      wells,
      use_channels=[0, 1],
      piston_volumes=[5.0, 5.0],
      liquid_heights=[None, 3.0],
      lld_mode=[_ZTOUCH, Pipettes.LLDMode.OFF],
    )
    commands = [c for _, c in sent]
    seeks = [c for c in commands if isinstance(c, PrepCmd.PrepZAxisSeekObstacle)]
    assert [c.dest for c in seeks] == [p.pipettes.channels[0].zaxis]
    pushes = [c for c in commands if isinstance(c, _DISPENSE_COMMANDS)]
    assert [type(c) for c in pushes] == [PrepCmd.PrepDispenseNoLldV2] * 2
    bottoms = [w.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z for w in wells]
    heights = sorted(e.no_lld.z_fluid for c in pushes for e in c.dispense_parameters)
    assert heights == pytest.approx(sorted([bottoms[0] + 0.2, bottoms[1] + 3.0]))
    await p.stop()

  _run(_t())


@pytest.mark.parametrize("second_session", [False, True])
def test_aspirate_on_capacitive_searches_each_channel_then_draws_at_the_surface_without_lld(
  second_session,
):
  """Each channel's seek on its own link before the draw; the draw at the surface, no LLD; the
  tracker takes the measured volume, with a warning when it is 20 % off."""

  async def _t():
    p, rack, plate, sent = _clld_setup(second_session, found=4.0)
    set_volume_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
      wells = plate["A1:B1"]
      wells[0].tracker.set_volume(120.0)
      wells[1].tracker.set_volume(200.0)
      sent.clear()
      probe = p.pipettes._probe_batch_liquid_heights
      with (
        patch.object(pipettes_logger, "warning") as warning,
        patch.object(p.pipettes, "_probe_batch_liquid_heights", wraps=probe) as spy,
      ):
        await p.pipettes.aspirate(
          wells, use_channels=[0, 1], piston_volumes=[10.0, 10.0], lld_mode=_CAPACITIVE
        )
      tops = [w.get_location_wrt(p.deck, "c", "c", "t").z for w in wells]
      assert spy.call_args.kwargs["z_start"] == pytest.approx([t + 2.0 for t in tops], abs=0.01)
      warned = [str(c.args) for c in warning.call_args_list if "measured" in str(c.args)]
      assert len(warned) == 1 and "plate_well_B1" in warned[0]
      seeks = [(link, c) for link, c in sent if isinstance(c, PrepCmd.PrepZAxisSeekCapacitiveLld)]
      assert [link for link, _ in seeks] == (["main", "second"] if second_session else ["main"] * 2)
      commands = [c for _, c in sent]
      (draw,) = [c for c in commands if isinstance(c, _ASPIRATE_COMMANDS)]
      assert isinstance(draw, PrepCmd.PrepAspirateNoLldMonitoringV2)
      assert commands.index(draw) > commands.index(seeks[-1][1])
      for entry, well in zip(draw.aspirate_parameters, wells):
        bottom = well.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z
        assert entry.no_lld.z_fluid == pytest.approx(bottom + 4.0)
        assert well.tracker.get_used_volume() == pytest.approx(126.0 - 10.0)
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_capacitive_refuses_a_container_without_liquid_or_height_volume_functions():
  """No liquid found: refused, nothing drawn or booked. No height-volume functions: refused before
  any command."""

  async def _t():
    p, rack, plate, sent = _clld_setup(second_session=False, found=None)
    set_volume_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
      well = plate.get_item("A1")
      well.tracker.set_volume(100.0)
      sent.clear()
      with pytest.raises(RuntimeError, match="channel 0 found no liquid in plate_well_A1"):
        await p.pipettes.aspirate(
          [well], use_channels=[0], piston_volumes=[10.0], lld_mode=_CAPACITIVE
        )
      assert not any(isinstance(c, _ASPIRATE_COMMANDS) for _, c in sent)
      assert well.tracker.get_used_volume() == 100.0
      dish = PetriDish(name="dish", diameter=77.0, height=30.0, material_z_thickness=2.0)
      p.deck[6].assign_child_by_anchor(
        dish, parent_anchor=("c", "c", "t"), child_anchor=("c", "c", "b")
      )
      sent.clear()
      for call in (p.pipettes.aspirate, p.pipettes.dispense):
        with pytest.raises(RuntimeError, match="Generate a height_volume_data dictionary"):
          await call([dish], use_channels=[0], piston_volumes=[1.0], lld_mode=_CAPACITIVE)
      assert sent == []
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_dispense_on_capacitive_searches_then_dispenses_at_the_surface_without_lld():
  """The dispense goes at the surface found, no LLD; too little room as measured refuses it."""

  async def _t():
    p, rack, plate, sent = _clld_setup(second_session=False, found=4.0)
    set_volume_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
      plate.get_item("H12").tracker.set_volume(100.0)
      await p.pipettes.aspirate(
        [plate.get_item("H12")], use_channels=[0], piston_volumes=[20.0], liquid_heights=[5.0]
      )
      well = plate.get_item("A1")
      sent.clear()
      await p.pipettes.dispense(
        [well], use_channels=[0], piston_volumes=[5.0], lld_mode=_CAPACITIVE
      )
      (push,) = [c for _, c in sent if isinstance(c, _DISPENSE_COMMANDS)]
      assert isinstance(push, PrepCmd.PrepDispenseNoLldV2)
      bottom = well.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z
      assert push.dispense_parameters[0].no_lld.z_fluid == pytest.approx(bottom + 4.0)
      assert well.tracker.get_used_volume() == pytest.approx(126.0 + 5.0)
      sent.clear()
      well.tracker.set_volume(0.0)
      with patch.object(well, "compute_volume_from_height", return_value=356.0):
        with pytest.raises(RuntimeError, match="room for 4.0 uL as measured"):
          await p.pipettes.dispense(
            [well], use_channels=[0], piston_volumes=[5.0], lld_mode=_CAPACITIVE
          )
      assert not any(isinstance(c, _DISPENSE_COMMANDS) for _, c in sent)
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


@pytest.mark.parametrize("tracking", [True, False])
def test_shortfalls_warn_and_move_air_only_while_volumes_are_tracked(tracking):
  """A container holding less than drawn, or a tip less than dispensed: the command goes ahead,
  the rest is air, with a warning while tracking; with tracking off, nothing is checked."""

  async def _t():
    set_volume_tracking(tracking)
    try:
      deck = PrepDeck()
      rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
      plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
      dish = PetriDish(name="dish", diameter=77.0, height=30.0, material_z_thickness=2.0)
      deck[6].assign_child_by_anchor(
        dish, parent_anchor=("c", "c", "t"), child_anchor=("c", "c", "b")
      )
      if tracking:
        dish.tracker.set_volume(180.0)
      p = PrepSimulationDriver(deck=deck)
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1:B1"], use_channels=[0, 1])
      sent = _record(p, only=(*_ASPIRATE_COMMANDS, *_DISPENSE_COMMANDS))
      with patch.object(pipettes_logger, "warning") as warning:
        await p.pipettes.aspirate(
          [dish, dish],
          use_channels=[0, 1],
          piston_volumes=[150.0, 40.0],
          liquid_heights=[5.0, 5.0],
          offsets=[Coordinate(-5.0, 0, 0), Coordinate(5.0, 0, 0)],
        )
        well = plate.get_item("A1")
        await p.pipettes.dispense([well], use_channels=[0], piston_volumes=[200.0])
      warned = " ".join(c.args[0] % c.args[1:] for c in warning.call_args_list)
      assert len(sent) == 3
      if tracking:
        assert "which holds 30.0 uL; the rest is air" in warned
        assert "from a tip holding 150.0 uL; the rest is air" in warned
        assert dish.tracker.get_used_volume() == 0.0
        assert well.tracker.get_used_volume() == 150.0
      else:
        assert "the rest is air" not in warned
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_capacitive_search_goes_under_the_model_and_the_floor_follows_a_surface_found_there():
  """The search ends 1 mm under the modelled bottom; a surface under it is warned of, books
  nothing, and becomes the aspirate height and the floor sent."""

  async def _t():
    p, rack, plate, sent = _clld_setup(second_session=False, found=-0.5)
    set_volume_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
      well = plate.get_item("A1")
      well.tracker.set_volume(100.0)
      bottom = well.get_location_wrt(p.deck, "c", "c", "cavity_bottom").z
      sent.clear()
      with patch.object(pipettes_logger, "warning") as warning:
        await p.pipettes.aspirate(
          [well], use_channels=[0], piston_volumes=[10.0], lld_mode=_CAPACITIVE
        )
      warned = " ".join(c.args[0] % c.args[1:] for c in warning.call_args_list)
      assert "0.50 mm below its modelled cavity bottom" in warned
      (seek,) = [c for _, c in sent if isinstance(c, PrepCmd.PrepZAxisSeekCapacitiveLld)]
      assert seek.position - SIMULATED_Z_DRIVE_OFFSETS[0] == pytest.approx(bottom - 1.0, abs=0.02)
      (draw,) = [c for _, c in sent if isinstance(c, _ASPIRATE_COMMANDS)]
      entry = draw.aspirate_parameters[0]
      assert entry.no_lld.z_fluid == pytest.approx(bottom - 0.5, abs=0.01)
      assert entry.common.z_minimum == pytest.approx(bottom - 0.5, abs=0.01)
      assert well.tracker.get_used_volume() == pytest.approx(90.0)
      await p.stop()
    finally:
      set_volume_tracking(False)

  _run(_t())


def test_transport_air_height_is_the_pipetting_height_plus_the_pull_out_distance_by_default():
  """No z_air and no pull-out given: 10 mm over the aspirate and the dispense height."""

  async def _t():
    deck = PrepDeck()
    rack = deck[1] = hamilton_96_tiprack_300uL_NTR(name="tips", with_tips=True)
    plate = deck[0] = cor_96_wellplate_360uL_Fb(name="plate")
    p = PrepSimulationDriver(deck=deck)
    await p.setup()
    assert p.pipettes is not None
    await p.pipettes.pick_up_tips(rack["A1"], use_channels=[0])
    well = plate.get_item("A1")
    bottom = well.get_location_wrt(deck, "c", "c", "cavity_bottom").z
    sent = _record(p, only=(*_ASPIRATE_COMMANDS, *_DISPENSE_COMMANDS))
    await p.pipettes.aspirate([well], use_channels=[0], piston_volumes=[5.0], liquid_heights=[3.0])
    await p.pipettes.dispense([well], use_channels=[0], piston_volumes=[5.0], liquid_heights=[4.0])
    draw, push = sent
    assert draw.aspirate_parameters[0].no_lld.z_air == pytest.approx(bottom + 13.0, abs=0.01)
    assert push.dispense_parameters[0].no_lld.z_air == pytest.approx(bottom + 14.0, abs=0.01)
    await p.stop()

  _run(_t())


def test_probing_full_spots_picks_each_tip_up_and_puts_it_back():
  async def _t():
    p, rack, sent = _probe_setup()
    set_tip_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      spots = rack["A1:B1"]
      found = await p.pipettes.probe_tip_presence_via_pickup(spots)
      assert found == {spot.name: True for spot in spots}
      assert sent == ["PrepPickUpTips", "PrepDropTips"]
      assert [spot.tracker.has_tip for spot in spots] == [True, True]
      assert [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)] == [None, None]
    finally:
      set_tip_tracking(False)
    await p.stop()

  _run(_t())


def test_a_spot_that_gives_no_tip_is_found_by_the_sleeve_sensors_and_the_other_tip_goes_back():
  """A pick-up that fails on the front channel, as the device answers it; the rear tip goes back."""

  async def _t():
    p, rack, sent = _probe_setup()
    set_tip_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      spots = rack["A1:B1"]
      pick_up = p.pipettes.pick_up_tips

      async def front_misses(tip_spots, use_channels, **heights):
        await pick_up(tip_spots[:1], use_channels=use_channels[:1], **heights)
        raise ChannelizedError(errors={1: NoTipError("channel 1 picked up no tip")})

      with patch.object(p.pipettes, "pick_up_tips", front_misses):
        found = await p.pipettes.probe_tip_presence_via_pickup(spots)
      assert found == {spots[0].name: True, spots[1].name: False}
      assert sent == ["PrepPickUpTips", "PrepDropTips"]
      assert [p.pipettes.get_mounted_tip(ch) for ch in (0, 1)] == [None, None]
      # The model is the caller's to correct: the missed spot still holds its tip there.
      assert [spot.tracker.has_tip for spot in spots] == [True, True]
    finally:
      set_tip_tracking(False)
    await p.stop()

  _run(_t())


def test_the_inventory_of_a_column_takes_two_spots_at_a_time():
  async def _t():
    p, rack, sent = _probe_setup()
    set_tip_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      column = rack["A1:H1"]
      found = await p.pipettes.probe_tip_inventory(column)
      assert found == {spot.name: True for spot in column}
      assert sent == ["PrepPickUpTips", "PrepDropTips"] * 4
      assert all(spot.tracker.has_tip for spot in column)
    finally:
      set_tip_tracking(False)
    await p.stop()

  _run(_t())


def test_the_probes_traverse_heights_reach_every_pick_up_and_drop():
  async def _t():
    p, rack, _ = _probe_setup()
    set_tip_tracking(True)
    try:
      await p.setup()
      assert p.pipettes is not None
      heights = {
        "minimum_traverse_height_start": 120.0,
        "minimum_traverse_height_during": 110.0,
        "minimum_traverse_height_end": 100.0,
      }
      calls = []
      pick_up, drop = p.pipettes.pick_up_tips, p.pipettes.drop_tips

      async def picked(*args, **kwargs):
        calls.append(("pick up", {k: kwargs.get(k) for k in heights}))
        return await pick_up(*args, **kwargs)

      async def dropped(*args, **kwargs):
        calls.append(("drop", {k: kwargs.get(k) for k in heights}))
        return await drop(*args, **kwargs)

      with (
        patch.object(p.pipettes, "pick_up_tips", picked),
        patch.object(p.pipettes, "drop_tips", dropped),
      ):
        await p.pipettes.probe_tip_presence_via_pickup(rack["A1:B1"], **heights)
        await p.pipettes.probe_tip_inventory(rack["A2:D2"], **heights)
      assert [kind for kind, _ in calls] == ["pick up", "drop"] * 3
      assert all(given == heights for _, given in calls)
    finally:
      set_tip_tracking(False)
    await p.stop()

  _run(_t())


def _entry_error(result: int) -> Exception:
  entry = HcResultEntry(
    module_id=1, node_id=0x00EC, object_id=0x100, interface_id=1, action_id=1, result=result
  )
  return HoiEntryError(entry, f"0x{result:04X}")


def test_a_channel_meets_no_tip_on_0x0f08_or_0x0f0a_and_on_nothing_else():
  """The front answers an empty spot 0x0F08 (a NoTipError), the rear 0x0F0A; a stall is raised."""
  from pylabrobot.hamilton.prep.driver.features.pipettes import _channels_that_met_no_tip

  no_tip = NoTipError("channel 1 picked up no tip")
  assert _channels_that_met_no_tip(ChannelizedError(errors={1: no_tip})) == [1]
  assert _channels_that_met_no_tip(ChannelizedError(errors={0: _entry_error(0x0F0A)})) == [0]
  both = ChannelizedError(errors={0: _entry_error(0x0F0A), 1: no_tip})
  assert _channels_that_met_no_tip(both) == [0, 1]
  stall = ChannelizedError(errors={0: _entry_error(0x0F03), 1: no_tip})
  assert _channels_that_met_no_tip(stall) is None
  assert _channels_that_met_no_tip(RuntimeError("the connection dropped")) is None


def test_a_channel_still_sensing_a_tip_after_probing_is_raised():
  """A channel the device said met no tip, but that holds one, is not left unnoticed."""

  async def _t():
    p, _, _ = _probe_setup()
    await p.setup()
    assert p.pipettes is not None
    with patch.object(p.pipettes, "sense_tip_presence", AsyncMock(return_value=[True, False])):
      with pytest.raises(HasTipError, match="channel 0 still senses a tip"):
        await p.pipettes._require_emptied([0, 1])
      await p.pipettes._require_emptied([1])
    await p.stop()

  _run(_t())
