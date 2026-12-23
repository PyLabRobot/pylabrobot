from typing import Dict

from pylabrobot.legacy.storage.cytomat.constants import C10ErrorRegister, ErrorRegister


class CytomatBusyError(Exception):
  """Exception raised when the device is still busy and a new command is not accepted."""


class CytomatCommandUnknownError(Exception):
  """Exception raised for an unknown command."""


class CytomatTelegramStructureError(Exception):
  """Exception raised for telegram structure errors."""


class CytomatIncorrectParameterError(Exception):
  """Exception raised for incorrect parameters in telegram."""


class CytomatUnknownLocationError(Exception):
  """Exception raised for unknown location numbers specified."""


class CytomatIncorrectHandlerPositionError(Exception):
  """Exception raised for incorrect handler start positions."""


class CytomatShovelExtendedError(Exception):
  """Exception raised when a command cannot be executed as the shovel is extended."""


class CytomatHandlerOccupiedError(Exception):
  """Exception raised when the handler is already occupied."""


class CytomatHandlerEmptyError(Exception):
  """Exception raised when the handler is empty."""


class CytomatTransferStationEmptyError(Exception):
  """Exception raised when the transfer station is empty."""


class CytomatTransferStationOccupiedError(Exception):
  """Exception raised when the transfer station is occupied."""


class CytomatTransferStationPositionError(Exception):
  """Exception raised when the transfer station is not in position."""


class CytomatLiftDoorNotConfiguredError(Exception):
  """Exception raised when the automatic lift door is not configured."""


class CytomatLiftDoorNotOpenError(Exception):
  """Exception raised when the automatic lift door is not open."""


class CytomatMemoryAccessError(Exception):
  """Exception raised for errors while accessing internal memory."""


class CytomatUnauthorizedAccessError(Exception):
  """Exception raised for incorrect password or unauthorized access."""


error_map: Dict[int, Exception] = {
  0x1: CytomatBusyError("Device still busy, new command not accepted"),
  0x2: CytomatCommandUnknownError("Command unknown"),
  0x3: CytomatTelegramStructureError("Telegram structure error"),
  0x4: CytomatIncorrectParameterError("Incorrect parameter in telegram"),
  0x5: CytomatUnknownLocationError("Unknown location number specified"),
  0x11: CytomatIncorrectHandlerPositionError("Incorrect handler (start) position"),
  0x12: CytomatShovelExtendedError("Command cannot be executed as shovel is extended"),
  0x21: CytomatHandlerOccupiedError("Handler already occupied"),
  0x22: CytomatHandlerEmptyError("Handler empty"),
  0x31: CytomatTransferStationEmptyError("Transfer station empty"),
  0x32: CytomatTransferStationOccupiedError("Transfer station occupied"),
  0x33: CytomatTransferStationPositionError("Transfer station not in position"),
  0x41: CytomatLiftDoorNotConfiguredError("Automatic lift door not configured"),
  0x42: CytomatLiftDoorNotOpenError("Automatic lift door not open"),
  0x51: CytomatMemoryAccessError("Error while accessing internal memory"),
  0x52: CytomatUnauthorizedAccessError("Incorrect password / unauthorized access"),
}


class CytomatCommunicationWithMotorControllersInterruptedError(Exception):
  pass


class CytomatNoMtpLoadedOnHandlerShovelError(Exception):
  pass


class CytomatNoMtpUnloadedFromHandlerShovelError(Exception):
  pass


class CytomatShovelNotExtendedAutomaticUnitPositionError(Exception):
  pass


class CytomatProcessTimeoutError(Exception):
  pass


class CytomatAutomaticLiftDoorNotOpenError(Exception):
  pass


class CytomatAutomaticLiftDoorNotClosedError(Exception):
  pass


class CytomatShovelNotRetractedError(Exception):
  pass


class CytomatStepperMotorControllerTemperatureTooHighError(Exception):
  pass


class CytomatOtherStepperMotorControllerError(Exception):
  pass


class CytomatTransferStationNotRotatedError(Exception):
  pass


class CytomatCommunicationWithHeatingControllersAndGasSupplyDisturbedError(Exception):
  pass


class CytomatFatalErrorOccurredDuringErrorRoutineError(Exception):
  pass


error_register_map: Dict[ErrorRegister, Exception] = {
  ErrorRegister.COMMUNICATION_WITH_MOTOR_CONTROLLERS_INTERRUPTED: CytomatCommunicationWithMotorControllersInterruptedError(
    "Communication with motor controllers interrupted"
  ),
  ErrorRegister.NO_MTP_LOADED_ON_HANDLER_SHOVEL: CytomatNoMtpLoadedOnHandlerShovelError(
    "MTP not loaded on handler shovel"
  ),
  ErrorRegister.NO_MTP_UNLOADED_FROM_HANDLER_SHOVEL: CytomatNoMtpUnloadedFromHandlerShovelError(
    "MTP not unloaded from handler shovel"
  ),
  ErrorRegister.SHOVEL_NOT_EXTENDED_AUTOMATIC_UNIT_POSITION_ERROR: CytomatShovelNotExtendedAutomaticUnitPositionError(
    "Shovel not extended, automatic unit position error"
  ),
  ErrorRegister.PROCESS_TIMEOUT: CytomatProcessTimeoutError("Process timeout"),
  ErrorRegister.AUTOMATIC_LIFT_DOOR_NOT_OPEN: CytomatAutomaticLiftDoorNotOpenError(
    "Automatic lift door not open"
  ),
  ErrorRegister.AUTOMATIC_LIFT_DOOR_NOT_CLOSED: CytomatAutomaticLiftDoorNotClosedError(
    "Automatic lift door not closed"
  ),
  ErrorRegister.SHOVEL_NOT_RETRACTED: CytomatShovelNotRetractedError("Shovel not retracted"),
  ErrorRegister.STEPPER_MOTOR_CONTROLLER_TEMPERATURE_TOO_HIGH: CytomatStepperMotorControllerTemperatureTooHighError(
    "Stepper motor controller temperature too high"
  ),
  ErrorRegister.OTHER_STEPPER_MOTOR_CONTROLLER_ERROR: CytomatOtherStepperMotorControllerError(
    "Other stepper motor controller error"
  ),
  ErrorRegister.TRANSFER_STATION_NOT_ROTATED: CytomatTransferStationNotRotatedError(
    "Transfer station not rotated"
  ),
  ErrorRegister.COMMUNICATION_WITH_HEATING_CONTROLLERS_AND_GAS_SUPPLY_DISTURBED: CytomatCommunicationWithHeatingControllersAndGasSupplyDisturbedError(
    "Communication with heating controllers and gas supply disturbed"
  ),
  ErrorRegister.FATAL_ERROR_OCCURRED_DURING_ERROR_ROUTINE: CytomatFatalErrorOccurredDuringErrorRoutineError(
    "Fatal error occurred during error routine"
  ),
}


# C10 command rejections (50132654 rev. E, table 76). Codes overlap older models
# with different meanings; reuse exception types only where the meaning matches.
c10_error_map: Dict[int, Exception] = {
  0x00: Exception("Cytomat info register 0x00: NO_ERROR"),
  0x01: CytomatBusyError("Cytomat info register 0x01: BUSY"),
  0x02: CytomatCommandUnknownError("Cytomat info register 0x02: UNKNOWN_COMMAND"),
  0x03: CytomatTelegramStructureError("Cytomat info register 0x03: TELEGRAM_STRUCTURE"),
  0x04: CytomatIncorrectParameterError("Cytomat info register 0x04: INCORRECT_PARAMETER"),
  0x05: CytomatUnknownLocationError("Cytomat info register 0x05: UNKNOWN_STORAGE_POSITION"),
  0x06: Exception("Cytomat info register 0x06: UNKNOWN_STACKER"),
  0x07: Exception("Cytomat info register 0x07: UNKNOWN_LEVEL"),
  0x08: Exception("Cytomat info register 0x08: NO_TRANSFER_PLATE_DETECTION"),
  0x09: Exception("Cytomat info register 0x09: CONTRACON_ACTIVE"),
  0x10: Exception("Cytomat info register 0x10: UNABLE_TO_PERFORM_COMMAND"),
  0x11: CytomatIncorrectHandlerPositionError(
    "Cytomat info register 0x11: INCORRECT_START_POSITION"
  ),
  0x12: CytomatShovelExtendedError("Cytomat info register 0x12: SHOVEL_EXTENDED"),
  0x13: Exception("Cytomat info register 0x13: BARCODE_READER_EXTERNAL"),
  0x14: Exception("Cytomat info register 0x14: NO_STACKER_PLATE_DETECTION"),
  0x15: Exception("Cytomat info register 0x15: NO_BARCODE_READER"),
  0x16: Exception("Cytomat info register 0x16: NO_BARCODE_OR_STACKER_DETECTION"),
  0x17: Exception("Cytomat info register 0x17: NO_BUZZER"),
  0x18: Exception("Cytomat info register 0x18: NO_FREE_STORAGE_POSITION"),
  0x19: Exception("Cytomat info register 0x19: LABWARE_ALREADY_AT_POSITION"),
  0x20: Exception("Cytomat info register 0x20: UNKNOWN_LABWARE_ID"),
  0x21: CytomatHandlerOccupiedError("Cytomat info register 0x21: HANDLER_OCCUPIED"),
  0x22: CytomatHandlerEmptyError("Cytomat info register 0x22: HANDLER_EMPTY"),
  0x23: Exception("Cytomat info register 0x23: WAIT_POSITION_DISABLED"),
  0x24: Exception("Cytomat info register 0x24: UNAVAILABLE_ON_CYTOMAT_2_LIN"),
  0x26: Exception("Cytomat info register 0x26: CONTRACON_MOTION_DISABLED"),
  0x27: Exception("Cytomat info register 0x27: UNAVAILABLE_FOR_BARCODE_READER"),
  0x28: Exception("Cytomat info register 0x28: STACKER_POSITION_OCCUPIED"),
  0x29: Exception("Cytomat info register 0x29: STACKER_POSITION_EMPTY"),
  0x30: Exception("Cytomat info register 0x30: NO_TRANSFER_STATION"),
  0x31: CytomatTransferStationEmptyError("Cytomat info register 0x31: TRANSFER_STATION_EMPTY"),
  0x32: CytomatTransferStationOccupiedError(
    "Cytomat info register 0x32: TRANSFER_STATION_OCCUPIED"
  ),
  0x33: CytomatTransferStationPositionError(
    "Cytomat info register 0x33: TRANSFER_STATION_NOT_POSITIONED"
  ),
  0x34: Exception("Cytomat info register 0x34: TRANSFER_STATION_ALREADY_POSITIONED"),
  0x35: Exception("Cytomat info register 0x35: NO_TURNABLE_TRANSFER_STATION"),
  0x36: Exception("Cytomat info register 0x36: NO_SWAP_STATION"),
  0x37: Exception("Cytomat info register 0x37: NO_DC_TRANSFER_STATION"),
  0x38: Exception("Cytomat info register 0x38: NO_SMD_TRANSFER_STATION"),
  0x39: Exception("Cytomat info register 0x39: INVENTORY_INVALID"),
  0x40: Exception("Cytomat info register 0x40: DOOR_OPEN"),
  0x41: Exception("Cytomat info register 0x41: NO_GATE"),
  0x42: CytomatLiftDoorNotOpenError("Cytomat info register 0x42: GATE_NOT_OPEN"),
  0x43: Exception("Cytomat info register 0x43: NO_BARCODE_OR_STACKER_SENSOR"),
  0x44: Exception("Cytomat info register 0x44: GATE_ALREADY_POSITIONED"),
  0x45: Exception("Cytomat info register 0x45: NO_CONTRACON_MOTION"),
  0x46: Exception("Cytomat info register 0x46: NO_INVENTORY_SCAN"),
  0x47: Exception("Cytomat info register 0x47: NOT_CLOCK_MASTER"),
  0x48: CytomatUnauthorizedAccessError("Cytomat info register 0x48: INCORRECT_PASSWORD"),
  0x49: Exception("Cytomat info register 0x49: PASSWORD_NOT_SET"),
  0x50: Exception("Cytomat info register 0x50: MOTOR_PARAMETER_READ"),
  0x51: Exception("Cytomat info register 0x51: MOTOR_PARAMETER_WRITE"),
  0x52: Exception("Cytomat info register 0x52: MOTOR_STATUS_READ"),
  0x53: CytomatMemoryAccessError("Cytomat info register 0x53: MEMORY_ACCESS"),
  0x54: Exception("Cytomat info register 0x54: CLOCK_ACCESS"),
  0x55: Exception("Cytomat info register 0x55: INCUBATOR_PARAMETER_ACCESS"),
  0x56: Exception("Cytomat info register 0x56: NO_INCUBATOR"),
  0x57: Exception("Cytomat info register 0x57: MOTOR_RESET"),
  0x58: Exception("Cytomat info register 0x58: AGITATION_PARAMETERS_NOT_SET"),
  0x59: Exception("Cytomat info register 0x59: NO_AGITATION_ACTIVE"),
  0x60: Exception("Cytomat info register 0x60: NO_AGITATION_OPTION"),
  0x61: Exception("Cytomat info register 0x61: NO_TOWER_SHAKER_ACTIVE"),
  0x62: Exception("Cytomat info register 0x62: AGITATION_ACTIVE"),
  0x63: Exception("Cytomat info register 0x63: NO_TOWER_SHAKER_OPTION"),
  0x64: Exception("Cytomat info register 0x64: TOWER_SHAKER_NOT_INITIALIZED"),
  0x65: Exception("Cytomat info register 0x65: SHAKER_1_NOT_SHAKING"),
  0x66: Exception("Cytomat info register 0x66: SHAKER_1_ALREADY_SHAKING"),
  0x67: Exception("Cytomat info register 0x67: SHAKER_2_NOT_SHAKING"),
  0x68: Exception("Cytomat info register 0x68: SHAKER_2_ALREADY_SHAKING"),
  0x69: Exception("Cytomat info register 0x69: TOWER_SHAKER_NOT_SHAKING"),
  0x70: Exception("Cytomat info register 0x70: TOWER_SHAKER_ALREADY_SHAKING"),
  0x71: Exception("Cytomat info register 0x71: SHAKER_1_NOT_ACTIVE"),
  0x72: Exception("Cytomat info register 0x72: SHAKER_2_NOT_ACTIVE"),
  0x75: Exception("Cytomat info register 0x75: UNAVAILABLE_ON_CYTOMAT_5_10"),
  0x87: Exception("Cytomat info register 0x87: MISSING_CARRIAGE_RETURN"),
  0x88: Exception("Cytomat info register 0x88: MISSING_PARAMETER_SPACE"),
  0x89: Exception("Cytomat info register 0x89: TELEGRAM_PARAMETERS"),
  0x99: Exception("Cytomat info register 0x99: SYNTAX_CHECK_MODE"),
}


# The first seven mechanical faults have the same meaning on C10.
c10_error_register_map: Dict[C10ErrorRegister, Exception] = {
  C10ErrorRegister.PLATE_NOT_LOADED_ON_HANDLER: error_register_map[
    ErrorRegister.NO_MTP_LOADED_ON_HANDLER_SHOVEL
  ],
  C10ErrorRegister.PLATE_NOT_UNLOADED_FROM_HANDLER: error_register_map[
    ErrorRegister.NO_MTP_UNLOADED_FROM_HANDLER_SHOVEL
  ],
  C10ErrorRegister.SHOVEL_NOT_EXTENDED: error_register_map[
    ErrorRegister.SHOVEL_NOT_EXTENDED_AUTOMATIC_UNIT_POSITION_ERROR
  ],
  C10ErrorRegister.PROCESS_TIMEOUT: error_register_map[ErrorRegister.PROCESS_TIMEOUT],
  C10ErrorRegister.GATE_NOT_OPENED: error_register_map[ErrorRegister.AUTOMATIC_LIFT_DOOR_NOT_OPEN],
  C10ErrorRegister.GATE_NOT_CLOSED: error_register_map[
    ErrorRegister.AUTOMATIC_LIFT_DOOR_NOT_CLOSED
  ],
  C10ErrorRegister.SHOVEL_NOT_RETRACTED: error_register_map[ErrorRegister.SHOVEL_NOT_RETRACTED],
}
