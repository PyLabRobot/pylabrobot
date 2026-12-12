from __future__ import annotations

import math
from typing import List, Literal, Optional

from pylabrobot.agilent.biotek.cytation.base import _CytationBase
from pylabrobot.agilent.biotek.cytation.microscope.microscope import (
  CytationImagingConfig,
  CytationMicroscope,
)
from pylabrobot.agilent.biotek.plate_reader_protocol import validate_fluorescence_settings
from pylabrobot.agilent.biotek.results import FluorescenceResult
from pylabrobot.resources import Plate, Well


class Cytation5(_CytationBase):
  """Agilent BioTek Cytation 5. Adds a camera, reached through :attr:`microscope`."""

  _model_name = "Agilent BioTek Cytation 5"

  def __init__(
    self,
    name: str,
    camera_serial: Optional[str] = None,
    device_id: Optional[str] = None,
    imaging_config: Optional[CytationImagingConfig] = None,
    use_cam: bool = True,
  ):
    super().__init__(name=name, device_id=device_id)

    self.microscope = CytationMicroscope(
      driver=self,
      camera_serial=camera_serial,
      imaging_config=imaging_config,
      use_cam=use_cam,
    )

  async def read_time_resolved_fluorescence(
    self,
    plate: Plate,
    wells: List[Well],
    excitation_wavelength: int,
    emission_wavelength: int,
    focal_height: float,
    delay: float = 0.0001,
    integration_time: float = 0.0003,
    *,
    gain: int = 100,
    dynamic_range: Literal["standard", "extended"] = "extended",
    read_from: Literal["top", "bottom"] = "top",
    excitation_bandwidth: int = 20,
    emission_bandwidth: int = 20,
    flashes: int = 10,
    lamp_energy: Literal["low", "high"] = "high",
  ) -> List[FluorescenceResult]:
    """Read flash-excited, time-resolved fluorescence through the monochromators.

    Timing is performed by the instrument after each excitation flash. Optical
    settings have the same meaning as in :meth:`read_fluorescence`.

    Args:
      plate: Plate to read.
      wells: Wells to read.
      excitation_wavelength: Excitation wavelength in nm.
      emission_wavelength: Emission wavelength in nm.
      focal_height: Focal height in mm.
      delay: Delay after each flash, in seconds, from 0 to 0.002.
      integration_time: Collection duration in seconds, from 0.00002 to 0.002.
        Both timings must be whole multiples of one microsecond.
      gain: PMT sensitivity, 0 or an integer from 25 to 255.
      dynamic_range: Standard or extended result range.
      read_from: Top or bottom monochromator optics.
      excitation_bandwidth: Excitation bandwidth in nm, 9–50 on this instrument.
      emission_bandwidth: Emission bandwidth in nm, 9–50 on this instrument.
      flashes: Excitation flashes per well, from 1 to 255.
      lamp_energy: Low or high excitation flash energy.
    """
    validate_fluorescence_settings(
      gain, dynamic_range, read_from, excitation_bandwidth, emission_bandwidth, flashes, lamp_energy
    )
    timing = (delay, integration_time)
    if any(not math.isfinite(value) for value in timing):
      raise ValueError("Fluorescence timing must be finite")
    if not 0 <= delay <= 0.002 or not 0.00002 <= integration_time <= 0.002:
      raise ValueError("Delay must be 0–0.002 s and integration time 0.00002–0.002 s")
    if any(
      not math.isclose(value * 1_000_000, round(value * 1_000_000), abs_tol=1e-8)
      for value in timing
    ):
      raise ValueError("Fluorescence timing requires whole microsecond steps")
    async with self._operation():
      capability = await self.query_capability(2006)
      if capability[:1] != b"1" or capability[2:3] != b"1":
        raise NotImplementedError("This Cytation has no monochromator time-resolved fluorescence")
      return await self._read_fluorescence(
        plate,
        wells,
        excitation_wavelength,
        emission_wavelength,
        focal_height,
        delay_microseconds=round(delay * 1_000_000),
        collection_microseconds=round(integration_time * 1_000_000),
        gain=gain,
        dynamic_range=dynamic_range,
        read_from=read_from,
        excitation_bandwidth=excitation_bandwidth,
        emission_bandwidth=emission_bandwidth,
        flashes=flashes,
        lamp_energy=lamp_energy,
      )

  async def setup(self) -> None:
    await super().setup()
    await self.microscope._on_setup()

  async def stop(self) -> None:
    await self.microscope._on_stop()
    await super().stop()
