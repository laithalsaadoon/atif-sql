import { existsSync, readdirSync, readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { describe, expect, it } from "vitest"

import * as readmeSections from "../scripts/readme-sections.mjs"
import { agentPage, productPages, unlistedPages } from "../src/lib/content-tree.js"
import { REPO_URL, SITE_BASE } from "../src/lib/repo.js"

/**
 * The product pages on the built site: where they sit in the sidebar and the llms bundles, where
 * their edit links go, and the lead paragraph the landing page shares with the README.
 *
 * Every case reads `dist/` or a committed file, and every list is derived: the product pages from
 * the manifest the authored sync wrote, the built pages from the build. A page added under
 * `authored/` is held to these rules once `PRODUCT_PAGES` in `src/lib/content-tree.ts` names it,
 * and the first case fails until it does.
 */

const siteRoot = dirname(dirname(fileURLToPath(import.meta.url)))
const repoRoot = dirname(siteRoot)
const dist = join(siteRoot, "dist")
const segment = SITE_BASE.endsWith("/") ? SITE_BASE : `${SITE_BASE}/`

const readDist = (relative: string): string => {
  const path = join(dist, relative)
  if (!existsSync(path)) throw new Error(`\`dist/${relative}\` is absent: build before running this suite`)
  return readFileSync(path, "utf8")
}

/** Every page the build emitted, as paths relative to `dist/`. */
const builtPages = (directory = dist, prefix = ""): ReadonlyArray<string> =>
  readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    if (entry.name.startsWith("_") || entry.name === "pagefind") return []
    if (entry.isDirectory()) return builtPages(join(directory, entry.name), `${prefix}${entry.name}/`)
    return entry.name === "index.html" ? [`${prefix}index.html`] : []
  })

const product = productPages(siteRoot)
const agents = agentPage(siteRoot)

/** The sidebar of one built page: every link in it, in order. */
const sidebarLinks = (html: string): ReadonlyArray<string> => {
  const start = html.indexOf('id="starlight__sidebar"')
  const nav = html.slice(start, html.indexOf("</nav>", start))
  return [...nav.matchAll(/<a href="([^"]+)"/g)].map((match) => match[1] ?? "")
}

describe("the product pages", () => {
  it("are every authored page but the agent page, so no page is left out of the navigation", () => {
    /*
     * A page under `authored/` that `PRODUCT_PAGES` does not name builds, gets a twin and an edit
     * link, and is in no sidebar group and on no line of `llms.txt`: published, and reachable
     * only by its URL. The cases below hold a listed page to the sidebar and to `llms.txt`, so
     * this is the one that fails for a page no list names.
     */
    expect(
      unlistedPages(siteRoot).map((page) => `site/authored/${page.path}`),
      "add each to PRODUCT_PAGES in src/lib/content-tree.ts, and to `promote` in astro.config.ts"
    ).toEqual([])
  })

  it("exist, or every case here is vacuous", () => {
    expect(product.length).toBeGreaterThan(1)
    expect(agents).toBeDefined()
  })

  it("open the sidebar of every page, in reading order, ahead of the generated tree", () => {
    const expected = product.map((page) => `${segment}${page.route.slice(1)}`)
    for (const page of builtPages()) {
      const links = sidebarLinks(readDist(page))
      const positions = expected.map((href) => links.indexOf(href))
      expect(positions.every((at) => at !== -1), `${page} lacks a product page`).toBe(true)
      expect(positions, `${page} lists the product pages out of order`).toEqual(
        [...positions].sort((left, right) => left - right)
      )
      // The landing page is the first link, and no tree page comes before the last product page.
      expect(links[0]).toBe(segment)
      const tree = links.indexOf(`${segment}readme/`)
      if (tree !== -1) expect(tree).toBeGreaterThan(Math.max(...positions))
    }
  })

  it("follow the agent page in `llms.txt`, each by its raw Markdown twin", () => {
    const listed = [...readDist("llms.txt").matchAll(/^- \[[^\]]+\]\(([^)]+)\)/gm)].map(
      (match) => new URL(match[1] ?? "").pathname
    )
    const expected = [agents, ...product].map((page) => `${segment}${page?.twin.slice(1)}`)
    expect(listed.slice(0, expected.length)).toEqual(expected)
    for (const twin of expected) {
      expect(existsSync(join(dist, twin.slice(segment.length))), `${twin} was not built`).toBe(true)
    }
  })

  it.each(["llms-full.txt", "llms-small.txt"])(
    "lead %s after the agent page, ahead of every generated page",
    (surface) => {
      /*
       * `promote` in `astro.config.ts` is a list of literals, and a page it does not name sorts by
       * id, between two pages of the generated tree. Each bundle writes a page as its title, a
       * blank line and its description, so that pair is what locates a page here.
       */
      const bundle = readDist(surface)
      const positions = [agents, ...product].map((page) =>
        bundle.indexOf(`# ${page?.title}\n\n> ${page?.description}`)
      )
      expect(positions.every((at) => at !== -1), `${surface} lacks a product page`).toBe(true)
      expect(positions).toEqual([...positions].sort((left, right) => left - right))
      // Every page of the generated tree opens with ccu's own H1, `# atif-sql · Title`.
      const firstTreePage = bundle.indexOf("\n# atif-sql · ")
      expect(firstTreePage).toBeGreaterThan(Math.max(...positions))
    }
  )
})

describe("the edit link", () => {
  const prefix = `${REPO_URL}/edit/${readmeSections.REPO_BRANCH}/`
  const editLinks = (html: string): ReadonlyArray<string> =>
    [...html.matchAll(/href="([^"]+)"/g)]
      .map((match) => match[1] ?? "")
      .filter((href) => href.startsWith(`${REPO_URL}/edit/`))

  it("names a file that exists in the repository, on every page that has one", () => {
    /*
     * Starlight's default names the page's path in the content collection, a copy git ignores and
     * GitHub answers with a 404. So a link is checked against the tree on disk: the file a reader
     * is sent to edit has to be a file.
     */
    const links = builtPages().flatMap((page) => editLinks(readDist(page)))
    expect(links.length).toBeGreaterThan(0)
    for (const href of links) {
      expect(href.startsWith(prefix), href).toBe(true)
      expect(existsSync(join(repoRoot, href.slice(prefix.length))), `${href} names no file`).toBe(
        true
      )
    }
  })

  it("is on every authored page, and sends a page of README sections to the README", () => {
    for (const page of [agents, ...product]) {
      if (page === undefined) continue
      const html = readDist(join(page.route.slice(1), "index.html"))
      // Stated here and not asked of the script: a page whose every line past the frontmatter is
      // an include token has no text of its own to edit.
      const body = readFileSync(join(siteRoot, "authored", page.path), "utf8")
        .replace(/^---\n[\s\S]*?\n---\n/, "")
        .split("\n")
        .filter((line) => line.trim() !== "")
      const onlySections =
        body.length > 0 &&
        body.every((line) => line.startsWith(`${readmeSections.SECTION_TOKEN} `))
      const expected = onlySections ? `${prefix}README.md` : `${prefix}site/authored/${page.path}`
      expect(editLinks(html), page.path).toEqual([expected])
    }
  })
})

describe("the landing page", () => {
  /** A whitespace-normalized paragraph: the README and the landing page wrap at different columns. */
  const flat = (text: string): string => text.replace(/\s+/g, " ").trim()

  /** The first paragraph that opens with bold text: the lead, past the title and the badges. */
  const leadOf = (markdown: string): string =>
    flat(markdown.split(/\n{2,}/).find((block) => block.startsWith("**")) ?? "")

  it("opens with the README's own lead paragraph", () => {
    // The lead is the canonical statement of what atif-sql is. It is not a `##` section, so the
    // landing page restates it, and this is what keeps the restatement from drifting.
    const readme = leadOf(readFileSync(join(repoRoot, "README.md"), "utf8"))
    const landing = leadOf(readFileSync(join(siteRoot, "authored", "index.md"), "utf8"))
    expect(readme.length).toBeGreaterThan(0)
    expect(landing).toBe(readme)
  })

  it("is the first product page, at the site root", () => {
    expect(product[0]?.route).toBe("/")
  })

  /*
   * The first screen repeats a little of the README's quick start by hand, so a newcomer sees how
   * to install before any link. Each fact it repeats is compared with the README here.
   */
  const readme = readFileSync(join(repoRoot, "README.md"), "utf8")
  const landing = readFileSync(join(siteRoot, "authored", "index.md"), "utf8")
  const quickStart = /\n## Quick start\n([\s\S]*?)\n## /.exec(readme)?.[1] ?? ""

  it("shows only commands the README's quick start runs, spelled the same", () => {
    const block = /```bash\n([\s\S]*?)\n```/.exec(landing)?.[1] ?? ""
    const commands = block.split("\n").map((line) => line.replace(/\s+#.*$/, "").trim())
    expect(commands.length).toBeGreaterThan(1)
    expect(quickStart.length).toBeGreaterThan(0)
    for (const command of commands) {
      expect(quickStart.includes(`\n   ${command}\n`), `\`${command}\` is not a quick start step`).toBe(
        true
      )
    }
  })

  it("asks for the Python version the README asks for", () => {
    const version = /Python (\d+\.\d+) or newer/
    expect(version.exec(landing)?.[1]).toBeDefined()
    expect(version.exec(landing)?.[1]).toBe(version.exec(quickStart)?.[1])
  })

  it("names every command the README lists under What costs money", () => {
    // The subsection runs to the next heading of its level or above: it closes the quick start.
    const table = /\n### What costs money\n([\s\S]*?)\n#{2,3} /.exec(readme)?.[1] ?? ""
    const paid = [...table.matchAll(/^\| `atif-sql (\w+)` \|/gm)].map((match) => match[1] ?? "")
    expect(paid.length).toBeGreaterThan(0)
    const costs = landing.split(/\n{2,}/).find((block) => block.includes("#what-costs-money")) ?? ""
    for (const command of paid) {
      expect(costs.includes(`\`${command}\``), `the landing page does not name \`${command}\``).toBe(
        true
      )
    }
  })
})
