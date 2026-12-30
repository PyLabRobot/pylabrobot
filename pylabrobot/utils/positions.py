import re
from string import ascii_uppercase as LETTERS
from typing import Tuple

_POSITION = re.compile(r"([A-Z]{1,2})([0-9]+)")


def _get_letters(index: int) -> str:
  """The letters of a 0-based index: A to Z, then AA, AB and on, as plates with more rows use."""
  if index < 26:
    return LETTERS[index]
  return LETTERS[index // 26 - 1] + LETTERS[index % 26]


def _split_position(position: str) -> Tuple[int, int]:
  """The 0-based letter index and the number of a position such as "B3" or "AF48".

  Raises:
    ValueError: If the position is not one or two capital letters followed by a number.
  """
  match = _POSITION.fullmatch(position)
  if match is None:
    raise ValueError(f"Invalid position: {position}")
  letters = match.group(1)
  index = LETTERS.index(letters[-1])
  if len(letters) == 2:
    index += (LETTERS.index(letters[0]) + 1) * 26
  return index, int(match.group(2))


def expand_string_range(range_str: str) -> list:
  """Turns a range string into a list of position strings. Horizontal, vertical, or grids.

  Args:
    range_str: A string showing a range, like "A1:C3".

  Returns:
    A list of position identifier strings.
  """
  if ":" not in range_str:
    raise ValueError(f"Invalid range: {range_str}")

  start, end = range_str.split(":")
  start_col, start_row = _split_position(start)
  end_col, end_row = _split_position(end)
  row_range = (
    range(start_row, end_row + 1) if start_row < end_row else range(start_row, end_row - 1, -1)
  )
  col_range = (
    range(start_col, end_col + 1) if start_col < end_col else range(start_col, end_col - 1, -1)
  )
  return [f"{_get_letters(col)}{row}" for col in col_range for row in row_range]
