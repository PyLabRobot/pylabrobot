def hex_to_binary(hex_str: str) -> str:
  """
  >>> hex_to_binary('01')
  '00000001'
  """
  return bin(int(hex_str, base=16))[2:].zfill(8)


def hex_to_base_twelve(hex_str: str) -> str:
  return bin(int(hex_str, base=12))[2:].zfill(15)


def validate_storage_location_number(storage_location_number: str, width: int = 3):
  """Check that a storage location number is an integer written with `width` digits.

  Args:
    storage_location_number: The location number as sent to the firmware, e.g. "001".
    width: The number of digits the model's firmware expects.

  Raises:
    ValueError: If the number is not an integer or does not have `width` digits.
  """
  try:
    int(storage_location_number)
  except ValueError as exc:
    raise ValueError("Storage location number must be an integer.") from exc
  if len(storage_location_number) != width:
    raise ValueError(f"Storage location number must be a {width}-digit number.")
