# The distributions this repository releases, in the order they are built.
#
# The ONE place this set is stated. Sourced by tools/set-release-version.sh,
# tools/build-release.sh and tools/verify-clean-install.sh; the proof scripts run inside a
# container that cannot source it, so the harness passes the same names in as the
# RELEASED_PACKAGES environment variable and tools/released.py reads them there. Adding a name
# here therefore builds, installs, probes and version-checks it everywhere - but does NOT
# write it a step in tools/smoke-installed.py, and a distribution no step exercises fails that
# run rather than shipping unproven.
#
# `hive` is vf-hive, the engine: everything under src/. `hive-prep` stays its own distribution
# until its legacy Office formats have a replacement, because its PDF library is AGPL.
#
# The last releases of the old names (vf-hive-gen and the rest) shipped at 0.13.0 and are no
# longer built from this repository; docs/deprecated.md says how to keep them.
#
# Sourced, never executed, so it carries no shebang; the directive below names the shell
# to check it as, and says the array is read by the scripts that source it, not here.
# shellcheck shell=bash disable=SC2034
RELEASED_PACKAGES=(hive hive-prep)

# The folder that holds the pyproject.toml of one of them, from the repository root.
package_dir() {
  case "$1" in
    hive) echo . ;;
    hive-prep) echo tooling/hive-prep ;;
    *) echo "unknown released package: $1" >&2; return 1 ;;
  esac
}
