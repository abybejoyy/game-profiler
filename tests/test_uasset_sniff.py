import struct
import unittest

from game_profiler import uasset_sniff


def _fstr(s):
    b = s.encode("ascii") + b"\0"
    return struct.pack("<i", len(b)) + b


def build_uasset(export_classes, extra_imports=(), ue5=1012, legacy=-8, depends=True,
                 ue4=522, flags=0x80000000, zero_exports=False):
    """Minimal synthetic package. export_classes: class names (imported) of each export.
    extra_imports: more import object names (never used as export class).
    ue4/flags select version-gated fields (LocalizationId ue4>=516, gatherable text ue4>=459).
    zero_exports: blank the export table (corrupt-package simulation)."""
    imp_names = list(dict.fromkeys(list(export_classes) + list(extra_imports)))
    names = ["/Game/Fake/Pkg", "/Script/Engine", "Class", "None"] + imp_names + ["Obj%d" % i for i in range(len(export_classes))]
    idx = {n: i for i, n in enumerate(names)}
    folder = _fstr("None")

    def mk_head(total, name_off, exp_off, imp_off, dep_off):
        h = struct.pack("<I", uasset_sniff.MAGIC) + struct.pack("<i", legacy) + struct.pack("<i", 0)
        h += struct.pack("<i", ue4)
        if legacy <= -8:
            h += struct.pack("<i", ue5)
        h += struct.pack("<ii", 0, 0)                  # licensee, custom version count
        h += struct.pack("<i", total) + folder
        h += struct.pack("<I", flags) + struct.pack("<ii", len(names), name_off)
        if legacy <= -8 and ue5 >= 1008:
            h += struct.pack("<ii", 0, 0)              # softobjectpath list
        if ue4 >= 516 and not (flags & 0x80000000):
            h += _fstr("")                             # LocalizationId
        if ue4 >= 459:
            h += struct.pack("<ii", 0, 0)              # gatherable text
        h += struct.pack("<ii", len(export_classes), exp_off) + struct.pack("<ii", len(imp_names), imp_off)
        h += struct.pack("<i", dep_off if depends else 0)
        return h
    name_off = len(mk_head(0, 0, 0, 0, 0))
    nt = b"".join(_fstr(n) + (struct.pack("<HH", 0, 0) if ue4 >= 504 else b"") for n in names)
    imp_off = name_off + len(nt)
    imports = b""
    for n in imp_names:
        imports += struct.pack("<ii", idx["/Script/Engine"], 0) + struct.pack("<ii", idx["Class"], 0) \
            + struct.pack("<i", 0) + struct.pack("<ii", idx[n], 0)
    exp_off = imp_off + len(imports)
    total = exp_off + 104 * len(export_classes) + 16
    exports = b""
    soff = total
    for i, c in enumerate(export_classes):
        ci = -(imp_names.index(c) + 1)
        exports += struct.pack("<4i", ci, 0, 0, 0) + struct.pack("<ii", idx["Obj%d" % i], 0)
        exports += struct.pack("<I", 0) + struct.pack("<qq", 10, soff)
        exports += b"\0" * (104 - 44)
        soff += 10
    if zero_exports:
        exports = b"\0" * len(exports)
    dep_off = exp_off + len(exports)
    head = mk_head(total, name_off, exp_off, imp_off, dep_off)
    assert len(head) == name_off, (len(head), name_off)
    return head + nt + imports + exports + b"\0" * 16 + b"\0" * 64


class SniffTests(unittest.TestCase):
    def test_blueprint_export(self):
        self.assertEqual(uasset_sniff.sniff_uasset(build_uasset(["Blueprint", "BlueprintGeneratedClass"])), "blueprint")
        self.assertEqual(uasset_sniff.sniff_uasset(build_uasset(["WidgetBlueprint"])), "blueprint")
        self.assertEqual(uasset_sniff.sniff_uasset(build_uasset(["AnimBlueprint"])), "blueprint")

    def test_not_blueprint_even_with_bp_import(self):
        # a data asset that merely imports a BP class must not count
        data = build_uasset(["DataAsset"], extra_imports=["BlueprintGeneratedClass", "Blueprint"])
        self.assertEqual(uasset_sniff.sniff_uasset(data), "not_blueprint")

    def test_no_depends_offset_scan(self):
        self.assertEqual(uasset_sniff.sniff_uasset(build_uasset(["Blueprint", "Texture2D"], depends=False)), "blueprint")
        self.assertEqual(uasset_sniff.sniff_uasset(build_uasset(["Texture2D", "Material"], depends=False)), "not_blueprint")

    def test_unknown_never_raises(self):
        good = build_uasset(["Blueprint"])
        for blob in (b"", b"abc", b"\0" * 100, good[:40], good[:len(good) // 2], b"\xc1\x83\x2a\x9e" + b"\xff" * 200,
                     good[:20] + b"\xff" * 40 + good[60:], bytes(bytearray(good)[::-1]), None):
            r = uasset_sniff.sniff_uasset(blob)
            self.assertIn(r, (None, "blueprint", "not_blueprint"))
        self.assertIsNone(uasset_sniff.sniff_uasset(b""))
        self.assertIsNone(uasset_sniff.sniff_uasset(b"\0" * 100))
        self.assertIsNone(uasset_sniff.sniff_uasset(good[:len(good) // 2]))


if __name__ == "__main__":
    unittest.main()
