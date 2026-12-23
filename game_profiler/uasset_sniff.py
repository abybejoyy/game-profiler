"""Header sniff of Unreal .uasset packages: is the asset a Blueprint?

Parses the package summary, name table, import table and export table (UE4.2x / UE5 layouts)
and checks the CLASS of every export. Imports alone prove nothing (a data asset that
references a Blueprint class imports BlueprintGeneratedClass), so only export classes count.

Never raises. Returns "blueprint", "not_blueprint", or None (unknown / unparseable).
"""
import struct
from typing import List, Optional, Tuple

MAGIC = 0x9E2A83C1
BP_CLASSES = frozenset({
    "Blueprint", "WidgetBlueprint", "AnimBlueprint", "LevelScriptBlueprint",
    "EditorUtilityBlueprint", "EditorUtilityWidgetBlueprint", "BlueprintGeneratedClass",
    "WidgetBlueprintGeneratedClass", "AnimBlueprintGeneratedClass",
})
_BP_SUFFIXES = ("Blueprint", "BlueprintGeneratedClass")


def _is_bp_class(name: str) -> bool:
    """Blueprint and its subclasses (ControlRigBlueprint, GameplayAbilityBlueprint, ...)."""
    return name in BP_CLASSES or name.endswith(_BP_SUFFIXES)


_MAX_ENTRIES = 2000000
_IMPORT_STRIDES = (28, 32, 36, 40, 44)

# FileVersionUE5 thresholds (EUnrealEngineObjectUE5Version)
_UE5_SOFTOBJECTPATH_LIST = 1008
_UE5_SAVED_HASH = 1016


class _Bad(Exception):
    pass


class _Rd:
    def __init__(self, data: bytes):
        self.d = data
        self.p = 0

    def i32(self) -> int:
        if self.p + 4 > len(self.d):
            raise _Bad()
        v = struct.unpack_from("<i", self.d, self.p)[0]
        self.p += 4
        return v

    def u32(self) -> int:
        if self.p + 4 > len(self.d):
            raise _Bad()
        v = struct.unpack_from("<I", self.d, self.p)[0]
        self.p += 4
        return v

    def skip(self, n: int) -> None:
        if n < 0 or self.p + n > len(self.d):
            raise _Bad()
        self.p += n

    def fstring(self) -> str:
        n = self.i32()
        if n == 0:
            return ""
        if n > 0:
            if n > 4096 or self.p + n > len(self.d):
                raise _Bad()
            s = self.d[self.p:self.p + n - 1]
            self.p += n
            return s.decode("latin-1")
        m = -n
        if m > 4096 or self.p + 2 * m > len(self.d):
            raise _Bad()
        s = self.d[self.p:self.p + 2 * m - 2]
        self.p += 2 * m
        return s.decode("utf-16-le", "replace")


def _names(data: bytes, count: int, offset: int, hashes: int) -> List[str]:
    r = _Rd(data)
    r.p = offset
    out = []
    for _ in range(count):
        out.append(r.fstring())
        r.skip(hashes)
    return out


def _export_ok(data: bytes, off: int, st: int, n: int, imp_count: int) -> bool:
    """Plausibility of an export table of n entries with stride st (size/offset chain, indices)."""
    if st < 60 or st > 200 or off + st * n > len(data):
        return False
    prev_end = None
    for i in range(n):
        base = off + i * st
        ci, _, _, outer = struct.unpack_from("<4i", data, base)
        size, soff = struct.unpack_from("<2q", data, base + 28)
        if not (-imp_count <= ci <= n and -imp_count <= outer <= n):
            return False
        if size < 0 or soff < 0 or soff > (1 << 40):
            return False
        if prev_end is not None and soff != prev_end:
            return False
        prev_end = soff + size
    return True


def _export_stride(data: bytes, off: int, n: int, imp_count: int, dep_off: int,
                   total: int) -> int:
    """Stride of FObjectExport. The depends map follows the exports (older versions); newer
    layouts are found by scanning for a stride whose size/offset chain is consistent."""
    if dep_off > off and (dep_off - off) % n == 0:
        st = (dep_off - off) // n
        if _export_ok(data, off, st, n, imp_count):
            return st
    cands = [st for st in range(64, 200, 4) if _export_ok(data, off, st, n, imp_count)]
    if n == 1:
        for c in (112, 104):
            if c in cands:
                return c
    return cands[0] if cands else 0


def _sniff(data: bytes) -> Optional[str]:
    r = _Rd(data)
    if r.u32() != MAGIC:
        return None
    legacy = r.i32()
    if legacy >= 0 or legacy < -9:
        return None
    if legacy != -4:
        r.i32()                      # LegacyUE3Version
    ue4 = r.i32()
    ue5 = r.i32() if legacy <= -8 else 0
    r.i32()                          # licensee version
    total = 0
    if ue5 >= _UE5_SAVED_HASH:       # UE 5.5+: saved hash (20 bytes) and header size come first
        r.skip(20)
        total = r.i32()
    if legacy <= -2:
        n = r.i32()
        if n < 0 or n > 4096:
            raise _Bad()
        r.skip(20 * n)               # custom versions: guid + int32
    if ue5 < _UE5_SAVED_HASH:
        total = r.i32()
    if total <= 0:
        raise _Bad()
    r.fstring()                      # folder name
    flags = r.u32()
    name_count, name_off = r.i32(), r.i32()
    if ue5 >= _UE5_SOFTOBJECTPATH_LIST:
        r.i32(), r.i32()
    if ue4 >= 516 and not (flags & 0x80000000):   # LocalizationId (VER_UE4_ADDED_PACKAGE_SUMMARY_LOCALIZATION_ID)
        r.fstring()
    if ue4 >= 459:                   # VER_UE4_SERIALIZE_TEXT_IN_PACKAGES: gatherable text data
        r.i32(), r.i32()
    exp_count, exp_off = r.i32(), r.i32()
    imp_count, imp_off = r.i32(), r.i32()
    dep_off = r.i32()
    for v in (name_count, exp_count, imp_count):
        if v < 0 or v > _MAX_ENTRIES:
            raise _Bad()
    if exp_count == 0:
        raise _Bad()
    if not (0 < name_off < len(data) and 0 < imp_off < len(data) and 0 < exp_off < len(data)):
        raise _Bad()
    names = _names(data, name_count, name_off, 4 if ue4 >= 504 else 0)

    est = _export_stride(data, exp_off, exp_count, imp_count, dep_off, total)
    if not est:
        raise _Bad()
    # import stride
    ist = 0
    if imp_count:
        for cand in _IMPORT_STRIDES:
            if imp_off + cand * imp_count <= len(data) and imp_off + cand * imp_count in (exp_off, name_off):
                ist = cand
                break
        if not ist and exp_off > imp_off and (exp_off - imp_off) % imp_count == 0 \
                and (exp_off - imp_off) // imp_count in _IMPORT_STRIDES:
            ist = (exp_off - imp_off) // imp_count
        if not ist:
            raise _Bad()
    if exp_off + est * exp_count > len(data):
        raise _Bad()

    def fname(buf: bytes, pos: int) -> str:
        idx = struct.unpack_from("<i", buf, pos)[0]
        if not 0 <= idx < len(names):
            raise _Bad()
        return names[idx]

    imp_obj = []
    for i in range(imp_count):
        base = imp_off + i * ist
        imp_obj.append(fname(data, base + 20))       # ObjectName at +20 (after pkg, class, outer index)
    saw = False
    for i in range(exp_count):
        base = exp_off + i * est
        ci = struct.unpack_from("<i", data, base)[0]
        if ci < 0:
            k = -ci - 1
            if k >= imp_count:
                raise _Bad()
            saw = True
            if _is_bp_class(imp_obj[k]):
                return "blueprint"
        elif ci > exp_count:
            raise _Bad()
    # Only a resolved export class proves "not a blueprint"; a zeroed/corrupt table proves nothing.
    return "not_blueprint" if saw else None


def sniff_uasset(data: bytes) -> Optional[str]:
    """-> "blueprint" | "not_blueprint" | None. Never raises."""
    try:
        if not data or len(data) < 64:
            return None
        return _sniff(bytes(data))
    except Exception:
        return None
