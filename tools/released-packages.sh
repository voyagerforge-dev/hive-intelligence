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
# The rest are the last releases of the old names, under oldnames/. They hold no code and depend
# on vf-hive at the same version. Once that release is out, their folders, their names here and
# their jobs in .github/workflows/release.yml go.
#
# Sourced, never executed, so it carries no shebang; the directive below names the shell
# to check it as, and says the array is read by the scripts that source it, not here.
# shellcheck shell=bash disable=SC2034
RELEASED_PACKAGES=(hive hive-prep hive-gen hive-serve hive-app hive-ingest hive-dbparse hive-apispec hive-author hive-zendesk)

# The folder that holds the pyproject.toml of one of them, from the repository root.
package_dir() {
  case "$1" in
    hive) echo . ;;
    hive-prep) echo tooling/hive-prep ;;
    *) echo "oldnames/$1" ;;
  esac
}
