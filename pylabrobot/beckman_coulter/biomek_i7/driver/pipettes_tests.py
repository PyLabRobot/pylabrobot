"""A Span-8 pod's channels (`Pod.pipettes`) on the simulator: valves, cutoff velocity, pump moves
through them, and the tip check."""

import struct

from pylabrobot.beckman_coulter.biomek_i7.device import BiomekI7
from pylabrobot.beckman_coulter.biomek_i7.driver.errors import TipCheckError
from pylabrobot.beckman_coulter.biomek_i7.driver.pod_move_tests import PodMoveTest
from pylabrobot.beckman_coulter.biomek_i7.layouts import place_labware
from pylabrobot.beckman_coulter.biomek_i7.resource_model.labware import biomek_tip
from pylabrobot.beckman_coulter.biomek_i7.simulation_tests_support import generic_deck
from pylabrobot.resources import Plate


class PipettesTests(PodMoveTest):
  async def test_valves_then_pump_moves_through_them(self) -> None:
    # Turning a valve moves nothing: each pump is sent where it stands with the new valve, then one
    # Move All. A pump move carries the cutoff velocity last set.
    driver = await self.homed()
    pod = self.pod(driver, "right")
    pipettes = pod.pipettes
    assert pipettes is not None
    usb = self.usb(driver, "span8")
    await pipettes.set_valves({"D1": "input", "D2": "input"})
    pipettes._set_cutoff_velocity(1001)
    self.assertEqual(pipettes._pod._cutoff_velocity, 1000)  # counts/s, quantized to 4
    self.mark(driver)
    await pod.move_axes({"D1": 12000})
    (params,) = [
      params for name, params in self.sent(driver, "span8") if name == "Set Move Parameters"
    ]
    _, _, cutoff, _, target, _ = struct.unpack("<IIIIiB", params)
    self.assertEqual((cutoff, target), (1000, 12000))
    self.assertEqual(usb.axis_model("D1").position, 12000)
    was = usb.axis_model("D1").valve
    self.mark(driver)
    await pipettes.set_valves({"D1": "output", "D2": "output"})
    sent = self.sent(driver, "span8")
    turns = [struct.unpack("<IIIIiB", x) for name, x in sent if name == "Set Move Parameters"]
    self.assertEqual(sorted(t[4] for t in turns), [0, 12000])  # each pump's own position
    (valve,) = {t[5] for t in turns}
    self.assertNotEqual(valve, was)
    self.assertEqual((usb.axis_model("D1").valve, usb.axis_model("D2").valve), (valve, valve))
    self.assertEqual([name for name, _ in sent if name == "Move All"], ["Move All"])
    self.assertEqual(sent[-1][0], "Move All")
    self.assertEqual((usb.axis_model("D1").position, usb.axis_model("D2").position), (12000, 0))
    self.assertEqual(pipettes.valves["D1"], "output")
    with self.assertRaises(ValueError):
      pipettes._set_cutoff_velocity(100)
    with self.assertRaises(ValueError):
      await pipettes.set_valves({"Z1": "input"})

  async def test_verify_tips(self) -> None:
    driver = await self.homed()
    pod = self.pod(driver, "right")
    pipettes = pod.pipettes
    assert pipettes is not None
    self.usb(driver, "span8").tip_states = bytes([0, 0, 2, 2, 1, 2, 2, 2])
    await pipettes.verify_tips({0: True, 1: True, 2: False})  # channels, 0-based
    with self.assertRaises(TipCheckError) as caught:
      await pipettes.verify_tips({0: False, 2: True, 4: True})
    message = str(caught.exception)
    for text in ("Probe 1 should not", "Probe 3 should have", "probe 5 has"):
      self.assertIn(text, message)

  async def test_a_liquid_move_without_one_tipped_channel_per_well_is_refused_unsent(self) -> None:
    driver = await self.homed()
    lh = BiomekI7(driver=driver, deck=generic_deck())
    place_labware(lh.deck, [{"position": "P6", "class": "BCFlat96", "name": "Plate"}])
    plate, pipettes = lh.deck.get_resource("Plate"), lh.pipettes
    assert isinstance(plate, Plate) and pipettes is not None
    a1, b1 = plate.get_well("A1"), plate.get_well("B1")
    pipettes._set_tips({1: biomek_tip("T190F", "t")})
    self.mark(driver)
    for operation in (pipettes.aspirate, pipettes.dispense):
      for wells, volumes, channels, reason in (
        ([a1], [10], [1], "no tip"),
        ([a1, b1], [10, 10], [0, 0], "twice"),
        ([a1], [10, 10], [0], "one volume per container"),
        ([a1, b1], [10, 10], [0], "one channel"),
      ):
        with self.subTest(operation=operation.__name__, reason=reason):
          with self.assertRaisesRegex(ValueError, reason):
            await operation(wells, volumes, use_channels=channels)
    for module in ("chassis", "multichannel", "span8"):
      self.assertEqual(self.sent(driver, module), [])
