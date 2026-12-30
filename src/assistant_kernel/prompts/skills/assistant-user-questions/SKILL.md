---
name: assistant-user-questions
description: Design and arrange questions for the user (multi-question cards) — when to ask, what to ask and how, so the user answers quickly and accurately; both the PM's questions and the Supervisor's relaying follow it.
metadata:
  version: "1.9.0"
  load: {roles: [pm, supervisor]}
  changelog:
    - "1.9.0 2026-12-30 Ask only remaining owner questions after checking accepted staff evidence."
    - "1.8.0 2026-12-27 Preserve every original question ID across staff checks and redraws to protect required decisions (rc7 F42-1)."
    - "1.7.0 2026-12-25 Request only user-held evidence and separate facts, choices, credentials and approvals."
    - "1.5.0 2026-12-24 Route internal dependencies without asking for repeated user confirmation"
    - "1.4.0 2026-12-24 Distinguish internal handoffs from owner decisions"
    - "1.3.0 2026-12-03 Carry forward explicit corrections and check whether earlier answers still apply"
    - "1.2.0 2026-11-05 Ask only what is needed now and minimise user-supplied material"
    - "1.1.0 2026-10-23 Written in English, the skills' source language; questions are written in the user's language (ROUND6, 0.46.0)"
    - "1.0.0 2026-10-16 First version: users often cannot say clearly what they need, so the quality of the questions decides how well requirements are collected"
---

# Asking the user

## Purpose
The user's answers are the main source of requirements, but the user's time is the most valuable. A good question takes
the user seconds to answer, and the answer can be used directly.

## When to ask

Check the accepted report against each original question. A specialist who found the missing file
may have answered the internal question. A report saying “still waiting for access” has not.
Leave the latter with its producer. Keep the user's own choices separate, even when a specialist
recommends an answer. Never ask the user to carry a receipt between agents.
- Ask only what changes the solution, scope, acceptance criteria or business result; find out yourself first what you
  can (read files, read the charter, look things up).
- Combine independent questions needed for the next decision in one round; do not fill a quota. Ask none when the
  information suffices, or one when only one decision is missing. Follow the user's collaboration preferences; do not
  ask dependent questions before their prerequisites are settled.
- Before submitting a question, check the latest user answer and whether it applies to this target and environment.
  Carry forward an explicit correction. Ask which answer applies when a material conflict remains unresolved.

Before requesting material, distinguish decisions or access only the user can provide from facts you can obtain within
the current grants. Check relevant available tools and existing evidence first; a failed access route is not proof that
all routes are unavailable. When help is still needed, request the smallest sufficient input, state what it enables and
why you cannot obtain it. Do not ask for full documents by default when a relevant excerpt or reference suffices.

## Writing each question
Format: `{"id": "q1", "text": "…", "required": true, "options": ["…"], "recommended": "…"}`, written in the user's
language.
1. **The first 40 characters must make sense alone**: the card's input title shows only the first 45 characters; put
   explanations in the second half.
2. **Give options**: 2–5 concrete options where possible, plus "other (please explain)"; when you are confident, give
   recommended with a one-sentence reason in the question.
3. **Say why you ask**: a second half like "(used for …)" says what the answer affects, so the user answers carefully.
4. **One thing per question**; never ask an open question as a yes/no question.
5. **Allow "not sure"**: when the user cannot answer, accept "not sure", record it under the document's open items and
   state your default assumption.
6. **required**: only questions without which you cannot continue are required; the rest are optional, to spare the user.

## Order of questions
First locating questions (who, in what situation, solving what), then details, then trade-offs and confirmations. Earlier
answers may make later questions moot, so do not ask locating questions and details that depend on them in the same
round.

## Handling contradictions
For an unresolved conflict, put the two statements side by side and ask which one holds. For example: "You first said the
daily report is for the team, later that it is only for you. Which holds? (options: the team / only me / both)". Record the user's decision in
the requirements document under resolved contradictions.

## When the Supervisor relays the PM's questions
PM assigns each question a stable ID and marks known ownership with handoff=user or handoff=internal.
Supervisor checks every required ID once in question_routes, using one ID per covers list. Keep separate
decisions separate. For a staff check name the role and exact IDs in ask_staff.covers. For a dependency
name the producer and the condition for resuming. Remove a technical field only when the PM marked it
internal and a specific handoff or wait is confirmed. When ownership is unclear, retain it as uncertain
with an optional prefill and one plain sentence explaining the impact. A suggestion is never an answer.
After a check, ask remaining user decisions once with a recommendation and impact. Preserve every
required choice on redraw and correct all IDs in a rejection before continuing.
Reuse confirmed answers from the applicable record. Do not request the same decision again.

## Common mistakes
- Open questions like "any other requirements?": the user does not know where to start. List likely directions to pick
  from instead.
- Splitting independent necessary questions across rounds, or adding questions merely to fill a batch.
- Questions in technical jargon: use the user's industry language.

## A handoff is not an owner decision

For an internal dependency, state the responsible role, missing evidence, approved scope and recovery condition.
Use the available staff check or wait for evidence. Do not make the owner relay messages between employees.
For an actual decision, give a nonempty questions list. Each item needs a unique id and plain text. Preserve the
original id in covers. A prefilled suggestion has a basis and still requires user action. Never infer consent from
a pasted list of incompatible alternatives. Mark mutually exclusive options with single_choice=true. Keep credential fields and model setup on their dedicated forms.

## Evidence before escalation

Treat evidence collection as team work. Do not ask the user to find a run ID, prove a handoff, relay a
maintainer's response, repeat an internal check or monitor a future event. Apply this rule equally to a new
question, a forwarded question, a revised card and a recovery message.

Use a normal Answer question for a specific user-held fact or document only when every condition below holds.

1. A specific missing fact or result blocks the next authorized action now.
2. No current, accessible record or authorized team check can supply it.
3. The user personally holds it or must obtain it through an action only they can take.
4. The same request has not already been answered or left open under unchanged conditions.

Ask for the smallest useful item. State why it matters, what was checked, why the user is needed and what will
resume. Combine independent user-owned items needed now. Keep other owners' work out of the user's form. Never
ask for secrets in a general form. Use the dedicated credential flow or the service’s own login flow.

If the missing input is a choice, present the recommendation and its consequence. If it is access or consent,
use the applicable approval path. A suggestion can help the user decide. Only a valid decision record can
settle a required user choice. Resolve each original question separately and pass verified facts to the
recipient with their sources. When no user item remains, use the available internal path.

When the user replies, acknowledge what arrived and identify only the unresolved difference. Treat a receipt
as a claim to verify. A reply expressing agreement does not establish that a file arrived. Receiving a file
does not change the user's instructions.
