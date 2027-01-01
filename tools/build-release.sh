#!/usr/bin/env bash
# Build the released distributions, and refuse to produce a release that is not coherent.
#
# This script BUILDS AND VERIFIES. It does not publish. Where the artefacts go is a separate,
# deliberate step, and keeping it separate is what lets this run on any machine, in CI, on a
# pull request, with no credential of any kind.
#
#   tools/build-release.sh            build into dist/, which is this script's own output
#                                     directory and is CLEARED on every build
#   tools/build-release.sh <outdir>   build somewhere else; that directory is never deleted,
#                                     so it must be empty or not exist yet
#
# What it refuses on, and why each one has already gone wrong or would go silently wrong:
#   - an output directory you named that already holds something (see above: yours is not
#     ours to empty, and a mistyped path is not recoverable)
#   - the released packages disagreeing on the version (they did: 0.1.0 vs shipped tag v0.4.0)
#   - uv.lock still recording the previous version     (the bump stopped at pyproject.toml)
#   - one released distribution not pinning another exactly  (a mixed engine, one number)
#   - HEAD sitting on a tag that contradicts the built version
#   - a built artefact whose recorded metadata is not the version we asked for
#   - anything in the output directory that is not one of those wheels: this directory is
#     what the install proof covers and what each publish job stages its own wheel out of,
#     so a stray artefact is a file nothing proved sitting where a release is cut from
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
outdir="${1:-$root/dist}"
outdir_is_named="${1:+named}"
# shellcheck source=/dev/null
. "$root/tools/released-packages.sh"

command -v uv >/dev/null || { echo "error: uv is not installed (https://docs.astral.sh/uv/)" >&2; exit 1; }

echo "==> licences"
# Each pyproject declares license-files = ["LICENSE", "NOTICE"] and the per-folder copies are
# gitignored, so the build FAILS without this rather than shipping an unlicensed wheel.
"$root/tools/sync-licence.sh" | sed 's/^/  /'

echo "==> version"
version=""
for pkg in "${RELEASED_PACKAGES[@]}"; do
  f="$root/$(package_dir "$pkg")/pyproject.toml"
  v="$(grep -m1 '^version = "' "$f" | sed -E 's|^version = "(.*)"$|\1|' || true)"
  [ -n "$v" ] || { echo "error: no version in $f" >&2; exit 1; }
  if [ -z "$version" ]; then version="$v"
  elif [ "$v" != "$version" ]; then
    echo "error: $pkg is $v but the engine is $version." >&2
    echo "       The released packages ship as one engine. Use tools/set-release-version.sh." >&2
    exit 1
  fi
  echo "  $pkg $v"
done

pyprojects=()
for pkg in "${RELEASED_PACKAGES[@]}"; do pyprojects+=("$root/$(package_dir "$pkg")/pyproject.toml"); done
python3 - "$version" "${pyprojects[@]}" <<'PINS'
import re, sys, tomllib

version, paths = sys.argv[1], sys.argv[2:]
projects = [tomllib.loads(open(p, encoding="utf-8").read())["project"] for p in paths]
released = {p["name"] for p in projects}
failures = []
for project in projects:
    wanted = [*project.get("dependencies", []),
              *(d for extra in project.get("optional-dependencies", {}).values() for d in extra)]
    for requirement in wanted:
        name = re.match(r"[A-Za-z0-9._-]+", requirement).group()
        # A distribution's extras may name itself, with no version.
        if name not in released or name == project["name"]:
            continue
        if not requirement.endswith(f"=={version}"):
            failures.append(f"{project['name']} requires {requirement!r}, expected =={version}")
        else:
            print(f"  {project['name']} requires {requirement}")
if failures:
    print("error: a released distribution is not pinned to the engine version, so it would "
          "resolve any version behind one version number:", file=sys.stderr)
    for failure in failures:
        print("  -", failure, file=sys.stderr)
    raise SystemExit(1)
PINS

echo "==> lockfiles"
# No wheel reads uv.lock, so a stale one breaks nothing a consumer sees - which is exactly how
# it sits unnoticed in a release commit, saying 0.5.0 beside a pyproject saying 0.6.0.
# tools/set-release-version.sh writes both; this refuses when something else wrote one of them.
python3 - "$root" "$version" "${RELEASED_PACKAGES[@]}" <<'LOCKS'
import pathlib, sys, tomllib

root, version, packages = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
released = {"vf-" + p for p in packages}
stale = [f"uv.lock records {entry['name']} {entry.get('version')}"
         for entry in tomllib.loads((root / "uv.lock").read_text()).get("package", [])
         if entry.get("name") in released and entry.get("version") != version]
if stale:
    print(f"error: the lockfile disagrees with the packages, which say {version}:", file=sys.stderr)
    for s in stale:
        print("  -", s, file=sys.stderr)
    print("       tools/set-release-version.sh writes the lockfile as well as the",
          "pyprojects; run it rather than editing a version by hand.", file=sys.stderr)
    raise SystemExit(1)
print(f"  uv.lock agrees on {version}")
LOCKS

# A release build is a clean tree sitting exactly on a tag; then the tag is the release marker
# and must agree with the packages. Anything else is a verification build, and saying which one
# this is beats inventing a version or refusing work that was never claiming to be a release.
if [ -n "$(git -C "$root" status --porcelain 2>/dev/null || true)" ]; then
  echo "  working tree is dirty: building $version as a verification build, not a release"
elif tag="$(git -C "$root" describe --tags --exact-match 2>/dev/null)"; then
  [ "$tag" = "v$version" ] || {
    echo "error: HEAD is tagged $tag but the packages say $version." >&2
    echo "       Tag and package version are the same fact; fix one before releasing." >&2
    exit 1; }
  echo "  HEAD is tagged $tag: this is a release build of $version"
else
  echo "  HEAD is not tagged: building $version as a verification build, not a release"
fi

echo "==> build -> $outdir"
# WHEELS ONLY. A wheel carries the package directory and the licence and nothing else; the
# sdist additionally carries tests, examples, `uv.lock` and the deploy example. None of that is any use to a consumer installing a pure-Python tool, and every file
# in a published artefact is a file someone has to have audited. Not building the sdist at all
# beats building one and remembering not to upload it.
if [ -z "$outdir_is_named" ]; then
  # dist/ is ours; starting from empty is what makes the artefact check below mean something.
  rm -rf "$outdir"; mkdir -p "$outdir"
else
  # A directory the operator named is never deleted. This script cannot tell a stale release
  # directory from a mistyped path, and only one of those is recoverable.
  if [ -e "$outdir" ] && [ ! -d "$outdir" ]; then
    echo "error: $outdir exists and is not a directory." >&2
    exit 1
  fi
  mkdir -p "$outdir"
  if [ -n "$(find "$outdir" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "error: $outdir is not empty, and this script will not delete a directory you named." >&2
    echo "       Empty or remove it yourself, or run with no argument to build into dist/." >&2
    exit 1
  fi
fi
for pkg in "${RELEASED_PACKAGES[@]}"; do
  uv build --wheel "$root/$(package_dir "$pkg")" --out-dir "$outdir" >/dev/null
  echo "  built $pkg"
done

echo "==> verify artefacts"
python3 - "$outdir" "$version" "${RELEASED_PACKAGES[@]}" <<'PY'
import pathlib, sys, zipfile, email

outdir, version, packages = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
# released name -> distribution name by convention: hive-prep ships as vf-hive-prep. The
# metadata check below is what holds that convention true; tools/released.py derives the
# same mapping for the proof scripts.
dist_of = {p: "vf-" + p for p in packages}
failures = []

for pkg in packages:
    dist = dist_of[pkg]
    stem = dist.replace("-", "_")
    wheel = outdir / f"{stem}-{version}-py3-none-any.whl"
    if not wheel.is_file():
        failures.append(f"missing artefact {wheel.name}"); continue
    with zipfile.ZipFile(wheel) as z:
        meta = email.message_from_string(z.read(f"{stem}-{version}.dist-info/METADATA").decode())
        names = z.namelist()
    if meta["Name"] != dist:
        failures.append(f"{wheel.name}: metadata Name is {meta['Name']!r}, expected {dist!r}")
    if meta["Version"] != version:
        failures.append(f"{wheel.name}: metadata Version is {meta['Version']!r}, expected {version!r}")
    # An unlicensed wheel is the exact failure tools/sync-licence.sh exists to prevent.
    for lic in ("LICENSE", "NOTICE"):
        if f"{stem}-{version}.dist-info/licenses/{lic}" not in names:
            failures.append(f"{wheel.name}: no {lic}")
    print(f"  {wheel.name}  {wheel.stat().st_size // 1024} KB")

# Exactly the released set, and nothing beside it. Each publish job stages its own wheel out of
# this directory, so a wheel nobody asked for is one the install proof never requested, installed
# or ran - and a second wheel matching a released name makes that job refuse mid-release, on a tag
# whose version is already spent.
expected = {f"{dist_of[p].replace('-', '_')}-{version}-py3-none-any.whl" for p in packages}
stray = sorted(f.name for f in outdir.iterdir()
               if f.is_file() and f.name != ".gitignore" and f.name not in expected)
if stray:
    failures.append(f"{outdir} holds files that are not one of the {len(packages)} released "
                    f"wheels, and this directory is what the install proof covers and what a "
                    f"release is cut from: {stray}")

if failures:
    print("\nartefact verification FAILED:", file=sys.stderr)
    for f in failures:
        print("  -", f, file=sys.stderr)
    raise SystemExit(1)
print(f"\n{len(packages)} distributions at {version}, verified. Nothing has been published.")
PY
