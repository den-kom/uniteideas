# Feedback: categories, email tags and Gmail filters

The form is at /feedback (also the "Feedback" pill on every page). Staff manage it at /admin/feedback.
Categories and tags live in `app/feedback.py` (`KINDS`). Every message is stored in the `feedback` table and
emailed to CONTACT_EMAIL (setting in the server's `.env`) with a subject tag.

| Category | Subject tag | Suggested Gmail label |
|---|---|---|
| Something is broken | [UI-bug] | UniteIdeas/Bugs |
| A suggestion | [UI-suggestion] | UniteIdeas/Suggestions |
| Something is confusing | [UI-usability] | UniteIdeas/Usability |
| Something you like | [UI-praise] | UniteIdeas/Praise |
| A question | [UI-question] | UniteIdeas/Questions |
| Partnership or collaboration | [UI-partner] | UniteIdeas/Partners |
| Safety, privacy or copyright concern | [UI-concern] | UniteIdeas/Concerns (check daily) |

Gmail filter, once contact@uniteideas.org exists: Settings > See all settings > Filters and Blocked Addresses >
Create a new filter > "Subject" = `[UI-bug]` > Create filter > "Apply the label" (create the label) and optionally
"Skip the Inbox". Repeat for each tag. For [UI-concern] choose "Star it" and keep it in the Inbox.
