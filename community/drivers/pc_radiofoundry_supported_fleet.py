# Copyright 2026 PocketCHIRP contributors
# SPDX-License-Identifier: MIT
"""RadioFoundry CPS drivers for supported radios beyond DM-32UV and MD-380.

Independent PocketCHIRP custom CHIRP driver, no stock MD-380 driver required.
The GPS and non-GPS MD-380/MD-380G share the open-firmware CPS codeplug.
UHF and VHF need separately selectable CHIRP entries because a radio has
only one RF band and CPS radio-info (type 7) does not identify which band.

READ and offline edits are supported. Experimental WRITE allows verified
no-change (no flash commands) and one-sector modified uploads, with ACKs and
full readback. Protect calibration/security-register memory (never accessed).

Reference: RadioFoundry docs/spec/open-firmware-cps.md, cps-protocol.md,
codeplug-settings.md, channel-modes.md, p25-codeplug.md,
nxdn-codeplug.md, boards/md380/{board.c,board.toml,flash_md380.c}.
"""
import hashlib
PC_COMMUNITY_REVISION = '2026.12.22.1'
import logging
import struct
import time
import zlib

from chirp import chirp_common, directory, errors, memmap
import binascii
import re
from chirp.settings import (RadioSetting, RadioSettingGroup,
                            RadioSettingValueBoolean, RadioSettingValueInteger,
                            RadioSettingValueList, RadioSettingValueString,
                            RadioSettings)

LOG = logging.getLogger(__name__)
REVISION = 'rfoundry-supported-fleet-beta2-tetra-rx-zone-editor-20261222-r3-channels-zones'
# The Editor materializes each edit into a fresh CHIRP object. Keep an exact
# content-addressed original READ baseline for edits within this Engine process.
# An Engine restart loses this intent; a changed upload must then fail closed.
_RF_PENDING_EDITS = {}
_RF_MAX_PENDING = 12


def _rf_sha(raw):
    return hashlib.sha256(bytes(raw)).hexdigest()


def _rf_capture_edit(before, after, profile_key):
    previous = _RF_PENDING_EDITS.get((profile_key, _rf_sha(before)))
    baseline = previous if previous is not None else bytes(before)
    if before != after:
        _RF_PENDING_EDITS[(profile_key, _rf_sha(after))] = baseline
        while len(_RF_PENDING_EDITS) > _RF_MAX_PENDING:
            _RF_PENDING_EDITS.pop(next(iter(_RF_PENDING_EDITS)))
    return baseline


IMAGE_SIZE = 0x120000
EE = 0
FL = 0x20000
CHANNEL_SIZE = 56
MAX_CHANNELS = 1024
SECTOR = 4096
PHYSICAL_OFFSET = 0  # Default; each fleet profile supplies its physical offset
KV_OFFSET = 0xE000
KV_SIZE = 4096
Z_BITMAP = 0x8010
Z_DATA = 0x8030
Z_LAYOUT = 0x806F
C_ADDR = FL + 0x87620
C_SIZE = 24
GROUP_COUNTS = FL + 0x8D620
GROUP_ADDR = FL + 0x8D6A0
GROUP_SIZE = 80
MAX_ZONES = 68
# Read requests are independent from write blocks.  The RadioFoundry web CPS
# uses 4 KiB over UART cables; this stays conservative on Android USB/CDC.
# NEVER increase write-sector X2 data blocks: those remain 32 bytes.
READ_CHUNK = 4096
CPS_LEGACY_READ_MAX = 2045  # Earlier open-firmware CPS clips large R replies.

RADIO_INFO_LENGTH = 46  # Fixed response size; area 9 ignores requested length (v3).
REGIONS = ((0x80, 0x6060), (0x7500, 0xB000), (0xE000, 0xF000),
           (0x20000, 0x211A0), (0x9B000, 0xAEE60))
MODES = {1: 'T3', 2: 'P25', 3: 'P25T', 4: 'NXDN', 5: 'DMR-AES', 12: 'TETRA TMO', 13: 'TETRA DMO', 103: 'YSF'}
TETRA_MODES = ('TETRA TMO', 'TETRA DMO')
TETRA_KINDS = {'TETRA TMO': 12, 'TETRA DMO': 13}
TETRA_RX_BANDS = ((380000000, 400000000),)
TETRA_RESERVED_KEYS = frozenset(range(0x2000, 0x2011))
POWER_LABELS = ['Default', 'Min', 'Level 1', 'Low', 'Level 3', 'Level 4',
                'Mid', 'Level 6', 'Level 7', 'High', 'Max']


def channel_addr(n):
    if not 1 <= n <= 1024:
        raise errors.InvalidMemoryLocation(n)
    k = (n-1)//128
    bitmap = 0x3780 if k == 0 else FL + 0x7B1B0 + (k-1)*0x1C10
    return bitmap, bitmap + 16 + ((n-1) % 128)*CHANNEL_SIZE


def _u16(data, pos):
    return int.from_bytes(data[pos:pos+2], 'little')


def _clean_name(raw):
    return bytes(raw).split(b'\xff')[0].split(b'\x00')[0].decode('latin-1', 'replace')


def _encode_name(s, length=16):
    return str(s).encode('latin-1', 'replace')[:length].ljust(length, b'\xff')


def _bcd_to_int(buf):
    n = 0
    for byte in reversed(bytes(buf)):
        hi, lo = byte >> 4, byte & 15
        if hi > 9 or lo > 9:
            return None
        n = n*100 + hi*10 + lo
    return n


def _int_to_bcd(n, width):
    digits = ('%0*d' % (width*2, n))
    if len(digits) != width*2:
        raise ValueError('BCD value out of range')
    return bytes([(int(digits[i])*16 + int(digits[i+1]))
                  for i in range(0, len(digits), 2)][::-1])


def _frequency(raw):
    q = _bcd_to_int(raw)
    return q*10 if q else None


def _freq_bytes(hz):
    if hz <= 0 or hz >= 1000000000 or hz % 10:
        raise errors.RadioError('Frequency must be in 10 Hz steps below 1 GHz')
    return _int_to_bcd(hz//10, 4)


def _tone(raw):
    v = int.from_bytes(raw, 'little')
    if v in (0, 0xffff):
        return ''
    if v & 0x8000:
        digits = [((v >> (4*i)) & 15) for i in (2, 1, 0)]
        if max(digits) > 7:
            return ''
        return 'D%s%s' % (''.join(map(str, digits)), 'I' if v & 0x4000 else 'N')
    if v & 0x4000:
        return ''
    digits = [(v >> (4*i)) & 15 for i in (3, 2, 1, 0)]
    if max(digits) > 9:
        return ''
    t = int(''.join(map(str, digits)))
    return ('%.1f' % (t/10)) if 300 <= t <= 3000 else ''


def _tone_bytes(v):
    v = str(v or '').strip().upper()
    if not v:
        return b'\xff\xff'
    if v.startswith('D'):
        a = v[1:].rstrip('NI')
        if len(a) != 3 or any(c not in '01234567' for c in a):
            raise errors.RadioError('Invalid DCS code')
        n = 0x8000 | (0x4000 if v.endswith('I') else 0)
        for d, shift in zip(a, (8, 4, 0)):
            n |= int(d) << shift
        return n.to_bytes(2, 'little')
    n = round(float(v)*10)
    if not 300 <= n <= 3000:
        raise errors.RadioError('Invalid CTCSS tone')
    return _int_to_bcd(n, 2)


def _name_check(raw16):
    b = bytearray(raw16[:16])
    ended = False
    for i in range(len(b)):
        if ended or b[i] in (0, 255):
            ended = True
            b[i] = 0
    h = 2166136261
    for c in b:
        h = ((h ^ c)*16777619) & 0xffffffff
    return (h ^ (h >> 16)) & 0xffff


def _kv_entries(img):
    """Validate RFKV CRC and expose every keyed record without filtering."""
    sector = bytes(img[KV_OFFSET:KV_OFFSET+KV_SIZE])
    if len(sector) != KV_SIZE or sector[:4] != b'RFKV':
        return None
    if sector[4] != 1:
        return None
    hlen = sector[5]
    size = _u16(sector, 6)
    if hlen < 16 or hlen+size > KV_SIZE:
        return None
    payload = sector[hlen:hlen+size]
    if zlib.crc32(payload) & 0xffffffff != int.from_bytes(sector[8:12], 'little'):
        return None
    result, at = {}, 0
    while at < len(payload):
        if at+4 > len(payload):
            return None
        key, length = struct.unpack_from('<HH', payload, at)
        at += 4
        if key in (0, 0xffff) or at+length > len(payload):
            return None
        if key not in result:   # first one wins
            result[key] = bytes(payload[at:at+length])
        at += length
    return result


def _kv_replace(img, key, value):
    """Edit one key; preserve all other entries including unknown/vendor keys."""
    sector = bytes(img[KV_OFFSET:KV_OFFSET+KV_SIZE])
    entries = _kv_entries(img)
    if entries is None:
        raise errors.RadioError('Cannot edit extended modes: invalid or unknown RFKV sector')
    hlen, size = sector[5], _u16(sector, 6)
    block = sector[hlen:hlen+size]
    out, at, replaced = bytearray(), 0, False
    while at < len(block):
        k, ln = struct.unpack_from('<HH', block, at)
        piece = block[at:at+4+ln]
        at += 4+ln
        if k == key:
            if not replaced and value is not None:
                out.extend(struct.pack('<HH', key, len(value))+value)
                replaced = True
        else:
            out.extend(piece)
    if not replaced and value is not None:
        out.extend(struct.pack('<HH', key, len(value))+value)
    if hlen+len(out) > KV_SIZE:
        raise errors.RadioError('RFKV sector is full, edit refused')
    rebuilt = bytearray(sector)
    rebuilt[6:8] = struct.pack('<H', len(out))
    rebuilt[8:12] = struct.pack('<I', zlib.crc32(out)&0xffffffff)
    rebuilt[hlen:] = b'\xff'*(KV_SIZE-hlen)
    rebuilt[hlen:hlen+len(out)] = out
    img[KV_OFFSET:KV_OFFSET+KV_SIZE] = rebuilt


def _tag(n, rec, entries):
    if entries is None:
        return None
    raw = entries.get(0x0400+n-1)
    if not raw or len(raw) < 5 or raw[0] in (0, 255):
        return None
    if _u16(raw, 2) != _name_check(rec[:16]):
        return None
    if not ((raw[4]&2) or (rec[0x18] == 1 and (rec[0x33]&4))):
        return None
    off = 9 if raw[4]&4 else 5
    return {'kind': raw[0], 'system': raw[1], 'flags': raw[4],
            'params': raw[off:], 'raw': raw, 'param_offset': off}


def _rx_only(d):
    return bool(d[0x33]&4)


def _signed_nac(word, default):
    return word & 0x0fff if word & 0x8000 else default


def _ro(name, title, value):
    v = str(value)
    s = RadioSettingValueString(0, max(1, len(v), 80), v, autopad=False)
    s.set_mutable(False)
    return RadioSetting(name, title, s)


def _int_setting(name, title, value, lo, hi):
    return RadioSetting(name, title, RadioSettingValueInteger(lo, hi,
                                                               max(lo, min(hi, int(value)))))


# Firmware-specific tags. Only existing traffic-key references are exposed.
if hasattr(chirp_common.Memory, '_valid_map'):
    for _mode_name in ('NXDN', 'YSF', 'DMR-AES', 'TETRA TMO', 'TETRA DMO'):
        if _mode_name not in chirp_common.Memory._valid_map['mode']:
            chirp_common.Memory._valid_map['mode'] = tuple(chirp_common.Memory._valid_map['mode']) + (_mode_name,)
        if _mode_name not in chirp_common.MODES:
            chirp_common.MODES = tuple(chirp_common.MODES) + (_mode_name,)


def _rf_fields(ex, tag):
    kind = tag['kind'] if tag else 0
    p = tag['params'] if tag else b''
    y = p.ljust(3, b'\0') if kind == 103 else bytes(3)
    ex.append(_int_setting('rf_ysf_tx', 'YSF TX DG-ID', y[0] if y[0]<100 else 0, 0, 99))
    ex.append(_int_setting('rf_ysf_rx', 'YSF RX DG-ID', y[1] if y[1]<100 else 0, 0, 99))
    ex.append(RadioSetting('rf_ysf_vw', 'YSF VW voice (off = DN)', RadioSettingValueBoolean(bool(y[2]&1))))
    ex.append(_int_setting('rf_aes_system', 'DMR AES system number', tag['system']+1 if kind==5 else 0, 0, 255))
    ex.append(_int_setting('rf_aes_id', 'Existing AES key ID (-1 = unset)', p[1] if kind==5 and len(p)>=2 and p[0]==37 else -1, -1, 255))


def _rf_mode_tag(mem, r, old_tag, entries, rxonly):
    kind = 103 if mem.mode == 'YSF' else 5
    old = old_tag if old_tag and old_tag['kind']==kind else None
    head = bytearray(old['raw'][:old['param_offset']]) if old else bytearray([kind,255,0,0,0])
    p = bytearray(old['params'] if old else b'')
    if len(head) < 5 or (head[4]&4 and len(head)<9):
        raise errors.RadioError('Invalid fallback tag')
    head[2:4] = _name_check(r[:16]).to_bytes(2,'little')
    head[4] = (head[4]&~1) | int(not rxonly)
    if kind == 103:
        p = p.ljust(3,b'\0')
        tx = int(_extra(mem,'rf_ysf_tx',p[0]))
        rx = int(_extra(mem,'rf_ysf_rx',p[1]))
        if not (0<=tx<=99 and 0<=rx<=99):
            raise errors.RadioError('YSF DG-ID must be 0 through 99')
        p[:3] = bytes([tx,rx,(p[2]&254)|int(bool(_extra(mem,'rf_ysf_vw',p[2]&1)))])
    else:
        system = int(_extra(mem,'rf_aes_system',head[1]+1))-1
        kid = int(_extra(mem,'rf_aes_id',p[1] if len(p)>=2 and p[0]==37 else -1))
        sys = (entries or {}).get(0x100+system,b'')
        if not 0<=system<255 or len(sys)<28 or sys[0]!=5:
            raise errors.RadioError('Choose an existing DMR AES system (1-255)')
        if not rxonly and not sys[1]&2:
            raise errors.RadioError('This AES system is receive only')
        if not 0<=kid<=255 or not any(0x1900<=k<0x1d00 and len(v)==37 and
                v[:4]==bytes([system,37,kid,0]) for k,v in entries.items()):
            raise errors.RadioError('Choose a provisioned AES key ID for this system')
        head[1]=system
        p[:2]=bytes([37,kid])
    return bytes(head+p)


def _extra(mem, key, default=None):
    try:
        return mem.extra[key].value
    except (KeyError, AttributeError, TypeError):
        return default


class _CPSWire:
    """RadioFoundry open-firmware CPS transport on a CHIRP pipe."""
    def __init__(self, pipe, profile=None):
        self.pipe = pipe
        self.profile = profile
        self.physical_offset = profile.RF_PHYSICAL_OFFSET if profile else 0
        # Per-connection read size. A legacy 2045-byte reply is consumed fully
        # before reducing the following requests to that size.
        self._memory_read_cap = READ_CHUNK
        LOG.info('RadioFoundry CPS READ start: %d-byte requests (adaptive)', READ_CHUNK)

    def _read(self, length, seconds=4.0):
        deadline = time.monotonic()+seconds
        out = bytearray()
        while len(out) < length and time.monotonic() < deadline:
            piece = self.pipe.read(length-len(out))
            if piece:
                if isinstance(piece, str):
                    piece = piece.encode('latin-1')
                out.extend(piece)
            else:
                time.sleep(.01)
        if len(out) != length:
            raise errors.RadioError('RadioFoundry reply timed out (%d/%d bytes). '
                                    'Check cable seating and that RadioFoundry is running.' % (len(out), length))
        return bytes(out)

    def _read_once(self, area, address, length):
        self.pipe.write(b'R'+bytes([area])+address.to_bytes(4,'big')+
                        length.to_bytes(2,'big'))
        lead = self._read(1)
        if lead != b'R':
            raise errors.RadioError('RadioFoundry CPS rejected READ (first byte %s). '
                                    'Verify firmware and programming plug.' % lead.hex())
        count = int.from_bytes(self._read(2), 'big')
        # Area 9 is a FIXED 46-byte radio-info structure (v3). RadioFoundry
        # returns all 46 bytes even when a client requests only 0x20 (32),
        # exactly as its official cps_client.py allows. It is not a short
        # read and must be consumed fully before the next request.
        # Area 1/2 memory reads MUST still match the requested length.
        if area == 9 and address == 0:
            if count != RADIO_INFO_LENGTH:
                raise errors.RadioError(
                    'RadioFoundry info length %d != expected %d' %
                    (count, RADIO_INFO_LENGTH))
        elif count != length:
            # Old CPS firmware responds with an honest 2045-byte clipping
            # limit, not the requested 4096 bytes. Consume the exact reply
            # *before* asking for the remaining address span. All other
            # unexpected sizes remain hard errors (never silently truncate).
            if (area in (1, 2) and length > CPS_LEGACY_READ_MAX
                    and count == CPS_LEGACY_READ_MAX):
                if self._memory_read_cap > CPS_LEGACY_READ_MAX:
                    LOG.warning('RadioFoundry CPS read clipped to 2045 bytes; '
                                'using legacy-sized requests for this session')
                    self._memory_read_cap = CPS_LEGACY_READ_MAX
            else:
                # A malformed but bounded response still has a payload.
                # Consume exactly the advertised bytes before a retry so
                # stale data cannot masquerade as the next R header.
                if 0 < count <= 32768:
                    self._read(count)
                raise errors.RadioError(
                    'RadioFoundry short/incorrect READ length: %d != %d' %
                    (count, length))
        return self._read(count)

    def _read_retry(self, area, address, length, retry):
        for attempt in range(retry + 1):
            try:
                return self._read_once(area, address, length)
            except (errors.RadioError, OSError) as exc:
                if attempt == retry:
                    raise
                LOG.warning('Retrying RadioFoundry read %X: %s', address, exc)
                time.sleep(.1)
                # Preserve the existing bounded drain on a malformed reply.
                try:
                    for _ in range(3):
                        if not self.pipe.read(128):
                            break
                except Exception:
                    pass

    def read(self, area, address, length, retry=2):
        # CPS info (area 9) is a fixed 46-byte record regardless of its
        # requested size. Keep that special case exactly as before.
        if area not in (1, 2):
            return self._read_retry(area, address, length, retry)
        if length < 0:
            raise errors.RadioError('RadioFoundry invalid negative READ length')
        result = bytearray()
        while len(result) < length:
            n = min(length - len(result), self._memory_read_cap)
            part = self._read_retry(area, address + len(result), n, retry)
            if not part or len(part) > n:
                raise errors.RadioError('RadioFoundry READ made invalid progress')
            result.extend(part)
        # Every byte must be present; no acceptance of partial memory reads.
        return bytes(result)

    def control(self, sub, args=b''):
        self.pipe.write(b'C'+bytes([sub])+args)
        if self._read(1) != b'-':
            raise errors.RadioError('RadioFoundry control C%d not acknowledged' % sub)

    def _debug_version(self, attempts=2, seconds=4.0):
        """Read-only VERSION probe; accept only matching, CRC-valid frames.

        The upstream web client scans past unrelated serial bytes. A cable
        can echo requests or emit stale bytes. Never retry a write/commit.
        """
        last = None
        for attempt in range(attempts):
            seq = (0x51 + attempt) & 0xff
            body = bytes([0x02, seq, 0, 0])
            frame = b'\xa5\x5a' + body + binascii.crc_hqx(body, 0xffff).to_bytes(2, 'little')
            deadline = time.monotonic() + seconds
            def take(n):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise errors.RadioError('RadioFoundry VERSION response deadline exceeded')
                return self._read(n, remaining)
            try:
                self.pipe.write(frame)
                # Bound the amount of unrelated data examined. Echoes and
                # stale sequence numbers are consumed but never accepted.
                for _ in range(128):
                    if take(1) != b'\xa5':
                        continue
                    # Preserve an overlapping A5 A5 5A sync prefix.
                    marker = take(1)
                    while marker == b'\xa5':
                        marker = take(1)
                    if marker != b'\x5a':
                        continue
                    head = take(4)
                    length = int.from_bytes(head[2:4], 'little')
                    if length > 1024:
                        continue
                    tail = take(length + 2)
                    if binascii.crc_hqx(head + tail[:-2], 0xffff) != int.from_bytes(tail[-2:], 'little'):
                        continue
                    if head[:2] != bytes([0x82, seq]):
                        continue
                    if length < 2 or tail[0] != 0:
                        raise errors.RadioError('RadioFoundry VERSION status/length invalid: %s' % tail[:1].hex())
                    values = {}
                    for line in tail[1:-2].decode('ascii', 'replace').splitlines():
                        if '=' in line:
                            k, v = line.split('=', 1)
                            values[k.strip()] = v.strip()
                    if values.get('proto') != '1' or not values.get('board'):
                        raise errors.RadioError('RadioFoundry VERSION missing proto=1 or board identity')
                    LOG.info('RadioFoundry firmware board=%r git=%r release=%r source=%r preset=%r features=%r',
                             values.get('board'), values.get('git'), values.get('release'),
                             values.get('source'), values.get('preset'), values.get('features'))
                    return values
                raise errors.RadioError('RadioFoundry VERSION framing not found in bounded scan')
            except (errors.RadioError, OSError) as exc:
                last = exc
                LOG.warning('RadioFoundry VERSION probe %d/%d failed: %s', attempt+1, attempts, exc)
                if attempt+1 < attempts:
                    # Let a partial request expire; do not purge arbitrary TX
                    # state or send an undocumented control command.
                    time.sleep(.12)
        raise errors.RadioError('RadioFoundry VERSION probe failed: %s. Check firmware, normal operating mode and programming cable.' % last)

    def info(self):
        profile = self.profile
        if profile is not None:
            # Never trust the ambiguous CPS type 6 on its own. An exact board
            # name is mandatory, including in an unchanged/no-op upload.
            # Match the upstream cable client's longer receive allowance.
            cable = 'cable' in profile.RF_TRANSPORT_LABEL.lower()
            version = self._debug_version(seconds=8.0 if cable else 4.0)
            board = version.get('board', '')
            if board.casefold() not in {n.casefold() for n in profile.RF_BOARD_NAMES}:
                raise errors.RadioError('RadioFoundry board mismatch: selected %s, '
                                        'radio reports %r; no flash written' % (profile.MODEL, board))
            profile._rf_live_features = frozenset(version.get('features', '').split(','))
            LOG.info('RadioFoundry exact board verified: %s', board)
        b = self.read(9, 0, 0x20)
        struct_version = int.from_bytes(b[0:4], 'little')
        if struct_version != 3:
            raise errors.RadioError('RadioFoundry info version %d (need 3)' % struct_version)
        radio_type = int.from_bytes(b[4:8], 'little')
        flash_id = int.from_bytes(b[40:44], 'little')
        LOG.info('RadioFoundry CPS info: git=%r build=%r type=%d flash_id=0x%04X features=0x%04X',
                 b[8:24].split(b'\0', 1)[0].decode('ascii', 'replace'),
                 b[24:40].split(b'\0', 1)[0].decode('ascii', 'replace'),
                 radio_type, flash_id, int.from_bytes(b[44:46], 'little'))
        if profile is None:
            raise errors.RadioError('RadioFoundry fleet CPS requires an explicit model profile')
        if radio_type not in profile.RF_EXPECT_TYPES:
            raise errors.RadioError('RadioFoundry %s: CPS type %d not in %r; no flash written' %
                                    (profile.MODEL, radio_type, profile.RF_EXPECT_TYPES))
        if profile.RF_FLASH_IDS and flash_id not in profile.RF_FLASH_IDS:
            raise errors.RadioError('RadioFoundry %s: unsupported flash ID 0x%X' %
                                    (profile.MODEL, flash_id))
        LOG.info('RadioFoundry %s CPS type=%d flash_id=0x%X offset=0x%X',
                 profile.MODEL, radio_type, flash_id, self.physical_offset)
        return radio_type

    def start(self, writing=False):
        self.control(0)
        self.control(1)
        # Matches RadioFoundry's official cps_client.py opening: screen text
        # is optional for protocol correctness; use the control sequence.
        self.control(3)
        self.control(6, b'\x04' if writing else b'\x03')
        self.control(6, b'\x02')

    def _ack(self, subtype, context, timeout=12.0):
        reply = self._read(2, timeout)
        if reply != b'X' + bytes([subtype]):
            raise errors.RadioError('RadioFoundry %s acknowledgement %r (wanted X%d)' %
                                    (context, reply, subtype))

    def write_sector(self, image, sector, begin, end):
        # The firmware prepare command holds a copy of the existing 4KB
        # sector; X2 merges only [begin,end) and X3 commits atomically.
        # No retries of a commit (unknown commit state after an IO failure).
        physical_sector = sector + self.physical_offset // SECTOR
        self.pipe.write(b'X\x01' + physical_sector.to_bytes(3, 'big'))
        self._ack(1, 'prepare sector 0x%X' % physical_sector)
        for pos in range(begin, end, 32):
            n = min(32, end - pos)
            self.pipe.write(b'X\x02' + (pos + self.physical_offset).to_bytes(4, 'big') +
                            n.to_bytes(2, 'big') + bytes(image[pos:pos+n]))
            self._ack(2, 'sector data 0x%X' % pos)
        self.pipe.write(b'X\x03')
        self._ack(3, 'sector commit 0x%X' % sector)

    def stop(self):
        self.control(5)


class TYTMD380RadioFoundryUHF(chirp_common.CloneModeRadio):
    """TYT MD-380 / MD-380G, UHF 400-480 MHz, RadioFoundry firmware."""
    VENDOR = 'TYT' + ""  # internal view, not a catalog entry
    MODEL = 'MD-380' + ""  # internal view, not a catalog entry
    VARIANT = 'RadioFoundry UHF (GPS/No GPS) WRITE beta' + ""  # internal view, not a catalog entry
    BAUD_RATE = 115200
    RF_BANDS = ((400000000, 480000000),)
    RF_BAND_NAME = 'UHF 400-480 MHz'
    RF_DUMMY_FREQ = 446000000
    RF_BOARD_NAMES = ()
    RF_EXPECT_TYPES = ()
    RF_FLASH_IDS = None
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 0x100000
    RF_PROFILE_KEY = 'fleet-unconfigured'
    RF_FILE_HINTS = ()
    RF_ALLOW_EXTENDED_MODES = False
    RF_ALLOW_TETRA = False
    RF_TRANSPORT_LABEL = 'RadioFoundry CPS at 115200 baud'
    _memsize = IMAGE_SIZE
    # PocketCHIRP's Digital tab needs real CHIRP subdevices; the RadioFoundry
    # codeplug is still one shared image (there is no extra radio read).
    POCKETCHIRP_REQUIRED_SUBDEVICES = (
        'Channels', 'Digital Contacts', 'RX Group Lists',
        'RX Group Members', 'Zones', 'Zone Members A/B', 'DMR Radio IDs')

    @classmethod
    def get_prompts(cls):
        p = chirp_common.RadioPrompts()
        p.experimental = ('RadioFoundry firmware ONLY, not stock CPS. '
                          'Experimental board-identity verified driver for %s. '
                          '%s. WRITE is limited to documented codeplug sectors '
                          'and independently read back; hardware validation pending.' %
                          (cls.MODEL, cls.RF_TRANSPORT_LABEL))
        p.pre_download = ('RadioFoundry must already be running. Connect its normal '
                          'programming/USB serial host port, not DFU mode. '
                          'The debug-link board identity must match %s.' %
                          ', '.join(cls.RF_BOARD_NAMES))
        p.pre_upload = ('Experimental WRITE: make a fresh READ and backup first. '
                        'Try no-change WRITE first, then only a single test edit. '
                        'A mismatch, old firmware or unverified board is refused.')
        return p

    @classmethod
    def match_model(cls, filedata, filename):
        # Shared logical CPS layout means a bare image cannot identify its
        # physical board, so never auto-select from bytes/size alone.
        if len(filedata) != IMAGE_SIZE or not filename or not cls.RF_FILE_HINTS:
            return False
        name = re.sub(r'\s+', '-', str(filename).lower().replace('_','-'))
        if not any(re.search(pattern, name) for pattern in cls.RF_FILE_HINTS):
            return False
        # A single-band MD-390/RT3 image has no self-identifying band bytes.
        # Require an explicit filename variant or a manually selected driver.
        if cls.RF_PROFILE_KEY.startswith('md380:'):
            required = 'vhf' if cls.RF_BAND_NAME.startswith('VHF') else 'uhf'
            if not re.search(r'(?<![a-z0-9])' + required + r'(?![a-z0-9])', name):
                return False
        return (bytes(filedata[KV_OFFSET:KV_OFFSET+4]) == b'RFKV' and
                int(filedata[KV_OFFSET+4]) == 1)

    def _data(self):
        return bytes(self._mmap.get_byte_compatible().get_packed())

    def process_mmap(self):
        if self._mmap is None:
            return
        b = self._data()
        if len(b) != IMAGE_SIZE:
            raise errors.RadioError('RadioFoundry image must be exactly %d bytes, got %d' % (IMAGE_SIZE,len(b)))
        self._entries = _kv_entries(b)
        if self._entries is None:
            LOG.warning('RadioFoundry RFKV area missing or invalid; P25/NXDN tags unavailable')

    def _status(self, done, maximum, message):
        if self.status_fn:
            s = chirp_common.Status()
            s.cur, s.max, s.msg = done, maximum, message
            self.status_fn(s)

    def sync_in(self):
        wire = _CPSWire(self.pipe, self)
        radio_type = wire.info()  # First validate RadioFoundry v3 info structure.
        total = sum(e-s for s,e in REGIONS)
        img = bytearray(b'\xff'*IMAGE_SIZE)
        done = 0
        started = False
        try:
            wire.start()
            started = True
            # Verify the logical RFKV area at 0xE000 using this board's
            # exact physical address translation before downloading the image.
            # The RFKV checksum is mandatory for any subsequent WRITE.
            probe = bytearray(KV_SIZE)
            for pos in range(0, KV_SIZE, READ_CHUNK):
                n = min(READ_CHUNK, KV_SIZE-pos)
                probe[pos:pos+n] = wire.read(1, self.RF_PHYSICAL_OFFSET+KV_OFFSET+pos, n)
            candidate = bytearray(b'\xff'*(KV_OFFSET+KV_SIZE))
            candidate[KV_OFFSET:KV_OFFSET+KV_SIZE] = probe
            valid_kv = _kv_entries(candidate) is not None
            blank_kv = bytes(probe) == b'\xff' * KV_SIZE
            if not valid_kv and not blank_kv:
                raise errors.RadioError(
                    'RadioFoundry %s: damaged or unknown RFKV at 0xE000; '
                    'READ refused; no data written.' % self.MODEL)
            if blank_kv:
                LOG.warning('RadioFoundry %s RFKV is erased/empty; basic channels '
                            'can be read, but WRITE is disabled until valid RFKV exists',
                            self.MODEL)
            img[KV_OFFSET:KV_OFFSET+KV_SIZE] = probe
            done += KV_SIZE
            self._status(done, total, 'RadioFoundry board-verified codeplug layout')
            for start, end in REGIONS:
                if start == KV_OFFSET and end == KV_OFFSET+KV_SIZE:
                    continue
                for at in range(start, end, READ_CHUNK):
                    length = min(READ_CHUNK, end-at)
                    img[at:at+length] = wire.read(1, at+self.RF_PHYSICAL_OFFSET, length)
                    done += length
                    self._status(done, total, 'RadioFoundry codeplug READ %d/%d bytes' % (done,total))
            wire.stop()
            started = False
        finally:
            if started:
                # Don't mask the real error if session completion fails.
                try: wire.stop()
                except Exception: LOG.warning('RadioFoundry CPS exit failed', exc_info=True)
        if _kv_entries(img) is None and bytes(img[KV_OFFSET:KV_OFFSET+KV_SIZE]) != b'\xff'*KV_SIZE:
            raise errors.RadioError('READ returned corrupt RadioFoundry RFKV area; image rejected')
        self._mmap = memmap.MemoryMapBytes(bytes(img))
        self.process_mmap()
        self._rf_write_armed = False
        self._rf_original_image = bytes(img)
        _RF_PENDING_EDITS.pop((self.RF_PROFILE_KEY, _rf_sha(img)), None)
        self._status(total, total, 'RadioFoundry board-verified READ complete')

    def sync_out(self):
        """Write one sector, or one channel sector plus RFKV, with verified readback.

        A multi-sector upload is never all-or-nothing. On any failure after an
        X3 commit, raise explicit partial/uncertain outcome and never retry
        automatically. Both live sectors are checked before the FIRST write.
        """
        img = self._data()
        if len(img) != IMAGE_SIZE or _kv_entries(img) is None:
            raise errors.RadioError('RADIO WRITE rejected: invalid image or RFKV CRC')
        wire = _CPSWire(self.pipe, self)
        wire.info()
        baseline = _RF_PENDING_EDITS.get((self.RF_PROFILE_KEY, _rf_sha(img)))
        if baseline is not None and baseline != img:
            self._rf_original_image = baseline
            self._rf_write_armed = True
            LOG.info('RADIO WRITE: restored original image across CHIRP instances')
        if not getattr(self, '_rf_write_armed', False):
            self._status(1, 1, 'RadioFoundry WRITE skipped; no editor changes; zero flash writes')
            return
        base = getattr(self, '_rf_original_image', None)
        if base is None or len(base) != IMAGE_SIZE or _kv_entries(base) is None:
            raise errors.RadioError('RADIO WRITE needs original READ image; reread before editing')
        changed = [i for i in range(IMAGE_SIZE) if img[i] != base[i]]
        if not changed:
            self._status(1, 1, 'RadioFoundry WRITE skipped; no editor changes; zero flash writes')
            return
        if any(not any(a <= i < z for a, z in REGIONS) for i in changed):
            raise errors.RadioError('RADIO WRITE blocked: edits outside documented CPS regions')
        changed_sectors = sorted(set(i // SECTOR for i in changed))
        kv_sector = KV_OFFSET // SECTOR
        table_end = GROUP_ADDR + 76 * GROUP_SIZE
        def is_table_byte(i):
            return ((C_ADDR <= i < C_ADDR + 1024 * C_SIZE) or
                    (GROUP_COUNTS <= i < GROUP_COUNTS + 76) or
                    (GROUP_ADDR <= i < table_end))
        table_only = all(is_table_byte(i) for i in changed)
        allowed_mode_pair = (len(changed_sectors) <= 2 and
                             (len(changed_sectors) == 1 or kv_sector in changed_sectors))
        # DMR contact edits can cross a sector edge; a group name/membership
        # edit can change its count byte and member array in different sectors.
        # Allow only documented table bytes, and cap the operation at 3 sectors.
        zone_capacity = 80 if base[Z_LAYOUT] <= 4 else 16
        def is_zone_byte(i):
            return Z_BITMAP <= i < Z_BITMAP+(MAX_ZONES+7)//8 or Z_DATA <= i < Z_DATA+MAX_ZONES*(16+zone_capacity*2)
        zone_sectors = {i // SECTOR for i in changed if is_zone_byte(i)}
        table_sectors = {i // SECTOR for i in changed if is_table_byte(i)}
        # A mixed zone/contact/group edit may use both documented ranges,
        # retaining each range's individual sector budget and all live preflight
        # and immediate readback checks. Never include unrelated channel edits.
        collection_only = ((img[Z_LAYOUT] <= 4) == (base[Z_LAYOUT] <= 4) and
                           all(is_zone_byte(i) or is_table_byte(i) for i in changed) and
                           len(zone_sectors) <= 2 and len(table_sectors) <= 3)
        channel_ranges = []
        for n in range(1, MAX_CHANNELS+1, 128):
            bitmap, addr = channel_addr(n)
            channel_ranges.append((bitmap, addr+128*CHANNEL_SIZE))
        channel_zone_only = ((img[Z_LAYOUT] <= 4) == (base[Z_LAYOUT] <= 4)
            and all(is_zone_byte(i) or KV_OFFSET <= i < KV_OFFSET+KV_SIZE
                    or any(lo <= i < hi for lo,hi in channel_ranges) for i in changed))
        if not (allowed_mode_pair or (table_only and len(changed_sectors) <= 3)
                or collection_only or channel_zone_only):
            raise errors.RadioError('RADIO WRITE blocked: unsupported multi-sector edit (%d sectors); no flash written' % len(changed_sectors))
        if kv_sector in changed_sectors and _kv_entries(img) is None:
            raise errors.RadioError('RADIO WRITE blocked: modified RFKV CRC is invalid')
        # Build every plan item and validate ALL addresses before issuing any X command.
        plans = []
        for sector in sorted(changed_sectors, key=lambda sec: (sec in zone_sectors, sec == Z_BITMAP//SECTOR, sec)):
            lo, hi = sector * SECTOR, (sector + 1) * SECTOR
            physical_lo = lo + self.RF_PHYSICAL_OFFSET
            if not (self.RF_PHYSICAL_OFFSET <= physical_lo and
                    physical_lo + SECTOR <= self.RF_PHYSICAL_OFFSET + self.RF_WINDOW_SIZE):
                raise errors.RadioError('RADIO WRITE blocked unsafe sector 0x%X' % physical_lo)
            known = tuple(i for i in range(lo, hi) if any(a <= i < z for a, z in REGIONS))
            local_changes = [i for i in changed if lo <= i < hi]
            if not known or any(i not in known for i in local_changes):
                raise errors.RadioError('RADIO WRITE blocked unknown sector bytes')
            first = (min(local_changes) // 32) * 32
            last = ((max(local_changes) // 32) + 1) * 32
            if first < lo or last > hi or any(not any(a <= i < z for a, z in REGIONS) for i in range(first, last)):
                raise errors.RadioError('RADIO WRITE blocked unsafe X2 data window')
            plans.append((sector, lo, hi, physical_lo, known, first, last))
        live_sectors = {}
        started = False
        committed = []
        try:
            wire.start(False)
            started = True
            for sector, lo, hi, physical_lo, known, first, last in plans:
                live = wire.read(1, physical_lo, SECTOR)
                if len(live) != SECTOR:
                    raise errors.RadioError('RADIO WRITE preflight short read at 0x%X; no flash written' % lo)
                for i in known:
                    if 0x7590 <= i < 0x7590 + 56:
                        continue  # The VFO A can change live in firmware.
                    if live[i-lo] != base[i]:
                        raise errors.RadioError('RADIO WRITE preflight mismatch at 0x%X; no flash written' % i)
                live_sectors[sector] = live
            self._status(0, len(plans), 'RadioFoundry WRITE preflight verified %d sector(s); no flash written' % len(plans))
            wire.stop()
            started = False
            wire.start(True)
            started = True
            # Keep sector commits sequential and immediately read each one back.
            for sector, lo, hi, physical_lo, known, first, last in plans:
                try:
                    wire.write_sector(img, sector, first, last)
                    # If an ACK was lost after X3, a commit may still have happened.
                    after = wire.read(1, physical_lo, SECTOR)
                    if len(after) != SECTOR:
                        raise errors.RadioError('short readback for sector 0x%X' % lo)
                    live = live_sectors[sector]
                    for offset, value in enumerate(after):
                        pos = lo + offset
                        if 0x7590 <= pos < 0x7590 + 56:
                            continue
                        expected = img[pos] if first <= pos < last else live[offset]
                        if value != expected:
                            raise errors.RadioError('readback mismatch at image offset 0x%X' % pos)
                    committed.append(sector)
                    self._status(len(committed), len(plans), 'RadioFoundry WRITE verified %d/%d sector(s)' % (len(committed), len(plans)))
                except Exception as e:
                    raise errors.RadioError('RADIO WRITE PARTIAL/UNCERTAIN: %d/%d sectors verified; sector 0x%X may have committed; do not retry; fresh READ required. Cause: %s' %
                                            (len(committed), len(plans), lo, e))
            wire.stop()
            started = False
            _RF_PENDING_EDITS.pop((self.RF_PROFILE_KEY, _rf_sha(img)), None)
            # Terminal wording is an explicit MainActivity write-proof contract.
            self._status(1, 1, 'RadioFoundry WRITE sector verified')
            LOG.info('RadioFoundry WRITE %d changed sector(s) verified by readback: %s',
                     len(committed), ', '.join('0x%X' % (s*SECTOR) for s in committed))
        finally:
            if started:
                try:
                    wire.stop()
                except Exception:
                    LOG.warning('RadioFoundry CPS stop failed', exc_info=True)

    def _channel(self, n, b=None):
        if b is None:
            b = self._data()
        bitmap, addr = channel_addr(n)
        used = bool(b[bitmap+((n-1)%128)//8] & (1 << ((n-1)%8)))
        return used, b[addr:addr+CHANNEL_SIZE]

    def _mode(self, n, r, entries):
        tag = _tag(n, r, entries)
        if tag and tag['kind'] in (5,12,13,103):
            return MODES[tag['kind']], tag
        if tag and tag['kind'] in (2,3,4):
            return ('P25' if tag['kind'] in (2,3) else 'NXDN'), tag
        return ('DMR' if r[0x18] == 1 else ('FM' if r[0x33]&2 else 'NFM')), tag

    def _contact_record(self, n, b=None):
        """Decode a user contact, without interpreting the separate DMR-ID database."""
        if not 1 <= int(n) <= 1024:
            return None
        if b is None:
            b = self._data()
        at = C_ADDR + (int(n)-1)*C_SIZE
        r = b[at:at+C_SIZE]
        if len(r) != C_SIZE or r[0] in (0, 255) or r[0x14] > 2:
            return None
        ident = _bcd_to_int(r[0x10:0x14][::-1])
        if not ident or ident > 0xFFFFFF:
            return None
        return {'number': int(n), 'name': _clean_name(r[:16]),
                'id': ident, 'type': ('Group','Private','All')[r[0x14]]}

    def _group_record(self, n, b=None):
        if not 1 <= int(n) <= 76:
            return None
        if b is None:
            b = self._data()
        count = b[GROUP_COUNTS+int(n)-1]
        if count in (0, 255):
            return None
        at = GROUP_ADDR+(int(n)-1)*GROUP_SIZE
        rec = b[at:at+GROUP_SIZE]
        members = []
        for i in range(min(max(count-1, 0), 32)):
            ref = _u16(rec, 16+2*i)
            if ref == 0 or ref > 1024:
                break
            members.append(ref)
        return {'number':int(n), 'name':_clean_name(rec[:16]), 'members':members}

    def _update_collection(self, before, data):
        """Install an offline table edit using the exact write-intent baseline."""
        after = bytes(data)
        if after != before:
            self._rf_write_armed = True
            self._rf_original_image = _rf_capture_edit(before, after, self.RF_PROFILE_KEY)
        self._mmap = memmap.MemoryMapBytes(after)
        self.process_mmap()

    def _set_contact(self, n, mem):
        n = int(n)
        if not 1 <= n <= 1024:
            raise errors.InvalidMemoryLocation(n)
        b = bytearray(self._data())
        original = bytes(b)
        pos = C_ADDR + (n-1)*C_SIZE
        old = self._contact_record(n, original)
        if mem.empty:
            if not old:
                return
            # Check both group membership and channel TX contacts before erase.
            for g in range(1, 77):
                x = self._group_record(g, original)
                if x and n in x['members']:
                    raise errors.RadioError('Contact %d is used by RX Group %d; remove that membership first' % (n,g))
            for ch in range(1, MAX_CHANNELS+1):
                bitmap, addr = channel_addr(ch)
                used = bool(original[bitmap+((ch-1)%128)//8] & (1 << ((ch-1)%8)))
                r = original[addr:addr+CHANNEL_SIZE]
                if used and r[0x18] == 1 and _u16(r,0x2e) == n:
                    raise errors.RadioError('Contact %d is used by channel %d; reassign TX contact first' % (n,ch))
            b[pos:pos+C_SIZE] = b'\xff' * C_SIZE
        else:
            nm = str(mem.name or '').strip()
            if not nm or len(nm.encode('latin-1','replace')) > 16:
                raise errors.RadioError('Contact name must be 1 to 16 characters')
            ident = int(_extra(mem, 'dmr_id', old['id'] if old else 0))
            typ = str(_extra(mem, 'contact_type', old['type'] if old else 'Group'))
            if not 1 <= ident <= 16777215:
                raise errors.RadioError('DMR contact ID must be from 1 through 16777215')
            if typ not in ('Group','Private','All'):
                raise errors.RadioError('DMR contact type must be Group, Private or All')
            rec = bytearray(b[pos:pos+C_SIZE]) if old else bytearray(b'\xff'*C_SIZE)
            rec[:16] = _encode_name(nm)
            rec[0x10:0x14] = _int_to_bcd(ident, 4)[::-1]
            rec[0x14] = ('Group','Private','All').index(typ)
            b[pos:pos+C_SIZE] = rec
        self._update_collection(original, b)

    def _set_rx_group(self, n, mem):
        n = int(n)
        if not 1 <= n <= 76:
            raise errors.InvalidMemoryLocation(n)
        b = bytearray(self._data())
        original = bytes(b)
        pos = GROUP_ADDR + (n-1)*GROUP_SIZE
        old = self._group_record(n, original)
        if mem.empty:
            if not old:
                return
            for ch in range(1, MAX_CHANNELS+1):
                bitmap, addr = channel_addr(ch)
                used = bool(original[bitmap+((ch-1)%128)//8] & (1 << ((ch-1)%8)))
                rec = original[addr:addr+CHANNEL_SIZE]
                if used and rec[0x18] == 1 and rec[0x2b] == n:
                    raise errors.RadioError('RX Group %d is used by channel %d; reassign that channel first' % (n,ch))
            b[GROUP_COUNTS+n-1] = 0xff
            b[pos:pos+GROUP_SIZE] = b'\xff'*GROUP_SIZE
        else:
            nm = str(mem.name or '').strip()
            if not nm or len(nm.encode('latin-1','replace')) > 16:
                raise errors.RadioError('RX Group name must be 1 to 16 characters')
            default_members = ','.join(str(x) for x in old['members']) if old else ''
            raw = str(_extra(mem, 'members', default_members) or '').strip()
            try:
                members = [int(x.strip()) for x in raw.split(',') if x.strip()]
            except ValueError:
                raise errors.RadioError('Group members must be comma-separated contact slot numbers')
            if len(members) > 32 or len(members) != len(set(members)):
                raise errors.RadioError('RX Group allows up to 32 distinct contacts')
            for ref in members:
                if not 1 <= ref <= 1024 or not self._contact_record(ref, original):
                    raise errors.RadioError('RX Group references missing contact slot %s' % ref)
            rec = bytearray(b[pos:pos+GROUP_SIZE]) if old else bytearray(b'\xff'*GROUP_SIZE)
            rec[:16] = _encode_name(nm)
            rec[16:80] = b'\xff'*64
            for j, ref in enumerate(members):
                rec[16+2*j:18+2*j] = int(ref).to_bytes(2,'little')
            b[pos:pos+GROUP_SIZE] = rec
            b[GROUP_COUNTS+n-1] = len(members)+1
        self._update_collection(original, b)

    def _set_zone(self, n, mem):
        # RadioFoundry CPS specification 7.3.4: preserve the existing layout,
        # bitmap, and every byte outside this one existing zone record.
        n = int(n)
        original = self._data()
        old = self._zone_record(n, original)
        if not 1 <= n <= MAX_ZONES:
            raise errors.InvalidMemoryLocation(n)
        if mem.empty:
            raise errors.RadioError('Zone deletion is not supported; remove its members instead')
        cap = 80 if original[Z_LAYOUT] <= 4 else 16
        pos = Z_DATA + (n-1)*(16+cap*2)
        slot = n-1
        creating = old is None
        if creating:
            if original[Z_BITMAP+slot//8] & (1<<(slot%8)):
                raise errors.RadioError('Allocated zone record is malformed; no change made')
            old = {'name':'', 'members':[], 'capacity':cap}
        nm = str(mem.name or '').strip()
        try:
            encoded = nm.encode('latin-1')
        except UnicodeEncodeError:
            raise errors.RadioError('Zone name must use Latin-1 characters')
        if not 1 <= len(encoded) <= 16 or any(c < 32 or c == 255 for c in encoded):
            raise errors.RadioError('Zone name must be 1 to 16 printable characters')
        try:
            members = [int(v.strip()) for v in str(_extra(mem,'members',','.join(map(str,old['members'])))).split(',') if v.strip()]
        except ValueError:
            raise errors.RadioError('Zone members must be channel slot numbers')
        if len(members) > cap or len(members) != len(set(members)):
            raise errors.RadioError('Zone capacity is %d channels' % cap)
        # Avoid silently rewriting a malformed/unknown existing record.
        raw = []
        for i in range(cap):
            ref = _u16(original, pos+16+2*i)
            if ref == 0:
                break
            raw.append(ref)
        if not creating and raw != old['members']:
            raise errors.RadioError('Zone contains unrecognized references; no change made')
        if creating or members != old['members']:
            for ref in members:
                if not 1 <= ref <= MAX_CHANNELS:
                    raise errors.RadioError('Invalid zone channel slot %d' % ref)
                bitmap, _ = channel_addr(ref)
                if not original[bitmap+((ref-1)%128)//8] & (1<<((ref-1)%8)):
                    raise errors.RadioError('Zone references empty channel slot %d' % ref)
        b = bytearray(original)
        if creating:
            b[Z_BITMAP+slot//8] |= 1<<(slot%8)
            b[pos:pos+16+cap*2] = b'\x00'*(16+cap*2)
        if nm != old['name']:
            b[pos:pos+16] = encoded.ljust(16,b'\xff')
        if members != old['members']:
            # Write only the membership array. Preserve its existing padding
            # beyond the new terminator; clear removed live references.
            for i, ref in enumerate(members):
                b[pos+16+2*i:pos+18+2*i] = ref.to_bytes(2,'little')
            if len(members) < cap:
                stop = max(len(old['members']), len(members)+1)
                b[pos+16+2*len(members):pos+16+2*stop] = b'\x00'*(2*(stop-len(members)))
        if (b[Z_LAYOUT] <= 4) != (original[Z_LAYOUT] <= 4):
            raise errors.RadioError('Zone edit would change the detected layout; no change made')
        if self._zone_record(n,b) != {'number':n,'name':nm,'members':members,'capacity':cap}:
            raise errors.RadioError('Zone serialization verification failed')
        self._update_collection(original,b)

    def _zone_record(self, n, b=None):
        if not 1 <= int(n) <= MAX_ZONES:
            return None
        if b is None:
            b = self._data()
        slot = int(n)-1
        if not b[Z_BITMAP+slot//8] & (1<<(slot%8)):
            return None
        per = 80 if b[Z_LAYOUT] <= 4 else 16
        at = Z_DATA+slot*(16+per*2)
        rec = b[at:at+16+per*2]
        if rec[0] in (0, 255):
            return None
        members=[]
        for i in range(per):
            ref = _u16(rec,16+2*i)
            if not ref:
                break
            if 1 <= ref <= MAX_CHANNELS:
                members.append(ref)
        return {'number':int(n), 'name':_clean_name(rec[:16]),
                'members':members, 'capacity':per}

    def get_sub_devices(self):
        """Expose the SAME codeplug through PocketCHIRP DMR collection views.

        All views delegate to this root instance, so a CHIRP offline edit
        modifies only this one image. Nothing initiates another hardware read.
        """
        return [_RFChannelsView(self), _RFContactsView(self), _RFGroupsView(self),
                _RFGroupMembersView(self), _RFZonesView(self),
                _RFZoneMembersView(self), _RFIdsView(self)]

    def get_features(self):
        f = chirp_common.RadioFeatures()
        f.has_settings = True
        f.has_name = True
        f.has_mode = True
        f.has_offset = True
        f.has_ctone = True
        f.has_rx_dtcs = True
        f.has_dtcs_polarity = True
        f.has_cross = True
        f.has_bank = False
        f.has_sub_devices = True
        f.can_delete = True
        f.memory_bounds = (1, 1024)
        f.valid_modes = (['FM','NFM','DMR','P25','NXDN','YSF','DMR-AES'] if self.RF_ALLOW_EXTENDED_MODES
                         else ['FM','NFM','DMR'])
        if self.RF_ALLOW_TETRA:
            f.valid_modes = f.valid_modes + ['TETRA TMO', 'TETRA DMO']
        f.valid_tmodes = ['','Tone','TSQL','DTCS','Cross']
        f.valid_cross_modes = ['Tone->Tone','DTCS->DTCS','Tone->DTCS','DTCS->Tone',
                               'Tone->','->Tone','DTCS->','->DTCS']
        f.valid_duplexes = ['', '+', '-', 'split', 'off']
        f.valid_skips = ['', 'S']
        f.valid_name_length = 16
        f.valid_bands = list(self.RF_BANDS)
        return f

    def get_memory(self, number):
        n = int(number)
        if not 1 <= n <= MAX_CHANNELS:
            raise errors.InvalidMemoryLocation(n)
        used, r = self._channel(n)
        m = chirp_common.Memory(number=n, empty=not used)
        if not used:
            m.extra = RadioSettingGroup('rf','RadioFoundry')
            _rf_fields(m.extra,None)
            for key,label,value,lo,hi in (
                ('rf_power','Power level (0=Default, 10=Max)',0,0,10),
                ('color_code','DMR Color Code',1,0,15),('timeslot','DMR Time Slot',1,1,2),
                ('tx_contact','TX Contact number',0,0,1024),('rx_group','RX Group List number',0,0,76),
                ('rf_p25_rx_nac','P25 RX NAC (decimal; 3966=Any)',0x293,0,4095),
                ('rf_p25_tx_nac','P25 TX NAC (decimal)',0x293,0,4095),
                ('rf_nxdn_rx_ran','NXDN RX RAN (0=Any)',0,0,63),('rf_nxdn_tx_ran','NXDN TX RAN',1,0,63)):
                m.extra.append(_int_setting(key,label,value,lo,hi))
            for key,label in (('rf_p25_selective','P25 Selective Squelch'),
                ('rf_nxdn_4800','NXDN 4800 bps (off=9600)'),('rf_nxdn_selective','NXDN Selective Squelch')):
                m.extra.append(RadioSetting(key,label,RadioSettingValueBoolean(False)))
            return m
        rx, tx = _frequency(r[0x10:0x14]), _frequency(r[0x14:0x18])
        if rx is None or tx is None:
            m.empty = True
            m.immutable = ["empty", "name", "freq", "mode"]
            return m
        m.name = _clean_name(r[:16])
        m.freq = rx
        mode, tag = self._mode(n, r, self._entries)
        m.mode = mode
        rxonly = True if mode in TETRA_MODES else ((not bool(tag['flags']&1)) if tag and mode in ('P25','NXDN','YSF','DMR-AES') else _rx_only(r))
        if rxonly:
            m.duplex = 'off'
        elif rx == tx:
            m.duplex = ''
        elif abs(tx-rx) < 10000000:
            m.duplex = '+' if tx > rx else '-'
            m.offset = abs(tx-rx)
        else:
            m.duplex = 'split'
            m.offset = tx
        m.skip = 'S' if r[0x33]&0x30 else ''
        if mode in ('FM','NFM'):
            rt, tt = _tone(r[0x20:0x22]), _tone(r[0x22:0x24])
            if tt and not rt:
                if tt.startswith('D'):
                    m.tmode = 'Cross'
                    m.cross_mode = 'DTCS->'
                else:
                    m.tmode = 'Tone'
            elif tt and rt:
                if tt.startswith('D') and rt.startswith('D') and tt[:4] == rt[:4]:
                    m.tmode = 'DTCS'
                elif tt == rt and not tt.startswith('D'):
                    m.tmode = 'TSQL'
                else:
                    m.tmode = 'Cross'
                    m.cross_mode = ('DTCS' if tt.startswith('D') else 'Tone')+'->'+('DTCS' if rt.startswith('D') else 'Tone')
            elif rt:
                m.tmode = 'Cross'
                m.cross_mode = '->'+('DTCS' if rt.startswith('D') else 'Tone')
            if tt.startswith('D'):
                m.dtcs = int(tt[1:4])
                m.dtcs_polarity = ('R' if tt.endswith('I') else 'N')+('R' if rt.endswith('I') else 'N')
            elif tt:
                m.rtone = float(tt)
            if rt.startswith('D'):
                m.rx_dtcs = int(rt[1:4])
            elif rt:
                m.ctone = float(rt)
        ex = RadioSettingGroup('rf', 'RadioFoundry')
        ex.append(_int_setting('rf_power', 'Power level (0=Default, 1=Min, 3=Low, 6=Mid, 9=High, 10=Max)', r[0x19] if r[0x19]<=10 else 0, 0, 10))
        if mode in ('DMR','DMR-AES'):
            # PocketCHIRP DMR tab uses these conventional field identifiers.
            # The beta3 rf_* identifiers were not recognized by the DMR editor.
            ex.append(_int_setting('color_code', 'DMR Color Code', r[0x2c]&15, 0, 15))
            ex.append(_int_setting('timeslot', 'DMR Time Slot', 2 if r[0x31]&0x40 else 1, 1, 2))
            ci = _u16(r, 0x2e) if _u16(r,0x2e) <= 1024 else 0
            gi = r[0x2b] if r[0x2b] <= 76 else 0
            ex.append(_int_setting('tx_contact', 'TX Contact number', ci, 0, 1024))
            ex.append(_int_setting('rx_group', 'RX Group List number', gi, 0, 76))
            if ci:
                cr = self._contact_record(ci)
                if cr:
                    ex.append(_ro('tx_contact_name', 'TX Contact name', cr['name']))
            if gi:
                gr = self._group_record(gi)
                if gr:
                    ex.append(_ro('rx_group_name', 'RX Group name', gr['name']))
        if tag and mode == 'P25':
            q = tag['params'].ljust(5, b'\x00')
            ex.append(_ro('rf_p25kind','P25 type', 'Trunked (read only)' if tag['kind']==3 else 'Conventional'))
            if tag['kind']==2:
                ex.append(_int_setting('rf_p25_rx_nac', 'P25 RX NAC (decimal; 3966=Any)',
                                       _signed_nac(_u16(q,1), 0x293),0,4095))
                ex.append(_int_setting('rf_p25_tx_nac', 'P25 TX NAC (decimal)',
                                       _signed_nac(_u16(q,3), 0x293),0,4095))
                ex.append(RadioSetting('rf_p25_selective', 'P25 Selective Squelch',RadioSettingValueBoolean(bool(q[0]&1))))
        if tag and mode == 'NXDN':
            q = tag['params'].ljust(3,b'\x00')
            ex.append(_int_setting('rf_nxdn_rx_ran','NXDN RX RAN (0=Any)', q[1] if q[1]<=63 else 0,0,63))
            ex.append(_int_setting('rf_nxdn_tx_ran','NXDN TX RAN', (q[2]&63) if q[2]&0x80 else (q[1] or 1),0,63))
            ex.append(RadioSetting('rf_nxdn_4800','NXDN 4800 bps (off=9600)',RadioSettingValueBoolean(bool(q[0]&4))))
            ex.append(RadioSetting('rf_nxdn_selective','NXDN Selective Squelch',RadioSettingValueBoolean(bool(q[0]&1))))
        _rf_fields(ex,tag)
        if mode in TETRA_MODES:
            ex.append(_ro('rf_tetra_rx_only', 'TETRA mode', 'Receive-only (TMO/DMO; PTT locked; base DMR RX-only)'))
        if tag and tag['kind'] not in MODES:
            label = {5: 'DMR AES', 12: 'TETRA TMO', 13: 'TETRA DMO', 103: 'YSF'}.get(tag['kind'], 'Kind %d' % tag['kind'])
            ex.append(_ro('pc_preserved_mode', 'Firmware mode (read only)', label))
        m.extra = ex
        if tag and tag['kind'] not in (2, 4, 5, 12, 13, 103):
            m.immutable = ['name','freq','duplex','offset','mode','tmode','rtone','ctone','dtcs','rx_dtcs','cross_mode','skip']
        return m

    def set_memory(self, mem):
        """Edit a shared offline image; actual radio WRITE is separately guarded."""
        n = int(mem.number)
        if not 1 <= n <= 1024:
            raise errors.InvalidMemoryLocation(n)
        b = bytearray(self._data())
        before = bytes(b)
        bitmap, addr = channel_addr(n)
        bit = 1<<((n-1)%8)
        slot = bitmap + ((n-1)%128)//8
        r = bytearray(b[addr:addr+CHANNEL_SIZE])
        old_tag = _tag(n, r, _kv_entries(b)) if b[slot] & bit else None
        if old_tag and old_tag['kind'] not in (2, 4, 5, 12, 13, 103):
            raise errors.RadioError('Trunked and unsupported RadioFoundry mode records are read-only')
        if mem.empty:
            for zone in range(1, MAX_ZONES + 1):
                item = self._zone_record(zone, before)
                if item and n in item['members']:
                    raise errors.RadioError('Channel %d is assigned to zone %s; remove it from the zone first' % (n, item['name']))
            b[slot] &= ~bit
            # Keep unknown channel bytes; mark the unused slot and remove tag.
            if old_tag:
                _kv_replace(b,0x400+n-1,None)
            if b != before:
                self._rf_write_armed = True
                self._rf_original_image = _rf_capture_edit(before, bytes(b), self.RF_PROFILE_KEY)
            self._mmap = memmap.MemoryMapBytes(bytes(b))
            self.process_mmap()
            return
        if not 1 <= mem.freq < 1000000000:
            raise errors.RadioError('Invalid receive frequency')
        mode = mem.mode
        allowed_bands = self.RF_BANDS + (TETRA_RX_BANDS if mode in TETRA_MODES else ())
        if not any(low <= mem.freq <= high for low,high in allowed_bands):
            raise errors.RadioError('Wrong RF band: %s MHz is outside selected %s model' %
                                    (mem.freq/1000000, self.RF_BAND_NAME))
        if mode not in ('FM','NFM','DMR','P25','NXDN','YSF','DMR-AES','TETRA TMO','TETRA DMO'):
            raise errors.RadioError('Unsupported RadioFoundry mode: %s' % mode)
        # The MD-380 HR_C5000 firmware's public default config disables
        # P25/NXDN because RX air-interface decoding is not implemented.
        # Preserve existing tags for image round-trip; don't offer unsafe
        # creation of new P25/NXDN channels on unverified hardware.
        if mode in TETRA_MODES and not self.RF_ALLOW_TETRA and not (old_tag and MODES.get(old_tag['kind']) == mode):
            raise errors.RadioError('Creating %s on selected RadioFoundry board is disabled: '
                                    'TETRA RX firmware is not published for this board' % mode)
        if mode in ('P25','NXDN','YSF','DMR-AES') and not self.RF_ALLOW_EXTENDED_MODES and not (old_tag and
                MODES.get(old_tag['kind']) == mode):
            raise errors.RadioError('Creating %s on selected RadioFoundry board is disabled: '
                                    'mode capability is not verified for this board' % mode)
        if mem.duplex=='off':
            tx = (_frequency(r[0x14:0x18]) or mem.freq) if b[slot]&bit else mem.freq  # preserve only allocated RX-only TX bytes
            rxonly = True
        elif mem.duplex=='+':
            tx = mem.freq+mem.offset
            rxonly = False
        elif mem.duplex=='-':
            tx = mem.freq-mem.offset
            rxonly = False
        elif mem.duplex=='split':
            tx = mem.offset
            rxonly = False
        else:
            tx = mem.freq
            rxonly = False
        if mode in TETRA_MODES:
            tx = mem.freq
            rxonly = True
        if not (b[slot] & bit) or all(x==255 for x in r):
            r = bytearray(56)
            r[:16]=b'\xff'*16
            r[0x20:0x24]=b'\xff'*4
        r[:16] = _encode_name(mem.name)
        r[0x10:0x14]=_freq_bytes(mem.freq)
        r[0x14:0x18]=_freq_bytes(tx)
        # A tagged channel with base-record flag 1 is also a real FM/DMR
        # channel; keep that independent mode during metadata edits.
        if not (old_tag and old_tag['flags']&2 and MODES.get(old_tag['kind'])==mode):
            r[0x18] = 1 if mode in ('DMR','P25','NXDN','YSF','DMR-AES','TETRA TMO','TETRA DMO') else 0
        original_power = r[0x19]
        shown_power = original_power if original_power <= 10 else 0
        edited_power = int(_extra(mem,'rf_power',shown_power))
        if edited_power != shown_power:
            r[0x19] = edited_power
        orig_skip = bool(r[0x33]&0x30)
        skip_bits = (r[0x33]&0x30) if (mem.skip=='S')==orig_skip else (0x20 if mem.skip=='S' else 0)
        old_bw = r[0x33]&2
        bw_bits = old_bw if old_tag and old_tag['flags']&2 and MODES.get(old_tag['kind'])==mode else (2 if mode=='FM' else 0)
        old_rx_bit = r[0x33]&4
        rx_bits = old_rx_bit if old_tag and old_tag['flags']&2 and MODES.get(old_tag['kind'])==mode else (4 if rxonly or mode in ('P25','NXDN','YSF','DMR-AES','TETRA TMO','TETRA DMO') else 0)
        r[0x33] = (r[0x33]&~0x36) | bw_bits | rx_bits | skip_bits
        if mode in ('FM','NFM'):
            rt = tt = ''
            pol = mem.dtcs_polarity or 'NN'
            if mem.tmode in ('Tone','TSQL'):
                tt = str(mem.rtone)
            if mem.tmode=='TSQL':
                rt = str(mem.ctone)
            if mem.tmode=='DTCS':
                tt = 'D%03d%s'%(mem.dtcs, 'I' if pol[0]=='R' else 'N')
                rt = 'D%03d%s'%(mem.rx_dtcs, 'I' if pol[1]=='R' else 'N')
            if mem.tmode=='Cross':
                left, right = mem.cross_mode.split('->')
                if left=='Tone':tt=str(mem.rtone)
                if left=='DTCS':tt='D%03d%s'%(mem.dtcs,'I' if pol[0]=='R' else 'N')
                if right=='Tone':rt=str(mem.ctone)
                if right=='DTCS':rt='D%03d%s'%(mem.rx_dtcs,'I' if pol[1]=='R' else 'N')
            r[0x20:0x22] = _tone_bytes(rt)
            r[0x22:0x24] = _tone_bytes(tt)
        elif mode in ('DMR','DMR-AES'):
            cc = int(_extra(mem,'color_code',_extra(mem,'rf_cc',r[0x2c]&15)))
            ts = int(_extra(mem,'timeslot',_extra(mem,'rf_ts',2 if r[0x31]&0x40 else 1)))
            original_contact = _u16(r,0x2e)
            shown_contact = original_contact if original_contact <= 1024 else 0
            contact = int(_extra(mem,'tx_contact',_extra(mem,'rf_contact',shown_contact)))
            original_group = r[0x2b]
            shown_group = original_group if original_group <= 76 else 0
            group = int(_extra(mem,'rx_group',_extra(mem,'rf_group',shown_group)))
            r[0x2c]=(r[0x2c]&0xf0)|(cc&15)
            r[0x31]=(r[0x31]&~0x40)|(0x40 if ts==2 else 0)
            if contact != shown_contact:
                r[0x2e:0x30]=contact.to_bytes(2,'little')
            if group != shown_group:
                r[0x2b]=group
        b[slot] |= bit
        b[addr:addr+CHANNEL_SIZE] = r
        if mode in ('P25','NXDN'):
            kind = 2 if mode=='P25' else 4
            q = bytearray(old_tag['params'] if old_tag and old_tag['kind']==kind else b'')
            minlen = 5 if kind==2 else 3
            if len(q) < minlen:q.extend(b'\x00'*(minlen-len(q)))
            if kind == 2:
                old_rx = _signed_nac(_u16(q,1),0x293)
                old_tx = _signed_nac(_u16(q,3),0x293)
                q[0] = (q[0]&~3)|(1 if _extra(mem,'rf_p25_selective',bool(q[0]&1)) else 0)
                q[1:3]=(0x8000|int(_extra(mem,'rf_p25_rx_nac',old_rx))).to_bytes(2,'little')
                q[3:5]=(0x8000|int(_extra(mem,'rf_p25_tx_nac',old_tx))).to_bytes(2,'little')
            else:
                q[0] = ((q[0]&~5) | (1 if _extra(mem,'rf_nxdn_selective',bool(q[0]&1)) else 0) |
                        (4 if _extra(mem,'rf_nxdn_4800',bool(q[0]&4)) else 0))
                q[1] = int(_extra(mem,'rf_nxdn_rx_ran',q[1] if q[1]<=63 else 0))
                q[2] = 0x80 | int(_extra(mem,'rf_nxdn_tx_ran',q[2]&63 if q[2]&0x80 else q[1] or 1))
            if old_tag and old_tag['kind']==kind:
                head = bytearray(old_tag['raw'][:old_tag['param_offset']])
                head[2:4] = _name_check(r[:16]).to_bytes(2,'little')
                head[4] = (head[4]&~1) | (0 if rxonly else 1)
            else:
                head = bytearray(bytes([kind, 0xff])+_name_check(r[:16]).to_bytes(2,'little')+bytes([0 if rxonly else 1]))
            _kv_replace(b,0x400+n-1, bytes(head)+q)
        elif mode in TETRA_MODES:
            kind = TETRA_KINDS[mode]
            val = bytes([kind, 0xff]) + _name_check(r[:16]).to_bytes(2,'little') + b'\x00'
            if not old_tag or val != old_tag['raw']:
                _kv_replace(b,0x400+n-1,val)
        elif mode in ('YSF','DMR-AES'):
            val = _rf_mode_tag(mem,r,old_tag,_kv_entries(b),rxonly)
            if not old_tag or val != old_tag['raw']:
                _kv_replace(b,0x400+n-1,val)
        elif old_tag or (not (before[slot]&bit) and 0x400+n-1 in (_kv_entries(b) or {})):
            _kv_replace(b,0x400+n-1,None)
        if b != before:
            self._rf_write_armed = True
            self._rf_original_image = _rf_capture_edit(before, bytes(b), self.RF_PROFILE_KEY)
        self._mmap = memmap.MemoryMapBytes(bytes(b))
        self.process_mmap()

    def get_settings(self):
        b = self._data()
        out = RadioSettings()
        info = RadioSettingGroup('info','RadioFoundry / MD-380 / MD-380G')
        info.append(_ro('band','Physical RF band',self.RF_BAND_NAME))
        info.append(_ro('gps','GPS','Optional radio hardware; availability not encoded in CPS info'))
        info.append(_ro('driver','Driver revision',REVISION))
        info.append(_ro('baud','Transport','USB CDC-ACM / 115200 8N1 / open-firmware CPS'))
        info.append(_ro('safety','WRITE safety','BETA: guarded digital tables; readback verified'))
        info.append(_ro('kv','Extended mode sector','VALID' if self._entries is not None else 'NOT VALID'))
        info.append(_ro('size','Image bytes',IMAGE_SIZE))
        out.append(info)
        used_modes = {'FM':0,'NFM':0,'DMR':0,'P25':0,'NXDN':0}
        for n in range(1,1025):
            used,r=self._channel(n,b)
            if used and _frequency(r[0x10:0x14]) is not None:
                mode,_=self._mode(n,r,self._entries)
                used_modes[mode]=used_modes.get(mode,0)+1
        stats = RadioSettingGroup('counts','Channel modes')
        for typ, count in used_modes.items():
            stats.append(_ro('count_'+typ,typ,count))
        out.append(stats)
        zones = RadioSettingGroup('zones','Zones (edit through Zones)')
        per = 80 if b[Z_LAYOUT] <= 4 else 16
        recsize = 16+per*2
        for slot in range(MAX_ZONES):
            if not (b[Z_BITMAP+slot//8]&(1<<(slot%8))):continue
            start=Z_DATA+slot*recsize
            r=b[start:start+recsize]
            if r[0] in (0,255):continue
            name=_clean_name(r[:16])
            nums=[]
            for i in range(per):
                ch=_u16(r,16+2*i)
                if ch==0:break
                if 1<=ch<=1024:nums.append(ch)
            zones.append(_ro('zone_%d'%slot,'Zone %d: %s'%(slot+1,name),'%d channel(s): %s' % (len(nums),','.join(map(str,nums)))))
        out.append(zones)
        contacts = RadioSettingGroup('contacts','DMR contacts (edit through Digital Contacts)')
        found=0
        for i in range(1,1025):
            pos=C_ADDR+(i-1)*C_SIZE
            r=b[pos:pos+C_SIZE]
            if r[0] in (0,255) or r[0x14]>2:continue
            # BCD stored big-endian for contact ID
            digits=_bcd_to_int(r[0x10:0x14][::-1])
            if digits is None or not digits:continue
            contacts.append(_ro('contact_%d'%i,'#%d %s'%(i,_clean_name(r[:16])),
                                '%s ID %d'%(['Group','Private','All'][r[0x14]],digits)))
            found+=1
            if found>=80:
                contacts.append(_ro('contacts_more','Note','Only first 80 shown; data preserved'))
                break
        out.append(contacts)
        groups = RadioSettingGroup('rxgroups', 'DMR RX group lists (edit through RX Group Lists)')
        for n in range(1, 77):
            count = b[GROUP_COUNTS+n-1]
            if count in (0, 255):
                continue
            pos = GROUP_ADDR+(n-1)*GROUP_SIZE
            record = b[pos:pos+GROUP_SIZE]
            name = _clean_name(record[:16])
            members = []
            for j in range(min(count-1, 32)):
                ref = _u16(record, 16+2*j)
                if not 1 <= ref <= 1024:
                    break
                members.append(ref)
            groups.append(_ro('rxgroup_%d'%n, '#%d %s'%(n, name or '(unnamed)'),
                              'Contact numbers: '+(','.join(map(str, members)) or '(none)')))
        out.append(groups)
        return out

    def set_settings(self, settings):
        raise errors.RadioError('RadioFoundry radio-wide settings are read-only in beta; edit existing zones through the Zones collection; no changes made')


# --- PocketCHIRP DMR tab projections (CHIRP subdevice contract) ---
# These are views, not new clone-mode drivers. They share the root image and
# may NEVER initiate a radio read or WRITE. Non-channel collections are
# deliberately read-only until a hardware-verified editor is implemented.
class _RFView(chirp_common.CloneModeRadio):
    VENDOR = 'TYT' + ""  # internal view, not a catalog entry
    MODEL = 'MD-380' + ""  # internal view, not a catalog entry
    VARIANT = 'Collection' + ""  # internal view, not a catalog entry
    _memsize = IMAGE_SIZE
    START = 1
    END = 1
    NAME_LIMIT = 16

    def __init__(self, parent):
        self.parent = parent
        self._mmap = parent._mmap
        self.pipe = None
        self.status_fn = None
        self._cached_map = None
        self._cached_image = None

    def _image(self):
        # One 1.18 MB snapshot per editor view; don't repack the image for each
        # contact/member/zone row. An offline edit replaces parent._mmap.
        if self._cached_map is not self.parent._mmap or self._cached_image is None:
            self._cached_image = self.parent._data()
            self._cached_map = self.parent._mmap
        return self._cached_image

    def get_features(self):
        f = chirp_common.RadioFeatures()
        f.has_sub_devices = False
        f.has_settings = False
        f.has_bank = False
        f.has_name = True
        f.has_mode = False
        f.has_offset = False
        f.has_tuning_step = False
        f.has_ctone = False
        f.has_dtcs = False
        f.has_rx_dtcs = False
        f.has_dtcs_polarity = False
        f.has_cross = False
        f.has_comment = False
        f.valid_modes = ['FM']
        f.valid_duplexes = ['']
        f.valid_tmodes = ['']
        f.valid_skips = ['']
        f.valid_bands = list(self.parent.RF_BANDS)
        f.valid_name_length = self.NAME_LIMIT
        f.memory_bounds = (self.START,self.END)
        f.can_delete = False
        return f

    def _row(self, n, name='', empty=False):
        mem = chirp_common.Memory(number=int(n), empty=bool(empty))
        mem.name = str(name or '')[:self.NAME_LIMIT]
        mem.freq = self.parent.RF_DUMMY_FREQ  # UI placeholder; not a channel frequency
        mem.duplex = ''
        mem.mode = 'FM'  # metadata, not an RF channel
        mem.extra = RadioSettingGroup('rf_collection', 'RadioFoundry DMR collection')
        mem.immutable = ['name', 'freq', 'duplex', 'offset', 'mode',
                         'tmode', 'rtone', 'ctone', 'dtcs', 'rx_dtcs',
                         'cross_mode', 'skip', 'empty']
        return mem

    def _ro(self, mem, key, label, value):
        mem.extra.append(_ro(key, label, value))

    def set_memory(self, mem):
        raise errors.RadioError('%s is read-only in RadioFoundry WRITE beta; no change made' % self.VARIANT)

    def erase_memory(self, number):
        raise errors.RadioError('%s cannot be erased in RadioFoundry WRITE beta' % self.VARIANT)

    def sync_out(self):
        raise errors.RadioError('RadioFoundry WRITE is disabled')


class _RFChannelsView(_RFView):
    VARIANT = 'Channels' + ""  # internal view, not a catalog entry
    END = MAX_CHANNELS

    def get_features(self):
        f = self.parent.get_features()
        f.has_sub_devices = False
        f.has_settings = False
        return f

    def get_memory(self, number):
        return self.parent.get_memory(number)

    def set_memory(self, mem):
        self.parent.set_memory(mem)
        self._mmap = self.parent._mmap

    def erase_memory(self, number):
        mem = self.get_memory(number)
        mem.empty = True
        self.set_memory(mem)

    def pocketchirp_export_native_numbers(self):
        # Materialize every native slot, including unallocated channels.
        return range(1, MAX_CHANNELS + 1)


class _RFContactsView(_RFView):
    VARIANT = 'Digital Contacts' + ""  # internal view, not a catalog entry
    END = 1024

    def get_features(self):
        f = super().get_features()
        f.can_delete = True
        return f

    def pocketchirp_export_native_numbers(self):
        b = self._image()
        used = [i for i in range(1, 1025) if self.parent._contact_record(i,b)]
        free = [i for i in range(1, 1025) if not self.parent._contact_record(i,b)][:5]
        return sorted(set(used+free))

    def get_memory(self, number):
        x = self.parent._contact_record(number,self._image())
        if not x:
            m = self._row(number,empty=True)
            m.immutable = [k for k in m.immutable if k not in ('name','empty')]
            m.extra = RadioSettingGroup('rf_collection','DMR contact')
            self._ro(m,'rf_collection_kind','Collection','contact')
            m.extra.append(_int_setting('dmr_id','DMR ID',1,1,16777215))
            m.extra.append(RadioSetting('contact_type','Call type',RadioSettingValueList(['Group','Private','All'],current_index=0)))
            return m
        m = self._row(number, x['name'])
        m.immutable = [k for k in m.immutable if k not in ('name','empty')]
        self._ro(m,'rf_collection_kind','Collection','contact')
        m.extra.append(_int_setting('dmr_id','DMR ID',x['id'],1,16777215))
        m.extra.append(RadioSetting('contact_type','Call type',RadioSettingValueList(['Group','Private','All'],current_index=('Group','Private','All').index(x['type']))))
        return m

    def set_memory(self, mem):
        self.parent._set_contact(mem.number,mem)
        self._mmap = self.parent._mmap
        self._cached_map = None

    def erase_memory(self, number):
        mem = self.get_memory(number)
        mem.empty = True
        self.set_memory(mem)


class _RFGroupsView(_RFView):
    VARIANT = 'RX Group Lists' + ""  # internal view, not a catalog entry
    END = 76

    def get_features(self):
        f = super().get_features()
        f.can_delete = True
        return f

    def pocketchirp_export_native_numbers(self):
        b = self._image()
        used = [i for i in range(1,77) if self.parent._group_record(i,b)]
        free = [i for i in range(1,77) if not self.parent._group_record(i,b)][:5]
        return sorted(set(used+free))

    def get_memory(self, number):
        x = self.parent._group_record(number,self._image())
        m = self._row(number,x['name'] if x else '',empty=not bool(x))
        m.immutable = [k for k in m.immutable if k not in ('name','empty')]
        m.extra = RadioSettingGroup('rf_collection','DMR RX group')
        self._ro(m,'rf_collection_kind','Collection','group')
        members = ','.join(map(str,x['members'])) if x else ''
        m.extra.append(RadioSetting('members','Contact slots (comma-separated)',RadioSettingValueString(0,192,members,autopad=False)))
        return m

    def set_memory(self, mem):
        self.parent._set_rx_group(mem.number,mem)
        self._mmap = self.parent._mmap
        self._cached_map = None

    def erase_memory(self, number):
        mem = self.get_memory(number)
        mem.empty = True
        self.set_memory(mem)


class _RFGroupMembersView(_RFView):
    VARIANT = 'RX Group Members' + ""  # internal view, not a catalog entry
    END = 76*32

    def get_features(self):
        f = super().get_features()
        f.can_delete = True
        return f

    def pocketchirp_export_native_numbers(self):
        out = []
        b = self._image()
        for n in range(1,77):
            x = self.parent._group_record(n,b)
            if x:
                out.extend((n-1)*32+i+1 for i in range(min(32,len(x['members'])+1)))
        return out or [1]

    def get_memory(self, number):
        n = int(number)
        if not 1 <= n <= self.END:
            raise errors.InvalidMemoryLocation(n)
        grp, idx = divmod(n-1,32)
        b = self._image()
        x = self.parent._group_record(grp+1,b)
        if not x:
            return self._row(n,empty=True)
        in_use = idx < len(x['members'])
        contact_num = x['members'][idx] if in_use else 0
        m = self._row(n, 'G%02d Slot %02d' % (grp+1,idx+1), empty=not in_use)
        m.immutable = [key for key in m.immutable if key != 'empty']
        m.extra = RadioSettingGroup('rf_collection','RX group membership')
        m.extra.append(_int_setting('contact','Contact slot number',contact_num,0,1024))
        if in_use:
            self._ro(m,'group_name','RX Group name',x['name'])
            c = self.parent._contact_record(contact_num,b)
            if c:
                self._ro(m,'contact_name','Contact name',c['name'])
        return m

    def set_memory(self, mem):
        n = int(mem.number)
        if not 1 <= n <= self.END:
            raise errors.InvalidMemoryLocation(n)
        group, idx = divmod(n-1,32)
        group += 1
        x = self.parent._group_record(group)
        if not x:
            raise errors.RadioError('Create the RX Group before editing its member slots')
        members = list(x['members'])
        if idx > len(members):
            raise errors.RadioError('RX Group members must be contiguous; edit the next empty slot')
        if mem.empty:
            if idx < len(members):
                members.pop(idx)
        else:
            ref = int(_extra(mem,'contact',0))
            if not 1 <= ref <= 1024 or not self.parent._contact_record(ref):
                raise errors.RadioError('RX Group member must reference an existing DMR contact')
            if idx == len(members):
                members.append(ref)
            else:
                members[idx] = ref
        # Delegate all validation and serialization to the group-table writer.
        row = chirp_common.Memory(number=group,empty=False)
        row.name = x['name']
        row.extra = RadioSettingGroup('rf_collection','RX group')
        row.extra.append(RadioSetting('members','Contact slots',RadioSettingValueString(0,192,','.join(map(str,members)),autopad=False)))
        self.parent._set_rx_group(group,row)
        self._mmap = self.parent._mmap
        self._cached_map = None

    def erase_memory(self, number):
        mem = self.get_memory(number)
        mem.empty = True
        self.set_memory(mem)


class _RFZonesView(_RFView):
    VARIANT = 'Zones' + ""  # internal view, not a catalog entry
    END = MAX_ZONES

    def pocketchirp_export_native_numbers(self):
        return range(1, MAX_ZONES + 1)

    def get_memory(self, number):
        b = self._image()
        x = self.parent._zone_record(number, b)
        slot = int(number)-1
        if not x and b[Z_BITMAP+slot//8] & (1<<(slot%8)):
            return self._row(number, empty=True)  # malformed allocated slot: read-only
        if not x:
            x = {'name':'', 'members':[], 'capacity':80 if b[Z_LAYOUT] <= 4 else 16}
            m = self._row(number, empty=True)
        else:
            m = self._row(number, x['name'])
        m.immutable = [k for k in m.immutable if k != 'name' and not (k == 'empty' and m.empty)]
        self._ro(m,'rf_collection_kind','Collection','zone')
        self._ro(m,'rf_zone_capacity','Maximum channel members',x['capacity'])
        m.extra.append(RadioSetting('members','Channel slots',RadioSettingValueString(0,400,','.join(map(str,x['members'])),autopad=False)))
        self._ro(m,'a_count','Channel members',len(x['members']))
        self._ro(m,'b_count','B members (not used by RadioFoundry)',0)
        return m


    def set_memory(self, mem):
        self.parent._set_zone(mem.number,mem)
        self._mmap = self.parent._mmap
        self._cached_map = None


class _RFZoneMembersView(_RFView):
    VARIANT = 'Zone Members A/B' + ""  # internal view, not a catalog entry
    END = MAX_ZONES*80

    def pocketchirp_export_native_numbers(self):
        out=[]
        b=self._image()
        for n in range(1,MAX_ZONES+1):
            x=self.parent._zone_record(n,b)
            if x:
                out.extend((n-1)*80+i+1 for i in range(len(x['members'])))
        return out or [1]

    def get_memory(self, number):
        n=int(number)
        if not 1 <= n <= self.END:
            raise errors.InvalidMemoryLocation(n)
        slot, idx=divmod(n-1,80)
        x=self.parent._zone_record(slot+1,self._image())
        if not x or idx >= len(x['members']):
            return self._row(n,empty=True)
        ref=x['members'][idx]
        m=self._row(n,'Z%02d Slot %02d' % (slot+1,idx+1))
        self._ro(m,'zone_name','Zone name',x['name'])
        self._ro(m,'a_channel','Channel #',ref)
        self._ro(m,'b_channel','B side (not used)',0)
        return m


class _RFIdsView(_RFView):
    VARIANT = 'DMR Radio IDs' + ""  # internal view, not a catalog entry
    END = 1

    def pocketchirp_export_native_numbers(self):
        return [1]

    def get_memory(self, number):
        if int(number) != 1:
            raise errors.InvalidMemoryLocation(number)
        b=self._image()
        name=_clean_name(b[0xE0:0xE8])
        ident=_bcd_to_int(b[0xE8:0xEC][::-1])
        if not ident or ident>0xFFFFFF:
            return self._row(1,empty=True)
        m=self._row(1,name or 'Primary DMR ID')
        self._ro(m,'dmr_id','DMR ID',ident)
        return m


class TYTMD380RadioFoundryVHF(TYTMD380RadioFoundryUHF):
    """VHF MD-380 or MD-380G, same CPS layout and optional GPS support."""
    VARIANT = 'RadioFoundry VHF (GPS/No GPS) WRITE beta' + ""  # internal view, not a catalog entry
    RF_BANDS = ((136000000, 174000000),)
    RF_BAND_NAME = 'VHF 136-174 MHz'
    RF_DUMMY_FREQ = 146520000


# Every entry below has exact Debug Link board verification before CPS access.

@directory.register
class BaofengDM1701RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Baofeng'
    MODEL = 'DM-1701'
    VARIANT = 'RadioFoundry (USB)'
    RF_BOARD_NAMES = ('DM-1701',)
    RF_EXPECT_TYPES = (8, 10)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'dm1701:BaofengDM1701RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])dm-?1701(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class RetevisRT84RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Retevis'
    MODEL = 'RT84'
    VARIANT = 'RadioFoundry (USB)'
    RF_BOARD_NAMES = ('DM-1701',)
    RF_EXPECT_TYPES = (8, 10)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'dm1701:RetevisRT84RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])rt-?84(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class BaofengDM1801ProRadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Baofeng'
    MODEL = 'DM-1801 Pro'
    VARIANT = 'RadioFoundry (cable)'
    RF_BOARD_NAMES = ('DM-1801 Pro', 'DM-1801Pro')
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 7340032
    RF_WINDOW_SIZE = 1179648
    RF_PROFILE_KEY = 'dm1801pro:BaofengDM1801ProRadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])dm-?1801-?pro(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 470000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_ALLOW_TETRA = True
    RF_TRANSPORT_LABEL = 'FTDI programming cable'

@directory.register
class BaofengDM1801RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Baofeng'
    MODEL = 'DM-1801'
    VARIANT = 'RadioFoundry new hardware (cable)'
    RF_BOARD_NAMES = ('DM-1801 Pro', 'DM-1801Pro')
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 7340032
    RF_WINDOW_SIZE = 1179648
    RF_PROFILE_KEY = 'dm1801pro:BaofengDM1801RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])dm-?1801(?!-?pro)(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 470000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'FTDI programming cable'

@directory.register
class RadioddityDB25DProRadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Radioddity'
    MODEL = 'DB25-D PRO'
    VARIANT = 'RadioFoundry (cable)'
    RF_BOARD_NAMES = ('DB25-D', 'DB25-D PRO')
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = None
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'db25d:RadioddityDB25DProRadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])db25-?d-?pro(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_ALLOW_TETRA = True
    RF_TRANSPORT_LABEL = 'K1 programming cable'

@directory.register
class KyderaCDR300UVRadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Kydera'
    MODEL = 'CDR-300UV'
    VARIANT = 'RadioFoundry (cable)'
    RF_BOARD_NAMES = ('DB25-D', 'DB25-D PRO')
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = None
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'db25d:KyderaCDR300UVRadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])cdr-?300uv(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'K1 programming cable'

@directory.register
class TYTMDUV380RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'TYT'
    MODEL = 'MD-UV380'
    VARIANT = 'RadioFoundry (USB)'
    RF_BOARD_NAMES = ('MD-UV380',)
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'mduv380:TYTMDUV380RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])md-?uv380(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class TYTMDUV390RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'TYT'
    MODEL = 'MD-UV390'
    VARIANT = 'RadioFoundry 5 W (USB)'
    RF_BOARD_NAMES = ('MD-UV380',)
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'mduv380:TYTMDUV390RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])md-?uv390(?!-?plus)(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class TYTMDUV390PlusRadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'TYT'
    MODEL = 'MD-UV390 Plus'
    VARIANT = 'RadioFoundry 10 W (USB)'
    RF_BOARD_NAMES = ('MD-UV380 10W',)
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'mduv380:TYTMDUV390PlusRadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])md-?uv390-?plus(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class RetevisRT3SRadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Retevis'
    MODEL = 'RT3S'
    VARIANT = 'RadioFoundry (USB)'
    RF_BOARD_NAMES = ('MD-UV380',)
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'mduv380:RetevisRT3SRadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])rt-?3s(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class TYTMD9600RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'TYT'
    MODEL = 'MD-9600'
    VARIANT = 'RadioFoundry (USB)'
    RF_BOARD_NAMES = ('MD-9600', 'MD9600')
    RF_EXPECT_TYPES = (5,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'md9600:TYTMD9600RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])md-?9600(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class RetevisRT90RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Retevis'
    MODEL = 'RT90'
    VARIANT = 'RadioFoundry (USB)'
    RF_BOARD_NAMES = ('MD-9600', 'MD9600', 'RT90')
    RF_EXPECT_TYPES = (5,)
    RF_FLASH_IDS = (16408,)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'md9600:RetevisRT90RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])rt-?90(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000), (400000000, 480000000))
    RF_BAND_NAME = 'VHF/UHF'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class RetevisRT10RadioFoundry(TYTMD380RadioFoundryUHF):
    VENDOR = 'Retevis'
    MODEL = 'RT10'
    VARIANT = 'RadioFoundry 900 MHz (cable)'
    RF_BOARD_NAMES = ('RT10',)
    RF_EXPECT_TYPES = (6,)
    RF_FLASH_IDS = None
    RF_PHYSICAL_OFFSET = 1114112
    RF_WINDOW_SIZE = 720896
    RF_PROFILE_KEY = 'rt10:RetevisRT10RadioFoundry'
    RF_FILE_HINTS = ('(?<![a-z0-9])rt-?10(?![a-z0-9])',)
    RF_BANDS = ((902000000, 928000000),)
    RF_BAND_NAME = '900 MHz'
    RF_DUMMY_FREQ = 915000000
    RF_ALLOW_EXTENDED_MODES = True
    RF_TRANSPORT_LABEL = 'FTDI programming cable'

@directory.register
class TYTMD390RadioFoundryUHF(TYTMD380RadioFoundryUHF):
    VENDOR = 'TYT'
    MODEL = 'MD-390'
    VARIANT = 'RadioFoundry UHF (USB)'
    RF_BOARD_NAMES = ('MD-380',)
    RF_EXPECT_TYPES = (7,)
    RF_FLASH_IDS = (16404, 16408)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'md380:TYTMD390RadioFoundryUHF'
    RF_FILE_HINTS = ('(?<![a-z0-9])md-?390(?![a-z0-9])',)
    RF_BANDS = ((400000000, 480000000),)
    RF_BAND_NAME = 'UHF 400-480 MHz'
    RF_DUMMY_FREQ = 446000000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class TYTMD390RadioFoundryVHF(TYTMD380RadioFoundryUHF):
    VENDOR = 'TYT'
    MODEL = 'MD-390'
    VARIANT = 'RadioFoundry VHF (USB)'
    RF_BOARD_NAMES = ('MD-380 VHF',)
    RF_EXPECT_TYPES = (7,)
    RF_FLASH_IDS = (16404, 16408)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'md380:TYTMD390RadioFoundryVHF'
    RF_FILE_HINTS = ('(?<![a-z0-9])md-?390(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000),)
    RF_BAND_NAME = 'VHF 136-174 MHz'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class RetevisRT3RadioFoundryUHF(TYTMD380RadioFoundryUHF):
    VENDOR = 'Retevis'
    MODEL = 'RT3'
    VARIANT = 'RadioFoundry UHF (USB)'
    RF_BOARD_NAMES = ('MD-380',)
    RF_EXPECT_TYPES = (7,)
    RF_FLASH_IDS = (16404, 16408)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'md380:RetevisRT3RadioFoundryUHF'
    RF_FILE_HINTS = ('(?<![a-z0-9])rt3(?![a-z0-9])',)
    RF_BANDS = ((400000000, 480000000),)
    RF_BAND_NAME = 'UHF 400-480 MHz'
    RF_DUMMY_FREQ = 446000000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'

@directory.register
class RetevisRT3RadioFoundryVHF(TYTMD380RadioFoundryUHF):
    VENDOR = 'Retevis'
    MODEL = 'RT3'
    VARIANT = 'RadioFoundry VHF (USB)'
    RF_BOARD_NAMES = ('MD-380 VHF',)
    RF_EXPECT_TYPES = (7,)
    RF_FLASH_IDS = (16404, 16408)
    RF_PHYSICAL_OFFSET = 0
    RF_WINDOW_SIZE = 1048576
    RF_PROFILE_KEY = 'md380:RetevisRT3RadioFoundryVHF'
    RF_FILE_HINTS = ('(?<![a-z0-9])rt3(?![a-z0-9])',)
    RF_BANDS = ((136000000, 174000000),)
    RF_BAND_NAME = 'VHF 136-174 MHz'
    RF_DUMMY_FREQ = 146520000
    RF_ALLOW_EXTENDED_MODES = False
    RF_TRANSPORT_LABEL = 'USB CDC serial'
