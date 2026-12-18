"""Tests for luminescence on a CLARIOstar on firmware 2.x: the emission settings and the gain and
focus adjustment against what BMG's code builds, and a read's settings reaching its RUN."""

import unittest
from typing import List
from unittest import mock

from pylabrobot.bmg_labtech.clariostar.firmware2.device_tests import make_block, make_device
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.fluorescence_tests import (
  GAIN_PLATE_A1,
  slides,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.luminescence import (
  compute_luminescence_band,
  compute_luminescence_filter,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.measurement import (
  MeasurementSettings,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import NUNC_96, make_driver
from pylabrobot.bmg_labtech.protocol.measurement import (
  LUMINESCENCE_NO_FILTER,
  encode_monochromator,
  encode_well_mask,
)

# Voyager's CLARIOstar bridge, luminescence without a filter, a 90 % target on A1: gain and focus
# (0.5 mm steps); the gain alone at 11.0 mm.
GAIN_AND_FOCUS = bytes.fromhex("21400301f405dc00320064232807")
GAIN_ONLY = bytes.fromhex("010003044c05dc00320064232807")


class EmissionTests(unittest.TestCase):
  """The emission settings as BMG's filter software sets them for luminescence."""

  def test_all_the_light(self):
    """The luminescence lens, the dichroic and the emission slides open, excitation unused."""
    self.assertEqual(encode_monochromator(LUMINESCENCE_NO_FILTER), slides(0, 0, 1, 1, 1, 6, 0))

  def test_fixed_emission_filters(self):
    """Emission filter 1 on the long-pass slide, 3 and 4 on the short-pass slide; the lens."""
    for slot, expected in (
      (1, slides(0, 0, 1, 1, 2, 6, 0)),
      (3, slides(0, 0, 1, 2, 1, 6, 0)),
      (4, slides(0, 0, 1, 3, 1, 6, 0)),
    ):
      with self.subTest(slot=slot):
        self.assertEqual(encode_monochromator(compute_luminescence_filter(slot)), expected)

  def test_an_emission_band(self):
    """Slit 5 and the band's nominal edges (BMG's: 500.3-539.7 nm for 520/40)."""
    self.assertEqual(
      encode_monochromator(compute_luminescence_band(520, 40)), slides(0, 0, 1, 5400, 5000, 5, 0)
    )
    with self.assertRaises(ValueError):
      compute_luminescence_band(520, 4)


class GainFocusCommandTests(unittest.TestCase):
  """The luminescence gain and focus adjustment against the bytes Voyager builds."""

  def test_gain_and_focus_and_gain_alone(self):
    """Mode luminescence, 0.5 mm steps, no integration time."""
    driver = make_driver(lambda payload: b"")
    for adjust_focus, expected in ((True, GAIN_AND_FOCUS), (False, GAIN_ONLY)):
      with self.subTest(adjust_focus=adjust_focus):
        self.assertEqual(
          driver.build_gain_focus(
            LUMINESCENCE_NO_FILTER,
            focal_height=11.0,
            target_percent=90,
            adjust_focus=adjust_focus,
            mode="luminescence",
            geometry=NUNC_96,
            well_mask=encode_well_mask(12, 8, [(0, 0)]),
          ),
          GAIN_PLATE_A1 + expected + encode_monochromator(LUMINESCENCE_NO_FILTER),
        )


class ReadTests(unittest.IsolatedAsyncioTestCase):
  """A read's settings reach its RUN."""

  async def _run_fields(self, **kwargs) -> bytes:
    """The RUN fields of a luminescence read with ``kwargs`` on a set-up device."""
    device = await make_device()
    sent: List[bytes] = []

    async def run_measurement(parameters: bytes, *, timeout: float):
      sent.append(parameters)
      return make_block([[7] * 96])

    with mock.patch.object(device.driver, "run_measurement", run_measurement):
      result = await device.luminescence.measure(**kwargs)
    self.assertEqual(result.data["H12"], 7.0)
    (parameters,) = sent
    return parameters

  async def test_defaults(self):
    """Automatic gain, top, the focal height a quarter of the well depth, 1 s per well."""
    parameters = await self._run_fields()
    self.assertEqual(parameters[67], 0x01)  # luminescence, top
    self.assertEqual(parameters[68], 0x48)  # ProtectLens, UseAutoGain
    self.assertEqual(parameters[-5:-3], (100).to_bytes(2, "big"))  # 1 s per well

  async def test_bottom_filter_and_gain(self):
    """From below, through emission filter 1, at gain 3600 and 9.5 mm."""
    parameters = await self._run_fields(
      bottom_optic=True, emission_filter=1, gain=3600, focal_height=9.5
    )
    self.assertEqual(parameters[67], 0x41)
    self.assertEqual(parameters[68], 0x08)
    self.assertEqual(parameters[104:106], (950).to_bytes(2, "big"))
    self.assertIn((3600).to_bytes(2, "big") + slides(0, 0, 1, 1, 2, 6, 0), parameters)

  async def test_refusals(self):
    """No flashes or well scan, one emission choice, and the mode must be enabled."""
    device = await make_device()
    with self.assertRaises(ValueError):
      await device.luminescence.measure(measurement_settings=MeasurementSettings(flashes=10))
    with self.assertRaises(ValueError):
      await device.luminescence.measure(
        emission_filter=1, emission_wavelength=520, emission_bandwidth=30
      )
    device.driver.configuration.luminescence = False
    with self.assertRaisesRegex(RuntimeError, "no luminescence"):
      await device.luminescence.measure()


if __name__ == "__main__":
  unittest.main()
