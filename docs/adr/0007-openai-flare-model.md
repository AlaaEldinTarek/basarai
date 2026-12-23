# Use gpt-image-2.6-flare as the one OpenAI image model

OpenAI shuts down `gpt-image-2` on 10 Feb 2027 and lists `gpt-image-2.6-sunburst` and `gpt-image-2.6-flare` as its replacements. Both cost the same per token and share the same size rules, quality levels, edit support and Zero Data Retention support. OpenAI positions Flare as the faster model for everyday image generation, and Sunburst for detailed work and precise edits. New OpenAI Generations, Reuses, Variations and Edits all use Flare. The comparison is on [#36](https://github.com/AlaaEldinTarek/basarai/issues/36).

## Considered Options

- **Sunburst.** Rejected for now. It costs the same per token and is OpenAI's choice for precise edits, but the web waits only 120 seconds before reporting `GENERATION_PENDING`, so the faster model suits everyday Generations better.
- **A different model per kind of work, such as Sunburst for Edits.** Rejected for now because it complicates Generation Options and the provider code before Edit quality has been measured.

## Consequences

- Every Generation keeps the model it recorded. Past Generations still show `gpt-image-2`, and nothing rewrites them.
- OpenAI requests use custom sizes chosen per Platform Preset within OpenAI's rules: multiples of 16, an aspect ratio of at most 3:1, and 655,360 to 8,294,400 pixels. The final image is fitted to the preset's exact dimensions.
  - LinkedIn Banner is 4:1, so it is generated at 3:1 and cropped.
  - Facebook Cover is below the pixel minimum, so it is generated larger and scaled down.
- Edits send `store: false`.
- OpenAI doesn't publish per-image token use or latency for each model. If Flare's Edit quality proves weak in Slice 2, a new ADR may move Edits alone to Sunburst.
