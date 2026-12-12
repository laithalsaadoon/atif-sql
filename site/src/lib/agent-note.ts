import type { MdastPluginDefinition } from "satteri"

/**
 * The `:::agent` container directive: an inline note addressed to an agent rather than to a human.
 *
 * Copy to `src/lib/agent-note.ts` and register `agentNotePlugin()` in the Sätteri `mdastPlugins`
 * array. Three values are the adopter's own: `AGENT_NOTE_LABEL`, the `docs-` class prefix — which the
 * site's CSS has to match — and the plugin's `name`. The directive name is the authored syntax, so
 * changing it changes every page.
 *
 * **Why a directive and not a component.** `starlight-md-txt` builds each raw `.md` route from the
 * entry's *source* body. It serves a `.md` page's body as written, so `:::agent` passes through
 * byte for byte, and it deletes every custom component from a `.mdx` page's body. A component-based
 * note would therefore render in HTML and vanish from the surface it exists to address, leaving
 * the agent-facing text contradicting the human-facing one on exactly the point being made, to the
 * reader least able to notice.
 *
 * **Why the label is authored in the body and not injected here.** `starlight-llms-txt` renders the
 * page and flattens it back to Markdown, so only visible text survives into the bundle — a class name
 * does not, and color could not be the signal anyway (SC 1.4.1). A label injected by this plugin
 * would reach the HTML and the llms bundle but NOT the raw `.md` route, which is built from source.
 * One authored line reaches all three surfaces as the same bytes, and `AGENT_NOTE_LABEL` is what a
 * test asserts so the convention cannot quietly rot.
 *
 * **Why no directive attributes.** The raw route serves the authored line as written, so
 * `:::agent{class="x"}` would put styling syntax in front of the reader the note addresses. The
 * class comes from this plugin instead.
 *
 * **Why a plain `div` and not an `aside`.** An `<aside>` needs an accessible name to be a landmark,
 * and a page carrying several identically-named complementary landmarks is an axe `landmark-unique`
 * violation. The authored label already carries the semantics as text.
 *
 * **Why the label is not written with a directive label.** The label has to be the same visible
 * sentence on the page, in the llms bundles and on the raw route. `:::agent[For an agent]` reaches
 * the raw route as directive syntax, while a bold first sentence in the body reads the same on all
 * three.
 */

/**
 * The literal label every `:::agent` block opens with, on every surface.
 *
 * The wording is the adopter's vocabulary. The constant is not: every authored block repeats this
 * string by hand, so a gate asserts it rather than trusting ninety pages to agree.
 */
export const AGENT_NOTE_LABEL = "For an agent"

/** The class the note is styled through. The `docs-` prefix is the adopter's; the CSS matches it. */
export const AGENT_NOTE_CLASS = "docs-agent-note"

/** The directive name, which is authored syntax on every page that carries a note. */
export const AGENT_NOTE_DIRECTIVE = "agent"

/*
 * The plugin type comes from `satteri` itself, which this package depends on directly.
 *
 * Deriving it from the config's `mdastPlugins` array instead does not typecheck: an entry in that array
 * is a UNION of a plugin definition, a factory, a nested array and the falsy skip values, and narrowing
 * it with `Extract<…, { name: string }>` keeps the factory arm too — every function has a `name` of type
 * `string` — so the narrowed type has none of the visitor keys.
 */
type DirectiveVisitor = NonNullable<MdastPluginDefinition["containerDirective"]>

/*
 * The node type is reached through the visitor's own return type rather than through `mdast`, which is a
 * transitive dependency here and so is not resolvable from this package under pnpm's isolated layout.
 */
type ParagraphNode = Extract<Awaited<ReturnType<DirectiveVisitor>>, { type: "paragraph" }>

/**
 * Claims the `agent` container directive.
 *
 * Registration order matters and is in the adopter's favor: Starlight *pushes* its own mdast plugins
 * after the ones configured here, and its `starlight-directives-restoration` pass — which would
 * otherwise turn an unclaimed directive into an unstyled bare `<div>` — skips any node another plugin
 * has already claimed. Returning a replacement node is that claim.
 *
 * The visitor receives a readonly node, so the directive is replaced rather than mutated.
 */
export const agentNotePlugin = (): MdastPluginDefinition => ({
  name: "docs-agent-note",
  containerDirective(node) {
    if (node.name !== AGENT_NOTE_DIRECTIVE) return
    // A paragraph carrying `hName` is how Sätteri names an arbitrary element. A directive's children
    // are block content while a paragraph's are phrasing content, so this makes the same cast that
    // Starlight's own aside plugin makes for the same reason. `data` is cast as well: mdast's
    // `ParagraphData` declares neither `hName` nor `hProperties`, which `mdast-util-to-hast` adds
    // to it by augmentation, and that package is no dependency of this one.
    return {
      type: "paragraph",
      data: { hName: "div", hProperties: { class: AGENT_NOTE_CLASS } } as ParagraphNode["data"],
      children: [...node.children] as ParagraphNode["children"]
    }
  }
})
