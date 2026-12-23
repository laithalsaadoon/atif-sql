import { existsSync, readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { describe, expect, it } from "vitest"

import { agentPage, inSmallBundle, productPages, treeIndex } from "../src/lib/content-tree.js"
import { TABLE_BUNDLES, unpadTables } from "../src/lib/llms-tables.js"
import { pageSlug, twinOf } from "../src/lib/markdown-links.js"
import { SITE_BASE, SITE_ORIGIN } from "../src/lib/repo.js"

/**
 * The llms.txt trio on the built site: what `llms-small.txt` holds, how large it is, how it is
 * described, and whether `llms.txt` names every page.
 *
 * `llms-small.txt` is for an agent that loads one file to use atif-sql. It is small by holding
 * fewer pages, never less of a page: the authored pages and the reference a user needs, each as
 * `llms-full.txt` holds it, and no page about how the tool is built. The page list is derived
 * from the two sync manifests, so a page added to the site is held to these rules by the build
 * it first appears in.
 */

const siteRoot = dirname(dirname(fileURLToPath(import.meta.url)))
const dist = join(siteRoot, "dist")
const base = SITE_BASE.replace(/\/$/, "")

/**
 * The ceiling on `llms-small.txt`, in bytes.
 *
 * The bundle holds the eight authored pages and three reference pages (the CLI, configuration,
 * views and macros). It measured 389,692 bytes on 2026-12-12 under a ceiling of 490,000, and
 * 507,180 bytes on 2026-12-13, once the same pages described the local embedding provider and
 * ranked search with its text index: no page was added. It measured 554,820 bytes at the commit
 * before the README was rewritten around the log (2026-12-15), under a ceiling of 560,000, and
 * 574,063 after it, once the landing page carried the worked story and finding, the questions
 * page the six worked questions, and the guide its list of when to look: again no page was
 * added. It measured 578,030 bytes on 2026-12-16, once the README's example gained a session a
 * person steered and the guide said what a missing story or finding can mean.
 * The ceiling is one percent above the 574,063 measurement, not a tenth: each earlier ceiling
 * restored a tenth of headroom, so the ceiling followed the bundle instead of holding it. What it
 * protects is the one file an agent loads whole, about 140,000 tokens at this size. A page added
 * to the site lands in the bundle unless `src/lib/llms-patterns.json` leaves it out, and without
 * a ceiling that file grows unseen. When this fails, shorten what tipped it, or decide whether a
 * page belongs in the bundle, before raising the number.
 *
 * It measured 463,714 bytes on 2026-12-23, with the CLI reference describing `ingest` and the
 * views reference the five views of the ATIF v2 spine: no page was added, and the ceiling did not
 * move. What moved is the padding. The bundle's tables were padded to their widest cells, which
 * was 131,136 of the bytes that build would otherwise have had, and `src/lib/llms-tables.ts` now
 * takes the padding out of both bundles. The first build with the spine views measured 760,857
 * bytes, because one column type is 3,479 characters long and padded every row of its table to
 * that width; the views reference prints a long nested type by its outer shape as well
 * (`scripts/docs_views_reference.py`).
 */
const SMALL_BUNDLE_MAX_BYTES = 580_000

const readDist = (relative: string): string => {
  const path = join(dist, relative)
  if (!existsSync(path)) throw new Error(`\`dist/${relative}\` is absent: build before running this suite`)
  return readFileSync(path, "utf8")
}

interface Page {
  readonly id: string
  readonly title: string
  /** The raw Markdown twin under the base. */
  readonly twin: string
}

const asPages = (listed: ReadonlyArray<{ readonly title: string; readonly path: string }>): ReadonlyArray<Page> =>
  listed.flatMap(({ title, path }) => {
    const slug = pageSlug(path)
    if (slug === undefined) return []
    return [{ id: slug === "" ? "index" : slug, title, twin: twinOf(base, slug) }]
  })

/** The pages of the docs tree, and every published page: the authored ones, then the tree's. */
const treePages = asPages(treeIndex(siteRoot).flatMap((group) => group.pages))
const pages: ReadonlyArray<Page> = [
  ...asPages(
    [agentPage(siteRoot), ...productPages(siteRoot)].flatMap((page) =>
      page === undefined ? [] : [{ title: page.title, path: page.path }]
    )
  ),
  ...treePages
]

/**
 * Each page's text in a bundle, keyed by page id. Both bundles write a page as a line holding
 * `# ` and its title, then its description and body, so that line is where a page starts and the
 * next page's is where it ends.
 */
const pagesIn = (bundle: string): ReadonlyMap<string, string> => {
  const starts = pages
    .flatMap(({ id, title }) => {
      const heading = `# ${title}\n`
      const at = bundle.startsWith(heading) ? 0 : bundle.indexOf(`\n${heading}`)
      return at === -1 ? [] : [{ id, at }]
    })
    .sort((left, right) => left.at - right.at)
  return new Map(
    starts.map(({ id, at }, index) => [id, bundle.slice(at, starts[index + 1]?.at).trim()])
  )
}

describe("the llms bundles", () => {
  const full = pagesIn(readDist("llms-full.txt"))
  const small = pagesIn(readDist("llms-small.txt"))

  it("have pages to hold, or every case here is vacuous", () => {
    expect(pages.length).toBeGreaterThan(1)
    expect(pages.some(({ id }) => inSmallBundle(id))).toBe(true)
    expect(pages.some(({ id }) => !inSmallBundle(id))).toBe(true)
  })

  it("hold every published page in llms-full.txt", () => {
    expect(pages.filter(({ id }) => !full.has(id)).map(({ id }) => id)).toEqual([])
  })

  it("hold the authored pages and the user's reference in llms-small.txt, and no page about how the tool is built", () => {
    const held = pages.filter(({ id }) => small.has(id)).map(({ id }) => id)
    expect(held).toEqual(pages.filter(({ id }) => inSmallBundle(id)).map(({ id }) => id))
    // The split is by what a page is for: every authored page stays.
    for (const authored of [agentPage(siteRoot), ...productPages(siteRoot)]) {
      const slug = authored === undefined ? undefined : pageSlug(authored.path)
      expect(slug === undefined ? false : small.has(slug === "" ? "index" : slug), authored?.path).toBe(true)
    }
    // Of the docs tree, only reference pages stay, and the CLI reference is one of them.
    const tree = new Set(treePages.map(({ id }) => id))
    expect(held.filter((id) => tree.has(id) && !id.startsWith("reference/"))).toEqual([])
    expect(held).toContain("reference/cli")
  })

  it("write a page into llms-small.txt exactly as llms-full.txt holds it", () => {
    /*
     * With `starlight-llms-txt`'s defaults the small bundle drops every `<details>` body, tip and
     * note and runs a page's Markdown onto one line. A page that is in the bundle is whole.
     */
    for (const [id, text] of small) {
      expect(text === full.get(id), `llms-small.txt holds a different text for ${id}`).toBe(true)
    }
  })

  it(`keep llms-small.txt under ${SMALL_BUNDLE_MAX_BYTES} bytes`, () => {
    const bytes = Buffer.byteLength(readDist("llms-small.txt"))
    expect(bytes).toBeLessThanOrEqual(SMALL_BUNDLE_MAX_BYTES)
    // Smaller than the complete bundle by more than a rounding error, or the name is wrong.
    expect(bytes).toBeLessThan(Buffer.byteLength(readDist("llms-full.txt")) / 2)
  })

  it("carry no table padded to its widest cells", () => {
    // The rewrite changes nothing the second time, so a bundle it would still change was not
    // rewritten: the integration is missing, or the plugin writes a file it does not know.
    for (const name of TABLE_BUNDLES) {
      const bundle = readDist(name)
      expect(unpadTables(bundle) === bundle, `${name} holds a padded table`).toBe(true)
    }
  })
})

describe("the description of llms-small.txt", () => {
  /*
   * `starlight-llms-txt` describes the bundle as the documentation "with non-essential content
   * removed", which names no page. `src/lib/llms-descriptions.ts` replaces that text in the two
   * places it is written. An agent that loads only the bundle reads the second one first.
   */
  const entry = /^- \[Abridged documentation\]\([^)]+\): (.*)$/m.exec(readDist("llms.txt"))?.[1] ?? ""
  const head = /^<SYSTEM>(.*)<\/SYSTEM>\n/.exec(readDist("llms-small.txt"))?.[1] ?? ""
  const reference = treePages.filter(({ id }) => id.startsWith("reference/"))

  it.each([
    ["the entry in llms.txt", entry],
    ["the line the bundle opens with", head]
  ])("names the reference pages the bundle holds and no other, in %s", (_where, text) => {
    expect(text).not.toBe("")
    expect(text).not.toContain("non-essential")
    for (const { id, title } of reference) {
      expect(text.includes(title), `${title} (${id})`).toBe(inSmallBundle(id))
    }
    expect(text).toContain("no page about how atif-sql is built")
  })

  it("says where the rest is, at the head of the bundle", () => {
    expect(head).toContain(`${SITE_ORIGIN}${base}/llms-full.txt`)
    expect(head).toContain(`${SITE_ORIGIN}${base}/llms.txt`)
  })
})

describe("llms.txt", () => {
  it("names every published page by its raw Markdown twin, so one page can be fetched alone", () => {
    const listed = new Set(
      [...readDist("llms.txt").matchAll(/\]\((https?:[^)]+)\)/g)].map((match) => match[1] ?? "")
    )
    const missing = pages.map(({ twin }) => `${SITE_ORIGIN}${twin}`).filter((url) => !listed.has(url))
    expect(missing).toEqual([])
    for (const { twin } of pages) {
      expect(existsSync(join(dist, twin.slice(base.length + 1))), `${twin} was not built`).toBe(true)
    }
  })
})
