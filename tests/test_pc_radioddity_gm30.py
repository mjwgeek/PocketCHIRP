"""Protocol simulations against the actual bundled CHIRP codecs; no radio."""
import struct
import unittest

from chirp import chirp_common, directory, errors, memmap
from community.drivers import pc_radioddity_gm30 as d


class SimPipe:
    def __init__(self, family, partial=False, bad_map=False, bad_header=False,
                 bad_ack=False, bad_new_magic=False):
        self.family = family
        self.partial = partial
        self.bad_map = bad_map
        self.bad_header = bad_header
        self.bad_ack = bad_ack
        self.bad_new_magic = bad_new_magic
        self.baudrate = 9600
        self.timeout = 1
        self.pending = b""
        self.frames = []
        self.memory_writes = []
        self.closed = False
        self.types = {i+1: kind for i, (kind, _) in enumerate(d.legacy.TYPE_MAP)}

    def read(self, n):
        result, self.pending = self.pending[:n], self.pending[n:]
        return result

    def write(self, data):
        self.frames.append((self.baudrate, data))
        self.pending = b""
        if data == b"PSEARCH":
            if self.partial:
                self.pending = b"\x06P13"
            elif self.family == "legacy" and self.baudrate == d.LEGACY_BAUD:
                self.pending = b"\x06P13GMRS"
        elif data == d.modern.MSTRING_GM5RH:
            if self.family == "new" and self.baudrate == d.NEW_BAUD:
                self.pending = b"\x06"
        elif self.family == "legacy":
            if data in (b"SYSINFO", b"P13GMRS", b"\x06"):
                self.pending = b"\x06"
            elif data == b"PASSSTA":
                self.pending = b"\x50\x00\x00"
            elif data == b"\x02":
                self.pending = b"\x00" * 8
            elif data[:1] == b"V":
                self.pending = b"\x00" * (11 if data[-1] == 10 else 13)
            elif data[:1] == b"R":
                size = data[-1]
                if size == 1:
                    kind = self.types.get(data[2] >> 4, 0)
                    if self.bad_map and kind == 0x24:
                        kind = 0x04
                    payload = bytes([kind])
                else:
                    payload = b"\xff" * size
                self.pending = b"W" + data[1:] + payload
                if self.bad_header:
                    self.pending = b"X" + self.pending[1:]
            elif data[:1] == b"W" and len(data) == 69:
                self.memory_writes.append(data)
                self.pending = b"\x15" if self.bad_ack else b"\x06"
        elif self.family == "new":
            for magic, length in d.modern.GM5RH._magics:
                if data == magic:
                    self.pending = (b"\x15" if self.bad_new_magic else b"\x06") if length == 1 else b"\x00"*length
                    break
            else:
                if data[:1] == b"R" and len(data) == 4:
                    self.pending = (b"X" if self.bad_header else b"R") + data[1:] + b"\xff"*data[-1]
                elif data[:1] == b"W" and len(data) == 68:
                    self.memory_writes.append(data)
                    self.pending = b"\x15" if self.bad_ack else b"\x06"
        return len(data)

    def close(self):
        self.closed = True


class GM30Tests(unittest.TestCase):
    def read(self, family, cls=d.PCGM30, **kwargs):
        pipe = SimPipe(family, **kwargs)
        radio = cls(pipe)
        radio.status_fn = lambda status: None
        radio.sync_in()
        return radio, pipe

    def image(self, family, cls=d.PCGM30):
        size = d.LEGACY_SIZE if family == "legacy" else d.NEW_SIZE
        radio = cls(memmap.MemoryMapBytes(b"\xff"*size))
        radio.status_fn = lambda status: None
        return radio

    def write(self, img, family, **kwargs):
        pipe = SimPipe(family, **kwargs)
        img.set_pipe(pipe)
        img.sync_out()
        return pipe

    def test_registration(self):
        for cls in (d.PCGM30, d.PCGM30New):
            self.assertIs(directory.get_radio(directory.get_driver(cls)), cls)
            self.assertEqual(cls.VENDOR, "Radioddity")
        self.assertEqual(d.legacy.RadioddityGM30.MODEL, "GM-30")
        self.assertEqual(d.modern.GM5RH.MODEL, "GM-5RH")

    def test_legacy_read(self):
        radio, pipe = self.read("legacy")
        self.assertEqual(len(radio.get_mmap()), 40960)
        self.assertEqual(radio.get_features().memory_bounds, (1, 250))
        self.assertEqual(radio._protocol, "legacy")
        self.assertTrue(pipe.closed)
        self.assertFalse(pipe.memory_writes)
        self.assertNotIn(d.modern.MSTRING_GM5RH, [data for _, data in pipe.frames])

    def test_new_auto_read(self):
        radio, pipe = self.read("new")
        self.assertEqual(len(radio.get_mmap()), 33664)
        self.assertEqual(radio.get_features().memory_bounds, (1, 1000))
        self.assertEqual(radio._protocol, "new")
        self.assertEqual(pipe.frames[0], (57600, b"PSEARCH"))
        self.assertEqual(pipe.frames[1], (115200, d.modern.MSTRING_GM5RH))
        self.assertFalse(pipe.memory_writes)

    def test_explicit_new(self):
        radio, pipe = self.read("new", d.PCGM30New)
        self.assertEqual(radio._protocol, "new")
        self.assertEqual(pipe.frames[0], (115200, d.modern.MSTRING_GM5RH))
        self.assertFalse(pipe.memory_writes)

    def test_partial_legacy_does_not_fallback(self):
        p = SimPipe("new", partial=True)
        r = d.PCGM30(p)
        with self.assertRaises(errors.RadioError):
            r.sync_in()
        self.assertEqual(len(p.frames), 1)
        self.assertFalse(p.memory_writes)

    def test_legacy_bad_map_stops(self):
        p = SimPipe("legacy", bad_map=True)
        r = d.PCGM30(p)
        with self.assertRaises(errors.RadioError):
            r.sync_in()
        self.assertNotIn(d.modern.MSTRING_GM5RH, [data for _, data in p.frames])
        self.assertFalse(p.memory_writes)

    def test_wrong_new_header_stops(self):
        p = SimPipe("new", bad_header=True)
        r = d.PCGM30New(p)
        r.status_fn = lambda _: None
        with self.assertRaises(errors.RadioError):
            r.sync_in()
        self.assertIsNone(r.get_mmap())

    def test_wrong_new_handshake_stops(self):
        p = SimPipe("new", bad_new_magic=True)
        r = d.PCGM30New(p)
        with self.assertRaises(errors.RadioError):
            r.sync_in()
        self.assertFalse(p.memory_writes)

    def test_legacy_write(self):
        radio = self.image("legacy")
        p = self.write(radio, "legacy")
        self.assertEqual(len(p.memory_writes), 256)
        self.assertEqual({frame[2]>>4 for frame in p.memory_writes}, {2, 3, 4, 8})
        self.assertTrue(p.closed)

    def test_new_write(self):
        radio = self.image("new")
        p = self.write(radio, "new")
        self.assertEqual(len(p.memory_writes), d.NEW_SIZE//64)
        self.assertEqual([struct.unpack(">H", f[1:3])[0] for f in p.memory_writes],
                         list(d._new_addresses(radio._backend)))
        self.assertNotIn(b"PSEARCH", [data for _, data in p.frames])

    def test_wrong_family_never_writes(self):
        for image, device in (("legacy", "new"), ("new", "legacy")):
            radio = self.image(image)
            p = SimPipe(device)
            radio.set_pipe(p)
            with self.assertRaises(errors.RadioError):
                radio.sync_out()
            self.assertFalse(p.memory_writes)
            self.assertEqual(len(p.frames), 1)

    def test_bad_legacy_map_never_writes(self):
        radio = self.image("legacy")
        p = SimPipe("legacy", bad_map=True)
        radio.set_pipe(p)
        with self.assertRaises(errors.RadioError):
            radio.sync_out()
        self.assertFalse(p.memory_writes)

    def test_bad_new_preflight_never_writes(self):
        radio = self.image("new")
        p = SimPipe("new", bad_header=True)
        radio.set_pipe(p)
        with self.assertRaises(errors.RadioError):
            radio.sync_out()
        self.assertFalse(p.memory_writes)

    def test_bad_write_ack_aborts_both(self):
        for family in ("legacy", "new"):
            radio = self.image(family)
            p = SimPipe(family, bad_ack=True)
            radio.set_pipe(p)
            with self.assertRaises(errors.RadioError):
                radio.sync_out()
            self.assertEqual(len(p.memory_writes), 1)

    def test_wrong_image_size(self):
        with self.assertRaises(errors.RadioError):
            d.PCGM30(memmap.MemoryMapBytes(b"\xff"*100))
        with self.assertRaises(errors.RadioError):
            self.image("legacy", d.PCGM30New)

    def test_image_shared_and_channel_edit(self):
        for family, channel in (("legacy", 100), ("new", 500)):
            radio = self.image(family)
            self.assertIs(radio.get_mmap(), radio._backend.get_mmap())
            m = chirp_common.Memory(channel)
            m.freq, m.name, m.mode, m.duplex = 462550000, "TEST", "NFM", "off"
            radio.set_memory(m)
            self.assertEqual(radio.get_memory(channel).freq, m.freq)
            self.assertEqual(radio.get_memory(channel).name, m.name)
            reopened = type(radio)(memmap.MemoryMapBytes(radio.get_mmap().get_packed()))
            self.assertEqual(reopened._protocol, family)
            self.assertEqual(reopened.get_memory(channel).name, "TEST")

    def test_new_write_payload_matches_edited_image(self):
        radio = self.image("new")
        m = chirp_common.Memory(500)
        m.freq, m.name, m.mode, m.duplex = 462550000, "EDIT", "FM", "off"
        radio.set_memory(m)
        pipe = self.write(radio, "new")
        rebuilt = b"".join(d.modern._crypt(radio._backend._encrsym, f[4:])
                           for f in pipe.memory_writes)
        self.assertEqual(rebuilt, radio.get_mmap().get_packed())

    def test_legacy_write_only_config_ranges(self):
        radio = self.image("legacy")
        m = chirp_common.Memory(100)
        m.freq, m.name, m.mode, m.duplex = 462550000, "EDIT", "NFM", "off"
        radio.set_memory(m)
        pipe = self.write(radio, "legacy")
        raw = radio.get_mmap().get_packed()
        for idx, (_, _, offset) in enumerate(d.legacy.WRITE_MAP):
            actual = b"".join(f[5:] for f in pipe.memory_writes[idx*64:(idx+1)*64])
            self.assertEqual(actual, raw[offset:offset+4096])

    def test_saved_img_metadata_routes_correctly(self):
        import tempfile
        from pathlib import Path
        for family in ("legacy", "new"):
            radio = self.image(family)
            with tempfile.TemporaryDirectory() as folder:
                path = str(Path(folder) / "radio.img")
                radio.save_mmap(path)
                restored = d.PCGM30(path)
                self.assertEqual(restored._protocol, family)
                self.assertEqual(restored.metadata["pc_gm30_protocol"], family)
                self.assertEqual(restored.get_mmap().get_packed(),
                                 radio.get_mmap().get_packed())

    def test_ambiguous_raw_images_not_claimed(self):
        for cls in (d.PCGM30, d.PCGM30New):
            for size in (d.LEGACY_SIZE, d.NEW_SIZE):
                self.assertFalse(cls.match_model(b"\xff"*size, "radio.img"))

    def test_empty_write_rejected(self):
        p = SimPipe("new")
        with self.assertRaises(errors.RadioError):
            d.PCGM30(p).sync_out()
        self.assertFalse(p.frames)

    def test_image_marker_mismatch(self):
        r = self.image("new")
        r._metadata["pc_gm30_protocol"] = "legacy"
        with self.assertRaises(errors.RadioError):
            r.process_mmap()


if __name__ == "__main__":
    unittest.main()
