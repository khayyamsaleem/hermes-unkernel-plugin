# Third-party software

This plugin **ships no third-party code**. It downloads unkernel on first use and runs it; nothing
here is redistributed.

## unkernel (runtime dependency, not distributed)

- Project: https://unkernel.dev — source at https://github.com/pithings/unkernel
- Downloaded by the plugin from registry.npmjs.org, or ahead of time with `assets.py fetch`.
- Licenses: **GPL-2.0-or-later** for the kernel patches and the project's own code, **MIT** for the
  JavaScript SDK and the page. The npm package is `MIT AND GPL-2.0-only` because it bundles a Linux
  kernel, Alpine's static busybox (GPL-2.0) and the guest GL renderer (virglrenderer + Emscripten
  runtime, MIT). Full notices: https://unkernel.dev/licenses.md
- The version this plugin runs is `0.2.0-261127-3b71fa5`. Its npm integrity, and the size and sha256 of
  the guest images (`alpine.erofs`, `debian.erofs`, from unkernel's GitHub release), are recorded in
  `unkernel_backend/assets.py`; a download that does not match is refused.

## Python

Standard library only. No third-party Python packages, no vendored code, no bundled binaries.

## Why this matters for the catalog

Hermes' catalog rule 3 forbids self-updating code inside a listed plugin. This plugin contains no
updater: the repository is pinned by commit SHA in the catalog entry, the runtime is pinned by
hash, and bumping either is a deliberate PR.
