import { readFile, writeFile } from "node:fs/promises"
import { join } from "node:path"
import { fileURLToPath } from "node:url"

import type { AstroIntegration } from "astro"

/**
 * Says what `llms-small.txt` holds, in the two places `starlight-llms-txt` describes it.
 *
 * The plugin writes both descriptions as fixed text and has no option for either: the
 * "Documentation Sets" entry in `llms.txt` (`llms.txt.ts` in the package) reads "a compact
 * version of the documentation for atif-sql, with non-essential content removed", and the
 * `<SYSTEM>` line that opens the bundle (`llms-small.txt.ts`) reads "This is the abridged
 * developer documentation for atif-sql". Neither says which pages the bundle leaves out. Here
 * that matters: the bundle holds the pages for using atif-sql and none about how it is built,
 * so an agent that loads only this file and is not told would answer that the documentation
 * does not cover the architecture.
 *
 * So this runs at `astro:build:done` and replaces the two descriptions in the emitted files.
 * Each replacement has to find the plugin's line exactly where it is expected, and the build
 * fails when it does not: a plugin release that moves or rewords the line is then a red build,
 * not a bundle that describes itself with the plugin's sentence again.
 */

export interface LlmsDescriptionsOptions {
  /** The text after the "Abridged documentation" link in `llms.txt`, with no trailing period. */
  readonly smallEntry: string
  /** The text of the `<SYSTEM>` line that opens `llms-small.txt`. */
  readonly smallHead: string
}

/** The "Documentation Sets" entry for the small bundle: the link, then the plugin's description. */
const SMALL_ENTRY = /^(- \[Abridged documentation\]\([^)\n]+\)): [^\n]*$/gm

/** The line a bundle opens with. */
const HEAD = /^<SYSTEM>[^\n]*<\/SYSTEM>(?=\n)/

/** `llms.txt` with the small bundle's entry rewritten. Exported for the unit test. */
export const describeSmallEntry = (index: string, smallEntry: string): string => {
  const entries = index.match(SMALL_ENTRY)?.length ?? 0
  if (entries !== 1) {
    throw new Error(
      `llms.txt holds ${entries} "Abridged documentation" entries where one is expected: ` +
        "starlight-llms-txt writes its index differently than src/lib/llms-descriptions.ts reads it"
    )
  }
  return index.replace(SMALL_ENTRY, (_line, link: string) => `${link}: ${smallEntry}`)
}

/** `llms-small.txt` with its opening `<SYSTEM>` line rewritten. Exported for the unit test. */
export const describeSmallHead = (bundle: string, smallHead: string): string => {
  if (!HEAD.test(bundle)) {
    throw new Error(
      "llms-small.txt does not open with a <SYSTEM> line: starlight-llms-txt writes its bundles " +
        "differently than src/lib/llms-descriptions.ts reads them"
    )
  }
  return bundle.replace(HEAD, `<SYSTEM>${smallHead}</SYSTEM>`)
}

export const llmsDescriptions = (options: LlmsDescriptionsOptions): AstroIntegration => ({
  name: "docs:llms-descriptions",
  hooks: {
    "astro:build:done": async ({ dir, logger }) => {
      const out = fileURLToPath(dir)
      const index = join(out, "llms.txt")
      const small = join(out, "llms-small.txt")
      await writeFile(index, describeSmallEntry(await readFile(index, "utf8"), options.smallEntry))
      await writeFile(small, describeSmallHead(await readFile(small, "utf8"), options.smallHead))
      logger.info("described llms-small.txt in llms.txt and at the head of the bundle")
    }
  }
})
