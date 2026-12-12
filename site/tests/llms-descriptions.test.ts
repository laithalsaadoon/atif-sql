import { describe, expect, it } from "vitest"

import { describeSmallEntry, describeSmallHead } from "../src/lib/llms-descriptions.js"

/**
 * The two rewrites `src/lib/llms-descriptions.ts` makes, on text built here.
 *
 * Both replace a sentence `starlight-llms-txt` writes, so both have to fail when the plugin's
 * output is not what they expect. A rewrite that silently matched nothing would ship the
 * plugin's own description of the small bundle from a green build.
 */

const INDEX = [
  "# atif-sql",
  "",
  "## Documentation Sets",
  "",
  "- [Abridged documentation](https://example.com/base/llms-small.txt): a compact version of the documentation for atif-sql, with non-essential content removed",
  "- [Complete documentation](https://example.com/base/llms-full.txt): the full documentation for atif-sql",
  ""
].join("\n")

describe("the description of the small bundle", () => {
  it("replaces the plugin's text after the link in llms.txt, and nothing else", () => {
    const written = describeSmallEntry(INDEX, "the pages for using it")
    expect(written).toContain(
      "- [Abridged documentation](https://example.com/base/llms-small.txt): the pages for using it\n"
    )
    expect(written).not.toContain("non-essential")
    expect(written).toContain("- [Complete documentation](https://example.com/base/llms-full.txt): the full")
    expect(written.split("\n").length).toBe(INDEX.split("\n").length)
  })

  it("fails when llms.txt has no entry for the small bundle, or more than one", () => {
    expect(() => describeSmallEntry("# atif-sql\n\n- [Complete documentation](x): y\n", "z")).toThrow(
      /holds 0 "Abridged documentation" entries/
    )
    const twice = `${INDEX}- [Abridged documentation](https://example.com/again): again\n`
    expect(() => describeSmallEntry(twice, "z")).toThrow(/holds 2 "Abridged documentation" entries/)
  })

  it("replaces the line the bundle opens with, and leaves the pages alone", () => {
    const bundle = "<SYSTEM>This is the abridged developer documentation for atif-sql</SYSTEM>\n\n# For agents\n\n<SYSTEM>in a page</SYSTEM>\n"
    expect(describeSmallHead(bundle, "What it holds.")).toBe(
      "<SYSTEM>What it holds.</SYSTEM>\n\n# For agents\n\n<SYSTEM>in a page</SYSTEM>\n"
    )
  })

  it("fails when the bundle does not open with a <SYSTEM> line", () => {
    expect(() => describeSmallHead("# For agents\n\n<SYSTEM>later</SYSTEM>\n", "z")).toThrow(
      /does not open with a <SYSTEM> line/
    )
  })
})
