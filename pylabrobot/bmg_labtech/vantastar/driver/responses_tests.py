"""Tests for the VANTAstar reply parsers, on replies of the reader and the values Voyager exported
for the same reads."""

import gzip
import json
import os
import unittest
from typing import Any, Dict

from pylabrobot.bmg_labtech.protocol.responses import (
  is_measurement_page,
  parse_gain_data,
  parse_mw_block_data,
  parse_run_time,
  parse_well_list,
  parse_z_profile,
  split_reply,
)
from pylabrobot.bmg_labtech.vantastar.driver.responses import (
  compute_optical_densities,
  compute_spectrum_optical_densities,
  parse_confirmation,
  parse_measurement_data,
)


def load_flows() -> Dict[str, Any]:
  """Reads as the reader answered them, keyed by read: ``run`` (the RUN payload), ``status`` and
  ``run_reply`` (the replies to STATUS and RUN), ``block_status`` (the MwBlockData replies in turn,
  repeats dropped), ``values`` (each data request and its reply, in turn), and what Voyager
  exported for the read (``voyager_optical_densities`` or ``voyager_counts``).

  The reads (photocatalyst plate, Ir complex in A1, A6, A12, Ru complex in H1, H6, H12):
  absorbance_spectrum (220-1000 nm, 1 nm steps, the six wells), absorbance_kinetic (450 nm, 6 cycles
  10 s apart, A1, A6, A12), emission_spectrum (excitation 450/16, emission 500-700 nm at 30 nm
  bandwidth, H1, H6, H12) and absorbance_three_wavelengths (300, 450 and 600 nm, every well).
  """
  path = os.path.join(os.path.dirname(__file__), "test_data", "measurement_flows.json.gz")
  with gzip.open(path, "rt", encoding="utf-8") as f:
    flows: Dict[str, Any] = json.load(f)
  return flows


# STATUS replies: a reader not yet initialized (firmware 1.11), INIT running, the incubator at 30 C,
# and the reply right after a temperature command.
STATUS_NOT_INITIALIZED = bytes.fromhex("01150000000005c900000000000900ff00ff010100004f0000")
STATUS_INIT_RUNNING = bytes.fromhex("012500040000050100000000000901010102010400004f0000")
STATUS_HEATING = bytes.fromhex("0105040600000500000000000009012d013201310000520000")
STATUS_AFTER_INCUBATOR_COMMAND = bytes.fromhex("010504060000050000000000000900000000000007004f0000")

# The first and the last data page of a 96-well absorbance read at 600 nm, 22 flashes.
ABSORBANCE_FIRST_PAGE = bytes.fromhex(
  "022504260000010a0000018800000004001dffe201022003000100600100010001000800000001000100000000010400"
  "4f0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
  "0000892f830003ff2b0041e6fe0003ffd6001ed3140003fa9300005aa900000000"
)
ABSORBANCE_LAST_PAGE = bytes.fromhex(
  "022516260000010a0000018800000188001dffe201022003000100600100010001000800000001000100000000010400"
  "4f00620c270061f2ae006312a400631c5f00620f9e005fafa20063e61000611efc0060b7e300601dde0061f0d200608c"
  "f80063fa1f006332850063005c006486370063b4ae00647ab00064b7a000629de10060dc5b006381f8006269440061f8"
  "9b00645cd100683f530064527d006476810068a09900629a3b00633910006713a20062397a0063115c00656982006361"
  "f80064cc8800653dfe00629c2a006299350062665500625fa1006197af0060afb800617e2f0061ed1e00612b4e00637c"
  "240063fac700634f6c0063002b00628b460062a5ff005f239700629dca0061355a005fdecd0061a24100619f39006221"
  "d70062ab8a00673e16005fc1e900642b910065f0db005dd316006108ec00671b71006206740063a0ad0065e088005fdb"
  "810062ccc1006298ad006259240063fb98006386d30062a4ec0061574900639ea7006253d10062f7ba006432bf006303"
  "700061953e0066e8c50061c12c005fae3500656d2e0064072c00649b9f005c849700671b790063435c0062d7c60060c2"
  "bd0037325800376c060037f5af00377624003749cb0036304c003793a60036da5800370bdb0036b6bf0037417a003715"
  "b20037f50200379c8a0037142f003810850037c22d00380a0500381a280037141b0036a59a00376ec20037341a0036a8"
  "f5003838380038a52600384f3c003846500038ef490037b28300379ccb0038a65900373eda0037100900387524003795"
  "ac00388cf400381c6200374d840037a3340037bd540037bb3e0036ef270036c5b300371fe40037aa42003763e7003781"
  "7f0037b02d0037dc330037f7010037b4df0037b9d300362fbe0037480200372e070037111000379e130037aea1003779"
  "ea0037881f00394b9900360c430038501500383a870035215f0037162f0038860300375abf0037ccdb0038a39b003697"
  "d20037baee0037667d003743540038232d0037e8760037e2fe0036badc0038020a0037dfad0037483600380da9003806"
  "9400381afa0038d64200366a0900370fac0038314b0037e1bd0037f34c0035d6a9003874ce0037d7d00037b8100036d6"
  "55001a8dfb001ab978001aef5c001ac008001aa444001a256c001ab023001a6bbe001a9bd1001a64a4001a9d26001a92"
  "00001af7cd001ac373001a9adb001af8a8001ae308001af898001b0495001a849b001a4cca001ab345001a91eb001a5d"
  "87001b17f1001b1cd1001b2041001b0f81001b4869001ae59d001adc32001b2d7a001a9856001a81b2001b1e5d001ac4"
  "9c001b44a7001aff12001ab9ae001ae2cc001af0b7001af18f001a8275001a6c68001a8dde001ad225001ab82d001ab1"
  "20001ad579001af20f001b0dbf001ad46f001ae544001a375e001aaf23001a9ee0001aa286001aee7d001ae757001ac7"
  "1d001acf92001b8ef9001a100e001b200e001b03730019b458001a9a3a001b11bc001ab623001ae351001b43a5001a5e"
  "34001ad253001ab915001ab08c001b2278001aef63001af419001a7184001b0ae3001afecc001aa915001b08c0001b17"
  "83001b25cb001b5952001a3649001aa4af001b0f8c001aee4f001af2f5001a1234001b231b001aeec8001ae709001a7a"
  "b600005ab000005aa300005a8100005a3b00005a4300005a2e00005a2f00005a1300005a02000059d1000059c6000059"
  "d4000059ab0000597a0000596f0000599c0000599600005987000059aa00005986000059ae000059bc000059ba000059"
  "9b000059890000596c0000598b0000596e00005954000059b10000595700005967000059580000592800005955000059"
  "4b000059580000594f0000594200005950000059510000599a00005931000059750000593d000059410000594d000059"
  "50000059510000598f0000595b000059560000594000005976000059630000596200005952000059640000594f000059"
  "480000594a0000597a00005969000059820000594b0000595f0000596c00005944000059580000597d0000597a000059"
  "47000059590000593a00005957000059710000595c0000598900005950000059730000598b000059480000595b000059"
  "69000059a10000596800005980000059600000595f000059380000597400005974000059480000595e00005974000059"
  "4300892f830003ff2b0041e6fe0003ffd6001ed3140003fa9300005aa900000000"
)

# Voyager's optical densities for that read, row by row.
VOYAGER_OD600 = [
  0.146,
  0.146,
  0.141,
  0.139,
  0.144,
  0.154,
  0.135,
  0.147,
  0.149,
  0.150,
  0.142,
  0.149,
  0.133,
  0.135,
  0.136,
  0.130,
  0.133,
  0.130,
  0.129,
  0.138,
  0.146,
  0.135,
  0.140,
  0.141,
  0.130,
  0.113,
  0.131,
  0.129,
  0.111,
  0.139,
  0.134,
  0.118,
  0.139,
  0.134,
  0.125,
  0.133,
  0.128,
  0.125,
  0.137,
  0.137,
  0.138,
  0.139,
  0.141,
  0.146,
  0.141,
  0.140,
  0.143,
  0.133,
  0.131,
  0.135,
  0.135,
  0.137,
  0.136,
  0.153,
  0.137,
  0.143,
  0.149,
  0.142,
  0.141,
  0.139,
  0.137,
  0.118,
  0.150,
  0.131,
  0.122,
  0.159,
  0.144,
  0.117,
  0.140,
  0.133,
  0.124,
  0.149,
  0.136,
  0.137,
  0.138,
  0.132,
  0.133,
  0.138,
  0.143,
  0.133,
  0.139,
  0.135,
  0.130,
  0.136,
  0.143,
  0.119,
  0.142,
  0.150,
  0.125,
  0.130,
  0.129,
  0.165,
  0.117,
  0.134,
  0.137,
  0.145,
]

# The last data page of a 96-well fluorescence read: excitation 365/8, emission 400/10, gain 500.
FLUORESCENCE_LAST_PAGE = bytes.fromhex(
  "022506260000010800000060000000600003f7a001010001006001000100010000000000010001000000000107004f00"
  "00001800000016000000180000001a00000018000000190000001a000000160000001700000018000000170000001700"
  "00001800000016000000180000001700000019000000170000001a000000170000001500000017000000160000001800"
  "000015000000150000001900000018000000190000001a0000001a000000170000001500000018000000140000001b00"
  "00001b00000018000000170000001c00000017000000190000001b00000019000000160000001b0000001a0000001600"
  "0000190000001a0000001a000000180000001b00000019000000210000001a0000001b0000001b0000001a0000001b00"
  "000019000000170000001a0000001c0000001800000019000000190000001b000000190000001b0000001c0000001900"
  "00001c00000018000000190000001a00000018000000190000001a000000190000001b00000018000000190000001c00"
  "0000180000001900000019000000180000001900000019000000170000001a000000190000001a0000001b0000001b"
)

# Voyager's counts for row A of that read.
VOYAGER_FLUORESCENCE_ROW_A = [24, 22, 24, 26, 24, 25, 26, 22, 23, 24, 23, 23]

# A page of the focus scan of a gain and focus adjustment.
FOCUS_SCAN_PAGE = bytes.fromhex(
  "022502260000020800000008000000080003f7a001010001000801000100010000000000010001000005640108000000"
  "000f3400000e8900000eea00000dd200000d8d00000e5800000fb700001062"
)

# The reply to a gain and focus adjustment on A1-H1; Voyager showed gain 2904 at 3.0 mm.
GAIN_DATA = bytes.fromhex(
  "052522260000000b5800036b4421aa01080045012c0000478a0000064000000b340000062c00000a390000061800000b"
  "740000060400000966000005f0000009d4000005dc00000b39000005c800000a81000005b400000d45000005a000000b"
  "890000058c00000c0c0000057800000b340000056400000cf30000055000000e4f0000053c00000db40000052800000a"
  "b90000051400000eb10000050000000c27000004ec00000cab000004d800000bfc000004c400000ca8000004b000000e"
  "e80000049c00000dc40000048800000e8d0000047400000f7b0000046000000e6d0000044c000010c300000438000012"
  "7600000424000010b500000410000012ca000003fc00000f3c000003e800000f7d000003d400001204000003c0000011"
  "c8000003ac000012b5000003980000145100000384000012c000000370000014d70000035c000015fc00000348000015"
  "62000003340000165100000320000018110000030c000015e5000002f800001ada000002e400001be0000002d000001a"
  "31000002bc00001c31000002a8000020e90000029400001e690000028000001d920000026c0000250700000258000026"
  "490000024400002a190000023000002dc70000021c00002da4000002080000290b000001f4000033b9000001e0000030"
  "76000001cc00003454000001b800003d3a000001a400003ce60000019000003f240000017c000045fd0000016800003e"
  "9000000154000046be00000140000045810000012c000045c300000118000046770000010400004d3c000000f0000042"
  "89"
)
# The reply to a gain adjustment alone on A1 (target 90 %, focal height 4.5 mm): gain 719.
GAIN_DATA_GAIN = bytes.fromhex("0525202600000002cf00038ddf22fe01010000")
# The replies to the gain and focus on A1 at a 10 % target, and to the focus alone on the six wells
# (master_tests.GAIN_PLATE_GAIN_AND_FOCUS and GAIN_PLATE_FOCUS): 70 points each, from 16.0 mm down
# to 2.2 mm.
GAIN_DATA_GAIN_AND_FOCUS = bytes.fromhex(
  "052520260000000258000063cd03d60101004602710000279b00000640000002f30000062c0000033100000618000003"
  "24000006040000034b000005f000000378000005dc0000038c000005c8000003e2000005b4000003d0000005a0000004"
  "080000058c00000435000005780000047b000005640000046200000550000004f50000053c0000050300000528000005"
  "76000005140000059c0000050000000600000004ec000005fc000004d8000006aa000004c4000006db000004b0000007"
  "490000049c000007ea000004880000083800000474000008e200000460000009000000044c00000a3e0000043800000a"
  "6c0000042400000c290000041000000cab000003fc00000e2f000003e800000ed2000003d400000fe1000003c0000010"
  "e3000003ac0000128000000398000014a500000384000015a700000370000017f30000035c000017f80000034800001b"
  "870000033400001c780000032000001f850000030c00002033000002f80000218a000002e40000228d000002d0000025"
  "37000002bc000025d1000002a80000268f000002940000281f00000280000027130000026c0000280500000258000027"
  "dd000002440000271700000230000025100000021c0000255800000208000023d2000001f400002317000001e0000022"
  "16000001cc00001ffa000001b800001f29000001a400001dd10000019000001cc80000017c00001abb00000168000019"
  "d3000001540000175b00000140000016690000012c000014d40000011800001381000001040000116f000000f0000010"
  "85000000dc00000fa8"
)
GAIN_DATA_FOCUS = bytes.fromhex(
  "0525222600000000000000000000000c010046028200002a7100000640000003330000062c0000037b00000618000003"
  "b0000006040000038b000005f0000003f9000005dc000003e9000005c8000004ad000005b40000043d000005a0000005"
  "050000058c000004ad000005780000056d0000056400000530000005500000059e0000053c0000056900000528000006"
  "6d00000514000006420000050000000735000004ec0000070d000004d8000007fc000004c4000007e7000004b0000008"
  "ea0000049c0000094c00000488000009670000047400000ac40000046000000acf0000044c00000ca80000043800000c"
  "880000042400000f090000041000000eb7000003fc00001136000003e8000011fb000003d40000144d000003c0000016"
  "47000003ac000017d600000398000019dd0000038400001a5b0000037000001cf70000035c00001cb600000348000020"
  "800000033400001ebd000003200000229d0000030c00002239000002f8000024b1000002e4000024ea000002d0000027"
  "be000002bc0000273e000002a8000027f40000029400002bc60000028000002af70000026c00002b910000025800002a"
  "42000002440000284200000230000024ca0000021c00002547000002080000231d000001f4000021b1000001e000001f"
  "1a000001cc00001f95000001b800001da2000001a400001e310000019000001c7f0000017c00001a6d00000168000018"
  "f200000154000017f800000140000017270000012c000014de00000118000013ba0000010400001022000000f000000f"
  "b8000000dc00000e6a"
)

# The well list of an absorbance spectrum of A1, A6, A12, H1, H6 and H12, and its block status as
# the read starts and once the block is stored.
WELL_LIST_SPECTRUM = bytes.fromhex(
  "1d25042600000c0800000000074b000001b300050006010106010c010c0806080108"
)
MW_BLOCK_SPECTRUM_STARTED = bytes.fromhex(
  "2a250426000000000001000018800205050000125a040000000603000000010100000001000000000105050000000604"
  "00000006030000000101000000010000000001062000000000000100000000"
)
MW_BLOCK_SPECTRUM_STORED = bytes.fromhex(
  "2a251726000000000001000018800205050000125a040000000603000000010100000001000000000105050000000604"
  "00000006030000000101000000010000000001062000010000000000000000"
)


class SplitReplyTests(unittest.TestCase):
  """Splitting a reply into its header's first byte, its status flag bytes and its payload."""

  def test_header_counts_its_first_byte(self):
    """The header length in the first byte counts that byte: a 5-byte header leaves 4 status bytes
    before the payload."""
    first, status_bytes, payload = split_reply(STATUS_INIT_RUNNING)
    self.assertEqual(first, 0x25)
    self.assertEqual(status_bytes, bytes.fromhex("00040000"))
    self.assertEqual(payload[0], 5)

  def test_short_reply_raises(self):
    """A reply shorter than its header is refused."""
    with self.assertRaises(ValueError):
      split_reply(bytes.fromhex("0105"))


class ConfirmationTests(unittest.TestCase):
  """Parsing ConfirmationResponse replies: their codes and incubator temperatures."""

  def test_not_initialized_quit_code(self):
    """A reader not yet initialized refuses STATUS with quit code 201."""
    self.assertEqual(parse_confirmation(STATUS_NOT_INITIALIZED).codes, (201, 0, 0, 0, 0))

  def test_busy_code_is_the_running_command(self):
    """While INIT runs, the first code is INIT's command id."""
    self.assertEqual(parse_confirmation(STATUS_INIT_RUNNING).codes, (1, 0, 0, 0, 0))

  def test_incubator_temperatures(self):
    """A reply while heating carries the three incubator temperatures."""
    self.assertEqual(parse_confirmation(STATUS_HEATING).temperatures, (30.1, 30.6, 30.5))

  def test_zero_temperatures_are_none(self):
    """The zero temperatures of the reply right after a temperature command are None."""
    self.assertIsNone(parse_confirmation(STATUS_AFTER_INCUBATOR_COMMAND).temperatures)

  def test_other_reply_raises(self):
    """A reply other than a ConfirmationResponse is refused."""
    with self.assertRaises(ValueError):
      parse_confirmation(GAIN_DATA)


class AbsorbanceDataTests(unittest.TestCase):
  """Parsing the data pages of a 96-well absorbance read at 600 nm, and its optical densities."""

  def test_block_layout(self):
    """The last page holds the whole block: 392 values for 96 wells, with 8 calibration values and
    the temperature."""
    data = parse_measurement_data(ABSORBANCE_LAST_PAGE)
    self.assertEqual(data.total_values, 392)
    self.assertTrue(data.complete)
    self.assertEqual(data.chromatics, (3, 1))
    self.assertEqual(data.wells, 96)
    self.assertEqual(data.temperature, 26.0)
    self.assertEqual(len(data.calibration), 8)

  def test_first_page_is_incomplete(self):
    """The first page holds 4 valid values and is incomplete."""
    data = parse_measurement_data(ABSORBANCE_FIRST_PAGE)
    self.assertEqual(data.valid_values, 4)
    self.assertFalse(data.complete)

  def test_optical_densities_match_voyager(self):
    """The optical densities, rounded to 3 decimals, equal Voyager's."""
    densities = compute_optical_densities(parse_measurement_data(ABSORBANCE_LAST_PAGE))
    self.assertEqual([round(d, 3) for d in densities], VOYAGER_OD600)


class FluorescenceDataTests(unittest.TestCase):
  """Parsing the data page of a 96-well fluorescence read, and telling measurement pages from focus
  scan pages."""

  def test_counts_match_voyager(self):
    """The page holds one chromatic for 96 wells; row A's counts equal Voyager's, and it carries the
    temperature and the overflow value."""
    data = parse_measurement_data(FLUORESCENCE_LAST_PAGE)
    self.assertEqual(data.chromatics, (1,))
    self.assertEqual(data.wells, 96)
    self.assertEqual(data.group(0)[:12], VOYAGER_FLUORESCENCE_ROW_A)
    self.assertEqual(data.temperature, 26.3)
    self.assertEqual(data.overflow, 260000)

  def test_focus_scan_page_is_not_a_measurement_page(self):
    """A focus scan page is not a measurement page, and parsing it as one raises ValueError."""
    self.assertTrue(is_measurement_page(FLUORESCENCE_LAST_PAGE))
    self.assertFalse(is_measurement_page(FOCUS_SCAN_PAGE))
    with self.assertRaises(ValueError):
      parse_measurement_data(FOCUS_SCAN_PAGE)

  def test_absorbance_needs_a_reference_channel(self):
    """Optical densities of a fluorescence page, which has no reference channel, are refused."""
    with self.assertRaises(ValueError):
      compute_optical_densities(parse_measurement_data(FLUORESCENCE_LAST_PAGE))


class GainDataTests(unittest.TestCase):
  """Parsing the reply to a gain or gain and focus adjustment."""

  def test_gain_and_focal_height(self):
    """A gain and focus adjustment's reply gives the gain and focal height Voyager showed: 2904 at
    3.0 mm."""
    result = parse_gain_data(GAIN_DATA)
    self.assertEqual(result.gain, 2904)
    self.assertEqual(result.focal_height, 3.0)

  def test_well(self):
    """The reply names the well the reader fitted the gain on: H1 of the reference wells A1-H1, A1
    when it is the only one; with the focus alone on the six wells, A12."""
    self.assertEqual(parse_gain_data(GAIN_DATA).well, "H1")
    self.assertEqual(parse_gain_data(GAIN_DATA_GAIN).well, "A1")
    self.assertEqual(parse_gain_data(GAIN_DATA_GAIN_AND_FOCUS).well, "A1")
    self.assertEqual(parse_gain_data(GAIN_DATA_FOCUS).well, "A12")

  def test_gain_alone_has_no_focal_height(self):
    """A gain adjustment's reply gives the gain and no focal height."""
    result = parse_gain_data(GAIN_DATA_GAIN)
    self.assertEqual(result.gain, 719)
    self.assertIsNone(result.focal_height)


class ZProfileDataTests(unittest.TestCase):
  """Parsing the focus curve of the reply to a gain and focus adjustment."""

  def test_gain_and_focus(self):
    """The reply to the gain and focus on A1 gives the gain, its counts and percent, the well, the
    peak and the 70 points from 16.0 mm down to 2.2 mm in 0.2 mm steps."""
    data = parse_z_profile(GAIN_DATA_GAIN_AND_FOCUS)
    self.assertEqual((data.gain, data.counts, data.percent), (600, 25549, 9.82))
    self.assertEqual((data.column, data.row), (1, 1))
    self.assertEqual((data.peak_focal_height, data.average_signal), (6.25, 10139))
    self.assertEqual(len(data.z_profile), 70)
    self.assertEqual((data.z_profile[0], data.z_profile[-1]), ((16.0, 755), (2.2, 4008)))
    heights = [height for height, _ in data.z_profile]
    self.assertEqual(heights, [round(16.0 - 0.2 * i, 1) for i in range(70)])

  def test_focus_alone(self):
    """The reply to the focus alone gives the curve, the well it names and no gain."""
    data = parse_z_profile(GAIN_DATA_FOCUS)
    self.assertEqual((data.gain, data.counts, data.percent), (0, 0, 0.0))
    self.assertEqual((data.column, data.row), (12, 1))
    self.assertEqual((data.peak_focal_height, len(data.z_profile)), (6.42, 70))

  def test_average_signal_at_a_point(self):
    """With the peak on a point (3.0 mm), the average signal is the average of the five points
    around it."""
    data = parse_z_profile(GAIN_DATA)
    index = [height for height, _ in data.z_profile].index(data.peak_focal_height)
    five = [counts for _, counts in data.z_profile[index - 2 : index + 3]]
    self.assertEqual(data.average_signal, sum(five) // 5)

  def test_gain_alone_has_no_focus_curve(self):
    """A gain adjustment's reply holds no focus curve."""
    with self.assertRaises(ValueError):
      parse_z_profile(GAIN_DATA_GAIN)

  def test_cut_short(self):
    """A reply cut within its points is refused."""
    with self.assertRaises(ValueError):
      parse_z_profile(GAIN_DATA_GAIN_AND_FOCUS[:-8])


# The reader's replies to time estimates (RUN with CalcTimeOnly) for a 96-well read at 450 nm, and for
# the same read as 2 cycles 200 s apart; the reads took 91 s and are estimated at 95 s and 295 s.
TIME_DATA_96_WELLS = bytes.fromhex(
  "03050426000001000011c10000018c0111300000005f0001010000000000000003000000580001000000030000000041"
)
TIME_DATA_KINETIC = bytes.fromhex(
  "03050426000001000011c10000018c011130000001270001010000000000000003000000580002000000030000000041"
)


class TimeDataTests(unittest.TestCase):
  """Parsing the run time the reader expects from its reply to a RUN."""

  def test_run_time(self):
    """The replies give 95 s for the 96-well read and 295 s for its two cycles 200 s apart."""
    self.assertEqual(parse_run_time(TIME_DATA_96_WELLS), 95)
    self.assertEqual(parse_run_time(TIME_DATA_KINETIC), 295)

  def test_other_replies_are_refused(self):
    """A reply that is not a TimeDataResponse, or is truncated, raises ValueError."""
    with self.assertRaises(ValueError):
      parse_run_time(GAIN_DATA)
    with self.assertRaises(ValueError):
      parse_run_time(TIME_DATA_96_WELLS[:20])


class WellListTests(unittest.TestCase):
  """Parsing the well list of a read."""

  def test_wells_in_reading_order(self):
    """The wells come as 1-based (column, row) in reading order: A1, A6, A12, then H12, H6, H1."""
    self.assertEqual(
      parse_well_list(WELL_LIST_SPECTRUM), [(1, 1), (6, 1), (12, 1), (12, 8), (6, 8), (1, 8)]
    )

  def test_other_reply_raises(self):
    """A reply other than a well list is refused."""
    with self.assertRaises(ValueError):
      parse_well_list(GAIN_DATA)


class MwBlockTests(unittest.TestCase):
  """Parsing the data block status of an absorbance spectrum."""

  def test_started(self):
    """As the read starts: one block of 6272 values, 1568 of them calibration values, block 1 being
    measured, nothing stored, sent or saved."""
    status = parse_mw_block_data(MW_BLOCK_SPECTRUM_STARTED)
    self.assertEqual((status.required, status.size, status.calibration_values), (1, 6272, 1568))
    self.assertEqual((status.stored, status.sent, status.current, status.saved), (0, 0, 1, 0))

  def test_stored(self):
    """Once the block is stored: one block stored, none sent, none being measured."""
    status = parse_mw_block_data(MW_BLOCK_SPECTRUM_STORED)
    self.assertEqual((status.stored, status.sent, status.current, status.saved), (1, 0, 0, 0))


class AbsorbanceSpectrumDataTests(unittest.TestCase):
  """Parsing the recorded absorbance spectrum's pages, one per well, and its optical densities."""

  def setUp(self):
    """Parse the recorded absorbance spectrum's data pages and keep Voyager's optical densities for
    it."""
    flow = load_flows()["absorbance_spectrum"]
    self.voyager = flow["voyager_optical_densities"]
    self.pages = [
      parse_measurement_data(bytes.fromhex(reply))
      for request, reply in flow["values"]
      if request.startswith("0502")
    ]

  def test_one_block_per_well(self):
    """Each page holds one well, in reading order; the first also carries the calibration values."""
    first = self.pages[0]
    self.assertEqual(first.chromatics, (783, 1))  # 781 wavelengths and two reference wavelengths
    self.assertEqual((first.wells, first.well, first.total_values), (1, (1, 1), 2352))
    self.assertEqual([p.well for p in self.pages[1:]], [(6, 1), (12, 1), (12, 8), (6, 8), (1, 8)])
    self.assertEqual({p.total_values for p in self.pages[1:]}, {784})

  def test_optical_densities_match_voyager(self):
    """Each well's optical densities, rounded to 3 decimals, equal Voyager's."""
    # Voyager reports optical densities above 3.5 as 3.5.
    spectra = compute_spectrum_optical_densities(self.pages, 781)
    for page, spectrum in zip(self.pages, spectra):
      assert page.well is not None
      well = f"{chr(ord('A') + page.well[1] - 1)}{page.well[0]}"
      self.assertEqual([round(min(v, 3.5), 3) for v in spectrum], self.voyager[well])


if __name__ == "__main__":
  unittest.main()
