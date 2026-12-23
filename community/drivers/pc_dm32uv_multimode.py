# Copyright 2026 PocketCHIRP contributors
# SPDX-License-Identifier: MIT
"""CHIRP driver for XE1POC DM-32UV multimode firmware.

Derived from the supplied PocketCHIRP RadioFoundry driver (MIT).
READ/WRITE beta for XE1POC firmware. YSF and RFKV layout checked against
DM32-nxdn-p25 de6132ab; Radio ID destination checked against draft PR #449.
No calibration or firmware writes. Unknown records preserved.
Reference: donttellmeimcute/dm32-web-cps-flasher commit
620bf48170f66a3b371ae265ad2d6e43553dd781 (original mode and record layouts);
ff8e4d98962814517d6957a9f8cc929924c7157b (reviewed CPS modes and CSV aliases).
"""
PC_COMMUNITY_REVISION = '2026.12.22.2'
import logging
import base64
import binascii
import hashlib
import struct
import time
import zlib

from chirp import chirp_common, directory, errors, memmap
from chirp.settings import (RadioSetting, RadioSettingGroup,
                            RadioSettingValueBoolean, RadioSettingValueInteger,
                            RadioSettingValueList, RadioSettingValueString,
                            RadioSettings)

LOG = logging.getLogger(__name__)

# Engine materialization opens a new CHIRP radio object for each edit and
# another new object for the eventual USB upload. Instance-only dirty flags
# disappear across that boundary. Track the *exact* edited raw image SHA and
# immutable initial baseline within this Engine Python process instead.
# This cache is intentionally volatile: after an Engine restart, a changed
# upload without a validated baseline must NOT try to write flash blindly.
_RF_PENDING_EDITS = {}
_RF_MAX_PENDING = 12

def _rf_sha(raw):
    return hashlib.sha256(bytes(raw)).hexdigest()

def _rf_capture_edit(before, after):
    prior = _RF_PENDING_EDITS.get(_rf_sha(before))
    baseline = prior if prior is not None else bytes(before)
    if before != after:
        _RF_PENDING_EDITS[_rf_sha(after)] = baseline
        while len(_RF_PENDING_EDITS) > _RF_MAX_PENDING:
            _RF_PENDING_EDITS.pop(next(iter(_RF_PENDING_EDITS)))
    return baseline

REVISION = 'pc-dm32uv-xe1poc-20261222-beta8-tetra-rfkv-community-r3-channels-zones'
IMAGE_SIZE = 0x120000
EE = 0
FL = 0x20000
CHANNEL_SIZE = 56
MAX_CHANNELS = 1024
SECTOR = 4096
PHYSICAL_OFFSET = 0x700000
KV_OFFSET = 0xE000
KV_SIZE = 4096
KV_CONTINUATIONS = (0xD000, 0xD02C, 0xF000)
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
SPLASH_START = 0xB000
SPLASH_END = SPLASH_START + 12 + 32 + 128*128//2
WRITE_REGIONS = REGIONS + ((SPLASH_START, SPLASH_END),)
MODES = {1: 'T3', 2: 'P25', 3: 'P25T', 4: 'NXDN', 5: 'AM', 6: 'YSF', 7: 'M17', 8: 'NXDN', 9: 'D-STAR', 10: 'DPMR', 11: 'AUTO', 12: 'TETRA TMO', 13: 'TETRA DMO'}
EXTRA_KINDS = {'AM':5, 'YSF':6, 'M17':7, 'D-STAR':9, 'DPMR':10, 'AUTO':11, 'TETRA TMO':12, 'TETRA DMO':13}
EXTENDED = ('P25','NXDN','AM','YSF','M17','D-STAR','DPMR','AUTO','TETRA TMO','TETRA DMO')
TETRA_MODES = ('TETRA TMO', 'TETRA DMO')
TETRA_RX_BANDS = [(380000000, 400000000)]
# Reserved RFKV keys used by TETRA RX firmware tool (16 memories + state).
TETRA_RESERVED_KEYS = frozenset(range(0x2000, 0x2011))
# Firmware 8ec4a85d: low FM, broadcast tuner, manual FM bench band,
# and satellite RX memories. WFM is an editor representation of base FM.
RX_BANDS = [(66000000,174000000),(220000000,230000000),
            (240000000,270000000),(400000000,480000000)]

def _mm_broadcast(hz):
    return 88000000 < hz <= 108000000

def _mm_rx_only_band(hz):
    return 66000000 <= hz < 136000000 or 240000000 <= hz <= 270000000

def _mm_band_policy(mode, rx, tx, rxonly):
    # Firmware limits low-band and broadcast receiver to analog FM.
    if mode in TETRA_MODES:
        if not rxonly:
            raise errors.RadioError('TETRA TMO/DMO are receive-only: set Duplex to off')
        if not any(lo <= rx <= hi for lo, hi in RX_BANDS + TETRA_RX_BANDS):
            raise errors.RadioError('TETRA receive frequency outside supported bands')
        return
    if not any(lo <= rx <= hi for lo, hi in RX_BANDS):
        raise errors.RadioError('Receive frequency outside verified memory bands')
    if 108000000 < rx < 136000000 and mode not in ('AM','FM','NFM'):
        raise errors.RadioError('Airband supports analog reception only')
    if not rxonly and not any(lo <= tx <= hi for lo,hi in ((136000000,174000000),(220000000,230000000),(400000000,480000000))):
        raise errors.RadioError('Transmit frequency outside verified firmware bands')
    if mode == 'WFM' and not _mm_broadcast(rx):
        raise errors.RadioError('WFM is available only above 88 through 108 MHz')
    if 66000000 <= rx <= 108000000 and mode not in ('FM','NFM','WFM'):
        raise errors.RadioError('66–108 MHz uses the analog FM receivers')
    if 240000000 <= rx <= 270000000 and mode not in ('FM','NFM'):
        raise errors.RadioError('240–270 MHz satellite memories support FM/NFM reception only')
    if not rxonly:
        if _mm_rx_only_band(rx) or _mm_rx_only_band(tx) or mode in ('AM','WFM','DPMR','AUTO','TETRA TMO','TETRA DMO'):
            raise errors.RadioError('Receive-only band/mode: set Duplex to off')
        if 220000000 <= tx <= 230000000 and mode not in ('FM','NFM'):
            raise errors.RadioError('220–230 MHz firmware supports manual analog FM PTT only')



# PocketCHIRP's bridge constructs generic CHIRP Memory objects. Extend only
# the mode enumeration, never change the existing values or other drivers'
# explicit feature lists. No aliasing new modes to DMR/DV.
if hasattr(chirp_common.Memory, '_valid_map'):
    valid = tuple(chirp_common.Memory._valid_map['mode'])
    missing = tuple(m for m in EXTENDED if m not in valid)
    if missing:
        chirp_common.Memory._valid_map['mode'] = valid + missing
        chirp_common.MODES = tuple(chirp_common.MODES) + tuple(
            m for m in missing if m not in chirp_common.MODES)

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


def _kv_continuation(img):
    offset = int.from_bytes(img[KV_OFFSET+12:KV_OFFSET+16], 'little')
    return offset if offset in KV_CONTINUATIONS else None


def _kv_sector_entries(sector, continuation=False, capacity=KV_SIZE):
    """Decode a single RFKV sector, retaining the first entry for each key."""
    if len(sector) != capacity or sector[:4] != b'RFKV':
        return None
    if sector[4] != 1:
        return None
    hlen = sector[5]
    size = _u16(sector, 6)
    if hlen < 16 or hlen+size > capacity:
        return None
    if continuation and (hlen != 16 or not size or any(sector[12:16])):
        return None
    payload = sector[hlen:hlen+size]
    if zlib.crc32(payload) & 0xffffffff != int.from_bytes(sector[8:12], 'little'):
        return None
    result, at, last_key = {}, 0, 0x3ff
    while at < len(payload):
        if at+4 > len(payload):
            return None
        key, length = struct.unpack_from('<HH', payload, at)
        at += 4
        if key in (0, 0xffff) or at+length > len(payload):
            return None
        if continuation and (not last_key < key < 0x0800):
            return None
        last_key = key
        if key not in result:   # first one wins
            result[key] = bytes(payload[at:at+length])
        at += length
    return result


def _kv_entries(img, root_only=False):
    """Read the root sector and, when linked, its channel tag continuation."""
    entries = _kv_sector_entries(bytes(img[KV_OFFSET:KV_OFFSET+KV_SIZE]))
    if entries is None or root_only:
        return entries
    offset = _kv_continuation(img)
    if offset is None:
        return None if any(img[KV_OFFSET+12:KV_OFFSET+16]) else entries
    # 0xD02C shares a sector with the last 44 bytes of the color splash.
    end = (offset & ~(KV_SIZE - 1)) + KV_SIZE
    tail = _kv_sector_entries(bytes(img[offset:end]), continuation=True, capacity=end-offset)
    last = max((k for k in entries if 0x400 <= k < 0x800), default=0x3ff)
    if not tail or min(tail) <= last:
        return None
    for key, value in tail.items():
        entries.setdefault(key, value)
    return entries


def _pack_page(header, payload, capacity, link):
    if len(header)+len(payload) > capacity:
        raise errors.RadioError('RFKV page capacity exceeded')
    out = bytearray(header)
    struct.pack_into('<HII', out, 6, len(payload), zlib.crc32(payload)&0xffffffff, link)
    return bytes(out + payload).ljust(capacity, b'\xff')


def _kv_replace(img, key, value):
    # Keep opaque records byte-for-byte and move only the highest channel keys.
    root = img[KV_OFFSET:KV_OFFSET+KV_SIZE]
    current = _kv_continuation(img)
    if _kv_entries(img) is None or (not current and any(root[12:16])):
        raise errors.RadioError('Unrecognized RFKV layout')
    rows = []
    seen = set()
    for pos in (KV_OFFSET, current):
        if not pos:
            continue
        at = pos + img[pos+5]
        end = at + _u16(img, pos+6)
        while at < end:
            k, size = struct.unpack_from('<HH', img, at)
            if k in seen:
                raise errors.RadioError('Ambiguous duplicate RFKV key')
            seen.add(k)
            if k != key:
                rows.append((k, bytes(img[at:at+4+size])))
            at += 4+size
    if value is not None:
        rows.append((key, struct.pack('<HH',key,len(value))+value))
    used = sum(len(v) for k,v in rows)
    overflow = {}
    for k, v in sorted(rows, reverse=True):
        if used <= KV_SIZE-root[5]:
            break
        if 0x400 <= k < 0x800:
            overflow[k] = v
            used -= len(v)
    payload = b''.join(v for k,v in rows if k not in overflow)
    link = (current or 0xf000) if overflow else 0
    tail = b''.join(overflow[k] for k in sorted(overflow))
    if link == 0xd02c and len(tail)+16 > KV_SIZE-44:
        link = 0xf000
    head = _pack_page(root[:root[5]], payload, KV_SIZE, link)
    if link:
        end = (link & ~4095)+4096
        block = _pack_page(b'RFKV\x01\x10'+bytes(10), tail, end-link, 0)
        if link != current and not _free_page(img[link:end]):
            raise errors.RadioError('RFKV destination occupied')
        img[link:end] = block
    img[KV_OFFSET:KV_OFFSET+KV_SIZE] = head


def _free_page(page):
    return all(x == 255 for x in page) or bool(_kv_sector_entries(
        bytes(page), continuation=True, capacity=len(page)))


def _stage_tail(wire, before, after):
    # Work on a transport copy. Never modify the active tail in place.
    old, new = _kv_continuation(before), _kv_continuation(after)
    if old:
        end = (old & ~4095)+4096
        if wire.read(1, PHYSICAL_OFFSET+old, end-old) != before[old:end]:
            raise errors.RadioError('RFKV continuation changed on radio')
        if old == 0xd02c and before[0xd000:0xd02c] != after[0xd000:0xd02c]:
            raise errors.RadioError('Edit splash separately after relocating the RFKV page')
    if not new:
        return None
    size = 16 + _u16(after, new+6)
    page = after[new:new+size]
    if old == new and before[old:old+size] == page:
        return None
    target = 0xd000 if old == 0xf000 else 0xf000
    live = wire.read(1, PHYSICAL_OFFSET+target, KV_SIZE)
    if len(live) != KV_SIZE:
        raise errors.RadioError('Short RFKV preflight')
    if target == 0xd000:
        if before[SPLASH_START:SPLASH_END] != after[SPLASH_START:SPLASH_END]:
            raise errors.RadioError('Save startup image and expanded channels separately')
        # A valid retired shared page proves the layout. Never infer support
        # from an erased slot or replace the last 44 bytes of a color image.
        if _kv_sector_entries(live[44:], True, KV_SIZE-44):
            target += 44
        elif wire.read(1, PHYSICAL_OFFSET+SPLASH_START, 4) == b'RFB1':
            raise errors.RadioError('Cannot prove shared-page support with color splash')
    available = live[target % KV_SIZE:]
    if not _free_page(available) or size > len(available):
        raise errors.RadioError('No safe inactive RFKV page')
    block = bytes(page).ljust(len(available), b'\xff')
    after[target:target+len(block)] = block
    struct.pack_into('<I', after, KV_OFFSET+12, target)
    if _kv_entries(after) is None:
        raise errors.RadioError('RFKV staging failed')
    return target, block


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
    if len(raw) < off:
        return None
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


def _extra(mem, key, default=None):
    try:
        return mem.extra[key].value
    except (KeyError, AttributeError, TypeError, StopIteration):
        return default



# XE1POC codeplug records, independently implemented from upstream field layouts.
# Reference: dm32-web-cps-flasher commit 620bf48170f66a3b371ae265ad2d6e43553dd781
# mode_ysf.js, mode_m17.js, mode_dstar.js, channelmodes.js, kv.js, records.js.
def _mm_has_evidence(b):
    entries = _kv_entries(b)
    if not entries:
        return False
    for n in range(1, MAX_CHANNELS+1):
        bitmap, addr = channel_addr(n)
        if not b[bitmap+((n-1)%128)//8] & (1<<((n-1)%8)):
            continue
        tag = _tag(n,b[addr:addr+CHANNEL_SIZE],entries)
        if tag and tag['kind'] in (6,7,9):
            return True
    return False


def _mm_text(raw):
    return ''.join(chr(c) if 32 <= c <= 126 else ' ' for c in raw).rstrip()


def _mm_call(value, length, alphabet=None):
    value = str(value).strip().upper()
    if len(value)>length or any(not 32<=ord(c)<=126 for c in value):
        raise errors.RadioError('Invalid callsign: maximum %d printable ASCII characters' % length)
    if alphabet and any(c not in alphabet for c in value):
        raise errors.RadioError('Invalid callsign characters')
    return value.encode('ascii').ljust(length,b' ')


def _mm_string(key,label,value,length):
    return RadioSetting(key,label,RadioSettingValueString(0,length,str(value),autopad=False))


def _mm_list(key,label,options,value):
    return RadioSetting(key,label,RadioSettingValueList(options,current_index=options.index(value)))


_MM_YSF_DT=['VD1','Data FR','DN','VW']
_MM_YSF_DT_MASK = 0x03
_MM_YSF_LOW_DEVIATION = 0x0C  # Low deviation bit and explicit selection bit.
_MM_M17_CHARS='ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-/. '


def _mm_p25_nacs(q):
    def decode(word, fallback):
        return word & 0xfff if word & 0x8000 and not word & 0x7000 else fallback
    rx = decode(_u16(q,1),0x293)
    if rx == 0xf7f: rx = 0x293
    tx_default = 0x293 if rx == 0xf7e else rx
    tx = decode(_u16(q,3),tx_default)
    if tx in (0xf7e,0xf7f): tx = tx_default
    return rx,tx


def _mm_channel_values(mode,p):
    if mode=='YSF':
        q=p.ljust(13,b'\0'); rx=q[1] if q[1]<=127 else 0
        return {'ysf_dt':_MM_YSF_DT[q[0] & _MM_YSF_DT_MASK],
                'ysf_narrow':(q[0] & _MM_YSF_LOW_DEVIATION) == _MM_YSF_LOW_DEVIATION,
                'ysf_rx_dgid':rx,'ysf_tx_dgid':q[2]&127 if q[2]&128 else rx,
                'ysf_destination':_mm_text(q[3:13]) or 'ALL'}
    if mode=='M17':
        q=p.ljust(10,b'\0')
        return {'m17_can':q[0]&15,'m17_destination':_mm_text(q[1:10]) or 'ALL'}
    if mode=='D-STAR':
        q=p.ljust(24,b' ')
        return {k:_mm_text(q[i:i+8]) for k,i in [('dstar_urcall',0),('dstar_rpt1',8),('dstar_rpt2',16)]}
    return {}


def _mm_channel_settings(ex,mode,p):
    v=_mm_channel_values(mode,p)
    if mode=='YSF':
        ex.append(_mm_list('ysf_dt','YSF data type',_MM_YSF_DT,v['ysf_dt']))
        ex.append(RadioSetting('ysf_narrow','YSF narrow deviation',RadioSettingValueBoolean(v['ysf_narrow'])))
        for k,label in [('ysf_rx_dgid','RX DG-ID'),('ysf_tx_dgid','TX DG-ID')]:
            ex.append(_int_setting(k,label,v[k],0,127))
        ex.append(_mm_string('ysf_destination', 'YSF destination (ALL, RADIO ID, or callsign)',
                             v['ysf_destination'], 10))
    elif mode=='M17':
        ex.append(_int_setting('m17_can','M17 CAN',v['m17_can'],0,15))
        ex.append(_mm_string('m17_destination','M17 destination (ALL = broadcast)',v['m17_destination'],9))
    elif mode=='D-STAR':
        for k in ('dstar_urcall','dstar_rpt1','dstar_rpt2'):
            ex.append(_mm_string(k,k[6:].upper(),v[k],8))


def _mm_coord(raw):
    v=int.from_bytes(raw,'big')
    return (-1 if v&0x800000 else 1)*(((v>>15)&255)+min(v&32767,9999)/10000)


def _mm_coord_bytes(value,maximum):
    from decimal import Decimal, InvalidOperation
    try: x=Decimal(str(value))
    except InvalidOperation: raise errors.RadioError('Invalid coordinate')
    if not x.is_finite() or abs(x)>maximum: raise errors.RadioError('Coordinate out of range')
    units=int(round(abs(x)*10000)); deg,frac=divmod(units,10000)
    return ((0x800000 if x<0 else 0)|(deg<<15)|frac).to_bytes(3,'big')


def _mm_common_fields(ex,r):
    ex.append(_int_setting('mm_tot','TX timeout (15-second units; 0 = radio default)',r[0x1b],0,255))
    for key,label,at,bit in [('mm_zone_skip','Zone scan skip',0x33,0x20),
        ('mm_all_skip','All-channel scan skip',0x33,0x10),('mm_no_eco','No power saving',0x26,0x20),
        ('mm_no_beep','Disable channel beep',0x26,0x40),('mm_fixed_location','Use fixed location',0x26,8),
        ('mm_vox','VOX',0x33,0x40),('mm_dmo','DMO / direct mode',0x26,4)]:
        ex.append(RadioSetting(key,label,RadioSettingValueBoolean(bool(r[at]&bit))))
    ex.append(_int_setting('mm_aprs','APRS configuration (0 = none; 1–8 = profile)',r[0x2d] if r[0x2d]<=8 else 0,0,8))
    ex.append(_int_setting('mm_unit_id','Channel DMR / digital unit ID (0 = radio default)',int.from_bytes(r[0x27:0x2a],'big') if r[0x26]&0x80 else 0,0,16777215))
    for key,label,shift in [('mm_alias_ts1','Talker Alias TS1 (0–3)',0),('mm_alias_ts2','Talker Alias TS2 (0–3)',2)]:
        ex.append(_int_setting(key,label,(r[0x30]>>shift)&3,0,3))
    ex.append(_int_setting('mm_squelch','FM squelch (0–21)',r[0x37] if r[0x37]<=21 else 10,0,21))
    for key,label,idx,maximum in [('mm_latitude','Fixed latitude',(0x1d,0x1c,0x1a),90),('mm_longitude','Fixed longitude',(0x24,0x1f,0x1e),180)]:
        val=_mm_coord(bytes(r[i] for i in idx))
        ex.append(_mm_string(key,label,format(val if abs(val)<=maximum else 0,'.4f'),12))


def _mm_apply_common(mem,r,mode):
    for key,at,maximum in [('mm_tot',0x1b,255),('mm_aprs',0x2d,8),('mm_squelch',0x37,21)]:
        if key=='mm_squelch' and mode not in ('FM','NFM','AM'):continue
        shown=r[at] if r[at]<=maximum else (10 if key=='mm_squelch' else 0)
        v=int(_extra(mem,key,shown))
        if not 0<=v<=maximum:raise errors.RadioError('Invalid '+key)
        if v!=shown:r[at]=v
    for key,at,bit in [('mm_zone_skip',0x33,0x20),('mm_all_skip',0x33,0x10),
        ('mm_no_eco',0x26,0x20),('mm_no_beep',0x26,0x40),('mm_fixed_location',0x26,8),
        ('mm_vox',0x33,0x40),('mm_dmo',0x26,4)]:
        if key=='mm_dmo' and mode not in ('DMR','P25'):continue
        if key=='mm_vox' and mode not in ('FM','NFM','DMR'):continue
        v=bool(_extra(mem,key,bool(r[at]&bit)))
        r[at]=(r[at]&~bit)|(bit if v else 0)
    if r[0x26]&8:
        for key,idx,maximum in [('mm_latitude',(0x1d,0x1c,0x1a),90),('mm_longitude',(0x24,0x1f,0x1e),180)]:
            old=_mm_coord(bytes(r[i] for i in idx));shown=old if abs(old)<=maximum else 0
            v=_mm_coord_bytes(str(_extra(mem,key,format(shown,'.4f'))),maximum)
            if _mm_coord(v)!=old:
                for i,x in zip(idx,v):r[i]=x
    if mode in ('DMR','P25','NXDN'):
        old=int.from_bytes(r[0x27:0x2a],'big') if r[0x26]&128 else 0
        v=int(_extra(mem,'mm_unit_id',old))
        if not 0<=v<=16777215:raise errors.RadioError('Invalid channel unit ID')
        if v!=old:
            r[0x26]=(r[0x26]&127)|(128 if v else 0)
            r[0x27:0x2a]=v.to_bytes(3,'big') if v else b'\x00\x16\x00'
    if mode=='DMR':
        for key,shift in [('mm_alias_ts1',0),('mm_alias_ts2',2)]:
            v=int(_extra(mem,key,(r[0x30]>>shift)&3))
            if not 0<=v<=3:raise errors.RadioError('Invalid Talker Alias value')
            r[0x30]=(r[0x30]&~(3<<shift))|(v<<shift)


def _mm_complete_channel_settings(mem, mode):
    """Expose prospective fields so PocketCHIRP can edit a new mode in one save.

    Inactive fields are defaults only; the encoder consumes only the selected mode.
    """
    ex = mem.extra
    names = {item.get_name() for item in ex}
    def add(item):
        if item.get_name() not in names:
            ex.append(item)
            names.add(item.get_name())
    add(_int_setting('rf_power', 'Power level (0=Default, 3=Low, 6=Mid, 9=High)', 0, 0, 10))
    for key, label, value, lo, hi in [
        ('color_code','DMR Color Code',1,0,15),('timeslot','DMR Time Slot',1,1,2),
        ('tx_contact','TX Contact number',0,0,1024),('rx_group','RX Group List number',0,0,76),
        ('rf_p25_rx_nac','P25 RX NAC (decimal; 3966=Any)',0x293,0,4095),
        ('rf_p25_tx_nac','P25 TX NAC (decimal)',0x293,0,4095),
        ('rf_nxdn_rx_ran','NXDN RX RAN (0=Any)',0,0,63),('rf_nxdn_tx_ran','NXDN TX RAN',1,0,63)]:
        add(_int_setting(key,label,value,lo,hi))
    for key,label in [('rf_p25_selective','P25 Selective Squelch'),('rf_nxdn_4800','NXDN 4800 bps (off=9600)'),('rf_nxdn_selective','NXDN Selective Squelch')]:
        add(RadioSetting(key,label,RadioSettingValueBoolean(False)))
    for typ in ('YSF','M17','D-STAR'):
        fields = RadioSettingGroup('prospective','Prospective mode settings')
        _mm_channel_settings(fields,typ,b'')
        for item in fields:
            add(item)
    return mem


def _mm_encode_channel(mem,mode,previous):
    p=previous if previous is not None else b''
    old=_mm_channel_values(mode,p)
    def val(k):
        a=_extra(mem,k,old[k]); return bool(a) if isinstance(old[k],bool) else int(a) if isinstance(old[k],int) else str(a)
    if previous is not None and all(val(k)==v for k,v in old.items()):
        return previous
    if mode in TETRA_MODES: return b''
    if mode in ('AM','DPMR','AUTO'): return p
    if mode=='YSF':
        q=bytearray(p.ljust(13,b'\0')); rx=val('ysf_rx_dgid');tx=val('ysf_tx_dgid')
        if not 0<=rx<=127 or not 0<=tx<=127: raise errors.RadioError('Invalid DG-ID')
        q[0] &= ~(_MM_YSF_DT_MASK | _MM_YSF_LOW_DEVIATION)
        q[0] |= _MM_YSF_DT.index(val('ysf_dt'))
        if val('ysf_narrow'):
            q[0] |= _MM_YSF_LOW_DEVIATION
        q[1]=rx; q[2]=0 if tx==rx else 128|tx
        q[3:13]=_mm_call(val('ysf_destination') or 'ALL',10)
    elif mode=='M17':
        q=bytearray(p.ljust(10,b'\0'));can=val('m17_can')
        if not 0<=can<=15: raise errors.RadioError('Invalid CAN')
        q[0]=(q[0]&240)|can;q[1:10]=_mm_call(val('m17_destination') or 'ALL',9,_MM_M17_CHARS)
    elif mode=='D-STAR':
        import re
        q=bytearray(p.ljust(24,b' ')); calls=[]
        for k in ('dstar_urcall','dstar_rpt1','dstar_rpt2'):
            v=val(k).strip().upper()
            if k=='dstar_urcall' and v in ('E','I','U'): v=v.rjust(8)
            elif k!='dstar_urcall' and v:
                m=re.fullmatch(r'([A-Z0-9]{1,6}) +([A-Z])',v)
                if m: v=m[1].ljust(7)+m[2]
                if len(v)!=8 or not re.fullmatch(r'[A-Z0-9]+ *[A-Z]',v): raise errors.RadioError('Invalid D-STAR repeater callsign')
            if not re.fullmatch(r'[A-Z0-9/ ]{0,8}',v): raise errors.RadioError('Invalid D-STAR callsign')
            calls.append(v)
        if bool(calls[1])!=bool(calls[2]): raise errors.RadioError('Both D-STAR repeater fields must be set or blank')
        for i,v in enumerate(calls):q[i*8:i*8+8]=v.encode('ascii').ljust(8,b' ')
    else: raise errors.RadioError('Unknown extended mode')
    return bytes(q)


_MM_SCALARS=[('ars_server','ARS server (blank = radio default)' ,1,4,16776415),('ip_gateway','IP gateway (blank = radio default)' ,2,4,16776415),('p25_unit_id','P25 unit ID (0 = radio ID)',0xA02,4,16777214),('nxdn_unit_id','NXDN unit ID (0 = default)',0xA04,2,65519)]
_MM_TONES=[('call_end_tone','Call end tone',3),('tot_warning_tone','TOT warning tone',4),('battery_tone','Battery tone',5),('tx_denied_tone','TX denied tone',6)]
_MM_IDENT=[('ysf_source','YSF source callsign',0xA06,0,10),('ysf_downlink','YSF downlink callsign',0xA06,10,10),('ysf_uplink','YSF uplink callsign',0xA06,20,10),('m17_source','M17 source callsign',0xA07,0,9)]


def _mm_global_settings(b,entries):
    e=entries or {}; g=RadioSettingGroup('multimode_settings','Multimode radio settings')
    g.append(_mm_string('mm_radio_name','Radio name / Talker Alias',_clean_name(b[0xe0:0xe8]),8))
    g.append(_int_setting('mm_dmr_id','DMR ID',_bcd_to_int(b[0xe8:0xec][::-1]) or 0,0,16776415))
    for k,label,at in [('boot1','Boot text line 1',0x7540),('boot2','Boot text line 2',0x7550)]:
        g.append(_mm_string('mm_'+k,label,_clean_name(b[at:at+16]),16))
    for k,label,at in [('group_hang','Group hang time (0.5 s units)',0xf8),('private_hang','Private hang time (0.5 s units)',0xf9)]:
        g.append(_int_setting('mm_'+k,label,0 if b[at]==255 else b[at],0,254))
    for k,label,key,size,maximum in _MM_SCALARS:
        raw=e.get(key); n=int.from_bytes(raw,'little') if raw else 0
        g.append(_mm_string('mm_'+k,label,str(n) if raw and n<=maximum else '',8))
    for k,label,key in _MM_TONES:
        raw=e.get(key);g.append(_mm_list('mm_'+k,label,['Not set','Off','On'],'Not set' if not raw else 'On' if any(raw) else 'Off'))
    for k,label,key,off,n in _MM_IDENT:
        g.append(_mm_string('mm_'+k,label,_mm_text(e.get(key,b'')[off:off+n]),n))
    return g


_MM_APRS_BASE=0x1588
_MM_DTMF_BASE=0x2f88
_MM_DTMF_ALPHABET='0123456789ABCD*#'


def _mm_aprs_path(raw):
    call=_clean_name(raw[:6]).rstrip()
    return call+('-'+str(raw[6]) if call and 1<=raw[6]<=15 else '')


def _mm_aprs_path_bytes(value):
    import re
    value=str(value).strip().upper()
    if not value: return b' '*6+b'\0'
    m=re.fullmatch(r'([A-Z0-9]{1,6})(?:-(1[0-5]|[0-9]))?',value)
    if not m: raise errors.RadioError('Invalid APRS path callsign/SSID')
    return m[1].encode('ascii').ljust(6,b' ')+bytes([int(m[2] or 0)])


def _mm_aprs_values(r):
    valid=r[0] not in (0,255) and _u16(r,0x3e) in (0x4152,0x4153)
    if not valid:
        return dict(name='',ssid=0,lat='0.0000',lon='0.0000',path1='',path2='',symbol_table='/',symbol_code='>',comment='',tx_mhz='',baud300=False,fixed=False,qsy=False,silent=False,ambiguity=0)
    flags=r[0x3d];old=_u16(r,0x3e)==0x4152;tx=_frequency(r[0x37:0x3b])
    return dict(name=_clean_name(r[:8]),ssid=r[8] if r[8]<=15 else 0,lat=format(_mm_coord(r[9:12]),'.4f'),lon=format(_mm_coord(r[12:15]),'.4f'),path1=_mm_aprs_path(r[15:22]),path2=_mm_aprs_path(r[22:29]),symbol_table=chr(r[29]) if 32<=r[29]<=126 else '/',symbol_code=chr(r[30]) if 32<=r[30]<=126 else '>',comment=_clean_name(r[31:54]),tx_mhz=format(tx/1e6,'.5f') if tx else '',baud300=bool(flags&1),fixed=bool(flags&2),qsy=bool(flags&4),silent=bool(flags&8),ambiguity=min((flags>>4)&7 if old else flags>>5,4))


def _mm_aprs_canonical_text(field, value):
    """Match the codeplug decoder before CHIRP records the expected value.

    The bridge verifies strings literally after reopening the edited image.
    A user entering 144.390 must compare equal to the decoded 144.39000,
    without relaxing the bridge's verification for other drivers or settings.
    """
    from decimal import Decimal, InvalidOperation
    text = str(value).strip()
    if field in ('lat', 'lon', 'tx_mhz'):
        if field == 'tx_mhz' and not text:
            return ''  # current channel, not a zero-frequency BCD value
        try:
            number = Decimal(text)
        except InvalidOperation:
            raise errors.RadioError('APRS %s must be a decimal number' % field)
        if not number.is_finite():
            raise errors.RadioError('APRS %s must be a finite decimal number' % field)
        if field == 'tx_mhz':
            if not 0 < number < 1000:
                raise errors.RadioError('APRS TX frequency must be above 0 and below 1000 MHz, or blank')
            hz = number * 1000000
            if hz != int(hz) or int(hz) % 10:
                raise errors.RadioError('APRS TX frequency must use 10 Hz (0.00001 MHz) steps')
            return format(Decimal(_frequency(_freq_bytes(int(hz)))) / 1000000, '.5f')
        maximum = 90 if field == 'lat' else 180
        label = 'Latitude' if field == 'lat' else 'Longitude'
        if abs(number) > maximum:
            raise errors.RadioError('%s must be between -%d and %d degrees' % (label, maximum, maximum))
        if number * 10000 != int(number * 10000):
            raise errors.RadioError('%s supports up to 4 decimal places' % label)
        return format(_mm_coord(_mm_coord_bytes(number, maximum)), '.4f')
    if field in ('path1', 'path2'):
        return _mm_aprs_path(_mm_aprs_path_bytes(text))
    return str(value)


class _MMAPRSValueString(RadioSettingValueString):
    """Normalize user edits before the base class marks them changed."""
    def __init__(self, field, length, current):
        self._mm_field = field
        super().__init__(0, length, str(current), autopad=False)

    def set_value(self, value):
        # Existing decoded records remain readable, including old/noncanonical
        # data. Validate new values only; no changes to unedited profile bytes.
        if self.initialized:
            if len(str(value)) > self.maxlength:
                raise errors.RadioError('APRS %s allows at most %d characters' %
                                        (self._mm_field, self.maxlength))
            value = _mm_aprs_canonical_text(self._mm_field, value)
        return super().set_value(value)


def _mm_collection_settings(b):
    out=RadioSettingGroup('mm_collections','Multimode collections')
    for n in range(1,9):
        r=b[_MM_APRS_BASE+(n-1)*64:_MM_APRS_BASE+n*64];v=_mm_aprs_values(r);g=RadioSettingGroup('aprs_%d'%n,'APRS profile %d'%n)
        pre='aprs_%d_'%n
        for k,label,length in [('name','Profile name (blank = unused)',8),('lat','Latitude',12),('lon','Longitude',12),('path1','Path 1',9),('path2','Path 2',9),('symbol_table','Symbol table',1),('symbol_code','Symbol code',1),('comment','Comment',23),('tx_mhz','TX frequency MHz (blank = current)',12)]:
            if k in ('lat','lon','tx_mhz','path1','path2'):
                g.append(RadioSetting(pre+k,label,_MMAPRSValueString(k,length,v[k])))
            else:
                g.append(_mm_string(pre+k,label,v[k],length))
        for k,label,maximum in [('ssid','SSID',15),('ambiguity','Position ambiguity',4)]:g.append(_int_setting(pre+k,label,v[k],0,maximum))
        for k,label in [('baud300','300 baud (off = 1200)'),('fixed','Use fixed location'),('qsy','Use TX frequency'),('silent','Silent transmission')]:g.append(RadioSetting(pre+k,label,RadioSettingValueBoolean(v[k])))
        out.append(g)
    dt=RadioSettingGroup('dtmf_contacts','DTMF contacts (63 slots)')
    for n in range(1,64):
        at=_MM_DTMF_BASE+(n-1)*32;r=b[at:at+32];name=_clean_name(r[:16]);code=''
        if name:
            for c in r[16:32]:
                if c>=16:break
                code+=_MM_DTMF_ALPHABET[c]
        dt.append(_mm_string('dtmf_%d_name'%n,'DTMF %d name'%n,name,16))
        dt.append(_mm_string('dtmf_%d_code'%n,'DTMF %d code'%n,code,16))
    out.append(dt)
    return out


def _mm_apply_collections(b,settings):
    import re
    changes={}
    def walk(group):
        for item in group:
            if isinstance(item,RadioSetting):
                if item.changed() and item.get_name().startswith(('aprs_','dtmf_')):changes[item.get_name()]=str(item.value)
            else:walk(item)
    walk(settings)
    for n in range(1,9):
        pre='aprs_%d_'%n;updates={k[len(pre):]:v for k,v in changes.items() if k.startswith(pre)}
        if not updates:continue
        at=_MM_APRS_BASE+(n-1)*64;r=bytearray(b[at:at+64]);old=_mm_aprs_values(r);v=dict(old)
        for k,val in updates.items():v[k]=val.lower()=='true' if isinstance(old[k],bool) else int(val) if isinstance(old[k],int) else val
        if not v['name']:
            if old['name'] and set(updates)=={'name'}:
                raise errors.RadioError('APRS profile deletion is disabled until channel and VFO references can be validated')
            raise errors.RadioError('APRS profile requires a name')
        if not old['name']:r=bytearray(64)
        def changed(k):return not old['name'] or k in updates
        if changed('name'):r[:8]=_encode_name(v['name'],8)
        if changed('ssid'):r[8]=v['ssid']
        if changed('lat'):r[9:12]=_mm_coord_bytes(v['lat'],90)
        if changed('lon'):r[12:15]=_mm_coord_bytes(v['lon'],180)
        if changed('path1'):r[15:22]=_mm_aprs_path_bytes(v['path1'])
        if changed('path2'):r[22:29]=_mm_aprs_path_bytes(v['path2'])
        for k,offset,default in [('symbol_table',29,'/'),('symbol_code',30,'>')]:
            if changed(k):
                c=v[k] or default
                if len(c)!=1 or not 32<=ord(c)<=126:raise errors.RadioError('Invalid APRS symbol')
                r[offset]=ord(c)
        if changed('comment'):r[31:55]=_encode_name(v['comment'],24)
        if changed('tx_mhz'):
            if v['tx_mhz'].strip():
                from decimal import Decimal
                hz=Decimal(v['tx_mhz'])*1000000
                if not hz.is_finite() or hz!=int(hz):raise errors.RadioError('Invalid APRS frequency')
                r[0x37:0x3b]=_freq_bytes(int(hz))
            else:r[0x37:0x3b]=b'\0'*4
        if not 0<=v['ssid']<=15 or not 0<=v['ambiguity']<=4:raise errors.RadioError('Invalid APRS profile values')
        if any(changed(k) for k in ('baud300','fixed','qsy','silent','ambiguity')) or _u16(r,0x3e)==0x4152:
            r[0x3d]=(1 if v['baud300'] else 0)|(2 if v['fixed'] else 0)|(4 if v['qsy'] else 0)|(8 if v['silent'] else 0)|(v['ambiguity']<<5)
        r[0x3e:0x40]=b'\x53\x41';b[at:at+64]=r
    for n in range(1,64):
        pre='dtmf_%d_'%n;updates={k[len(pre):]:v for k,v in changes.items() if k.startswith(pre)}
        if not updates:continue
        at=_MM_DTMF_BASE+(n-1)*32;r=bytearray(b[at:at+32]);name=_clean_name(r[:16]);code=''
        if name:
            for c in r[16:]:
                if c>=16:break
                code+=_MM_DTMF_ALPHABET[c]
        name=updates.get('name',name);code=updates.get('code',code).upper()
        if not name and not code:b[at:at+32]=b'\xff'*32;continue
        if not name or not re.fullmatch(r'[0-9A-D*#]{1,16}',code):raise errors.RadioError('DTMF contact requires a name and 1–16 valid digits')
        r[:16]=_encode_name(name,16);r[16:]=bytes(_MM_DTMF_ALPHABET.index(x) for x in code).ljust(16,b'\xff');b[at:at+32]=r


def _mm_apply_settings(b,settings):
    def walk(group):
        for item in group:
            if isinstance(item,RadioSetting):
                if item.get_name().startswith('mm_') and item.changed(): yield item.get_name()[3:],str(item.value)
            else: yield from walk(item)
    changes=dict(walk(settings)); e=_kv_entries(b)
    if not changes:return
    if e is None:raise errors.RadioError('Invalid RFKV; settings edit refused')
    for k,at,n in [('radio_name',0xe0,8),('boot1',0x7540,16),('boot2',0x7550,16)]:
        if k in changes:
            v=changes[k].encode('latin-1');
            if len(v)>n or any(x in (0,255) for x in v): raise errors.RadioError('Invalid text')
            b[at:at+n]=v.ljust(n,b'\xff')
    if 'dmr_id' in changes:
        v=int(changes['dmr_id']);
        if not 0<=v<=16776415:raise errors.RadioError('Invalid DMR ID')
        b[0xe8:0xec]=_int_to_bcd(v,4)[::-1] if v else b'\xff'*4
    for k,at in [('group_hang',0xf8),('private_hang',0xf9)]:
        if k in changes:b[at]=int(changes[k])
    for k,label,key,size,maximum in _MM_SCALARS:
        if k not in changes:continue
        raw=changes[k].strip();v=int(raw) if raw else 0
        if not 0<=v<=maximum:raise errors.RadioError('Invalid '+label)
        if not raw or (key>=0xA00 and not v): _kv_replace(b,key,None)
        else:
            prev=e.get(key,b'');new=bytearray(prev.ljust(size,b'\0'));new[:size]=v.to_bytes(size,'little');_kv_replace(b,key,bytes(new) if key>=0xA00 else v.to_bytes(size,'little'))
    for k,label,key in _MM_TONES:
        if k in changes:_kv_replace(b,key,None if changes[k]=='Not set' else bytes([int(changes[k]=='On')]))
    for key,length in [(0xA06,30),(0xA07,9)]:
        fields=[x for x in _MM_IDENT if x[2]==key]
        if not any(x[0] in changes for x in fields):continue
        prev=e.get(key,b''); q=bytearray(prev.ljust(length,b' '))
        for k,label,_,off,n in fields:
            if k in changes:q[off:off+n]=_mm_call(changes[k],n,_MM_M17_CHARS if key==0xA07 else None)
        _kv_replace(b,key,bytes(q) if _mm_text(q[:length]) or len(q)>length else None)


# Signaling records: Lyra integration/current/signaling-tones.patch, sigtone.h/.c.
# First five steps occupy the legacy 17-byte record; the next five append.
_MM_SIG_EVENTS = ((7, 'begin', 'Transmit start'), (8, 'end', 'Transmit end'),
                  (9, 'idle', 'Channel clear'))
_MM_SIG_OUTPUTS = ('Default', 'Off', 'Speaker', 'Air', 'Both')


def _mm_sig_offsets(i):
    return (2 + 2*i, 12+i) if i < 5 else (17+2*(i-5), 27+i-5)


def _mm_sig_decode(raw, key):
    if raw is None:
        return [0, 0], [0]*10, [0]*10
    if not 1 <= len(raw) <= 32:
        raise errors.RadioError('Unknown signaling record length; preserved without editing')
    b = raw.ljust(32, b'\0')
    outputs = list(b[:2]); hz=[]; ms=[]
    for i in range(10):
        h,m = _mm_sig_offsets(i)
        hz.append(_u16(b,h)); ms.append(b[m]*10)
    _mm_sig_validate(outputs,hz,ms,key,chain=False)
    return outputs,hz,ms


def _mm_sig_validate(outputs,hz,ms,key,chain=True):
    if len(outputs)!=2 or len(hz)!=10 or len(ms)!=10:
        raise errors.RadioError('Invalid signaling tone record shape')
    limit=2 if key==9 else 4
    if any(not 0<=v<=limit for v in outputs):
        raise errors.RadioError('Invalid output for this signaling event')
    if any(not 0<=v<=3400 or v%10 for v in hz):
        raise errors.RadioError('Signaling frequencies must be 0–3400 Hz in 10 Hz steps')
    if any(not 0<=v<=900 or v%10 for v in ms):
        raise errors.RadioError('Signaling durations must be 0–900 ms in 10 ms steps')
    if chain:
        if sum(ms)>900:
            raise errors.RadioError('Signaling sequence total must not exceed 900 ms')
        ended=False
        for duration in ms:
            if not duration: ended=True
            elif ended: raise errors.RadioError('A zero duration ends the sequence; later steps must have zero duration')


def _mm_sig_encode(outputs,hz,ms,key):
    _mm_sig_validate(outputs,hz,ms,key)
    b=bytearray(32); b[:2]=bytes(outputs)
    for i in range(10):
        h,m=_mm_sig_offsets(i)
        struct.pack_into('<H',b,h,hz[i]); b[m]=ms[i]//10
    return bytes(b)


def _mm_sig_settings(entries):
    root=RadioSettingGroup('mm_signaling','Signaling tones (new firmware)')
    if entries is None:
        root.append(_ro('mm_sig_unavailable','Signaling tones','Invalid RFKV — read only'))
        return root
    for key,event,label in _MM_SIG_EVENTS:
        g=RadioSettingGroup('mm_sig_'+event,'Signaling tones — '+label)
        prefix='mm_sig_'+event+'_'; raw=entries.get(key)
        try: outputs,hz,ms=_mm_sig_decode(raw,key)
        except errors.RadioError as exc:
            g.append(_ro(prefix+'unknown','Record preserved',str(exc)));root.append(g);continue
        opts=list(_MM_SIG_OUTPUTS[:3] if key==9 else _MM_SIG_OUTPUTS)
        for i,mode in enumerate(('dmr','fm')):
            g.append(_mm_list(prefix+mode,mode.upper()+' output',opts,opts[outputs[i]]))
        for i in range(10):
            for field,title,maximum,values in [('hz','Frequency (Hz)',3400,hz),('ms','Duration (ms)',900,ms)]:
                g.append(RadioSetting(prefix+field+str(i+1),'Step %d — %s (10-unit steps)'%(i+1,title),RadioSettingValueInteger(0,maximum,values[i],step=10)))
        root.append(g)
    return root


def _mm_sig_apply(b,settings):
    changes=_mm_changed_settings(settings,'mm_sig_')
    if not changes:return
    entries=_kv_entries(b)
    if entries is None:raise errors.RadioError('Invalid RFKV; signaling edit refused')
    known=set()
    for key,event,label in _MM_SIG_EVENTS:
        prefix='mm_sig_'+event+'_'
        updates={k[len(prefix):]:v for k,v in changes.items() if k.startswith(prefix)}
        if not updates:continue
        known.update(k for k in changes if k.startswith(prefix))
        outputs,hz,ms=_mm_sig_decode(entries.get(key),key)
        for field,value in updates.items():
            if field in ('dmr','fm'):
                outputs[0 if field=='dmr' else 1]=_MM_SIG_OUTPUTS.index(value)
            elif field[:2] in ('hz','ms') and field[2:].isdigit() and 1<=int(field[2:])<=10:
                (hz if field[:2]=='hz' else ms)[int(field[2:])-1]=int(value)
            else:raise errors.RadioError('Unknown signaling setting: '+field)
        encoded=_mm_sig_encode(outputs,hz,ms,key)
        # All-zero record has exactly the same effective values as absent.
        # Do not create an unused record on older firmware.
        target=encoded if any(encoded) else None
        if entries.get(key)!=target:_kv_replace(b,key,target)
        assert _mm_sig_decode(_kv_entries(b).get(key),key)==(outputs,hz,ms)
    if known!=set(changes):raise errors.RadioError('Unknown signaling tone event')


def _mm_changed_settings(settings,prefix):
    result={}
    def walk(group):
        for item in group:
            if isinstance(item,RadioSetting):
                if item.changed() and item.get_name().startswith(prefix):result[item.get_name()]=str(item.value)
            else:walk(item)
    walk(settings)
    return result


# Zone priority keys are indexed by physical slot, not display order.
# Lyra integration/current/zone-priority-caller-display.patch.
_MM_ZONE_PRIORITY_KEY=0x1E00


def _mm_zone_priority_settings(radio,b,entries):
    group=RadioSettingGroup('mm_zone_priorities','Zone priority channels (new firmware)')
    if entries is None:
        group.append(_ro('mm_zone_priority_unavailable','Zone priority','Invalid RFKV — read only'));return group
    for n in range(1,MAX_ZONES+1):
        zone=radio._zone_record(n,b)
        if not zone:continue
        raw=entries.get(_MM_ZONE_PRIORITY_KEY+n-1)
        label='Zone %d: %s — priority channel'%(n,zone['name'])
        if raw is not None and len(raw)!=2:
            group.append(_ro('mm_zone_priority_unknown_%d'%n,label,'Unknown record format — preserved'));continue
        priority=_u16(raw,0) if raw else 0
        opts=['0']
        for ref in dict.fromkeys(zone['members']):
            used,rec=radio._channel(ref,b)
            if used and _frequency(rec[0x10:0x14]) is not None:opts.append(str(ref))
        if str(priority) not in opts:
            group.append(_ro('mm_zone_priority_unknown_%d'%n,label,'Invalid existing priority %d — preserved'%priority));continue
        group.append(_mm_list('mm_zone_priority_%d'%n,label+' (0 = none)',opts,str(priority)))
    return group


def _mm_zone_priority_apply(radio,b,settings):
    changes=_mm_changed_settings(settings,'mm_zone_priority_')
    if not changes:return
    entries=_kv_entries(b)
    if entries is None:raise errors.RadioError('Invalid RFKV; priority edit refused')
    for name,value in changes.items():
        n=int(name.rsplit('_',1)[-1]); zone=radio._zone_record(n,b); priority=int(value)
        key=_MM_ZONE_PRIORITY_KEY+n-1; raw=entries.get(key)
        if not zone or (raw is not None and len(raw)!=2):raise errors.RadioError('Invalid zone priority record')
        if priority:
            if priority not in zone['members']:raise errors.RadioError('Priority must be a channel in this zone')
            used,rec=radio._channel(priority,b)
            if not used or _frequency(rec[0x10:0x14]) is None:raise errors.RadioError('Priority channel is not programmed')
        target=struct.pack('<H',priority) if priority else None
        if target!=raw:_kv_replace(b,key,target)

# DM-32UV physical roles: SK1, SK2, P1, P2 (RadioFoundry boards/dm32/board.c).
# IDs are from keyassign.h; do not renumber or expose unverified future IDs.
_MM_KEY_ROLES = ('SK1', 'SK2', 'P1 (Home)', 'P2 (Home)')
_MM_KEY_NAMES = {0:'Default',1:'Nothing',2:'Monitor',3:'Talk target',4:'Power level',
                 5:'Next zone',6:'Previous zone',7:'Scan',8:'Emergency (hold)',
                 11:'Key lock',12:'Call back',13:'Home zone',14:'Copy to VFO',
                 15:'Dual watch',16:'A/B',17:'VFO/Channel',18:'Tone burst',19:'TG name/number'}
_MM_KEY_ADDR = 0x7524


def _mm_key_allowed(role,hold):
    return {k:v for k,v in _MM_KEY_NAMES.items() if
            not (role>=2 and k in (2,8,18)) and
            not (hold and k in (2,18)) and not (not hold and k==8)}


def _mm_key_slots(b):
    return list(struct.unpack_from('<10H',b,_MM_KEY_ADDR))


def _mm_key_value(slots,role,hold):
    if slots[0]==0x4B02:
        return (slots[role+1] >> (8 if hold else 0)) & 255
    if slots[0]==0x4B01 and role<3:
        return slots[1+2*role+int(hold)]
    return 0


def _mm_keys_settings(b):
    g=RadioSettingGroup('mm_keys','Programmable keys — DM-32UV')
    slots=_mm_key_slots(b)
    # Unknown non-erased marker may belong to another layout; preserve it.
    if slots[0] not in (0x4B01,0x4B02,0,0xffff):
        g.append(_ro('mm_keys_unknown','Key assignments','Unknown layout; preserved'));return g
    for role,label in enumerate(_MM_KEY_ROLES):
        for hold in (False,True):
            allowed=_mm_key_allowed(role,hold); value=_mm_key_value(slots,role,hold)
            name='mm_key_%d_%d'%(role,int(hold)); title=label+' — '+('long press' if hold else 'short press')
            if value not in allowed:
                # Retired IDs 9/10 are interpreted as default by firmware, but other
                # unknown values are kept intact until supported by a newer driver.
                if value in (9,10):
                    g.append(_mm_list(name,title,list(allowed.values()),allowed[0]))
                else:g.append(_ro(name,title,'Unknown/unavailable function %d (preserved)'%value))
            else:g.append(_mm_list(name,title,list(allowed.values()),allowed[value]))
    return g


def _mm_keys_apply(b,settings):
    changes=_mm_changed_settings(settings,'mm_key_')
    if not changes:return
    slots=_mm_key_slots(b)
    if slots[0] not in (0x4B01,0x4B02,0,0xffff):raise errors.RadioError('Unknown key assignment layout')
    if slots[0]!=0x4B02:
        # Do not replace another firmware’s populated quick-key array.
        if slots[0]!=0x4B01 and any(v not in (0,0xffff) for v in slots[1:]):
            raise errors.RadioError('Unrecognized populated quick-key slots; use on-radio Settings > Keys first')
        old=slots;slots=[0x4B02]+[0]*9
        if old[0]==0x4B01:
            for role in range(3):
                for hold in (False,True):
                    v=_mm_key_value(old,role,hold)
                    # Firmware migration keeps allowed old IDs, drops retired ones.
                    if v in _mm_key_allowed(0,hold):slots[role+1]|=v<<(8 if hold else 0)
    for name,value in changes.items():
        _,_,role,hold=name.split('_');role=int(role);hold=int(hold)
        if role not in range(4) or hold not in (0,1):raise errors.RadioError('Unknown key role')
        allowed=_mm_key_allowed(role,bool(hold)); matches=[k for k,v in allowed.items() if v==value]
        if not matches:raise errors.RadioError('Function not permitted for this key gesture')
        shift=8*hold;slots[role+1]=(slots[role+1]&~(255<<shift))|(matches[0]<<shift)
    struct.pack_into('<10H',b,_MM_KEY_ADDR,*slots)


_MM_VFO_ADDRS = (0x7590,0x75C8)
_MM_VFO_MODES = ['FM','DMR']
_MM_VFO_BW = ['12.5 kHz','25 kHz']


def _mm_vfo_values(r):
    if r==b'\xff'*56:
        return dict(rx=0,tx=0,mode='FM',bw='12.5 kHz',rxonly='On',power=0,cc=0,ts=1,squelch=0)
    if r[0x18] not in (0,1) or r[0x19]>10 or r[0x37]>21:
        return None
    return dict(rx=_frequency(r[0x10:0x14]) or 0,tx=_frequency(r[0x14:0x18]) or 0,
                mode=_MM_VFO_MODES[r[0x18]],bw=_MM_VFO_BW[bool(r[0x33]&2)],
                rxonly='On' if r[0x33]&4 else 'Off',power=r[0x19],cc=r[0x2c]&15,
                ts=2 if r[0x31]&0x40 else 1,squelch=r[0x37])


def _mm_vfo_settings(b):
    root=RadioSettingGroup('mm_vfos','VFO A/B (codeplug records)')
    for i,at in enumerate(_MM_VFO_ADDRS):
        label='VFO '+('A' if i==0 else 'B');pre='mm_vfo_%d_'%i
        g=RadioSettingGroup('mm_vfo_%d'%i,label);r=b[at:at+56];v=_mm_vfo_values(r)
        if v is None:
            g.append(_ro(pre+'unsupported',label,'Unknown VFO layout — preserved'));root.append(g);continue
        # Keep the row in the same position after edits: bridge IDs are indexed paths.
        valid=bool(v['rx'] and v['tx'] and any(lo<=v['rx']<=hi for lo,hi in RX_BANDS) and any(lo<=v['tx']<=hi for lo,hi in RX_BANDS))
        g.append(_ro(pre+'notice','Current record','Codeplug VFO record; radio behavior must be verified.' if valid else 'Unset or outside supported bands. Enter valid RX and TX frequencies before applying.'))
        for field,title in [('rx','RX frequency (Hz)'),('tx','TX frequency (Hz)')]:
            g.append(RadioSetting(pre+field,title,RadioSettingValueInteger(0,999999990,v[field],step=10)))
        for field,title,opts in [('mode','Mode',_MM_VFO_MODES),('bw','Bandwidth',_MM_VFO_BW),('rxonly','Receive only',['Off','On'])]:
            g.append(_mm_list(pre+field,title,opts,v[field]))
        for field,title,lo,hi in [('power','Power index (0 = radio default)',0,10),('cc','DMR color code',0,15),('ts','DMR timeslot',1,2),('squelch','Squelch (0 = default)',0,21)]:
            g.append(_int_setting(pre+field,title,v[field],lo,hi))
        root.append(g)
    return root


def _mm_vfo_apply(b,settings):
    changes=_mm_changed_settings(settings,'mm_vfo_')
    if not changes:return
    known=set()
    for i,at in enumerate(_MM_VFO_ADDRS):
        prefix='mm_vfo_%d_'%i;updates={k[len(prefix):]:v for k,v in changes.items() if k.startswith(prefix)}
        if not updates:continue
        known.update(k for k in changes if k.startswith(prefix));r=bytearray(b[at:at+56]);v=_mm_vfo_values(bytes(r))
        if v is None or set(updates)-set(v):raise errors.RadioError('Unsupported VFO record or setting')
        for k,val in updates.items():v[k]=int(val) if isinstance(v[k],int) else val
        if v['mode'] not in _MM_VFO_MODES or v['bw'] not in _MM_VFO_BW or v['rxonly'] not in ('On','Off'):
            raise errors.RadioError('Invalid VFO mode/bandwidth/receive-only value')
        if not (0<=v['power']<=10 and 0<=v['cc']<=15 and 1<=v['ts']<=2 and 0<=v['squelch']<=21):raise errors.RadioError('Invalid VFO setting range')
        _freq_bytes(v['rx']);_freq_bytes(v['tx']);_mm_band_policy(v['mode'],v['rx'],v['tx'],v['rxonly']=='On')
        if not any(lo<=v['tx']<=hi for lo,hi in RX_BANDS):raise errors.RadioError('VFO TX frequency outside supported memory bands')
        if r==bytearray(b'\xff'*56):
            # Same initial channel shape as the reference CPS. New VFOs default RX-only.
            r=bytearray(56);r[:16]=_encode_name('VFO '+('A' if i==0 else 'B'),16);r[0x20:0x24]=b'\xff'*4;r[0x28]=0x16;r[0x33]=4
            updates=v
        if 'rx' in updates:r[0x10:0x14]=_freq_bytes(v['rx'])
        if 'tx' in updates:r[0x14:0x18]=_freq_bytes(v['tx'])
        if 'mode' in updates:r[0x18]=_MM_VFO_MODES.index(v['mode'])
        if 'bw' in updates:r[0x33]=(r[0x33]&~2)|(2 if v['bw']=='25 kHz' else 0)
        if 'rxonly' in updates:r[0x33]=(r[0x33]&~4)|(4 if v['rxonly']=='On' else 0)
        if 'power' in updates:r[0x19]=v['power']
        if 'cc' in updates:r[0x2c]=(r[0x2c]&0xf0)|v['cc']
        if 'ts' in updates:r[0x31]=(r[0x31]&~0x40)|(0x40 if v['ts']==2 else 0)
        if 'squelch' in updates:r[0x37]=v['squelch']
        if _mm_vfo_values(bytes(r))!=v:raise errors.RadioError('VFO readback mismatch')
        b[at:at+56]=r
    if known!=set(changes):raise errors.RadioError('Unknown VFO setting')


_MM_SPLASH_KEY=0x2000
_MM_SPLASH_MONO=1024
_MM_SPLASH_COLOR=8224
_MM_SPLASH_B64_LEN=12332 # ceil((1024+8224)/3)*4


def _mm_splash_payload(b,entries):
    legacy=(entries or {}).get(_MM_SPLASH_KEY)
    if legacy is None or len(legacy)!=_MM_SPLASH_MONO:return None
    r=bytes(b[SPLASH_START:SPLASH_END]);color=r[12:]
    if len(color)!=_MM_SPLASH_COLOR or r[:4]!=b'RFB1':return None
    if struct.unpack_from('<II',r,4)!=(zlib.crc32(legacy)&0xffffffff,zlib.crc32(color)&0xffffffff):return None
    return legacy+color


def _mm_splash_settings(b,entries):
    g=RadioSettingGroup('mm_splash','Startup image (DM-32UV color)')
    payload=_mm_splash_payload(b,entries)
    if payload is None:
        g.append(_ro('mm_splash_status','Startup image','No verified color record captured. Install a color image with the web CPS and READ again to enable replacement.'))
    else:
        g.append(_mm_string('mm_splash_payload','Packed startup image (Base64: legacy + color)',base64.b64encode(payload).decode('ascii'),_MM_SPLASH_B64_LEN))
    return g


def _mm_splash_apply(b,settings):
    changes=_mm_changed_settings(settings,'mm_splash_payload')
    if not changes:return
    if set(changes)!={'mm_splash_payload'}:raise errors.RadioError('Unknown startup image setting')
    entries=_kv_entries(b);old=_mm_splash_payload(b,entries)
    if old is None:raise errors.RadioError('Startup image replacement requires a verified existing color record')
    try:payload=base64.b64decode(changes['mm_splash_payload'],validate=True)
    except (ValueError,binascii.Error):raise errors.RadioError('Invalid startup image Base64')
    if len(payload)!=_MM_SPLASH_MONO+_MM_SPLASH_COLOR or base64.b64encode(payload).decode('ascii')!=changes['mm_splash_payload']:
        raise errors.RadioError('Startup image must contain the 64×64 legacy and 128×128 color payloads')
    legacy,color=payload[:_MM_SPLASH_MONO],payload[_MM_SPLASH_MONO:]
    if legacy!=old[:_MM_SPLASH_MONO]:_kv_replace(b,_MM_SPLASH_KEY,legacy)
    b[SPLASH_START:SPLASH_END]=b'RFB1'+struct.pack('<II',zlib.crc32(legacy)&0xffffffff,zlib.crc32(color)&0xffffffff)+color
    if _mm_splash_payload(b,_kv_entries(b))!=payload:raise errors.RadioError('Startup image readback mismatch')


def _mm_write_plan(before, after):
    """Only changed bytes inside known codeplug regions, grouped by sector."""
    if len(before) != IMAGE_SIZE or len(after) != IMAGE_SIZE:
        raise errors.RadioError('Wrong codeplug image size')
    if before[SPLASH_START:SPLASH_END]!=after[SPLASH_START:SPLASH_END]:
        if _mm_splash_payload(before,_kv_entries(before)) is None or _mm_splash_payload(after,_kv_entries(after)) is None:
            raise errors.RadioError('Unverified startup image change; WRITE refused')
    result = {}
    start = None
    for i, (a,b) in enumerate(zip(before, after)):
        if a != b:
            if not any(lo <= i < hi for lo,hi in WRITE_REGIONS):
                raise errors.RadioError('Change outside allowed codeplug regions at 0x%X' % i)
            if start is None:
                start = i
            elif i//SECTOR != start//SECTOR:
                result.setdefault(start//SECTOR, []).append((start,i))
                start = i
        elif start is not None:
            result.setdefault(start//SECTOR, []).append((start,i))
            start = None
    if start is not None:
        result.setdefault(start//SECTOR, []).append((start,len(after)))
    return result


class _CPSWire:
    """RadioFoundry open-firmware CPS transport on a CHIRP pipe."""
    def __init__(self, pipe):
        self.pipe = pipe
        # Per-connection read size. A legacy 2045-byte reply is consumed fully
        # before reducing the following requests to that size.
        self._memory_read_cap = READ_CHUNK
        LOG.info('XE1POC Multimode CPS READ start: %d-byte requests (adaptive)', READ_CHUNK)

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
            raise errors.RadioError('XE1POC Multimode reply timed out (%d/%d bytes). '
                                    'Check cable seating and that XE1POC multimode firmware is running.' % (len(out), length))
        return bytes(out)

    def _read_once(self, area, address, length):
        self.pipe.write(b'R'+bytes([area])+address.to_bytes(4,'big')+
                        length.to_bytes(2,'big'))
        lead = self._read(1)
        if lead != b'R':
            raise errors.RadioError('XE1POC Multimode CPS rejected READ (first byte %s). '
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
                    'XE1POC Multimode info length %d != expected %d' %
                    (count, RADIO_INFO_LENGTH))
        elif count != length:
            # Old CPS firmware responds with an honest 2045-byte clipping
            # limit, not the requested 4096 bytes. Consume the exact reply
            # *before* asking for the remaining address span. All other
            # unexpected sizes remain hard errors (never silently truncate).
            if (area in (1, 2) and length > CPS_LEGACY_READ_MAX
                    and count == CPS_LEGACY_READ_MAX):
                if self._memory_read_cap > CPS_LEGACY_READ_MAX:
                    LOG.warning('XE1POC Multimode CPS read clipped to 2045 bytes; '
                                'using legacy-sized requests for this session')
                    self._memory_read_cap = CPS_LEGACY_READ_MAX
            else:
                # A malformed but bounded response still has a payload.
                # Consume exactly the advertised bytes before a retry so
                # stale data cannot masquerade as the next R header.
                if 0 < count <= 32768:
                    self._read(count)
                raise errors.RadioError(
                    'XE1POC Multimode short/incorrect READ length: %d != %d' %
                    (count, length))
        return self._read(count)

    def _read_retry(self, area, address, length, retry):
        for attempt in range(retry + 1):
            try:
                return self._read_once(area, address, length)
            except (errors.RadioError, OSError) as exc:
                if attempt == retry:
                    raise
                LOG.warning('Retrying XE1POC Multimode read %X: %s', address, exc)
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
            raise errors.RadioError('XE1POC Multimode invalid negative READ length')
        result = bytearray()
        while len(result) < length:
            n = min(length - len(result), self._memory_read_cap)
            part = self._read_retry(area, address + len(result), n, retry)
            if not part or len(part) > n:
                raise errors.RadioError('XE1POC Multimode READ made invalid progress')
            result.extend(part)
        # Every byte must be present; no acceptance of partial memory reads.
        return bytes(result)

    def control(self, sub, args=b''):
        self.pipe.write(b'C'+bytes([sub])+args)
        if self._read(1) != b'-':
            raise errors.RadioError('XE1POC Multimode control C%d not acknowledged' % sub)

    def info(self):
        # 0x20 is the conventional request size, but the area-9 reply is
        # a fixed 46 bytes. _read_once handles that protocol exception.
        b = self.read(9, 0, 0x20)
        struct_version = int.from_bytes(b[0:4], 'little')
        if struct_version != 3:
            raise errors.RadioError(
                'Unsupported XE1POC Multimode info structure version %d (expected 3)' %
                struct_version)
        radio_type = int.from_bytes(b[4:8], 'little')
        flash_id = int.from_bytes(b[40:44], 'little')
        # In RadioFoundry's cps_openfw.c, board.cps == NULL (or no
        # radio_type callback) reports generic HR_C7000/UV380 type 6.
        # boards/dm32/board.c currently has no .cps hook. Real DM-32UV
        # firmware can therefore report 6 instead of the newer type 11.
        # Type 6 is AMBIGUOUS: other boards can use it. Validate the
        # DM-32UV physical mapping and RFKV *before* downloading channels.
        if radio_type == 6:
            if flash_id != 0x4018:
                raise errors.RadioError(
                    'Generic XE1POC Multimode type 6 with unexpected flash ID '
                    '0x%04X (expected 0x4018 for DM-32UV). READ refused.' % flash_id)
            LOG.info('XE1POC Multimode generic HR_C7000 type 6, 16MB flash; '
                     'DM-32UV layout verification required before READ')
        elif radio_type != 11:
            raise errors.RadioError(
                'XE1POC Multimode radio type %d detected; expected DM-32UV '
                'type 11 or verified generic HR_C7000 type 6.' % radio_type)
        else:
            LOG.info('XE1POC Multimode explicit DM-32UV type 11; flash ID 0x%04X', flash_id)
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
            raise errors.RadioError('XE1POC Multimode %s acknowledgement %r (wanted X%d)' %
                                    (context, reply, subtype))

    def write_sector(self, image, sector, begin, end):
        self.write_ranges(image, sector, [(begin,end)])

    def write_ranges(self, image, sector, ranges, tail=False):
        # One prepare/commit per changed sector. Untouched bytes remain on radio.
        if not ranges or any(not (sector*SECTOR <= a < b <= (sector+1)*SECTOR)
                             or not ((tail and a in KV_CONTINUATIONS and b==(sector+1)*SECTOR and _kv_continuation(image)==a) or any(lo <= a < b <= hi for lo,hi in WRITE_REGIONS))
                             for a,b in ranges):
            raise errors.RadioError('Unsafe sector write range')
        physical_sector = sector + PHYSICAL_OFFSET // SECTOR
        self.pipe.write(b'X\x01' + physical_sector.to_bytes(3, 'big'))
        self._ack(1, 'prepare sector 0x%X' % physical_sector)
        for begin,end in ranges:
            for pos in range(begin, end, 32):
                n = min(32, end - pos)
                self.pipe.write(b'X\x02' + (pos + PHYSICAL_OFFSET).to_bytes(4, 'big') +
                                n.to_bytes(2, 'big') + bytes(image[pos:pos+n]))
                self._ack(2, 'sector data 0x%X' % pos)
        self.pipe.write(b'X\x03')
        self._ack(3, 'sector commit 0x%X' % sector)

    def stop(self):
        self.control(5)


class _DM36Wire(_CPSWire):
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
        radio_type = super().info()
        if radio_type != 6:
            raise errors.RadioError('DM-36 requires generic HR_C7000 CPS type 6')
        version = self._debug_version()
        board = ''.join(c for c in version['board'].lower() if c.isalnum())
        if board not in ('dm36', 'baofengdm36'):
            raise errors.RadioError('DM-36 selection does not match board %r; no flash written' % version['board'])
        return radio_type


@directory.register
class BaofengDM32UVMultimode(chirp_common.CloneModeRadio):
    """XE1POC DM-32UV multimode firmware (READ/WRITE test beta)."""
    VENDOR = 'Baofeng'
    MODEL = 'PC-DM-32UV Multimode'
    VARIANT = 'XE1POC (WRITE beta)'
    BAUD_RATE = 115200
    _wire_class = _CPSWire
    _memsize = IMAGE_SIZE
    # PocketCHIRP's Digital tab needs real CHIRP subdevices; the RadioFoundry
    # codeplug is still one shared image (there is no extra radio read).
    POCKETCHIRP_REQUIRED_SUBDEVICES = (
        'Channels', 'Digital Contacts', 'RX Group Lists',
        'RX Group Members', 'Zones', 'Zone Members A/B', 'DMR Radio IDs')

    @classmethod
    def get_prompts(cls):
        p = chirp_common.RadioPrompts()
        p.experimental = ('XE1POC multimode firmware only. Targeted live WRITE beta. '
                          'Use a fresh READ before editing. Hardware WRITE testing pending. '
                          'Expanded RFKV requires a safe inactive tag page for changed continuation data. ')
        p.pre_download = ('Power on the XE1POC multimode radio normally, fully seat the programming plug, '
                          'and select this driver. The stock PSEARCH protocol is not used.')
        p.pre_upload = ('Write only to the same radio after a fresh READ. Keep a backup and do not disconnect during programming.')
        return p

    @classmethod
    def match_model(cls, filedata, filename):
        if len(filedata) != IMAGE_SIZE:
            return False
        try:
            sector = bytes(filedata.get(KV_OFFSET, 16)) if hasattr(filedata, 'get') else bytes(filedata[KV_OFFSET:KV_OFFSET+16])
        except Exception:
            return False
        try:
            raw = filedata.get_packed() if hasattr(filedata, 'get_packed') else filedata
            if isinstance(raw, str):
                raw = raw.encode('latin-1')
            raw = bytes(raw)
            return _mm_has_evidence(raw)
        except Exception:
            return False

    def _data(self):
        return bytes(self._mmap.get_packed())

    def process_mmap(self):
        if self._mmap is None:
            return
        b = self._data()
        if len(b) != IMAGE_SIZE:
            raise errors.RadioError('XE1POC Multimode image must be exactly %d bytes, got %d' % (IMAGE_SIZE,len(b)))
        self._entries = _kv_entries(b)
        if self._entries is None:
            if _kv_continuation(b) is not None:
                raise errors.RadioError('RFKV continuation is missing or invalid. Read a fresh codeplug.')
            LOG.warning('XE1POC Multimode RFKV area missing or invalid; P25/NXDN tags unavailable')

    def _status(self, done, maximum, message):
        if self.status_fn:
            s = chirp_common.Status()
            s.cur, s.max, s.msg = done, maximum, message
            self.status_fn(s)

    def sync_in(self):
        wire = self._wire_class(self.pipe)
        radio_type = wire.info()  # First validate RadioFoundry v3 info structure.
        total = sum(e-s for s,e in REGIONS)
        img = bytearray(b'\xff'*IMAGE_SIZE)
        done = 0
        started = False
        try:
            wire.start()
            started = True
            if radio_type == 6:
                # Do not trust generic type 6 on its own. The DM-32UV has
                # its open-firmware image at physical +0x700000, unlike a
                # UV380's unoffset image. Prove the mapped RFKV sector is
                # well-formed (CRC, records) before reading other regions.
                probe = bytearray(KV_SIZE)
                for pos in range(0, KV_SIZE, READ_CHUNK):
                    amount = min(READ_CHUNK, KV_SIZE-pos)
                    probe[pos:pos+amount] = wire.read(
                        1, PHYSICAL_OFFSET+KV_OFFSET+pos, amount)
                candidate = bytearray(b'\xff'*(KV_OFFSET+KV_SIZE))
                candidate[KV_OFFSET:KV_OFFSET+KV_SIZE] = probe
                if _kv_entries(candidate, root_only=True) is None:
                    raise errors.RadioError(
                        'XE1POC Multimode type 6 is generic and DM-32UV layout '
                        'verification failed: no valid RFKV sector at '
                        'physical 0x%06X. Wrong model or firmware? READ '
                        'stopped without writing.' % (PHYSICAL_OFFSET+KV_OFFSET))
                LOG.info('XE1POC DM-32UV Multimode generic type 6: '
                         '0x700000 mapping and RFKV CRC verified')
                img[KV_OFFSET:KV_OFFSET+KV_SIZE] = probe
                done += KV_SIZE
                self._status(done, total, 'XE1POC DM-32UV Multimode layout verified')
            for start, end in REGIONS:
                if radio_type == 6 and start == KV_OFFSET and end == KV_OFFSET+KV_SIZE:
                    continue  # Already read and verified in the early probe.
                for at in range(start, end, READ_CHUNK):
                    length = min(READ_CHUNK, end-at)
                    img[at:at+length] = wire.read(1, at+PHYSICAL_OFFSET, length)
                    done += length
                    self._status(done, total, 'XE1POC DM-32UV Multimode READ %d/%d bytes' % (done,total))
            offset = _kv_continuation(img)
            if offset is not None:
                total += KV_SIZE
                sector = offset & ~(KV_SIZE - 1)
                img[sector:sector+KV_SIZE] = wire.read(1, PHYSICAL_OFFSET+sector, KV_SIZE)
                if _kv_entries(img) is None:
                    raise errors.RadioError('RFKV continuation failed validation. Read stopped.')
                done += KV_SIZE
                self._status(done, total, 'XE1POC DM-32UV RFKV continuation read')
            # The reference CPS reads color data only on SPLASH_COLOR builds.
            # This older CPS-only transport has no build-feature query; probe the
            # documented read-only address only when the legacy key exists.
            legacy=(_kv_entries(img) or {}).get(_MM_SPLASH_KEY)
            if legacy is not None and len(legacy)==_MM_SPLASH_MONO:
                try:
                    header=wire.read(1,PHYSICAL_OFFSET+SPLASH_START,12,retry=0)
                    if header[:4]==b'RFB1' and int.from_bytes(header[4:8],'little')==zlib.crc32(legacy)&0xffffffff:
                        color=wire.read(1,PHYSICAL_OFFSET+SPLASH_START+12,_MM_SPLASH_COLOR)
                        if int.from_bytes(header[8:12],'little')==zlib.crc32(color)&0xffffffff:
                            img[SPLASH_START:SPLASH_END]=header+color
                        else:LOG.warning('DM-32UV color splash CRC mismatch; image replacement disabled')
                except (errors.RadioError,OSError) as exc:
                    LOG.warning('Optional DM-32UV color splash READ unavailable: %s',exc)
            wire.stop()
            started = False
        finally:
            if started:
                # Don't mask the real error if session completion fails.
                try: wire.stop()
                except Exception: LOG.warning('XE1POC Multimode CPS exit failed', exc_info=True)
        if _kv_entries(img) is None:
            raise errors.RadioError('READ returned no valid XE1POC Multimode RFKV area; image rejected')
        if not _mm_has_evidence(img):
            LOG.warning('No active YSF/M17/D-STAR tag found; firmware identity is not confirmed by the image')
        self._mmap = memmap.MemoryMapBytes(bytes(img))
        self.process_mmap()
        self._rf_write_armed = False  # Fresh READ means no pending local edit.
        _RF_PENDING_EDITS.pop(_rf_sha(img), None)
        self._rf_original_image = bytes(img)  # READ snapshot; never blindly write changed radio state.
        self._status(total, total, 'XE1POC DM-32UV Multimode READ complete')

    def sync_out(self):
        image = self._data()
        key = _rf_sha(image)
        baseline = _RF_PENDING_EDITS.get(key)
        if baseline is None and getattr(self, '_rf_write_armed', False):
            baseline = getattr(self, '_rf_original_image', None)
        if baseline is None:
            raise errors.RadioError('No validated edit baseline: READ this radio again and apply edits before WRITE')
        if len(baseline) != IMAGE_SIZE or _kv_entries(baseline) is None or _kv_entries(image) is None:
            raise errors.RadioError('Invalid multimode codeplug or RFKV CRC; WRITE refused')
        image = bytearray(image)
        # Continuation writes are planned separately against actual flash.
        ordinary = bytearray(image)
        for pos in (_kv_continuation(baseline), _kv_continuation(image)):
            if pos:
                end = (pos & ~4095) + KV_SIZE
                ordinary[pos:end] = baseline[pos:end]
        spans = _mm_write_plan(baseline, ordinary)
        if ordinary != image:
            spans[KV_OFFSET//SECTOR] = [(KV_OFFSET, KV_OFFSET+KV_SIZE)]
        if not spans:
            self._status(1, 1, 'XE1POC Multimode: no codeplug changes to write')
            return
        wire = self._wire_class(self.pipe)
        started = False
        total = sum(b-a for ranges in spans.values() for a,b in ranges)
        done = 0
        try:
            wire.info()
            started = True
            wire.start(writing=True)
            # Confirm the mapping and exact RFKV baseline on the physical radio,
            # even when only analog channels were edited. No write on mismatch.
            live_kv = wire.read(1, PHYSICAL_OFFSET+KV_OFFSET, KV_SIZE)
            if live_kv != baseline[KV_OFFSET:KV_OFFSET+KV_SIZE]:
                raise errors.RadioError('Radio RFKV baseline changed; READ again before WRITE')
            staged = _stage_tail(wire, baseline, image)
            if staged:
                spans[KV_OFFSET//SECTOR] = [(KV_OFFSET, KV_OFFSET+KV_SIZE)]
            if baseline[SPLASH_START:SPLASH_END]!=ordinary[SPLASH_START:SPLASH_END]:
                live_color=wire.read(1,PHYSICAL_OFFSET+SPLASH_START,SPLASH_END-SPLASH_START)
                if live_color!=baseline[SPLASH_START:SPLASH_END]:
                    raise errors.RadioError('Radio startup image changed; READ again before WRITE')
            # Preflight every changed byte before the first sector commit.
            # Compare only changed spans, not volatile unrelated radio settings.
            for sector, ranges in spans.items():
                if sector == KV_OFFSET//SECTOR:
                    continue
                for lo,hi in WRITE_REGIONS:
                    checks = [(a,b) for a,b in ranges if lo <= a < b <= hi]
                    if not checks:
                        continue
                    first,last = checks[0][0],checks[-1][1]
                    # A large read from 0x7500 provides the same live VFO overlay as sync_in.
                    if first<0x7600 and last>0x7590:
                        first=0x7500;last=max(last,0x8500)
                    live = wire.read(1, PHYSICAL_OFFSET+first, last-first)
                    for a,b in checks:
                        if live[a-first:b-first] != baseline[a:b]:
                            raise errors.RadioError('Radio codeplug changed at 0x%X; READ again before WRITE' % a)
            # Write ordinary records first and RFKV metadata last. No commit retries.
            _RF_PENDING_EDITS.pop(key, None)
            self._rf_write_armed = False  # On any commit failure require a fresh READ.
            if staged:
                pos, block = staged
                wire.write_ranges(image, pos//SECTOR, [(pos,pos+len(block))], tail=True)
                if wire.read(1, PHYSICAL_OFFSET+pos, len(block)) != block:
                    raise errors.RadioError('RFKV continuation verification failed before root commit')
            for sector in sorted(spans, key=lambda n: (n == KV_OFFSET//SECTOR, Z_BITMAP//SECTOR <= n <= (Z_DATA+MAX_ZONES*(16+80*2)-1)//SECTOR, n == Z_BITMAP//SECTOR, n)):
                wire.write_ranges(image, sector, spans[sector])
                if sector == KV_OFFSET//SECTOR and wire.read(1, PHYSICAL_OFFSET+KV_OFFSET, KV_SIZE) != image[KV_OFFSET:KV_OFFSET+KV_SIZE]:
                    raise errors.RadioError('RFKV root verification failed')
                done += sum(b-a for a,b in spans[sector])
                self._status(done, total, 'XE1POC DM-32UV Multimode WRITE %d/%d changed bytes' % (done,total))
            wire.stop()
            started = False
            # Documented CPS close then save/reboot; require the control ACK.
            wire.control(6, b'\x00')
            _RF_PENDING_EDITS.pop(key, None)
            self._rf_write_armed = False
            self._rf_original_image = bytes(image)
            self._mmap = memmap.MemoryMapBytes(bytes(image))
            self._status(total, total, 'XE1POC DM-32UV Multimode WRITE acknowledged; reboot requested')
        finally:
            if started:
                try: wire.stop()
                except Exception: LOG.warning('XE1POC DM-32UV Multimode CPS exit failed', exc_info=True)


    def _channel(self, n, b=None):
        if b is None:
            b = self._data()
        bitmap, addr = channel_addr(n)
        used = bool(b[bitmap+((n-1)%128)//8] & (1 << ((n-1)%8)))
        return used, b[addr:addr+CHANNEL_SIZE]

    def _mode(self, n, r, entries):
        tag = _tag(n, r, entries)
        if tag and tag['kind'] in MODES:
            return ('P25' if tag['kind']==3 else 'DMR' if tag['kind']==1 else MODES[tag['kind']]), tag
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
            self._rf_original_image = _rf_capture_edit(before, after)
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
        if members != old['members']:
            entries=_kv_entries(b)
            if entries is None:raise errors.RadioError('Invalid RFKV; zone edit refused')
            key=_MM_ZONE_PRIORITY_KEY+n-1; raw=entries.get(key)
            if raw is not None:
                if len(raw)!=2:raise errors.RadioError('Unknown zone priority format; zone edit refused')
                if _u16(raw,0) not in members:_kv_replace(b,key,None)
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
        f.valid_modes = ['FM','NFM','WFM','DMR','P25','NXDN','AM','YSF','M17','D-STAR','DPMR','AUTO','TETRA TMO','TETRA DMO']
        f.valid_tmodes = ['','Tone','TSQL','DTCS','Cross']
        f.valid_cross_modes = ['Tone->Tone','DTCS->DTCS','Tone->DTCS','DTCS->Tone',
                               'Tone->','->Tone','DTCS->','->DTCS']
        f.valid_duplexes = ['', '+', '-', 'split', 'off']
        f.valid_skips = ['', 'S']
        f.valid_name_length = 16
        f.valid_bands = list(RX_BANDS)
        return f

    def pocketchirp_is_empty(self, number):
        n = int(number)
        if not 1 <= n <= MAX_CHANNELS:
            return False
        used, _ = self._channel(n)
        return not used

    def get_memory(self, number):
        n = int(number)
        if not 1 <= n <= MAX_CHANNELS:
            raise errors.InvalidMemoryLocation(n)
        used, r = self._channel(n)
        m = chirp_common.Memory(number=n, empty=not used)
        if not used:
            m.extra = RadioSettingGroup('rf', 'Multimode channel')
            blank=bytearray(56); blank[0x37]=10
            _mm_common_fields(m.extra,blank)
            return _mm_complete_channel_settings(m, 'FM')
        rx, tx = _frequency(r[0x10:0x14]), _frequency(r[0x14:0x18])
        if rx is None or tx is None:
            m.empty = True
            m.immutable = ["empty", "name", "freq", "mode"]
            return m
        m.name = _clean_name(r[:16])
        m.freq = rx
        mode, tag = self._mode(n, r, self._entries)
        if mode in ('FM','NFM') and _mm_broadcast(rx) and not tag:
            mode = 'WFM'
        m.mode = mode
        if mode in ('DPMR','AUTO') and tag['flags']&16:
            m.freq += 5
        rxonly = (not bool(tag['flags']&1)) if tag and (mode in EXTENDED or tag['kind']==1) else _rx_only(r)
        if mode in ('AM','WFM','DPMR','AUTO','TETRA TMO','TETRA DMO') or _mm_rx_only_band(rx) or _mm_rx_only_band(tx):
            rxonly = True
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
        if mode == 'DMR':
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
                rx_nac, tx_nac = _mm_p25_nacs(q)
                ex.append(_int_setting('rf_p25_rx_nac', 'P25 RX NAC (decimal; 3966=Any)',rx_nac,0,4095))
                ex.append(_int_setting('rf_p25_tx_nac', 'P25 TX NAC (decimal)',tx_nac,0,4095))
                ex.append(RadioSetting('rf_p25_selective', 'P25 Selective Squelch',RadioSettingValueBoolean(bool(q[0]&1))))
        if tag and mode == 'NXDN':
            q = tag['params'].ljust(3,b'\x00')
            ex.append(_int_setting('rf_nxdn_rx_ran','NXDN RX RAN (0=Any)', q[1] if q[1]<=63 else 0,0,63))
            ex.append(_int_setting('rf_nxdn_tx_ran','NXDN TX RAN', (q[2]&63) if q[2]&0xc0==0x80 else ((q[1] if q[1]<=63 else 0) or 1),0,63))
            ex.append(RadioSetting('rf_nxdn_4800','NXDN 4800 bps (off=9600)',RadioSettingValueBoolean(bool(q[0]&4))))
            ex.append(RadioSetting('rf_nxdn_selective','NXDN Selective Squelch',RadioSettingValueBoolean(bool(q[0]&1))))
        if mode in TETRA_MODES:
            ex.append(_ro('rf_tetra_rx_only', 'TETRA mode', 'Receive-only (TMO/DMO; PTT locked; base DMR RX-only)'))
        elif tag and mode in EXTRA_KINDS:
            _mm_channel_settings(ex, mode, tag['params'])
        if tag and mode in ('P25','NXDN'):
            ex.append(_int_setting('tx_contact','TX contact number', min(_u16(r,0x2e),1024) if _u16(r,0x2e)<=1024 else 0,0,1024))
        _mm_common_fields(ex,r)
        if tag and tag['kind'] not in MODES:
            label = {10: 'dPMR', 11: 'AUTO', 12: 'TETRA TMO', 13: 'TETRA DMO'}.get(tag['kind'], 'Kind %d' % tag['kind'])
            ex.append(_ro('pc_preserved_mode', 'Firmware mode (read only)', label))
        m.extra = ex
        if (tag and (tag['kind'] in (1,3,8) or tag['kind'] not in MODES)) or (mode=='DMR' and 0x5aa5<=_u16(r,0x34)<=0x5aaa):
            m.immutable = ['name','freq','duplex','offset','mode','tmode','rtone','ctone','dtcs','rx_dtcs','cross_mode','skip']
        return _mm_complete_channel_settings(m, mode)

    def set_memory(self, mem):
        """Stage offline edits; sync_out applies only validated changed bytes."""
        n = int(mem.number)
        if not 1 <= n <= 1024:
            raise errors.InvalidMemoryLocation(n)
        b = bytearray(self._data())
        before = bytes(b)
        if not hasattr(self, '_rf_original_image'):
            self._rf_original_image = before
        bitmap, addr = channel_addr(n)
        bit = 1<<((n-1)%8)
        slot = bitmap + ((n-1)%128)//8
        r = bytearray(b[addr:addr+CHANNEL_SIZE])
        old_tag = _tag(n, r, _kv_entries(b)) if b[slot] & bit else None
        if b[slot]&bit and old_tag and (old_tag['kind'] in (1,3,8) or old_tag['kind'] not in MODES):
            raise errors.RadioError('Trunked, NXDN scrambler and unknown mode records are read-only in this beta')
        if b[slot]&bit and not old_tag and r[0x18]==1 and 0x5aa5<=_u16(r,0x34)<=0x5aaa:
            raise errors.RadioError('DMR privacy channel edits are disabled until privacy handling is validated')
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
                self._rf_original_image = _rf_capture_edit(before, bytes(b))
            self._mmap = memmap.MemoryMapBytes(bytes(b))
            self.process_mmap()
            return
        if not 1 <= mem.freq < 1000000000:
            raise errors.RadioError('Invalid receive frequency')
        mode = mem.mode
        if mode not in ('FM','NFM','WFM','DMR') + EXTENDED:
            raise errors.RadioError('Unsupported XE1POC Multimode mode: %s' % mode)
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
        if mode in ('AM','WFM','DPMR','AUTO','TETRA TMO','TETRA DMO'):
            rxonly = True
        if mode in TETRA_MODES:
            tx = mem.freq
        fine = mode in ('DPMR','AUTO')
        if fine:
            if mem.freq % 5:
                raise errors.RadioError('Use a 5 Hz channel step')
            tx = mem.freq
        _mm_band_policy(mode, mem.freq, tx, rxonly)
        broadcast = _mm_broadcast(mem.freq) and mode in ('FM','NFM','WFM')
        if mode == 'WFM':
            mode = 'FM'  # actual CPS record is ordinary FM; tuner selected by RX frequency
        if not (b[slot]&bit) or all(x==255 for x in r):
            old_tag=None
            r = bytearray(56)
            r[:16]=b'\xff'*16
            r[0x20:0x24]=b'\xff'*4
            r[0x28]=0x16
            r[0x37]=10
        r[:16] = _encode_name(mem.name)
        r[0x10:0x14]=_freq_bytes(mem.freq - (mem.freq%10 if fine else 0))
        r[0x14:0x18]=_freq_bytes(tx - (tx%10 if fine else 0))
        # A tagged channel with base-record flag 1 is also a real FM/DMR
        # channel; keep that independent mode during metadata edits.
        if not (old_tag and old_tag['flags']&2 and MODES.get(old_tag['kind'])==mode):
            r[0x18] = 1 if mode == 'DMR' or mode in EXTENDED else 0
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
        rx_bits = old_rx_bit if old_tag and old_tag['flags']&2 and MODES.get(old_tag['kind'])==mode else (4 if rxonly or mode in EXTENDED else 0)
        r[0x33] = (r[0x33]&~0x36) | bw_bits | rx_bits | skip_bits
        if mode in ('FM','NFM') and not broadcast:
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
        elif mode == 'DMR':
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
            if not rxonly and not 1 <= contact <= 1024:
                raise errors.RadioError('Transmitting DMR requires a local TX contact; use RX-only or select a contact')
            if contact != shown_contact:
                r[0x2e:0x30]=contact.to_bytes(2,'little')
            if group != shown_group:
                r[0x2b]=group
        _mm_apply_common(mem,r,mode)
        b[slot] |= bit
        b[addr:addr+CHANNEL_SIZE] = r
        if mode in ('P25','NXDN'):
            contact = int(_extra(mem,'tx_contact',_u16(r,0x2e) if _u16(r,0x2e)<=1024 else 0))
            if not 0 <= contact <= 1024:
                raise errors.RadioError('Invalid contact slot')
            if contact != (_u16(r,0x2e) if _u16(r,0x2e)<=1024 else 0):
                r[0x2e:0x30] = contact.to_bytes(2,'little')
                b[addr:addr+CHANNEL_SIZE] = r
            kind = 2 if mode=='P25' else 4
            q = bytearray(old_tag['params'] if old_tag and old_tag['kind']==kind else b'')
            minlen = 5 if kind==2 else 3
            if len(q) < minlen:q.extend(b'\x00'*(minlen-len(q)))
            if kind == 2:
                old_rx,old_tx = _mm_p25_nacs(q)
                rx = int(_extra(mem,'rf_p25_rx_nac',old_rx))
                tx = int(_extra(mem,'rf_p25_tx_nac',old_tx))
                if not 0<=rx<=4095 or rx==0xf7f or not 0<=tx<=4095 or tx in (0xf7e,0xf7f):
                    raise errors.RadioError('Invalid P25 NAC; wildcard is RX only')
                q[0] = (q[0]&~3)|(1 if _extra(mem,'rf_p25_selective',bool(q[0]&1)) else 0)
                if rx != old_rx or tx != old_tx:
                    q[1:3]=(0 if rx==0x293 else 0x8000|rx).to_bytes(2,'little')
                    q[3:5]=(0 if tx==(0x293 if rx==0xf7e else rx) else 0x8000|tx).to_bytes(2,'little')
            else:
                q[0] = ((q[0]&~5) | (1 if _extra(mem,'rf_nxdn_selective',bool(q[0]&1)) else 0) |
                        (4 if _extra(mem,'rf_nxdn_4800',bool(q[0]&4)) else 0))
                old_rx = q[1] if q[1]<=63 else 0
                old_tx = q[2]&63 if q[2]&0xc0==0x80 else old_rx or 1
                rx = int(_extra(mem,'rf_nxdn_rx_ran',old_rx))
                tx = int(_extra(mem,'rf_nxdn_tx_ran',old_tx))
                if not 0<=rx<=63 or not 0<=tx<=63: raise errors.RadioError('Invalid NXDN RAN')
                if rx!=old_rx or tx!=old_tx:
                    q[1]=rx
                    q[2]=0 if tx==(rx or 1) else 0x80|tx
            if old_tag and old_tag['kind']==kind:
                head = bytearray(old_tag['raw'][:old_tag['param_offset']])
                head[2:4] = _name_check(r[:16]).to_bytes(2,'little')
                head[4] = (head[4]&~1) | (0 if rxonly else 1)
            else:
                head = bytearray(bytes([kind, 0xff])+_name_check(r[:16]).to_bytes(2,'little')+bytes([0 if rxonly else 1]))
            new_tag=bytes(head)+bytes(q)
            if not old_tag or new_tag != old_tag['raw']:
                _kv_replace(b,0x400+n-1,new_tag)
        elif mode in EXTRA_KINDS:
            kind = EXTRA_KINDS[mode]
            old = old_tag if old_tag and old_tag['kind']==kind else None
            params = _mm_encode_channel(mem, mode, old['params'] if old else None)
            head = bytearray(old['raw'][:old['param_offset']]) if old and mode not in TETRA_MODES else bytearray([kind,255,0,0,0])
            head[2:4] = _name_check(r[:16]).to_bytes(2,'little')
            head[4] = 0 if mode in TETRA_MODES else ((head[4]&~1) | (0 if rxonly else 1))
            if fine:
                head[4] = (head[4]&~16) | (16 if mem.freq%10==5 else 0)
            val = bytes(head)+params
            if not old or val != old['raw']:
                _kv_replace(b,0x400+n-1,val)
        elif old_tag or (not (before[slot]&bit) and 0x400+n-1 in (_kv_entries(b) or {})):
            _kv_replace(b,0x400+n-1,None)
        if b != before:
            self._rf_write_armed = True
            self._rf_original_image = _rf_capture_edit(before, bytes(b))
        self._mmap = memmap.MemoryMapBytes(bytes(b))
        self.process_mmap()

    def pocketchirp_import_memory(self, mem, fields):
        """Translate portable digital options into this driver's typed extras."""
        mem.extra = RadioSettingGroup('rf', 'Multimode channel')
        _mm_complete_channel_settings(mem, mem.mode)
        allowed = {
            'DMR': ('color_code','timeslot'),
            'P25': ('rf_p25_rx_nac','rf_p25_tx_nac','rf_p25_selective'),
            'NXDN': ('rf_nxdn_rx_ran','rf_nxdn_tx_ran','rf_nxdn_4800','rf_nxdn_selective'),
            'YSF': ('ysf_dt','ysf_narrow','ysf_rx_dgid','ysf_tx_dgid','ysf_destination'),
            'M17': ('m17_can','m17_destination'),
            'D-STAR': ('dstar_urcall','dstar_rpt1','dstar_rpt2'),
        }.get(mem.mode, ())
        selected = RadioSettingGroup('rf', 'Imported mode settings')
        # Never interpret a source codeplug's contact/group slot as a local slot.
        for name in allowed + (('tx_contact','rx_group') if mem.mode=='DMR' else ('tx_contact',) if mem.mode in ('P25','NXDN') else ()):
            setting = mem.extra[name]
            if name in allowed and name in fields and fields[name] is not None and fields[name] != '':
                v = fields[name]
                if isinstance(setting.value, RadioSettingValueBoolean):
                    if str(v).lower() not in ('true','false','1','0','yes','no','on','off'):
                        raise errors.RadioError('Invalid boolean for '+name)
                    v = str(v).lower() in ('true','1','yes','on')
                elif isinstance(setting.value, RadioSettingValueInteger):
                    v = int(str(v),16) if str(v).lower().startswith('0x') else int(v)
                else:
                    v = str(v)
                    if name == 'ysf_dt':
                        v = {'V/D-1':'VD1','VD-1':'VD1','V/D-2':'DN','VD2':'DN','0':'VD1','1':'Data FR','2':'DN','3':'VW'}.get(v.upper(),v)
                setting.value = v
            elif name == 'dstar_urcall':
                setting.value = 'CQCQCQ'
            elif name == 'ysf_dt':
                setting.value = 'DN'
            elif name == 'ysf_tx_dgid':
                setting.value = int(selected['ysf_rx_dgid'].value)
            selected.append(setting)
        mem.extra = selected
        if mem.mode == 'DMR' and mem.duplex != 'off':
            raise errors.RadioError('Import DMR as receive-only, then assign a local TX contact before enabling TX')
        if mem.mode in ('AM','WFM','DPMR','AUTO') or _mm_rx_only_band(mem.freq):
            mem.duplex, mem.offset = 'off', 0
        tx = mem.offset if mem.duplex == 'split' else mem.freq + (mem.offset if mem.duplex == '+' else -mem.offset if mem.duplex == '-' else 0)
        _mm_band_policy(mem.mode, mem.freq, tx, mem.duplex == 'off')
        if mem.mode in EXTRA_KINDS:
            _mm_encode_channel(mem, mem.mode, None)
        elif mem.mode == 'P25':
            rx = int(_extra(mem,'rf_p25_rx_nac',0x293))
            tx = int(_extra(mem,'rf_p25_tx_nac',0x293))
            if rx == 0xf7f or tx in (0xf7e,0xf7f):
                raise errors.RadioError('Invalid P25 NAC; wildcard is RX only')
        return mem

    def get_settings(self):
        b = self._data()
        out = RadioSettings()
        info = RadioSettingGroup('info','XE1POC / DM-32UV Multimode')
        info.append(_ro('driver','Driver revision',REVISION))
        info.append(_ro('baud','Transport','115200 8N1 / open-firmware CPS'))
        info.append(_ro('safety','WRITE safety','WRITE beta: targeted codeplug writes; fresh baseline required'))
        info.append(_ro('kv','Extended mode sector','VALID' if self._entries is not None else 'NOT VALID'))
        info.append(_ro('size','Image bytes',IMAGE_SIZE))
        out.append(info)
        out.append(_mm_global_settings(b,self._entries))
        out.append(_mm_collection_settings(b))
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
        # Append groups to preserve existing bridge setting identities.
        out.append(_mm_sig_settings(self._entries))
        out.append(_mm_zone_priority_settings(self,b,self._entries))
        out.append(_mm_keys_settings(b))
        out.append(_mm_vfo_settings(b))
        out.append(_mm_splash_settings(b,self._entries))
        return out

    def set_settings(self, settings):
        before = self._data()
        b = bytearray(before)
        _mm_apply_settings(b, settings)
        _mm_apply_collections(b, settings)
        _mm_sig_apply(b, settings)
        _mm_zone_priority_apply(self,b,settings)
        _mm_keys_apply(b,settings)
        _mm_vfo_apply(b,settings)
        _mm_splash_apply(b,settings)
        self._update_collection(before,b)


# --- PocketCHIRP DMR tab projections (CHIRP subdevice contract) ---
# These are views, not new clone-mode drivers. They share the root image and
# may NEVER initiate a radio read or WRITE. Non-channel collections are
# deliberately read-only until a hardware-verified editor is implemented.
class _RFView(chirp_common.CloneModeRadio):
    VENDOR = 'Baofeng' + ""  # internal view, not a catalog entry
    MODEL = 'PC-DM-32UV Multimode' + ""  # internal view, not a catalog entry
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
        f.valid_bands = [(136000000,174000000),(400000000,480000000)]
        f.valid_name_length = self.NAME_LIMIT
        f.memory_bounds = (self.START,self.END)
        f.can_delete = False
        return f

    def _row(self, n, name='', empty=False):
        mem = chirp_common.Memory(number=int(n), empty=bool(empty))
        mem.name = str(name or '')[:self.NAME_LIMIT]
        mem.freq = 446000000  # UI placeholder only; not a channel frequency
        mem.duplex = ''
        mem.mode = 'FM'  # metadata, not an RF channel
        mem.extra = RadioSettingGroup('rf_collection', 'RadioFoundry DMR collection')
        self._mark_collection(mem)
        mem.immutable = ['name', 'freq', 'duplex', 'offset', 'mode',
                         'tmode', 'rtone', 'ctone', 'dtcs', 'rx_dtcs',
                         'cross_mode', 'skip', 'empty']
        return mem

    def _mark_collection(self, mem):
        """Tag non-RF subdevice rows so UI tools can skip synthetic 446 MHz entries."""
        self._ro(mem, 'record_type', 'Record type', 'collection')
        self._ro(mem, 'synthetic', 'Placeholder RF row', 'true')

    def _ro(self, mem, key, label, value):
        mem.extra.append(_ro(key, label, value))

    def set_memory(self, mem):
        raise errors.RadioError('%s is read-only in XE1POC Multimode WRITE beta; no change made' % self.VARIANT)

    def erase_memory(self, number):
        raise errors.RadioError('%s cannot be erased in XE1POC Multimode WRITE beta' % self.VARIANT)

    def sync_out(self):
        raise errors.RadioError('XE1POC Multimode WRITE is disabled')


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

    def pocketchirp_import_memory(self, mem, fields):
        return self.parent.pocketchirp_import_memory(mem, fields)

    def erase_memory(self, number):
        mem = self.get_memory(number)
        mem.empty = True
        self.set_memory(mem)

    def pocketchirp_is_empty(self, number):
        return self.parent.pocketchirp_is_empty(number)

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
            self._mark_collection(m)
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
        self._mark_collection(m)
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
        self._mark_collection(m)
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


@directory.register
class BaofengDM36Lyra(BaofengDM32UVMultimode):
    """Lyra DM-36, shared 0x700000 codeplug, cable-only beta."""
    MODEL = 'PC-DM-36 Multimode'
    VARIANT = 'Lyra XE1POC (WRITE beta)'
    _wire_class = _DM36Wire

    @classmethod
    def match_model(cls, filedata, filename):
        # DM-32UV and DM-36 codeplug bytes do not prove the board identity.
        # Require explicit driver selection rather than guessing.
        return False

    @classmethod
    def get_prompts(cls):
        p = chirp_common.RadioPrompts()
        p.experimental = ('Lyra DM-36 only; USB programming cable beta. '
                          'Exact board identity and RFKV baseline required. '
                          'Physical radio validation pending.')
        p.pre_download = 'Select this driver only for a DM-36 running Lyra firmware.'
        p.pre_upload = 'Keep a fresh same-radio READ backup. Do not disconnect during WRITE.'
        return p

    def get_features(self):
        f = super().get_features()
        # Conservative subset of Lyra DM-36 receive bands; do not advertise
        # DM-32UV-specific 220 MHz transmit or extended 700/800 MHz yet.
        f.valid_bands = [(66000000,174000000),(400000000,470000000)]
        f.has_settings = False  # DM-36 board-specific settings not yet verified
        return f

    def set_memory(self, mem):
        if not mem.empty:
            rx = mem.freq
            if not any(lo <= rx <= hi for lo,hi in self.get_features().valid_bands):
                raise errors.RadioError('DM-36 receive frequency outside validated editor bands')
            if mem.duplex != 'off' and mem.mode not in ('AM','WFM','DPMR','AUTO'):
                tx = mem.offset if mem.duplex == 'split' else rx+mem.offset if mem.duplex == '+' else rx-mem.offset if mem.duplex == '-' else rx
                if not any(lo <= tx <= hi for lo,hi in ((136000000,174000000),(400000000,470000000))):
                    raise errors.RadioError('DM-36 transmit frequency outside firmware bands')
        return super().set_memory(mem)

    def set_settings(self, settings):
        raise errors.RadioError("DM-36 global settings are not enabled in this beta")
