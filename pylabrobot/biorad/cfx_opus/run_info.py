"""Run information of the CFX Opus: the ``RunInfo.xml`` file in its run folder.

The file is a table of keys and values about the run the folder is of, one ``KeyValuePairs`` row
each, without an XML declaration::

  <RunInfo>
    <KeyValuePairs>
      <Key>DataFile</Key>
      <Value>20261114_181325_123BR45678_QPCR.zpcr</Value>
    </KeyValuePairs>
    <KeyValuePairs>
      <Key>BaseName</Key>
      <Value />
    </KeyValuePairs>
  </RunInfo>

``DataFile`` is the name the instrument gives the run's data file: its local time when the run
started, its serial number and the protocol name. Each start of a run replaces the run folder and
gives a new name, so the name tells one run's files from another's.
"""

import xml.etree.ElementTree as ElementTree

from .link import CFXOpusError

_DATA_FILE = "DataFile"


def parse_run_identity(data: bytes) -> str:
  """The name the instrument gave a run, from the bytes of its ``RunInfo.xml``.

  Raises:
    CFXOpusError: if the file is not the table of keys and values, or names no data file.
  """
  try:
    root = ElementTree.fromstring(data)
  except ElementTree.ParseError as error:
    raise CFXOpusError(f"the run information is not well-formed XML: {error}") from error
  names = [
    (row.findtext("Value") or "").strip()
    for row in root.iter("KeyValuePairs")
    if row.findtext("Key") == _DATA_FILE
  ]
  if len(names) != 1:
    raise CFXOpusError(f"the run information has {len(names)} {_DATA_FILE} rows, not one")
  if not names[0]:
    raise CFXOpusError("the run information names no data file")
  return names[0]
