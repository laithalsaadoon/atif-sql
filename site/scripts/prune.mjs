/**
 * The prune both sync scripts run: delete the files a script wrote on an earlier run and no
 * longer writes, then every directory that left empty.
 *
 * The directory matters as much as the file. `src/lib/content-tree.ts` reads a category as
 * present when its directory exists, and Starlight throws on an `autogenerate` directory with no
 * files, so a renamed or removed directory left behind empty fails the next build over a page
 * that is gone.
 */

import { readdirSync, rmdirSync, rmSync } from "node:fs"
import { join, posix } from "node:path"

/**
 * Removes each of `stale`, slash-separated paths relative to `target`, and then each directory
 * above one of them that holds nothing. `target` itself stays, and so does a directory that
 * still holds a file, whoever wrote it.
 */
export const pruneStale = (target, stale) => {
  for (const path of stale) rmSync(join(target, path), { force: true })
  const directories = new Set()
  for (const path of stale) {
    for (let directory = posix.dirname(path); directory !== "."; directory = posix.dirname(directory)) {
      directories.add(directory)
    }
  }
  // Longest first: a directory is judged after the directories inside it are gone.
  for (const directory of [...directories].sort((left, right) => right.length - left.length)) {
    const path = join(target, directory)
    try {
      if (readdirSync(path).length === 0) rmdirSync(path)
    } catch {
      // Already absent, which is the state the prune is after.
    }
  }
}
