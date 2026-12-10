"""Derive EVOware-style geometry from resources on a Tecan deck.

Positions and heights in the returned records use tenths of a millimetre. Well positions are
measured from the rear edge of the site, where EVOware aligns the labware's rear edge, so the
records describe where PLR places the wells. The site index is zero-based in EVOware order
(0 = rear site). A carrier ID and a travel height are left as None when the resource does not
define them; other missing values raise.
"""

from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from pylabrobot.legacy.liquid_handling.backends.tecan.labware_records import (
  ArmOffsets,
  EvowareCarrier,
  EvowareLabware,
  EvowareSite,
  Placement,
)
from pylabrobot.resources.carrier import Carrier
from pylabrobot.resources.deck import Deck
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.resource_holder import ResourceHolder
from pylabrobot.resources.tecan.plates import TecanPlate
from pylabrobot.resources.tecan.tecan_decks import TecanDeck
from pylabrobot.resources.tecan.tecan_resource import TecanResource
from pylabrobot.resources.tecan.tip_racks import TecanTipRack
from pylabrobot.resources.tecan.trash import TecanTrash
from pylabrobot.resources.tip_rack import TipRack


def _site_record(site: ResourceHolder, carrier: Carrier) -> EvowareSite:
  """Invert the carrier's site placement convention."""
  if site.location is None:
    raise ValueError(f"{site.name} has no location")
  return EvowareSite(
    round(site.location.x * 10),
    round((carrier.get_size_y() - site.location.y - site.get_size_y()) * 10),
    round((site.location.z - carrier.get_size_z()) * 10),
    round(site.get_size_x() * 10),
    round(site.get_size_y() * 10),
  )


def resolve_deck_geometry(
  resource: Resource, heights: bool = True
) -> Tuple[int, int, EvowareCarrier, EvowareLabware]:
  """Resolve labware geometry from its carrier and deck without configuration files.

  Returns ``(grid, site_index, carrier, labware)``. With ``heights`` False, heights and area the
  resource does not define are 0 (for positions only, such as the X of the DiTi waste chute).
  """
  if not isinstance(resource, (TecanPlate, TecanTipRack, TecanTrash)):
    raise ValueError(f"{resource.name} is not Tecan labware")
  holder = resource.parent
  if not isinstance(holder, ResourceHolder):
    raise ValueError(f"{resource.name} is not on a carrier site")
  carrier = holder.parent
  if not isinstance(carrier, Carrier) or not isinstance(carrier, TecanResource):
    raise ValueError(f"{resource.name} is not on a Tecan carrier")
  if not isinstance(carrier.parent, TecanDeck) or carrier.location is None:
    raise ValueError(f"{carrier.name} is not located on a Tecan deck")
  if resource.location is None:
    raise ValueError(f"{resource.name} has no site location")
  grid_float = (carrier.location.x + carrier.off_x - 100) / 25 + 1
  grid = round(grid_float)
  if abs(grid_float - grid) > 1e-6 or not 1 <= grid <= carrier.parent.num_rails:
    raise ValueError(f"{carrier.name} is not on a valid rail")
  sites = list(reversed(list(carrier.sites.values())))
  site_index = next((i for i, site in enumerate(sites) if site is holder), None)
  if site_index is None:
    raise ValueError(f"{holder.name} is not a site of {carrier.name}")
  c = EvowareCarrier(
    carrier.model or carrier.name,
    None,
    round(carrier.off_x * 10),
    round(carrier.off_y * 10),
    round(carrier.get_size_z() * 10),
    tuple(_site_record(site, carrier) for site in sites),
  )
  positions = resource.tip_positions if isinstance(resource, (TecanPlate, TecanTrash)) else None
  tip_length: Optional[int] = None
  tip_volume: Optional[int] = None
  if positions is not None:
    columns, rows = 1, positions.rows
    x1, y1, x2, y2 = positions.x1, positions.y1, positions.x2, positions.y2
    count = positions.count or positions.columns * positions.rows
  elif isinstance(resource, (TecanPlate, TecanTipRack)) and resource.num_items:
    columns, rows = resource.num_items_x, resource.num_items_y
    first, last = resource.get_item(0), resource.get_item(resource.num_items - 1)
    if first.location is None or last.location is None:
      raise ValueError(f"{resource.name} has items without locations")
    x1 = first.location.x + first.get_size_x() / 2
    y1 = first.location.y + first.get_size_y() / 2
    x2 = last.location.x + last.get_size_x() / 2
    y2 = last.location.y + last.get_size_y() / 2
    count = 1
    if isinstance(resource, TecanTipRack):
      tip = resource.get_item(0).make_tip()
      tip_length = round(tip.get_size_z() * 10)
      tip_volume = round(tip.maximal_volume)
  else:
    raise ValueError(f"{resource.name} has no tip positions or item grid")
  rear = holder.get_size_y() - resource.location.y
  levels = {}
  for which in ("z_max", "z_start", "z_dispense", "area"):
    value = getattr(resource, which)
    if value is None:
      if heights:
        raise ValueError(f"{resource.name} defines no {which}")
      value = 0
    levels[which] = value
  labware = EvowareLabware(
    resource.model or resource.name,
    columns,
    rows,
    round((resource.location.x + x1) * 10),
    round((rear - y1) * 10),
    round((resource.location.x + x2) * 10),
    round((rear - y2) * 10),
    round(levels["z_max"]),
    round(levels["z_start"]),
    round(levels["z_dispense"]),
    None if resource.z_travel is None else round(resource.z_travel),
    float(levels["area"]),
    0 if tip_volume is None else tip_volume,
    0 if tip_length is None else tip_length,
    count,
  )
  return grid, site_index, c, labware


LABWARE_TYPES = (TecanPlate, TecanTipRack, TecanTrash)


@dataclass(frozen=True)
class LabwareCorrection:
  """A calibration of one labware on one instrument: a shift (mm, PLR axes: +x right, +y to the
  rear, +z up) added to every position an arm uses on it. ``arm``: "liha", "mca", or None for
  every arm."""

  dx: float = 0.0
  dy: float = 0.0
  dz: float = 0.0
  arm: Optional[str] = None

  def __post_init__(self):
    if self.arm not in (None, "liha", "mca"):
      raise ValueError(f"arm must be 'liha', 'mca' or None, got {self.arm!r}")


class DeckGeometry:
  """EVOware positions of the labware on a PLR ``TecanDeck``, computed from the PLR resources;
  no EVOware file is read. ``arm_offsets``: the arms' offsets in firmware units by arm name
  ("MCA": XOfs, YOfs, ZTransform)."""

  def __init__(self, deck: Deck, arm_offsets: Dict[str, ArmOffsets]):
    self.deck = deck
    self._arm_offsets = dict(arm_offsets)
    self._tip_lengths: Dict[str, int] = {}

  def labware_resource(self, resource: Resource) -> Resource:
    """The Tecan labware ``resource`` belongs to (itself, or the trough of a well)."""
    r: Optional[Resource] = resource
    while r is not None and not isinstance(r, LABWARE_TYPES):
      r = r.parent
    if r is None:
      raise ValueError(f"{resource.name} is not on Tecan labware")
    return r

  def placement(self, resource: Resource, heights: bool = True) -> Placement:
    """``heights``: as in ``resolve_deck_geometry``."""
    grid, site_index, carrier, labware = resolve_deck_geometry(
      self.labware_resource(resource), heights
    )
    return Placement(grid, site_index + 1, carrier, carrier.sites[site_index], labware)

  def labware_at(self, grid: int, site_index: int) -> Resource:
    """The Tecan labware on the carrier at ``grid``, site ``site_index`` (0-based, EVOware
    order)."""
    for r in self.deck.get_all_resources():
      if isinstance(r, LABWARE_TYPES) and isinstance(r.parent, ResourceHolder):
        try:
          g, s, _, _ = resolve_deck_geometry(r, heights=False)
        except ValueError:
          continue
        if (g, s) == (grid, site_index):
          return r
    raise ValueError(f"no Tecan labware on the deck at grid {grid}, site index {site_index}")

  def arm_offsets(self, name: str) -> ArmOffsets:
    return self._arm_offsets[name]

  def tip_length(self, tip_model: str) -> int:
    """Length (1/10 mm) of the tips of model ``tip_model``, from a tip rack on the deck."""
    if tip_model not in self._tip_lengths:
      for r in self.deck.get_all_resources():
        if isinstance(r, TipRack) and r.num_items > 0:
          tip = r.get_item(0).make_tip()
          self._tip_lengths.setdefault(tip.model or "", round(tip.get_size_z() * 10))
    try:
      return self._tip_lengths[tip_model]
    except KeyError:
      raise ValueError(f"no tip rack with {tip_model!r} tips on the deck") from None
