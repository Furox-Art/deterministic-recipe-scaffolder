# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.1] - 2026-12-05

### Changed

- Version-only maintenance release: the code is unchanged from 0.5.0; the
  `v0.5.1` tag republishes the PyPI distribution and the npm wrapper unchanged.

## [0.5.0] - 2026-11-19

The 0.5.0 code release dates to 2026-11-19 (the older `repocraft` PyPI
project); the `deterministic-recipe-scaffolder` distribution first shipped
0.5.0 on 2026-11-26.

### Fixed

- The craft gates can no longer hang on runaway model code: every gate
  subprocess runs with a timeout (60 seconds by default), the child is killed
  when it overruns, and a timeout rejects the proposal (fail-closed).

### Added

- `verify_craft(..., timeout=...)` sets the per-gate timeout.
- Regression tests prove an infinite-loop proposal fails the gate within the
  timeout, the killed child is really gone, and every gate subprocess runs
  confined to the proposal's temporary directory.

### Changed

- Gate subprocesses are confined to the proposal's temporary directory (ruff
  included), and the generated tests run under `python -E -s -B` so ambient
  `PYTHONPATH`, user site-packages, and bytecode writes stay out of the gates.
  This is working-directory confinement, not a security sandbox.

## [0.4.1] - 2026-10-29

### Added

- The determinism matrix moves to v0.3.1 and the cross-OS gate becomes
  mandatory.

### Changed

- PyPI publishing is gated on a matching tag plus a passing test suite.
- The matrix covers recipe rendering and the locale/timezone axes.

No runtime behavior changes.

## [0.4.0] - 2026-10-23

### Added

- The `craft` path: a model writes a free-form snippet and repocraft verifies
  it — python syntax, that the generated tests import the module, ruff when it
  is installed, and the generated tests themselves — before the confirmation
  prompt and the no-overwrite rules apply.

## Earlier versions

Versions 0.1.0 through 0.3.0 predate the first tagged release and were never
published. The README `Status` section records what each one added; in short:

- 0.3.0: the optional `ask` intent layer and the `fizzbuzz`, `pascal`, and
  `password` recipes.
- 0.2.0: deterministic snippet mode with four built-in recipes, strict schema
  validation, and golden snapshots.
- 0.1.0: library and CLI project scaffolds.

[0.5.1]: https://github.com/Furox-Art/deterministic-recipe-scaffolder/releases/tag/v0.5.1
[0.5.0]: https://github.com/Furox-Art/deterministic-recipe-scaffolder/releases/tag/v0.5.0
[0.4.1]: https://github.com/Furox-Art/deterministic-recipe-scaffolder/releases/tag/v0.4.1
