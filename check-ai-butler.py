#!/usr/bin/python3
"""Exercise the CLI and its launchd operations without installing a real service."""

from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_loader("butler", SourceFileLoader(
    "butler", str(Path(__file__).with_name("ai-butler"))))
butler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(butler)

with tempfile.TemporaryDirectory(dir=sys.argv[1]) as temporary:
    base = Path(temporary).resolve()
    butler.HOME = base
    butler.T3_ANTIGRAVITY_PROFILES = base / "t3-antigravity"
    butler.xcode_derived_data = lambda: base / "DerivedData"  # Never read the real Xcode folder.
    butler.ROOT = base / "scratch"
    butler.CONFIG = base / "config" / "config.json"
    butler.PLIST = base / "agents" / (butler.LABEL + ".plist")
    butler.REPORT = base / "reports" / "latest.json"
    butler.AUDIT_DIR = butler.REPORT.parent / "audit"
    live = None
    fail_interval = None
    changes = []

    def launchctl(*args, check=True):
        global live
        if args[0] == "print":
            return subprocess.CompletedProcess(args, int(live is None), "",
                                               "Could not find service" if live is None else "")
        changes.append(args[0])
        if args[0] == "bootout":
            assert live is not None
            live = None
        elif args[0] == "bootstrap":
            assert live is None and Path(args[2]) == butler.PLIST
            incoming = plistlib.loads(butler.PLIST.read_bytes())
            if incoming["StartInterval"] == fail_interval:
                raise subprocess.CalledProcessError(1, args, stderr="fixture rejected interval")
            live = incoming
        else:
            raise AssertionError(args)

    def cli(*args, code=0):
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["ai-butler", *map(str, args)]), \
                redirect_stdout(output), redirect_stderr(errors):
            assert butler.main() == code, (args, output.getvalue(), errors.getvalue())
        return output.getvalue()

    with patch.object(butler, "launchctl", launchctl):
        assert json.loads(cli("list", "--json"))["interval_minutes"] == 60
        assert not butler.CONFIG.exists()
        cli("_sweep", code=1)
        assert "error" in json.loads(cli("status"))["last_sweep"]
        assert not butler.CONFIG.exists()
        cli("setInterval", 8)
        cli("setSettlementGracePeriod", 2)
        assert json.loads(cli("list", "--json"))["log_retention_days"] == 7
        cli("setLogRetention", 3)
        cli("setLogRetention", 0, code=1)
        cfg = butler.settings()
        cfg["scratch_root"] = str(base / "custom-scratch")
        butler.write_json(butler.CONFIG, cfg)
        assert json.loads(cli("list", "--json"))["deletion_boundary"] == cfg["scratch_root"]
        cfg["scratch_root"] = str(base.parent)
        butler.write_json(butler.CONFIG, cfg)
        cli("list", "--json", code=1)
        cfg["scratch_root"] = str(base / "scratch")
        butler.write_json(butler.CONFIG, cfg)
        cli("list", "--json")
        assert not changes
        pool = butler.ROOT / "checks"
        cli("add", pool)
        assert pool.is_dir()
        nonempty = butler.ROOT / "existing"
        nonempty.mkdir()
        (nonempty / "keep").touch()
        cli("add", nonempty, code=1)
        cli("add", base / "outside", code=1)
        alias = butler.ROOT / "alias"
        alias.symlink_to(nonempty, target_is_directory=True)
        cli("add", alias, code=1)
        (pool / "keep").touch()
        cli("remove", pool)
        assert (pool / "keep").exists()
        cli("add", pool, code=1)
        cli("remove", butler.ROOT / "tmp")
        assert json.loads(cli("list", "--json"))["pools"] == []
        assert json.loads(cli("preview"))["entries"] == []
        # Without the Command Line Tools the service starts through /usr/bin/python3. Once they are
        # present, install replaces that definition, and an unknown one is still refused.
        butler.SERVICE_PYTHON = base / "Python"
        cli("install")
        assert live["ProgramArguments"] == [*butler.SERVICE_COMMAND, "_sweep"]
        butler.SERVICE_PYTHON.touch()
        cli("install")
        direct = [str(butler.SERVICE_PYTHON), butler.SERVICE_COMMAND[-1], "_sweep"]
        assert live["ProgramArguments"] == direct and changes == ["bootstrap", "bootout", "bootstrap"]
        assert plistlib.loads(butler.PLIST.read_bytes()) == live
        butler.write_file(butler.PLIST, plistlib.dumps(dict(live, ProgramArguments=["/bin/other", "_sweep"])))
        cli("install", code=1)
        butler.write_file(butler.PLIST, plistlib.dumps(live))
        changes.clear()
        cli("install")
        assert live["StartInterval"] == 480 and not changes
        assert json.loads(cli("status"))["loaded"] is True
        cli("setInterval", 0)
        assert live["StartInterval"] == 3600
        assert changes[-2:] == ["bootout", "bootstrap"]
        fail_interval = 180
        cli("setInterval", 3, code=1)
        assert live["StartInterval"] == 3600 and butler.settings()["interval_minutes"] == 60
        today = datetime.now(timezone.utc).date()
        recent = butler.AUDIT_DIR / f"{today - timedelta(days=2)}.jsonl"
        expired = butler.AUDIT_DIR / f"{today - timedelta(days=3)}.jsonl"
        unrelated = butler.AUDIT_DIR / "unrelated.jsonl"
        alias_log = butler.AUDIT_DIR / "2000-01-01.jsonl"
        for path in (recent, expired, unrelated):
            path.write_text("{}\n")
        alias_log.symlink_to(unrelated)
        cli("_sweep")
        assert not expired.exists() and recent.exists() and unrelated.exists() and alias_log.is_symlink()
        assert json.loads(cli("status"))["last_sweep"]["entries"] == []
        events = [json.loads(line) for line in (butler.AUDIT_DIR / f"{today}.jsonl").read_text().splitlines()]
        assert [entry["event"] for entry in events] == ["sweep_finished", "sweep_started", "sweep_finished"]
        assert events[-2]["sweep_id"] == events[-1]["sweep_id"]
        cli("uninstall")
        cli("uninstall")
        assert live is None and not butler.PLIST.exists()
        assert (pool / "keep").exists() and butler.CONFIG.exists()
        other_hook = {"type": "command", "command": "keep-existing-hook"}
        for folder in (".codex", ".claude", ".cursor"):
            (base / folder).mkdir()
        codex = base / ".codex/hooks.json"
        claude = base / ".claude/settings.json"
        cursor = base / ".cursor/hooks.json"
        legacy_hook = {"type": "command", "timeout": 5, "command":
                       f"/usr/bin/python3 {base}/.agents/hooks/artifact-storage.py codex"}
        butler.write_json(codex, {"hooks": {"SessionStart": [{"hooks": [legacy_hook, other_hook]}]}})
        butler.write_json(claude, {"permissions": {"allow": ["fixture"]}})
        butler.write_json(cursor, {"version": 1, "hooks": {"sessionStart": [{"command": "keep"}]}})
        receipt = cli("install", "--hooks", "--artifact-root", base / "artifacts")
        assert str(cursor) in receipt and "(written)" in receipt
        # The service starts with another Python than the hooks, and status still accepts the hooks.
        assert live["ProgramArguments"][0] == str(butler.SERVICE_PYTHON)
        hooks = json.loads(cli("status"))["routing"]["hooks"]
        assert str(cursor) in hooks and set(hooks.values()) == {"configured"}, hooks
        hook_file = cursor.read_bytes()
        cursor.write_text('{"version": 1, "hooks": {}}')
        assert json.loads(cli("status"))["routing"]["hooks"][str(cursor)] == "needs install --hooks"
        cursor.write_bytes(hook_file)
        assert "Artifact root: " + str(base / "artifacts") in receipt
        with patch.object(sys, "stdin", io.StringIO(json.dumps({"cwd": str(base), "conversationId": "fixture"}))):
            env = json.loads(cli("artifact-hook", "cursor"))["env"]
        with patch.dict(os.environ, env):
            assert "cursor run environment loaded" in cli("status", "--summary")
        run = Path(env["AGENT_RUN_DIR"])
        rows = [{"kind": "evidence", "path": str(run), "status": "keep", "reason": "evidence changed within the last 7 days"},
                {"path": str(pool / "large"), "status": "eligible", "allocated_kib": 2048},
                {"path": str(pool / "small"), "status": "eligible", "allocated_kib": 1024}]
        with patch.object(butler, "sweep", return_value={"entries": rows}):
            summary = cli("preview", "--summary")
            assert "3.0 MiB measured" in summary and summary.index("/large") < summary.index("/small")
            butler.write_json(butler.REPORT, {"entries": rows, "generated_at": "fixture-time"})
            explanation = cli("explain", run / "logs" / "build.log")
            for expected in ("Rule: evidence", f"Owner: {base}", "unchanged for 7 days", "Last sweep: fixture-time keep"):
                assert expected in explanation, explanation
            assert "Outside managed cleanup paths" in cli("explain", base / "unmanaged")

        # A configured worktree root applies to the hook, the guard and the sweep.
        default_root = butler.WORKTREES
        worktrees = base / "volume/worktrees"
        checkout = worktrees / "project/branch"
        checkout.mkdir(parents=True)

        def run_hook(cwd, session, *args, code=0):
            with patch.object(sys, "stdin", io.StringIO(json.dumps({"cwd": str(cwd), "conversationId": session,
                                                                     "tool_input": {"command": "xcodebuild -list"}}))):
                return cli(*args, code=code)

        def owner_of(output):
            run_dir = Path(json.loads(output)["env"]["AGENT_RUN_DIR"])
            return butler.read_local_json(run_dir.parent.parent / "owner.json")

        assert run_hook(checkout, "before", "guard", "claude") == ""
        cfg = butler.settings()
        cfg["worktrees_root"] = str(worktrees)
        butler.write_json(butler.CONFIG, cfg)
        assert "deny" in run_hook(checkout, "after", "guard", "claude")
        owner = owner_of(run_hook(checkout, "registered", "artifact-hook", "cursor"))
        assert owner["build_cleanup"]["checkout_identity"] == butler.identity(checkout)
        details = json.loads(cli("list", "--json"))
        assert details["worktrees_root"] == str(worktrees) and str(worktrees) in details["report_paths"]
        # A volume can get a new device number at each mount. The file number must still match.
        device, inode = butler.identity(checkout)
        assert butler.matches(checkout, [device + 1, inode])
        assert not butler.matches(checkout, [device, inode + 1])
        assert not butler.matches(checkout, None)
        # Build storage can be outside home, but AI Butler never creates that root.
        with tempfile.TemporaryDirectory(dir=sys.argv[1]) as volume:
            external = Path(volume).resolve() / "AgentArtifacts"
            home_root = butler.settings()["build_artifacts_root"]
            cfg["build_artifacts_root"] = str(external)
            butler.write_json(butler.CONFIG, cfg)
            run_hook(checkout, "external", "artifact-hook", "cursor", code=1)
            assert not external.exists()
            (external / "workspaces").mkdir(parents=True)
            output = run_hook(checkout, "external", "artifact-hook", "cursor")
            assert json.loads(output)["env"]["AGENT_ARTIFACTS_ROOT"] == str(external)
            (external / "workspaces").chmod(0)
            entries = []
            butler.sweep_builds(cfg, False, None, entries)
            assert "denied" in entries[0]["reason"], entries
            (external / "workspaces").chmod(0o700)
            for invalid in ("relative/artifacts", "/", str(base), str(base.parent)):
                cfg["build_artifacts_root"] = invalid
                try:
                    butler.build_workspaces(cfg)
                except ValueError:
                    continue
                raise AssertionError(invalid)
            cfg["build_artifacts_root"] = home_root
            butler.write_json(butler.CONFIG, cfg)
        # An unmounted volume stops the sweep before any deletion, but agents can still start.
        worktrees.parent.rename(base / "unmounted")
        with patch.object(butler, "sweep_builds", side_effect=AssertionError("sweep continued")):
            cli("preview", code=1)
            cli("_sweep", code=1)
        assert "worktree root is not available" in json.loads(cli("status"))["last_sweep"]["error"]
        run_hook(base, "unmounted", "artifact-hook", "cursor")
        (base / "unmounted").rename(worktrees.parent)
        linked = base / "linked"
        linked.symlink_to(worktrees, target_is_directory=True)
        for invalid in ("relative/worktrees", "/", str(linked), 7):
            cfg["worktrees_root"] = invalid
            butler.write_json(butler.CONFIG, cfg)
            cli("list", "--json", code=1)
            run_hook(checkout, "invalid", "guard", "claude")  # An invalid root must not block commands.
        del cfg["worktrees_root"]
        butler.write_json(butler.CONFIG, cfg)
        butler.WORKTREES = default_root

        assert not butler.hook_updates()
        cli("install", "--hooks")
        assert butler.settings()["build_artifacts_root"] == str(base / "artifacts")
        hooks = butler.read_local_json(codex)["hooks"]["SessionStart"][0]["hooks"]
        assert len(hooks) == 2 and hooks[1] == other_hook
        assert hooks[0]["command"].endswith("artifact-hook codex")
        assert butler.read_local_json(claude)["permissions"] == {"allow": ["fixture"]}
        assert len(butler.read_local_json(cursor)["hooks"]["sessionStart"]) == 2
        cli("uninstall")
        butler.PLIST.write_bytes(plistlib.dumps({"Label": "other"}))
        cli("uninstall", code=1)
        assert butler.PLIST.exists()
print("PASS: CLI pool boundaries, defaults, timings, service lifecycle, rollback, and reports")

with tempfile.TemporaryDirectory(dir=sys.argv[1]) as fixture:
    checkout = Path(fixture).resolve()
    build = checkout / ".build"
    repo = build / "checkouts" / "sample"
    repo.mkdir(parents=True)
    origin = "https://example.org/sample.git"

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    git("-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-qm", "pin")
    git("remote", "add", "origin", origin)
    pin = {"identity": "sample", "location": origin, "state": {"revision": git("rev-parse", "HEAD")}}
    (checkout / "Package.resolved").write_text(json.dumps({"version": 3, "pins": [pin]}))
    assert butler.dependency_reason(build, checkout, ".build") is None
    mirror = build / "repositories" / "sample-cache"
    mirror.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(mirror)], check=True)
    subprocess.run(["git", "-C", str(mirror), "remote", "set-url", "origin", origin], check=True)
    git("remote", "set-url", "origin", str(mirror))
    assert butler.dependency_reason(build, checkout, ".build") is None
    parked = checkout / "staged"
    build.rename(parked)
    assert butler.dependency_reason(parked, checkout, ".build") is None
    parked.rename(build)
    (repo / "personal.txt").touch()
    assert "local changes" in butler.dependency_reason(build, checkout, ".build")
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(build)]) as child:
        try:
            assert "command line" in butler.open_under(build, butler.OPEN_FILES)
        finally:
            child.terminate()
print("PASS: pinned dependency, untracked dependency edit, and command-line-only path reference")
