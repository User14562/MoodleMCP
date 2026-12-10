import struct
import unittest
from io import BytesIO

from moodle_mcp.core import extract_file_text

try:
    import olefile
except ImportError:
    olefile = None


FREESECT = 0xFFFFFFFF
ENDOFCHAIN = 0xFFFFFFFE
FATSECT = 0xFFFFFFFD
NOPSTREAM = 0xFFFFFFFF
SECTOR = 512


def _dir_entry(name, obj_type, start, size, child=NOPSTREAM, right=NOPSTREAM):
    raw_name = (name + "\0").encode("utf-16-le")
    entry = bytearray(128)
    entry[0:len(raw_name)] = raw_name
    struct.pack_into("<H", entry, 64, len(raw_name))
    entry[66] = obj_type
    entry[67] = 1  # black
    struct.pack_into("<I", entry, 68, NOPSTREAM)   # left sibling
    struct.pack_into("<I", entry, 72, right)       # right sibling
    struct.pack_into("<I", entry, 76, child)       # child
    struct.pack_into("<I", entry, 116, start)
    struct.pack_into("<Q", entry, 120, size)
    return bytes(entry)


def _build_ole(streams):
    """Minimal OLE2/CFB container holding ``streams`` = [(name, bytes), ...].

    Each stream is padded to >= 4096 sector-aligned bytes so it lives in the
    regular FAT (no mini stream needed).
    """
    names = [name for name, _ in streams]
    sizes = [max(-(-len(data) // SECTOR) * SECTOR, 4096) for _, data in streams]
    padded = [data.ljust(size, b"\0") for data, size in zip((d for _, d in streams), sizes)]

    first_stream_sector = 2  # sector 0 = FAT, sector 1 = directory
    fat_entries = [FREESECT] * 128
    fat_entries[0] = FATSECT
    fat_entries[1] = ENDOFCHAIN
    sector = first_stream_sector
    for size in sizes:
        count = size // SECTOR
        for i in range(count):
            fat_entries[sector + i] = sector + i + 1 if i < count - 1 else ENDOFCHAIN
        sector += count

    header = bytearray(SECTOR)
    header[0:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    struct.pack_into("<H", header, 24, 0x003E)      # minor version
    struct.pack_into("<H", header, 26, 0x0003)      # major version 3
    struct.pack_into("<H", header, 28, 0xFFFE)      # byte order
    struct.pack_into("<H", header, 30, 9)           # sector shift (512)
    struct.pack_into("<H", header, 32, 6)           # mini sector shift (64)
    struct.pack_into("<I", header, 40, 0)           # number of directory sectors
    struct.pack_into("<I", header, 44, 1)           # number of FAT sectors
    struct.pack_into("<I", header, 48, 1)           # first directory sector
    struct.pack_into("<I", header, 56, 4096)        # mini stream cutoff
    struct.pack_into("<I", header, 60, ENDOFCHAIN)  # first mini FAT sector
    struct.pack_into("<I", header, 64, 0)           # number of mini FAT sectors
    struct.pack_into("<I", header, 68, ENDOFCHAIN)  # first DIFAT sector
    struct.pack_into("<I", header, 72, 0)           # number of DIFAT sectors
    struct.pack_into("<I", header, 76, 0)           # DIFAT[0] = FAT is sector 0
    for i in range(1, 109):
        struct.pack_into("<I", header, 76 + 4 * i, FREESECT)

    fat_sector = b"".join(struct.pack("<I", entry) for entry in fat_entries)

    dir_entries = [_dir_entry("Root Entry", 5, ENDOFCHAIN, 0, child=1)]
    for index, name in enumerate(names):
        start = first_stream_sector + sum(s // SECTOR for s in sizes[:index])
        right = index + 2 if index + 1 < len(names) else NOPSTREAM
        dir_entries.append(_dir_entry(name, 2, start, sizes[index], right=right))
    while len(dir_entries) < 4:
        dir_entries.append(b"\0" * 128)
    dir_sector = b"".join(entry.ljust(128, b"\0") for entry in dir_entries)[:SECTOR]

    return bytes(header) + fat_sector + dir_sector + b"".join(padded)


def _build_doc(pieces, flags=0x0000):
    """Synthetic Word 97 .doc: ``pieces`` = [(text, compressed), ...].

    Each piece becomes one PCD in the CLX piece table (0Table stream); the
    piece texts are laid out consecutively in the WordDocument stream at 0x1000.
    """
    text_offset = 0x1000
    word = bytearray(text_offset)
    struct.pack_into("<H", word, 0x00, 0xA5EC)      # wIdent
    struct.pack_into("<H", word, 0x02, 0x00C1)      # nFib = Word 97
    struct.pack_into("<H", word, 0x0A, flags)       # FIB flags
    struct.pack_into("<H", word, 0x98, 93)          # cbRgFcLcb

    cps = [0]
    pcds = []
    offset = text_offset
    for text, compressed in pieces:
        encoded = text.encode("cp1252") if compressed else text.encode("utf-16-le")
        fc = (0x40000000 | offset * 2) if compressed else offset
        pcds.append(struct.pack("<HIH", 0, fc, 0))
        word += encoded
        offset += len(encoded)
        cps.append(cps[-1] + len(text))
    clx = bytes([0x02]) + b"".join(struct.pack("<I", cp) for cp in cps) + b"".join(pcds)
    struct.pack_into("<I", word, 0x1A2, 0)          # fcClx
    struct.pack_into("<I", word, 0x1A6, len(clx))   # lcbClx
    table = clx.ljust(4096, b"\0")
    return _build_ole([("WordDocument", bytes(word)), ("0Table", table)])


@unittest.skipIf(olefile is None, "olefile is not installed")
class DocExtractionTests(unittest.TestCase):
    def test_unicode_doc(self):
        sample = "Hallo Welt!\rDas ist ein Test.\rZweite Zeile mit äöü ß."
        content = _build_doc([(sample, False)])
        text = extract_file_text(content, "beispiel.doc")
        self.assertEqual(text, "Hallo Welt!\nDas ist ein Test.\nZweite Zeile mit äöü ß.")

    def test_compressed_cp1252_doc(self):
        sample = "Hallo Welt!\rZweite Zeile mit äöü ß."
        content = _build_doc([(sample, True)])
        text = extract_file_text(content, "beispiel.doc")
        self.assertEqual(text, "Hallo Welt!\nZweite Zeile mit äöü ß.")

    def test_multi_piece_doc(self):
        content = _build_doc([("Erster Teil ü\r", False), ("Zweiter Teil ä\rEnde", True)])
        text = extract_file_text(content, "teile.doc")
        self.assertEqual(text, "Erster Teil ü\nZweiter Teil ä\nEnde")

    def test_control_characters_are_mapped(self):
        sample = "Zelle1\x07Zelle2\rHyphen\x1eated\rSoft\x1fhyphen"
        content = _build_doc([(sample, True)])
        text = extract_file_text(content, "ctrl.doc")
        self.assertEqual(text, "Zelle1\tZelle2\nHyphen-ated\nSofthyphen")

    def test_encrypted_doc_is_rejected(self):
        content = _build_doc([("geheim\r", False)], flags=0x0100)
        with self.assertRaises(ValueError) as ctx:
            extract_file_text(content, "schutz.doc")
        self.assertIn("encrypted", str(ctx.exception))

    def test_non_ole_content_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            extract_file_text(b"this is not a .doc file at all", "fake.doc")
        self.assertIn("corrupt or unreadable", str(ctx.exception))

    def test_builder_produces_valid_ole_file(self):
        content = _build_doc([("abc\r", False)])
        self.assertTrue(olefile.isOleFile(BytesIO(content)))
        with olefile.OleFileIO(BytesIO(content)) as ole:
            self.assertIn(["WordDocument"], ole.listdir())
            self.assertIn(["0Table"], ole.listdir())


if __name__ == "__main__":
    unittest.main()
