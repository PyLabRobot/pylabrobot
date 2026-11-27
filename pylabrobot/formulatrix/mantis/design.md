# How this integration is built

The patterns the Mantis integration is written to, so that a new feature can follow them and an
existing one can be checked against them. Each is stated as a rule, with where it is followed. The
last section lists what is open and where the code does not follow a rule yet.

## The layers

```
device.py                    MantisDevice, a Resource, and the Mantis() factory. setup() / stop(),
                             the driver, the parts; places the arm's links from a pose read.
driver/carousel_configuration.py
                             CarouselConfiguration. Serial-matched carousel geometry and motion
                             settings, from a declared block or read from the OEM database without
                             modifying it.
driver/master.py             MantisDriver. Owns the link, the reader, reply matching, events,
                             the sequencer, discovery and the saved configuration; reads the
                             motors; halts the device at stop; shows setup and stop on the LED
                             bar.
driver/arm_kinematics.py     The arm's geometry and units: device units, inverse and forward
                             kinematics, the absolute encoder's correction. Pure maths.
driver/stage_transform.py    The stage transform: where a point on the wellplate is in the arm
                             frame. Pure maths.
driver/events.py             The events the device sends unasked: their codes, what each carries
                             and how it is logged.
driver/simulator.py          MantisSimulationDriver, MantisSimulationArm,
                             MantisSimulationPlateClamp, MantisSimulationPump, MantisSimulationRfid,
                             MantisSimulationLedBar, MantisSimulationDropSensor. Answer from the
                             declared configuration; nothing reaches a wire.
driver/framing.py            The frame: header, check word, splitting, payload strings, boards.
driver/errors.py             MantisError and one error per kind; what the device's codes mean.
driver/configuration.py      DeviceConfiguration: what the device answered about itself.
driver/oem_config.py         The unit's own values, read from its vendor
                             .config and sequence files, into a declared configuration.
driver/sequence_files.py     The unit's sequence files: the waypoints of a route that moves the
                             arm.
driver/confirmed_firmware_versions.py
                             The firmware sets confirmed on a device, per generation.
driver/features/             One class per thing the device is fitted with: Arm, PlateClamp, Pump,
                             Rfid, LedBar, DropSensor, MantisCarousel.
driver/recordings/           One real Mantis of each generation: its configuration and unit values.
resource_model/              The parts the device is modelled as, their files and manifest.
liquid_classes/              MantisLiquidClass and mantis_mapping, by viscosity band and chip type.
```

## The patterns

A Mantis has up to two LC3 carousels, `driver.left_carousel` and `driver.right_carousel` (also on
the device), each None until discovery sets it up from its declared block (M3). An LC3 is a USB
device of its own: product `LC3` and its serial, commands on interface B, its RFID reader on
interface A. `MantisCarousel` uses `MantisDriver`'s command transport and motor reads without
running Mantis feature discovery. All commands address motor 0 on the carousel's board 0. Setup
reads firmware and travel limits without moving, then sets up the reader as the Mantis's is set up
(one that does not answer is left out, logged). Homing establishes the flag reference; positioning
selects the nearest equivalent angle within the limits and applies the configured backlash approach
on a decreasing move. Completion requires the matching event and an idle, homed status without
faults; after a move the position read back must lie within `_POSITION_TOLERANCE` (0.01 motor units)
of the target, where the captured moves read back within 1e-4. Failure or cancellation stops the
motor. A carousel turns, homing included, only once the Mantis's arm is brought up and its head
reads at idle (`request_is_parked`), out of every slot; nothing is sent otherwise.
`request_tag(slot=...)` turns the slot to the reader's angle (`rfid_slot_one_position`, the vendor's
`RfidCarousel<capacity>Offset`, a slot's angle counted from it as the vendor's software counts the
chip slots'), then, holding the carousel's lock, reads back that it stands there
(`_check_at_position`) and reads its tag as `Rfid.request_tag` does (`describe_tag`). Only a read
that ends in a whole tag or an empty field counts: one that times out or is malformed raises, so a
slot is never taken as empty from it. The Mantis's `stop` stops each carousel in place and closes
its links. The arm picks a chip up from a carousel and places it back through the chip
calls (below).

**M1. One driver. Features hang off it.** (STAR P1.) A feature is a plain class holding `_driver`
and sending through it. No per-feature backend or frontend.

**M2. The generation comes from discovery.** `_request_configuration` reads the firmware version
on boards 0, 10, 11 and 12. Only board 0 must answer. Board 11 gets two attempts, each other board
one, and one that times out, refuses or answers a malformed version is absent, not a fault: it is
logged and recorded as `None`. Board 11 answering means v4; absent means v3. A unit whose arm block
has absolute-encoder references is refused as a v3, so a v4's arms are never seated against their
stops. Board 0's version string and the serial number decide nothing.

**M3. Nothing exists until the device says it is fitted; one class per feature.** (STAR P2.)
`discover` reads the configuration (`_request_configuration`), checks it against a declared one,
then `_discover_features` builds the features it lists; a refused setup builds none. The RFID reader
is the exception: `discover` builds it when it answers its ping on interface A, after every opening
of the link. Each feature is an `Optional` attribute of the driver, `None` until built:
`plate_clamp` from the unit's `plate_clamp` block, its `controller` key matching the boards (a
pressure-board output and board 10, or levels and board 12); `pump` when board 10 answered; `arm` on
every unit; `led_bar` and `drop_sensor` only on a v4 whose board 12 answered; `left_carousel` and
`right_carousel` from their declared blocks, once the LC3 answers its firmware and limit reads (one that does not is
left out, logged), set up again after every opening of the link. Every feature is one class on both
generations, with the same public methods. The generation selects only private plumbing, in the fork
points listed in M6, each written `== "v3"` / `== "v4"` and refusing any other value. Where a v3
lacks the hardware (absolute encoders, a motor clamp state) the method raises
`MantisConfigurationError`; where a v3 path has not run on a device it raises `NotImplementedError`.

**M4. A configuration holds facts only, and is data.** (STAR P3, P13.) `DeviceConfiguration` holds
what the device answered: generation, firmware versions and the pressure board's sensor
calibration (`feedback_sensor_parameters`), read at setup and never written.
`save_configuration` writes it; `declared_configuration_json` reads one back and setup refuses if
the device disagrees on a fitted field (`FITTED_FIELDS`). The calibration is neither saved nor
declared: the bottle and chip sensors' offsets are re-zeroed on the device between sessions, so
they are read at every setup. A declared file that holds one, saved by an earlier version, loads;
it is ignored. A simulated pump answers the generation's recording's.
Each feature gets its own configuration when it is added, holding its own facts; the device
configuration does not grow per feature, the calibration excepted, as discovery reads it with the
firmware versions. The arm's is `MantisArmConfiguration` on `arm.configuration`, as the PF400's
`PreciseFlexArmConfiguration`: the motor limits, read for it at setup, and the unit's `arm`, `zones`,
`approach_paths` and `stage` blocks. The motor limits are read at every setup and checked against every
target, so they are not compared with a declared file; only the generation is fitted.

**M4a. A unit's own values come from its folder or its declared file, else its generation's
recording.** What is set per unit and cannot be read off the device sits in the unit's vendor
`Data/Device/Configs` folder (`oem_config_directory`). Each value is a block (`UNIT_BLOCKS`): where
the folder and the declared file both hold it they must agree, or setup refuses listing the
differences; one source suffices; with neither, the generation's recording supplies it, less
accurate on this unit. A file saved before a block or a non-fitted device field existed still loads:
each value it lacks comes from the folder, else the recording, in simulation too, with one warning
naming each and where it came from. A later block or field is optional the same way.
`save_configuration` saves the unit's blocks, never a recording's, so after one setup with the
folder the saved file alone carries them. A block is loaded only where its source applies:
`plate_clamp.levels` for a clamp driven as a DC motor, or its auxiliary output for a pneumatic
clamp controlled by the pressure board, `rfid.slot_to_antenna` where `RFID.config`
exists, `led_bar.number_of_leds` where `Device.config` sets `NumberOfLed`, `arm` where the unit
declares the arms' absolute encoder references (a v4), its encoder correction from the `Data`
folder, otherwise the v3's home frame, flag searches, retract and backoff settings and route to
idle; `zones` where the unit declares its zones (a v4), with each zone's routes, and
`approach_paths`, the unit's paths from idle to the waste (`"waste"`, the file `Dispense.config`
names, as the vendor reads it) and to each wash position
(`"wash_1"`, `"wash_2"`), from `System/Sequences/Common`; `stage` where the unit
declares its stage transform, with its tilt and arm type and the plate holder's origin from the
`Data` folder; `inputs` where the install has `System/Inputs`: each chip rack input slot's default
prime and recovery volumes, by input source (`"tube"`, `"pipette_tip"`) and chip type, from
`Input<n>.config`, chip slot n's (its `Type` `ACC`, as `ChipChanger.config` and `RFID.config`
name the chip racks). `left_carousel` and `right_carousel` come from the declared file
only: `CarouselConfiguration`'s fields (`CarouselConfiguration.from_oem_database` reads them from the
vendor's `data.db`), with `pick_up_path`, the head's path into the slot at the head, measured on
the unit, as the vendor's LC3 route missed the chip on one.

**M4d. Motion calibration never comes from a recording.** A block that calibrates motion
(`MOTION_CALIBRATION_BLOCKS`: `arm`, `zones`, `approach_paths`, `stage`, `left_carousel`,
`right_carousel`) comes from the unit's folder or
its declared file only (the carousel blocks from the declared file only, M4a); no recording holds
one. Without it, nothing that needs it is sent: without
`arm` `Arm.initialize` refuses, and so does `setup` unless `skip_arm=True`, on both
generations; without `zones` the head
is moved to idle from near idle only; without `approach_paths` a move to the waste or a wash refuses; without
`stage` a move to a wellplate refuses. An arm type other than `Standard` is refused. A route file is
read whole and refused on any line it does not understand, never skipped. Factory files (encoder
corrections, taught sequences) are never committed; tests use synthetic tables, but for one v4's
and one v3's stage block and slot path, which the well and dispense tests need to send those
units' captured moves.

Which vendor values are the unit's own, from a v3 and a v4 install side by side:

| values | file | |
|---|---|---|
| deck transform and tilt: `MicroplateTransformationMatrix`, `MicroplateOffsetX/Y` | `Device.config` | the unit's |
| arm offsets `Motor.1/2.Offset`; homing `Motor.1/2.HomingPositionN`, `HomingPositionA` (v4) | `RobotArm.config` | the unit's |
| absolute-encoder correction (v4) | `System/Encoder Correction/*.csv` | the unit's |
| plate holder origin | `Device/Adapters/SBS Adapter.ad.txt` | the unit's |
| chip changer and sequence safe Z (`ChipChanger.MovementZ`, `*.seq.txt`) | `ChipChanger.config`, sequences | unit or generation, unsettled |
| clamp levels, RFID antennas, LED count (`NumberOfLed`, v4) | `Device.config`, `RFID.config` | one unit seen; read as the unit's |
| each input slot's default prime and recovery volumes | `System/Inputs/Input<n>.config` | the unit's, set per slot |
| deck reference points and heights, arm geometry, drop verification | `StageTuning.config`, `RobotArm.config`, `DropVerification.config` | the same on both units |
| chip catalogue and liquid classes | `System/`, `Device/Others/` | the software's; liquid classes ship as code (M4c) |

**M4b. Errors are one class per kind, under `MantisError`.** (STAR's errors by kind.) Each also
subclasses the built-in it corresponds to, so an `except RuntimeError`, `ValueError` or
`TimeoutError` still matches. A device code is carried on the error, and what it means is a table
(`MOTOR_ERROR_CODE_DESCRIPTIONS`, `CLAMP_STATE_DESCRIPTIONS`, ...), not a class per code. A state
the device reports as a failure raises at once, never after a full wait.

**M4c. Liquid classes ship as code.** (STAR's `liquid_classes/mapping.py`.) A liquid class is plain
data, one per (viscosity band, chip type) in `mantis_mapping`, taken from a v4 install's table,
which follows the software's chip catalogue, not the unit. A dispense takes one per call; its
explicit arguments win. No lookup by viscosity: the bands leave gaps (5.5 cP is in none).

**M5. One command in flight; replies match on packet number and board.** The reader runs from setup
to stop. A frame with a code from 0x0200 is an event: it is logged by its content (`describe_event`;
a code not decoded, such as 0x7FFF, by its number) and goes to every waiter registered for its board
and code whose `match` accepts its payload (`_expect_event`, before the command that causes it is
sent, then `_wait_for_event`). Board 0's input changes also go to the drop sensor, which counts each
turn on of its input (`DROP_SENSOR_INPUT`) as a drop. A motor-error event fails every waiter for a
motion event (`MOTION_EVENTS`) at once with `MantisMotionError`. An event whose payload does not
match its layout is dropped before any waiter sees it. A reply nobody is waiting for is logged and
dropped. A size field no frame can have (`MAXIMUM_FRAME_SIZE`) drops one byte at a time until a
frame starts. A read that times out is resent with the same packet number, up to `attempts`. A
command that writes or moves is sent once (`attempts=1`), never resent. A failed read ends the
reader: the command in flight and every event waiter fail with it, and every later command,
including one already waiting for the lock, raises until setup runs again. `stop` fails the command
in flight and every event waiter. After a failed read, `stop` (and `setup`, which runs it first)
sends nothing: it closes the dead link with one warning.

**M5a. The sequencer plays queued items; a queue write is checked by its reply.** Clear (61),
start (62), stop (63) and abort (64) are `_unchecked_fw_*` calls, sent once, returning the reply's
word. `_queue_ppi_write` numbers each item from 1 to `LAST_QUEUE_ITEM` per opening of the link and
sends it once (`_unchecked_fw_queue_write_ppi`, command 65). A reply of -1 free slots means the
queue was full and the item not queued: it is sent again under the next item, for at most
`default_queue_full_timeout`; a non-zero error word raises `InvalidQueueItemError`.
`_wait_for_queue_item` waits for the item's progress event with nothing left queued; the reader
keeps the last such item, so a report that came with the reply is not missed. A move of all three
motors is queued the same way (`_unchecked_fw_queue_move_item`, command 68, `_queue_move_item`);
a motor sent all zeros does not move.
As seen on a v4: a duration is in steps of 1 ms. A sequencer not started takes 200 items
(`SEQUENCER_QUEUE_SIZE`), then answers -1; a clear frees the slots. A frame written twice under
one packet number is queued twice, so a queue write is never resent. A clear empties the queue
but does not stop a running sequencer. Stop lets the queue play out, then reports it stopped;
abort finishes the item playing, reports it stopped and keeps the rest for the next start. Only a
clear drops items. On an idle sequencer, stop and abort keep the queue and report nothing. Clear,
stop and abort answer 2 when sent while the sequencer runs, 0 when it is idle.
Every progress event from board 0 sets `_sequence_progress`, the item played last, which the LED
bar's dispense progress follows; opening the link clears it.

**M6. The wire speaks the device's units; reads return them.** (STAR P4.) Every read returns what
the device sent, decoded but not converted, until the feature that owns it knows the conversion.
A feature then converts in one place, on its configuration, and speaks PyLabRobot's units. No unit
suffix on names in default units. The arm converts in `arm_kinematics`: 200 device units per motor
revolution, degrees on the arms and mm on Z (down from its flag), each rate rounded up half a step
as on the wire. A joint state keeps the motor's sign (Z down from its flag). The routes, zones and
kinematics keep the frame their files write: the arm frame, Z down from its flag, typed
`MantisArmCoordinate` so it never passes for a deck-frame `Coordinate`. Every public position and
height (`is_xy_reachable` included) is the nozzle's in the deck frame, every public speed the
nozzle's in mm/s and mm/s²; degrees/s stay inside, on the wire. `_get_arm_frame_location` and
`_get_deck_frame_location` convert between the two. Over the plate holder a point goes through
the stage transform (`stage_transform`) in full: y flipped to run from the holder's back edge, the
height taken below the unit's `ReferenceHeight` (`StageTuning.config`), the arm type, the holder's
origin, the projective matrix on x and y and the tilt on z; a point read back is the matrix
inverted, so it reads where it was sent. Elsewhere x and y go through the arm frame fitted once to
the stage over the holder, its edges included (`_get_deck_to_arm_transform`): one turn and shift, as
the resource model places the arm by the manufacturer's model and each unit's differs by
millimetres. A height is always the stage's, its tilt extended past the holder.

The arm's generation fork points (`Arm._get_generation`):

- `Arm.__init__`: a v4 refuses a v3 `arm` block.
- `_check_calibrated`: a v4 needs `offsets`, `homing_position_a` and `encoder_correction`; a v3
  its v3 block (`_get_v3_arm_configuration`).
- `initialize`: `_initialize_v4` on a v4, `_initialize_v3` on a v3.
- `_request_absolute_device_position`: a v3 raises `MantisConfigurationError`, and so
  `request_absolute_joint_state`: a v3 has no absolute encoders.
- `_request_arm_joint_state`, where the arms are for zones, routes, parking and the parked read: a
  v4's absolute encoders, a v3's motor positions (command 27).
- `request_joint_state`: a v3 raises `MantisMotionError` before this connection's bring-up, so
  does every read above on a v3.
- `_check_initialized`: a v3 raises `NotImplementedError` after its bring-up, until a v3 has run
  its moves; so park, the waste, the washes and recovery too. A chip pick-up, a placement and a
  prime run on a v3 from idle only; a placement also from where a prime left the head
  (`_check_v3_at_idle`, the end of `V3_CHIP_CHANGER_ROUTE`), as a v3 placed its chip after a prime.
- `recover_from_fault`: a v4 recovers to idle from its absolute encoders, a v3 runs its bring-up
  again.
- `_halt`: a v3 stops its motors and is not parked until a v3 has run its moves. A stop refused
  for a chip on the head leaves it brought up, as a v4, so the chip can be placed back.

**M6a. Numbers shown to a user are mm and degrees to 2 decimals; nothing else is rounded.** Logs,
exception messages and reprs print mm and degrees with 2 decimals (Z's encoder resolves about 6 µm;
0.01 degree is about 15 µm at the arm's reach). Returned values are not rounded beyond PLR's
`Coordinate`, and nothing sent is ever rounded.

**M7. A range is checked before anything is sent.** (STAR P5.) A read accepts only the indices
seen on a device (`MOTORS`, `ABSOLUTE_ENCODER_MOTORS`, the boards, `PRESSURE_CONTROLLERS`);
`_check_index`, and the pump's `_get_controller_index`, raise `ValueError` before a frame is built.

**M8. A command that changes the device has one raw call and one public method.** (STAR P7, P8,
P9.) The raw call is `_unchecked_fw_*` and sends once; the public method checks its arguments, then
confirms what the device reports. `lock` checks the level against the declared levels, calls
`_unchecked_fw_do_plate_clamping` and reads the clamp state until it reports clamping done.
Clamping done (3) is the lock's timer running out, not a plate held: a device test read the same
states at the same times with and without a plate.
`Arm.initialize` matches the recorded v4 startup command for command: energise the arms, declare
them three times where their absolute encoders read, set their following error, clear Z, then
recover to idle. Recovering declares the arms, moves them along the head's zone's route to its safe
XY, homes Z (waiting for its home-done event), twice declares them and moves along the zone's route
to idle, and homes Z; the zone is read again before each route, from the controller's position
just declared. `recover_from_fault` stops every motor, clears Z's faults then the arms', and
recovers the same way, as in a recorded recovery after a motor error. A route moves each motor its
line names on its own (command 22), as in the recorded recoveries; every target is checked first. A
command 22 answers a motor error code, and one not 0 raises `MantisMotionError` before the next
move is sent. A move reads each motor's status until none moves; a fault bit raises
`MantisMotionError`. Routes move at the `ROUTE_*` profile, the only one queued moves were recorded
at; the other moves take the arms at it too unless an xy speed is given. A move that fails stops
each motor at that move's own acceleration. Idle is
`POST_HOMING_POSITION` (the same on every unit seen) less the unit's offsets; a route line's
(x, y) goes through the same inverse kinematics, so a line at (15, 31.180) is sent as such.

The moves are built bottom up. `move_to_joint_state` moves the motors a joint state names, queued
(command 68), the sequencer cleared and started before each item and the item waited for. A move of
Z alone is one item. A move of an arm motor is guarded, as v1 STAR's moves across the deck
(`move_to_xy_positions`): Z rises first to `minimum_traverse_height_start` (the nozzle's height above
the deck over where it starts and ends; `default_minimum_traverse_height` when None, and with that
None `SAFE_HEIGHT` above Z's flag) if its encoder reads it below, by command 22, and is
read back by its encoder (command 84, within `Z_TRAVERSE_TOLERANCE`) or it raises; then the arms move
with Z held; then Z, if named. `move_to_xy_position` takes the nozzle to a deck-frame (x, y) through
the inverse kinematics on it; `move_to_location` adds Z's move to the location's height;
`move_to_z_position` moves Z alone where the nozzle stands. Every public move that moves the arms is
guarded, but for a dispense, which moves as the captured dispenses do (below).
Every move checks every target against the motor limits read, and Z's speed and acceleration
against `Z_SPEED_RANGE` and `Z_ACCELERATION_RANGE`, before anything is sent. Nothing models the
chip racks.

An xy speed in mm/s turns into each arm motor's by its turn over the nozzle's straight-line
distance, acceleration likewise: the motors start and end together, the move takes as long as a
straight one would, and the nozzle's path is not straight. Of the two, one not given is the route
profile's on the motor turning most, scaled down on the other. Without either, given or
`default_xy_speed`/`default_xy_acceleration`, the arms take the route profile. `park` rises and reads Z back the same way, then follows the zone's
route to idle.

`move_to_waste` and `move_to_wash(position=...)` follow the unit's approach paths, queued line for
line as in the recorded move to the waste, from wherever the head stands, which is read from the
motors, never remembered. A head on a path's descended part (after its last line at the safe
height, within `APPROACH_PATH_TOLERANCE` of a line) is on that path. On the target's path it goes
on from there. On a neighbouring path, one sharing the target's descent (the two washes), it goes
back to that path's safe-Z line (its last line but one), then to the target's and down. On another it goes back to the last line the two share, then
forward. In the open it is parked first. Going back, a path's lines play backwards as written, one
queued item each, as captured; back to the path's start, the line the head stands at is sent
first. Every other move across, and `park`, from a pose on a path first goes back along it to its
start, every argument checked before; a move of Z alone there is refused.

`pick_up_chip` and `place_chip` go around the slot's path to (15, 30) at the safe height
(`_get_chip_changer_route`): `CHIP_CHANGER_ROUTE` on a v4, `V3_CHIP_CHANGER_ROUTE`, at Z's flag, on
a v3, each as its generation sent it; around a carousel's slot `CHIP_CHANGER_ROUTE`, as a v3 ran it. They wait, as captured, at a chip slot's attach line: the last
line before the head first moves sideways below the generation's safe height, the head lowered in
the slot. By the path's shape the sideways move after it takes the chip on, and played backwards the
sideways move before it leaves the chip in the slot (not yet watched on a device). So
`attached_chip` and `current_chip` change once the device has played the attach line, even if a
later move fails or is cancelled: a pick-up counts the chip on the head from there, a placement
until there. That is the safe side: a head that may carry the chip counts as carrying it, so `stop`
does not lower Z with it; only a head stopped before a pick-up's sideways move, or after a
placement's, counts as without it.

`pick_up_chip` takes a slot or the chip in one, found by its spot; `place_chip` takes the slot.
`attached_chip` is the chip on the head, `current_chip` the slot it came from. The chip is the one
assigned to that slot's spot in the resource model, else one built from the type its tag reads
(`get_chip_factory`); a chip type with no definition is picked up all the same, `attached_chip`
None. `pick_up_chip(chip_number)` of the chip already on the head sends nothing; of another, once
that slot's tag shows a chip, it places the head's chip back first. A v3 picks up and places from
idle only. `place_chip` without a chip on the head logs a warning and sends nothing.
`place_chip(..., recover_liquid=True)` is refused: no capture shows a placement that recovers the
liquid (open point 54). `Mantis.pick_up_chip` and `Mantis.place_chip` pass to the arm's.

A chip number after the chip slots (`CHIP_SLOT_RACKS`) names a carousel's slot by the declared
blocks, whether or not each carousel answered at setup: the `left_carousel` block's capacity from
7, then the `right_carousel` block's (`Arm._get_carousel_slot`; open point 73). A declared
carousel that did not answer leaves its numbers refused (`MantisConfigurationError`, nothing
moves), never shifted to the other's. The chip on the head is taken for its chip number too. A
carousel's chip is picked up and placed as a chip slot's, along the carousel's `pick_up_path` (its
attach line found the same way), with these checks, in order: the path exists and every line is
within the motor limits; a v4 is refused (none has run it); a v3 must stand at idle
or (15, 30), where its prime or dispense leaves it (`_check_v3_at_idle`), and from there first moves
to idle, by the first two moves of the captured placement after a prime; the carousel is homed and the slot turned over the LC3's reader, each only
with the head read at idle, and the tag, read whole, must show a chip for a pick-up, none for a
placement; then the slot is turned to the head (`_hold_at_slot`) and the carousel must read homed,
still, without faults and at the slot's calibrated angle (`_check_at_position`), or nothing moves
into it. The carousel's lock is held from that read until the head is back at idle, so no turn
starts while the head is in or below the slot; a turn asked for meanwhile waits for it, then
checks the head as above. The chip is built from the tag's type: a carousel's chip has no spot in
the resource model.

`park`, `move_to_waste` and `move_to_wash` take `with_model_updates` (False by
default). True: each queued item is played on its own (61, 62, 68) and each route step moved, then
the pose read (84) and passed on, so the 3D model and the simulator follow every segment. Each item
ends with every motor's move done before the next starts (seen in a capture), so the path is the
same; without an observer nothing more is read. False plays a path in one go and reads the pose once
at the end, as the stop's park always does.

True is the one to use in simulation, or with the 3D viewer open: the model follows every point of
an approach path or zone route instead of jumping to its end. It is False by default because, on a
device, each segment then waits for its own play and its reads. Measured on a v4, the same targets
in both modes:

| call | True | False | extra |
|---|---|---|---|
| `move_to_waste()` from idle | 4.64 s | 3.42 s | +1.22 s (+36%) |
| `move_to_wash(position=1)` from the waste | 9.03 s | 6.78 s | +2.25 s (+33%) |
| `move_to_wash(position=2)` from wash 1 | 1.19 s | 1.08 s | +0.11 s (+10%) |
| `park()` from wash 2 | 6.72 s | 5.44 s | +1.28 s (+24%) |

On a v3, `Arm.initialize` (`_initialize_v3`) first homes Z, before the arms move: a following
error an arm motor reports at the opening status read is logged as a warning, then cleared so Z's
check for a slipped motor passes. Then it follows the captured cold start: it seats the arms
against their stops (`_seat_arm_motors`, at most `SEAT_PASSES` passes) and backs them off from
where command 27 reads them, homes Z with the unit's Z values (`_home_z`, its following-error
check and home-done wait as on a v4), repeats both, homes the arms in order 1 then 0
(`_home_motors`, each waiting for its home-done event), declares the home frame
(`_declare_home_frame`, at `HOME_FRAME_DEVICE_*`) and follows the unit's route to idle at motor
0's homing speed. Following errors are tolerated while seating and homing; other fault bits fail
at once, and the bring-up ends with a strict status check. Failure or cancellation stops all three
motors and logs where they stopped. A v3 stop sends no park move.

`PlateClamp` forks on `auxiliary_output is None` in `lock`, `unlock`, `request_locked`,
`request_state` and `_release`: board 12 without one, a pressure-board output with one. On an
output, `lock` takes no level, switches the valve on and starts the air pump if needed; readbacks
confirm both control states, never plate contact or pressure, and `request_state` raises
`MantisConfigurationError`. Unlock releases the valve and leaves the pump on; shutdown also turns
off a pump started by the clamp, and a pump already running stays on. The clamp serializes these
operations, owns a pump change before sending it, and attempts valve release and pump restoration
independently on failure or cancellation.

`Pump.prime_chip(chip_number, ...)` and `Pump.recover_reagent(chip_number, ...)` play what a
device sends, as captured, for the chip from slot `chip_number`. A prime picks it up first
(`Arm.pick_up_chip`, nothing moves when it is on the head, a swap when another is), as the vendor's
prime takes a chip; every argument and chip-type check runs before, the slot's tag read for a chip
not on the head, so a refused prime moves nothing. A recovery refuses with
`MantisConfigurationError` unless the chip is on the head: it follows a dispense, never a pick-up.
The chip types each generation's captures show are the ones run (`PRIMED_CHIP_TYPES`,
`RECOVERED_CHIP_TYPES`): on a v4 the low and high volume Hi-Fi chips, on a v3 a high volume chip's
prime; a v3 recovery is refused, nothing sent. Each clears and starts the sequencer, then starts the
pump if it is off (`_start_pump`): on a v4, the first time since setup, every valve is queued closed
first, as a v4's startup does, else the pressure pushes air back into the input (a v3 never does);
then the pump on and each line enabled with the target last set on it, none before the first, and
`START_PUMP_DELAY`. `_set_pressures` sets the liquid class's prime or recovery pressures as the
chips' preparing-pressure sequence: the vacuum, through 0 on a v4, settled; the bottle let off; the
chip line, settled within `SETTLE_TIMEOUT` or `MantisPressureError`. A prime then queues the waste's
path, the small then the large drops (`_get_pump_cycle`, a v4's split), the safe state, the way back
out of the waste and the four lines to (15, 30) at the safe height (`CHIP_CHANGER_ROUTE`; a v3's at
Z's flag, `V3_CHIP_CHANGER_ROUTE`, as a v3 sent them); a recovery the four lines, the reverse pump
(`_get_reverse_pump_cycle`) and the safe state, then the four lines again. A v4 away from idle parks
first. A v3 primes only as captured: from idle (not from where its prime left the head, which no
capture starts from), whole large drops, along a waste path at Z's flag; else it refuses, nothing
moves. Without a volume (`_get_default_volume`), each takes input slot `chip_number`'s default in
the unit's `inputs` block, for `input_source` and the chip's type; a prime without it the chip's
`default_prime_volume`, a recovery refuses. A liquid class gives each drop's and reverse pump's fill
and empty delays (`LIQUID_CLASS_DELAYS`) and the safe state's hold. Both release what they took: the
whole pressure if they started the pump, else only the chip and vacuum lines, so a pump already
running for the clamp stays on; a failure or cancellation first aborts the sequencer and stops every
motor (M10), and the head stays where it stopped, maybe in the waste (`recover_from_fault` brings it
back); a v4's next pump start queues every valve closed again. Each setup's tare starts the pump's
state over. The chip stays on the head. An operation
leaves the chip line pressurised, as a v4 does: it holds the chip's valves shut. `stop` then vents a
v4's, after the bottle, as the tare does, and warns if a line still reads above `VENT_TOLERANCE`; a
v4 does not, and a session would end with the line at about 12 psi. With a chip left on the head it
is not vented, so the chip's valves stay held shut. `is_primed` is whether the chip on the head was
primed since it was picked up: a prime clears it when it starts and sets it only when it completes;
a dispense clears it once its pressures are set and sets it again when every drop has played; a
recovery and a placement clear it.

Choices made where the captures leave a choice:

- `drop_detection=None` is on only without a volume, with a sensor and a chip type whose
  drop-detection prime is captured; `True` with a volume raises `ValueError`, not dropping it.
- `consecutive_run` counts prime pump cycles in a row that saw a drop, not drops close in time:
  the captured cycles that dropped came about 0.6 s apart.
- The cycle cap is `MaximumAutoPrimeCyclefor*` itself; one less is not captured (open point 56).
- A fixed prime's `verify_sensor` raises after the prime has ended (head out, pressure released),
  so a failed check does not leave the head in the waste.
- The default volume is input slot `chip_number`'s (`inputs`) for `input_source`, else the chip's
  `default_prime_volume`; `input_source` is "tube" unless given, not the slot's own source.
- `DropSensor` has no public `setup`: the driver enables it at setup, as every feature's commands.
- The waste's path is the file `Dispense.config` names, as the vendor reads it (open point 38).
- A v3 places its chip from where its prime left the head, (15, 30) at Z's flag, as a v3 did
  (260528_primeall).

Setup enables a v4's drop sensor after the tare (board 12, command 53), as the captured startup
does; each drop at the waste then turns board 0's input 0 on, then off. Every prime resets the
sensor first. With `drop_detection` (by default when the device has a sensor, no volume is given
and the chip type's drop-detection prime is captured) `prime_chip` plays the chip's prime pump
sequence (`"prime_pump"`, its fill and empty steps at the liquid class's large drop delays) in
place of the drops, one cycle at a time, as captured (260811_startup_dispense_0.5_2.5uL_shutdown):
the next cycle is queued once a dry cycle has played; a cycle that saw a drop adds one to the
sensor's `consecutive_run` and waits `auto_prime_detect_liquid_delay` and
`auto_prime_liquid_counted_delay` first; a dry one ends the run. It stops after `consecutive_drops`
(`AUTO_PRIME_CONSECUTIVE_DROPS`, the install's `AutoPrime.Value`, 5) in a row, and at `max_cycles`
(None `MAXIMUM_AUTO_PRIME_CYCLES`, Dispense.config's `MaximumAutoPrimeCyclefor*`) ends the prime
as usual, then raises `MantisPrimeError`. Only a low volume Hi-Fi chip is primed this way. With
`verify_sensor` a fixed prime on a device with a sensor ends as usual, then raises
`MantisPrimeError` if the sensor saw no drop (`drop_detected`).

`Pump.dispense(resource, volume, offset=None, *, chip=None, ...)` dispenses into a wellplate's
wells, or a list of them, from the chip in slot `chip` (None the chip on the head), as captured on a
v4 and a v3. A chip not on the head, or not primed since it was picked up (`is_primed`), is primed
first through `prime_chip(chip, volume=prime_volume, liquid_class=liquid_class)`, which picks it up.
Then the sequencer is cleared and started and the clamp locked: a motor clamp at its
`default_lock_level` (the vendor's wellplate definitions name it `clamplevel`), a pneumatic clamp's
valve on, which switches the pump on, as a v3's dispense does; then the pump started as for a prime,
with only the lines enabled after a pneumatic clamp, and the liquid class's dispense pressures set
(`chip_pressure`, `vacuum`). The pre-dispense (`PRE_DISPENSE_VOLUMES`, the chips' own) is played at
the waste, large drops first, then the head comes back out to (15, 30) at the safe height, to the
safe height alone, and to (15, 30) again, along the generation's chip changer route. Then onto the
first well from idle (`_move_over_well`), queued at the route profile: the first two lines of
`CHIP_CHANGER_ROUTE`, Z alone down to the well's height at (15, 30), then the arms across with Z
held; the nozzle over the well's centre (`_get_well_arm_frame_location`), whose wellplate sits on a
deck over the plate holder without a lid, at `dispense_height_above_well` (None
`default_dispense_height_above_well`, the unit's `PitchHeight`, settable, at least 0), and well to
well in one item each, each well's small then large drops; a well first takes up to
`minimum_small_diaphragm_pumps` small drops (the wellplate definitions' `minsd`), the rest split as
a prime's (`_get_dispense_pump_cycle`). One rule at half a small drop: a volume or a rest under it
gives no drop, one at it or above rounds up, and a well whose drops miss its volume by half a small
drop or more is warned about; a well without drops is skipped with a warning, and all volumes 0 send
nothing. After the last well the safe state, held for the large drop's fill delay, then the way to
(15, 30) at the safe height twice, as every capture sends it: the arms across at the last well's
height, then Z up. Then the clamp is released, then the pressure as after a prime; a failed or
cancelled unlock still releases the pressure. Every well, volume and the clamp's level is checked
before anything is sent; a chip type is checked once the chip is on the head
(`DISPENSED_CHIP_TYPES`: a v4's Hi-Fi chips, a v3's high volume chip). A dispense starts from idle
or from (15, 30) at the safe height, where a prime leaves the head and the waste's path starts, as
the v3 capture goes from its prime into its dispense; a v4 elsewhere parks first, a v3 refuses.
`wait_for_each_drop` queues each drop in a well once the one before has played: the same frames,
slower.

With `precise=True` (the unit's Precise dispense mode) the dispense takes two rounds, as both
captured precise dispenses: the pre-dispense (`PRECISE_PRE_DISPENSE_VOLUMES`, 1 large and 3 small
drops) and every well's small drops; then to (15, 30) at the safe height, into the waste,
`PRECISE_PRE_DISPENSE_LARGE_DROPS` large drops, out to (15, 30) and to the safe height, onto the
first well again as from idle and every well's large drops. A well without drops of a round is not
visited in it; the safe state follows the last round only. A precise dispense whose wells take no
small or no large drops is refused, as is a `pre_dispense_volume` of 0: no capture shows either.

Each deliberately:

- `place_chip_after`, not `drop_chip_after`: a chip is placed, never dropped, in this
  integration's names.
- The chip is placed after the clamp and the pressure are released, as `Arm.place_chip` on its own
  sends it, and only after a dispense that completed. The captured runs place it inside the
  dispense, after a sequence at idle with the pump running that is not decoded (open point 65).
- A prime runs as `prime_chip` on its own, before the dispense. The captured runs prime inside the
  dispense, without the way out of the waste between (open point 65).
- Every captured dispense keeps the nozzle at the wells' height from the first well to the last, so
  a traverse height (`minimum_traverse_height_start`, `_during`, `_end`, or
  `nozzle_clearance_above_plate` above the wellplate's top between wells) that would add a move is
  refused with `NotImplementedError`, nothing sent; one at or below the wells' heights sends the
  captured frames.
- A nozzle below the wellplate's highest point (`dispense_height_above_well` and `offset.z` below 0
  together) is refused: it would stand in or against the wellplate.
- `minimum_small_diaphragm_pumps` below 0 or not a whole number raises `ValueError`, as every
  other argument does.
- A pneumatic clamp on a v4 is refused: a v4 closes every valve before its first pump start, which
  the clamp's lock would come after; only a v3's is captured.

**M9. Names say what kind of thing they are.** (STAR P10.)

| what it touches | prefix | here |
|---|---|---|
| the device, doing work | `move_` | `arm.move_to_xy_position`, `arm.move_to_z_position` |
| the device, a process left running | `start_`, `stop_` | |
| the device's sensors | `measure_`, `sense_` | `pump.measure_pressure` |
| the device's memory, reading | `request_` | `request_motor_limits`, `request_motor_status` |
| the device's memory, writing | `set_` | |
| the resource model, reading | `get_` | |
| the resource model, writing | `update_` | |

Commands, boards and fields are named for what they do; no vendor class, method or opcode names.

**M10. What is acquired is released on every path.** A feature that turns on or holds anything
(pump, pressure controllers, clamp, a chip) turns it off or releases it in a `finally`, each step in
its own `try`, and the first fault is the one raised. `stop` fails what waits on the link; on a v4
it aborts the sequencer, stops each motor at its default deceleration and, if every motor stopped,
parks an arm brought up: from away from idle first along its zone's route; then Z up on its own,
read back by its encoder (command 84), never the demand position (command 27); then queued, as in
the recorded close, the arms, both, then Z down to `SHUTDOWN_Z` at idle. Then it releases each
built feature, turns the LED bar off and closes the link. A move that fails part way stops the
motors it sent a move and logs where their encoders read. A `lock` that does not report clamping
done releases the clamp before raising, and `stop` releases a clamp that does not read released. A
failed `Arm.initialize` or `recover_from_fault` unpowers the arm motors again, and a failed setup's
`stop` does not park them. Queued moves not reported played abort the sequencer, so nothing more
plays, and log where the motors stopped. Failure behaviour is designed before coverage.

**M11. Firmware is confirmed, never gated.** A version set outside `CONFIRMED_FIRMWARE_VERSIONS`
warns once at setup; nothing refuses. A set goes in once it has been seen on a device.

**M12. Defaults are public `default_*` attributes on the feature.** (STAR P18.) Declared on the
class with a type, in PyLabRobot units, round, slightly below the firmware's own. A caller tunes
one device by assigning on the instance, or every device by assigning on the class; a command
checks the value it takes before anything is sent. `plate_clamp.default_lock_level` is the first.

**M13. Tests assert the wire, against real replies.** (STAR P15.) A test pins the bytes we send. A
reply in a test is one a device sent, held as a named constant in the test, never rebuilt or
invented. The test link answers by board, command and payload and echoes the packet number; only
the framing tests pin whole recorded frames. A reply that changes with what was sent before is a
recorded list the test plays in order. A test exists where behaviour could regress.

**M14. Comments say what this code does and what the device did.** (STAR P17.) No capture names,
serials or dates; a constant is referenced by name, not repeated.

**M15. The simulator answers from the declared configuration; nothing reaches a wire.** (CLARIOstar
simulator.) `MantisSimulationDriver` builds no link and `_send_command` raises. Setup takes the
configuration from the file's `device` block (a field it lacks filled as in M4a), and the reads
answer from it; a board it leaves `None` does not answer, and the device name is not simulated. Each
feature has a simulation subclass that overrides its `_unchecked_fw_*` calls and reads with state
above the wire: `MantisSimulationPlateClamp` reads 0 until a command sets clamping done or
unclamping done; `MantisSimulationRfid` reads every slot empty; `MantisSimulationPump` starts off,
reads every line at 0 with the recorded calibration, a line enabled as settled at once, and follows
clamp commands for its air-pump state; `MantisSimulationPlateClamp` also holds a valve's state;
`MantisSimulationLedBar` takes every command and waits no hold; `MantisSimulationDropSensor` sends
nothing and finds one drop more at each read, so a simulated drop-detection prime sees a drop every
cycle. `MantisSimulationArm` stands at idle with its absolute encoders reading there, so it needs no
encoder correction; its offsets are the declared ones, else 0, and its zones, approach paths and
stage the declared ones, else none. On a v3 it runs the bring-up below the `_unchecked_fw_*` calls:
a retract seats an arm against its stop (status 0x100, 0x104 once homed), the unit's Z values reach
the home command, and every awaited event comes at once. Each command moves it at once, and the
motor reads answer from it; without it the motors read idle at 0, as after power-on. A motor read
the configuration does not hold is not simulated. The sequencer, on the driver, holds
`SEQUENCER_QUEUE_SIZE` items, stopped and empty after setup, and once started plays each item at
once, a queued move moving the simulated arm; stop and abort keep what is queued. An LC3 is not
simulated: a declared carousel block is logged and the carousel left out.

**M16. Locking is by subsystem.** (STAR P11.) One lock serializes the link today. When features
add commands that the device runs together, each subsystem gets its own lock, taken in declaration
order.

**M17. The master holds every link to the device.** (STAR P21.) The FTDI has two interfaces; the
master opens both in `setup` and closes them in `stop`, and a feature sends only through the
master's links. Both links select USB product `Mantis`: the separate `LC3` carousel shares the
VID/PID and motion protocol but does not control the arm; the master builds each LC3's two links
(`_build_carousel_io`, `_build_carousel_rfid_io`), its carousel opens them at discovery, and the
master's `stop` closes them. Interface B carries the command frames;
interface A, the RFID reader's commands.

**M18. The resource model mirrors the device; it never decides for it.** (STAR P12.) `MantisDevice`
builds the parts and holds the driver; a feature reaches the parts through the device, and moves
keep them in step. A driver with no resource tree still drives. The Z column carries the arm's
four links (`LinkBody`). The arm holds no resource: setup registers the device's
`_update_arm_model` as the arm's `_pose_observer`, and after each move, park, approach path, recovery
and the stop's park the arm reads its three encoders (command 84) and passes the links' angles and
Z's height to it; the column rises and falls with Z. A failed move passes where it stopped from the
reads it logs. With no observer nothing more is read; a failed update only warns (STAR P8).
Setup also registers `_update_chip_model` as the arm's `_chip_observer`: once a chip counts as on
the head (the attach line, above), its chip resource moves from its chip spot onto the right long
link, keeping the pose relative to the link it had in the spot with the head at the attach line, so
the Visualizer shows it on the head; once placed, back into its spot. A slot without a chip
resource changes nothing.

**M19. The LED bar shows what the device does, never at the cost of it.** An action runs inside
`_show_action`: the bar shows its colour, the enclosing action's when it ends, the idle animation
when none is left, and `error_color` after one that failed. Each colour is an attribute of the bar
(`setup_color`, ...), checked when it is set and read when it is shown; each bar has its own.
`show_progress` lights a share of the LEDs from the left in `dispense_progress_color` and sends
nothing when that many are already lit: each frame holds the link about 62 ms on a v4, so an action
shows at most `number_of_leds` frames. Setup shows blue, the arm's bring-up with it, then green for
`SETUP_DONE_HOLD`, then idle; `stop` turns the bar off and shows no colour first: one sent there was
replaced within milliseconds, too briefly to see. The arm's moves show no colour of their own. An
LED bar fault only warns: it never fails or masks the action. `show_actions=False` shows no action,
only the idle animation from setup on. A colour change costs about 0.1 s of link time (two
commands), so an action that is quick on its own shows none: the plate clamp's lock and unlock,
where a colour took a release from 0.21 s to 0.34 s on the recorded v4.

## Open, and where this is not consistent yet

1. **`CommandRefusedError` is untested.** No reply seen has a non-zero status.
2. **One v3 board set has been verified:** boards 0 and 10 answer; boards 11 and 12 do not.
   Other v3 installations may have different accessories.
3. **Three link values are ours, not the vendor's.** The latency timer (2 ms), the read poll
   (10 ms) and the reply timeout (5 s). A frame whose reserved word is not zero is logged, not
   refused.
4. **The arm model is partial.** The Z column is drawn where it stands with Z at 0 and moved by
   Z's height; that the drawn pose is Z at 0 is not measured. Which side of the device motor 0's links sit on is taken from the name
   of a link length in the unit's files, not seen on a device. The motor reads stay on the driver
   in the device's units; the arm converts them.
5. **Whether motor limits differ between devices of one generation** is unknown; one unit of each
   generation has been read.
6. **The motor plate clamp and the RFID reader have run on one v4 only,** on macOS and on Windows.
   The v3 arm has initialized and stopped on Linux;
   its RFID reader has answered its ping, but tag scans remain unverified.
7. **The release payload is fixed, not declared.** Every release sends (0.75, 0, 5000); how it
   relates to `Device.config`'s `PlateClampUnclampPWM` (1000) is not known.
8. **A lock that times out releases (command 31).** Command 32 may stop a lock instead, but no
   capture has a command 32 frame, so the release, seen on the wire, is kept.
9. **`MantisDevice` writes its base file's `mesh` itself** rather than through
   `resource_model._mesh`, which is private to that package.
10. **A clamp failure state (4, 7 or 8) raises at once, untested.** No device has shown one, so
    no test plays one.
11. **The pneumatic clamp has no plate-contact feedback.** Its pressure-board auxiliary output
    reports the commanded valve state only. Output 2 is the supported clamp mapping; the unit's
    configuration must explicitly select it. It has no PWM lock levels.
12. **Capturing both interfaces at once is unproven.** They share one serial number, and a PLR
    capture tells links apart by it.
13. **The antenna switch's address on a v3 is unknown.** The PPI write at 120 is seen only on our
    v4; board 0's PPI also drives the valves. A v3 capture of an RFID scan settles it before a v3
    reads.
14. **The RFID multiplexer delay is taken as ms.** Every unit seen holds 0, so the unit of
    `RfidMultiplexerDelay` is unconfirmed.
15. **The liquid classes' units are unconfirmed.** The delays may be ms or the valve sequence's time
    steps, the pressures psi and the vacuum inHg; the dispensing PR settles them.
16. **Some motor read fields are named by their order only.** The three currents, and the
    configuration's flag and three values, have no meaning confirmed on the wire; the
    position read returns its first field, the demand position, and drops the five after it.
17. **Each arm motor's first absolute encoder read after connecting is not valid,** on both
    motors of the v4. It is read again, up to `ABSOLUTE_ENCODER_READS` (5, ours); the recorded v4
    startup reads it twice. Why it is not valid is not known.
18. **The vacuum sensor's offset reads about -38.8,** against about -13.6 on the bottle and chip
    sensors. Nothing uses the calibration yet. The target pressure read (command 10) is left out:
    no reply to it has been recorded.
19. **V3 pressure control is unproven.** Setup has read calibration from a v3 pressure board;
    it reads it from any board 10 that answers its version; one that does not answer that read
    leaves it empty, with a warning.
20. **The LED bar has run on one v4 only.** The `fatal_error` and `unconnected` animations have
    never been sent to a device, nor yellow shown; only writes of all 20 LEDs are recorded, so
    `set_color` takes one colour per LED, no fewer.
21. **The LED bar's replies are not checked.** A colour write and an animation start answer 1
    when taken; a colour write while an animation plays answers 0 and is not shown, as in the
    recorded v4, so every colour write stops the animation first.
22. **The dispense progress has no caller yet.** `_show_fill` (`show_progress`), `_follow_fill` and
    `_show_dispense_done` wait for the dispense; `_follow_fill` reads `_sequence_progress`, which
    the sequencer sets.
23. **A clear's words 8 and 9 are not explained.** A clear answered 8 once, right after Z homed,
    and 9 has been seen; 2 and 0 mean running and idle. The word is returned, not checked.
24. **`InvalidQueueItemError` is untested.** No queue reply seen has a non-zero error word.
25. **A motor error is not kept for a later wait.** One that comes after an item is queued but
    before `_wait_for_queue_item` begins leaves that wait to time out; the sequencer stops, so the
    item is never reported played.
26. **A sequence-stopped event's second word is not confirmed.** It read 0 after a stop that let
    the queue play out and 2 after an abort that left two items queued, as if it counts them.
27. **The v4 arm's bring-up and stop have not run through this driver.** Their commands and order
    match the recorded v4 startup and close; a device run settles the rest. Before it parks, stop
    waits for the motors to stop, refuses on a fault and reads where the head is from the absolute
    encoders; no fault is cleared, so whether a stopped motor plays a queued move is not seen. Z
    rises on its own before the arms move, unlike the recorded close's one queue; it must read
    within `Z_TRAVERSE_TOLERANCE` (0.1 mm) of its flag by its encoder, twice the largest gap read
    between Z's encoder and its demand position. Z's encoder has been read at rest only, never right
    after a move.
28. **Without the unit's zones, the arm is moved to idle only from near idle.** Setup, `park`,
    `recover_from_fault` and stop then move to idle only with the head within `FRONT_ZONE_X_RANGE`
    (the Front zone's x bounds), along the Front zone's routes, the same on every unit seen;
    elsewhere they refuse. With the zones, the head's zone names its routes.
29. **The absolute encoder's wrap is not observed.** A motor's position is taken one span lower
    above 100 (motor 0) or 120 (motor 1) device units; no reading near a wrap has been seen. Of the
    forward kinematics' two solutions the head's is the one left of the line between the elbows:
    the recorded recoveries from four start poses each followed the zone it gives, and from one
    (a left zone) the solution of greater y would have chosen a right zone. No recovery from a
    back zone, where the two differ most, has been recorded.
30. **A slip before Z homes refuses.** If an arm reads a following error just before Z homes,
    setup raises instead of homing; no recording shows what should follow.
31. **Unpowering the arm (command 19, open loop) is unrecorded.** A failed bring-up sends it; its
    reply has not been seen.
32. **The encoder correction files, the sequences and the input slots' files are found two levels
    above `oem_config_directory`, the plate holder's origin one level above.** That argument still
    names `Data/Device/Configs`; they sit in `Data/System` and `Data/Device/Adapters`.
33. **Zones that share an edge are tried in `ZONES` order.** A head on an edge goes to the first
    zone listed that holds it, in the order the unit lists its zones; the tie-break is not
    known.
34. **None of the moves, routes or approach paths has run through this driver.** Their wire form matches
    recorded exchanges: a recovery's routes as command 22 per motor, the waste's path as queued
    moves line for line, each matched against a recording; a `park` from any zone also uses
    command 22, as the recovery does, since no park at a pause or a stop has been recorded.
35. **`park` rises to the traverse height first, and an approach path is entered from idle, or
    from the line it shares with the path the head is on.** Neither is recorded as a rule: the
    recorded routes move X and Y at the height the head is at, and the recorded approach paths
    start with the arms' move to the ready position. Both are this driver's guards, as STAR's park
    lifts before it travels.
36. **Z's speed and acceleration ranges are those of the recorded moves, not the device's.** The
    jog's 1 to 20 mm/s at 500 mm/s² and the routes' 55 mm/s at 200 mm/s² were accepted; the
    firmware refuses a speed or acceleration it will not take in the move's reply (5 or 6). Queued
    moves have been recorded at 55 mm/s and 200 mm/s² only.
37. **`recover_from_fault` stops each motor at the route acceleration.** In a recorded recovery
    each was stopped at the acceleration of its last move, the route's there; the order of
    stops, clears and declarations is the recorded one.
38. **The waste's approach path is the file `Dispense.config` names, else the generation's own.**
    Every unit seen has both `MoveToWasteStation` and `MoveToWasteStation_Adapter`, two different
    routes. The v4 install names the first, which a v4 played on the wire; the v3 install we hold
    names the second, which no capture shows played, while the captured v3 played the first in its
    prime. Without `Dispense.config` a unit with zones (a v4) reads the first, one without them the
    second. The wash paths are `MoveToWashStation1` and `2`; their `Lc3` variants are not read.
39. **The resource model draws the arm where the manufacturer's model places it,** not where the
    fit puts it: on the unit the fit was checked on, about 2 mm off.
40. **`request_is_parked`'s tolerance, 0.5 degrees and 0.5 mm, is ours.** In the recordings the
    declared arms read up to about 0.1 degrees from their idle target after a move there.
41. **A command 22 answering a motor error code is untested.** Every reply seen is 0; no test
    plays another. The check reads the code only; commands 19, 21 and 24 answer one too, unchecked.
42. **The read-back after a rise is Z's encoder (command 84), not the demand position.** It
    catches a rise the device refused, dropped or stalled, within `Z_TRAVERSE_TOLERANCE`; Z's
    encoder has been read at rest only, never right after a move.
43. **The stage transform has not commanded a move through this driver on a device.** With a
    v4's and a v3's stage block and wellplate, the tests send their captured entries onto a
    wellplate and moves between wells, to 9 decimals; the v3's wellplate, derived from its
    captured moves, is its unit's PT3-96-Assay definition. Whether the nozzle stands over each
    well is for a device run to show.
44. **The holder's back-left corner is the wellplate frame's origin,** as the clamp pushes a
    wellplate there, with A1 at the back left: y runs from the holder's back edge.
45. **The stage maps the nozzle of a fitted chip.** It is the unit's calibration, made with a chip;
    whether every chip's nozzle stands alike, and where the head stands without one, is not
    measured. A height starts the unit's `ReferenceHeight` above the plate holder, at the stage
    origin's z; the gap it gives has not been gauged with a chip seated, so absolute heights are
    unverified. The tilt is validated over the holder only.
46. **Off the plate holder, x and y are the fit's.** On the unit it was checked on, the fit leaves
    under 0.2 mm over the holder and predicts its chip pick-ups to about 0.3 mm; another unit's
    stage left 0.5 mm. At the holder's edge the two can differ by that much.
47. **The stage's x and y offsets keep their x and y, unused.** Only their z tilts the stage;
    the recorded x and y were reproduced without them.
48. **The deck-frame moves are joint moves:** nothing models the chip racks, so they run only
    with the path clear. With an xy speed the nozzle's path bows away from the straight line, by
    tens of mm on long moves near the edge of reach.
49. **No arm speed or acceleration limit is known.** The firmware refuses an illegal one in the
    move's reply; it took a far faster arm command than the route profile's, which then failed on
    its following error. Speeds in mm/s are scaled from the route profile only when given, untested
    on a device.
50. **The way out along an approach path is the path backwards, line for line,** as captured
    leaving the waste and a wash: the line the head stands at first, then every line, a line that
    moves the arms and raises Z in one item as written. The move between the washes goes safe Z
    to safe Z, as captured. A head stopped between two lines of a path is not placed on it: it is
    in the open, and rises straight up.
51. **A prime or a recovery with the pump already running** (for a pneumatic clamp) neither
    closes the valves nor enables the lines with their targets first, and at its end lets off only
    the chip and vacuum lines. No capture shows this case; a device run must, before it is relied on.
52. **The vacuum line is not vented at stop:** after a prime or a recovery it stays near -12 inHg,
    as a v4 leaves it. Whether a v4 ever vents it is not captured, nor what venting the chip line
    does with a chip on the head, so stop then leaves the chip line pressurised.
53. **A chip on the head is drawn about 6.4 mm below the right long link.** It keeps the pose it
    had in its spot relative to the link; with the head at slot 1's attach line the 3D model leaves
    6.4 mm between the chip's top and the link's underside, where by eye on a device there is none.
    No correction is applied until a caliper measures the link's height over a seated chip.
54. **A placement that recovers the chip's liquid is not captured,** so `recover_liquid=True` is
    refused. The unit's chips ship a detach-recovery sequence, but no capture shows it played.
55. **The drop-detection prime's waits are read from one capture** (260811). After a cycle that
    dropped the next was queued 0.41 to 0.42 s after it played, after a dry one at most 0.13 s
    (no wait, the link's time); the 1 cP low volume Hi-Fi class's 100 and 300
    (LiquidDropDetectionConfig.xml) are taken as ms.
56. **Whether the cycle cap is `MaximumAutoPrimeCyclefor*` or one less** is not captured: no
    capture reaches it. The high volume cap (100) is not used: no high volume Hi-Fi chip's
    drop-detection prime is captured.
57. **A drop-detection prime's end is the fixed prime's.** The one captured went on into a
    dispense; the safe state and the way out after it are not captured on their own.
58. **The drop sensor is built wherever a v4's board 12 answers;** whether a v4 without the
    sensor answers command 53 the same is not known. Nothing disables it at stop: no capture
    shows it disabled. One capture plays the large drop with a wait after every cycle and ends
    with an abort after more than a hundred drops; what it is is not known.
59. **A fixed prime that saw no drop raises (`verify_sensor`), the device does not.** Every
    captured fixed prime's sensor saw drops; none shows the device checking.
60. **A v3 recovery is not captured,** so it is refused and nothing is sent. A v3 prime is
    captured for a high volume chip only, two large drops each (10 uL; the volume asked is not in
    the capture), the chip's type read from its drops' states and delays. No v3 prime plays small
    drops, so a volume that needs them is refused; nor a waste path off Z's flag (`_Adapter`).
61. **`input_source` is "tube" unless given;** the slot's own `InputSourceType`, which the vendor
    uses, is not read.
62. **A v3's chip pick-up and placement have run on a device along `CHIP_CHANGER_ROUTE`,** at
    -1.57 mm (two v3 units); they now follow `V3_CHIP_CHANGER_ROUTE`, at Z's flag, as the v3
    captures queue them, not yet run through this driver.
63. **A dispense moves the arms below the safe height, unguarded,** as captured:
    down at (15, 30), behind the wellplate's back edge, then across at the wells' height. Between
    wells only steps of one well were captured on a v4, and diagonal steps on a v3; a longer jump is
    sent as one joint move, untested.
64. **`Pump.dispense` has not run through this driver.** Its frames match a v4's 1 uL dispense into
    one well command for command, a 96-well gradient from its entry onto the wellplate to its way
    out, a 48-well precise dispense, and a v3's six-well dispense; a well's drops match every
    captured dispense. The precise and the v3 captures primed the chip inside the dispense, so
    their way into the waste, which belongs to that prime, is placed before the pre-dispense in the
    tests (open point 65).
65. **The captured runs prime and place the chip inside the dispense.** They queue every valve
    closed for 100 ms, pick the chip up, prime it in the waste and go straight on to the dispense
    pressures and the pre-dispense (a v3 after the safe state for 700 ms); after the wells and the
    two ways to (15, 30) they play an undecoded sequence at idle with the pump running, then place
    the chip, then release the clamp. Here the prime and the placement are `prime_chip` and
    `Arm.place_chip`, each as captured on its own.
66. **A v3 writes the used chip back to its tag after a dispense,** over the RFID link, as
    captured; nothing here writes a tag. Only the frames to boards 0 and 10 are matched.
67. **A precise dispense is captured from a low volume Hi-Fi chip only,** on a v4; any other chip
    type is refused. No capture shows a precise dispense whose wells take no small or no large
    drops: a round without drops is left out, untested.
68. **The LC3's RFID read has run on one LC3, not captured here.** Its reader is set up and read
    as the Mantis's, the tests' replies the Mantis reader's captured ones; no turn to a reader
    angle is captured, so no test sends one.
69. **Idle is taken as clear of every carousel slot.** A carousel turns only with the head read at
    idle (0.5 degrees and 0.5 mm, `request_is_parked`); where the head first enters a slot's reach
    is not measured.
70. **A carousel block comes from the declared file only, not the unit's folder.** The vendor's
    `data.db` lists each LC3 and its location; `CarouselConfiguration.from_oem_database` reads
    one for the declared file, but setup does not read `data.db` itself.
71. **A Mantis input slot's tag not read whole counts as empty.** `Rfid.request_tag` returns None
    for it, so a chip slot placement can go ahead on an incomplete read; an LC3's read refuses it.
72. **The carousel pick-up and placement have run on one v3 and its LC3, not captured here.** The
    path in the tests is the one measured on that unit; the LC3's turns the tests pin are captured
    moves, the arm's queued moves are those a chip slot's path queues, around it `CHIP_CHANGER_ROUTE`
    at -1.57 mm, where that v3 ran it. The move to idle from (15, 30) before the carousel turns has
    not run there. A v4 refuses them.
73. **The chip numbers of carousel slots are ours.** Every install's `ChipChanger.config` numbers
    the six chip slots 1 to 6 (`Type` 0) and then one position per LC3 location, 7 to 10
    (`LC3_LB`, `LC3_LF`, `LC3_RB`, `LC3_RF`, `Type` 1), not per carousel slot; the vendor's
    software names a carousel slot `L1` to `L24` or `R1` to `R24`. Counting the slots from 7, left
    carousel first, is this driver's.
74. **The carousel and the arm are taken to be driven from one task.** A turn checks the head at
    idle, then turns; another task moving the arm in between is not locked out.
