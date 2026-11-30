# Thermo Fisher Scientific Inc.

Company page: [Thermo Fisher Scientific Inc. Wikipedia](https://en.wikipedia.org/wiki/Thermo_Fisher_Scientific)

> Thermo Fisher Scientific Inc. is an American supplier of analytical instruments, life sciences solutions, specialty diagnostics, laboratory, pharmaceutical and biotechnology services. Based in Waltham, Massachusetts, Thermo Fisher was formed through the **merger of Thermo Electron and Fisher Scientific in 2006**. Thermo Fisher Scientific has acquired other reagent, consumable, instrumentation, and service providers, including Life Technologies Corporation (2013), Alfa Aesar (2015), Affymetrix (2016), FEI Company (2016), BD Advanced Bioprocessing (2018),and PPD (2021).

A basic structure of the companiy, [its brands](https://www.thermofisher.com/uk/en/home/brands.html) and product lines looks like this:

```
Thermo Fisher Scientific Inc. (TFS, aka "Thermo")
├── Applied Biosystems (AB; brand)
│   └── MicroAmp
│      └── EnduraPlate
├── Fisher Scientific (FS; brand)
├── Invitrogen (INV; brand)
├── Ion Torrent (IT; brand)
├── Gibco (GIB; brand)
├── Thermo Scientific (TS; brand)
│   ├── Nalgene
│   ├── Nunc
│   └── Pierce
├── Unity Lab Services (brand, services)
├── Patheon (brand, services)
└── PPD (brand, services)
```

## Plates

| Description               | Image              | PLR definition |
|--------------------|--------------------|--------------------|
| 'KingFisher 96 deep-well plate'<br>Part no.: 95040450 (non-sterile), 95040460 (sterile)<br>[manufacturer website](https://www.thermofisher.com/order/catalog/product/95040450)<br>Polypropylene; V-bottom; 2000 uL total well volume.<br>Bottom thickness and height-volume calibration still require measurement. | ![KingFisher 96 deep-well plate drawing](img/thermo_fisher/thermo_TS_kingfisher_96_wellplate_2000uL_Vb.png) | `thermo_TS_kingfisher_96_wellplate_2000uL_Vb` |
| 'Thermo_TS_96_wellplate_1200ul_Rb'<br>Part no.: AB-1127 or 10243223<br>[manufacturer website](https://www.fishersci.co.uk/shop/products/product/10243223) <br><br>- Material: Polypropylene (AB-1068, polystyrene) <br> | ![](img/thermo_fisher/Thermo_TS_96_wellplate_1200ul_Rb.webp) | `Thermo_TS_96_wellplate_1200ul_Rb` |
| 'Thermo_TS_Nunc_96_wellplate_300uL_Fb'<br>Part no.: 165305<br>[manufacturer website](https://www.fishersci.com/shop/products/nunc-microwell-96-well-cell-culture-treated-flat-bottom-microplate/1256670#)  <br> | ![](img/thermo_fisher/Thermo_TS_Nunc_96_wellplate_300uL_Fb.webp) | `Thermo_TS_Nunc_96_wellplate_300uL_Fb` |
| 'Thermo_AB_96_wellplate_300ul_Vb_EnduraPlate'<br>Part no.: 4483354 (TFS) or 15273005 (FS) (= with barcode)<br>Part no.: 16698853 (FS) (= **without** barcode)<br>[manufacturer website](https://www.thermofisher.com/order/catalog/product/4483354) <br><br>- Material: Polycarbonate, Polypropylene<br>- plate_type: semi-skirted<br>- product line: "MicroAmp"<br>- (sub)product line: "EnduraPlate" | ![](img/thermo_fisher/Thermo_AB_96_wellplate_300ul_Vb_EnduraPlate.png) | `Thermo_AB_96_wellplate_300ul_Vb_EnduraPlate` |
| 'Thermo_Nunc_96_well_plate_1300uL_Rb'<br>Part no.: 26025X | ![](img/thermo_fisher/Thermo_Nunc_96_well_plate_1300uL_Rb.jpg) | `Thermo_Nunc_96_well_plate_1300uL_Rb` |
| 'thermo_AB_96_wellplate_300ul_Vb_MicroAmp'<br>Part no.: N8010560/4316813 (w/o barcode)<br>Part no.: 4306737/4326659 (with barcode) | ![](img/thermo_fisher/thermo_AB_96_wellplate_300ul_Vb_MicroAmp.webp) | `thermo_AB_96_wellplate_300ul_Vb_MicroAmp` |
| MicroAmp Fast Optical 96-Well Reaction Plate, 0.1 mL working volume<br>Part no.: 4346906/4366932 (with barcode), 4346907 (w/o barcode)<br>[Manufacturer website](https://www.thermofisher.com/order/catalog/product/4346906) · [Engineering drawing](https://documents.thermofisher.com/TFS-Assets/LSG/manuals/cms_042423.pdf) | ![Barcoded MicroAmp Fast plate](img/thermo_fisher/thermo_AB_96_wellplate_200ul_Vb_MicroAmp_Fast.png) | `thermo_AB_96_wellplate_200ul_Vb_MicroAmp_Fast` |
| 'thermo_AB_384_wellplate_40uL_Vb_MicroAmp'<br>Part no.: 4309849, 4326270, 4343814 (with barcode), 4343370 (w/o barcode). | ![](img/thermo_fisher/thermo_AB_384_wellplate_40uL_Vb_MicroAmp.jpg) | `thermo_AB_384_wellplate_40uL_Vb_MicroAmp` |

### KingFisher 96 deep-well plate

```python
from pylabrobot.resources import thermo_TS_kingfisher_96_wellplate_2000uL_Vb

plate = thermo_TS_kingfisher_96_wellplate_2000uL_Vb("kingfisher_dw")
```

The definition follows {download}`Thermo Fisher drawing 180-252M-01 <../../../pylabrobot/resources/thermo_fisher/engineering_diagrams/thermo_TS_kingfisher_96_wellplate_2000uL_Vb.pdf>`
for parts 95040450 and 95040460: 127.8 x 85.5 x 44 mm overall, 9 mm well spacing,
8.3 mm openings, and 42.3 mm cavity depth. The [manufacturer's FAQ](https://www.thermofisher.com/order/catalog/product/95040450/faqs)
specifies 2000 uL total well volume; this is not an instrument processing-volume limit.

The drawing leaves the bottom plastic thickness unspecified. Until measured, well origins
provisionally sit at the inner bottom, 1.7 mm above the plate base, and operations requiring
`material_z_thickness` remain unsupported. The 1.7 mm offset is not the plastic thickness:
it also includes the clearance below the well. The rounded square
openings are represented by rectangular bounds. Height-volume calibration, stacking pitch,
and lid geometry are not defined. Verify the physical fit and calibrate liquid heights before
using this starter definition in a liquid-handling workflow.

## Tubes

| Description | Image | PLR definition |
|-------------|-------|----------------|
| Low DNA Binding Snap Cap Microcentrifuge Tube, 1.5 mL<br>Polypropylene, graduated, V-bottom<br>[3404-DLB (standard)](https://www.thermofisher.com/order/catalog/product/3404-DLB) · [3401-DLB (Sustain Series)](https://www.thermofisher.com/order/catalog/product/3401-DLB) | ![Thermo Scientific 1.5 mL low DNA binding tube](img/thermo_fisher/thermo_TS_low_dna_binding_tube_1500uL_Vb.webp) | `thermo_TS_low_dna_binding_tube_1500uL_Vb` |

The model uses the uncapped height of **39.6 mm** and the metric table's nominal
body diameter of **10.4 mm**. The imperial table lists the diameter as 0.43 in
(10.92 mm). For clearance, the outer rim spans **12.78 mm** (0.503 in × 25.4 mm/in),
and the tube stands **41.1 mm** tall with the cap closed. See page 4 of the
{download}`Thermo Fisher specification sheet <../../../pylabrobot/resources/thermo_fisher/engineering_diagrams/thermo_TS_low_dna_binding_tube_1500uL_Vb.pdf>`.

The height–volume calibration uses eight liquid heights measured from the outside
base. Subtracting the **0.1 mm** bottom thickness gives heights above the cavity
floor. The tube uses linear interpolation between measurements in both directions
over **50–1,500 µL** (**6.06–33.83 mm** above the cavity floor). Values outside
this range raise `ValueError`.

## Troughs

| Description               | Image              | PLR definition |
|--------------------|--------------------|--------------------|
| 'thermo_nunc_1_troughplate_90000uL_Fb_omnitray'<br>Part no.: 165218, 140156, 242811, 264728 | ![](img/thermo_fisher/thermo_nunc_1_troughplate_90000uL_Fb_omnitray.jpg.avif) | `thermo_nunc_1_troughplate_90000uL_Fb_omnitray` |
| 'ThermoFisherMatrixTrough8094'<br>Part no.: 8094<br>[manufacturer website](https://www.thermofisher.com/order/catalog/product/8094) | ![](img/thermo_fisher/ThermoFisherMatrixTrough8094.jpg.avif) | `ThermoFisherMatrixTrough8094` |
| 'thermo_TS_nalgene_1_troughplate_300mL_Fb'<br>Part no.: 12001300 (non-sterile), 12001301 (sterile) <br> [manufacturer website](https://www.fishersci.com/shop/products/nalgene-disposable-polypropylene-robotic-reservoirs/12565571)| ![](img/thermo_fisher/thermo_TS_nalgene_1_troughplate_300mL_Fb.jpeg) | `thermo_TS_nalgene_1_troughplate_300mL_Fb` |
## Plate Adapters

| Description               | Image              | PLR definition |
|--------------------|--------------------|--------------------|
| 'thermo_AB_96_plateadapter_MicroAmp'<br>Part no.: 4312063<br>[manufacturer website](https://www.thermofisher.com/order/catalog/product/4312063)| ![](img/thermo_fisher/thermo_AB_96_plateadapter_MicroAmp.jpg) | `thermo_AB_96_plateadapter_MicroAmp` |
