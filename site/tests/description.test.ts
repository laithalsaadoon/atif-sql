import { existsSync, readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { describe, expect, it } from "vitest"

import { SITE_DESCRIPTION } from "../src/lib/repo.js"

/**
 * The one sentence that describes atif-sql, held equal in the three places that state it.
 *
 * `SITE_DESCRIPTION` is the site's: the `llms.txt` summary, the meta description of every synced
 * page and the JSON-LD site node. The landing page states its own in frontmatter, because an
 * authored page's description comes from its file, and the root `pyproject.toml` states the
 * summary PyPI shows, which the `atif-cli` member's manifest repeats. Hand-written copies of one
 * sentence drift apart unless something compares them.
 */

const siteRoot = dirname(dirname(fileURLToPath(import.meta.url)))
const repoRoot = dirname(siteRoot)

/** A single-line scalar from a TOML table or a YAML frontmatter block, quotes removed. */
const scalar = (text: string, pattern: RegExp): string | undefined =>
  pattern.exec(text)?.[1]?.replace(/^"(.*)"$/, "$1")

describe("the one-line description", () => {
  it("is the same sentence on the site, on the landing page and on PyPI", () => {
    for (const manifest of ["pyproject.toml", "packages/atif-cli/pyproject.toml"]) {
      const pyproject = readFileSync(join(repoRoot, manifest), "utf8")
      expect(scalar(pyproject, /^description = (.+)$/m), manifest).toBe(SITE_DESCRIPTION)
    }
    const landing = readFileSync(join(siteRoot, "authored", "index.md"), "utf8")
    expect(scalar(landing, /^description: (.+)$/m)).toBe(SITE_DESCRIPTION)
  })

  it("is the summary `llms.txt` opens with", () => {
    const path = join(siteRoot, "dist", "llms.txt")
    if (!existsSync(path)) throw new Error("`dist/llms.txt` is absent: build before running this suite")
    expect(readFileSync(path, "utf8")).toContain(`> ${SITE_DESCRIPTION}`)
  })

  it("names both agents atif-sql reads", () => {
    expect(SITE_DESCRIPTION).toContain("Claude Code")
    expect(SITE_DESCRIPTION).toContain("Codex")
  })
})
