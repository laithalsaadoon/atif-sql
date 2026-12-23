import { describe, expect, it } from "vitest"

import { unpadTables } from "../src/lib/llms-tables.js"

/**
 * The rewrite `src/lib/llms-tables.ts` makes to the llms bundles, on text built here.
 *
 * It may remove padding and nothing else: a cell's text, a delimiter's alignment, a line of a
 * fenced code block and every line outside a table have to come back as they went in.
 */

const PADDED = [
  "Before the table.",
  "",
  "| Column     | Type                                    |",
  "| :--------- | --------------------------------------: |",
  "| `id`       | `VARCHAR`                               |",
  "| `payload`  | `STRUCT(a VARCHAR, b BIGINT, c DOUBLE)` |",
  "| `a \\| b`   | two  spaces inside                      |",
  "",
  "After the table.",
  ""
].join("\n")

describe("the table rewrite of the llms bundles", () => {
  it("trims every cell to its text and keeps the alignment of the delimiter row", () => {
    expect(unpadTables(PADDED)).toBe(
      [
        "Before the table.",
        "",
        "| Column | Type |",
        "| :--- | ---: |",
        "| `id` | `VARCHAR` |",
        "| `payload` | `STRUCT(a VARCHAR, b BIGINT, c DOUBLE)` |",
        "| `a \\| b` | two  spaces inside |",
        "",
        "After the table.",
        ""
      ].join("\n")
    )
  })

  it("is shorter by the padding and by nothing else", () => {
    const squeezed = (text: string): string => text.replace(/[ -]+/g, "")
    expect(squeezed(unpadTables(PADDED))).toBe(squeezed(PADDED))
    expect(unpadTables(PADDED).length).toBeLessThan(PADDED.length)
  })

  it("leaves a table a code block prints as it was printed", () => {
    const fenced = [
      "```text",
      "| session    | steps |",
      "| ---------- | ----- |",
      "| 3f6c1a52   | 9     |",
      "```",
      "",
      "~~~~",
      "| a   | b   |",
      "| --- | --- |",
      "```",
      "| still   | inside |",
      "| ------- | ------ |",
      "~~~~",
      ""
    ].join("\n")
    expect(unpadTables(fenced)).toBe(fenced)
  })

  it("leaves a line that starts with a pipe and heads no table", () => {
    const text = ["| not a table   |", "", "| nor   | this |", "plain text", ""].join("\n")
    expect(unpadTables(text)).toBe(text)
  })

  it("changes nothing the second time", () => {
    const once = unpadTables(PADDED)
    expect(unpadTables(once)).toBe(once)
  })

  it("keeps the indent of a table inside a list item", () => {
    const nested = ["- item", "", "  | a    | b |", "  | ---- | - |", "  | long | c |", ""].join("\n")
    expect(unpadTables(nested)).toBe(
      ["- item", "", "  | a | b |", "  | --- | --- |", "  | long | c |", ""].join("\n")
    )
  })
})
