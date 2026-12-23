"""Synthetic game-project git repos (Unity / Unreal / Godot) with known answers.

Built with the real git CLI (clean env, fixed dates => stable shas). git-lfs is NOT
needed: LFS files are committed as pointer text; some objects are placed in
.git/lfs/objects/<aa>/<bb>/<oid> (present), the rest are left out (missing).

Each build_* returns a dict of EXPECTED known answers (for default Config):
  engine, commits, files_head, classes {cls: n}, loc {cls: int|None}, lfs_pointers,
  lfs_bytes, lfs_missing, blueprints, uasset_unknown, files_vendored, files_authored,
  blueprint_unknown_share, blueprint_not_reliable, path_classes {path: cls},
  path_loc {path: int|None}, loc_null_paths [paths], gap_paths [paths the classifier
  cannot get right yet: nested-root prefixes, godot cache/addons], head [paths], nested.
"""
import hashlib
import os

from tests.gitfix_util import Repo, lfs_pointer

# classes whose blobs are never counted for LOC under the default Config
_LOC_SKIP = {"asset_source", "asset_runtime", "plugin_native", "blueprint", "meta_file"}
_VENDORED = {"engine", "third_party", "generated"}
_NOT_AUTHORED = _VENDORED | {"meta_file"}


def lines(n, prefix="line"):
    return "".join("%s %d\n" % (prefix, i) for i in range(n))


def blob(n, seed):
    """Small binary payload (contains NUL)."""
    return (b"\x00BIN" + seed.encode() + b"\x00") * max(1, n // 8)


class _Builder:
    def __init__(self, path, nested, engine):
        self.repo = Repo(path)
        self.nested = nested
        self.engine = engine
        self.root = "Game/" if nested else ""
        self.commits = 0
        self.m = {}
        self.lfs_store = os.path.join(self.repo.gitdir, "lfs", "objects")

    # -- manifest-tracked operations -------------------------------------
    def _entry(self, path, cls, loc, size, lfs=False, missing=False, gap=False, kind=None):
        self.m[path] = {"cls": cls, "loc": loc, "size": size, "lfs": lfs,
                        "missing": missing, "gap": gap, "kind": kind}

    def put(self, rel, data, cls, prefix_rule=False, gap=False, kind=None, rooted=True):
        """Write a normal file. prefix_rule: class comes from a root-path prefix, so a
        nested project cannot be classified yet (gap). gap=True: known classifier gap."""
        path = (self.root if rooted else "") + rel
        raw = data if isinstance(data, bytes) else data.encode()
        self.repo.write(path, raw)
        binary = b"\0" in raw
        loc = None if (binary or cls in _LOC_SKIP) else raw.count(b"\n")
        self._entry(path, cls, loc, len(raw), gap=gap or (prefix_rule and self.nested),
                    kind=kind)

    def put_lfs(self, rel, seed, size, cls, present, kind=None, rooted=True):
        path = (self.root if rooted else "") + rel
        oid = hashlib.sha256(seed.encode()).hexdigest()
        self.repo.write(path, lfs_pointer(oid, size))
        if present:
            p = os.path.join(self.lfs_store, oid[:2], oid[2:4], oid)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(seed.encode())
        self._entry(path, cls, None, size, lfs=True, missing=not present, kind=kind)

    def modify(self, rel, data, rooted=True):
        path = (self.root if rooted else "") + rel
        raw = data if isinstance(data, bytes) else data.encode()
        self.repo.write(path, raw)
        e = self.m[path]
        binary = b"\0" in raw
        e["loc"] = None if (binary or e["cls"] in _LOC_SKIP) else raw.count(b"\n")
        e["size"] = len(raw)

    def delete(self, rel, rooted=True):
        path = (self.root if rooted else "") + rel
        os.remove(os.path.join(self.repo.path, path))
        del self.m[path]

    def rename(self, a, b):
        pa, pb = self.root + a, self.root + b
        os.makedirs(os.path.dirname(os.path.join(self.repo.path, pb)), exist_ok=True)
        os.rename(os.path.join(self.repo.path, pa), os.path.join(self.repo.path, pb))
        self.m[pb] = self.m.pop(pa)

    def commit(self, msg):
        self.repo.commit(msg)
        self.commits += 1

    # -- result ----------------------------------------------------------
    def expected(self):
        m = self.m
        classes, loc = {}, {}
        for e in m.values():
            c = e["cls"]
            classes[c] = classes.get(c, 0) + 1
            if e["loc"] is not None:
                loc[c] = loc.get(c, 0) + e["loc"]
            else:
                loc.setdefault(c, None)
        lfs = [e for e in m.values() if e["lfs"]]
        ua_total = ua_unknown = 0
        for e in m.values():
            if e["kind"] in ("bp", "unk"):
                ua_total += e["size"]
                ua_unknown += e["size"] if e["kind"] == "unk" else 0
        share = round(ua_unknown / ua_total, 6) if ua_total else None
        return {
            "engine": self.engine, "nested": self.nested, "commits": self.commits,
            "files_head": len(m), "classes": classes, "loc": loc,
            "lfs_pointers": len(lfs), "lfs_bytes": sum(e["size"] for e in lfs),
            "lfs_missing": sum(1 for e in lfs if e["missing"]),
            "blueprints": sum(1 for e in m.values() if e["kind"] == "bp"),
            "uasset_unknown": sum(1 for e in m.values() if e["kind"] == "unk"),
            "files_vendored": sum(1 for e in m.values() if e["cls"] in _VENDORED),
            "files_authored": sum(1 for e in m.values() if e["cls"] not in _NOT_AUTHORED),
            "blueprint_unknown_share": share,
            "blueprint_not_reliable": share is not None and share > 0.5,
            "path_classes": {p: e["cls"] for p, e in m.items()},
            "path_loc": {p: e["loc"] for p, e in m.items()},
            "loc_null_paths": sorted(p for p, e in m.items() if e["loc"] is None),
            "gap_paths": sorted(p for p, e in m.items() if e["gap"]),
            "head": sorted(m),
        }


def build_unity(path, nested=False):
    b = _Builder(path, nested, "unity")
    b.put(".gitattributes", "*.png filter=lfs diff=lfs merge=lfs -text\n"
          "*.fbx filter=lfs diff=lfs merge=lfs -text\n", "build_tools", rooted=False)
    b.put("ProjectSettings/ProjectVersion.txt",
          "m_EditorVersion: 2021.3.5f1\nm_EditorVersionWithRevision: 2021.3.5f1 (abc123)\n",
          "other")
    b.put("Packages/manifest.json", '{\n  "dependencies": {\n    "com.unity.ugui": "1.0.0"\n'
          '  }\n}\n', "config_data")
    # embedded (studio) package: authored by default; com.unity.* is the vendored one
    b.put("Packages/com.acme.tool/Runtime/Tool.cs", lines(9, "    int t ="), "code")
    b.put("Packages/com.unity.ugui/Runtime/UI.cs", lines(9, "    int u ="), "third_party",
          prefix_rule=True)
    b.put("Assets/Scripts/Player.cs", lines(30, "    int p ="), "code")
    b.put("Assets/Scripts/Enemy.cs", lines(20, "    int e ="), "code")
    b.put("Assets/Scripts/Player.cs.meta", "fileFormatVersion: 2\nguid: aaaa\n", "meta_file")
    b.put("Assets/Scripts/Enemy.cs.meta", "fileFormatVersion: 2\nguid: bbbb\n", "meta_file")
    b.put("Assets/Scenes/Main.unity", "%YAML 1.1\n--- !u!29 &1\nOcclusionCullingSettings:\n"
          + lines(15, "  m_x:"), "scene_level")
    b.put("Assets/Scenes/Main.unity.meta", "fileFormatVersion: 2\nguid: cccc\n", "meta_file")
    b.put("Library/junk1.txt", lines(7, "cache"), "generated", prefix_rule=True)
    b.put("Library/junk2.txt", lines(5, "cache"), "generated", prefix_rule=True)
    b.put("Library/Cache/c.txt", lines(3, "cache"), "generated", prefix_rule=True)
    b.put_lfs("Assets/Art/hero.png", "hero", 2048000, "asset_runtime", present=True)
    b.put_lfs("Assets/Models/ship.fbx", "ship", 52428800, "asset_runtime", present=False)
    b.commit("add project")

    b.modify("Assets/Scripts/Player.cs", lines(30, "    int p =") + lines(4, "    // more"))
    b.rename("Assets/Scripts/Enemy.cs", "Assets/Scripts/Foe.cs")
    b.rename("Assets/Scripts/Enemy.cs.meta", "Assets/Scripts/Foe.cs.meta")
    b.put_lfs("Assets/Art/icon.png", "icon", 4096, "asset_runtime", present=True)
    b.put("Assets/Art/atlas.dds", blob(256, "v1"), "asset_runtime")
    b.modify("Assets/Scenes/Main.unity", "%YAML 1.1\n--- !u!29 &1\nOcclusionCullingSettings:\n"
             + lines(18, "  m_x:"))
    b.commit("rename, modify, add art")

    b.delete("Library/junk2.txt")
    b.modify("Assets/Art/atlas.dds", blob(256, "v2"))
    b.put("Assets/Scripts/Util/Mathx.cs", lines(12, "    int m ="), "code")
    b.commit("delete, binary modify, add util")
    return b.expected()


def build_unreal(path, nested=False, with_engine=False, big_meshes=False):
    b = _Builder(path, nested, "unreal")
    mesh = 400000000 if big_meshes else 300
    b.put(".gitattributes", "**/Meshes/*.uasset filter=lfs diff=lfs merge=lfs -text\n",
          "build_tools", rooted=False)
    b.put("Game.uproject", '{\n  "FileVersion": 3,\n  "EngineAssociation": "5.3",\n'
          '  "Modules": []\n}\n', "config_data")
    b.put("Source/Game/Game.Build.cs", lines(8, "// build"), "build_tools")
    b.put("Source/Game.Target.cs", lines(6, "// target"), "build_tools")
    b.put("Source/Game/Player.cpp", lines(40, "    int p ="), "code")
    b.put("Source/Game/Player.h", lines(10, "    int h ="), "code")
    b.put("Source/Game/GameMode.cpp", lines(14, "    int g ="), "code")
    b.put("Content/Blueprints/BP_Hero.uasset", blob(1500, "hero"), "blueprint", kind="bp")
    b.put("Content/Blueprints/BP_Enemy.uasset", blob(1500, "enemy"), "blueprint", kind="bp")
    b.put_lfs("Content/Meshes/SM_Rock.uasset", "rock", mesh, "asset_runtime", present=True,
              kind="unk")
    b.put_lfs("Content/Meshes/SM_Tree.uasset", "tree", mesh, "asset_runtime", present=False,
              kind="unk")
    b.put("Intermediate/Build/Player.gen.cpp", lines(9, "// gen"), "generated", prefix_rule=True)
    b.put("Intermediate/Build/obj.txt", lines(4, "obj"), "generated", prefix_rule=True)
    b.put("Saved/Logs/Game.log", lines(6, "log"), "generated", prefix_rule=True)
    if with_engine:
        b.put("Engine/Source/Runtime/Core.cpp", lines(25, "    int c ="), "engine",
              rooted=False)
        b.put("Engine/Source/Runtime/Core.h", lines(5, "    int c ="), "engine", rooted=False)
        b.put("Engine/Binaries/x.txt", lines(2, "bin"), "engine", rooted=False)
    b.commit("add project")

    b.modify("Source/Game/Player.cpp", lines(40, "    int p =") + lines(3, "    // more"))
    b.put("Content/Misc/Mystery.uasset", blob(600, "mystery"), "asset_runtime", kind="unk")
    b.put("Content/Blueprints/WBP_Menu.uasset", blob(1500, "menu"), "blueprint", kind="bp")
    b.rename("Source/Game/Player.h", "Source/Game/Character.h")
    b.put("Source/Game/ThirdParty/Lib.cpp", lines(11, "    int l ="), "third_party")
    b.commit("modify, rename, add")

    b.delete("Saved/Logs/Game.log")
    b.modify("Content/Blueprints/BP_Hero.uasset", blob(1700, "hero2"))
    b.commit("delete log, binary modify")
    return b.expected()


def build_godot(path, nested=False):
    b = _Builder(path, nested, "godot")
    b.put(".gitattributes", "*.png filter=lfs diff=lfs merge=lfs -text\n"
          "*.ogg filter=lfs diff=lfs merge=lfs -text\n", "build_tools", rooted=False)
    b.put("project.godot", 'config_version=5\n\n[application]\nconfig/name="Demo"\n'
          'config/features=PackedStringArray("4.2")\n', "config_data")
    b.put("scripts/player.gd", "extends Node\n" + lines(25, "var p ="), "code")
    b.put("scripts/enemy.gd", "extends Node\n" + lines(15, "var e ="), "code")
    b.put("scenes/main.tscn", "[gd_scene format=3]\n" + lines(12, "[node]"), "scene_level")
    b.put("scenes/level.tscn", "[gd_scene format=3]\n" + lines(6, "[node]"), "scene_level")
    b.put_lfs("assets/icon.png", "gicon", 8192, "asset_runtime", present=True)
    b.put_lfs("assets/music.ogg", "music", 9000000, "asset_runtime", present=False)
    b.put("assets/sprite.png", blob(200, "s1"), "asset_runtime")
    b.put(".godot/editor/cache.cfg", lines(5, "cache="), "generated", prefix_rule=True)
    b.put(".godot/imported/info.txt", lines(3, "imp"), "generated", prefix_rule=True)
    b.put("addons/gut/gut.gd", lines(18, "var g ="), "third_party", prefix_rule=True)
    b.put("addons/gut/plugin.cfg", lines(4, "k="), "third_party", prefix_rule=True)
    b.commit("add project")

    b.modify("scripts/player.gd", "extends Node\n" + lines(25, "var p =") + lines(3, "# more"))
    b.rename("scripts/enemy.gd", "scripts/foe.gd")
    b.put("shaders/glow.gdshader", "shader_type canvas_item;\n" + lines(7, "// s"), "shader")
    b.commit("modify, rename, shader")

    b.delete("scenes/level.tscn")
    b.modify("assets/sprite.png", blob(200, "s2"))
    b.commit("delete scene, binary modify")
    return b.expected()
