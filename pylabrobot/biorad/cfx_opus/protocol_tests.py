import unittest

from pylabrobot.biorad.cfx_opus.protocol import (
  BlockType,
  CFXOpusProtocol,
  Cycle,
  TemperatureStep,
  encode_protocol,
)


class TestEncoding(unittest.TestCase):
  """Run definitions of protocols the instrument has run."""

  def test_qpcr(self) -> None:
    protocol = CFXOpusProtocol(
      steps=[
        TemperatureStep(95, 180),
        Cycle([TemperatureStep(95, 10), TemperatureStep(55, 30, plate_read="all")], cycles=40),
      ],
      volume=20,
    )
    self.assertEqual(
      encode_protocol(protocol),
      "METHOD CALC;HOTLID 105,30;VOLUME 20;TEMP 95.0,180;TEMP 95.0,10;TEMP 55.0,30;"
      "PLATEREAD #h3F;GOTO 2,39;END",
    )

  def test_block_control_without_lid_heat(self) -> None:
    protocol = CFXOpusProtocol([TemperatureStep(25, 10, plate_read="fam_sybr")], 0, None)
    self.assertEqual(
      encode_protocol(protocol),
      "METHOD BLOCK;HOTLID 0,30;VOLUME 0;TEMP 25.0,10;PLATEREAD #h81;END",
    )

  def test_cycle_after_a_plate_read(self) -> None:
    """A PLATEREAD line counts as a step, so it moves the GOTO target."""
    protocol = CFXOpusProtocol(
      [
        TemperatureStep(30, 60, plate_read="all"),
        Cycle([TemperatureStep(25, 15), TemperatureStep(28, 15)], cycles=2),
      ],
      volume=0,
      lid_temperature=None,
    )
    self.assertEqual(
      encode_protocol(protocol),
      "METHOD BLOCK;HOTLID 0,30;VOLUME 0;TEMP 30.0,60;PLATEREAD #h3F;TEMP 25.0,15;TEMP 28.0,15;"
      "GOTO 3,1;END",
    )

  def test_step_options_in_order(self) -> None:
    step = TemperatureStep(
      65,
      5,
      rate=0.5,
      temperature_increment=0.5,
      hold_time_increment=-2,
      plate_read="fret",
      beep=True,
    )
    self.assertEqual(
      encode_protocol(CFXOpusProtocol([Cycle([step], cycles=2)], volume=10)),
      "METHOD CALC;HOTLID 105,30;VOLUME 10;TEMP 65.0,5;INC 0.5;EXT -2;RATE 0.5;BEEP;"
      "PLATEREAD #hA0;GOTO 1,1;END",
    )


class TestLimits(unittest.TestCase):
  """Protocols the instrument would accept and then silently not run."""

  def check(self, protocol: CFXOpusProtocol, message: str, block: BlockType = "96") -> None:
    """Assert that encoding ``protocol`` for ``block`` raises a ValueError matching ``message``."""
    with self.assertRaisesRegex(ValueError, message):
      encode_protocol(protocol, block)

  def test_volume(self) -> None:
    self.check(CFXOpusProtocol([TemperatureStep(25, 10)], volume=200), "volume")
    self.check(CFXOpusProtocol([TemperatureStep(25, 10)], volume=40), "volume", block="384")
    encode_protocol(CFXOpusProtocol([TemperatureStep(25, 10)], volume=100), "96_deep_well")

  def test_temperature(self) -> None:
    self.check(CFXOpusProtocol([TemperatureStep(101, 10)], volume=20), "temperature")
    self.check(CFXOpusProtocol([TemperatureStep(3, 10)], volume=20), "temperature")

  def test_hold_time(self) -> None:
    self.check(CFXOpusProtocol([TemperatureStep(25, 64801)], volume=20), "hold_time")

  def test_rate(self) -> None:
    self.check(CFXOpusProtocol([TemperatureStep(25, 10, rate=5.5)], volume=20), "rate")
    self.check(CFXOpusProtocol([TemperatureStep(25, 10, rate=3)], volume=20), "rate", "384")

  def test_lid_temperature(self) -> None:
    self.check(CFXOpusProtocol([TemperatureStep(25, 10)], 20, lid_temperature=115), "lid")

  def test_cycles(self) -> None:
    self.check(CFXOpusProtocol([Cycle([TemperatureStep(25, 10)], cycles=1)], 20), "cycles")
    self.check(CFXOpusProtocol([Cycle([], cycles=2)], 20), "at least one step")

  def test_cycles_do_not_nest(self) -> None:
    inner = Cycle([TemperatureStep(25, 10)], cycles=2)
    outer = Cycle([inner], cycles=2)  # type: ignore[list-item]
    self.check(CFXOpusProtocol([outer], 20), "do not nest")

  def test_step_count(self) -> None:
    steps = [TemperatureStep(25, 10, plate_read="all") for _ in range(50)]
    self.check(CFXOpusProtocol(steps, volume=20), "at most 98")

  def test_empty(self) -> None:
    self.check(CFXOpusProtocol([], volume=20), "at least one step")

  def test_values_the_encoding_would_round(self) -> None:
    self.check(CFXOpusProtocol([TemperatureStep(95.05, 10)], volume=20), "steps of 0.1")
    self.check(CFXOpusProtocol([TemperatureStep(95, 10, rate=0.25)], volume=20), "steps of 0.1")
    step = TemperatureStep(65, 5, temperature_increment=0.25)
    self.check(CFXOpusProtocol([Cycle([step], cycles=2)], volume=20), "steps of 0.1")
    fractional = CFXOpusProtocol([TemperatureStep(95, 10)], volume=20.5)  # type: ignore[arg-type]
    self.check(fractional, "volume")

  def test_increments_outside_a_cycle(self) -> None:
    step = TemperatureStep(65, 5, temperature_increment=0.5)
    self.check(CFXOpusProtocol([step], volume=20), "only apply inside a cycle")

  def test_temperature_on_the_last_cycle(self) -> None:
    step = TemperatureStep(60, 10, temperature_increment=1)
    self.check(CFXOpusProtocol([Cycle([step], cycles=50)], volume=20), "last cycle")
    encode_protocol(CFXOpusProtocol([Cycle([step], cycles=41)], volume=20))

  def test_hold_time_on_the_last_cycle(self) -> None:
    step = TemperatureStep(60, 10, hold_time_increment=-1)
    self.check(CFXOpusProtocol([Cycle([step], cycles=11)], volume=20), "last cycle")
    endless = TemperatureStep(60, 0, hold_time_increment=1)
    self.check(CFXOpusProtocol([Cycle([endless], cycles=2)], volume=20), "hold until skipped")

  def test_lid_off_temperature(self) -> None:
    protocol = CFXOpusProtocol([TemperatureStep(25, 10)], 20, lid_off_temperature=-5)
    self.check(protocol, "lid_off_temperature")
