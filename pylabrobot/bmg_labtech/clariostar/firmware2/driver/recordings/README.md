# Recordings

What a real CLARIOstar on firmware 2.x reported about itself, kept as data.

A recording is written by the driver, not by hand:

```python
reader = CLARIOstarPlusFirmware2()
await reader.setup()
reader.driver.save_configuration(compute_recording_name(reader.driver.configuration))
```

and read back through `declared_configuration_json`, the one way a configuration is read from a
file. A **simulated** reader takes its configuration and its firmware limits from it. A
**physical** reader is cross-checked against it at setup, on `FITTED_FIELDS`: setup refuses if the
two disagree on what is fitted. Firmware is not compared, so a recording taken off one reader still
describes another of the same build.

| file | reader |
|---|---|
| `clariostar_plus_2_11_temperature_controller.json` | CLARIOstar Plus (serial number 430-4000 and up), firmware 2.11. Written by the driver from the replies of the tested reader (`../test_data/reader_firmware_2_11.json`); the default for a simulated `CLARIOstarPlusFirmware2` (`RECORDING_CLARIOSTAR_PLUS_2_11`). |

## What is in one

- `device`: the configuration, from the INIT reply (the fitted hardware) and the EEPROM's low
  part (the measurement modes, the bottom optic, the fixed filters named in Voyager).
- `firmware_limits`: the limits the firmware reports (temperature range, shaking speeds and times,
  flashes, gain, plate size).

## What is not in one

- **The serial number.** Every file holds `"0000-000000"`.
- **The raw modules.** They hold the serial numbers of the reader's boards.
- **State.** Where the drawer is, temperatures, anything that changes during a run.

## Naming

`compute_recording_name` builds the name from fields read off the reader, in this order:

`clariostar_plus_<firmware>[_temperature_controller][_pumps_N][_stacker][_atmospheric_control][_stirrer].json`

A part is left out when the reader has none of it. Detectors, the monochromator and the
measurement modes are not in the name; readers that differ only there share a name and are told
apart by the file's contents.
