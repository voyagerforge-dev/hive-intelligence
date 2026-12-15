# Diagram style

Every Mermaid diagram in this repository follows one house style ("Knowledge Cartography") so
diagrams show at a glance where code runs, where a model is optional, where a person approves,
and where a trust boundary sits.

`tools/restyle-diagrams.py` idempotently writes the canonical header and flowchart `classDef`s
when you author a diagram. Two tools enforce the style in CI (`docs-check`):

- `tools/check-docs.py`: validates headers, `accTitle`/`accDescr`, `TB` spelling, zero forbidden
  glyphs, classic-only subgraphs, and canonical `classDef` roles.
- `tools/render-diagrams.py`: renders every diagram with `@mermaid-js/mermaid-cli` (Node 20+ and
  Chromium via `PUPPETEER_EXECUTABLE_PATH`) and fails any diagram that errors or exceeds **1100px**
  `max-width`.

## Six node roles

| Role | Shape | Fill / border | Class |
|---|---|---|---|
| Deterministic code | Rectangle `["..."]` | Cream `#f3ead6` / `#2f5d50` | Unclassed (default) |
| Human gate | Hexagon `{{"..."}}` | Amber `#fbeecf` / `#b7791f` | `class x gate` |
| Model | Dashed rectangle | Lilac `#ece6f8` / `#6b4fbb` | `class x model` |
| Store | Cylinder `[("...")]` | Slate `#e3ebf3` / `#3b5b7e` | `class x store` |
| Trust boundary / refusal | Thick 3px rectangle | Terracotta `#f7e1dc` / `#a63d2f` | `class x boundary` |
| Person or agent | Stadium `(["..."])` | Grey `#eeeeee` / `#6b7280` | `class x actor` |

Unclassed means deterministic code. Use a plain unclassed diamond `{"..."}` for a code check;
reserve amber hexagons for human decisions.

## Two looks and core grammar

- **Classic look (default):** Use for architecture maps, deployments, trust boundaries, release
  flows, and any diagram with a `subgraph`.
- **Hand-drawn look (`look: handDrawn` + `handDrawnSeed: 7`):** Use only for simple concept
  sketches without subgraphs. Never put a `subgraph` inside a hand-drawn block (dark-mode hachure
  stripes every inner node), and always set `handDrawnSeed: 7` so renders stay deterministic.
- **Edges:** Solid `-->` for deterministic paths; dotted `-.->` for optional/key-gated paths;
  thick `==>` for writes that passed human review. Keep edge labels to 2-4 words.
- **Direction:** Always spell top-to-bottom as `TB`, never `TD`. Use `LR` only up to 4 columns.
- **Width and size:** Target 12 nodes or fewer and `< 1100px` rendered width at 16px font. Wrap
  labels with `<br/>` rather than shrinking font size.
- **Accessibility and text:** Every block requires `accTitle` and `accDescr`. Never use arrow,
  emoji, or circled-digit glyphs; the middle dot `·` is the only allowed separator. State the
  diagram's claim in prose directly above it.
- **Exact claims:** Draw a model call as a dashed lilac model node pointing at code; never colour
  a keyless serving path lilac.

## Canonical header and `classDef` block

`tools/mermaid-header.yaml` is the single source of truth for the front-matter header:

```yaml
---
config:
  theme: base
  fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Noto Sans, Helvetica, Arial, sans-serif"
  themeVariables:
    fontSize: "16px"
    primaryColor: "#f3ead6"
    primaryTextColor: "#1f2a1f"
    primaryBorderColor: "#2f5d50"
    lineColor: "#4f7f70"
    textColor: "#1f2a1f"
    edgeLabelBackground: "#fdfaf3"
    clusterBkg: "#faf6ee"
    clusterBorder: "#8a9a95"
    titleColor: "#1f2a1f"
  sequence:
    actorMargin: 24
    messageMargin: 24
    width: 120
---
```

`theme: base` is mandatory; without it Mermaid silently ignores `themeVariables`. For hand-drawn
blocks, insert `look: handDrawn` and `handDrawnSeed: 7` directly under `config:`.

Every flowchart carries these five verbatim lines (written automatically by `restyle-diagrams.py`):

```text
classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
```

Sequence and state diagrams carry the canonical header and `accTitle`/`accDescr` only.

## Authoring and checking a diagram

1. Write the prose claim, then write the Mermaid block (type, `accTitle`, `accDescr`, nodes, edges,
   `class` statements). Leave out the header and `classDef` lines (or add minimal `look: handDrawn`
   front-matter for sketches).
2. Run the restyle, check, and render tools:

```bash
python3 tools/restyle-diagrams.py
python3 tools/check-docs.py
PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium-browser python3 tools/render-diagrams.py --out build/diagrams
```

3. Inspect the rendered SVGs on light and dark backgrounds to confirm no edges cross behind
   unrelated nodes or subgraph titles. Keep pre-rendered SVGs out of Git; GitHub renders Mermaid
   natively.
