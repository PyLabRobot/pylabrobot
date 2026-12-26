from __future__ import annotations

import math
from typing import Optional, Tuple

from pylabrobot.agilent.biotek.cytation.base import _CytationBase
from pylabrobot.agilent.biotek.cytation.microscope.microscope import (
  CytationImagingConfig,
  CytationMicroscope,
)


class Cytation5(_CytationBase):
  """Agilent BioTek Cytation 5. Adds a camera, reached through :attr:`microscope`.

  Pass ``port`` for an OS serial port or ``device_id`` for a direct FTDI connection.
  If neither is supplied, setup uses the default FTDI adapter.
  """

  _model_name = "Agilent BioTek Cytation 5"

  def __init__(
    self,
    name: str,
    camera_serial: Optional[str] = None,
    device_id: Optional[str] = None,
    imaging_config: Optional[CytationImagingConfig] = None,
    use_cam: bool = True,
    port: Optional[str] = None,
  ):
    super().__init__(name=name, device_id=device_id, port=port)

    self.microscope = CytationMicroscope(
      driver=self,
      model="Cytation 5",
      camera_serial=camera_serial,
      imaging_config=imaging_config,
      use_cam=use_cam,
    )

  @property
  def supports_heating(self) -> bool:
    """The Cytation 5 has an incubation heater."""
    return True

  @property
  def temperature_range(self) -> Tuple[Optional[float], Optional[float]]:
    """Heating reaches 65 °C; the lowest regulated temperature depends on ambient."""
    return None, 65.0

  async def _temperature_parameters(self, temperature: float, gradient: float) -> str:
    """Encode firmware-selected temperature and top/bottom gradient fields."""
    tenths = (await self.query_capability(2126))[:1] == b"1"
    gradient_capability = await self.query_capability(2088)
    has_gradient = gradient_capability[:1] == b"1"
    resolution = 0.1 if tenths else 1.0
    values = (temperature, gradient)
    if any(not math.isclose(value / resolution, round(value / resolution)) for value in values):
      raise ValueError(f"This firmware requires temperature and gradient steps of {resolution} °C")
    parameters = f"{round(temperature / resolution):0{3 if tenths else 2}d}"
    if has_gradient:
      limit_field = gradient_capability[1:2]
      if not limit_field.isdigit():
        raise ValueError(f"Malformed temperature-gradient capability: {gradient_capability!r}")
      limit = int(limit_field) or 3
      if not 0 <= gradient <= limit:
        raise ValueError(f"Temperature gradient must be between 0 and {limit} °C")
      parameters += f"{round(gradient / resolution):0{2 if tenths else 1}d}"
    elif gradient != 0:
      raise ValueError("This firmware does not support a temperature gradient")
    return parameters

  async def set_temperature(self, temperature: float, gradient: float = 0) -> Optional[bytes]:
    """Set incubation in °C, with an optional top/bottom temperature gradient.

    Regulation is specified from ambient + 4 °C to 65 °C. Lowering the target
    allows passive cooling. Firmware determines the supported resolution and
    gradient range. This acknowledges the target without waiting for equilibrium.
    """
    if isinstance(temperature, bool) or not math.isfinite(temperature) or not 0 < temperature <= 65:
      raise ValueError("Cytation 5 temperature must be finite and in (0, 65] °C")
    if isinstance(gradient, bool) or not math.isfinite(gradient) or gradient < 0:
      raise ValueError("Temperature gradient must be finite and nonnegative")
    async with self._operation():
      parameters = await self._temperature_parameters(temperature, gradient)
      return await self.send_command("g", parameters, timeout=40)

  async def stop_heating_or_cooling(self) -> Optional[bytes]:
    """Disable incubation using this firmware's temperature field lengths."""
    async with self._operation():
      return await self.send_command("g", await self._temperature_parameters(0, 0), timeout=40)

  async def setup(self) -> None:
    await super().setup()
    await self.microscope._on_setup()

  async def stop(self) -> None:
    await self.microscope._on_stop()
    await super().stop()
