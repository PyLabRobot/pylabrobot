"""The Multichannel pod's 96-channel head (`Pod.head96`) on the simulator: loading tips (`LT`)."""

import dataclasses
import struct

from pylabrobot.beckman_coulter.biomek_i7.driver.pod_move_tests import PodMoveTest
from pylabrobot.beckman_coulter.biomek_i7.driver.recipes.tip_load import TipLoad

# An `LT` in round numbers: pressed down towards -50000, relieved to -48500, left at -48000.
LOAD = TipLoad(
  load_d=40000, load_z=-50000, load_force=500.0, load_speed=100, settling_time=0.0,
  relieve_z=-48500, relieve_speed=50, leave_d=30000, leave_z=-48000, leave_speed=50, end_d=40000,
)  # fmt: skip


class Head96Tests(PodMoveTest):
  async def test_press_stops_on_the_tips_and_reports_where(self) -> None:
    driver = await self.homed()
    pod = self.pod(driver, "left")
    head96 = pod.head96
    assert head96 is not None
    usb = self.usb(driver, "multichannel")
    await pod.move_axes({"Z": -46000, "D": LOAD.load_d})
    usb.axis_model("Z").obstacle = -49000  # the tips' collars, above load_z
    self.mark(driver)
    self.assertEqual(await head96.load_tips(LOAD), -49000)
    sent = self.sent(driver, "multichannel")
    self.assertEqual(
      [n for n, _ in sent],
      [
        # D is already at load_d. Press Z, force-limited.
        "Set Move Parameters",
        "Move All",
        # Read Z: the loaded Z.
        "Stop Motion Service",
        "Set State",
        "Get Current Position",
        # Relieve, still force-limited.
        "Set Move Parameters",
        "Move All",
        # Read Z again; the simulated drive is where it was sent, so the unforced relieve sends
        # nothing (Biomek's drive had eased off a few counts, and it moved).
        "Stop Motion Service",
        "Set State",
        "Get Current Position",
        # Leave: D, then Z, as the Master Controller sends them.
        "Set Move Parameters",
        "Set Move Parameters",
        "Move All",
        # End: D back.
        "Set Move Parameters",
        "Move All",
      ],
    )
    smp = [params for name, params in sent if name == "Set Move Parameters"]
    force_and_position = [struct.unpack_from("<Ii", params, 12) for params in smp]
    force = round(LOAD.load_force * 1000)  # Set Move Parameters' force limit is x1000
    self.assertEqual(
      force_and_position,
      [
        (force, LOAD.load_z),
        (force, LOAD.relieve_z),
        (0, LOAD.leave_d),
        (0, LOAD.leave_z),
        (0, LOAD.end_d),
      ],
    )
    self.assertEqual(pod.cpositions["Z"], (LOAD.leave_z, LOAD.leave_z))
    self.assertEqual(pod.cpositions["D"], (LOAD.end_d, LOAD.end_d))

  async def test_bad_arguments_are_refused_before_anything_is_sent(self) -> None:
    driver = await self.homed()
    head96 = self.pod(driver, "left").head96
    assert head96 is not None
    for bad in (
      dataclasses.replace(LOAD, load_force=-1.0),
      dataclasses.replace(LOAD, load_speed=0),
      dataclasses.replace(LOAD, leave_speed=1001),
      dataclasses.replace(LOAD, settling_time=-0.5),
      dataclasses.replace(LOAD, load_z=10**9),
    ):
      with self.assertRaises(ValueError):
        await head96.load_tips(bad)
    self.assertEqual(self.sent(driver, "multichannel"), [])
    self.assertEqual(self.sent(driver, "span8"), [])

  def test_only_an_lt_parses(self) -> None:
    with self.assertRaises(ValueError):
      TipLoad.parse("AM 1 2 3")
