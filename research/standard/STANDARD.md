# Research note standard

A project's `research/` directory holds cited notes on the literature and practice the project is built on: what an
expert in each area knows, the papers, specifications and standards that show it, and what it means for this project. A
topic can be about models (architecture, serving, tool use, evaluation), about the engineering the project rests on
(data and query design, security, auth, deploy, APIs, operations), or about any field the project depends on (a domain
science, a regulation, a market); all follow this standard.

Read the relevant note before designing an experiment, before designing against an outside protocol, API or SDK, before
writing or changing a rule in a project standard, and before reasoning about why a system behaves the way it does. A note
is the project's memory of the literature; an experiment log or hypothesis record is its memory of what it measured.

`research-lint.py` (in the research-pass skill) enforces the standard. Copy this file's "The notes" table into
`research/README.md` when bootstrapping a project; the lint requires that README and its table.

## Layout

```
research/
  README.md          # what research/ is, a link to this standard, and the notes table
  <topic>.md         # one note per topic
  refs/<topic>.yml   # the note's citation sidecar
  figures/<topic>.html   # optional, one self-contained figure per note
```

## The notes table

`research/README.md` carries a table, one row per note, and every note must be in it:

```markdown
| Note | Covers |
| --- | --- |
| [long-context.md](long-context.md) | Position encodings, effective vs nominal context, context rot |
```

## Fields

Frontmatter of every `research/*.md` except `README.md`:

| Field | Required | Values | Note |
| --- | --- | --- | --- |
| kind | yes | `research-note` | |
| topic | yes | | the file's stem |
| title | yes | | one line |
| reviewed | yes | ISO date | the last research pass that read the literature for this note |
| covers-through | yes | ISO date | literature up to this date was searched; the next pass starts here |
| refs | yes | | the sidecar, `refs/<topic>.yml` |
| related | no | | other notes' topics |

## The body

In this order (the lint checks the `##` headings):

- **`## Summary`**: 5–15 bullets an expert would say first. Every bullet cites.
- **`## Key results`**: one `###` subsection per claim. Each claim heading carries a stable anchor (below), states the
  finding in a sentence or two with the numbers, the conditions it held under (model size, task, setup, population,
  jurisdiction), and its citations. Say where results disagree.
- **`## Practice`**: what practitioners do with it (defaults, flags, vendor guidance; for an engineering topic, what
  the current standard and mature operators prescribe), cited where possible.
- **`## Open questions`**: what the literature has not settled, phrased so an experiment could test it.
- **`## Project evidence`**: what this project itself measured on the topic, one line per item: the experiment or
  hypothesis by name (and id, if the project uses ids), the verdict, and the anchor it bears on.
- **`## Implications`**: what the literature suggests this project try or stop doing, linked to the anchors that
  justify it. Ideas, not decisions.
- **`## Changelog`**: one line per pass: `- 2026-11-25: first pass (covers through 2026-11-25; searched arXiv, ...).`

## Citations

- A citation is `[@key]` (several: `[@a; @b]`). Every key resolves to an entry in the note's sidecar
  `refs/<topic>.yml`. The same key may appear in several sidecars only with identical entries.
- A key is `<firstauthorsurname><year><firstword>`, lowercase ASCII: `kwon2023efficient`, `zhang2025recursive`.
- An entry:

  ```yaml
  - key: kwon2023efficient
    title: Efficient Memory Management for Large Language Model Serving with PagedAttention
    authors: [Woosuk Kwon, Zhuohan Li, Siyuan Zhuang, et al.]
    year: 2023
    venue: SOSP 2023          # optional
    arxiv: "2309.06180"       # one of arxiv, doi, url is required; arxiv preferred
    url: https://arxiv.org/abs/2309.06180
    verified: 2026-11-25      # the date someone opened it and saw this title
  ```

- A paper is cited by its arXiv id where one exists, else its DOI. Model cards, release notes, docs and blogs are cited
  by URL with `kind: model-card|docs|blog|code`; a claim resting only on a blog says so.
- A standard or specification (an RFC, ISO/IEC, W3C, NIST, OWASP, an industry body's spec, a regulation) is
  `kind: standard`, cited by its publisher's URL (an RFC by its `rfc-editor.org` page), with its number and edition in
  the title as published. Cite the current edition: check an RFC's obsoleted-by and errata. A paywalled standard read
  only through its abstract or a public summary says so in the claim.
- **Never cite from memory.** An entry goes in only after its page was opened and its title read. A claim with no
  source you could open is written as `(uncited: <why>)` and listed under Open questions, never given a key.
- `research-lint.py --verify-refs` re-fetches every arXiv title and compares, and checks each URL answers.

## Anchors and links

- Every `###` under Key results ends with an explicit anchor: `### YaRN degrades short-context quality {#yarn-short-context}`.
  The anchor is kebab-case, unique in the note, and **permanent**.
- Link from anywhere in the repo as `research/<topic>.md#<anchor>` (relative prefixes like `../research/...` are fine).
- **Never rename or delete an anchor.** When newer work overturns a claim, keep the subsection, add a first line
  `**Superseded (2027-02-01)** by `#new-anchor`: <one line why>.`, and write the new claim under its own
  anchor. Links into a note keep resolving across updates; readers see the current view one hop away.
- The lint fails when a link into `research/` anywhere in the repo's tracked Markdown names a missing note or anchor.

## Linking work to the research

- **A rule rests on its note.** A rule in a project standard, style guide or design doc that follows from outside
  literature or practice links the anchor beside the rule. A rule that departs from what the note says links the anchor
  and says why the project differs. When a pass supersedes a claim a rule links, the same change updates the rule or
  puts the conflict under the note's Open questions.
- **A design or experiment plan with a claim the literature speaks to carries `## Grounding`**: the anchors it rests
  on, one line each, saying whether it tests, assumes or contradicts the claim. `none found: <what was searched>` when
  no note covers it; that gap is a research-pass topic.
- **When an experiment gets its verdict**, add its line to the note's `## Project evidence` in the same change.
- In chat, cite the anchor (`research/<topic>.md#<anchor>`) rather than restating a paper from memory.

## Figures

A note may have one interactive figure at `research/figures/<topic>.html`: a single self-contained HTML file, linked
from the top of its note. A figure draws what its note says and cites the note's anchors; it holds no claim the note
lacks. Update it in the same change that updates its note; its header gives the `covers-through` date it matches.

## Traps

- Knowledge cutoffs: a model drafting a note knows the literature only up to its training cutoff. A pass must search
  the web for anything newer, and must not describe a model, product or spec revision released after its cutoff from
  memory: read its card, changelog or spec.
- A note on an outside system (a protocol, an SDK, a vendor API) is built from fetched specs, changelogs and release
  notes, and names the version the project pins, so a design can tell "behind on purpose" from "never knew".
- Engineering and domain topics live mostly outside arXiv: in specifications, standards, regulators' sites, vendor docs
  and venue papers (USENIX, VLDB, SIGMOD, ACM, IEEE, PubMed, SSRN, ...). Search those, not only arXiv.
- arXiv versions differ: cite the id without a version suffix unless a number changed between versions.
- Benchmarks in a vendor's model card or white paper are the vendor's numbers; say so, and prefer independent ones.
