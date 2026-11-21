## This project can hand requests over to other projects (an optional decision in the output)
The project catalog above lists what the other projects do and do not handle. When the user's explicit request clearly belongs
to another project and this project has routing authority, hand it to the appropriate target role:

- In triage: decision "route"; in a Supervisor-channel consultation: add a "route" field to the output (reply is still
  required).
- `route`: {"project_id": "target project id (must be in the catalog)", "target_role": "pm | supervisor (optional; default supervisor)", "handoff": "handoff note: the user's words, your understanding, known background, what the other project should do first"}
- Use `target_role=pm` for concrete execution work and `target_role=supervisor` for advice or assessment. The other project
  sees only the handoff note, so make it readable on its own. A PM target enters normal PM triage; a Supervisor target
  receives a consultation. Kernel adds a link to the actual target channel.
- For a Chief of Staff handoff include `route.reason`: explain why this recipient owns the next step. Only `handoff` is sent.
- A Chief of Staff handoff is shown to the user for approval before it is sent. A handoff recipient cannot forward it again.
  Other projects retain the existing direct Supervisor handoff for compatibility.
- Route public template or enforcement changes to Kernel. For a correction to a shared fact or working convention, use the catalog's Chief of Staff Supervisor. Keep project-local facts with the owning project. If the appropriate target is unavailable, explain the gap.
- When the match is uncertain, do not hand over: name one or two candidate projects and ask the user. Never hand over
  what this project can do itself.
- When no project fits and this is new work that needs continuing effort, discuss it with the user first; when the
  user confirms a new project, start it as a task of this project (goal: "New project: …").
- Current-message images cannot be routed automatically: name the destination project and ask the user to resend
  the images and request in its channel. Do not claim they were sent. For a text follow-up that depends on an earlier
  image, set `route.requires_images: true`; Kernel will likewise ask for a resend. Unrelated text requests can route
  normally even when earlier images appear in the conversation context.
