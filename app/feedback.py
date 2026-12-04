"""Feedback categories and the email subject tags used to sort them into mail folders.

Each category has a short tag. Subjects look like "[UI-bug] The vote button does nothing", so a mail
filter on the subject text "[UI-bug]" files them. Add a category here and it appears on the form,
in the admin list and in the email tags.
"""

from __future__ import annotations

# slug: (label shown on the form, hint shown under it, mail tag)
KINDS: dict[str, tuple[str, str, str]] = {
    "bug": ("Something is broken", "A page errors, a button does nothing, something looks wrong.", "UI-bug"),
    "suggestion": ("A suggestion", "A new button, feature or change you would like.", "UI-suggestion"),
    "confusing": ("Something is confusing", "You got stuck or were not sure what to do.", "UI-usability"),
    "praise": ("Something you like", "What works well. We may quote it, never with your name unless you say so.", "UI-praise"),
    "question": ("A question", "How something works, or help with your account.", "UI-question"),
    "partner": ("Partnership or collaboration", "Universities, incubators, mentors, sponsors, people who want to help.", "UI-partner"),
    "concern": ("A safety, privacy or copyright concern", "Content that worries you, a privacy issue, a security problem, a takedown request.", "UI-concern"),
}
STATUSES = ("new", "seen", "planned", "done", "declined")


def tag(kind: str) -> str:
    return KINDS.get(kind, KINDS["question"])[2]
