"""Selection tests only. No child processes or service access."""
from build.quick import plan, worker_tests


def test_ui_only_lints_touched_source_and_never_typechecks_twice():
    paths = {"l1-ui/components/console/shell.tsx", "l1-ui/app/globals.css"}
    jobs, smoke = plan(paths, build=True)
    assert not smoke
    assert len(jobs) == 2
    assert jobs[0][1][-1] == "build"
    assert jobs[1][1][-1] == "components/console/shell.tsx"
    assert plan(paths)[0][0][1][-1] == "typecheck"


def test_documentation_and_worker_boundaries():
    assert plan({"README.md", "l1-ui/AGENTS.md"}) == ([], False)
    assert worker_tests({"Model_Bench/model_transport.py"}) == ["Model_Bench/test_agent_loop.py"]
    for path in ("Model_Bench/l2_pipeline_runtime.py", "deploy/engine.json", "Knowledge/change.sql",
                 "Model_Bench/unmapped.py", "Model_Bench/test_deleted.py"):
        assert worker_tests({path}) == ["Model_Bench"]


def test_full_and_mixed_edits():
    jobs, smoke = plan({"L1/api/Ops.cs", "Model_Bench/worker_contract.py"})
    assert not smoke and len(jobs) == 2
    jobs, smoke = plan(set(), full=True)
    assert smoke and len(jobs) == 4
    assert "Model_Bench" in jobs[0][1]
    assert jobs[-1][1][-1] == "."
