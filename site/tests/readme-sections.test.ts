import { execFileSync } from "node:child_process"
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { describe, expect, it } from "vitest"

import * as readmeSections from "../scripts/readme-sections.mjs"
import { REPO_URL, SITE_BASE, SITE_ORIGIN } from "../src/lib/repo.js"

/**
 * README sections on the site: the expansion `scripts/readme-sections.mjs` performs, on READMEs
 * built here, and the coverage rule over the repository's real README and authored pages.
 *
 * None of these cases reads `dist/`. The expansion runs before the build, so a wrong link or a
 * lost alert is caught on a README of a dozen lines, where the failing case names the rule. The
 * build's own link validator then holds every link the real expansion wrote to a page and a
 * heading that exist.
 */

interface Section {
  readonly slug: string
  readonly title: string
}
interface Outline {
  readonly sections: ReadonlyArray<Section>
  readonly anchors: ReadonlyMap<string, string | undefined>
}
interface IncludeSite {
  readonly slug: string
  readonly contextDepth: number
  readonly contextAnchor: string | undefined
}
interface LinkContext {
  readonly page: string
  readonly outline: Outline
  readonly includers: ReadonlyMap<
    string,
    ReadonlyArray<{ page: string; anchor: string | undefined }>
  >
  readonly routes: ReadonlyMap<string, string>
  readonly treePages: ReadonlySet<string>
  readonly treeDir: string
  readonly exists: (path: string) => "file" | "directory" | undefined
}

/* The module is plain JavaScript, so its shapes are stated once here. */
const {
  expandSection,
  githubSlug,
  includeSites,
  isIncludeOnly,
  readmeOutline,
  rewriteUrl,
  README_ONLY_SECTIONS,
  REPO_BRANCH,
  SECTION_TOKEN
} = readmeSections as unknown as {
  expandSection: (slug: string, context: LinkContext & { contextDepth: number }) => string
  githubSlug: (text: string) => string
  includeSites: (page: string) => ReadonlyArray<IncludeSite>
  isIncludeOnly: (page: string) => boolean
  readmeOutline: (source: string) => Outline
  rewriteUrl: (url: string, context: LinkContext) => string | undefined
  README_ONLY_SECTIONS: ReadonlyMap<string, string>
  REPO_BRANCH: string
  SECTION_TOKEN: string
}

const siteRoot = dirname(dirname(fileURLToPath(import.meta.url)))
const repoRoot = dirname(siteRoot)
const blob = `${REPO_URL}/blob/${REPO_BRANCH}`

/** A README with every construct the expansion edits, and one of each it must leave alone. */
const README = [
  "# tool",
  "",
  "Lead.",
  "",
  "## Quick start",
  "",
  "Install it, then see [costs](#what-costs-money) and [why](#why-tool).",
  "",
  "> [!TIP]",
  "> Every step is free. See [the reference](docs/reference/cli.md#run).",
  "",
  "```bash",
  "## not a heading",
  "> [!NOTE]",
  "[not a link](LICENSE)",
  "```",
  "",
  "<details>",
  "<summary>Platforms</summary>",
  "",
  "Linux and macOS.",
  "",
  "</details>",
  "",
  "### What costs money",
  "",
  "> [!IMPORTANT]",
  "> Three commands spend.",
  "",
  "> [!WARNING]",
  "> Text leaves the machine.",
  "",
  "> A plain quotation stays one.",
  "",
  "#### The fine print",
  "",
  "## Why tool",
  "",
  "Because.",
  "",
  "## Architecture",
  "",
  "Read the [quick start](#quick-start) first, and the [license](LICENSE).",
  "",
  "```mermaid",
  "flowchart LR",
  "  a --> b",
  "```",
  "",
  "### Where data lives",
  "",
  "```mermaid Where each layer is written.",
  "flowchart LR",
  "  c --> d",
  "```",
  "",
  "```mermaid",
  "flowchart LR",
  "  e --> f",
  "```",
  ""
].join("\n")

const outline = readmeOutline(README)

/** The site the cases resolve against: two pages include a section, one section has no page. */
const contextFor = (page: string, contextDepth = 1): LinkContext & { contextDepth: number } => ({
  page,
  contextDepth,
  outline,
  includers: new Map([
    ["quick-start", [{ page: "quickstart.md", anchor: undefined }]],
    ["architecture", [{ page: "how-it-works.md", anchor: undefined }]]
  ]),
  routes: new Map([
    ["/", "index.md"],
    ["/agents/", "agents.md"],
    ["/quickstart/", "quickstart.md"],
    ["/reference/cli/", "reference/cli.md"]
  ]),
  treePages: new Set(["README.md", "reference/cli.md"]),
  treeDir: "docs",
  exists: (path) =>
    ({ LICENSE: "file", "docs/CONTRACT.md": "file", scripts: "directory" })[path] as
      | "file"
      | "directory"
      | undefined
})

describe("the README's outline", () => {
  it("slugs a heading the way GitHub anchors it", () => {
    expect(githubSlug("What costs money")).toBe("what-costs-money")
    expect(githubSlug("One question, end to end")).toBe("one-question-end-to-end")
    expect(githubSlug("`materialize` & friends (v2)")).toBe("materialize--friends-v2")
  })

  it("resolves every anchor of the real README's table of contents", () => {
    // The README links its own headings, and GitHub is what resolves those links. An anchor in
    // the table of contents that this outline lacks means the slug rule here is not GitHub's.
    const readme = readFileSync(join(repoRoot, "README.md"), "utf8")
    const real = readmeOutline(readme)
    const linked = [...readme.matchAll(/\]\(#([^)]+)\)/g)].map((match) => match[1] ?? "")
    expect(linked.length).toBeGreaterThan(0)
    for (const anchor of linked) {
      expect(real.anchors.has(anchor), `#${anchor} names no heading`).toBe(true)
    }
  })

  it("maps each heading to the section it sits in, and the title to none", () => {
    expect(outline.sections.map((section) => section.slug)).toEqual([
      "quick-start",
      "why-tool",
      "architecture"
    ])
    expect(outline.anchors.get("what-costs-money")).toBe("quick-start")
    expect(outline.anchors.get("the-fine-print")).toBe("quick-start")
    expect(outline.anchors.get("where-data-lives")).toBe("architecture")
    expect(outline.anchors.has("tool")).toBe(true)
    expect(outline.anchors.get("tool")).toBeUndefined()
    // A `## ` line inside a fence is code, not a section.
    expect(outline.anchors.has("not-a-heading")).toBe(false)
  })
})

describe("where a README link goes on the site", () => {
  const from = (page: string) => (url: string) => rewriteUrl(url, contextFor(page))

  it("sends a same-README anchor to the page that includes its section", () => {
    expect(from("how-it-works.md")("#quick-start")).toBe("quickstart.md")
    expect(from("how-it-works.md")("#what-costs-money")).toBe("quickstart.md#what-costs-money")
    expect(from("guides/keep.md")("#what-costs-money")).toBe("../quickstart.md#what-costs-money")
  })

  it("keeps an anchor into the page being written as a fragment", () => {
    expect(from("quickstart.md")("#what-costs-money")).toBe("#what-costs-money")
  })

  it("prefers the page being written when several pages include the section", () => {
    // Listed second on purpose: the first includer in the list is the fallback, not the rule.
    const context = {
      ...contextFor("how-it-works.md"),
      includers: new Map([
        [
          "quick-start",
          [
            { page: "quickstart.md", anchor: undefined },
            { page: "how-it-works.md", anchor: undefined }
          ]
        ]
      ])
    }
    expect(rewriteUrl("#what-costs-money", context)).toBe("#what-costs-money")
    expect(rewriteUrl("#what-costs-money", { ...context, page: "index.md" })).toBe(
      "quickstart.md#what-costs-money"
    )
  })

  it("links the authored heading a section sits under, when it sits under one", () => {
    const context = {
      ...contextFor("quickstart.md"),
      includers: new Map([["why-tool", [{ page: "index.md", anchor: "why-it-exists" }]]])
    }
    expect(rewriteUrl("#why-tool", context)).toBe("index.md#why-it-exists")
    expect(rewriteUrl("#why-tool", { ...context, page: "index.md" })).toBe("#why-it-exists")
  })

  it("sends an anchor no page includes to the README on GitHub", () => {
    expect(from("quickstart.md")("#why-tool")).toBe(`${blob}/README.md#why-tool`)
    expect(from("quickstart.md")("#tool")).toBe(`${blob}/README.md#tool`)
  })

  it("refuses a link to a heading whose title repeats, naming the anchor, the page and the rule", () => {
    /*
     * GitHub numbers a repeated heading across the README, so `#examples-1` is right there. A site
     * page numbers per page: on the page that holds only the second section the heading is
     * `#examples`, and on a page that holds both in the other order `#examples-1` is the other
     * heading. Either anchor is refused, so neither a broken fragment nor a wrong one is written.
     */
    const twice = readmeOutline(
      "# t\n\n## Alpha\n\n### Examples\n\n## Beta\n\n### Examples\n\n## Gamma\n\n### Examples\n"
    )
    const context = {
      ...contextFor("alpha.md"),
      outline: twice,
      includers: new Map([
        ["alpha", [{ page: "alpha.md", anchor: undefined }]],
        ["beta", [{ page: "beta.md", anchor: undefined }]]
      ])
    }
    for (const anchor of ["#examples", "#examples-1"]) {
      expect(() => rewriteUrl(anchor, context), anchor).toThrow(
        new RegExp(
          `the link ${anchor} names one of the README headings titled "Examples"\\. GitHub numbers ` +
            "a repeated heading across the whole README and a site page numbers per page, so on " +
            "(alpha|beta)\\.md this anchor can name another heading"
        )
      )
    }
    // No page includes the third section, and on GitHub the numbered anchor is right.
    expect(rewriteUrl("#examples-2", context)).toBe(`${blob}/README.md#examples-2`)
    // A section's own anchor is not a repeat.
    expect(rewriteUrl("#beta", context)).toBe("beta.md")
  })

  it("refuses an anchor the README does not have", () => {
    expect(() => from("quickstart.md")("#gone")).toThrow(/#gone names no heading of README\.md/)
  })

  it("keeps a link into the published docs tree on the site, by its collection path", () => {
    expect(from("quickstart.md")("docs/reference/cli.md#run")).toBe("reference/cli.md#run")
    expect(from("guides/keep.md")("./docs/reference/cli.md")).toBe("../reference/cli.md")
    expect(from("quickstart.md")("docs/README.md")).toBe("README.md")
  })

  it("sends every other repository path to GitHub, a directory to its tree", () => {
    expect(from("quickstart.md")("LICENSE")).toBe(`${blob}/LICENSE`)
    expect(from("quickstart.md")("docs/CONTRACT.md#rules")).toBe(`${blob}/docs/CONTRACT.md#rules`)
    expect(from("quickstart.md")("scripts")).toBe(`${REPO_URL}/tree/${REPO_BRANCH}/scripts`)
  })

  it("refuses a path that names nothing, or that leaves the repository", () => {
    expect(() => from("quickstart.md")("MISSING.md")).toThrow(/names no file or directory/)
    expect(() => from("quickstart.md")("../elsewhere.md")).toThrow(/leaves the repository/)
  })

  it("turns an absolute link to this site into a link to the page", () => {
    const site = `${SITE_ORIGIN}${SITE_BASE}`
    expect(from("quickstart.md")(`${site}agents/`)).toBe("agents.md")
    expect(from("quickstart.md")(`${site}agents`)).toBe("agents.md")
    expect(from("quickstart.md")(`${site}reference/cli/#run`)).toBe("reference/cli.md#run")
    expect(from("guides/keep.md")(site)).toBe("../index.md")
    expect(from("quickstart.md")(site.replace(/\/$/, ""))).toBe("index.md")
    // A file the site serves that is not a page keeps a root-relative path.
    expect(from("quickstart.md")(`${site}llms.txt`)).toBe("/llms.txt")
  })

  it("leaves a link to anywhere else as written", () => {
    for (const url of ["https://docs.astral.sh/uv/", "mailto:a@b.example", "/absolute"]) {
      expect(from("quickstart.md")(url), url).toBeUndefined()
    }
    // Another project's Pages site shares the origin and is not this site.
    expect(from("quickstart.md")(`${SITE_ORIGIN}/other/`)).toBeUndefined()
  })
})

describe("a section's body on a site page", () => {
  const quickStart = expandSection("quick-start", contextFor("quickstart.md"))
  const architecture = expandSection("architecture", contextFor("how-it-works.md"))

  it("leaves out the section's own heading and nothing after the section's end", () => {
    expect(quickStart.startsWith("Install it, then see")).toBe(true)
    expect(quickStart).not.toContain("Quick start")
    expect(quickStart).not.toContain("Because.")
    expect(architecture.endsWith("```")).toBe(true)
  })

  it("moves subsections to one level under the page title", () => {
    expect(quickStart).toContain("\n## What costs money\n")
    expect(quickStart).toContain("\n### The fine print")
    expect(quickStart).not.toContain("#### ")
  })

  it("keeps subsections one level under an authored heading above the token", () => {
    const under = expandSection("quick-start", contextFor("index.md", 2))
    expect(under).toContain("\n### What costs money\n")
    expect(under).toContain("\n#### The fine print")
  })

  it("refuses a heading that would leave the levels a page has", () => {
    expect(() => expandSection("quick-start", contextFor("index.md", 5))).toThrow(
      /"The fine print" cannot move from level 4 to level 7/
    )
  })

  it("rewrites the links in prose and inside an alert", () => {
    expect(quickStart).toContain("[costs](#what-costs-money)")
    expect(quickStart).toContain(`[why](${blob}/README.md#why-tool)`)
    expect(quickStart).toContain("[the reference](reference/cli.md#run)")
    expect(architecture).toContain("[quick start](quickstart.md)")
    expect(architecture).toContain(`[license](${blob}/LICENSE)`)
  })

  it("turns each GitHub alert into the Starlight aside of its kind", () => {
    expect(quickStart).toContain(
      ":::tip\nEvery step is free. See [the reference](reference/cli.md#run).\n:::"
    )
    expect(quickStart).toContain(":::note\nThree commands spend.\n:::")
    expect(quickStart).toContain(":::caution\nText leaves the machine.\n:::")
    // The three alerts, and not the marker a fence quotes as an example.
    expect(quickStart.match(/^:::[a-z]+$/gm)).toEqual([":::tip", ":::note", ":::caution"])
    expect(quickStart).toContain("> A plain quotation stays one.")
  })

  it("writes no aside label, which the raw twin would escape", () => {
    expect(quickStart).not.toMatch(/^:::[a-z]+\[/m)
  })

  it("leaves a fence and a details block exactly as the README has them", () => {
    expect(quickStart).toContain("```bash\n## not a heading\n> [!NOTE]\n[not a link](LICENSE)\n```")
    expect(quickStart).toContain(
      "<details>\n<summary>Platforms</summary>\n\nLinux and macOS.\n\n</details>"
    )
  })

  it("captions a diagram from the nearest heading, and keeps a caption the README wrote", () => {
    expect(architecture).toContain("```mermaid Architecture\nflowchart LR\n  a --> b")
    expect(architecture).toContain("```mermaid Where each layer is written.\nflowchart LR\n  c")
    expect(architecture).toContain("```mermaid Where data lives\nflowchart LR\n  e --> f")
  })

  it("names the sections that exist when the one asked for does not", () => {
    expect(() => expandSection("quickstart", contextFor("quickstart.md"))).toThrow(
      /no `##` section with the anchor "quickstart"\. Its sections are: quick-start, why-tool, architecture\./
    )
  })
})

/** One section, `## S`, holding `body`, expanded on a page that includes nothing else. */
const expand = (body: string, rest = ""): string => {
  const source = `# t\n\n## S\n\n${body}\n${rest}`
  return expandSection("s", { ...contextFor("quickstart.md"), outline: readmeOutline(source) })
}

describe("every GitHub alert kind", () => {
  it.each([
    ["NOTE", "note"],
    ["TIP", "tip"],
    ["IMPORTANT", "note"],
    ["WARNING", "caution"],
    ["CAUTION", "danger"]
  ])("turns [!%s] into a %s aside", (kind, aside) => {
    expect(expand(`> [!${kind}]\n> Body.`)).toBe(`:::${aside}\nBody.\n:::`)
  })

  it("takes the marker in any case, as GitHub does", () => {
    expect(expand("> [!note]\n> Body.")).toBe(":::note\nBody.\n:::")
    expect(expand("> [!Caution]\n> Body.")).toBe(":::danger\nBody.\n:::")
  })

  it("converts an alert in a README with Windows line endings", () => {
    const source = "# t\r\n\r\n## S\r\n\r\n> [!WARNING]\r\n> Body.\r\n"
    expect(
      expandSection("s", { ...contextFor("quickstart.md"), outline: readmeOutline(source) })
    ).toBe(":::caution\nBody.\n:::")
  })
})

describe("a README-only span", () => {
  const START = "<!-- readme-only:start -->"
  const END = "<!-- readme-only:end -->"

  it("leaves whole blocks out, markers included, and keeps the blocks around them", () => {
    const body = [
      "Before.",
      "",
      START,
      "The full walkthrough is on the [documentation site](https://example.com/).",
      "",
      "![shot](docs/shot.png) and [a file that is gone](MISSING.md).",
      END,
      "",
      "After."
    ].join("\n")
    // What the span holds is neither rewritten nor checked: it never reaches the page.
    expect(expand(body)).toBe("Before.\n\nAfter.")
  })

  it("leaves a span out of the middle of a paragraph", () => {
    expect(expand(`Kept. ${START}See the site for more.${END} Also kept.`)).toBe(
      "Kept.  Also kept."
    )
  })

  it("leaves out a span that opens at the end of a line and runs to the end of the paragraph", () => {
    // The form the README uses. A start marker at the head of the second line would make that
    // line an HTML block on GitHub and PyPI, which show the link after it as written.
    const body = `Kept.${START}\nThe [walkthrough](https://example.com/)\nis on the site.${END}`
    expect(expand(`${body}\n\nAfter.`)).toBe("Kept.\n\nAfter.")
    expect(expand(body)).toBe("Kept.")
  })

  it("leaves out more than one span in a section", () => {
    const body = `One.\n\n${START}\nA.\n${END}\n\nTwo.\n\n${START}\nB.\n${END}\n\nThree.`
    expect(expand(body)).toBe("One.\n\nTwo.\n\nThree.")
  })

  it("reads a marker quoted in a fence or in inline code as text", () => {
    const body = `Write \`${START}\` to open one.\n\n\`\`\`html\n${START}\n\`\`\`\n\nTail.`
    expect(expand(body)).toBe(body)
  })

  it("sends a link to a heading inside a span to the README on GitHub", () => {
    const source = `# t\n\n## S\n\nSee [more](#on-github).\n\n${START}\n### On GitHub\n\nText.\n${END}\n`
    const context = {
      ...contextFor("s.md"),
      outline: readmeOutline(source),
      includers: new Map([["s", [{ page: "s.md", anchor: undefined }]]])
    }
    expect(expandSection("s", context)).toBe(`See [more](${blob}/README.md#on-github).`)
  })

  it("still refuses any other HTML comment", () => {
    expect(() => expand("<!-- a note to self -->")).toThrow(/HTML comment/)
    expect(() => expand("<!-- readme-only:strat -->\nText.\n<!-- readme-only:end -->")).toThrow(
      /readme-only:end marker with no readme-only:start/
    )
  })

  it("refuses a marker with no partner, or a span inside a span, naming the README line", () => {
    const outlineOf = (body: string) => () => readmeOutline(`# t\n\n## S\n\n${body}\n`)
    expect(outlineOf(`${START}\nText.`)).toThrow(
      /README\.md line 5: a readme-only:start marker with no readme-only:end after it/
    )
    expect(outlineOf(`Text.\n\n${END}`)).toThrow(
      /README\.md line 7: a readme-only:end marker with no readme-only:start before it/
    )
    expect(outlineOf(`${START}\nA.\n\n${START}\nB.\n${END}\n${END}`)).toThrow(
      /README\.md line 8: a readme-only:start marker inside the span that opens on line 5\. Spans do not nest/
    )
  })

  it("refuses a span that crosses a section heading", () => {
    expect(() => readmeOutline(`# t\n\n## S\n\n${START}\nA.\n\n## Next\n\nB.\n${END}\n`)).toThrow(
      /README\.md line 8: the heading "Next" is inside a README-only span/
    )
  })

  it("refuses a section that has nothing left for a page", () => {
    expect(() => expand(`${START}\nOnly for GitHub.\n${END}`)).toThrow(
      /the README section "s" has no text for a page/
    )
    expect(() => expand("")).toThrow(/the README section "s" has no text for a page/)
  })
})

describe("the link forms a README writes", () => {

  it("rewrites a destination in angle brackets, with a title, and under code text", () => {
    expect(expand("[a](<LICENSE>)")).toBe(`[a](<${blob}/LICENSE>)`)
    expect(expand('[a](LICENSE "The license")')).toBe(`[a](${blob}/LICENSE "The license")`)
    expect(expand("[`tool run`](docs/reference/cli.md#run)")).toBe(
      "[`tool run`](reference/cli.md#run)"
    )
  })

  it("rewrites a definition, and a reference that uses it stays", () => {
    expect(expand("See [the license][l].\n\n[l]: LICENSE")).toBe(
      `See [the license][l].\n\n[l]: ${blob}/LICENSE`
    )
  })

  it("writes an autolink to this site as a full link to the page", () => {
    const site = `${SITE_ORIGIN}${SITE_BASE}`
    expect(expand(`<${site}agents/>`)).toBe(`[${site}agents/](agents.md)`)
  })

  it("refuses what it cannot carry, naming the construct", () => {
    expect(() => expand("See [the license][l].", "\n## Other\n\n[l]: LICENSE\n")).toThrow(
      /\[l\] is defined outside the section/
    )
    expect(() => expand("![shot](docs/shot.png)")).toThrow(/which the site does not serve/)
    expect(() => expand("<!-- hidden -->")).toThrow(/HTML comment/)
    expect(() => expand("- item\n\n  > [!TIP]\n  > nested")).toThrow(/inside a list or a quotation/)
    expect(() => expand("A note.[^n]", "\n## Other\n\n[^n]: Elsewhere.\n")).toThrow(
      /the footnote \[\^n\] is defined outside the section/
    )
  })

  it("refuses raw HTML the page cannot carry, and takes the form it can", () => {
    // An unclosed void tag is not valid MDX, and a section is held to both syntaxes. A path inside
    // a tag is not a node this rewrites.
    expect(() => expand('<img src="https://example.com/a.png" width="10">')).toThrow(
      /the HTML tag <img> is not closed.*Write it as <img \.\.\. \/>/
    )
    expect(() => expand('Text <a href="docs/reference/cli.md">the reference</a>.')).toThrow(
      /an HTML tag links "docs\/reference\/cli\.md", which is not an absolute URL/
    )
    expect(() => expand('<img src="docs/shot.png" />')).toThrow(/an HTML tag links "docs\/shot\.png"/)
    const carried = '<img src="https://example.com/a.png" width="10" />'
    expect(expand(carried)).toBe(carried)
    expect(expand('See <a href="https://example.com/">the site</a>.')).toBe(
      'See <a href="https://example.com/">the site</a>.'
    )
  })
})

describe("an authored page's include tokens", () => {
  const page = [
    "---",
    "title: x",
    "---",
    "",
    "Intro.",
    "",
    `${SECTION_TOKEN} quick-start`,
    "",
    "## Who it is for",
    "",
    "Prose of the page's own.",
    "",
    `${SECTION_TOKEN} who-it-is-for`,
    "",
    "```text",
    `${SECTION_TOKEN} in-a-fence`,
    "```",
    "",
    `A sentence that quotes ${SECTION_TOKEN} mid-line.`,
    ""
  ].join("\n")

  it("finds each token that is a whole paragraph, with the heading it sits under", () => {
    expect(
      includeSites(page).map(({ slug, contextDepth, contextAnchor }) => ({
        slug,
        contextDepth,
        contextAnchor
      }))
    ).toEqual([
      { slug: "quick-start", contextDepth: 1, contextAnchor: undefined },
      { slug: "who-it-is-for", contextDepth: 2, contextAnchor: "who-it-is-for" }
    ])
  })

  it("tells a page that is only README sections from one with prose of its own", () => {
    const stub = `---\ntitle: x\n---\n\n${SECTION_TOKEN} quick-start\n\n${SECTION_TOKEN} architecture\n`
    expect(isIncludeOnly(stub)).toBe(true)
    expect(isIncludeOnly(page)).toBe(false)
    expect(isIncludeOnly("---\ntitle: x\n---\n\nProse.\n")).toBe(false)
  })
})

describe("the constants this script restates", () => {
  it("agree with the ones the build reads from src/lib/repo.ts", () => {
    expect(readmeSections.REPO_URL).toBe(REPO_URL)
    expect(readmeSections.SITE_URL).toBe(`${SITE_ORIGIN}${SITE_BASE}`)
  })
})

/* =================================================================================================
 * The script itself, run on a repository built here.
 * ================================================================================================= */

describe("scripts/authored-pages.mjs", () => {
  const script = join(siteRoot, "scripts", "authored-pages.mjs")

  /** A repository with a README, an authored directory and an empty content directory. */
  const repository = (pages: Readonly<Record<string, string>>): string => {
    const root = mkdtempSync(join(tmpdir(), "authored-pages-"))
    writeFileSync(join(root, "README.md"), README)
    writeFileSync(join(root, "LICENSE"), "")
    // No tree is synced into this repository, so the README's link into `docs/` goes to GitHub.
    mkdirSync(join(root, "docs", "reference"), { recursive: true })
    writeFileSync(join(root, "docs", "reference", "cli.md"), "# cli\n")
    mkdirSync(join(root, "site", "authored"), { recursive: true })
    const all = { "agents.md": "---\ntitle: For agents\n---\n\nGENERATED-READ-NEXT-TABLE\n", ...pages }
    for (const [name, body] of Object.entries(all)) {
      writeFileSync(join(root, "site", "authored", name), body)
    }
    return root
  }

  const run = (root: string): { status: number; stderr: string } => {
    try {
      execFileSync(
        process.execPath,
        [script, "--source", "site/authored", "--target", "site/content", "--readme", "README.md"],
        { cwd: root, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }
      )
      return { status: 0, stderr: "" }
    } catch (error) {
      const failed = error as { status?: number; stderr?: string }
      return { status: failed.status ?? -1, stderr: failed.stderr ?? "" }
    }
  }

  const stub = (title: string, body: string): string => `---\ntitle: ${title}\n---\n\n${body}\n`

  it("writes each section into its page and points the edit link at the text's source", () => {
    const root = repository({
      "quickstart.md": stub("Quick start", `${SECTION_TOKEN} quick-start`),
      "how-it-works.md": stub("How it works", `Hand-written.\n\n${SECTION_TOKEN} architecture`)
    })
    expect(run(root)).toEqual({ status: 0, stderr: "" })
    const written = (name: string): string =>
      readFileSync(join(root, "site", "content", name), "utf8")

    // Only README sections: the text to edit is the README.
    expect(written("quickstart.md")).toContain(`editUrl: ${REPO_URL}/edit/${REPO_BRANCH}/README.md\n`)
    expect(written("quickstart.md")).toContain("\n## What costs money\n")
    expect(written("quickstart.md")).not.toContain(SECTION_TOKEN)
    // Prose of its own, with or without a section: the page's source under `authored/`.
    expect(written("how-it-works.md")).toContain(
      `editUrl: ${REPO_URL}/edit/${REPO_BRANCH}/site/authored/how-it-works.md\n`
    )
    expect(written("how-it-works.md")).toContain("Hand-written.\n\nRead the [quick start](quickstart.md)")
    expect(written("agents.md")).toContain(
      `editUrl: ${REPO_URL}/edit/${REPO_BRANCH}/site/authored/agents.md\n`
    )
    // The manifest is what the sidebar and the llms.txt index are built from.
    const manifest = JSON.parse(written(".authored-sync.json")) as {
      pages: ReadonlyArray<{ path: string; title: string; route: string; twin: string }>
    }
    expect(manifest.pages.map((page) => page.path)).toEqual(readdirSync(join(root, "site", "authored")).sort())
    expect(manifest.pages.find((page) => page.path === "quickstart.md")).toMatchObject({
      title: "Quick start",
      route: "/quickstart/",
      twin: "/quickstart.md"
    })
  })

  it("removes the directory of a page that is gone, which an empty category would break the build on", () => {
    const root = repository({ "quickstart.md": stub("Quick start", "Hand-written.") })
    mkdirSync(join(root, "site", "authored", "guides"))
    writeFileSync(join(root, "site", "authored", "guides", "keep-history.md"), stub("Keep history", "Hand-written."))
    expect(run(root).status).toBe(0)
    expect(readdirSync(join(root, "site", "content", "guides"))).toEqual(["keep-history.md"])

    rmSync(join(root, "site", "authored", "guides"), { recursive: true })
    expect(run(root).status).toBe(0)
    expect(readdirSync(join(root, "site", "content")).sort()).toEqual(
      [".authored-sync.json", "agents.md", "quickstart.md"].sort()
    )
  })

  it("keeps an edit link the author wrote", () => {
    const root = repository({
      "quickstart.md": `---\ntitle: Quick start\neditUrl: false\n---\n\n${SECTION_TOKEN} quick-start\n`
    })
    expect(run(root).status).toBe(0)
    const written = readFileSync(join(root, "site", "content", "quickstart.md"), "utf8")
    expect(written).toContain("editUrl: false\n")
    expect(written).not.toContain("/edit/")
  })

  it("exits non-zero naming the page and the token when the section does not exist", () => {
    const root = repository({ "quickstart.md": stub("Quick start", `${SECTION_TOKEN} quickstart`) })
    const result = run(root)
    expect(result.status).not.toBe(0)
    expect(result.stderr).toContain(`quickstart.md: ${SECTION_TOKEN} quickstart:`)
    expect(result.stderr).toContain("Its sections are: quick-start, why-tool, architecture.")
  })

  it("exits non-zero naming the README line when a README-only marker has no partner", () => {
    const root = repository({ "quickstart.md": stub("Quick start", `${SECTION_TOKEN} quick-start`) })
    writeFileSync(join(root, "README.md"), `${README}\n<!-- readme-only:start -->\nNever closed.\n`)
    const result = run(root)
    expect(result.status).not.toBe(0)
    expect(result.stderr).toMatch(
      /README\.md line \d+: a readme-only:start marker with no readme-only:end after it/
    )
  })

  it("exits non-zero on a token that is not a paragraph of its own", () => {
    const root = repository({
      "quickstart.md": stub("Quick start", `See ${SECTION_TOKEN} quick-start for more.`)
    })
    const result = run(root)
    expect(result.status).not.toBe(0)
    expect(result.stderr).toContain(`quickstart.md still carries a ${SECTION_TOKEN} token`)
  })
})

/* =================================================================================================
 * Coverage: every section of the real README has a decision.
 * ================================================================================================= */

describe("the README's sections and the site", () => {
  const real = readmeOutline(readFileSync(join(repoRoot, "README.md"), "utf8"))
  const authored = join(siteRoot, "authored")

  const pagesUnder = (directory: string, prefix = ""): ReadonlyArray<string> =>
    readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
      if (entry.isDirectory()) return pagesUnder(join(directory, entry.name), `${prefix}${entry.name}/`)
      return entry.name.endsWith(".md") ? [`${prefix}${entry.name}`] : []
    })

  /** Section slug to the authored pages that include it. Derived, never listed. */
  const included = new Map<string, Array<string>>()
  for (const page of pagesUnder(authored)) {
    for (const site of includeSites(readFileSync(join(authored, page), "utf8"))) {
      included.set(site.slug, [...(included.get(site.slug) ?? []), page])
    }
  }

  it("has sections and includes, or every case here is vacuous", () => {
    expect(real.sections.length).toBeGreaterThan(0)
    expect(included.size).toBeGreaterThan(0)
  })

  it("gives every `##` section a page that includes it, or a reason it stays in the README", () => {
    /*
     * The rule that keeps the two from drifting apart by omission. A section added to the README
     * fails here until someone includes it from a page under `authored/`, or names it in
     * `README_ONLY_SECTIONS` with the reason. Neither set is written down in this file.
     */
    const undecided = real.sections
      .map((section) => section.slug)
      .filter((slug) => !included.has(slug) && !README_ONLY_SECTIONS.has(slug))
    expect(undecided).toEqual([])
  })

  it("includes no section the README does not have", () => {
    const slugs = new Set(real.sections.map((section) => section.slug))
    for (const [slug, pages] of included) {
      expect(slugs.has(slug), `${pages.join(", ")} includes "${slug}"`).toBe(true)
    }
  })

  it("keeps the README-only list to real sections that no page includes, each with a reason", () => {
    const slugs = new Set(real.sections.map((section) => section.slug))
    for (const [slug, reason] of README_ONLY_SECTIONS) {
      expect(slugs.has(slug), `"${slug}" is listed and is not a section of the README`).toBe(true)
      expect(included.has(slug), `"${slug}" is listed and ${included.get(slug)} includes it`).toBe(
        false
      )
      expect(reason.trim().length, `"${slug}" has no reason`).toBeGreaterThan(20)
    }
  })
})
