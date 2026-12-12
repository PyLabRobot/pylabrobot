from __future__ import annotations

import logging
from typing import Optional

from pylabrobot.agilent.biotek._reader import BioTekError
from pylabrobot.agilent.biotek.cytation.base import _CytationBase
from pylabrobot.agilent.biotek.cytation.microscope.microscope import (
  CytationImagingConfig,
  CytationMicroscope,
)
from pylabrobot.resources import Plate

logger = logging.getLogger(__name__)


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

    self._tray_closed = False
    self._closing = False
    self.microscope = CytationMicroscope(
      driver=self,
      model="Cytation 5",
      camera_serial=camera_serial,
      imaging_config=imaging_config,
      use_cam=use_cam,
    )

  def _reset_state(self) -> None:
    """Discard optics and plate position assumptions after disconnecting."""
    super()._reset_state()
    self._tray_closed = False
    self.microscope.laser.calibration = None
    self.microscope._clear_imaging_state()

  async def setup(self) -> None:
    """Connect the controller and optional camera, releasing both on failure."""
    try:
      await super().setup()
      await self.microscope._on_setup()
    except BaseException:
      try:
        await self.microscope._on_stop()
      except Exception:
        logger.exception("Failed to release camera after setup failure")
      try:
        await super().stop()
      except Exception:
        logger.exception("Failed to release reader after setup failure")
      raise

  async def stop(self) -> None:
    """Switch off illumination and release the camera and controller."""
    try:
      if self._version is not None:
        try:
          await self.microscope.led_off()
        except Exception:
          logger.exception("Failed to switch off illumination while stopping Cytation 5")
    finally:
      try:
        await self.microscope._on_stop()
      finally:
        await super().stop()

  async def _prepare_plate_read(self) -> None:
    """Disable microscopy illumination and forget stage positions before an assay."""
    self._tray_closed = False
    await self.microscope.led_off()
    self.microscope.stop_acquisition()
    self.microscope._clear_imaging_state()

  async def open(self, slow: bool = False) -> None:
    """Extend the loading tray and invalidate the microscope's sample position."""
    async with self._operation():
      await self.microscope.led_off()
      await super().open(slow=slow)
      self._tray_closed = False
      self.microscope.laser.calibration = None
      self.microscope._clear_sample_position()

  async def close(self, plate: Optional[Plate] = None, slow: bool = False) -> None:
    """Retract the tray using the supplied plate geometry."""
    async with self._operation():
      self._closing = True
      try:
        await super().close(plate=plate, slow=slow)
      finally:
        self._closing = False
      self._tray_closed = True
      self.microscope._clear_sample_position()

  async def set_plate(self, plate: Plate) -> Optional[bytes]:
    """Load plate geometry, cycling the tray if the firmware requires it.

    Cytation 5 can return 0x5B00 when a height change requires the carrier outside
    the instrument. For that status only, extend the tray, retry the geometry and
    retract it. Keep the tray area clear when changing plate geometry.
    """
    async with self._operation():
      if plate is self._plate:
        return None
      try:
        response = await super().set_plate(plate)
      except BioTekError as exc:
        if exc.code != 0x5B00 or exc.command != "y":
          raise
        logger.info("Cytation requires the tray outside to update plate geometry")
        await self.open(slow=self._slow_mode is True)
        response = await super().set_plate(plate)
        # close(plate=...) has its own pending close after loading geometry.
        if not self._closing:
          await self.close(slow=self._slow_mode is True)
          self._plate = plate
      self.microscope.laser.calibration = None
      self.microscope._clear_sample_position()
      return response

  async def _prepare_microscopy(self, plate: Plate) -> None:
    """Retract the tray before imaging when its state is unknown or an assay has run."""
    async with self._operation():
      if not self._tray_closed:
        await self.close(plate=plate)
      else:
        await self.set_plate(plate)

  async def home(self) -> Optional[bytes]:
    """Home the imager axes and extend the carrier; reclose before microscopy."""
    async with self._operation():
      await self.microscope.led_off()
      response = await super().home()
      self._tray_closed = False
      self.microscope.laser.calibration = None
      self.microscope._clear_imaging_state()
      return response
