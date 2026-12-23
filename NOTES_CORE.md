# Notes from core to adapter authors (no model.py changes made)

- open_blob over-size: core treats a stream longer than max_bytes, or `BlobResult.size > max_bytes`,
  as over_size. An adapter that hard-truncates at exactly max_bytes is NOT detectable: yield up to
  max_bytes+1 bytes, or return `BlobResult(None, "over_size", size)`.
- open_blob raising any exception => reason `unreadable`; `proc.ProcTimeout` => `timeout`. Neither is cached.
- Unknown sizes without `null_reasons["size_after"]` get reason `not_supported`. Set a real reason.
- Core calls `inventory()` twice (path-only engine detection pass, then the real pass): keep it streaming and order-stable.
- Inventory/commit order must be deterministic (core does not sort; reruns must be byte-identical).
- Adapter options come from `Config.adapter_options[vcs]`; timeouts live in `Config.timeouts`.
- Engine hint (unreal/unity/godot) is detected from head inventory paths, not passed to adapters.
- loc.churn returns a 3-tuple `(adds, dels, reason)` (spec said 2); `reason` is None when known.
