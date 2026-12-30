"""Operation mode: real temporary database transitions and executor artifact evidence."""
import hashlib
import pytest
from psycopg.types.json import Jsonb

from assistant_kernel.core import drafts, machine, operations, rules
from assistant_kernel.core.db import one
from assistant_kernel.core.dispatch import ExecutionContext
from assistant_kernel.core.executors.pm import execute_pm
from .sim import next_step, pm, report


async def start_operation(kernel, goal="Analyze project data", **origin):
    kernel.triage = True
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.projects SET settings=settings || %s WHERE project_id='p1'",
                        (Jsonb({"operation_execution": True}),))
    received = await kernel.receive("p1", role="pm", text=goal, **origin)
    run = await kernel.claim("worker", run_types=("triage",))
    await kernel.complete(run, {"decision": "start_task", "goal": goal, "execution_mode": "operation"})
    async with kernel.db.tx() as c:
        return await one(c, "SELECT * FROM core.tasks WHERE project_id='p1' ORDER BY created_at DESC LIMIT 1")


async def test_operation_report_finishes_without_card_or_baseline_change(kernel, kernel_settings, fake_harness, project_files, sim):
    task = await start_operation(kernel)
    assert task["state"] == "pm" and task["stage"] == "operate" and task["track"] == "quick"
    def produce(request):
        assert request.sandbox == "workspace-write" and request.bounded_workspace
        assert not request.multi_agent_enabled
        assert not {"host_submit", "get_credential", "kernel_model_call"} & set(request.scoped_tools)
        (request.cwd / "result.csv").write_text("value\n3\n", "utf-8")
        sha = hashlib.sha256((request.cwd / 'result.csv').read_bytes()).hexdigest()
        return {"outcome": "completed", "summary": "Total 3", "document": {
            "kind": "operation_report", "markdown": f"# Result\nInput 1+2, total 3.\n```yaml\noperation_artifacts:\n- path: result.csv\n  sha256: {sha}\n```"}}
    fake_harness.script("pm", produce)
    run = await kernel.claim("worker", run_types=("pm_turn",))
    result = await execute_pm(run, ExecutionContext(kernel, {"settings": kernel_settings, "harness": fake_harness}))
    await kernel.complete(run, result)
    done = await kernel.get_task(task["task_id"])
    assert done["state"] == "completed"
    artifact = done["documents"]["operation_report"]["artifacts"][0]
    assert (project_files / artifact["path"]).read_text() == "value\n3\n"
    assert artifact["sha256"] and not done["approvals"]
    assert await sim.item("p1") is None
    async with kernel.db.tx() as c:
        row = await one(c, "SELECT operational_baseline FROM core.projects WHERE project_id='p1'")
        assert not row["operational_baseline"]
    await sim.assert_consistent()


async def test_operation_brief_build_validate_final_release_card(kernel, sim):
    task = await start_operation(kernel, "Add a statistics script")
    scope = {"effect": "maintained_files", "targets": ["product/stats.py"], "verification": "Check sum and empty input"}
    sim.script("pm_turn", pm("completed", report=report("task_contract", "brief", operation_scope=scope)))
    sim.script("supervisor:evaluate", next_step("build"), next_step("release"))
    await sim.step(); await sim.step()
    current = await sim.task(task["task_id"])
    assert current["stage"] == "build" and current["state"] == "pm"
    assert operations.authorized(current) and not current["approvals"]
    assert await sim.item("p1") is None
    sim.script("pm_turn", pm("ready_for_validation", report=report("implementation_report", "impl", bundle_sha="bundle")))
    sim.script("validation", {"passed": True, "report": "sum and empty input pass"})
    await sim.drain()
    item = await sim.item("p1")
    assert item["content"]["decision"] == "release"
    assert not (await sim.task(task["task_id"]))["approvals"]
    await kernel.act("p1", item["item_id"], "approve")
    current = await sim.task(task["task_id"])
    assert current["state"] == "publishing" and set(current["approvals"]) == {"release"}


async def test_waiting_independent_chat_preserves_question_card(kernel, sim):
    task = await start_operation(kernel)
    sim.script("pm_turn", pm("needs_input", questions=[{"id": "period", "text": "Which period?"}]))
    await sim.step()
    sim.script("supervisor:evaluate", dict(decision="ask_user", question_routes=[dict(covers=["period"], route="user")]))
    await sim.step()
    item = await sim.item("p1")
    receipt = await kernel.receive("p1", role="pm", text="What else is running?")
    assert receipt["action"] == "triage"
    run = await kernel.claim("worker", run_types=("triage",))
    await kernel.complete(run, {"decision": "chat", "reply": "One task is waiting for its period."})
    assert (await sim.item("p1"))["item_id"] == item["item_id"]
    async with kernel.db.tx() as c:
        row = await one(c, "SELECT task_id FROM core.messages WHERE direction='inbound' ORDER BY created_at DESC LIMIT 1")
        assert row["task_id"] is None
    await sim.assert_consistent()


async def test_explicit_daily_false_keeps_standard_task(kernel):
    kernel.triage = True
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.projects SET settings=%s WHERE project_id='p1'",
                        (Jsonb({"operation_execution": True, "daily_operations": False}),))
    await kernel.receive("p1", role="pm", text="Analyze")
    run = await kernel.claim("worker", run_types=("triage",))
    await kernel.complete(run, {"decision": "start_task", "goal": "Analyze", "execution_mode": "operation"})
    async with kernel.db.tx() as c:
        task = await one(c, "SELECT * FROM core.tasks WHERE project_id='p1'")
    assert task["execution_mode"] == "standard" and task["stage"] == "requirements"


@pytest.mark.parametrize("target", ["../outside.py", "/tmp/out", "runtime/key.json", "jobs.yaml", "agents/pm/config.yaml", "src/assistant_kernel/core/sql/0017.sql", "*.py"])
def test_operation_scope_rejects_privileged_or_unbounded_targets(target):
    with pytest.raises(ValueError):
        operations.scope_from_markdown(f"```yaml\noperation_scope:\n  effect: maintained_files\n  targets: ['{target}']\n  verification: test\n```\n")


def test_authority_changes_with_brief_and_targets():
    scope = operations.scope_from_markdown("```yaml\noperation_scope:\n  effect: maintained_files\n  targets: [product/stats.py]\n  verification: sums\n```\n")
    task = {"kind": "delivery", "execution_mode": "operation", "stage": "operate", "track": "quick", "source_message_id": "message", "documents": {"task_contract": {"sha256": "first", "operation_scope": scope}}, "approvals": {}}
    assert rules.move_error(task, "build")
    task["documents"]["operation_authority"] = operations.authority(task)
    assert rules.move_error(task, "build") is None
    operations.check_targets(task, ["product/stats.py"])
    with pytest.raises(PermissionError):
        operations.check_targets(task, ["product/other.py"])
    task["documents"]["task_contract"]["sha256"] = "changed"
    assert not operations.authorized(task)
    assert drafts.editable("operate", task) == {"task_contract", "operation_report", "working_notes"}
    assert drafts.editable("operate", {"kind": "evolution"}) == {"improvement_proposal", "working_notes"}


async def test_scope_expansion_requires_current_brief_confirmation(kernel, sim):
    task = await start_operation(kernel)
    scope = {"effect": "maintained_files", "targets": ["product/a.py"], "verification": "test"}
    sim.script("pm_turn", pm("completed", report=report("task_contract", "one", operation_scope=scope)))
    sim.script("supervisor:evaluate", next_step("build"))
    await sim.step(); await sim.step()
    sim.script("pm_turn", pm("return_to_requirements"))
    sim.script("supervisor:evaluate", next_step("operate"))
    await sim.step(); await sim.step()
    expanded = {**scope, "targets": ["product/a.py", "product/b.py"]}
    sim.script("pm_turn", pm("completed", report=report("task_contract", "two", operation_scope=expanded)))
    sim.script("supervisor:evaluate", next_step("build"))
    await sim.step(); await sim.step()
    item = await sim.item("p1")
    assert item["kind"] == "next_step" and item["content"]["operation_authority"]["contract_sha"] == "two"
    assert not operations.authorized(await sim.task(task["task_id"]))
    await kernel.act("p1", item["item_id"], "execute")
    assert operations.authorized(await sim.task(task["task_id"]))
    assert not (await sim.task(task["task_id"]))["approvals"]


async def test_last_budget_turn_can_validate_and_user_can_extend_budget(kernel, sim):
    task = await start_operation(kernel)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.tasks SET turn_count=7 WHERE task_id=%s", (task["task_id"],))
    sim.script("pm_turn", pm("completed"))
    await sim.step()
    item = await sim.item("p1")
    assert item["content"]["questions"][0]["id"] == "operation_limit"
    await kernel.act("p1", item["item_id"], "submit", {"answers": {"operation_limit": "Continue"}})
    assert operations.within_budget(await sim.task(task["task_id"]))
    scope = {"effect": "maintained_files", "targets": ["product/a.py"], "verification": "test"}
    sim.script("pm_turn", pm("completed", report=report("task_contract", "brief", operation_scope=scope)))
    sim.script("supervisor:evaluate", next_step("build"))
    await sim.step(); await sim.step()
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.tasks SET turn_count=15 WHERE task_id=%s", (task["task_id"],))
    sim.script("pm_turn", pm("ready_for_validation", report=report("implementation_report", "impl", bundle_sha="candidate")))
    await sim.step()
    assert (await sim.task(task["task_id"]))["state"] == "validating"
    sim.script("validation", {"passed": True, "report": "passed"})
    await sim.step()
    validated = await sim.task(task["task_id"])
    assert rules.validated_bundle(validated) == "candidate"
    validated["documents"]["task_contract"]["sha256"] = "revised"
    assert rules.validated_bundle(validated) is None


async def test_brief_edited_through_draft_is_submitted(kernel, kernel_settings, fake_harness, project_files):
    task = await start_operation(kernel)
    def produce(request):
        drafts.save(kernel_settings, "p1", str(task["task_id"]), "task_contract",
                    "# Brief\n```yaml\noperation_scope:\n  effect: maintained_files\n  targets: [product/a.py]\n  verification: test\n```", None)
        return {"outcome": "completed", "summary": "Brief ready"}
    fake_harness.script("pm", produce)
    run = await kernel.claim("worker", run_types=("pm_turn",))
    result = await execute_pm(run, ExecutionContext(kernel, {"settings": kernel_settings, "harness": fake_harness}))
    assert result["report"]["kind"] == "task_contract"
    assert result["report"]["operation_scope"]["targets"] == ["product/a.py"]


async def test_analysis_carries_prior_artifacts_into_fresh_session(kernel, kernel_settings, fake_harness, project_files, sim):
    task = await start_operation(kernel)
    def intermediate(request):
        (request.cwd / "intermediate.csv").write_text("value\n3\n", "utf-8")
        return {"outcome": "needs_input", "summary": "Data prepared", "questions": [{"id": "label", "text": "Which label?"}]}
    fake_harness.script("pm", intermediate)
    run = await kernel.claim("worker", run_types=("pm_turn",))
    ctx = ExecutionContext(kernel, {"settings": kernel_settings, "harness": fake_harness})
    await kernel.complete(run, await execute_pm(run, ctx))
    sim.script("supervisor:evaluate", dict(decision="ask_user", question_routes=[dict(covers=["label"], route="user")]))
    await sim.step()
    await kernel.act("p1", (await sim.item("p1"))["item_id"], "submit", {"answers": {"label": "Total"}})
    def finish(request):
        assert request.physical_session_id is None
        assert "intermediate.csv" in request.prompt
        return {"outcome": "completed", "document": {"kind": "operation_report", "markdown": "# Total\n3, checked against input."}}
    fake_harness.script("pm", finish)
    run = await kernel.claim("worker", run_types=("pm_turn",))
    result = await execute_pm(run, ctx)
    assert result["report"]["artifacts"] == []
    assert list((project_files / 'runs' / str(task['task_id']) / 'operation').rglob('intermediate.csv'))
    await kernel.complete(run, result)
    assert (await sim.task(task["task_id"]))["state"] == "completed"


def test_support_file_changes_invalidate_skill_fingerprint(tmp_path):
    from assistant_kernel.core.skills import digest
    skill = tmp_path / "SKILL.md"
    skill.write_text("# A method", "utf-8")
    support = tmp_path / "references" / "method.md"
    support.parent.mkdir()
    support.write_text("first", "utf-8")
    before = digest([skill])
    support.write_text("second", "utf-8")
    assert digest([skill]) != before
    before = digest([skill])
    support.unlink()
    assert digest([skill]) != before


@pytest.mark.parametrize("kind,caps,expected,excluded", [
    ("kernel", frozenset({"kernel_maintenance"}), "assistant-kernel-maintenance", "assistant-chief-of-staff"),
    ("chief_of_staff", frozenset(), "assistant-chief-of-staff", "assistant-kernel-maintenance"),
    ("business", frozenset(), "assistant-operation", "assistant-chief-of-staff"),
])
def test_project_methods_are_selected_by_identity(tmp_path, kind, caps, expected, excluded):
    from assistant_kernel.core import skills
    skills.install_templates(tmp_path, caps, project_kind=kind)
    selected = skills.select(tmp_path, tmp_path, role="pm", stage="operate", capabilities=caps, project_kind=kind, task_kind="delivery")
    names = {s.name for s in (*selected.always, *selected.on_demand)}
    assert expected in names and excluded not in names
    assert "assistant-capability-maintenance" in names


def test_template_support_update_preserves_customized_copy(tmp_path, monkeypatch):
    from assistant_kernel.core import skills
    templates = tmp_path / "templates"
    folder = templates / "method"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text('---\nname: method\nmetadata:\n  version: "1"\n  load: {roles: [pm]}\n---\n# Method\n', "utf-8")
    monkeypatch.setattr(skills, "TEMPLATE_SKILLS", templates)
    vault = tmp_path / "vault"
    skills.sync_templates(vault, frozenset(), "1")
    ref = folder / "references" / "method.md"
    ref.parent.mkdir()
    ref.write_text("new method", "utf-8")
    result = skills.sync_templates(vault, frozenset(), "2")
    assert "method" in result["refreshed"]
    copy = skills.agent_skill_dir(vault, "pm") / "method" / "references" / "method.md"
    assert copy.read_text() == "new method"
    copy.write_text("custom project method", "utf-8")
    ref.write_text("new public method", "utf-8")
    result = skills.sync_templates(vault, frozenset(), "3")
    assert "method" in result["kept"] and copy.read_text() == "custom project method"


def test_bound_candidate_scope_uses_approved_commit(monkeypatch):
    from assistant_kernel.core.executors.delivery import operation_changes
    calls = []
    def fake_git(*args, **kwargs):
        calls.append(args)
        return "product/approved.py"
    monkeypatch.setattr("assistant_kernel.core.gitdelivery.git", fake_git)
    from pathlib import Path
    code = {"main": "main", "workspaces": Path("/work")}
    assert operation_changes(None, "p", "t", code, "git:approved-sha") == ["product/approved.py"]
    assert calls[0][-1] == "approved-sha" and "HEAD" not in calls[0]


def test_operation_tool_configuration_cannot_be_widened():
    from assistant_kernel.core.executors.common import OPERATION_READ_ONLY_TOOLS as READ_ONLY_TOOLS, effective_tools
    assert not {"host_submit", "get_credential", "kernel_model_call"} & set(effective_tools(READ_ONLY_TOOLS, []))
    assert "read_authorized_file" not in effective_tools(READ_ONLY_TOOLS, [])


def test_native_discovery_disables_unselected_and_bundled_skills(tmp_path):
    from assistant_kernel.harness.codex_cli import bundled_skills_off
    bundled = tmp_path / "skills" / ".system" / "system-method" / "SKILL.md"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("# system", "utf-8")
    flags = bundled_skills_off(tmp_path, ("/project/excluded/SKILL.md",), ("/project/selected/SKILL.md",))
    assert str(bundled).replace("\\", "\\\\") in flags[1]
    assert "/project/excluded/SKILL.md" in flags[1]
    assert "/project/selected/SKILL.md" not in flags[1]


async def test_cancelled_operation_discards_old_result_and_starts_next(kernel, sim):
    task = await start_operation(kernel)
    old = await kernel.claim("worker", run_types=("pm_turn",))
    await kernel.receive("p1", role="pm", text="Analyze another dataset")
    triage = await kernel.claim("triage-worker", run_types=("triage",))
    await kernel.complete(triage, {"decision": "new_work", "execution_mode": "operation",
                                  "propose_new_task": {"goal": "Analyze another dataset"}})
    async with kernel.db.tx() as c:
        queued = await one(c, "SELECT * FROM core.tasks WHERE project_id='p1' AND state='queued'")
    assert queued and queued["execution_mode"] == "operation"
    await kernel.cancel_task(task["task_id"])
    await kernel.complete(old, pm("completed", report=report("operation_report", "stale", operation_checked=True)))
    assert (await sim.task(task["task_id"]))["state"] == "cancelled"
    assert (await sim.task(queued["task_id"]))["state"] == "pm"
    await sim.assert_consistent()


async def test_major_operation_escalates_with_same_task_and_source(kernel, sim):
    task = await start_operation(kernel, "A change now requires a migration")
    sim.script("pm_turn", pm("return_to_requirements", summary="Migration requires full design"))
    await sim.step()
    current = await sim.task(task["task_id"])
    assert (current["execution_mode"], current["stage"], current["state"]) == ("operation", "operate", "supervising")
    sim.script("supervisor:evaluate", next_step("requirements"), next_step("requirements"))
    await sim.step()
    item = await sim.item("p1")
    assert item["content"]["track"] == "full" and not item["content"]["approve"]
    await kernel.act("p1", item["item_id"], "revise", {"text": "Keep the verified evidence"})
    await sim.step()
    revised = await sim.item("p1")
    assert revised["item_id"] != item["item_id"]
    assert (await sim.task(task["task_id"]))["stage"] == "operate"
    await kernel.act("p1", revised["item_id"], "execute")
    current = await sim.task(task["task_id"])
    assert current["execution_mode"] == "standard" and current["track"] == "full"
    assert current["stage"] == "requirements" and current["state"] == "pm"
    assert current["source_message_id"] == task["source_message_id"]
    assert not current["approvals"]
    await sim.assert_consistent()


def test_operation_brief_cannot_authorize_external_model_setup():
    task = {"kind": "delivery", "execution_mode": "operation", "source_message_id": "user-message",
            "documents": {"task_contract": {"sha256": "brief", "operation_scope": {
                "effect": "maintained_files", "targets": ["product/a.py"], "verification": "test"},
                "model_plan": [{"purpose": "new-external-call"}]}}}
    with pytest.raises(ValueError, match="standard approved design"):
        operations.authority(task)


@pytest.mark.parametrize("mixed", [True, False])
async def test_operation_separates_technical_check_from_user_choice(kernel, sim, mixed):
    from assistant_kernel.core import cards
    task = await start_operation(kernel)
    questions = [{"id": "tech", "text": "Find runtime log", "handoff": "internal"}]
    if mixed:
        questions.append({"id": "scope", "text": "Choose product", "handoff": "user"})
    sim.script("pm_turn", pm("needs_input", questions=questions))
    await sim.step()
    run = await kernel.claim("worker")
    assert run["input"]["reason"] == "pm_questions" and run["input"]["pm_questions"] == questions
    routes = [dict(covers=["tech"], route="internal", producer="Maintenance",
                   receipt_kind="internal", condition="Maintenance")]
    if mixed:
        routes.append(dict(covers=["scope"], route="user"))
    await kernel.complete(run, dict(decision="wait_for_receipt", receipt_kind="internal",
                                    condition="Maintenance", question_routes=routes))
    item = await sim.item("p1")
    assert item["content"]["question_batch"]["question_routes"] == routes
    if mixed:
        assert item["content"]["questions"] == [dict(questions[1], covers=["scope"], required=True)]
        with pytest.raises(ValueError, match="scope"):
            await kernel.act("p1", item["item_id"], "submit", {"answers": {"scope": " "}})
        assert await sim.item("p1") == item and not await kernel.claim("missing")
        await kernel.act("p1", item["item_id"], "submit", {"answers": {"scope": "Report"}})
        with pytest.raises(cards.StaleItem):
            await kernel.act("p1", item["item_id"], "submit", {"answers": {"scope": "Report"}})
        follow = await kernel.claim("pm")
        assert follow["run_type"] == "pm_turn" and follow["input"]["original_answers"] == {"scope": "Report"}
    else:
        assert cards.internal_wait(item)
        assert not cards.actionable(await kernel.card("p1"))
    assert not await kernel.claim("extra")
    current = await sim.task(task["task_id"])
    assert current["stage"] == "operate" and current["source_message_id"] == task["source_message_id"]
    assert current["approvals"] == task["approvals"] and not operations.authorized(current)
    await sim.assert_consistent()
