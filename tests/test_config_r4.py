import unittest

from game_profiler.config import Config, ConfigError


def bad(**kw):
    try:
        Config.from_dict(kw)
    except ConfigError:
        return True
    return False


class LegacyKeys(unittest.TestCase):
    def test_legacy_folded_before_unknown_check(self):
        cfg = Config.from_dict({"unity_root_generated": ["Foo/"], "unity_root_third_party": ["Bar/"]})
        self.assertEqual(cfg.engine_generated_prefixes["unity"], ["Foo/"])
        self.assertEqual(cfg.engine_third_party_prefixes["unity"], ["Bar/"])
        self.assertIn("godot", cfg.engine_generated_prefixes)       # other engines survive
        self.assertFalse(hasattr(cfg, "unity_root_generated"))

    def test_legacy_does_not_override_explicit(self):
        cfg = Config.from_dict({"unity_root_generated": ["Old/"],
                                "engine_generated_prefixes": {"unity": ["New/"]}})
        self.assertEqual(cfg.engine_generated_prefixes["unity"], ["New/"])

    def test_legacy_bad_type_and_real_unknown_still_rejected(self):
        self.assertTrue(bad(unity_root_generated="Library/"))
        self.assertTrue(bad(unity_root_generated=["a/"], nonsense=1))

    def test_input_dict_not_mutated(self):
        d = {"unity_root_generated": ["Foo/"]}
        Config.from_dict(d)
        self.assertEqual(d, {"unity_root_generated": ["Foo/"]})


class Digest(unittest.TestCase):
    def test_adapter_options_in_digest(self):
        a = Config().record_digest()
        c = Config.from_dict({"adapter_options": {"git": {"depth": 5}}})
        self.assertNotEqual(a, c.record_digest())
        d = Config.from_dict({"adapter_options": {"git": {"depth": 6}}})
        self.assertNotEqual(c.record_digest(), d.record_digest())
        e = Config.from_dict({"adapter_options": {"git": {"depth": 5}}})
        self.assertEqual(c.record_digest(), e.record_digest())

    def test_adapter_options_key_order_stable(self):
        a = Config.from_dict({"adapter_options": {"a": {"x": 1, "y": 2}, "b": {}}})
        b = Config.from_dict({"adapter_options": {"b": {}, "a": {"y": 2, "x": 1}}})
        self.assertEqual(a.record_digest(), b.record_digest())

    def test_new_classification_field_in_digest(self):
        self.assertNotEqual(Config().record_digest(),
                            Config.from_dict({"ue_source_build_root_dirs": ["X"]}).record_digest())

    def test_aggregate_only_thresholds_not_in_digest(self):
        base = Config().record_digest()
        for k, v in (("coverage_grade_b_margin", 0.3), ("disk_check_every", 10), ("corroborate_min_files", 5),
                     ("corroborate_bulk_share", 0.5), ("corroborate_max_edit_commits", 3),
                     ("corroborate_authored_edit_commits", 4), ("corroborate_authored_min_authors", 3),
                     ("corroborate_import_share", 0.2)):
            self.assertEqual(Config.from_dict({k: v}).record_digest(), base, k)


class Validate(unittest.TestCase):
    def test_defaults_valid(self):
        Config().validate()
        Config.from_dict({})

    def test_list_str_keys(self):
        for k in ("blueprint_name_prefixes", "blueprint_path_segments", "loc_skip_classes",
                  "vendored_segments", "ue_template_dirs", "ue_source_build_root_dirs",
                  "ue_plugin_generated_dirs", "generated_root_prefixes", "engine_root_prefixes"):
            self.assertTrue(bad(**{k: "abc"}), k)
            self.assertTrue(bad(**{k: [1]}), k)
            self.assertTrue(bad(**{k: None}), k)

    def test_loc_skip_classes_members(self):
        self.assertTrue(bad(loc_skip_classes=["blueprints"]))
        Config.from_dict({"loc_skip_classes": ["blueprint", "asset_runtime"]})
        Config.from_dict({"loc_skip_classes": []})

    def test_engine_keys(self):
        self.assertTrue(bad(engine_generated_prefixes={"cryengine": ["a/"]}))
        self.assertTrue(bad(engine_third_party_prefixes={"unity": "a/"}))
        self.assertTrue(bad(engine_config_data_paths={"unity": [1]}))
        self.assertTrue(bad(engine_generated_prefixes=[]))
        self.assertTrue(bad(engine_generated_prefixes={"Unity": ["a/"], "unity": ["b/"]}))

    def test_engine_keys_lowercased(self):
        cfg = Config.from_dict({"engine_generated_prefixes": {"Unity": ["X/"], "GODOT": [".g/"]}})
        self.assertEqual(cfg.engine_generated_prefixes["unity"], ["X/"])
        self.assertEqual(cfg.engine_generated_prefixes["godot"], [".g/"])
        self.assertEqual(cfg.engine_generated_prefixes["unreal"][0], "Intermediate/")   # merge kept
        self.assertNotIn("Unity", cfg.engine_generated_prefixes)

    def test_direct_set_unknown_engine_rejected(self):
        cfg = Config()
        cfg.engine_generated_prefixes = {"Unity": ["a/"]}
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_numeric_types_never_leak_typeerror(self):
        for k, v in (("max_blob_bytes", "big"), ("max_blob_bytes", None), ("max_blob_bytes", 1.5),
                     ("min_files_with_known_size", "0.9"), ("min_files_with_known_size", None),
                     ("blueprint_unknown_share_cutoff", [1]), ("max_global_concurrency", "4"),
                     ("checkpoint_fsync_every", "1"), ("churn_timeout_s", "x"), ("min_free_bytes", None),
                     ("disk_margin", "1.2"), ("blob_fetch_budget", "5"), ("churn_enabled", "yes"),
                     ("max_blob_bytes", True), ("progress_every", 0), ("churn_engine", 3)):
            self.assertTrue(bad(**{k: v}), (k, v))

    def test_numeric_ranges(self):
        for k, v in (("max_blob_bytes", 0), ("min_files_with_known_loc", 1.5), ("min_files_with_known_loc", -0.1),
                     ("aimd_decrease_factor", 0), ("aimd_decrease_factor", 2), ("min_rate", 0),
                     ("max_global_concurrency", 0)):
            self.assertTrue(bad(**{k: v}), (k, v))
        Config.from_dict({"blob_fetch_budget": 0, "min_files_with_known_loc": 1, "min_free_bytes": 0})

    def test_nested_dict_types(self):
        self.assertTrue(bad(host_limits={"default": {"rate": "fast"}}))
        self.assertTrue(bad(host_limits={"default": 3}))
        self.assertTrue(bad(timeouts={"command": "x"}))
        self.assertTrue(bad(adapter_options=[]))
        self.assertTrue(bad(adapter_options={"git": 3}))
        Config.from_dict({"host_limits": {"x.com": {"rate": 2}}, "adapter_options": {"git": {"k": [1]}}})


class HiddenSettings(unittest.TestCase):
    def test_defaults(self):
        c = Config()
        self.assertEqual((c.coverage_grade_b_margin, c.disk_check_every, c.corroborate_min_files,
                          c.corroborate_bulk_share, c.corroborate_max_edit_commits,
                          c.corroborate_authored_edit_commits, c.corroborate_authored_min_authors,
                          c.corroborate_import_share),
                         (0.15, 5000, 20, 0.8, 1, 10, 2, 0.5))

    def test_from_dict_and_roundtrip(self):
        d = {"coverage_grade_b_margin": 0.2, "disk_check_every": 0, "corroborate_min_files": 7,
             "corroborate_bulk_share": 0.9, "corroborate_max_edit_commits": 0,
             "corroborate_authored_edit_commits": 3, "corroborate_authored_min_authors": 1,
             "corroborate_import_share": 0.4}
        c = Config.from_dict(d)
        for k, v in d.items():
            self.assertEqual(getattr(c, k), v, k)
        self.assertEqual(Config.from_dict(c.to_dict()).to_dict(), c.to_dict())

    def test_validation(self):
        for k, v in (("coverage_grade_b_margin", 2), ("coverage_grade_b_margin", "x"), ("disk_check_every", -1),
                     ("disk_check_every", 1.5), ("corroborate_min_files", 0), ("corroborate_bulk_share", 1.1),
                     ("corroborate_max_edit_commits", -1), ("corroborate_authored_edit_commits", 0),
                     ("corroborate_authored_min_authors", 0), ("corroborate_import_share", -0.1),
                     ("corroborate_import_share", None)):
            self.assertTrue(bad(**{k: v}), (k, v))


if __name__ == "__main__":
    unittest.main()
