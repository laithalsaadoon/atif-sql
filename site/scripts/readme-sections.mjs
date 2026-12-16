/**
 * README sections as site content: an authored page names a `##` section of the repository's
 * `README.md`, and `authored-pages.mjs` writes that section's body into the page's copy in the
 * content collection.
 *
 * ## Why the site includes the README instead of restating it
 *
 * The README is the product page GitHub and PyPI show, and the site's product pages say the same
 * things. Two copies of one text drift, and nothing reports it. So the README holds the text once
 * and an authored page carries a token where a section belongs:
 *
 *     GENERATED-README-SECTION quick-start
 *
 * The token sits alone in its own paragraph, and the name after it is the section's GitHub anchor.
 * A page can carry several tokens, in any order, between paragraphs of its own.
 *
 * ## What an expansion changes, and why each change is needed
 *
 * The body is copied from the README's bytes, then edited where a README and a site page differ:
 *
 * - **Heading levels.** The section's own `##` heading is left out: the page title, or the
 *   authored heading above the token, already names it. Its subsections move to one level below
 *   that title or heading, so the page keeps one outline.
 * - **Links.** A README link is written for GitHub. `rewriteUrl` documents where each kind goes.
 * - **Alerts.** GitHub renders `> [!TIP]` as a callout and Starlight renders it as a quotation
 *   that starts with the literal marker, so each alert becomes the Starlight aside of its kind.
 * - **Diagram captions.** A caption is the only part of a diagram that reaches the llms bundles
 *   (`src/lib/mermaid-integration.ts`), and GitHub draws a Mermaid fence only when the word after
 *   the fence is `mermaid` alone. A fence with no caption takes the text of the nearest heading
 *   above it.
 *
 * - **README-only spans.** Text between `<!-- readme-only:start -->` and
 *   `<!-- readme-only:end -->` is left out of every expansion, markers included. GitHub and PyPI
 *   hide an HTML comment, so the README can say "the full walkthrough is on the documentation
 *   site" to a reader there, and the sentence does not appear on the page it points to. A span
 *   sits inside one section, around whole blocks or inside a paragraph, and spans do not nest.
 *   A marker that begins a line stands alone on it, because to GitHub and PyPI a line that
 *   begins with `<!--` is an HTML block, and they show the rest of it as written. Inside a
 *   paragraph, a span opens at the end of a line.
 *   `packages/atif-cli/tests/test_markdown_renders.py` fails on a marker line that carries text.
 *
 * Everything else, a `<details>` block included, passes through as written.
 *
 * ## The parser
 *
 * `satteri` is the processor that renders every page of the site (`astro.config.ts`), so the tree
 * read here is the tree the build reads. Each edit is a splice at a node's source offsets, and the
 * text between edits is never re-serialized: a table, a fence or a list reaches the page exactly
 * as the README has it.
 *
 * Every failure throws an `Error` whose message names what to fix. `authored-pages.mjs` adds the
 * page and exits non-zero, so a section that was renamed, a link to a file that is gone, or a
 * construct this cannot carry stops the build instead of shipping a page with a hole in it.
 */

import { posix } from "node:path"

import { markdownToMdast } from "satteri"

/** The token an authored page carries, followed by one section's GitHub anchor. */
export const SECTION_TOKEN = "GENERATED-README-SECTION"

/**
 * Repository web root, the deployed site's root, and the branch the site is built from.
 *
 * `src/lib/repo.ts` holds the first two for the build. This file runs under plain `node` before
 * the build and cannot import TypeScript, so it states them again, and
 * `tests/readme-sections.test.ts` fails when the two files disagree.
 */
export const REPO_URL = "https://github.com/laithalsaadoon/atif-sql"
export const SITE_URL = "https://laithalsaadoon.github.io/atif-sql/"
export const REPO_BRANCH = "main"

/**
 * The README sections no site page includes, each with the reason.
 *
 * `tests/readme-sections.test.ts` requires every `##` section of the README to be included by an
 * authored page or named here, so a section added to the README fails the gate until someone
 * decides where it goes. An entry is a decision, and its reason is what a reviewer checks.
 */
export const README_ONLY_SECTIONS = new Map([
  [
    "what-you-can-do",
    "A table of goals and commands for a reader on GitHub or PyPI. The site's " +
      "`authored/what-you-can-do.md` is the complete list, grouped by job, with a row for every " +
      "command: `packages/atif-cli/tests/test_task_page.py` holds it to the commands the CLI " +
      "registers."
  ],
  [
    "why-keep-the-whole-log",
    "Three reasons in short, each with its source link, for a reader on GitHub or PyPI. The " +
      "site's `authored/why.md` makes the same argument at more length, with what the outside " +
      "study measured, its limits, and what the tool leaves to the reader."
  ],
  [
    "contributing",
    "It points a contributor at CONTRIBUTING.md and RELEASING.md, which are files of the " +
      "repository. A reader of the site is using atif-sql, and the site's footer links the repository."
  ],
  [
    "security",
    "It is how to report a vulnerability and what the tool does with secrets, for a reader " +
      "deciding whether to trust the repository. SECURITY.md is the policy, and the CLI reference " +
      "on the site describes the query sandbox."
  ],
  ["license", "One line that links the LICENSE file. The site's footer links the repository."]
])

/** A GitHub alert's marker, alone on the first line of a block quotation. GitHub takes any case. */
const ALERT_MARKER = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*$/i

/** The two comments that open and close a README-only span. */
const README_ONLY_MARKER = /<!--\s*readme-only:(start|end)\s*-->/g

/** An HTML tag with no content, written without the closing slash an MDX parser needs. */
const UNCLOSED_VOID_TAG =
  /<(area|base|br|col|embed|hr|img|input|link|meta|source|track|wbr)\b[^>]*(?<!\/)>/i

/** An `href` or `src` in an HTML tag, with its value quoted either way or bare. */
const HTML_LINK = /\b(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))/gi

/** A URL with a scheme: the one kind of link that means the same on GitHub and on the site. */
const ABSOLUTE_URL = /^[A-Za-z][A-Za-z0-9+.-]*:/

/**
 * The Starlight aside each GitHub alert becomes.
 *
 * Starlight has four kinds and GitHub five, and each aside is written with no `[label]`, so its
 * title is the kind's own. A label would keep GitHub's word on the rendered page, but the raw-twin
 * builder escapes the bracket: `:::note[Important]` reached the twin as `:::note\[Important]` when
 * measured on 2026-12-12, a stray backslash on the surface an agent reads. IMPORTANT takes `note`
 * because Starlight has nothing between a note and a caution, and a caution would call key
 * information a risk. WARNING and CAUTION take the two kinds that do mark a risk, in order of
 * strength.
 */
const ASIDE_OF = new Map([
  ["NOTE", "note"],
  ["TIP", "tip"],
  ["IMPORTANT", "note"],
  ["WARNING", "caution"],
  ["CAUTION", "danger"]
])

/** The heading levels a page body may use: the title is the page's one `h1`. */
const MIN_DEPTH = 2
const MAX_DEPTH = 6

/**
 * A heading's anchor as GitHub and Starlight both derive it: lowercased, every character that is
 * not a letter, a mark, a number, a connector, a hyphen or a space removed, each space a hyphen.
 * That is `github-slugger`'s rule, which this package reaches only through its dependencies.
 * `tests/readme-sections.test.ts` holds it to the README's own table of contents, and the build's
 * link validator holds every fragment this file writes to a heading that exists. A heading that
 * exists is not always the heading meant: GitHub numbers a repeated heading across the README and
 * a site page numbers per page, so `rewriteUrl` refuses a link to a heading whose title repeats.
 */
export const githubSlug = (text) =>
  text
    .toLowerCase()
    .replace(/[^\p{L}\p{M}\p{N}\p{Pc}\- ]/gu, "")
    .replaceAll(" ", "-")

/** Slugs for one document: a repeated heading takes `-1`, `-2`, as `github-slugger` numbers them. */
const slugger = () => {
  const seen = new Map()
  return (text) => {
    const base = githubSlug(text)
    const count = seen.get(base) ?? 0
    seen.set(base, count + 1)
    return count === 0 ? base : `${base}-${count}`
  }
}

/** A node's visible text: what a slug and a caption are made from. */
const textOf = (node) => node.value ?? (node.children ?? []).map(textOf).join("")

const startOf = (node) => node.position.start.offset
const endOf = (node) => node.position.end.offset

/** Every node under `node`, itself included, in document order. */
const descendants = (node) => [node, ...(node.children ?? []).flatMap(descendants)]

/** `text` with each `{ start, end, text }` edit applied. Edits never overlap. */
const applyEdits = (text, edits) =>
  [...edits]
    .sort((left, right) => right.start - left.start)
    .reduce((out, edit) => out.slice(0, edit.start) + edit.text + out.slice(edit.end), text)

/** The 1-based line an offset sits on, for a message a reader takes to the README. */
const lineOf = (source, offset) => source.slice(0, offset).split("\n").length

/**
 * The README-only spans, each from the first character of its start marker to the last of its
 * end marker.
 *
 * A marker counts only where the parser reads an HTML comment, so one quoted in a fence or in
 * inline code is text. A marker with no partner, or a start inside an open span, is an error:
 * the span it meant to bound would otherwise reach the site, or swallow the rest of a section.
 */
const readmeOnlySpans = (source, tree) => {
  const markers = tree.children
    .flatMap(descendants)
    .filter((node) => node.type === "html")
    .flatMap((node) =>
      [...source.slice(startOf(node), endOf(node)).matchAll(README_ONLY_MARKER)].map((match) => ({
        kind: match[1],
        start: startOf(node) + match.index,
        end: startOf(node) + match.index + match[0].length
      }))
    )
  const spans = []
  let open
  for (const marker of markers) {
    const line = lineOf(source, marker.start)
    if (marker.kind === "start") {
      if (open !== undefined) {
        throw new Error(
          `README.md line ${line}: a readme-only:start marker inside the span that opens on line ` +
            `${lineOf(source, open.start)}. Spans do not nest: close the first with readme-only:end.`
        )
      }
      open = marker
    } else {
      if (open === undefined) {
        throw new Error(
          `README.md line ${line}: a readme-only:end marker with no readme-only:start before it.`
        )
      }
      spans.push({ start: open.start, end: marker.end })
      open = undefined
    }
  }
  if (open !== undefined) {
    throw new Error(
      `README.md line ${lineOf(source, open.start)}: a readme-only:start marker with no ` +
        "readme-only:end after it."
    )
  }
  return spans
}

/**
 * The README's outline: its `##` sections, which section each heading anchor sits in, and its
 * README-only spans.
 *
 * A section runs from its `##` heading to the next heading of that level or above. `anchors` maps
 * every top-level heading's slug to the slug of its section, or to `undefined` for a heading
 * outside any section (the title). `repeated` maps the anchor of each heading whose title another
 * heading shares to that title, and `readmeOnly` holds the anchors of headings inside a span.
 */
export const readmeOutline = (source) => {
  const tree = markdownToMdast(source)
  const spans = readmeOnlySpans(source, tree)
  const inSpan = (node) => spans.some((span) => startOf(node) >= span.start && endOf(node) <= span.end)
  const slugOf = slugger()
  const sections = []
  const anchors = new Map()
  const readmeOnly = new Set()
  const titled = new Map()
  let current
  for (const node of tree.children) {
    if (node.type !== "heading") continue
    const title = textOf(node).trim()
    const slug = slugOf(title)
    if (node.depth <= 2) {
      if (inSpan(node)) {
        throw new Error(
          `README.md line ${lineOf(source, startOf(node))}: the heading "${title}" is inside a ` +
            "README-only span. A span sits inside one section: to keep a whole section off the " +
            "site, include it from no page."
        )
      }
      if (current !== undefined) current.bodyEnd = startOf(node)
      current =
        node.depth === 2
          ? { slug, title, start: startOf(node), bodyStart: endOf(node), bodyEnd: source.length }
          : undefined
      if (current !== undefined) sections.push(current)
    }
    anchors.set(slug, current?.slug)
    if (inSpan(node)) readmeOnly.add(slug)
    titled.set(githubSlug(title), [...(titled.get(githubSlug(title)) ?? []), { slug, title }])
  }
  const repeated = new Map(
    [...titled.values()]
      .filter((headings) => headings.length > 1)
      .flatMap((headings) => headings.map(({ slug, title }) => [slug, title]))
  )
  return { source, tree, sections, anchors, spans, repeated, readmeOnly }
}

/**
 * Every include token in an authored page, in document order.
 *
 * A token counts only as a whole top-level paragraph, so one quoted inside a sentence or a fence
 * is left alone (and `authored-pages.mjs` then reports it as unexpanded). `contextDepth` is the
 * level of the nearest authored heading above the token, or 1 for the page title, and
 * `contextAnchor` is that heading's anchor.
 */
export const includeSites = (page) => {
  const pattern = new RegExp(`^${SECTION_TOKEN}[ \\t]+(\\S+)$`)
  const slugOf = slugger()
  const sites = []
  let contextDepth = 1
  let contextAnchor
  for (const node of markdownToMdast(page).children) {
    if (node.type === "heading") {
      contextDepth = node.depth
      contextAnchor = slugOf(textOf(node).trim())
      continue
    }
    if (node.type !== "paragraph") continue
    const slug = pattern.exec(page.slice(startOf(node), endOf(node)).trim())?.[1]
    if (slug === undefined) continue
    sites.push({ slug, start: startOf(node), end: endOf(node), contextDepth, contextAnchor })
  }
  return sites
}

/** Whether a page's body is include tokens and nothing else, so its text lives in the README. */
export const isIncludeOnly = (page) => {
  const sites = includeSites(page)
  if (sites.length === 0) return false
  const rest = applyEdits(
    page,
    sites.map((site) => ({ start: site.start, end: site.end, text: "" }))
  )
  return rest.replace(/^---\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/, "").trim() === ""
}

/** A relative link from one collection page to another, as an author writes it. */
const relativeTo = (fromPage, toPage) => posix.relative(posix.dirname(fromPage), toPage)

/**
 * Where one README link goes on the site, or `undefined` to leave it as written.
 *
 * - **A same-README anchor** (`#search-by-meaning`) goes to the site page that includes the
 *   section holding that heading, with the heading's anchor when it is a subsection. When several
 *   pages include the section, the page being written is preferred, so the link stays on it. When
 *   no page includes the section, or the heading is inside a README-only span, it goes to the
 *   README on GitHub. An anchor the README does not have is an error, and so is an anchor of a
 *   heading whose title repeats in the README: GitHub numbers repeats across the README
 *   (`#examples`, `#examples-1`) and a site page numbers them per page, so either anchor can name
 *   another heading there.
 * - **A link to this site's own origin** goes to the page, by its path in the collection. The
 *   README writes such a link in full so that it works on GitHub and PyPI.
 * - **A path into the published docs tree** (`docs/reference/cli.md#query`) goes to that page, by
 *   its path in the collection.
 * - **Any other path in the repository** (`LICENSE`, `CONTRIBUTING.md`) goes to the file on
 *   GitHub. A path that names nothing is an error.
 * - **Anything else** (another site, `mailto:`) stays.
 *
 * A page is always addressed by its `.md` path relative to the including page. That is the one
 * form both surfaces resolve: `src/lib/markdown-links.ts` turns it into the page's route on the
 * rendered page, and from a raw `.md` twin it already names the other page's twin.
 *
 * `context` holds `page` (the including page's collection path), `outline`, `includers` (section
 * slug to the pages that include it, each `{ page, anchor }`), `routes` (route to collection
 * path, for every published page), `treePages` (the published docs tree paths), `treeDir` and
 * `exists` (whether a repository path names a file or a directory).
 */
export const rewriteUrl = (url, context) => {
  const page = (target, hash) => `${relativeTo(context.page, target)}${hash}`

  if (url.startsWith("#")) {
    const anchor = url.slice(1)
    if (!context.outline.anchors.has(anchor)) {
      throw new Error(`the link ${url} names no heading of README.md`)
    }
    const readme = `${REPO_URL}/blob/${REPO_BRANCH}/README.md${url}`
    if (context.outline.readmeOnly.has(anchor)) return readme
    const section = context.outline.anchors.get(anchor)
    const sites = section === undefined ? [] : (context.includers.get(section) ?? [])
    const site = sites.find((candidate) => candidate.page === context.page) ?? sites[0]
    if (site === undefined) return readme
    const repeatedTitle = context.outline.repeated.get(anchor)
    if (repeatedTitle !== undefined) {
      throw new Error(
        `the link ${url} names one of the README headings titled "${repeatedTitle}". GitHub ` +
          "numbers a repeated heading across the whole README and a site page numbers per page, " +
          `so on ${site.page} this anchor can name another heading. Give the headings ` +
          "different titles."
      )
    }
    const fragment = anchor === section ? site.anchor : anchor
    const hash = fragment === undefined ? "" : `#${fragment}`
    // A fragment alone is the link to another heading of the page being written.
    return site.page === context.page && hash !== "" ? hash : page(site.page, hash)
  }

  const siteRoot = SITE_URL.replace(/\/$/, "")
  if (url === siteRoot || url.startsWith(SITE_URL)) {
    const rest = url.slice(siteRoot.length)
    const at = rest.search(/[?#]/)
    const path = at === -1 ? rest : rest.slice(0, at)
    const hash = at === -1 ? "" : rest.slice(at)
    const route = path.endsWith("/") ? path : `${path}/`
    const target = context.routes.get(route)
    // Not a page: a file the site serves, such as `llms.txt`. A root-relative path gets the
    // site's base on both surfaces.
    return target === undefined ? `${path === "" ? "/" : path}${hash}` : page(target, hash)
  }

  if (ABSOLUTE_URL.test(url) || url.startsWith("/")) return undefined

  const at = url.search(/[?#]/)
  const hash = at === -1 ? "" : url.slice(at)
  let path
  try {
    path = posix.normalize(decodeURI(at === -1 ? url : url.slice(0, at)))
  } catch {
    throw new Error(`the link ${url} is not a path this can read`)
  }
  if (path === ".." || path.startsWith("../")) {
    throw new Error(`the link ${url} leaves the repository`)
  }
  const treePrefix = `${context.treeDir}/`
  if (path.startsWith(treePrefix) && context.treePages.has(path.slice(treePrefix.length))) {
    return page(path.slice(treePrefix.length), hash)
  }
  const kind = context.exists(path)
  if (kind === undefined) {
    throw new Error(`the link ${url} names no file or directory of the repository`)
  }
  return `${REPO_URL}/${kind === "directory" ? "tree" : "blob"}/${REPO_BRANCH}/${path}${hash}`
}

/** The destination of an inline link or a definition, where it sits in `source`. */
const destinationOf = (source, from, to, opener) => {
  const match = opener.exec(source.slice(from, to))
  if (match === null) return undefined
  const written = match[1]
  const start = from + match[0].length - written.length
  const bare = written.startsWith("<") ? written.slice(1, -1) : written
  return { start: written.startsWith("<") ? start + 1 : start, text: bare }
}

const INLINE_DESTINATION = /^\]\([ \t]*(<[^>\n]*>|[^\s)]+)/
const DEFINITION_DESTINATION = /^\[[^\]]*\]:\s*(<[^>\n]*>|\S+)/

/** The edit that points one `link` or `definition` node at `next`. */
const linkEdit = (source, node, next) => {
  const cannot = () =>
    new Error(`the link to ${node.url} is written in a form this cannot rewrite; use [text](url)`)
  if (node.type === "definition") {
    const found = destinationOf(source, startOf(node), endOf(node), DEFINITION_DESTINATION)
    if (found === undefined || found.text !== node.url) throw cannot()
    return { start: found.start, end: found.start + found.text.length, text: next }
  }
  const last = node.children.at(-1)
  const labelEnd = last === undefined ? startOf(node) + 1 : endOf(last)
  const found = destinationOf(source, labelEnd, endOf(node), INLINE_DESTINATION)
  if (found !== undefined) {
    if (found.text !== node.url) throw cannot()
    return { start: found.start, end: found.start + found.text.length, text: next }
  }
  // An autolink: `<https://…>` or a bare URL. Its text is the URL, so it becomes a full link.
  const written = source.slice(startOf(node), endOf(node))
  if (written !== node.url && written !== `<${node.url}>`) throw cannot()
  return { start: startOf(node), end: endOf(node), text: `[${node.url}](${next})` }
}

/** Each GitHub alert in `text` as the Starlight aside of its kind. */
const alertsAsAsides = (text) => {
  const tree = markdownToMdast(text)
  const edits = []
  for (const node of tree.children.flatMap(descendants)) {
    if (node.type !== "blockquote") continue
    const lines = text
      .slice(startOf(node), endOf(node))
      .split(/\r?\n/)
      .map((line) => line.replace(/^ {0,3}>[ \t]?/, ""))
    const kind = ALERT_MARKER.exec(lines[0] ?? "")?.[1]?.toUpperCase()
    if (kind === undefined) continue
    if (!tree.children.includes(node)) {
      throw new Error(
        `the [!${kind}] alert is inside a list or a quotation, where an aside cannot be written. ` +
          "Move it to the top level of the section."
      )
    }
    const aside = ASIDE_OF.get(kind)
    edits.push({
      start: startOf(node),
      end: endOf(node),
      text: [`:::${aside}`, ...lines.slice(1), ":::"].join("\n")
    })
  }
  return applyEdits(text, edits)
}

/** Whether a README-only span lies inside a section's body. */
const inSectionSpan = (section) => (span) =>
  span.start >= section.bodyStart && span.end <= section.bodyEnd

/**
 * The edit that leaves one README-only span out.
 *
 * A span that holds whole lines takes the blank lines after it too, so the blocks on each side
 * stay one blank line apart. A span inside a paragraph takes only itself.
 */
const spanEdit = (source, span) => {
  const lineStart = source.lastIndexOf("\n", span.start - 1) + 1
  const ownsItsLines = source.slice(lineStart, span.start).trim() === ""
  const after = ownsItsLines ? /^[ \t]*(?:\r?\n[ \t]*)*(?:\r?\n|$)/.exec(source.slice(span.end)) : null
  return { start: span.start, end: span.end + (after?.[0].length ?? 0), text: "" }
}

/**
 * Refuses raw HTML the page cannot carry, naming what to write in its place.
 *
 * The raw twin serves the page's body as written, so a comment in a section would reach an agent
 * as text of the page. A tag with no content that lacks its closing slash is refused to keep the
 * section valid as MDX as well as Markdown: `starlight-md-txt` parses a `.mdx` page that way, and
 * a `.md` page, which is every page today, it serves as written. A link or an image inside a tag
 * is not a node this can rewrite, so a path of the repository there would reach the site as a
 * broken relative link.
 */
const refuseHtml = (html) => {
  if (html.includes("<!--")) {
    throw new Error(
      "the section holds an HTML comment, which the page's raw Markdown twin would show. The " +
        "comments it may hold are the pair that bounds a README-only span, readme-only:start and " +
        "readme-only:end."
    )
  }
  const tag = UNCLOSED_VOID_TAG.exec(html)
  if (tag !== null) {
    throw new Error(
      `the HTML tag <${tag[1]}> is not closed, which an MDX parser rejects. ` +
        `Write it as <${tag[1]} ... />.`
    )
  }
  for (const match of html.matchAll(HTML_LINK)) {
    const target = match[1] ?? match[2] ?? match[3] ?? ""
    if (ABSOLUTE_URL.test(target)) continue
    throw new Error(
      `an HTML tag links "${target}", which is not an absolute URL, and a link inside a tag is ` +
        "not rewritten for the site. Write the link or the image in Markdown, or give it an " +
        "absolute URL."
    )
  }
}

/**
 * One README section's body as it reads on a site page.
 *
 * `contextDepth` is the heading level the section sits under (`includeSites` reports it), and the
 * rest of `context` is what `rewriteUrl` reads.
 */
export const expandSection = (slug, context) => {
  const { outline, contextDepth } = context
  const { source } = outline
  const section = outline.sections.find((candidate) => candidate.slug === slug)
  if (section === undefined) {
    throw new Error(
      `README.md has no \`##\` section with the anchor "${slug}". Its sections are: ` +
        `${outline.sections.map((candidate) => candidate.slug).join(", ")}.`
    )
  }
  const inSection = (node) => startOf(node) >= section.bodyStart && endOf(node) <= section.bodyEnd
  const blocks = outline.tree.children.filter(inSection)
  // What a README-only span holds is not edited and not checked: none of it reaches the page.
  const spans = outline.spans.filter(inSectionSpan(section))
  const dropped = (node) =>
    spans.some((span) => startOf(node) >= span.start && endOf(node) <= span.end)
  const nodes = blocks.flatMap(descendants).filter((node) => !dropped(node))

  const edits = spans.map((span) => spanEdit(source, span))
  // The README writes a subsection at level 3, and here it sits one level under its context.
  const shift = contextDepth + 1 - 3
  let caption = section.title
  const defined = new Set(
    nodes.filter((node) => node.type === "definition").map((node) => node.identifier)
  )
  const footnotes = new Set(
    nodes.filter((node) => node.type === "footnoteDefinition").map((node) => node.identifier)
  )

  for (const node of nodes) {
    if (node.type === "heading" && blocks.includes(node)) {
      const depth = node.depth + shift
      const marker = /^#{1,6}(?=[ \t]|$)/.exec(source.slice(startOf(node), endOf(node)))?.[0]
      if (marker === undefined || depth < MIN_DEPTH || depth > MAX_DEPTH) {
        throw new Error(
          `the heading "${textOf(node)}" cannot move from level ${node.depth} to level ${depth}. ` +
            "Write it as a `###` heading or deeper, with `#` marks."
        )
      }
      edits.push({
        start: startOf(node),
        end: startOf(node) + marker.length,
        text: "#".repeat(depth)
      })
      caption = textOf(node).trim()
    } else if (node.type === "link" || node.type === "definition") {
      const next = rewriteUrl(node.url, context)
      if (next !== undefined && next !== node.url) edits.push(linkEdit(source, node, next))
    } else if (node.type === "linkReference" || node.type === "imageReference") {
      if (!defined.has(node.identifier)) {
        throw new Error(
          `the reference [${node.label ?? node.identifier}] is defined outside the section. ` +
            "Write the link inline, or move its definition into the section."
        )
      }
    } else if (node.type === "image") {
      if (!ABSOLUTE_URL.test(node.url)) {
        throw new Error(
          `the image ${node.url} is a file of the repository, which the site does not serve. ` +
            "Give the image an absolute URL."
        )
      }
    } else if (node.type === "footnoteReference") {
      if (!footnotes.has(node.identifier)) {
        throw new Error(
          `the footnote [^${node.label ?? node.identifier}] is defined outside the section. ` +
            "Move its definition into the section."
        )
      }
    } else if (node.type === "html") {
      refuseHtml(node.value)
    } else if (node.type === "code" && node.lang === "mermaid" && (node.meta ?? "").trim() === "") {
      const newline = source.indexOf("\n", startOf(node))
      const opener = source[newline - 1] === "\r" ? newline - 1 : newline
      edits.push({ start: opener, end: opener, text: ` ${caption}` })
    }
  }

  const body = applyEdits(
    source.slice(section.bodyStart, section.bodyEnd),
    edits.map((edit) => ({
      ...edit,
      start: edit.start - section.bodyStart,
      end: edit.end - section.bodyStart
    }))
  )
  const expanded = alertsAsAsides(body).trim()
  if (expanded === "") {
    throw new Error(
      `the README section "${slug}" has no text for a page: it is empty, or all of it is inside ` +
        "README-only spans."
    )
  }
  return expanded
}
