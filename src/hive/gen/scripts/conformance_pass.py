"""One-time OKF-conformance pass over the concepts bundle (idempotent).
For every concept card:
  - frontmatter: set `resource` to the served-card URI; add `timestamp` (from distilled_at).
  - body: append a `## Related` section with bundle-relative markdown links (from the
    `links` and `related` frontmatter) and a `# Citations` section (from the `sources` frontmatter),
    so relationships and citations are expressed in OKF-idiomatic body markdown, not only
    in custom frontmatter. Existing frontmatter keys are preserved.
Usage: hive cards conformance-pass <concepts_dir>
"""
import argparse
import glob
import os
import re

import yaml

from hive.core.corpus import require_dir
from hive.gen.links import extract_link_targets

# The base a card id resolves under. A PATH by default, deliberately.
#
# The comment here used to say cards are portable so the host cannot be baked in, and then
# defaulted to a host anyway, which is an invitation to run the pass with a real one. When a
# corpus takes that invitation, every card gets an absolute URI and all of them have to be
# rewritten whenever the deployment moves domains. A card outlives any one deployment's
# hostname, so the default is the thing that stays true.
#
# Override with CARD_BASE_URL only where a deployment genuinely needs absolute URIs, and
# expect to rewrite them the next time it moves.
BASE_URL = os.environ.get("CARD_BASE_URL", "/card")


def _title_map(concepts_dir):
    m = {}
    for p in glob.glob(f"{concepts_dir}/**/*.md", recursive=True):
        if os.path.basename(p) in ("index.md", "log.md"):
            continue
        cid = os.path.relpath(p, concepts_dir)[:-3]
        with open(p) as _fh:
            _text = _fh.read()
        fm = yaml.safe_load(_text.split("---", 2)[1]) or {}
        m[cid] = fm.get("title", cid)
    return m


def _edit_frontmatter(fm_text, cid, timestamp):
    """Targeted line edits: set resource to the served URI; add timestamp after distilled_at."""
    lines = fm_text.split("\n")
    out = []
    has_ts = any(re.match(r"^timestamp:", ln) for ln in lines)
    for ln in lines:
        if re.match(r"^resource:", ln):
            out.append(f"resource: {BASE_URL}/{cid}")
            continue
        out.append(ln)
        if not has_ts and re.match(r"^distilled_at:", ln) and timestamp:
            out.append(f"timestamp: '{timestamp}'")
    return "\n".join(out)


def _related_section(related, titles):
    rows = []
    for rid in related:
        if rid in titles:
            rows.append(f"- [{titles[rid]}](/{rid}.md)")
    return ("## Related\n\n" + "\n".join(rows) + "\n") if rows else ""


def _citations_section(sources):
    refs = [s.get("ref") for s in (sources or []) if isinstance(s, dict) and s.get("ref")]
    if not refs:
        return ""
    body = "\n".join(f"{i}. `{r}`" for i, r in enumerate(refs, 1))
    return "# Citations\n\n" + body + "\n"


def _strip_generated(body):
    # strip any existing ## Related (stop at next h1/h2) and # Citations (stop at next h1) block
    body = re.sub(r"\n*## Related\b.*?(?=\n#{1,2} |\Z)", "", body, flags=re.DOTALL)
    body = re.sub(r"\n*# Citations\b.*?(?=\n# |\Z)", "", body, flags=re.DOTALL)
    return body.rstrip("\n")


def process(concepts_dir):
    titles = _title_map(concepts_dir)
    n = rel = cit = 0
    for p in sorted(glob.glob(f"{concepts_dir}/**/*.md", recursive=True)):
        if os.path.basename(p) in ("index.md", "log.md"):
            continue
        cid = os.path.relpath(p, concepts_dir)[:-3]
        with open(p) as _fh:
            text = _fh.read()
        parts = text.split("---", 2)
        if len(parts) < 3:
            continue
        fm = yaml.safe_load(parts[1]) or {}
        new_fm = _edit_frontmatter(parts[1], cid, fm.get("distilled_at"))
        body = _strip_generated(parts[2])  # remove any prior generated sections
        add = ""
        rs = _related_section(extract_link_targets(fm), titles)
        if rs:
            add += "\n\n" + rs.rstrip("\n")
            rel += 1
        cs = _citations_section(fm.get("sources"))
        if cs:
            add += "\n\n" + cs.rstrip("\n")
            cit += 1
        new_text = f"---{new_fm}---{body}{add}\n"
        if new_text != text:
            with open(p, "w") as _fh:
                _fh.write(new_text)
        n += 1
    print(f"processed {n} cards | Related sections {rel} | Citations sections {cit}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hive cards conformance-pass",
        description="Normalise concept-card frontmatter and regenerate the generated body "
                    "sections, in place and idempotently.")
    ap.add_argument("concepts_dir", help="the corpus concepts/ tree, rewritten in place")
    args = ap.parse_args(argv)
    process(require_dir(args.concepts_dir, setting="concepts_dir",
                        what="the concept cards to rewrite"))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
