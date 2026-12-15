"""Local change-aware checks. No live tickets, service restarts or installer rebuilds."""
import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "l1-ui"
PY = sys.executable
NPM = "npm.cmd" if os.name == "nt" else "npm"
# Shared lifecycle, SQL and unknown worker paths fall back to the full offline suite.
FOCUSED = {
    "agent_loop.py": ("agent_loop", "l2_trace_plugin", "xstudio_l2_tools_plugin"),
    "model_transport.py": ("agent_loop",),
    "worker_contract.py": ("agent_loop", "xstudio_l2_tools_plugin"),
    "drain_l2_trace_log.py": ("l2_trace_plugin",),
    "xstudio_l2_trace_plugin/__init__.py": ("l2_trace_plugin", "agent_loop"),
    "l2_calltrace.py": ("l2_calltrace",),
    "sync_l2_gbrain.py": ("sync_l2_gbrain",),
}


def changed(base):
    def names(*args):
        output = subprocess.check_output(["git", *args], cwd=ROOT)
        return set(output.decode("utf-8").split("\0")) - {""}

    return names("diff", "--no-renames", "--name-only", "-z", base, "--") | names(
        "ls-files", "-z", "--others", "--exclude-standard")


def worker_tests(files):
    tests = set()
    for path in files:
        if path.startswith("Model_Bench/"):
            module = path.removeprefix("Model_Bench/")
            if module in FOCUSED:
                tests.update(f"Model_Bench/test_{name}.py" for name in FOCUSED[module])
            elif module.startswith("test_") and module.endswith(".py") and (ROOT / path).is_file():
                tests.add(path)
            else:
                return ["Model_Bench"]
        elif path.startswith("deploy/") or path.endswith((".py", ".sql")):
            return ["Model_Bench"]
    return sorted(tests)


def plan(paths, *, build=False, full=False):
    files = {p for p in paths if not p.lower().endswith((".md", ".txt")) or
             p.startswith(("deploy/", "build/requirements", "Knowledge/world/"))}
    smoke = full or "tests/console_trace_smoke.py" in files
    ui = [p[6:] for p in files if p.startswith("l1-ui/")]
    jobs = []
    runner = {"build/quick.py", "tests/test_quick.py"}
    tests = ["Model_Bench"] if full else worker_tests(files - runner - {"tests/console_trace_smoke.py"})
    if full or files & runner:
        tests.append("tests/test_quick.py")
    if tests:
        jobs.append((ROOT, [PY, "-m", "pytest", "-q", "-x", *tests]))
    for folder in ("L1/api", "tools/RepoPad"):
        if any(p.startswith(folder + "/") for p in files) or (full and folder == "L1/api"):
            jobs.append((ROOT, ["dotnet", "build", folder, "--nologo", "-v", "q"]))
    if ui or smoke:
        # next build already type-checks. Never run tsc concurrently with generated .next types.
        jobs.append((UI, [NPM, "run", "build" if build or smoke else "typecheck"]))
        sources = sorted(p for p in ui if p.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs")) and (UI / p).is_file())
        if full or any(p in ui for p in ("eslint.config.mjs", "package.json", "package-lock.json", "tsconfig.json")):
            sources = ["."]
        if sources:
            jobs.append((UI, ["node", "node_modules/eslint/bin/eslint.js", "--cache", "--cache-strategy", "content",
                              "--cache-location", "node_modules/.cache/lint", "--", *sources]))
    return jobs, smoke


def run(job):
    cwd, cmd = job
    start = time.monotonic()
    print(f"[{cwd.name}] {subprocess.list2cmdline(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=cwd, env={**os.environ, "L2_CALLTRACE": "0"})
    print(f"{cmd[1:3]} exit {result.returncode} in {time.monotonic() - start:.1f}s", flush=True)
    return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD", help="compare working tree to this Git revision")
    parser.add_argument("--build", action="store_true", help="export the changed web app instead of typecheck only")
    parser.add_argument("--full", action="store_true", help="offline worker suite, API, console build, lint and browser smoke")
    opts = parser.parse_args()
    paths = changed(opts.base)
    jobs, smoke = plan(paths, build=opts.build, full=opts.full)
    if run((ROOT, ["git", "diff", "--check", opts.base, "--"])):
        return 1
    if not jobs:
        print("No matching app checks. Review any packaging or infrastructure changes separately.")
        return 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        if any(pool.map(run, jobs)):
            return 1
    return run((ROOT, [PY, "tests/console_trace_smoke.py"])) if smoke else 0


if __name__ == "__main__":
    sys.exit(main())
