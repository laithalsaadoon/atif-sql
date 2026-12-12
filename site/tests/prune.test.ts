import { existsSync, mkdirSync, mkdtempSync, readdirSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"
import { describe, expect, it } from "vitest"

import * as prune from "../scripts/prune.mjs"

/**
 * The prune `scripts/sync-ccu.mjs` and `scripts/authored-pages.mjs` share, on a directory built
 * here.
 *
 * A stale file is half of what a removed page leaves in the content collection. The other half is
 * its directory: `src/lib/content-tree.ts` reads an existing category directory as a category
 * with pages, and Starlight throws on an `autogenerate` directory that holds none.
 */

const pruneStale = prune.pruneStale as (target: string, stale: ReadonlyArray<string>) => void

/** A target directory holding `files`, each a slash-separated path relative to it. */
const targetWith = (files: ReadonlyArray<string>): string => {
  const target = mkdtempSync(join(tmpdir(), "prune-"))
  for (const file of files) {
    mkdirSync(dirname(join(target, file)), { recursive: true })
    writeFileSync(join(target, file), "page\n")
  }
  return target
}

describe("the sync scripts' prune", () => {
  it("removes a stale file and every directory that leaves empty", () => {
    const target = targetWith(["guides/deep/one.md", "guides/deep/two.md", "index.md"])
    pruneStale(target, ["guides/deep/one.md", "guides/deep/two.md"])
    expect(existsSync(join(target, "guides"))).toBe(false)
    expect(readdirSync(target)).toEqual(["index.md"])
  })

  it("keeps a directory that still holds a page, and the directories above it", () => {
    const target = targetWith(["insights/old.md", "insights/kept.md", "diagrams/behavioral/old.md", "diagrams/structural/kept.md"])
    pruneStale(target, ["insights/old.md", "diagrams/behavioral/old.md"])
    expect(readdirSync(join(target, "insights"))).toEqual(["kept.md"])
    expect(readdirSync(join(target, "diagrams"))).toEqual(["structural"])
  })

  it("keeps the target itself when every file in it was stale", () => {
    const target = targetWith(["only.md"])
    pruneStale(target, ["only.md"])
    expect(existsSync(target)).toBe(true)
    expect(readdirSync(target)).toEqual([])
  })

  it("passes over a stale path that is already gone", () => {
    const target = targetWith(["kept.md"])
    pruneStale(target, ["gone/never-written.md"])
    expect(readdirSync(target)).toEqual(["kept.md"])
  })
})
