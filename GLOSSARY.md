# Basar

Basar lets a user keep brands and generate on-brand marketing images for them with their own AI provider keys, from the web app or from their AI agents.

## Language

### Brands

**Brand**:
A business identity a user owns, the scope for everything else they create in Basar.
_Avoid_: Company, workspace, project

**Brand Kit**:
The guidance a **Brand** carries into every **Generation**: colours, tone, audience and other style rules.
_Avoid_: Style guide, brand settings

**Provider Key**:
A user's own API key for an image provider, attached to one **Brand**. Managed only in the web app, never through an **Agent Client**.
_Avoid_: API key, credentials, token

### Generations

**Generation**:
One request to produce an image for a **Brand**, together with its outcome, whether it succeeded or failed.
_Avoid_: Image, render, job

**Platform Preset**:
A named target format for a **Generation** (such as Instagram Story) that fixes its size and aspect ratio.
_Avoid_: Size, format, template

**Logo Mode**:
How a **Brand**'s logo enters a **Generation**: not at all, described in the prompt, stamped on as a watermark, or both.

**Generation Options**:
What a **Brand** can currently generate with: the providers it has an active **Provider Key** for, plus the **Platform Presets** and **Logo Modes** on offer.

**Generation Request**:
One intentional request to start a **Generation**, from the web app or an **Agent Client**, identified by its idempotency key. It outlives the **Generation** it produced and that Generation's **Brand**, so deleting either never allows a duplicate or restores an allowance.
_Avoid_: Job, attempt

**Dispatch**:
The moment Basar sends a **Generation**'s paid call to the provider. Work stopped before **Dispatch** costs the user nothing; after it, the provider may have charged them.
_Avoid_: Submit, send, execute

**Uncertain Outcome**:
A **Generation** that was **Dispatched** but whose result was lost or whose provider response does not rule out billing. The user may have been charged without getting an image. Never retried without the user's confirmation.
_Avoid_: Lost job, unknown failure

**Based-On Generation**:
The earlier **Generation** a new one was made from, recorded with the kind of relationship: **Reuse**, **Variation** or **Edit**. A Generation has at most one, from the same **Brand**.
_Avoid_: Source Generation, parent, original, base generation

**Reuse**:
A new **Generation** started from a **Based-On Generation**'s inputs, without its image.
_Avoid_: Retry, regenerate, duplicate

**Variation**:
A new **Generation** that sends the **Based-On Generation**'s image to the provider and asks for something close to it.

**Edit**:
A new **Generation** that sends the **Based-On Generation**'s image to the provider with the user's instruction for changing it. The **Based-On Generation** itself never changes.
_Avoid_: Modify, update

**Charge Confirmation**:
The user's explicit approval in Basar to start a **Generation Request** that may repeat an **Uncertain Outcome**'s charge.
_Avoid_: Warning, override, retry approval

**Generation Source**:
Where a **Generation** was requested from: `web`, `mcp`, `api` or `unknown`. Basar sets it on the server, never the caller.

### Agents

**Agent Client**:
An AI agent application (such as Claude or Codex) that a user has connected to Basar to act for them over MCP.
_Avoid_: Bot, integration, app

**Agent Connection**:
A user's authorization of one **Agent Client** to act for them, which they can see and disconnect in Basar.
_Avoid_: Grant, session, integration

**Agent Access**:
A per-**Brand** switch, off by default, that decides whether any **Agent Connection** can see or use that **Brand**.
_Avoid_: MCP enabled, agent mode

**Agent Allowance**:
The ceiling on how many **Generations** a user's **Agent Connections** may run at once, per hour and per day, across all their **Brands**.
_Avoid_: Quota, credits, budget
