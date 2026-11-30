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
  overall height from 39.6 to 41.1 mm.

  The liquid heights were measured from the outside base. Subtracting the
  0.1 mm bottom thickness gives heights above the cavity floor. Piecewise-linear
  interpolation covers 50–1,500 uL (6.06–33.83 mm) in both directions.
  Values outside the measured range raise ValueError.

  Args:
    name: Name of the tube.
  """
  body_diameter = 10.4  # from spec, metric tube diameter in mm
  material_z_thickness = 0.1  # measured, outside base to cavity floor in mm
  outside_height_to_volume = {  # measured, height from outside base (mm) to volume (uL)
    6.16: 50,
    8.02: 100,
    11.87: 200,
    16.90: 400,
    18.82: 500,
    23.70: 800,
    27.72: 1_000,
    33.93: 1_500,
  }
  return Tube(
    name=name,
    size_x=body_diameter,
    size_y=body_diameter,
    size_z=39.6,  # from spec, height without cap in mm
    material_z_thickness=material_z_thickness,
    max_volume=1_500,  # from spec, nominal capacity in uL
    bottom_type=TubeBottomType.V,  # from spec, tapered bottom in section A-A
    model=thermo_TS_low_dna_binding_tube_1500uL_Vb.__name__,
    height_volume_data={
      round(height - material_z_thickness, 2): volume
      for height, volume in outside_height_to_volume.items()
    },
  )
