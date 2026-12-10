# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

### Added

- Tecan EVO: LiHa operations planned as EVOware plans them (`liha.py`): `pick_up_tips`, `drop_tips` (DiTi waste chute, or set back into a DiTi rack), `aspirate` with liquid level detection, `dispense` (free or wet contact), `liha_mix`, `liha_detect_liquid` and `liha_wash`, using EVOware liquid classes (Tecan's defaults built in as Python data; add others with `EVOBackend.liquid_classes.add`) and positions computed from the PLR deck; no EVOware file is read. The LiHa machine values are backend arguments (`liha_dilutor_volume`, `liha_tip_offset`, `liha_diluter_steps`, `liha_wash_max_speed`); the wash station waste and the DiTi chute are found on the deck. The planners are replayed command by command against complete EVOware runs. Every plan is checked by the LiHa firmware layer before its first command; every LiHa X move clears the path of the other arms first. Detecting steps are refused with non-conductive DiTis (`Tip.is_conductive` False). An instrument's calibration of specific labware is given as `EVOBackend(labware_corrections=...)`, by resource name or model, per arm. Also `Washstation_2Grid_DiTi_Waste` and `DiTi_Waste_3_Trough_Wash`.
- Tecan: 38 tip racks regenerated from the factory Carrier.cfg (well positions, footprint depth, heights, travel height), checked against it by a test.
- Tecan EVO: `tools/make_resources/tc/generate_labware.py` turns the labware of an EVOware Carrier.cfg into PLR `TecanPlate`, `TecanTipRack` and `TecanTrash` factories whose deck geometry gives back the Carrier.cfg records, e.g. for an instrument's own adjusted labware. Records it cannot convert are listed with the reason.
- Tecan EVO: X collision avoidance for the arms on the shared X rail (`EVOBackend.x_coordinator()`). Before a move in X it reads every arm's X and Z, pushes blocking arms aside by the smallest amount that keeps the measured separations, raises arms to travel height first, waits for arrival and checks that no other arm moved; on any surprise it latches a fault and stops. MCA96 moves go through it. The default layout (`x_layout`) was measured on one EVO 200 with LiHa, MCA96 and RoMa, limited to the installed arms.
- Tecan EVO: MCA96 (96-channel head) support in `EVOBackend`: `pick_up_tips96`, `drop_tips96` (into a tip rack), `aspirate96`, `dispense96`, `mix96`, `mca_empty_tips` and `mca_move_to`, using EVOware liquid classes (Tecan's defaults built in as Python data; add others with `EVOBackend.liquid_classes.add`) and MCA positions computed from the PLR deck (arm offsets `mca_offsets`); no EVOware file is read. An instrument's calibration of specific labware is given as `EVOBackend(labware_corrections=...)`, by resource name or model. The command sequences reproduce EVOware's USB captures. Setup initializes the MCA plunger (PID), which PIA does not. Also MCA labware `Trough_300ml_MCA96` and `MCA96_Carrier_4_pos`.
- Tecan EVO: LiHa firmware layer (`liha_firmware.LihaFirmware`): one method per command of the LiHa firmware command set (Tecan 392736 V1.80), each checked before sending for availability, hardware options, parameter types and the bounds of the specification. Flash-write, calibration, machine-configuration and service commands are left out. On a LiHa error the instrument's read-only reports are attached to the raised error: REE (axis and per-tip codes), RTS (mounted tips) or RDS (dilutors). The command table is generated from the specification by `tools/tecan_evo/gen_liha_firmware.py`.
- Tecan EVO: LiHa errors are typed (`TecanLihaError` and subclasses, e.g. `TecanLihaNoLiquidError`, `TecanLihaTipNotFetchedError` as a `NoTipError`).
- Tecan EVO: `EVOBackend.door_lock()` and `door_unlock()` engage and release both door locks (O1 `ALO`). A lock refused because the door is open (O1 error 18) logs a warning and raises; neither retries.
- BMG Labtech VANTAstar plate reader (`pylabrobot.bmg_labtech.vantastar`): USB driver for absorbance (endpoint, spectra), top fluorescence intensity (endpoint, excitation and emission spectra) with automatic gain and focus and z-profiles, orbital and spiral well scanning, shaking and the incubator, and the reader's estimate of a read's run time, tested on one reader (firmware 1.12), and a luminescence read not tested on a reader with luminescence.
- VANTAstar: simulation, `VANTAstar(simulation=True)`: nothing reaches a wire; the configuration comes from a declared configuration (by default the tested reader's recording), the drawer, shaker and temperature controller act at once, and absorbance (endpoint, spectra), fluorescence (endpoint) and luminescence reads return random values, or the values of an earlier result given as `simulated_data`, which a reader's reads take and ignore.
- VANTAstar: `declared_configuration_json`: `setup` refuses a reader that disagrees with a configuration saved by `save_configuration` on what is fitted; the configuration decodes the fitted hardware (photomultipliers, temperature controller, pumps, spectrometer, monochromator, atmospheric control unit, stirrer, stacker, barcode readers), and the tested reader's is kept as a recording.
- LI-COR Odyssey Classic (model 9120) infrared imaging system at `pylabrobot.li_cor.odyssey`
- `StackerRetrieval` capability (`pylabrobot.capabilities.automated_retrieval.StackerRetrieval`) for sequential ("stacking access") plate storage: one or more single-ended LIFO `ResourceStack` stacks plus a loading tray, with `downstack`/`upstack` operations and a `StackerBackend` interface (plus `StackerChatterboxBackend`). Intended for devices like the Agilent BenchCel and HighRes MicroServe (#1113).
- `AutomatedRetrieval` base capability (`pylabrobot.capabilities.automated_retrieval.AutomatedRetrieval`) that owns the loading tray and the plate-movement plumbing shared by the random-access `RandomAccessRetrieval` and the sequential `StackerRetrieval`. The former random-access `AutomatedRetrieval` is now `RandomAccessRetrieval` and extends this base.
- HighRes Biosolutions MicroSpin centrifuge backend (`pylabrobot.centrifuge.highres.MicroSpinBackend`) speaking the device's ASCII command/response protocol over TCP/1000, plus a `MicroSpin(...)` factory.
- In-process `MicroSpinMockServer` (`pylabrobot.centrifuge.highres.mock_server`) that faithfully emulates the MicroSpin's wire protocol -- including the firmware's "`status` blocks until the spindle has stopped" semantics and the low-G spin-down-detection hang -- usable as a Python async context manager or runnable as a script (`python -m pylabrobot.centrifuge.highres.mock_server`) for `nc`/`telnet` debugging.
- `MicroSpinBackend.reset()` recovery helper that issues `abort` -> `clearbuttonabort` -> `status`, using the last as the gate that genuinely confirms the rotor has stopped.
- User guide notebook for the MicroSpin (`docs/user_guide/01_material-handling/centrifuge/highres_microspin.ipynb`).
- `Plate`: optional `stacking_z_height` parameter -- the per-plate vertical pitch when plates are stacked directly on top of each other (`size_z` minus the nesting overlap), mirroring `NestedTipRack.stacking_z_height`. Because it is a physical dimension, plates that differ in it no longer compare equal; `Plate` also now serializes `stacking_z_height` and the pre-existing `plate_type` so both round-trip through `deserialize`/`copy`. (#1110)
- `ResourceStack`: bare plates stacked in the z direction now nest into one another by their `stacking_z_height` (a stack of `N` identical plates is `size_z + (N - 1) * stacking_z_height` tall, for both `get_size_z()` and child placement). Plates without a `stacking_z_height`, and plates wearing a lid, do not nest, so existing behaviour is unchanged. (#1112)
- `Resource.rotate_to(x=, y=, z=)`: set the rotation about each axis, where `rotate` turns by an amount. Axes left as `None` keep the angle they had, and each is normalised to `[0, 360)`. (#1249)
- `Resource.rotate`, `rotate_to` and `rotated` take an optional `pivot_coordinate`: a point in the resource's own frame that stays where it is, so a resource can turn about its centre, an edge, or any other point rather than only about its origin. `location` carries by however far the turn moved that point. Raises `NoLocationError` when the resource has no location, since there is nothing to carry. (#1249)
- `LinkBody` (`pylabrobot.resources.LinkBody`): one rigid member of a manipulator, an ordinary resource whose origin is a corner and which carries its `proximal_joint` and `distal_joint` as coordinates within it. The link is the line between the two joints and `length` is the distance, `None` on a member that ends the chain. A member turns about its proximal joint rather than its origin. (#1249)
- `MechanicalGripper` (`pylabrobot.resources.MechanicalGripper`): a `LinkBody` that ends the chain, holding what it takes between two fingers. Its far end is a `tool_center_point` rather than a joint, it is sized to its body because `jaw_width` moves the fingers, and the jaws straddle the grip centre. (#1249)
- `pylabrobot.io.USB(zero_length_packets=False)` sends a write whose length is a multiple of the endpoint's packet size without the zero-length packet after it, for devices that do not take one, such as BMG Labtech's VANTAstar. The default is unchanged.

### Changed

- Python 3.10 is the minimum supported version; Python 3.9 is no longer supported.
- `HamiltonDeck` and `HamiltonSTARDeck`: `num_tracks` replaces `num_rails` and `track=` replaces `rails=`; the old names are deprecated but keep working, as do decks saved with `num_rails`. A STAR deck counts two fewer tracks than it counted rails (STARlet 30, STAR 54) at the same positions, so a count passed positionally to `HamiltonSTARDeck` is now read as tracks.

- Background reader task on `pylabrobot.hamilton.transport.tcp.HamiltonTCPClient` that owns the socket for the session, so `on_event` subscribers receive events between commands and a response arriving with no command waiting is dropped and logged instead of being handed to the next command (#1195).
- Command serialization on `HamiltonTCPClient`: one command is in flight at a time. The lock spans write through terminal response and is released before the response is decoded, because error enrichment sends further commands through the same path (#1195).
- `ObjectRegistry.clear()` (`pylabrobot.hamilton.transport.tcp.introspection`), used to drop path and address mappings that are scoped to a single connected session (#1195).

- Background reader task on `pylabrobot.hamilton.transport.tcp.HamiltonTCPClient` that owns the socket for the session, so `on_event` subscribers receive events between commands and a response arriving with no command waiting is dropped and logged instead of being handed to the next command (#1195).
- Command serialization on `HamiltonTCPClient`: one command is in flight at a time. The lock spans write through terminal response and is released before the response is decoded, because error enrichment sends further commands through the same path (#1195).
- `ObjectRegistry.clear()` (`pylabrobot.hamilton.transport.tcp.introspection`), used to drop path and address mappings that are scoped to a single connected session (#1195).

### Fixed

- Tecan EVO: MCA (W1) error codes are reported with their message instead of "Unknown error code", and error 250, the door interlock refusing a move while the door locks are open, is reported for the LiHa, RoMa and MCA.
- `pylabrobot.io.USB.ctrl_transfer` writes data in host-to-device control transfers (`data_or_wLength` takes the bytes); recording such a transfer raised `TypeError: 'int' object is not iterable`.
- Azenta XPeel (`pylabrobot.azenta.XPeel` and the legacy `XPeelBackend`): `request_status()` / `get_status()` read the three error codes from a ready line that carries its error description (`*ready:00,00,00 [No error]`), and `peel()` sends `adhere_time` as the peeler's code 1-4 (`*xpeel:41` for 2.5 s), which it accepts.
- Imported `unittest.mock` in `pylabrobot/centrifuge/centrifuge_tests.py` (pre-existing bug that prevented the test class from running).
- `HamiltonTCPClient` no longer retransmits a command after a failed read. A read timeout on a slow motion command previously re-sent it, which could execute the motion twice (#1195).
- `HamiltonTCPClient.setup()` now resets all per-session state (client id, sequence numbers, instrument addresses, object registry) rather than carrying it into the new session, and refuses to run on an already-connected client instead of leaking the socket (#1195).
- `HamiltonTCPClient` no longer recurses without bound when a device fails the introspection queries that error enrichment itself issues. Enrichment is now non-re-entrant and falls back to the static HC_RESULT tables, so a degraded instrument yields a terse error instead of a `RecursionError` (#1195).
- `HamiltonTCPClient` no longer fails every command after the device sends a HARP control frame. MLPrep firmware sends one (options, no HOI body) shortly after registration; it was parsed as a command response and killed the reader. Frames with no routable message are skipped, as are unparsable frames, which is safe because frames are length-prefixed and consumed whole (#1195).
- `PlateAdapter.compute_plate_location` reads the grid from the plate's wells alone, so a plate carrying a lid can be assigned or moved onto a plate adapter instead of raising `ValueError: well spacing has to be uniform`.
- `pylabrobot.resources.utils.query` searches below a resource that does not match the query, so `query(deck, Plate)` finds a plate on a carrier and `query(deck, Well)` finds its wells instead of returning an empty list.

### Changed

- `HamiltonTCPClient` no longer reconnects automatically; `auto_reconnect` and `max_reconnect_attempts` are gone from its constructor. Recovery is `await client.stop()` followed by `await client.setup()`, matching every other transport in the library. `is_connected` remains for callers implementing their own policy (#1195).
- `TCPCommand` declares `Response` and `uses_physical_channels` as class attributes instead of the transport inferring them by attribute probing. Commands with per-channel firmware errors must set `uses_physical_channels = True` to raise `ChannelizedError` (#1195).

## 0.2.1

### Added

- Tecan Infinite 200 PRO plate reader backend (Infinite M Plex) (#797)
- Tecan Spark plate reader backend (#798)
- `height_volume_data` attribute on `Container` with piecewise-linear interpolation (#938)
- `eppendorf_96_wellplate_500ul_Vb` (#945)
- `thermo_TS_nalgene_1_troughplate_300mL_Fb` (#939)

### Fixed

- Visualizer: PlateAdapter with hole grid and magnetic rack styling (#946)
- Single persistent reader thread in Hamilton backend (#952)

### Changed

- Updated Corning 3603 with empirical cLLD `height_volume_data` (#948)
- Optional deps are now truly optional (#941)
- Unpinned dependency versions (#942)
- Renamed Hamilton trough 60mL/200mL to correct SI casing (#947)
- ARP fallback and streaming for SiLA discovery (#940)

### Removed

- GUI leftovers
