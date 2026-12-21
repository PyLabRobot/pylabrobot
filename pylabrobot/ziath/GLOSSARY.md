# Ziath glossary

**Scanner**: the whole Ziath unit that reads a rack of tubes from below.

**Camera**: the imaging head inside the scanner that takes the picture of the rack's underside.
Not the scanner as a whole.

**Rack**: the SBS-footprint tube rack placed on the scanner bed.

**Position**: one place in a rack where a tube can sit, named like a well (`A1` … `H12`).

**Tube code**: the 2D Data Matrix code printed on the bottom of a tube.

**Rack barcode**: the 1D barcode on the side of a rack. It identifies the rack, not a tube.

**Scan**: one read of a whole rack. It gives, for every position, a tube code or a status.

**Image**: the picture of the rack's underside that a scan is read from. It can be taken
without reading any codes.

**Empty**: a position with no tube in it.

**No-read**: a position where a tube is present but its tube code could not be read. (DataPaq
calls this "DECODE FAILURE".)

**Controller**: one of the Express's two networked boards (`10.241.100.1`, `10.241.100.2`). Each
drives two sensors and returns both of their images in one frame.

**Sensor**: one image sensor inside the Express. Four sensors each see about a quarter of the rack;
row D is seen by both the top and the bottom sensors. Named by controller and byte plane (`1even`,
`1odd`, `2even`, `2odd`).

**Well calibration**: where each position lies in each sensor image, for one Express unit. Made
once with a rack that has tubes in all outer positions. Not the controller's stored factory
calibration, which this driver does not use.
