"""Tests for fluorescence on a CLARIOstar on firmware 2.x: fixed filters and the gain and focus
adjustment against what BMG's code builds, and a read's settings reaching its RUN."""

import unittest
from typing import List
from unittest import mock

from pylabrobot.bmg_labtech.clariostar.firmware2.device_tests import make_block, make_device
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.measurement import (
  compute_fixed_filter_settings,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master import CommandId
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import (
  NUNC_96,
  VOYAGER_MONOCHROMATOR,
  make_driver,
)
from pylabrobot.bmg_labtech.protocol.measurement import encode_monochromator, encode_well_mask
from pylabrobot.lib.fluorescence.channels import FluorescenceChannel
from pylabrobot.lib.optics.filters import DichroicFilter, OpticalFilter

CHANNEL = FluorescenceChannel(
  excitation_wavelength=485, excitation_bandwidth=14, emission_wavelength=520, emission_bandwidth=30
)

# BMG's filter software (FilterVisualizer 2.40) with Voyager's fixed filter list for a CLARIOstar
# with seven slides: the seven slide values (excitation short and long pass, beam splitter,
# emission short and long pass, emission and excitation slit) of fixed filters.  Excitation
# 1 = 482-16, 3 = 360-20; emission 1 = 535-30, 3 = 460-80; dichroic 1 = LP 504.
EXCITATION_1 = OpticalFilter(slot=1, name="482-16", passbands=((474.0, 490.0),))
EXCITATION_3 = OpticalFilter(slot=3, name="360-20", passbands=((350.0, 370.0),))
EMISSION_1 = OpticalFilter(slot=1, name="535-30", passbands=((520.0, 550.0),))
EMISSION_3 = OpticalFilter(slot=3, name="460-80", passbands=((420.0, 500.0),))
DICHROIC_1 = DichroicFilter(slot=1, name="LP 504")


def slides(*values: int) -> bytes:
  """The 14-byte monochromator block of seven slide values."""
  return b"".join(value.to_bytes(2, "big") for value in values)


# The common bytes of BMG's gain and focus adjustments on A1 of NUNC 96: the plate, then the mask.
GAIN_PLATE_A1 = bytes.fromhex("31e221700596046a2c4c1d060c08026c00") + encode_well_mask(
  12, 8, [(0, 0)]
)
# The rest, as Voyager's CLARIOstar bridge builds it for fluorescence 485/14, 520/30, the automatic
# dichroic, a 90 % target: with the focus from the top; the gain alone at 8.5 mm; with the focus
# from below.
GAIN_AND_FOCUS_TOP = bytes.fromhex("20400301f405dc000a006423280000000c07")
GAIN_ONLY = bytes.fromhex("000003035205dc000a006423280000000c07")
GAIN_AND_FOCUS_BOTTOM = bytes.fromhex("28400301f403ca000a006423280000000c07")
VOYAGER_SLIDES = bytes.fromhex("133612ae137914e313bd00040003")


class FixedFilterTests(unittest.TestCase):
  """Fixed filters as BMG's filter software sets them."""

  def test_all_fixed(self):
    """Filters 1 and dichroic 1: the slides at position 2, the slits open."""
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings(1, 1, 1)), slides(2, 1, 2, 1, 2, 1, 1)
    )
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings(2, 2, 2)), slides(3, 1, 3, 1, 3, 1, 1)
    )

  def test_filters_3_and_4_go_on_the_other_slide(self):
    """Excitation 3 on the long-pass slide, emission 3 on the short-pass slide; the automatic
    dichroic midway between the filters' edges (370 and 420 nm)."""
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings(EXCITATION_3, EMISSION_3)),
      slides(1, 2, 3950, 2, 1, 4, 3),
    )
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings(4, 4, 1)), slides(1, 3, 2, 3, 1, 1, 1)
    )

  def test_a_fixed_filter_with_the_monochromator(self):
    """A fixed excitation filter with an emission band, the automatic dichroic midway (505 nm);
    and the other way round (506 nm).  The monochromator side keeps the nominal edges (BMG's
    narrow them by 0.2-0.3 nm)."""
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings(EXCITATION_1, (535, 30))),
      slides(2, 1, 5050, 5500, 5200, 4, 3),
    )
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings((485, 14), EMISSION_1)),
      slides(4920, 4780, 5060, 1, 2, 4, 3),
    )

  def test_a_fixed_dichroic_opens_the_slit_of_a_fixed_filter(self):
    """With dichroic 1, the side through a filter has its slit open; the monochromator side keeps
    its slit."""
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings(1, (535, 30), DICHROIC_1)),
      slides(2, 1, 2, 5500, 5200, 4, 1),
    )
    self.assertEqual(
      encode_monochromator(compute_fixed_filter_settings((485, 14), 1, 1)),
      slides(4920, 4780, 2, 1, 2, 1, 3),
    )

  def test_the_automatic_dichroic_needs_the_edges(self):
    """A filter given by its slot alone has no known edge."""
    with self.assertRaisesRegex(ValueError, "automatic dichroic"):
      compute_fixed_filter_settings(1, (535, 30))

  def test_slots(self):
    """Excitation and emission 1-4, dichroic 1-3; no names."""
    for excitation, emission, dichroic in ((5, 1, 1), (1, 0, 1), (1, 1, 4)):
      with self.subTest(excitation=excitation, emission=emission, dichroic=dichroic):
        with self.assertRaises(ValueError):
          compute_fixed_filter_settings(excitation, emission, dichroic)
    with self.assertRaisesRegex(ValueError, "does not name its filters"):
      compute_fixed_filter_settings("482-16", 1, 1)  # type: ignore[arg-type]


class GainFocusCommandTests(unittest.TestCase):
  """The gain and focus adjustment against the bytes Voyager's CLARIOstar bridge builds."""

  def test_fluorescence(self):
    """Gain and focus from the top and from below, and the gain alone."""
    driver = make_driver(lambda payload: b"")
    mask = encode_well_mask(12, 8, [(0, 0)])
    for adjust_focus, bottom_optic, expected in (
      (True, False, GAIN_AND_FOCUS_TOP),
      (False, False, GAIN_ONLY),
      (True, True, GAIN_AND_FOCUS_BOTTOM),
    ):
      with self.subTest(adjust_focus=adjust_focus, bottom_optic=bottom_optic):
        self.assertEqual(
          driver.build_gain_focus(
            VOYAGER_MONOCHROMATOR,
            focal_height=8.5,
            target_percent=90,
            adjust_focus=adjust_focus,
            bottom_optic=bottom_optic,
            geometry=NUNC_96,
            well_mask=mask,
          ),
          GAIN_PLATE_A1 + expected + VOYAGER_SLIDES,
        )


class ReadTests(unittest.IsolatedAsyncioTestCase):
  """A read's settings reach its RUN; its counts come back per channel."""

  async def _run_fields(self, **kwargs) -> bytes:
    """The RUN fields of a fluorescence read with ``kwargs`` on a set-up device."""
    device = await make_device()
    sent: List[bytes] = []

    async def run_measurement(parameters: bytes, *, timeout: float):
      sent.append(parameters)
      return make_block([list(range(96))])

    with mock.patch.object(device.driver, "run_measurement", run_measurement):
      result = await device.fluorescence.measure(CHANNEL, gain=1000, focal_height=8.5, **kwargs)
    self.assertEqual(result.data["A2"], 1.0)
    (parameters,) = sent
    return parameters

  async def test_top_and_bottom(self):
    """The bottom optic sets BottomMeas in the mode byte."""
    self.assertEqual((await self._run_fields())[67], 0x00)
    self.assertEqual((await self._run_fields(bottom_optic=True))[67], 0x40)

  async def test_a_channel_through_fixed_filters(self):
    """A channel through filters 1 and dichroic 1 sends their slide positions."""
    device = await make_device()
    sent: List[bytes] = []

    async def run_measurement(parameters: bytes, *, timeout: float):
      sent.append(parameters)
      return make_block([[5] * 96])

    channel = FluorescenceChannel(
      excitation_filter=EXCITATION_1, emission_filter=EMISSION_1, dichroic_filter=DICHROIC_1
    )
    with mock.patch.object(device.driver, "run_measurement", run_measurement):
      result = await device.fluorescence.measure(channel, gain=1000, focal_height=8.5)
    self.assertIn(slides(2, 1, 2, 1, 2, 1, 1), sent[0])
    self.assertEqual((result.excitation_wavelength, result.emission_wavelength), (482.0, 535.0))

  async def test_a_reader_without_bottom_optic_refuses(self):
    """The EEPROM says whether the bottom optic is fitted."""
    device = await make_device()
    device.driver.configuration.bottom_optic = False
    with self.assertRaisesRegex(RuntimeError, "bottom optic"):
      await device.fluorescence.measure(CHANNEL, gain=1000, bottom_optic=True)

  async def test_gain_and_focus_waits_for_the_gain_data(self):
    """The adjustment polls until the reader announces its gain data, then requests it."""
    device = await make_device()
    driver = device.driver
    sent = []
    # Busy adjusting (busy code 12, GAINPLATE), then idle with the gain data ready.
    incubator = "0007000000000000000000"
    statuses = [
      bytes.fromhex("012500260000050c00000000" + incubator),
      bytes.fromhex("010520260000050000000000" + incubator),
    ]
    idle = bytes.fromhex("010500260000050000000000" + incubator)
    # Gain 1403, 90000 counts (90 %) on A1, a focus curve of 3 points peaking at 7.00 mm.
    gain_data = bytes.fromhex("05050026000000057b00015f9023280101000302bc")

    async def exchange(payload: bytes) -> bytes:
      sent.append(payload)
      if payload == bytes([CommandId.STATUS]):
        return statuses.pop(0) if len(statuses) > 1 else statuses[0]
      if payload[0] == CommandId.VALUES:
        return gain_data
      return idle

    with mock.patch.object(driver, "exchange", exchange):
      found = await device.fluorescence.adjust_gain_and_focus(
        CHANNEL,
        wells=device.plate_holder.resource.get_items(["A1"]),  # type: ignore[union-attr]
      )
    self.assertEqual((found.gain, found.focal_height, found.well), (1403, 7.0, "A1"))
    self.assertEqual(sent[-1], bytes.fromhex("0505000000000000"))
    self.assertIn(CommandId.GAIN_PLATE, [payload[0] for payload in sent])


if __name__ == "__main__":
  unittest.main()
