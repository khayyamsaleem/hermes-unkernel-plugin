# Third-party software

This plugin **ships no third-party code**. It drives programs the user installs, and nothing here
is redistributed.

## unkernel (runtime dependency, not distributed)

- Project: https://unkernel.dev — source at https://github.com/pithings/unkernel
- Installed by the user: `npx unkernel@<version>` (npm) or `npm i -g unkernel`.
- Licenses: **GPL-2.0-or-later** for the kernel patches and the project's own code, **MIT** for the
  JavaScript SDK and the page. The npm package is `MIT AND GPL-2.0-only` because it bundles a Linux
  kernel, Alpine's static busybox (GPL-2.0) and the guest GL renderer (virglrenderer + Emscripten
  runtime, MIT). Full notices: https://unkernel.dev/licenses.md
- The pinned version this plugin defaults to is `0.2.0-261127-3b71fa5`, published on npm with
  integrity `sha512-GoHaEnhdJkK9JNU2q8uy1VYjhdnZrolQxPPpQIPr4wQQzK0PjICIOkvwSBo/PuEj8J0r4ygMHTKFEvJKsTRi8A==`.
  npm verifies that hash on install; the plugin does not download or update anything itself.
- The guest distro images (`alpine.erofs`, `debian.erofs`) are fetched by unkernel from its GitHub
  release into `~/.cache/unkernel` and checked against the release's `distros.json` checksums.

## Python

Standard library only. No third-party Python packages, no vendored code, no bundled binaries.

## Why this matters for the catalog

Hermes' catalog rule 3 forbids self-updating code inside a listed plugin. This plugin contains no
updater: the repository is pinned by commit SHA in the catalog entry, the npm runtime is pinned by
version (with npm's own integrity check), and bumping either is a deliberate PR.
