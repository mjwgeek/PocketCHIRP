# Copyright 2026 PocketCHIRP contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# RB18 family layout and base driver: Jim Unroe, 2021 (radtel_t18.py).
"""Experimental Radioddity FS-T3 / PR-T3 CHIRP driver.

Protocol and channel layout checked against Radioddity T3 CPS v1.3
(2023-08-22), and the upstream Retevis RB18 driver in radtel_t18.
PR-T3 Bluetooth READ confirmed by user; physical WRITE and FS-T3
validation remain pending.
"""

import logging
import struct
import time

from chirp import chirp_common, directory, errors, memmap
from chirp.drivers import radtel_t18
from chirp.settings import (
    RadioSetting, RadioSettingGroup, RadioSettings,
    RadioSettingValueBoolean, RadioSettingValueInteger,
    RadioSettingValueList,
)

PC_COMMUNITY_REVISION = "2026.12.27.1"

LOG = logging.getLogger(__name__)

_ACK = b"\x06"
_MAGIC = b"\x02PROGRAL"
_EXIT = b"E"
_READ_SIZE = 16
_WRITE_SIZE = 8
_IMAGE_SIZE = 0x660
_CHANNELS = 99
_CHANNEL_END = 0x630
_EMPTY = b"\xff" * 16
_ERASED_FREQ = b"\xff" * 4
# P3107/F7 is used by the known-compatible RB18. The T3 CPS also
# writes a reversed P3013/F7 signature at 0x0652. Both are family IDs,
# not a reliable discriminator between the regional variants.
_IDENT_PREFIXES = (b"P3107\xf7", b"P3013\xf7")

# CPS channel flags, byte 12: bit 0 inverted busy lock, bit 2 narrow,
# bit 3 high power, bit 4 scan skip. Bit 7 is CPS "jump frequency";
# deliberately retain it and all other undocumented bits.
_EDITABLE_FLAGS = 0x1D

# name, label, address, mask, type, choices/limit. CPS reads 0x630
# and 0x640 and writes their first eight bytes using the W command.
# Leave emergency mode and side-key mapping alone until hardware-tested.
_SETTINGS = (
    ("voice", "Voice prompts", 0x630, 0x01, "bool", None),
    ("language", "Voice language", 0x631, 0x01, "list",
     ("English", "Chinese")),
    ("scan", "Scan", 0x632, 0x01, "bool", None),
    ("vox", "VOX", 0x633, 0x01, "bool", None),
    ("vox_level", "VOX sensitivity", 0x634, 0x07, "list",
     ("1", "2", "3", "4", "5")),
    ("lowvoltnotx", "Low voltage TX inhibit", 0x636, 0x01, "bool", None),
    ("highvoltnotx", "High voltage TX inhibit", 0x637, 0x01, "bool", None),
    ("beep", "Key beep", 0x640, 0x01, "bool", None),
    ("batterysaver", "Battery saver", 0x640, 0x02, "bool", None),
    ("squelch", "Squelch level", 0x641, 0xFF, "int", 9),
    ("timeout", "Transmit timeout", 0x643, 0xFF, "list",
     tuple(["Off"] + ["%d seconds" % (30 * i) for i in range(1, 11)])),
    ("tail", "Squelch tail elimination", 0x644, 0x01, "bool", None),
)
_SETTINGS_BY_NAME = {setting[0]: setting for setting in _SETTINGS}


def _read_exact(pipe, count, context):
    data = bytearray()
    while len(data) < count:
        fragment = pipe.read(count - len(data))
        if not fragment:
            break
        data.extend(fragment)
    if len(data) != count:
        raise errors.RadioError(
            "%s: expected %d bytes, received %d" %
            (context, count, len(data)))
    return bytes(data)


def _send(pipe, data):
    written = pipe.write(data)
    if isinstance(written, int) and written != len(data):
        raise errors.RadioError("Incomplete serial write")


def _expect_ack(pipe, context):
    response = _read_exact(pipe, 1, context)
    if response != _ACK:
        raise errors.RadioError("%s: unexpected response %s" %
                                (context, response.hex()))


def _enter(radio):
    pipe = radio.pipe
    pipe.baudrate = radio.BAUD_RATE
    pipe.bytesize = 8
    pipe.parity = "N"
    pipe.stopbits = 2
    pipe.timeout = 1.0
    if hasattr(pipe, "reset_input_buffer"):
        pipe.reset_input_buffer()
    _send(pipe, _MAGIC)
    _expect_ack(pipe, "Programming handshake")
    try:
        _send(pipe, b"\x02")
        ident = _read_exact(pipe, 8, "Radio identification")
        LOG.info("T3 radio identification: %s", ident.hex(" "))
        if not ident.startswith(_IDENT_PREFIXES):
            raise errors.RadioError(
                "Unrecognized T3-family identification: %s" % ident.hex())
        _send(pipe, _ACK)
        _expect_ack(pipe, "Identification acknowledgement")
    except Exception:
        _leave(radio, quiet=True)
        raise
    return ident


def _leave(radio, quiet=False):
    try:
        _send(radio.pipe, _EXIT)
    except Exception:
        if not quiet:
            raise
        LOG.warning("Unable to exit programming mode", exc_info=True)


def _read_block(pipe, addr):
    req = struct.pack(">cHB", b"R", addr, _READ_SIZE)
    _send(pipe, req)
    frame = _read_exact(pipe, 4 + _READ_SIZE, "Read 0x%04X" % addr)
    if frame[:4] != b"W" + req[1:]:
        raise errors.RadioError("Invalid read header at 0x%04X: %s" %
                                (addr, frame[:4].hex()))
    _send(pipe, _ACK)
    _expect_ack(pipe, "Read acknowledgement 0x%04X" % addr)
    return frame[4:]


def _write_block(pipe, addr, data):
    if len(data) != _WRITE_SIZE or addr % _WRITE_SIZE:
        raise errors.RadioError("Invalid T3 write block")
    if not (0 <= addr < _CHANNEL_END or addr in (0x630, 0x640)):
        raise errors.RadioError("Protected T3 address 0x%04X" % addr)
    _send(pipe, struct.pack(">cHB", b"W", addr, _WRITE_SIZE) + data)
    _expect_ack(pipe, "Write acknowledgement 0x%04X" % addr)


def _status(radio, label, cur, maximum):
    status = chirp_common.Status()
    status.msg = label
    status.cur = cur
    status.max = maximum
    radio.status_fn(status)


def _download(radio, label="Cloning from radio"):
    ident = _enter(radio)
    data = bytearray()
    try:
        for addr in range(0, _IMAGE_SIZE, _READ_SIZE):
            data.extend(_read_block(radio.pipe, addr))
            _status(radio, label, len(data), _IMAGE_SIZE)
    except Exception:
        _leave(radio, quiet=True)
        raise
    _leave(radio)
    return bytes(data), ident


def _bcd_decode(raw):
    result = 0
    for byte in reversed(raw):
        hi, lo = byte >> 4, byte & 15
        if hi > 9 or lo > 9:
            raise ValueError("Invalid packed BCD: %s" % raw.hex())
        result = result * 100 + hi * 10 + lo
    return result


def _bcd_encode(value, size):
    if not isinstance(value, int) or not 0 <= value < 100 ** size:
        raise ValueError("Value does not fit packed BCD")
    out = bytearray()
    for _ in range(size):
        value, digits = divmod(value, 100)
        out.append((digits // 10) * 16 + digits % 10)
    return bytes(out)


def _decode_tone(raw):
    if raw == b"\xff\xff" or raw[1] == 0:
        return "", None, None
    if raw[1] & 0x80:
        pol = "R" if raw[1] & 0x40 else "N"
        val = _bcd_decode(bytes((raw[0], raw[1] & 0x07)))
        return "DTCS", val, pol
    return "Tone", _bcd_decode(raw) / 10.0, None


def _encode_tone(mode, value, polarity):
    if not mode:
        return b"\xff\xff"
    if mode == "Tone":
        return _bcd_encode(round(float(value) * 10), 2)
    if mode == "DTCS":
        data = bytearray(_bcd_encode(value, 2))
        data[1] |= 0xC0 if polarity == "R" else 0x80
        return bytes(data)
    raise ValueError("Unsupported tone mode: %s" % mode)


def _blank(record):
    return record[:4] in (_ERASED_FREQ, b"\x00" * 4)


def _freq(raw):
    if raw in (_ERASED_FREQ, b"\x00" * 4):
        return 0
    return _bcd_decode(raw) * 10


def _tx_freq(mem):
    if mem.duplex == "off":
        return 0
    if mem.duplex == "split":
        return mem.offset
    if mem.duplex == "+":
        return mem.freq + mem.offset
    if mem.duplex == "-":
        return mem.freq - mem.offset
    return mem.freq


def _setting_value(raw, mask):
    return (raw & mask) >> ((mask & -mask).bit_length() - 1)


def _setting_replace(raw, mask, value):
    shift = (mask & -mask).bit_length() - 1
    return (raw & ~mask) | ((value << shift) & mask)


def _setting_valid(value, kind, spec):
    if kind == "bool":
        return value in (0, 1)
    if kind == "list":
        return 0 <= value < len(spec)
    return 0 <= value <= spec


def _merge_image(source, target):
    """Copy known editable fields, retaining undocumented target bytes.

    Erasing a populated record uses the CPS's all-FF representation.
    Do not write radio identity, password, service or calibration areas.
    """
    result = bytearray(target)
    for addr in range(0, _CHANNEL_END, 16):
        src = source[addr:addr + 16]
        dst = target[addr:addr + 16]
        if _blank(src):
            if not _blank(dst):
                result[addr:addr + 16] = _EMPTY
        elif _blank(dst):
            # New records use the CPS's initialization, not stray flags
            # or unknown trailing bytes from an erased target.
            result[addr:addr + 16] = (
                src[:12] + bytes((src[12] & _EDITABLE_FLAGS,)) +
                b"\xff" * 3)
        else:
            flags = (dst[12] & ~_EDITABLE_FLAGS) | (src[12] & _EDITABLE_FLAGS)
            result[addr:addr + 16] = src[:12] + bytes((flags,)) + dst[13:]
    for _, _, addr, mask, kind, spec in _SETTINGS:
        val = _setting_value(source[addr], mask)
        if _setting_valid(val, kind, spec):
            result[addr] = _setting_replace(result[addr], mask, val)
    return bytes(result)


class RadioddityT3Base(radtel_t18.RB18Radio):
    """Use the RB18's upstream family layout, with T3-specific behavior."""

    VENDOR = "Radioddity"
    BAUD_RATE = 9600
    BLOCK_SIZE = _READ_SIZE
    _upper = _CHANNELS
    _mem_params = (_CHANNELS,)
    _memsize = _IMAGE_SIZE
    _frs = _pmr = False  # Do not force the RB18's fixed channel numbering.
    _fingerprint = list(_IDENT_PREFIXES)
    _ranges = [(0, _CHANNEL_END), (0x630, 0x638), (0x640, 0x648)]

    def get_features(self):
        rf = super().get_features()
        rf.memory_bounds = (1, _CHANNELS)
        rf.valid_bands = self.VALID_BANDS
        rf.valid_power_levels = self.POWER_LEVELS
        rf.valid_tuning_steps = [5.0, 6.25, 12.5, 25.0]
        rf.has_nostep_tuning = True
        rf.valid_dtcs_codes = chirp_common.DTCS_CODES
        return rf

    @classmethod
    def match_model(cls, filedata, filename):
        # Same EEPROM size and family ID as other radios, including RB18.
        # Only CHIRP image metadata should select a T3 model.
        return False

    def process_mmap(self):
        if len(self._mmap) != _IMAGE_SIZE:
            raise errors.RadioError("Invalid T3 image size (expected 1632 bytes)")
        super().process_mmap()

    def sync_in(self):
        try:
            data, ident = _download(self)
            self._mmap = memmap.MemoryMapBytes(data)
            self.metadata = {"t3_ident": ident.hex()}
            self.process_mmap()
        except errors.RadioError:
            raise
        except Exception as exc:
            raise errors.RadioError("T3 read failed: %s" % exc) from exc

    def sync_out(self):
        if self._mmap is None or len(self._mmap) != _IMAGE_SIZE:
            raise errors.RadioError("A valid T3 image is required before writing")
        try:
            src = self._mmap.get_packed()
            # Read the destination first. This also avoids rewriting an
            # unrelated radio merely because of an image size match.
            current, ident = _download(self, "Reading target before write")
            saved_ident = self.metadata.get("t3_ident")
            if saved_ident and saved_ident != ident.hex():
                raise errors.RadioError(
                    "Target radio identification differs from saved image")
            merged = _merge_image(src, current)
            # Validate every modified channel before ANY write.
            for number in range(1, _CHANNELS + 1):
                addr = (number - 1) * 16
                if merged[addr:addr + 16] == current[addr:addr + 16]:
                    continue
                record = merged[addr:addr + 16]
                if not _blank(record):
                    for raw in (record[:4], record[4:8]):
                        frequency = _freq(raw)
                        if frequency and not self._allowed_freq(frequency):
                            raise errors.RadioError(
                                "Channel %d has a frequency outside this "
                                "T3 model's CPS range or grid" % number)
            addresses = [
                addr for start, end in self._ranges
                for addr in range(start, end, _WRITE_SIZE)
                if merged[addr:addr + _WRITE_SIZE] !=
                current[addr:addr + _WRITE_SIZE]
            ]
            if addresses:
                # Follow the CPS's separate programming session for WRITE.
                time.sleep(0.25)
                write_ident = _enter(self)
                try:
                    if write_ident != ident:
                        raise errors.RadioError(
                            "Radio identification changed before write")
                    for i, addr in enumerate(addresses, 1):
                        _write_block(self.pipe, addr,
                                     merged[addr:addr + _WRITE_SIZE])
                        _status(self, "Writing changed blocks", i,
                                len(addresses))
                except Exception:
                    _leave(self, quiet=True)
                    raise
                _leave(self)
                time.sleep(0.25)
                actual, verify_ident = _download(self, "Verifying radio write")
                if verify_ident != ident:
                    raise errors.RadioError(
                        "Radio identification changed during verification")
                for addr in addresses:
                    if (actual[addr:addr + _WRITE_SIZE] !=
                            merged[addr:addr + _WRITE_SIZE]):
                        raise errors.RadioError(
                            "Write verification failed at 0x%04X" % addr)
            else:
                actual = current
                _status(self, "No changes to write", 1, 1)
            self._mmap = memmap.MemoryMapBytes(actual)
            self.metadata = {"t3_ident": ident.hex()}
            self.process_mmap()
        except errors.RadioError:
            raise
        except Exception as exc:
            raise errors.RadioError("T3 write failed: %s" % exc) from exc

    def _allowed_freq(self, freq):
        return (isinstance(freq, int) and
                any(lo <= freq < hi for lo, hi in self.VALID_BANDS) and
                (freq % 5000 == 0 or freq % 6250 == 0))

    def validate_memory(self, mem):
        if mem.empty:
            return []
        msgs = super().validate_memory(mem)
        for label, freq in (("Receive", mem.freq), ("Transmit", _tx_freq(mem))):
            if freq and not self._allowed_freq(freq):
                msgs.append(chirp_common.ValidationError(
                    "%s frequency must be in the selected model's CPS range "
                    "on the 5 or 6.25 kHz grid" % label))
        return msgs

    def _record_addr(self, number):
        if not isinstance(number, int) or not 1 <= number <= _CHANNELS:
            raise errors.InvalidMemoryLocation("T3 channel must be 1-99")
        return (number - 1) * 16

    def get_raw_memory(self, number):
        addr = self._record_addr(number)
        return self._mmap[addr:addr + 16].hex(" ")

    def get_memory(self, number):
        addr = self._record_addr(number)
        raw = self._mmap[addr:addr + 16]
        mem = chirp_common.Memory(number=number)
        if _blank(raw):
            mem.empty = True
            return mem
        try:
            mem.freq = _freq(raw[:4])
            tx = _freq(raw[4:8])
            if not tx:
                mem.duplex, mem.offset = "off", 0
            elif tx == mem.freq:
                mem.duplex, mem.offset = "", 0
            else:
                mem.duplex = "+" if tx > mem.freq else "-"
                mem.offset = abs(tx - mem.freq)
            chirp_common.split_tone_decode(
                mem, _decode_tone(raw[10:12]), _decode_tone(raw[8:10]))
        except (ValueError, errors.InvalidDataError) as exc:
            raise errors.RadioError("Invalid T3 channel %d data: %s" %
                                    (number, exc)) from exc
        flags = raw[12]
        mem.mode = "NFM" if flags & 4 else "FM"
        mem.power = self.POWER_LEVELS[0 if flags & 8 else 1]
        mem.skip = "S" if flags & 16 else ""
        mem.extra = RadioSettingGroup("extra", "Extra")
        mem.extra.append(RadioSetting(
            "bcl", "Busy channel lockout",
            RadioSettingValueBoolean(not bool(flags & 1))))
        return mem

    def set_memory(self, mem):
        addr = self._record_addr(mem.number)
        if mem.empty:
            self._mmap[addr] = _EMPTY
            return
        violations = [msg for msg in self.validate_memory(mem)
                      if isinstance(msg, chirp_common.ValidationError)]
        if violations:
            raise errors.InvalidDataError("; ".join(map(str, violations)))
        old = self._mmap[addr:addr + 16]
        is_new = _blank(old)
        flags = 1 if is_new else old[12]
        flags &= ~(4 | 8 | 16)
        if mem.mode == "NFM":
            flags |= 4
        if mem.power == self.POWER_LEVELS[0]:
            flags |= 8
        if mem.skip == "S":
            flags |= 16
        for setting in mem.extra or []:
            if setting.get_name() == "bcl":
                flags = (flags & ~1) | (0 if bool(setting.value) else 1)
        tx = _tx_freq(mem)
        txtone, rxtone = chirp_common.split_tone_encode(mem)
        data = (
            _bcd_encode(mem.freq // 10, 4) +
            (_bcd_encode(tx // 10, 4) if tx else _ERASED_FREQ) +
            _encode_tone(*rxtone) + _encode_tone(*txtone) +
            bytes((flags,)) + (b"\xff" * 3 if is_new else old[13:16]))
        self._mmap[addr] = data

    def get_settings(self):
        basic = RadioSettingGroup("basic", "Basic settings")
        for name, label, addr, mask, kind, spec in _SETTINGS:
            val = _setting_value(self._mmap[addr][0], mask)
            if not _setting_valid(val, kind, spec):
                LOG.warning("Skipping unrecognized T3 setting %s: %d",
                            name, val)
                continue
            if kind == "bool":
                value = RadioSettingValueBoolean(bool(val))
            elif kind == "list":
                value = RadioSettingValueList(list(spec), current_index=val)
            else:
                value = RadioSettingValueInteger(0, spec, val)
            basic.append(RadioSetting(name, label, value))
        return RadioSettings(basic)

    def set_settings(self, settings):
        for element in settings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            name = element.get_name()
            if name not in _SETTINGS_BY_NAME or not element.changed():
                continue
            _, _, addr, mask, kind, spec = _SETTINGS_BY_NAME[name]
            value = int(element.value)
            if not _setting_valid(value, kind, spec):
                raise errors.InvalidDataError("Invalid T3 setting: %s" % name)
            self._mmap[addr] = _setting_replace(self._mmap[addr][0], mask, value)


@directory.register
class RadioddityFST3Radio(RadioddityT3Base):
    """Radioddity FS-T3 (US version)."""

    VENDOR = "Radioddity"
    MODEL = "FS-T3 (PC)"
    # Regional CPS bounds (inclusive maximum represented as exclusive).
    VALID_BANDS = [(462000000, 467999001)]
    POWER_LEVELS = [
        chirp_common.PowerLevel("High", watts=2.0),
        chirp_common.PowerLevel("Low", watts=0.5),
    ]


@directory.register
class RadioddityPRT3Radio(RadioddityT3Base):
    """Radioddity PR-T3 (EU version)."""

    VENDOR = "Radioddity"
    MODEL = "PR-T3 (PC)"
    VALID_BANDS = [(446000000, 446200001)]
    POWER_LEVELS = [
        chirp_common.PowerLevel("High", watts=0.5),
        chirp_common.PowerLevel("Low", watts=0.1),
    ]
