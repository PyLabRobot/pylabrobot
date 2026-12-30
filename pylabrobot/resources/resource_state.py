"""Shared tip / volume / deck state helpers for device peers.

Devices adapt instrument outcomes into :data:`ChannelSuccesses` / bools, then call
these helpers. No vendor or transport imports — safe for Prep, Nimbus, and a future
LiquidHandler to share.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Collection, Literal, Mapping, Sequence, Union

from pylabrobot.legacy.tip_tracker import TipTracker
from pylabrobot.resources.container import Container
from pylabrobot.resources.tip import Tip
from pylabrobot.resources.tip_rack import TipSpot
from pylabrobot.resources.tip_tracking import does_tip_tracking
from pylabrobot.resources.trash import Trash
from pylabrobot.resources.volume_tracker import VolumeTracker, does_volume_tracking

ChannelSuccesses = Mapping[int, bool]


def all_channels_succeeded(use_channels: Sequence[int]) -> dict[int, bool]:
  return {ch: True for ch in use_channels}


def successes_from_failed_channels(
  use_channels: Sequence[int],
  failed: Collection[int],
) -> dict[int, bool]:
  failed_set = set(failed)
  return {ch: ch not in failed_set for ch in use_channels}


@dataclass(frozen=True)
class TipPickupIntent:
  channel: int
  tip_spot: TipSpot
  tip: Tip
  channel_tracker: TipTracker
  track_spot: bool = field(default_factory=does_tip_tracking, init=False)


@dataclass(frozen=True)
class TipDropIntent:
  channel: int
  destination: Union[TipSpot, Trash]
  tip: Tip
  channel_tracker: TipTracker
  track_spot: bool = field(default_factory=does_tip_tracking, init=False)


@dataclass(frozen=True)
class VolumeTransferIntent:
  channel: int
  container: Container
  tip: Tip
  volume_ul: float
  direction: Literal["aspirate", "dispense"]
  # An operation must settle under the policy it started with, even across an await.
  track_volume: bool = field(default_factory=does_volume_tracking, init=False)


def queue_tip_pickups(intents: Sequence[TipPickupIntent]) -> None:
  """Stage the batch atomically, unwinding touched trackers on rejection."""
  touched: list[TipTracker] = []
  try:
    _stage_pickups(intents, touched)
  except BaseException:
    for tracker in reversed(touched):
      tracker.rollback()
    raise


def _stage_pickups(intents: Sequence[TipPickupIntent], touched: list[TipTracker]) -> None:
  """Queue spot remove + channel add (commit=False). Spot ops gated by tip tracking."""
  for intent in intents:
    if intent.channel_tracker.has_tip:
      raise RuntimeError(f"Channel {intent.channel} already has a tip")
    if intent.track_spot and not intent.tip_spot.tracker.is_disabled:
      intent.tip_spot.tracker.remove_tip(commit=False)
      touched.append(intent.tip_spot.tracker)
    intent.channel_tracker.add_tip(intent.tip, origin=intent.tip_spot, commit=False)
    touched.append(intent.channel_tracker)


def queue_tip_drops(intents: Sequence[TipDropIntent]) -> None:
  """Stage the batch atomically, unwinding touched trackers on rejection."""
  touched: list[TipTracker] = []
  try:
    _stage_drops(intents, touched)
  except BaseException:
    for tracker in reversed(touched):
      tracker.rollback()
    raise


def _stage_drops(intents: Sequence[TipDropIntent], touched: list[TipTracker]) -> None:
  """Queue channel remove; TipSpot destinations get the tip back. Trash: channel only."""
  for intent in intents:
    if not intent.tip.tracker.is_disabled and intent.tip.tracker.get_used_volume() > 1e-6:
      raise RuntimeError(
        f"Cannot drop tip on channel {intent.channel} with volume "
        f"{intent.tip.tracker.get_used_volume()} uL"
      )
    if not intent.channel_tracker.has_tip:
      raise RuntimeError(f"Channel {intent.channel} has no tip to drop")
    intent.channel_tracker.remove_tip(commit=False)
    touched.append(intent.channel_tracker)
    if isinstance(intent.destination, TipSpot):
      if intent.track_spot and not intent.destination.tracker.is_disabled:
        intent.destination.tracker.add_tip(intent.tip, origin=None, commit=False)
        touched.append(intent.destination.tracker)


def finalize_tip_ops(
  intents: Sequence[Union[TipPickupIntent, TipDropIntent]],
  successes: ChannelSuccesses,
) -> None:
  for intent in intents:
    ok = successes.get(intent.channel, False)
    if isinstance(intent, TipPickupIntent):
      if intent.track_spot and not intent.tip_spot.tracker.is_disabled:
        (intent.tip_spot.tracker.commit if ok else intent.tip_spot.tracker.rollback)()
      (intent.channel_tracker.commit if ok else intent.channel_tracker.rollback)()
    else:
      (intent.channel_tracker.commit if ok else intent.channel_tracker.rollback)()
      if isinstance(intent.destination, TipSpot):
        if intent.track_spot and not intent.destination.tracker.is_disabled:
          (intent.destination.tracker.commit if ok else intent.destination.tracker.rollback)()


def _volume_trackers(intents: Sequence[VolumeTransferIntent]) -> list[VolumeTracker]:
  """Return each enabled tracker once, including a trough shared by multiple probes."""
  return list(
    dict.fromkeys(
      tracker
      for intent in intents
      if intent.track_volume
      for tracker in (intent.container.tracker, intent.tip.tracker)
      if not tracker.is_disabled
    )
  )


def queue_volume_transfers(intents: Sequence[VolumeTransferIntent]) -> None:
  """Stage the complete batch or undo every staged change before propagating a refusal."""
  touched: dict[VolumeTracker, None] = {}
  try:
    for intent in intents:
      if not intent.track_volume:
        continue
      source, destination = intent.container.tracker, intent.tip.tracker
      if intent.direction == "dispense":
        source, destination = destination, source
      if not source.is_disabled:
        touched[source] = None
        source.remove_liquid(intent.volume_ul)
      if not destination.is_disabled:
        touched[destination] = None
        destination.add_liquid(intent.volume_ul)
  except BaseException:
    for tracker in touched:
      tracker.rollback()
    raise


def finalize_volume_ops(
  intents: Sequence[VolumeTransferIntent],
  successes: ChannelSuccesses,
) -> None:
  """Settle a shared tracker once, retaining only the transfers that succeeded."""
  completed = [intent for intent in intents if successes.get(intent.channel, False)]
  if len(completed) != len(intents):
    for tracker in _volume_trackers(intents):
      tracker.rollback()
    queue_volume_transfers(completed)
  for tracker in _volume_trackers(completed):
    tracker.commit()
