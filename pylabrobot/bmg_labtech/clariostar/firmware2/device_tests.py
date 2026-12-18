"""Tests for the CLARIOstar firmware 2.x device: setup, the plate holder following the drawer,
stopping with a plate left in, and the estimate of a read's run time; and the devices on the
driver's fake USB link the feature tests use."""

import unittest
from typing import List, Optional
from unittest import mock

from pylabrobot.bmg_labtech.clariostar.device import LOCATION_IN, LOCATION_OUT
from pylabrobot.bmg_labtech.clariostar.firmware2.device import (
  RECORDING_CLARIOSTAR_PLUS_2_11,
  CLARIOstarFirmware2Device,
  CLARIOstarPlusFirmware2,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.measurement import ShakeSettings
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import (
  DRAWER_OUT,
  STOP,
  FakeUSB,
  ScriptedReader,
  commands,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses import MeasurementData
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses_tests import (
  INFO,
  READ,
  STATUS_MONITORING,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.simulator import (
  CLARIOstarFirmware2SimulationDriver,
)
from pylabrobot.resources import Plate, cor_96_wellplate_360uL_Fb


async def make_device(plate: Optional[Plate] = None) -> CLARIOstarFirmware2Device:
  """A device set up on the fake link against the tested reader's ``info`` session, answering
  from its ``read`` session after (any RUN with the recorded RUN's reply), with ``plate`` (a
  96-well plate when None) on its plate holder and the drawer in."""
  device = CLARIOstarFirmware2Device(io=FakeUSB(ScriptedReader([INFO, READ], any_run=True)))
  device.driver.default_poll_interval = 0
  device.driver.measurement_poll_interval = 0
  device.driver.packet_interval = 0
  await device.setup()
  device.drawer.drawer_open = True
  device.plate_holder.assign_child_resource(
    plate if plate is not None else cor_96_wellplate_360uL_Fb(name="plate")
  )
  device.drawer.drawer_open = False
  return device


def make_block(groups: List[List[int]], chromatics: tuple = (1,)) -> MeasurementData:
  """A finished data block of ``groups``, one value per well each."""
  values = [value for group in groups for value in group]
  return MeasurementData(
    total_values=len(values),
    valid_values=len(values),
    overflow=260_000,
    chromatics=chromatics,
    wells=len(groups[0]),
    temperature=None,
    values=values,
  )


class DeviceTests(unittest.IsolatedAsyncioTestCase):
  """The device on the replayed reader."""

  async def test_setup_and_the_features(self):
    """Setup reads the configuration; every feature is the driver's."""
    device = await make_device()
    self.assertEqual(device.driver.configuration.firmware_version, 2110)
    self.assertIs(device.absorbance, device.driver.absorbance)
    self.assertIs(device.temperature_controller, device.driver.temperature_controller)
    self.assertEqual(device.model, "CLARIOstarPlus")

  async def test_plate_holder_follows_the_drawer(self):
    """A plate goes on or off only with the drawer out: the drawer opens (as recorded), then the
    plate can come off."""
    device = await make_device()
    plate = device.plate_holder.resource
    assert plate is not None
    with self.assertRaisesRegex(RuntimeError, "drawer is closed"):
      device.plate_holder.unassign_child_resource(plate)
    await device.drawer.open()
    self.assertEqual(commands(device.driver)[-1], DRAWER_OUT)
    self.assertEqual(device.plate_holder.location, LOCATION_OUT)
    device.plate_holder.unassign_child_resource(plate)

  async def test_the_drawer_moves_the_plate_holder(self):
    """The plate holder is drawn in until the drawer is sensed, then goes where the drawer goes."""
    device = CLARIOstarPlusFirmware2(simulation=True)
    self.assertEqual(device.plate_holder.location, LOCATION_IN)
    await device.setup()
    await device.drawer.open()
    self.assertEqual(device.plate_holder.location, LOCATION_OUT)
    await device.drawer.close()
    self.assertEqual(device.plate_holder.location, LOCATION_IN)

  async def test_a_plate_goes_on_the_plate_holder(self):
    """A plate is not placed on the reader itself."""
    device = await make_device()
    with self.assertRaises(RuntimeError):
      device.assign_child_resource(cor_96_wellplate_360uL_Fb(name="other"), location=None)

  async def test_stop_with_a_plate_left_in(self):
    """Stop finds the plate in the reader, opens the drawer and refuses."""
    device = await make_device()
    with self.assertRaisesRegex(RuntimeError, "plate is still in the reader"):
      await device.stop()
    self.assertEqual(commands(device.driver)[-1], DRAWER_OUT)

  async def test_disconnect_leaves_the_drawer_and_the_plate(self):
    """Disconnecting with a plate in sends nothing; during a measurement it sends STOP alone."""
    device = await make_device()
    sent = len(commands(device.driver))
    await device.disconnect()
    self.assertEqual(len(commands(device.driver)), sent)
    measuring = await make_device()
    assert isinstance(measuring.driver.io, FakeUSB)
    reader = measuring.driver.io.respond
    assert isinstance(reader, ScriptedReader)
    reader.replace[STOP] = STATUS_MONITORING
    measuring.driver._running = "a read"
    sent = len(commands(measuring.driver))
    await measuring.disconnect()
    self.assertEqual(commands(measuring.driver)[sent:], [STOP])

  async def test_estimate_duration(self):
    """The read's RUN with CalcTimeOnly: the reader's 95 s; nothing else is sent."""
    device = await make_device()
    sent = len(commands(device.driver))
    seconds = await device.estimate_duration(lambda: device.absorbance.measure([450, 600]))
    self.assertEqual(seconds, 95)
    (run,) = commands(device.driver)[sent:]
    self.assertTrue(run[67] & 0x01)

  async def test_shaking_is_skipped_under_the_estimate(self):
    """Shaking before the read is left out of the estimate."""
    device = await make_device()
    with mock.patch.object(device.shaker, "shake") as shake:
      await device.estimate_duration(
        lambda: device.absorbance.measure([450], shake_settings=ShakeSettings("orbital", 300, 5))
      )
    shake.assert_not_called()


class FactoryTests(unittest.TestCase):
  """Building the device."""

  def test_simulation_defaults_to_the_recording(self):
    """A simulated reader takes the tested reader's recording."""
    device = CLARIOstarPlusFirmware2(simulation=True)
    self.assertIsInstance(device.driver, CLARIOstarFirmware2SimulationDriver)
    self.assertEqual(device.driver.declared_configuration_json, RECORDING_CLARIOSTAR_PLUS_2_11)

  def test_a_reader_builds_a_usb_link(self):
    """A reader builds its link, without zero-length packets."""
    device = CLARIOstarPlusFirmware2(device_id="9999-123456")
    self.assertFalse(device.driver.io.zero_length_packets)


if __name__ == "__main__":
  unittest.main()
