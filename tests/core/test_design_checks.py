"""Regression cases for the team design handoff. No model, messaging or brokerage traffic."""
import pytest

from assistant_kernel.core import cards, design_checks, machine, rules, skills
from assistant_kernel.core.db import one
from assistant_kernel.core.executors.job import execute_pilot_turn
from assistant_kernel.core.gateway.render import render_item, suggested_answer
from .sim import next_step
from .test_stage_roles import formal_stage_context  # noqa: F401


def ask(recovery=None):
    return {"decision": "ask_staff", "ask_staff": {
        "role_id": "review", "independent_design": True, "question": "Review the approved read-only Windows MCP boundary.",
        "approved_excerpts": "D01: read-only tools; D06: quarantine incomplete pages.",
        **({"recovery_evidence": recovery} if recovery else {})}}


async def stage(kernel, sim, role, note="Continue the task"):
    sim.script("supervisor:evaluate", next_step(role, note))
    await sim.step()
    item = await sim.item("p1")
    await kernel.act("p1", item["item_id"], "execute")
    run = await kernel.claim("fixture", pilot_worker=True)
    assert run["input"]["stage_assignment"]["role_id"] == role
    return run


async def submit(ctx, run, response):
    ctx.services["pilot_harness"].script("supervisor", response)
    out = await execute_pilot_turn(run, ctx)
    await ctx.kernel.complete(run, out)
    return out


EXCERPT = "D01: read-only tools; D06: quarantine incomplete pages."


async def design_ready(ctx, sim):
    k = ctx.kernel
    tid = (await k.receive("p1", role="pm", text="Deliver an MCP server"))["task_id"]
    for role in ("requirements", "design"):
        run = await stage(k, sim, role)
        await submit(ctx, run, dict(outcome="completed", summary=role + " ready",
                                    markdown="SAMPLE PRIVATE DRAFT " + role + "\n" + EXCERPT))
    return tid


async def staff_call(k, sim, recovery=None):
    sim.script("supervisor:evaluate", ask(recovery))
    await sim.step()
    run = await k.claim("review-worker", pilot_worker=True, run_types=("role_turn",))
    assert run and design_checks.isolated(run)
    return run


def reply_for(run, verdict="pass"):
    basis = run["input"]["stage_basis"]["documents"]
    return dict(outcome="completed", summary="Design scope checked",
                design_review=dict(verdict=verdict, requirements_sha=basis["task_contract"],
                                   design_sha=basis["solution_design"], finding="Evidence checked",
                                   evidence="D01 D06: inspected allowed calls and incomplete pages."))


@pytest.mark.parametrize("opt", [{}, {"questions": []}, {"questions": None}, {"questions": "not a list"}])
def test_suggestion_is_never_consent_or_a_crash(opt):
    q = {"id": "stage_input", "text": "Choose the history window"}
    result = dict(decision="relay_pm_questions", suggested={"stage_input": {"answer": "30 days", "basis": "brief"}}, **opt)
    item = machine._supervisor_item({"task_id": "T", "kind": "delivery"},
                                    {"reason": "pm_questions", "pm_questions": [q]}, result)
    assert item["kind"] == "questions" and item["deliver_to"] == "pm"
    assert item["content"]["questions"][0]["text"] == q["text"]
    if opt.get("questions") != "not a list":
        assert suggested_answer(item, item["content"]["questions"][0]) == "30 days"


async def test_prebuild_proof_stays_out_of_author_thread(kernel, sim, fake_harness, formal_stage_context):
    ctx = formal_stage_context
    tid = await design_ready(ctx, sim)
    shared = (await kernel.get_task(tid))["pm_session"]["native_session_id"]
    run = await staff_call(kernel, sim)
    assert run["pilot_binding"]["native_id"] == shared
    out = await submit(ctx, run, reply_for(run))
    call = fake_harness.calls[-1]
    assert call.physical_session_id is None and call.generation_workspace_only
    assert call.sandbox == "read-only" and call.cwd.name == "review"
    assert "SAMPLE PRIVATE DRAFT" not in call.prompt
    assert "D06: quarantine" in call.prompt and "PRE-BUILD" in call.prompt
    assert out["session_id"] != shared
    async with kernel.db.tx() as c:
        binding = await one(c, "SELECT native_id,holder,paused FROM core.pilot_threads WHERE project_id='p1'")
    assert binding == {"native_id":shared, "holder":None, "paused":False}
    task = await kernel.get_task(tid)
    mark = task["documents"]["design_check"]
    assert mark["state"] == "pass" and mark["independent"] and mark["review_run"] == str(run["run_id"])
    assert "review_report" not in task["documents"] and "design" not in task["approvals"]
    assert rules.move_error(task,"build",approving=("design",)) is None
    assert rules.move_error(task,"build")
    sim.script("supervisor:evaluate", next_step("build", "Implement D01"))
    evaluation = await sim.step()
    assert evaluation["input"]["consulted_role"]["design_check"] == mark
    card = await sim.item("p1")
    assert card["content"]["approve"] == ["design"]
    await kernel.act("p1",card["item_id"],"execute")
    build = await kernel.claim("build-worker",pilot_worker=True)
    assert build["input"]["stage"]=="build" and build["pilot_binding"]["native_id"]==shared
    await sim.assert_consistent()


@pytest.mark.parametrize("case",["wrong_design","wrong_contract","no_evidence","rework","missing","blocked"])
async def test_incomplete_or_wrong_review_cannot_open_build(case,kernel,sim,formal_stage_context):
    ctx=formal_stage_context
    tid=await design_ready(ctx,sim)
    run=await staff_call(kernel,sim)
    out=reply_for(run)
    if case=="wrong_design":out["design_review"]["design_sha"]="b"*64
    if case=="wrong_contract":out["design_review"]["requirements_sha"]="f"*64
    if case=="no_evidence":out["design_review"]["evidence"]=" "
    if case in ("rework","blocked"):out["design_review"]["verdict"]=case
    if case=="missing":del out["design_review"]
    await submit(ctx,run,out)
    task=await kernel.get_task(tid)
    mark=task["documents"]["design_check"]
    assert mark["state"]==("rework" if case=="rework" else "blocked")
    assert rules.move_error(task,"build",approving=("design",))
    assert "design" not in task["approvals"]
    await sim.assert_consistent()


async def test_role_cannot_reuse_author_session(kernel,sim,formal_stage_context):
    ctx=formal_stage_context
    tid=await design_ready(ctx,sim)
    run=await staff_call(kernel,sim)
    role=run["input"]
    same=run["pilot_binding"]["native_id"]
    work=reply_for(run)
    await kernel.complete(run,dict(**work,session_id=same,pilot_receipt={
        "native_id":same,"generation":role["generation"],"config_sha256":role["config_sha256"],"work":work}))
    task=await kernel.get_task(tid)
    assert task["documents"]["design_check"]["state"]=="blocked"
    assert rules.move_error(task,"build",approving=("design",))
    async with kernel.db.tx() as c:
        assert (await one(c,"SELECT status FROM core.runs WHERE run_id=%s",(run["run_id"],)))["status"]=="failed"
    await sim.assert_consistent()


async def test_wait_without_answer_or_redispatch_and_recover(kernel,sim,formal_stage_context):
    ctx=formal_stage_context
    tid=await design_ready(ctx,sim)
    again=await stage(kernel,sim,"design")
    await submit(ctx,again,dict(outcome="needs_pm",handoff="design_review",
        question="Please assign an independent reviewer",progress="v2 registered"))
    run=await staff_call(kernel,sim)
    await submit(ctx,run,dict(outcome="needs_pm",progress="Insufficient excerpt",question="Provide D06"))
    sim.script("supervisor:evaluate",dict(decision="wait_for_receipt",condition="D06 missing"))
    await sim.step()
    card=await sim.item("p1")
    assert cards.waits_for_external_receipt(card)
    await kernel.act("p1",card["item_id"],"revise",{"text":"try again"})
    sim.script("supervisor:evaluate",ask())
    await sim.step()
    parked=await sim.item("p1")
    assert cards.waits_for_external_receipt(parked)
    assert await kernel.claim("unused",pilot_worker=True) is None
    await kernel.act("p1",parked["item_id"],"revise",{"text":"D06 verified excerpt ref-2"})
    run2=await staff_call(kernel,sim,"ref-2")
    await submit(ctx,run2,reply_for(run2))
    task=await kernel.get_task(tid)
    assert task["documents"]["design_check"]["state"]=="pass"
    await sim.assert_consistent()


async def test_internal_dependency_not_echoed_to_owner(kernel,sim,formal_stage_context):
    tid=(await kernel.receive("p1",role="pm",text="MCP discovery and invocation"))["task_id"]
    run=await stage(kernel,sim,"requirements")
    await submit(formal_stage_context,run,dict(outcome="needs_pm",handoff="internal",progress="Draft",
        question="PM obtain missing receipt",markdown="not approved #draft"))
    assert "MCP discovery and invocation" in formal_stage_context.services["pilot_harness"].calls[-1].prompt
    task=await kernel.get_task(tid)
    assert "task_contract" not in task["documents"]
    assert task["documents"]["stage_draft"]["run_id"]==str(run["run_id"])
    sim.script("supervisor:evaluate",dict(decision="relay_pm_questions",suggested={"stage_input":{"answer":"PM handles"}}))
    resumed=await sim.step()
    assert resumed["input"]["reason"]=="stage_handoff"
    item=await sim.item("p1")
    assert cards.waits_for_external_receipt(item)
    assert not any("answer:" in str(b) for b in render_item(item)["buttons"])
    assert await kernel.claim("unused") is None
    await kernel.act("p1",item["item_id"],"revise",{"text":"Evidence is available"})
    newrun=await stage(kernel,sim,"requirements")
    await submit(formal_stage_context,newrun,dict(outcome="completed",summary="Ready",markdown="Approved later"))
    assert "not approved #draft" in formal_stage_context.services["pilot_harness"].calls[-1].prompt
    assert "stage_draft" not in (await kernel.get_task(tid))["documents"]


async def test_old_card_can_replan_once_and_replay_never_runs_a_second_review(kernel,sim,formal_stage_context):
    """Replay the old design -> raw stage_input -> Other thoughts path without reapproving v0.2."""
    ctx=formal_stage_context
    tid=await design_ready(ctx,sim)
    again=await stage(kernel,sim,'design')
    await submit(ctx,again,dict(outcome='needs_pm',question='Arrange a reviewer',progress='Current design'))
    sim.script('supervisor:evaluate',dict(decision='relay_pm_questions',questions=[],
        suggested={'stage_input':{'answer':'Use internal review','basis':'saved request'}}))
    await sim.step()
    item=await sim.item('p1')
    assert item['kind']=='questions' and item['content']['questions'][0]['id']=='stage_input'
    await kernel.act("p1",item["item_id"],"revise",{"text":"Check with an independent reviewer"})
    run=await staff_call(kernel,sim)
    with pytest.raises(cards.StaleItem):
        await kernel.act("p1",item["item_id"],"revise",{"text":"duplicate"})
    await submit(ctx,run,reply_for(run))
    assert (await kernel.get_task(tid))['documents']['design_check']['state']=='pass'
    await sim.assert_consistent()


async def test_stale_design_and_requirements_invalidate_pass(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    run=await staff_call(kernel,sim)
    await submit(formal_stage_context,run,reply_for(run))
    task=await kernel.get_task(tid)
    assert not design_checks.gates_build(task)
    for doc in ("task_contract","solution_design"):
        old=task['documents'][doc]['sha256']
        task['documents'][doc]['sha256']='0'*64
        assert design_checks.gates_build(task)
        task['documents'][doc]['sha256']=old
    again=await stage(kernel,sim,"design")
    await submit(formal_stage_context,again,dict(outcome="completed",summary="corrected",markdown="new version " + EXCERPT))
    changed=await kernel.get_task(tid)
    assert design_checks.gates_build(changed)
    second=await staff_call(kernel,sim)
    assert second['input']['design_check']['basis']!=run['input']['design_check']['basis']
    await submit(formal_stage_context,second,reply_for(second))
    assert not design_checks.gates_build(await kernel.get_task(tid))


async def test_internal_pm_coordination_not_another_design_turn(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    again=await stage(kernel,sim,"design")
    await submit(formal_stage_context,again,dict(outcome="needs_pm",handoff="internal",
        question="PM verify the delivery record",progress="Sources missing"))
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES ('p1','pm',%s)",('b'*64,))
    sim.script("supervisor:evaluate",dict(decision="ask_staff",ask_staff={"role_id":"pm","question":"Check existing receipt"}))
    sup=await sim.step()
    assert sup['input']['reason']=='stage_handoff'
    run=await kernel.claim("worker",pilot_worker=True)
    assert run['run_type']=='role_turn' and run['input']['role_id']=='pm'
    assert 'stage_assignment' not in run['input']
    await kernel.complete(run,dict(outcome="completed",summary="Checked.",pilot_receipt={
        "native_id":run["pilot_binding"]["native_id"],"generation":run["pilot_binding"]["generation"],
        "config_sha256":run["input"]["config_sha256"],"work":{"outcome":"completed","summary":"Checked."}}))
    resumed=await kernel.claim("supervisor")
    assert resumed["input"]["reason"]=="staff_result"
    assert resumed["input"]["consulted_role"]["role_id"]=="pm"
    assert (await kernel.get_task(tid))["stage"]=="design"


async def test_credentials_still_require_owner_and_no_draft(kernel,sim,formal_stage_context):
    tid=(await kernel.receive("p1",role="pm",text="Read only"))["task_id"]
    run=await stage(kernel,sim,"requirements")
    await submit(formal_stage_context,run,dict(outcome="needs_pm",handoff="internal",question="Need grant",
        progress="Key not available",markdown="draft",credential_request={"key":"test_key","service":"Example","purpose":"read"}))
    sim.script("supervisor:evaluate",dict(decision="relay_pm_questions",suggested={"stage_input":{"answer":"fake"}}))
    sup=await sim.step()
    assert sup['input']['reason']=='pm_questions'
    card=await sim.item('p1')
    assert card["content"]["questions"][0]["credential"]['key']=='test_key'
    assert not card["content"].get("suggested")
    assert "stage_draft" not in (await kernel.get_task(tid))['documents']


async def test_single_choice_does_not_accept_the_rendered_option_list(kernel,sim):
    await kernel.receive("p1",role="pm",text="Check coverage")
    sim.script("supervisor:evaluate",dict(decision="ask_user",questions=[
        dict(id="scope",text="History gaps?",options=["Accept","Decide later","Reject"],single_choice=True)]))
    await sim.step()
    card=await sim.item('p1')
    with pytest.raises(ValueError,match="Choose one"):
        await kernel.act('p1',card['item_id'],'submit',{"answers":{"scope":"Accept / Decide later / Reject"}})
    assert (await sim.item("p1"))["item_id"]==card["item_id"]
    await kernel.act('p1',card['item_id'],'submit',{"answers":{"scope":"Decide later after verification."}})
    resumed=await kernel.claim('supervisor')
    assert resumed['input']['answers']=={'scope':'Decide later after verification.'}


async def test_prebuild_review_unavailable_no_implicit_pass(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.pilot_roles SET active=false WHERE project_id='p1' AND role_id='review'")
    sim.script('supervisor:evaluate',ask())
    await sim.step()
    assert cards.waits_for_external_receipt(await sim.item('p1'))
    assert rules.move_error(await kernel.get_task(tid),'build',approving=('design',))
    assert await kernel.claim('unused',pilot_worker=True) is None
    await sim.assert_consistent()


async def test_recheck_only_one_task_and_no_cross_project_state(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    run=await staff_call(kernel,sim)
    other=(await kernel.receive('p2',role='pm',text='Ordinary task'))['task_id']
    sim.script('supervisor:evaluate',next_step('requirements','p2 has no check'))
    await sim.step()
    assert (await sim.item('p2'))['kind']=='next_step'
    assert 'design_check' not in (await kernel.get_task(other))['documents']
    await kernel.cancel_task(tid)
    assert (await kernel.get_task(tid))['state']=='cancelled'
    assert (await sim.item('p2'))['kind']=='next_step'
    await sim.assert_consistent()


async def test_approved_answer_excerpt_visible_and_limited(kernel,sim,formal_stage_context):
    await kernel.receive('p1',role='pm',text='Plan an MCP service')
    sim.script('supervisor:evaluate', dict(decision='ask_user',questions=[
        dict(id='a',text='Retention?'),dict(id='b',text='Separate personal note?')]))
    await sim.step()
    card=await sim.item('p1')
    await kernel.act('p1',card['item_id'],'submit',{'answers':{'a':'Keep 90 days','b':'PRIVATE_SENTINEL'}})
    sim.script('supervisor:evaluate',dict(next_step('requirements','Compare sources'),share_answer_ids=['a']))
    await sim.step()
    step=await sim.item("p1")
    assert 'Keep 90 days' in step['content']['instruction']
    assert 'PRIVATE_SENTINEL' not in step['content']['instruction']
    await kernel.act('p1',step['item_id'],'execute')
    run=await kernel.claim("fixture",pilot_worker=True)
    await submit(formal_stage_context,run,dict(outcome='completed',summary='ok',markdown='draft v1'))
    prompt=formal_stage_context.services['pilot_harness'].calls[-1].prompt
    assert 'Keep 90 days' in prompt and 'PRIVATE_SENTINEL' not in prompt


async def test_advisory_lookup_preserves_legacy_scope(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    sim.script("supervisor:evaluate",dict(decision="ask_staff",
        ask_staff={"role_id":"review","question":"Is the public archive listed?"}))
    await sim.step()
    run=await kernel.claim("fixture",pilot_worker=True)
    assert not design_checks.isolated(run)
    assert "design_check" not in (await kernel.get_task(tid))['documents']


@pytest.mark.parametrize('scope',['internal','design_review'])
async def test_repeated_internal_assignment_parks_no_raw_answer(kernel,sim,formal_stage_context,scope):
    await design_ready(formal_stage_context,sim)
    run=await stage(kernel,sim,'design')
    await submit(formal_stage_context,run,dict(outcome="needs_pm",handoff=scope,question='PM coordinate',progress='Blocked'))
    sim.script('supervisor:evaluate',next_step('design','Repeat the blocked work'))
    await sim.step()
    item=await sim.item("p1")
    assert cards.waits_for_external_receipt(item)
    assert await kernel.claim('other',pilot_worker=True) is None
    await sim.assert_consistent()


async def test_role_skill_pinned_full_body_only_for_mcp(project_files,kernel,sim,tmp_path,fake_harness):
    from assistant_kernel.core import personnel,role_versions
    from assistant_kernel.core.executors.job import load_product_agent
    from assistant_kernel.core.dispatch import ExecutionContext
    from psycopg.types.json import Jsonb
    personnel.install_stage_definitions(project_files,'p1')
    skills.install_templates(project_files,frozenset())
    public=tmp_path/'role-spaces'
    ctx=ExecutionContext(kernel,{'settings':kernel.settings,'pilot_public_root':public,'pilot_harness':fake_harness})
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,stage_roles) VALUES ('p1','approved','team',true,true)")
        for role in ('requirements','design'):
            (public/role).mkdir(parents=True)
            cfg=load_product_agent(kernel.settings,'p1',role)
            snapshot=role_versions.capture(kernel.settings,'p1',cfg)
            await c.execute("INSERT INTO core.pilot_roles(project_id,role_id,config_sha256,approved_runtime) VALUES ('p1',%s,%s,%s)",(role,cfg.config_sha256,Jsonb(snapshot)))
    await kernel.receive('p1',role='pm',text='Prepare a local report')
    for role,instruction in [('requirements','Collect report scope'),('design','Confirm report content'),('design','Compare official MCP support')]:
        run=await stage(kernel,sim,role,instruction)
        out=await submit(ctx,run,dict(outcome='completed',summary='ok',markdown=instruction))
        prompt=fake_harness.calls[-1].prompt
        assert ('assistant-mcp-design/SKILL.md' in out['skill_resources'])==('MCP' in instruction)
        assert ("Before writing a wrapper" in prompt)==('MCP' in instruction)
        assert "stage-"+role+"-method/SKILL.md" in out['skill_resources']
        assert 'employee-operating-rules' in prompt


@pytest.mark.parametrize("role,excerpt", [("review","D01 stale draft not in this revision"),("design",EXCERPT)])
async def test_wrong_reviewer_or_unverified_input_never_dispatched(kernel,sim,formal_stage_context,role,excerpt):
    tid=await design_ready(formal_stage_context,sim)
    req=ask()
    req["ask_staff"].update(role_id=role,approved_excerpts=excerpt)
    sim.script("supervisor:evaluate",req)
    await sim.step()
    assert cards.waits_for_external_receipt(await sim.item('p1'))
    assert await kernel.claim("unused",pilot_worker=True) is None
    assert (await kernel.get_task(tid))["stage"]=="design"
    await sim.assert_consistent()


async def test_failed_review_never_turns_into_build_question(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    run=await staff_call(kernel,sim)
    await submit(formal_stage_context,run,reply_for(run,"blocked"))
    sim.script("supervisor:evaluate",next_step("build","Proceed despite no evidence"))
    await sim.step()
    item=await sim.item('p1')
    assert cards.waits_for_external_receipt(item)
    assert 'design' not in (await kernel.get_task(tid))['approvals']
    assert await kernel.claim("unused",pilot_worker=True) is None


async def test_handoff_exhaustion_waits_without_raw_question(kernel,sim,formal_stage_context):
    await design_ready(formal_stage_context,sim)
    again=await stage(kernel,sim,"design")
    await submit(formal_stage_context,again,dict(outcome="needs_pm",handoff="internal",
        question="PM arrange approved evidence",progress="No source available"))
    sup=await kernel.claim("control")
    await kernel.fail(sup,{"type":"offline"},retryable=False)
    assert cards.waits_for_external_receipt(await sim.item("p1"))
    await sim.assert_consistent()


async def test_newer_pending_draft_blocks_approval_of_previous_version(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    old=(await kernel.get_task(tid))['documents']['solution_design']
    run=await stage(kernel,sim,'design')
    await submit(formal_stage_context,run,dict(outcome='needs_pm',question='Independent material missing',
        progress='Partial draft',handoff='internal',markdown='v0.2 NOT SUBMITTED'))
    task=await kernel.get_task(tid)
    assert task['documents']['solution_design']==old
    assert "draft" in rules.move_error(task,'build',approving=('design',))
    sim.script("supervisor:evaluate",next_step("build","Approve old version"))
    await sim.step()
    assert cards.waits_for_external_receipt(await sim.item('p1'))
    assert "design" not in (await kernel.get_task(tid))['approvals']
    assert await kernel.claim('unused',pilot_worker=True) is None
    await sim.assert_consistent()


async def test_prior_session_rejected_even_after_team_rotation(kernel,sim,formal_stage_context):
    await design_ready(formal_stage_context,sim)
    run=await staff_call(kernel,sim)
    previous=run['pilot_binding']['native_id']
    async with kernel.db.tx() as c:
        assert not await design_checks.session_is_new(c,run,previous,"different-current-session")
        assert not await design_checks.session_is_new(c,run,"","different-current-session")
        assert await design_checks.session_is_new(c,run,"new-isolated-session","different-current-session")


async def test_new_design_review_preserves_the_real_candidate_review_gate(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    check=await staff_call(kernel,sim)
    await submit(formal_stage_context,check,reply_for(check))
    task=await kernel.get_task(tid)
    assert not design_checks.gates_build(task)
    assert rules.review_baseline(task) is None
    assert rules.review_error(task)
    assert "release" not in rules.stage_moves(task)
    assert "review_report" not in task["documents"]
    assert rules.move_error(task,"build") and not rules.move_error(task,"build",approving=("design",))


def test_partial_suggestion_cannot_silently_discard_a_required_owner_choice():
    data = {"reason":"pm_questions", "pm_questions":[{"id":"q1","text":"Budget?"},{"id":"q2","text":"Publish?"}]}
    result = {"decision":"relay_pm_questions","questions":[{"id":"u","text":"Budget?", "covers":["q1"]}],
              "suggested":{"q2":{"answer":"Yes","basis":"likely"}}}
    item = machine._supervisor_item({"task_id":"T","kind":"delivery"}, data, result)
    assert [q["id"] for q in item["content"]["questions"]] == ["q1","q2"]


def test_necessary_user_choice_cannot_be_downgraded_to_a_wait():
    question = {"id": "scope", "text": "Keep the manual option?", "handoff": "user"}
    result = {"decision": "wait_for_receipt", "condition": "Pending"}
    item = machine._supervisor_item({"task_id": "T", "kind": "delivery"},
                                    {"reason": "pm_questions", "pm_questions": [question]}, result)
    assert not cards.dependency(item) and item["content"]["questions"] == [question]
