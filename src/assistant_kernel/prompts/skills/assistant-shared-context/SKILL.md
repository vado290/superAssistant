---
name: assistant-shared-context
description: Maintain Kernel's single shared background source (organisation and user, technical environment, working conventions) — read it everywhere, propose bounded updates for user approval, and never write keys.
metadata:
  version: "1.5.0"
  load: {roles: [pm, supervisor], capabilities: [shared_context], project_kinds: [chief_of_staff]}
  changelog:
    - "1.5.0 2026-11-20 Clarify ownership and revision of durable project context"
    - "1.4.0 2026-11-20 Assign maintenance of all shared sections to Chief of Staff"
    - "1.3.0 2026-11-18 Keep one Kernel-owned source; Chief of Staff reads all shared files and proposes organization/user updates, while Kernel remains the sole writer"
    - "1.2.0 2026-10-23 Written in English, the skills' source language; the shared marker is recognised in every supported language (ROUND6, 0.46.0)"
    - "1.1.0 2026-10-19 Background facts other projects marked as shared are listed by Kernel as candidates; adopted ones are proposed section by section (memory improvement, 0.45.5)"
    - "1.0.0 2026-10-16 First version: shared facts every agent uses need someone to maintain them, and every change needs the user's confirmation"
---

# Maintaining the shared background

## What the shared background is
Three files under `knowledge/shared/` in kernel's vault, which Kernel injects (read-only) into every project agent's
context as the occasion requires:
- `organization.md` organisation and user: the organisation, industry and niche, business model, the user's own role and
  decision rights, communication preferences;
- `environment.md` technical environment: development machine, Docker containers and path mapping, database, model
  services, Discord, remote hosts and their purposes, deployment targets and methods;
- `conventions.md` working conventions: language, code and commit rules, the deployment process, security rules.

Every agent works by these facts, so one wrong entry affects every project. That is why every change needs the user's
approval.

## What belongs here
- Yes: facts that hold for two or more projects and are fairly stable. For example "finished services deploy to remote
  host B (alias prod-1)".
- No: facts about one project only (they go in that project's charter); temporary states (for example "the server is in
  maintenance today"); routing information (routing comes from each project's charter).
- **Never keys, passwords, tokens or private keys**: describe hosts by alias and purpose, and credentials only by where
  they are stored and what they are called. When a user's message contains such things, do not copy them, and remind the
  user they should not appear in chat.

## Ownership and scope
- Kernel stores the only copy under `knowledge/shared/` and is the only writer after the user approves the card.
- Every project reads the injected shared background when its load rules apply; this is read-only context, not project-content access.
- Only the Chief of Staff Supervisor proposes section updates across all three files. Other projects can recommend a change to the user for CoS review.
- CoS private notes and project archives never become shared automatically, and shared files never become a second user-profile archive.

## Proposing an update (propose_shared_update)
1. Decide which file and section it belongs to; read the current content first to avoid duplicates or conflicts.
2. Write the section's **complete new content** (Kernel replaces the whole section with it), each fact ending with its
   source and the date it was verified, for example "(user 2026-10-16)", "(verified: docker ps 2026-10-16)". Write it in
   the user's language.
3. Say why: what the user said, or where it was found.
4. When it conflicts with existing content, name the old and the new statement and let the user confirm which holds.
5. One section per update; when several need changing, propose them one at a time so the user can confirm each.

## Where the information comes from
- facts the user explicitly supplies to CoS;
- authorized handoff notes and observations from permitted Project Access views. Ask for confirmation when a project-specific fact might apply more widely.

## Regular checks
In reviews, check entries not verified for more than 90 days: verify and re-date those you can verify with tools; list
the others for the user to confirm.

## Maintaining project context
Use the current section supplied by Kernel when finalizing a replacement. Preserve applicable exceptions, cite the source and confirmation date, and state the scope. After a conflict, prepare a fresh proposal using the latest section.
