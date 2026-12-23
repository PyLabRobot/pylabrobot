.. currentmodule:: pylabrobot.ziath

pylabrobot.ziath package
========================

Ziath 2D rack scanners, controlled through the DataPaq remote-control server or, for the
Express, directly over its camera socket.

.. currentmodule:: pylabrobot.ziath.datapaq

.. autosummary::
  :toctree: _autosummary
  :nosignatures:
  :recursive:

    ZiathDataPaq
    ZiathDataPaqError
    RackGroup
    RackScanResult
    TubeScanEntry
    parse_text_scan

.. currentmodule:: pylabrobot.ziath.express

.. autosummary::
  :toctree: _autosummary
  :nosignatures:
  :recursive:

    ZiathExpress
    ZiathExpressError
    ExpressCalibration
    SensorCalibration
    PositionRead
    decode_rack
    fit_calibration
