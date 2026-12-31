"""Shutdown tests without Modbus or hardware."""

import asyncio
from unittest.mock import AsyncMock, Mock, call

import pytest

from pylabrobot.agrowpumps.agrow_pump_array import AgrowPumpArray


def test_shutdown_attempts_every_channel_and_disconnects():
  device = Mock(spec=AgrowPumpArray)
  device.port = "mock"
  device.address = 1
  device.pump_index_to_address = {0: 1, 1: 2}
  device._keep_alive_thread = Mock()
  device._keep_alive_thread_active = True
  device.write_speed = AsyncMock(side_effect=[OSError("first"), None])
  device.modbus.connected = False
  with pytest.raises(OSError, match="first"):
    asyncio.run(AgrowPumpArray.stop(device))
  assert device.write_speed.await_args_list == [call(0, 0), call(1, 0)]
  assert not device._keep_alive_thread_active
  device.modbus.close.assert_called_once()
