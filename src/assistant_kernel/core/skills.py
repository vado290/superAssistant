"""Skills and shared context (docs/ROUND2_PLAN.md section 4–5).

A skill is ``<dir>/SKILL.md`` with YAML front matter; ``metadata.load`` says when Kernel loads it.
The package ``prompts/skills`` is the template set: Kernel copies it into a project when the project is
created, and from then on only the project's own copies are loaded: each agent has its own flat folder
``agents/<agent>/.agents/skills`` (ROUND5 D2), which is also where Codex finds them natively.
Shared context lives in the kernel vault (``knowledge/shared/*.md``) and is injected read-only into
every project by the same load rules.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

TEMPLATE_SKILLS = Path(__file__).parents[1] / "prompts" / "skills"
SHARED_CONTEXT_HOME = "kernel"        # the project whose vault holds knowledge/shared
SHARED_FILES = ("organization.md", "environment.md", "conventions.md")
PROJECT_DEFAULTS = {"capabilities": [], "delivery": "vault-files", "share_with_kernel": "improvements"}
NL = "\n"
_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.S)


@dataclass(frozen=True)
class Skill:
    name: str
    version: str
    description: str
    load: dict[str, Any]
    body: str
    path: Path
    template: dict[str, Any] = field(default_factory=dict)
    io: dict[str, list[str]] = field(default_factory=dict)   # ROUND4: {reads: [...], writes: [...]} artifact names

    @property
    def on_demand(self) -> bool:
        return bool(self.load.get("on_demand"))

    @property
    def label(self) -> str:
        return f"{self.name}@{self.version}"


def parse(path: Path) -> Skill:
    text = path.read_text("utf-8")
    match = _FRONT.match(text)
    front = (yaml.safe_load(match.group(1)) if match else None) or {}
    meta = front.get("metadata") or {}
    return Skill(name=str(front.get("name") or path.parent.name), version=str(meta.get("version") or "0"),
                 description=str(front.get("description") or ""), load=dict(meta.get("load") or {}),
                 body=(match.group(2) if match else text).strip(), path=path, template=dict(meta.get("template") or {}),
                 io={key: [str(x) for x in (meta.get("io") or {}).get(key) or []] for key in ("reads", "writes")}
                 if isinstance(meta.get("io"), dict) else {})


def matches(load: dict[str, Any], *, role: str, stage: str | None = None, purpose: str | None = None,
            capabilities: frozenset[str] = frozenset(), task_kind: str | None = None,
            project_kind: str = "business") -> bool:
    """roles, capabilities and task_kinds must hold; stages (PM stage turns) or purposes (other runs) either."""
    if load.get("disabled"):
        return False
    if load.get("project_kinds") and project_kind not in load["project_kinds"]:
        return False
    if load.get("roles") and role not in load["roles"]:
        return False
    if not set(load.get("capabilities") or ()) <= capabilities:
        return False
    if load.get("task_kinds") and task_kind not in load["task_kinds"]:
        return False
    stages, purposes = load.get("stages"), load.get("purposes")
    if not stages and not purposes:
        return True
    return bool((stage and stage in (stages or ())) or (purpose and purpose in (purposes or ())))


def _docs(folder: Path, pattern: str) -> list[Skill]:
    return [parse(p) for p in sorted(folder.glob(pattern)) if p.is_file()] if folder.is_dir() else []


MANAGING_AGENTS = ("pm", "supervisor")   # the project's own agents; each has its own skill folder (ROUND5 D2)


def agent_skill_dir(vault: Path, agent: str) -> Path:
    """An agent's flat skill folder. It is also the agent's working directory's `.agents/skills`, so Codex
    finds exactly these skills on its own; no folder above an agent's may hold `.agents/skills`."""
    return vault / "agents" / agent / ".agents" / "skills"


def project_skills(vault: Path, agent: str | None = None) -> list[Skill]:
    """One agent's skills, or every copy of every agent of the project (the same skill may appear once per agent)."""
    if agent is not None:
        return _docs(agent_skill_dir(vault, agent), "*/SKILL.md")
    return _docs(vault / "agents", "*/.agents/skills/*/SKILL.md")


SKILL_HOME = re.compile(r"^(product/)?agents/[^/]+/\.agents/skills/")
LAYOUT_SKIP = {"archive", "runs", "runtime", "data", ".git"}


def layout_problems(vault: Path, targets: list[str] = ()) -> list[str]:
    """Breaks of the folder rule (ROUND5 §3): `.agents/skills` only inside an agent's own folder, no AGENTS.md
    anywhere in the project. `targets` are project-relative paths a release is about to write."""
    problems = []
    for target in targets:
        if "/.agents/skills/" in f"/{target}" and not SKILL_HOME.match(target):
            problems.append(f"{target}: skills belong only under agents/<agent>/.agents/skills/")
        if target.rsplit("/", 1)[-1] == "AGENTS.md":
            problems.append(f"{target}: no AGENTS.md in a project (roles go in role.md, rules in skills)")
    for folder, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in LAYOUT_SKIP]
        relative = Path(folder).relative_to(vault).as_posix()
        relative = "" if relative == "." else relative + "/"
        if ".agents" in dirs and (Path(folder) / ".agents" / "skills").is_dir() \
                and not SKILL_HOME.match(f"{relative}.agents/skills/"):
            problems.append(f"{relative}.agents/skills: no skills at this level")
        if "AGENTS.md" in files:
            problems.append(f"{relative}AGENTS.md: no AGENTS.md in a project")
        dirs[:] = [d for d in dirs if d != ".agents"]
    return problems


def distinct(copies: list[Skill]) -> list[Skill]:
    """One copy per skill name (the first), for checks that judge a skill rather than each agent's copy."""
    seen: dict[str, Skill] = {}
    for copy in copies:
        seen.setdefault(copy.name, copy)
    return list(seen.values())


def template_skills() -> list[Skill]:
    return _docs(TEMPLATE_SKILLS, "*/SKILL.md")


def shared_context(data_root: Path) -> list[Skill]:
    folder = data_root / "vaults" / SHARED_CONTEXT_HOME / "knowledge" / "shared"
    documents = []
    for name in SHARED_FILES:
        path = folder / name
        if path.is_file():
            document = parse(path)
            if not document.load:
                default = parse(Path(__file__).parent / "shared_template" / name)
                document = replace(document, load=default.load)
            documents.append(document)
    return documents


def project_config(vault: Path) -> dict[str, Any]:
    """capabilities / delivery / share_with_kernel from project.yaml, with defaults."""
    path = vault / "project.yaml"
    data = (yaml.safe_load(path.read_text("utf-8")) or {}) if path.is_file() else {}
    config = {key: data.get(key, default) for key, default in PROJECT_DEFAULTS.items()}
    config["capabilities"] = frozenset(str(c) for c in config["capabilities"] or ())
    return config


@dataclass(frozen=True)
class Selection:
    always: tuple[Skill, ...]
    on_demand: tuple[Skill, ...]
    shared: tuple[Skill, ...]

    @property
    def labels(self) -> list[str]:
        return [s.label for s in (*self.always, *self.on_demand, *self.shared)]

    @property
    def files(self) -> list[Path]:
        return [s.path for s in (*self.always, *self.on_demand, *self.shared)]

    def render(self, vault: Path, *, native: bool = True) -> str:
        """Core skills in full. With `native` (the agent runs in its own folder) Codex lists the agent's other
        skills itself; otherwise (a code-delivery worktree) Kernel lists the on-demand ones with their paths."""
        parts = []
        if self.always:
            parts.append("## Skills\n\n" + "\n\n".join(f"### Skill {s.name} ({s.version})\n\n{s.body}" for s in self.always))
        if self.on_demand and native:
            parts.append('## Selected native skills (open when needed)\n\n' + '\n'.join(
                f'- {skill.name}: {skill.description}' for skill in self.on_demand))
        if self.on_demand and not native:
            lines = [f"- {s.name}: {s.description} (full text: `{s.path.relative_to(vault).as_posix()}`)" for s in self.on_demand]
            parts.append("## Skills on demand (read the full text with vault_read_text when you need one)\n\n" + "\n".join(lines))
        if self.shared:
            parts.append("## Shared background (maintained by kernel, read-only; the project charter wins where they "
                         "conflict)\n\n"
                         + "\n\n".join(s.body for s in self.shared))
        return "\n\n".join(parts)


def select(vault: Path, data_root: Path, **context: Any) -> Selection:
    """The skills of the agent named by `role` (its own folder) that its load rules pick for this run."""
    handbook = Path(__file__).parents[1] / 'prompts' / 'core' / 'employee-handbook.md'
    baseline = Skill('employee-operating-rules', '1', 'Common operating rules', {},
                     handbook.read_text('utf-8').strip(), handbook)
    chosen = [baseline, *(s for s in project_skills(vault, context['role']) if matches(s.load, **context))]
    shared = [s for s in shared_context(data_root) if matches(s.load, **context)]
    def deferred(skill):
        return skill.on_demand or context.get("stage") in (skill.load.get("on_demand_stages") or ())

    return Selection(always=tuple(s for s in chosen if not deferred(s)),
                     on_demand=tuple(s for s in chosen if deferred(s)), shared=tuple(shared))


def digest(paths: list[Path]) -> str:
    h = hashlib.sha256(b"core-skills.v2\0")
    files = set(paths)
    for path in paths:
        if path.name == "SKILL.md":
            for folder in ("references", "scripts"):
                for support in (path.parent / folder).rglob("*"):
                    if support.is_symlink():
                        raise ValueError("skill support files cannot be symbolic links")
                    if support.is_file() and "__pycache__" not in support.parts and not any(part.startswith(".") for part in support.relative_to(path.parent).parts):
                        files.add(support)
    for path in sorted(files):
        h.update(path.as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def body_sha(body: str) -> str:
    """Legacy body-only fingerprint; not sufficient to prove that metadata was never edited."""
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _content_sha(path: Path) -> str:
    """Fingerprint SKILL.md's body and all YAML metadata except our own installation stamp."""
    text = path.read_text("utf-8")
    match = _FRONT.match(text)
    front = (yaml.safe_load(match.group(1)) if match else None) or {}
    if isinstance(front.get("metadata"), dict):
        front["metadata"].pop("template", None)
    content = yaml.safe_dump(front, allow_unicode=True, sort_keys=True) + "\0" + (match.group(2) if match else text).strip()
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _install(skill: Skill, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(skill.path.parent, target)
    text = (target / "SKILL.md").read_text("utf-8")
    stamp = (f'  template: {{name: {skill.name}, version: "{skill.version}", sha: "{body_sha(skill.body)}", '
             f'content_sha: "{_content_sha(target / "SKILL.md")}", support_sha: "{_support_sha(target)}"}}')
    text = re.sub(r"(\nmetadata:\n)", lambda m: m.group(1) + stamp + NL, text, count=1)
    (target / "SKILL.md").write_text(text, "utf-8", newline="\n")


def template_agents(skill: Skill) -> list[str]:
    """The project agents a template skill is for (its load.roles; no roles means both)."""
    roles = skill.load.get("roles") or MANAGING_AGENTS
    return [agent for agent in (*MANAGING_AGENTS, 'requirements','design','build','review','release') if agent in roles]


def applies(skill: Skill, capabilities: frozenset[str], project_kind: str = "business") -> bool:
    """Whether a template belongs in a project: its capabilities hold and, when it names project_kinds (a method
    for one kind of project, e.g. chief_of_staff), the project is of that kind (the database kind, never a file)."""
    kinds = skill.load.get("project_kinds")
    return set(skill.load.get("capabilities") or ()) <= capabilities and (not kinds or project_kind in kinds)


def install_templates(vault: Path, capabilities: frozenset[str], project_kind: str = "business") -> list[str]:
    """Copy the template skills a project can use into each agent's own folder, recording their origin.
    Existing copies stay. Returns "<agent>/<skill>" for each copy made."""
    installed = []
    for skill in template_skills():
        if not applies(skill, capabilities, project_kind):
            continue
        for agent in template_agents(skill):
            if agent not in MANAGING_AGENTS and not (vault/'agents'/agent/'config.yaml').is_file():
                continue
            target = agent_skill_dir(vault, agent) / skill.name
            if target.exists():
                continue
            _install(skill, target)
            installed.append(f"{agent}/{skill.name}")
    return installed


# Artifacts the platform produces or the user provides: reading them needs no writing skill.
PLATFORM_ARTIFACTS = {"digest", "change_stream", "state_ledger", "template_updates", "user_answers", "shared_context",
                      "user_profile"}   # user_profile: Kernel files it from the requirements document


def collaboration_gaps(vault: Path) -> list[str]:
    """Broken links between the project's skills by their `io` metadata: an artifact some skill writes but none
    reads, or one some skill reads but none writes (ROUND4 R4.5). Skills without `io` are not judged."""
    active = [s for s in distinct(project_skills(vault)) if s.io and not s.load.get("disabled")]
    reads = {a: [s.name for s in active if a in s.io.get("reads", [])] for s in active for a in s.io.get("reads", [])}
    writes = {a: [s.name for s in active if a in s.io.get("writes", [])] for s in active for a in s.io.get("writes", [])}
    gaps = [f"{a}: written by {', '.join(w)}, but no skill reads it" for a, w in writes.items() if a not in reads]
    gaps += [f"{a}: {', '.join(r)} read it, but no skill writes it" for a, r in reads.items()
             if a not in writes and a not in PLATFORM_ARTIFACTS]
    return sorted(gaps)


def template_updates(vault: Path) -> list[dict[str, str]]:
    """Project skill copies whose template has a newer version (copies the project edited are never overwritten;
    the weekly review decides what to adopt)."""
    templates = {s.name: s for s in template_skills()}
    updates, seen = [], set()
    for copy in project_skills(vault):
        template = templates.get(copy.name)
        if template and (_content_sha(template.path) != _content_sha(copy.path) or
                         _support_files(copy.path.parent) != _support_files(template.path.parent)) and (copy.name, copy.version) not in seen:
            seen.add((copy.name, copy.version))
            changelog = re.findall(r'^\s*-\s*"(.+?)"\s*$', template.path.read_text("utf-8"), re.M)[:2]
            updates.append({"name": copy.name, "copy": copy.version, "template": template.version,
                            "changes": "; ".join(changelog) or "(no changelog)"})
    return updates


def _support_files(folder: Path) -> dict[str, str]:
    """Without a full-tree baseline, differing support files must be preserved for explicit adoption."""
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file() and p.name != "SKILL.md"
            and not any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(folder).parts)}


def _support_sha(folder: Path) -> str:
    return hashlib.sha256(json.dumps(_support_files(folder), sort_keys=True).encode()).hexdigest()


def refresh_unmodified(vault: Path, known: dict[str, str] | None = None) -> tuple[list[str], list[str]]:
    """Refresh proven-unmodified copies; return refreshed names and conservatively kept names.

    Only for Kernel rollouts: both body and metadata must match the content fingerprint recorded at install.
    Legacy copies without that baseline are kept, even if their body matches. ``known`` remains accepted for
    caller compatibility, but legacy body-only fingerprints cannot authorize replacement.
    """
    templates = {s.name: s for s in template_skills()}
    refreshed, kept = [], []
    for copy in project_skills(vault):
        template = templates.get(copy.name)
        if template is None:
            continue
        support = _support_files(copy.path.parent)
        template_support = _support_files(template.path.parent)
        baseline_support = copy.template.get("support_sha")
        # Legacy copies with no support files cannot contain customized support.
        support_unmodified = (_support_sha(copy.path.parent) == baseline_support if baseline_support else not support)
        if support != template_support and not support_unmodified:
            kept.append(copy.name)
            continue
        if _content_sha(copy.path) == _content_sha(template.path) and support == template_support:
            continue
        baseline = copy.template.get("content_sha")
        unmodified = bool(baseline) and _content_sha(copy.path) == baseline
        if unmodified:
            _install(template, copy.path.parent)
            refreshed.append(copy.name)
        else:
            kept.append(copy.name)
    return refreshed, kept


def template_fingerprint() -> str:
    """Content identity for same-version rollouts, including skill support files."""
    h = hashlib.sha256(b"skill-template-set.v1\0")
    for path in sorted(TEMPLATE_SKILLS.rglob("*")):
        if path.is_file() and not any(p.startswith(".") or p == "__pycache__" for p in path.relative_to(TEMPLATE_SKILLS).parts):
            h.update(path.relative_to(TEMPLATE_SKILLS).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


OFFERED = "runtime/skill-templates.json"   # which template skills Kernel has already given the project


def offered(vault: Path) -> dict[str, Any] | None:
    path = vault / OFFERED
    return json.loads(path.read_text("utf-8")) if path.is_file() else None


def sync_templates(vault: Path, capabilities: frozenset[str], version: str,
                   project_kind: str = "business") -> dict[str, list[str]]:
    """Kernel rollout (once per Kernel version): install template skills the project has never been given and
    bring copies it never edited up to date. A skill the project removed after being given it stays removed;
    edited copies are left alone (the weekly review lists them). Returns what changed."""
    record = offered(vault) or {}
    known = set(record.get("offered") or [])
    applicable = [t for t in template_skills() if applies(t, capabilities, project_kind)]
    pairs = set(record.get('offered_roles', ()))
    legacy = 'offered_roles' not in record
    definitions = []
    if project_kind == 'business' and project_config(vault)['delivery'] == 'vault-files':
        from assistant_kernel.core.personnel import install_stage_definitions
        definitions = install_stage_definitions(vault, vault.name)
    installed = []
    for template in applicable:
        for agent in template_agents(template):
            if agent not in MANAGING_AGENTS and not (vault/'agents'/agent/'config.yaml').is_file():
                continue
            pair = f'{agent}/{template.name}'
            # Legacy records cannot distinguish a deliberate removal from a missing install.
            # Preserve ambiguous removals for explicit adoption.
            previously_offered = pair in pairs or (legacy and template.name in known)
            target = agent_skill_dir(vault, agent) / template.name
            if not previously_offered and not target.exists():
                _install(template, target)
                installed.append(pair)
            pairs.add(pair)
    refreshed, kept = refresh_unmodified(vault)
    path = vault / OFFERED
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"kernel_version": version, "template_fingerprint": template_fingerprint(), "offered_roles": sorted(pairs), "offered": sorted(known | {t.name for t in applicable})},
                               ensure_ascii=False, indent=2), "utf-8")
    return {"installed": installed, "definitions": definitions, "refreshed": sorted(set(refreshed)), "kept": sorted(set(kept))}


# ------------------------------------------------------------------ shared-context sections

def _heading(line: str) -> tuple[int, str] | None:
    match = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
    return (len(match.group(1)), match.group(2)) if match else None


def _title(text: str) -> str:
    """Heading text without leading numbering ("10 ", "3.", "二、") and trailing notes in brackets."""
    text = re.sub(r"^[\d.、一二三四五六七八九十]+\s*", "", text.strip().lstrip("#").strip())
    return re.split(r"[（(]", text, maxsplit=1)[0].strip()


def title_variants(title: str) -> frozenset[str]:
    """The comparable forms of a heading: for a Kernel-read heading (given by its key or any language's spelling)
    every language's spelling, otherwise just this title (ROUND6)."""
    from assistant_kernel.core import i18n
    wanted = _title(title).casefold()
    for key, texts in i18n.heading_keys().items():
        forms = {_title(text).casefold() for text in texts}
        if wanted == key.casefold() or wanted in forms:
            return frozenset(forms)
    return frozenset({wanted})


def section_bounds(lines: list[str], title: str) -> tuple[int, int, int] | None:
    """(heading index, body start, end) of the first heading with this title (numbering, notes, case and the
    language of a Kernel-read heading ignored)."""
    wanted = title_variants(title)
    for index, line in enumerate(lines):
        head = _heading(line)
        if head and _title(head[1]).casefold() in wanted:
            level, end = head[0], len(lines)
            for later in range(index + 1, len(lines)):
                other = _heading(lines[later])
                if other and other[0] <= level:
                    end = later
                    break
            return index, index + 1, end
    return None


def section_text(markdown: str, title: str) -> str:
    lines = markdown.splitlines()
    bounds = section_bounds(lines, title)
    return NL.join(lines[bounds[1]:bounds[2]]).strip() if bounds else ""


def replace_section(markdown: str, title: str, content: str) -> str:
    """Replace a section's body (keeping its heading); a missing section is added at the end."""
    lines = markdown.rstrip().splitlines()
    bounds = section_bounds(lines, title)
    body = ["", content.strip(), ""]
    if bounds is None:
        return NL.join(lines + ["", f"## {title.strip()}"] + body).rstrip() + NL
    return NL.join(lines[:bounds[1]] + body + lines[bounds[2]:]).rstrip() + NL


def shared_path(data_root: Path, file: str) -> Path:
    if file not in SHARED_FILES:
        raise ValueError(f"shared context file must be one of {', '.join(SHARED_FILES)}")
    return data_root / "vaults" / SHARED_CONTEXT_HOME / "knowledge" / "shared" / file


def shared_section(data_root: Path, file: str, title: str) -> str:
    try:
        path = shared_path(data_root, file)
    except ValueError:
        return ""
    return section_text(path.read_text("utf-8"), title) if path.is_file() else ""
