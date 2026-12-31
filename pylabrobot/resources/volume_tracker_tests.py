import asyncio
import threading
import unittest

from pylabrobot.resources.errors import (
  TooLittleLiquidError,
  TooLittleVolumeError,
)
from pylabrobot.resources.tip_tracking import does_tip_tracking, no_tip_tracking, set_tip_tracking
from pylabrobot.resources.volume_tracker import (
  VolumeTracker,
  does_volume_tracking,
  no_volume_tracking,
  set_volume_tracking,
)


class TestVolumeTracker(unittest.TestCase):
  """Test for the tip volume tracker"""

  def test_init(self):
    tracker = VolumeTracker(thing="test", max_volume=100)
    self.assertEqual(tracker.get_free_volume(), 100)
    self.assertEqual(tracker.get_used_volume(), 0)

    tracker.set_volume(20)
    self.assertEqual(tracker.get_free_volume(), 80)
    self.assertEqual(tracker.get_used_volume(), 20)

  def test_validation_preserves_pending_volume_and_callbacks(self):
    """Read-only checks use the pending volume without changing or notifying it."""
    tracker = VolumeTracker(thing="test", max_volume=100, initial_volume=60)
    tracker.remove_liquid(20)
    calls = []
    tracker.register_callback(lambda: calls.append(tracker.get_used_volume()))
    tracker.validate_remove_liquid(40)
    tracker.validate_add_liquid(60)
    with self.assertRaises(TooLittleLiquidError):
      tracker.validate_remove_liquid(41)
    with self.assertRaises(TooLittleVolumeError):
      tracker.validate_add_liquid(61)
    self.assertEqual(tracker.volume, 60)
    self.assertEqual(tracker.get_used_volume(), 40)
    self.assertEqual(calls, [])

  def test_add_liquid(self):
    tracker = VolumeTracker(thing="test", max_volume=100)

    tracker.add_liquid(volume=20)
    self.assertEqual(tracker.get_used_volume(), 20)
    self.assertEqual(tracker.get_free_volume(), 80)

    tracker.commit()
    self.assertEqual(tracker.get_used_volume(), 20)
    self.assertEqual(tracker.get_free_volume(), 80)

    with self.assertRaises(TooLittleVolumeError):
      tracker.add_liquid(volume=100)

  def test_remove_liquid(self):
    tracker = VolumeTracker(thing="test", max_volume=100, initial_volume=60)
    tracker.commit()

    self.assertEqual(tracker.get_used_volume(), 60)
    tracker.remove_liquid(volume=20)
    tracker.commit()
    self.assertEqual(tracker.get_used_volume(), 40)

    with self.assertRaises(TooLittleLiquidError):
      tracker.remove_liquid(volume=100)

  def test_a_callback_registered_twice_is_called_once(self):
    """A tip that enters the same spot again registers the spot's callback again."""
    tracker = VolumeTracker(thing="test", max_volume=100)
    calls: list = []
    callback = lambda: calls.append(1)  # noqa: E731
    tracker.register_callback(callback)
    tracker.register_callback(callback)
    tracker.set_volume(10)
    self.assertEqual(calls, [1])

  def test_a_rollback_tells_the_callbacks(self):
    """A failed operation is rolled back, and a listener is told the volume it last saw is gone."""
    tracker = VolumeTracker(thing="test", max_volume=100, initial_volume=60)
    seen: list = []
    tracker.register_callback(lambda: seen.append(tracker.pending_volume))
    tracker.remove_liquid(volume=20)
    tracker.rollback()
    self.assertEqual(seen, [40, 60])

  def test_invalid_amounts_preserve_state(self):
    """Reject invalid amounts without mutating committed or pending volume."""
    tracker = VolumeTracker("test", 100, 50)
    for amount in (-1, float("nan"), float("inf"), float("-inf")):
      for method in (tracker.add_liquid, tracker.remove_liquid, tracker.set_volume):
        with self.subTest(amount=amount, method=method), self.assertRaises(ValueError):
          method(amount)
    self.assertEqual((tracker.volume, tracker.pending_volume), (50, 50))


class TestTrackingContexts(unittest.IsolatedAsyncioTestCase):
  async def test_tracking_overrides_are_task_local(self):
    """One task's opt-out must not change a sibling task's validation."""
    set_tip_tracking(True)
    set_volume_tracking(True)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pause_tracking():
      with no_tip_tracking(), no_volume_tracking():
        entered.set()
        await release.wait()

    task = asyncio.create_task(pause_tracking())
    try:
      await entered.wait()
      self.assertEqual((does_tip_tracking(), does_volume_tracking()), (True, True))
    finally:
      release.set()
      await task
      set_tip_tracking(False)
      set_volume_tracking(False)


class TestTrackingReachesThreads(unittest.TestCase):
  def test_process_setting_is_seen_by_other_threads(self):
    """A thread starts with an empty context, and must still see tracking switched on."""
    seen = []
    set_tip_tracking(True)
    set_volume_tracking(True)
    try:
      thread = threading.Thread(
        target=lambda: seen.append((does_tip_tracking(), does_volume_tracking()))
      )
      thread.start()
      thread.join()
    finally:
      set_tip_tracking(False)
      set_volume_tracking(False)
    self.assertEqual(seen, [(True, True)])

  def test_setting_made_inside_a_task_outlives_it(self):
    """A notebook cell that awaits runs as a task; what it switches on must stay on."""

    async def switch_on():
      set_tip_tracking(True)
      set_volume_tracking(True)

    try:
      asyncio.run(switch_on())
      self.assertEqual((does_tip_tracking(), does_volume_tracking()), (True, True))
    finally:
      set_tip_tracking(False)
      set_volume_tracking(False)


def test_unknown_notifies_observers():
  tracker = VolumeTracker("test", 100, 60)
  states = []
  tracker.register_callback(lambda: states.append(tracker.serialize()))
  tracker.remove_liquid(10)
  tracker.mark_unknown()
  assert states[-1] == tracker.serialize()


def test_over_capacity_set_is_atomic():
  import pytest

  tracker = VolumeTracker("test", 100, 60)
  with pytest.raises(ValueError):
    tracker.set_volume(150)
  assert tracker.get_used_volume() == 60
