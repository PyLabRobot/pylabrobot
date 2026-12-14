# labware manufacturers and suppliers
from .agenbio import *
from .agilent import *
from .alpaqua import *
from .azenta import *
from .beckman_coulter import *
from .bioer import *
from .biorad import *
from .boekel import *
from .btx import *
from .carrier import (
  Carrier,
  MFXCarrier,
  PlateCarrier,
  PlateHolder,
  TipCarrier,
  create_homogeneous_resources,
  create_resources,
)
from .celltreat import *
from .cellvis import *
from .container import Container
from .container_rack import ContainerRack
from .coordinate import Coordinate
from .corning import *
from .deck import Deck
from .diy import *
from .end_effector import MechanicalGripper
from .eppendorf import *
from .errors import ResourceNotFoundError
from .formulatrix import *
from .greiner import *
from .hamilton import *
from .head_tool import HeadTool
from .imcs import *
from .itemized_resource import ItemizedResource
from .lid import Lid, Liddable
from .liquid import Liquid
from .manipulator import LinkBody
from .mckesson import *
from .n_channel_pipettes import NChannelPipette, TipMountingShaft, TipPickupMode
from .nest import *
from .opentrons import *
from .perkin_elmer import *
from .petri_dish import PetriDish, PetriDishHolder
from .plate import Plate
from .plate_adapter import PlateAdapter
from .porvair import *
from .powder import Powder
from .resource import Resource
from .resource_stack import ResourceStack
from .resource_state import (
  TipDropIntent,
  TipPickupIntent,
  VolumeTransferIntent,
  all_channels_succeeded,
  finalize_tip_ops,
  finalize_volume_ops,
  queue_tip_drops,
  queue_tip_pickups,
  queue_volume_transfers,
  successes_from_failed_channels,
)
from .revvity import *
from .rotation import Rotation
from .sarstedt import *
from .sergi import *
from .tecan import *
from .thermo_fisher import *
from .tip_rack import EmbeddedTipRack, NestedTipRack, StandingTipRack, TipRack, TipSpot
from .tip_tracking import (
  does_tip_tracking,
  no_tip_tracking,
  set_tip_tracking,
)
from .trash import Trash
from .trough import Trough
from .tube import Tube
from .tube_rack import TubeRack
from .utils import (
  create_equally_spaced_2d,
  create_equally_spaced_x,
  create_equally_spaced_y,
  create_ordered_items_2d,
)
from .volume_tracker import (
  VolumeTracker,
  does_volume_tracking,
  no_volume_tracking,
  set_volume_tracking,
)
from .vwr import *
from .well import CrossSectionType, Well, WellBottomType


def __getattr__(name: str):
  # TODO: Remove in v1
  if name == "TipTracker":
    from .tip_tracker import __getattr__ as deprecated

    return deprecated(name)
  raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
