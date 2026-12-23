import { readFile, writeFile } from "node:fs/promises"
import { join } from "node:path"
import { fileURLToPath } from "node:url"

import type { AstroIntegration } from "astro"

/**
 * Takes the alignment padding out of every table in the two llms bundles.
 *
 * `starlight-llms-txt` turns each rendered page back into Markdown with `remark-gfm` at its
 * defaults, and the default pads every cell of a table to the width of the widest cell in its
 * column, delimiter row included. That is for a person reading the source in a fixed-width font.
 * A bundle is read by a program, and the padding is most of what a wide table costs there: one
 * cell of 300 characters adds about 300 spaces to every other row of its table. The plugin has
 * no option for it, so this runs at `astro:build:done` and rewrites the emitted files.
 *
 * Only padding goes. A cell keeps its text, a delimiter cell keeps its alignment colons, and a
 * line inside a fenced code block is never read as a table row, so a terminal table an example
 * prints stays as it was printed. Both bundles get the same rewrite, so a page still reads in
 * `llms-small.txt` exactly as it does in `llms-full.txt`.
 */

/** The bundles the rewrite applies to, relative to the build output. */
export const TABLE_BUNDLES = ["llms-full.txt", "llms-small.txt"] as const

const FENCE = /^\s*(`{3,}|~{3,})/
const ROW = /^(\s*)\|(.*)\|\s*$/
const DELIMITER_CELL = /^:?-+:?$/
/** A cell boundary: a pipe that no backslash escapes. */
const UNESCAPED_PIPE = /(?<!\\)\|/

const cellsOf = (line: string): { indent: string; cells: string[] } | undefined => {
  const row = ROW.exec(line)
  if (row === null) return undefined
  const [, indent = "", body = ""] = row
  return { indent, cells: body.split(UNESCAPED_PIPE).map((cell) => cell.trim()) }
}

const isDelimiterRow = (line: string | undefined): boolean => {
  if (line === undefined) return false
  const row = cellsOf(line)
  return row !== undefined && row.cells.every((cell) => DELIMITER_CELL.test(cell))
}

const delimiterCell = (cell: string): string =>
  `${cell.startsWith(":") ? ":" : ""}---${cell.endsWith(":") ? ":" : ""}`

/** `markdown` with every table's cells trimmed to their text. Exported for the unit test. */
export const unpadTables = (markdown: string): string => {
  const lines = markdown.split("\n")
  const out: string[] = []
  let fence: string | undefined
  let index = 0
  while (index < lines.length) {
    const line = lines[index] ?? ""
    const marker = FENCE.exec(line)?.[1]
    if (marker !== undefined) {
      if (fence === undefined) fence = marker
      else if (marker.startsWith(fence)) fence = undefined
      out.push(line)
      index += 1
      continue
    }
    if (fence !== undefined || cellsOf(line) === undefined || !isDelimiterRow(lines[index + 1])) {
      out.push(line)
      index += 1
      continue
    }
    // A header row followed by a delimiter row: a table, up to the first line that is not a row.
    let rowIndex = index
    while (rowIndex < lines.length) {
      const row = cellsOf(lines[rowIndex] ?? "")
      if (row === undefined) break
      const cells = rowIndex === index + 1 ? row.cells.map(delimiterCell) : row.cells
      out.push(`${row.indent}| ${cells.join(" | ")} |`)
      rowIndex += 1
    }
    index = rowIndex
  }
  return out.join("\n")
}

export const llmsTables = (): AstroIntegration => ({
  name: "docs:llms-tables",
  hooks: {
    "astro:build:done": async ({ dir, logger }) => {
      const out = fileURLToPath(dir)
      let saved = 0
      for (const name of TABLE_BUNDLES) {
        const path = join(out, name)
        const before = await readFile(path, "utf8")
        const after = unpadTables(before)
        saved += Buffer.byteLength(before) - Buffer.byteLength(after)
        await writeFile(path, after)
      }
      logger.info(`took ${saved} bytes of table padding out of ${TABLE_BUNDLES.join(" and ")}`)
    }
  }
})
