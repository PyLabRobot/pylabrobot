"""Resource definitions for Thermo Scientific tubes."""

from pylabrobot.resources.tube import Tube, TubeBottomType


def thermo_TS_low_dna_binding_tube_1500uL_Vb(name: str) -> Tube:
  """Thermo Scientific 1.5 mL Low DNA Binding Snap Cap Microcentrifuge Tube.

  The standard polypropylene tube (3404-DLB) and the biobased polypropylene
  Sustain Series tube (3401-DLB) share the same drawing on page 4 of
  :download:`Thermo Fisher specification SPEC-8341279
  </../pylabrobot/resources/thermo_fisher/engineering_diagrams/thermo_TS_low_dna_binding_tube_1500uL_Vb.pdf>`.

  The footprint uses the metric table's 10.4 mm nominal body diameter. The
  imperial table lists 0.43 in (10.92 mm). The rim extends beyond the modeled
  body to 12.78 mm (0.503 in × 25.4 mm/in). Closing the cap increases the
  overall height from 39.6 to 41.1 mm. Bottom thickness and the relationship
  between liquid height and volume are unknown.

  Args:
    name: Name of the tube.
  """
  body_diameter = 10.4  # from spec, metric tube diameter in mm
  return Tube(
    name=name,
    size_x=body_diameter,
    size_y=body_diameter,
    size_z=39.6,  # from spec, height without cap in mm
    max_volume=1_500,  # from spec, nominal capacity in uL
    bottom_type=TubeBottomType.V,  # from spec, tapered bottom in section A-A
    model=thermo_TS_low_dna_binding_tube_1500uL_Vb.__name__,
  )
