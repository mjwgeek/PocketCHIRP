# Copyright 2026 PocketCHIRP contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""GM-30 dual-protocol community beta using bundled CHIRP codecs.

Legacy: radioddity_gm30 (Mike Iacovacci, GPL-2.0-or-later).
New firmware: baofeng_uv17Pro.GM5RH (Sander van der Wel, GPL-2.0-or-later).
The newer hardware compatibility is reported by a third party; physical
PocketCHIRP READ/WRITE testing of this wrapper remains pending.
"""
import logging
import struct

from chirp import chirp_common, directory, errors, memmap
from chirp.drivers import radioddity_gm30 as legacy
from chirp.drivers import baofeng_uv17Pro as modern

LOG = logging.getLogger(__name__)
PC_COMMUNITY_REVISION = "2026.12.27.1"
LEGACY_SIZE = len(legacy.TYPE_MAP) * 0x1000
NEW_SIZE = modern.GM5RH.MEM_TOTAL
LEGACY_BAUD = legacy.RadioddityGM30.BAUD_RATE
NEW_BAUD = modern.GM5RH.BAUD_RATE


def _send(pipe, frame, length):
    sent = pipe.write(frame)
    if isinstance(sent, int) and sent != len(frame):
        raise errors.RadioError("Short serial write")
    return pipe.read(length) if length else b""


def _exact(pipe, frame, length):
    result = _send(pipe, frame, length)
    if len(result) != length:
        raise errors.RadioError("GM-30 short response to %r: %d/%d" %
                                (frame[:5], len(result), length))
    return result


def _ack(pipe, frame):
    if _exact(pipe, frame, 1) != b"\x06":
        raise errors.RadioError("GM-30 invalid acknowledgement")


def _prepare(pipe, baud):
    pipe.baudrate = baud
    pipe.timeout = 1.5
    # Match the bundled Baofeng driver's bounded input drain.
    pipe.timeout = 0.005
    try:
        pipe.read(256)
    finally:
        pipe.timeout = 1.5


def _probe_legacy(pipe):
    _prepare(pipe, LEGACY_BAUD)
    reply = _send(pipe, b"PSEARCH", 8)
    if not reply:
        return False
    if reply != b"\x06P13GMRS":
        raise errors.RadioError(
            "Unrecognized legacy GM-30 response; reconnect and choose "
            "GM-30 (New Firmware) (PC) if appropriate")
    return True


def _probe_new(pipe):
    _prepare(pipe, NEW_BAUD)
    if _exact(pipe, modern.MSTRING_GM5RH, 1) != b"\x06":
        raise errors.RadioError("GM-5RH protocol handshake rejected")
    # Match the bundled GM5RH programming sequence precisely.
    for magic, length in modern.GM5RH._magics:
        response = _exact(pipe, magic, length)
        if length == 1 and response != b"\x06":
            raise errors.RadioError("GM-5RH programming acknowledgement invalid")


def _legacy_read(pipe, cmd, size):
    response = _exact(pipe, b"R" + cmd, 5 + size)
    if response[:5] != b"W" + cmd:
        raise errors.RadioError("Legacy GM-30 read address/header mismatch")
    _ack(pipe, b"\x06")
    return response[5:]


def _legacy_map(pipe):
    # Only configuration queries and handshakes here: no memory writes.
    legacy.do_sysinfo(pipe)
    legacy.do_readconfig(pipe)
    legacy.do_prog2(pipe)
    locations = {}
    expected = {kind for kind, _ in legacy.TYPE_MAP}
    for i in range(1, 16):
        cmd = struct.pack(">4B", 0xff, (i << 4) | 0x0f, 0, 1)
        kind = _legacy_read(pipe, cmd, 1)[0]
        if kind in expected:
            if kind in locations:
                raise errors.RadioError("Duplicate GM-30 memory type")
            locations[kind] = i << 4
    if set(locations) != expected:
        raise errors.RadioError("Incomplete GM-30 memory type map")
    return locations


def _status(radio, maximum, message):
    status = chirp_common.Status()
    status.cur = 0
    status.max = maximum
    status.msg = message
    radio.status_fn(status)
    return status


def _legacy_transfer(radio, writing):
    pipe = radio.pipe
    try:
        locations = _legacy_map(pipe)
        if writing:
            # Refuse to start writing unless *all* configuration regions
            # have unique, validated session locations.
            status = _status(radio, len(legacy.WRITE_MAP) * 0x1000,
                             "Writing legacy GM-30...")
            for kind, label, offset in legacy.WRITE_MAP:
                status.msg = "Writing " + label
                legacy.do_upload_block(pipe, locations[kind], offset,
                                       radio._backend, status)
            return None
        status = _status(radio, LEGACY_SIZE, "Reading legacy GM-30...")
        data = bytearray()
        for kind, _ in legacy.TYPE_MAP:
            for i in range(16):
                for pre in range(0, 0x100, 0x40):
                    cmd = struct.pack(">4B", pre, locations[kind] + i, 0, 0x40)
                    data.extend(_legacy_read(pipe, cmd, 0x40))
                    status.cur += 0x40
                    radio.status_fn(status)
        return bytes(data)
    finally:
        # Same exit sequence as the stock driver, but never send it on a
        # failed/ambiguous probe (which never enters this function).
        legacy.exit_prog(pipe)


def _new_addresses(codec):
    for start, size in zip(codec.MEM_STARTS, codec.MEM_SIZES):
        yield from range(start, start + size, codec.BLOCK_SIZE)


def _new_read_block(pipe, codec, addr):
    frame = codec._make_read_frame(addr, codec.BLOCK_SIZE)
    response = _exact(pipe, frame, codec.BLOCK_SIZE + 4)
    # CHIRP family variants use R or W as the response opcode. Require the
    # exact echoed address and length, not just a correctly sized payload.
    if response[:1] not in (b"R", b"W") or response[1:4] != frame[1:4]:
        raise errors.RadioError("GM-5RH read address/header mismatch")
    data = response[4:]
    return modern._crypt(codec._encrsym, data) if codec._uses_encr else data


def _new_transfer(radio, writing):
    pipe = radio.pipe
    codec = radio._backend if writing else modern.GM5RH(None)
    addresses = list(_new_addresses(codec))
    if len(addresses) * codec.BLOCK_SIZE != NEW_SIZE:
        raise errors.RadioError("Unexpected GM-5RH memory layout")
    if writing:
        # Read-only layout probes on the actual target before the first W.
        _new_read_block(pipe, codec, addresses[0])
        _new_read_block(pipe, codec, addresses[-1])
        status = _status(radio, len(addresses), "Writing new GM-30...")
        raw = radio.get_mmap().get_packed()
        for index, addr in enumerate(addresses):
            start = index * codec.BLOCK_SIZE
            data = raw[start:start + codec.BLOCK_SIZE]
            if codec._uses_encr:
                data = modern._crypt(codec._encrsym, data)
            _ack(pipe, codec._make_frame(b"W", addr, codec.BLOCK_SIZE, data))
            status.cur = index + 1
            radio.status_fn(status)
        return None
    status = _status(radio, len(addresses), "Reading new GM-30...")
    data = bytearray()
    for index, addr in enumerate(addresses):
        data.extend(_new_read_block(pipe, codec, addr))
        status.cur = index + 1
        radio.status_fn(status)
    return bytes(data)


@directory.register
class PCGM30(chirp_common.CloneModeRadio):
    """Detect original or new GM-30 on READ; WRITE never switches protocol."""
    VENDOR = "Radioddity"
    MODEL = "GM-30 (PC)"
    BAUD_RATE = LEGACY_BAUD
    _forced = None
    _memsize = LEGACY_SIZE

    def __init__(self, pipe):
        self._backend = None
        self._protocol = None
        super().__init__(pipe)

    @classmethod
    def get_prompts(cls):
        prompts = chirp_common.RadioPrompts()
        prompts.experimental = (
            "Community beta. Save an unedited backup first. Physical "
            "validation of this dual-protocol driver is pending. "
            "Use only with the selected Radioddity GM-30.")
        return prompts

    @classmethod
    def match_model(cls, filedata, filename):
        # Neither image length uniquely identifies the radio. Do not hijack
        # stock CHIRP's automatic raw-image identification.
        return False

    def process_mmap(self):
        size = len(self._mmap)
        protocol = {LEGACY_SIZE: "legacy", NEW_SIZE: "new"}.get(size)
        if protocol is None or (self._forced and self._forced != protocol):
            raise errors.RadioError("GM-30 image size does not fit this driver")
        marker = self._metadata.get("pc_gm30_protocol")
        if marker and marker != protocol:
            raise errors.RadioError("GM-30 image protocol marker mismatch")
        cls = legacy.RadioddityGM30 if protocol == "legacy" else modern.GM5RH
        self._backend = cls(self._mmap)
        self._protocol = protocol
        self._metadata["pc_gm30_protocol"] = protocol
        self._memsize = size

    def get_features(self):
        if self._backend is not None:
            return self._backend.get_features()
        cls = modern.GM5RH if self._forced == "new" else legacy.RadioddityGM30
        return cls(None).get_features()

    def _codec(self):
        if self._backend is None:
            raise errors.RadioError("Read a GM-30 or open a matching image first")
        return self._backend

    def get_memory(self, number):
        return self._codec().get_memory(number)

    def set_memory(self, memory):
        return self._codec().set_memory(memory)

    def get_raw_memory(self, number):
        return self._codec().get_raw_memory(number)

    def validate_memory(self, memory):
        return self._codec().validate_memory(memory)

    def get_settings(self):
        return self._codec().get_settings()

    def set_settings(self, settings):
        return self._codec().set_settings(settings)

    def sync_in(self):
        # Only a completely silent legacy probe may trigger the new probe.
        # Partial/incorrect response or any mid-clone failure stops here.
        self._backend = None
        self._protocol = None
        self._mmap = None
        self._metadata.pop("pc_gm30_protocol", None)
        try:
            if self._forced != "new" and _probe_legacy(self.pipe):
                protocol = "legacy"
                data = _legacy_transfer(self, False)
            else:
                _probe_new(self.pipe)
                protocol = "new"
                data = _new_transfer(self, False)
            expected = LEGACY_SIZE if protocol == "legacy" else NEW_SIZE
            if len(data) != expected:
                raise errors.RadioError("Incomplete GM-30 image")
            self._mmap = memmap.MemoryMapBytes(data)
            self.process_mmap()
        except errors.RadioError:
            raise
        except Exception as exc:
            LOG.exception("GM-30 download failed")
            raise errors.RadioError("GM-30 download failed: %s" % exc) from exc

    def sync_out(self):
        codec = self._codec()
        size = len(self.get_mmap())
        if (self._protocol, size) not in (("legacy", LEGACY_SIZE), ("new", NEW_SIZE)):
            raise errors.RadioError("GM-30 image protocol/size mismatch")
        if self._forced and self._forced != self._protocol:
            raise errors.RadioError("Wrong GM-30 protocol for selected driver")
        try:
            if self._protocol == "legacy":
                if not _probe_legacy(self.pipe):
                    raise errors.RadioError("Legacy GM-30 not responding; WRITE aborted")
                codec.status_fn = self.status_fn
                _legacy_transfer(self, True)
            else:
                _probe_new(self.pipe)
                _new_transfer(self, True)
        except errors.RadioError:
            raise
        except Exception as exc:
            LOG.exception("GM-30 upload failed")
            raise errors.RadioError("GM-30 upload failed: %s" % exc) from exc


@directory.register
class PCGM30New(PCGM30):
    """Explicit newer-firmware selection; never sends the legacy handshake."""
    VENDOR = "Radioddity"
    MODEL = "GM-30 (New Firmware) (PC)"
    BAUD_RATE = NEW_BAUD
    _forced = "new"
    _memsize = NEW_SIZE
