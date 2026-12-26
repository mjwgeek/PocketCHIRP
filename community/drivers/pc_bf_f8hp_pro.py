# Copyright 2026 PocketCHIRP contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""PocketCHIRP community driver for BTECH / Baofeng BF-F8HP-PRO.

Derived from CHIRP's baofeng_uv17Pro.F8HPPro with handshake alignment verified
against BTECH BF-F8HP Pro CPS v1.2.5m1 (BF_H802_CPS.Communication):
  1. Try both official ident strings: PROGRAMBF5RTECHU and PROGRAMBFNORMALU.
  2. Retry up to 5 times while ignoring stray/echo non-0x06 bytes (matching
     CPS STEP_HANDSHAKE_2) and log unexpected bytes locally via LOG.debug().
  3. Wait 100 ms after sending 0x4D ('M') before reading the model string
     (matching Thread.Sleep(100) in Communication.cs).
"""
import logging
import time

from chirp import directory, errors
from chirp.drivers import baofeng_common as bfc
from chirp.drivers import baofeng_uv17Pro as uv17

LOG = logging.getLogger(__name__)

PC_COMMUNITY_REVISION = '2026.12.25.1'
MSTRING_BFF8HPPRO = b"PROGRAMBF5RTECHU"
MSTRING_BFF8HPNORMAL = b"PROGRAMBFNORMALU"


def _f8hp_pro_do_ident(radio):
    """Handshake aligned with BTECH BF-F8HP Pro CPS 1.2.5m1."""
    saw_data = False
    for ident in radio._idents:
        for attempt in range(1, 6):
            bfc._clean_buffer(radio)
            LOG.debug("BF-F8HP-PRO ident attempt %d/5: %r", attempt, ident)
            try:
                bfc._rawsend(radio, ident)
                ack = bfc._rawrecv(radio, len(radio._fingerprint))
                if ack:
                    saw_data = True
                if not ack.startswith(radio._fingerprint):
                    LOG.debug(
                        "BF-F8HP-PRO unexpected ack (attempt %d/5): %s (expected %r)",
                        attempt, ack.hex() if ack else "<empty>", radio._fingerprint,
                    )
                    # Drain any trailing echo bytes before retrying
                    bfc._clean_buffer(radio)
                    time.sleep(0.05)
                    continue
            except errors.RadioError as exc:
                LOG.debug("BF-F8HP-PRO ident error (attempt %d/5): %s", attempt, exc)
                time.sleep(0.05)
                continue

            for magic, resplen in radio._magics:
                bfc._rawsend(radio, magic)
                if magic == b"\x4d":
                    time.sleep(0.1)
                bfc._rawrecv(radio, resplen)
            return True

    if saw_data:
        raise errors.RadioError("Unexpected response from radio")
    raise errors.RadioNoResponse()


def _f8hp_pro_download(radio):
    _f8hp_pro_do_ident(radio)
    return uv17._download_after_ident(radio) if hasattr(uv17, "_download_after_ident") else _download_blocks(radio)


def _download_blocks(radio):
    from chirp import chirp_common
    data = b""
    status = chirp_common.Status()
    status.cur = 0
    status.max = radio.MEM_TOTAL // radio.BLOCK_SIZE
    status.msg = "Cloning from radio..."
    radio.status_fn(status)

    for i in range(len(radio.MEM_SIZES)):
        mem_size = radio.MEM_SIZES[i]
        mem_start = radio.MEM_STARTS[i]
        for addr in range(mem_start, mem_start + mem_size, radio.BLOCK_SIZE):
            frame = radio._make_frame(b"R", addr, radio.BLOCK_SIZE)
            bfc._rawsend(radio, frame)
            res = bfc._rawrecv(radio, radio.BLOCK_SIZE + 4)
            if len(res) != radio.BLOCK_SIZE + 4:
                raise errors.RadioError("Short read at 0x%04x (%d bytes)" % (addr, len(res)))
            payload = res[4:]
            if radio._uses_encr:
                payload = uv17._crypt(radio._encrsym, payload)
            data += payload
            status.cur = len(data) // radio.BLOCK_SIZE
            radio.status_fn(status)
    return data


def _f8hp_pro_upload(radio):
    from chirp import chirp_common
    _f8hp_pro_do_ident(radio)
    status = chirp_common.Status()
    status.cur = 0
    status.max = radio.MEM_TOTAL // radio.BLOCK_SIZE
    status.msg = "Cloning to radio..."
    radio.status_fn(status)

    data_addr = 0
    radio_mem = radio.get_mmap()
    for i in range(len(radio.MEM_SIZES)):
        mem_size = radio.MEM_SIZES[i]
        mem_start = radio.MEM_STARTS[i]
        for addr in range(mem_start, mem_start + mem_size, radio.BLOCK_SIZE):
            block = radio_mem[data_addr:data_addr + radio.BLOCK_SIZE]
            if radio._uses_encr:
                block = uv17._crypt(radio._encrsym, block)
            data_addr += radio.BLOCK_SIZE
            frame = radio._make_frame(b"W", addr, radio.BLOCK_SIZE, block)
            bfc._rawsend(radio, frame)
            ack = bfc._rawrecv(radio, 1)
            if ack != b"\x06":
                raise errors.RadioError("Bad ack writing block 0x%04x" % addr)
            status.cur = data_addr // radio.BLOCK_SIZE
            radio.status_fn(status)
    return b""


@directory.register
class BFF8HPProCPS125Radio(uv17.F8HPPro):
    VENDOR = "BTECH"
    MODEL = "BF-F8HP-PRO"
    VARIANT = "CPS 1.2.5m1 (beta)"
    _idents = [MSTRING_BFF8HPPRO, MSTRING_BFF8HPNORMAL]
    download_function = _f8hp_pro_download
    upload_function = _f8hp_pro_upload
