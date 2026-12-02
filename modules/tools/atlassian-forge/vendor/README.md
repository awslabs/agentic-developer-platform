# Maintained Forge CLI package

The official Forge CLI 15.1.0 archive embeds an npm shrinkwrap with vulnerable
dependencies. npm can report patched versions in the project lockfile while
installing the embedded shrinkwrap's older versions. Root overrides alone do
not repair those installed copies.

`forge-cli-15.1.0-adp.1.tgz` preserves every upstream runtime and license file.
It removes `npm-shrinkwrap.json` and changes the package version to identify
this maintenance build. The project's `package-lock.json` and `overrides` then
control the complete dependency tree. No install scripts or network-time
patching are required; `npm ci --ignore-scripts` installs the maintained archive.

`cli-maintenance.json` pins the official archive URL and SHA512 integrity.
Run `python3 vendor/repack_cli.py --check` from the Forge directory to download
that exact input and verify byte-for-byte reproducibility. Without `--check`,
the command recreates the archive. The dependency test compares actual installed
package versions with the audited lockfile, including CLI dependencies.

When updating the CLI, review the upstream shrinkwrap before removing this
maintenance build. Validate a clean install, `npm audit`, the pairing and manifest
tests, and CLI commands. `prepare.py` includes the archive in private release
directories so registration and deployment use the same tested dependency tree.
