"""Building a new Generation on a Based-On Generation (ADR 0006).

Reuse copies its inputs. Variation and Edit also send its clean image to the
provider with an instruction: an Edit's comes from the user, and a
Variation's is fixed, with an optional note from the user.
"""

from app.services.errors import ConflictError, ValidationError

IMAGE_BASED_KINDS = ("variation", "edit")
# Providers with an edit path (#40), so they can run Variations and Edits.
EDIT_PROVIDERS = frozenset({"openai", "gemini"})
VARIATION_INSTRUCTION = (
    "Create a variation of this image. Keep its subject, style, colours and composition "
    "close to the original, and vary the details."
)
_NOTE_PREFIX = "\n\nNote: "
# A Variation's stored prompt fits the same 4000 characters as any prompt.
MAX_VARIATION_NOTE = 4000 - len(VARIATION_INSTRUCTION) - len(_NOTE_PREFIX)


MIN_VARIATION_NOTE = 3  # the same minimum as any prompt


def instruction(kind: str | None, prompt: str | None) -> str | None:
    """The prompt to store and send: a Variation's fixed instruction plus any note.

    Web and MCP both pass the note as sent, so it is checked here, trimmed,
    against the same limits on both.
    """
    if kind != "variation":
        return prompt
    if prompt is None:
        return VARIATION_INSTRUCTION
    note = prompt.strip()
    if not MIN_VARIATION_NOTE <= len(note) <= MAX_VARIATION_NOTE:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"A Variation's note must be {MIN_VARIATION_NOTE} to {MAX_VARIATION_NOTE} characters, or left out.",
        )
    return VARIATION_INSTRUCTION + _NOTE_PREFIX + note


def kinds_for(provider: str) -> list[str]:
    """The kinds of Based-On Generation a provider can run."""
    return ["reuse", *IMAGE_BASED_KINDS] if provider in EDIT_PROVIDERS else ["reuse"]


def source_image_unavailable() -> ConflictError:
    return ConflictError(
        "SOURCE_IMAGE_UNAVAILABLE",
        "Only a succeeded Generation with its image available can be varied or edited. Reuse it instead.",
    )
