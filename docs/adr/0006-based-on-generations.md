# Iterate through new Generations linked to a Based-On Generation

Users and Agent Clients want to build on earlier results. Reuse, Variation and Edit each create a new, independent Generation that records one Based-On Generation and the kind of relationship. Generations stay immutable, so history never changes beneath a user or agent, and every new attempt passes the same permission and spending checks as any other.

## Considered Options

- **Editing a Generation in place.** Rejected because it would rewrite history, need image versioning, and blur what each paid call produced.
- **Sending the watermarked original to the provider.** Rejected because Basar's own watermark would enter the edit and be stamped a second time.

## Consequences

**The link:**
- It is named `based_on_generation_id` in the database and the API, web and MCP alike.
- The Based-On Generation must belong to the same Brand. Otherwise the request returns `NOT_FOUND`.
- Each Generation has at most one Based-On Generation, so lineage is a tree.
- Deleting a Based-On Generation never deletes its descendants. They keep the relationship kind and lose the link.

**Reuse:**
- Reuse copies the earlier inputs as editable defaults under today's Brand Kit.
- It is allowed from any final Generation. Reusing an Uncertain Outcome needs a [Charge Confirmation](0005-charge-confirmation.md).
- A reuse already queued may run with its saved inputs after its source is deleted.

**Variations and Edits:**
- Both are one mechanism: the source image plus an instruction, with no masks. An Edit needs the user's instruction. A Variation uses a fixed instruction and an optional note.
- Both need a succeeded source whose image is still stored.
- When a watermark is applied, Basar keeps a private clean copy of the image from before the watermark. That copy is never downloadable and is deleted with its Generation. If storing it fails, the Generation still succeeds but can only be reused.
- If the source image is unavailable at Dispatch, queued image-based work is cancelled before Dispatch and its Agent Allowance is refunded.
- Basar checks the actual request size against provider limits. For Gemini that is 20 MB for the whole request, encoded images included. It also keeps OpenAI's edit storage disabled where the API allows.
