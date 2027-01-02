from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager, nullcontext
from typing import Any

import httpx
import pytest
from leanwarp_cloud import LeanWarpCloud, LeanWarpTransportError, ProjectSession, SessionError, cli
from leanwarp_cloud import client as client_module
from leanwarp_cloud import environment as environment_module
from leanwarp_cloud import session as session_module
from leanwarp_cloud.environment import (
    project_answers,
    project_inputs,
    refuse_unknown_libraries,
)
from leanwarp_cloud.errors import ConnectTimeout, EnvironmentBuildError, LeanWarpCloudError
from leanwarp_cloud.project import ProjectError, newest_toolchain
from leanwarp_cloud.session import left_out_note

from .test_session import TOOLCHAIN, Service


@pytest.mark.parametrize(
    "command,state,status,code,success,decided",
    [
        ("recover", "completed", "ok", 0, True, True),
        ("cancel", "completed", "rejected", 1, False, True),
        # No verdict: the work ended without deciding the proof.
        ("recover", "completed", "timeout", 4, False, False),
        ("cancel", "completed", "infrastructure_failure", 4, False, False),
        ("recover", "failed", None, 4, False, False),
        ("cancel", "cancelled", None, 4, False, False),
        ("recover", "queued", None, 3, None, None),
    ],
)
def test_cli_recovery_and_cancellation_preserve_operation_outcomes(
    monkeypatch, capsys, command, state, status, code, success, decided
):
    operation = {"operation_id": "o", "revision": 1, "state": state, "kind": "check"}
    if status:
        operation["result"] = {
            "operation_id": "o",
            "revision": 1,
            "generation": 1,
            "result": {
                "status": status,
                "diagnostics": [],
                "failure": {"kind": "axioms", "retryable": False, "message": "m"},
            },
        }

    class Session:
        def recover(self):
            return operation

        def cancel(self):
            return operation

    monkeypatch.setattr(cli, "load_client", lambda *, interface: nullcontext(None))
    monkeypatch.setattr(cli, "ProjectSession", lambda *_, **__: Session())
    assert cli.main([command]) == code
    shown = json.loads(capsys.readouterr().out)
    # The service's message says how to give a check more time, so no hint repeats it.
    assert shown == {"success": success, "decided": decided, **operation}


def test_cli_recover_keeps_non_operation_receipts(monkeypatch, capsys):
    class Session:
        def recover(self):
            return {"revision": 2, "workspace_id": "w"}

    monkeypatch.setattr(cli, "load_client", lambda *, interface: nullcontext(None))
    monkeypatch.setattr(cli, "ProjectSession", lambda *_, **__: Session())
    assert cli.main(["recover"]) == 0
    assert json.loads(capsys.readouterr().out) == {"revision": 2, "workspace_id": "w"}


def test_cli_preserves_error_codes_and_recovery_fields(monkeypatch, capsys):
    from leanwarp_cloud.client import OperationTimeout

    def failure(error):
        def load(*, interface):
            raise error

        return load

    monkeypatch.setattr(cli, "load_client", failure(OperationTimeout("o")))
    assert cli.main(["wait"]) == 3
    timeout = json.loads(capsys.readouterr().out)
    assert timeout["error"] == "poll_timeout"
    assert timeout["operation_id"] == "o" and timeout["running"] is True
    monkeypatch.setattr(cli, "load_client", failure(LeanWarpTransportError("private-sentinel")))
    assert cli.main(["stop"]) == 2
    lost = json.loads(capsys.readouterr().out)
    assert lost["error"] == "transport_error" and lost["retryable"] is True
    # `recover` resends a saved create, sync or submit; it has nothing to say about a stop.
    assert "recover" not in lost["message"] and "run the command again" in lost["message"]
    assert "private-sentinel" not in str(lost)
    monkeypatch.setattr(cli, "load_client", failure(SessionError("run connect first")))
    assert cli.main(["account"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "local_error"


def test_cli_preserves_auth_status_tokens(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert cli.main(["auth", "logout"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "local_credentials_removed",
        "key_revoked": False,
    }


@contextmanager
def api():
    service = Service()
    with LeanWarpCloud(
        "secret",
        base_url="https://api.example",
        retries=0,
        transport=httpx.MockTransport(service.handle),
    ) as cloud:
        yield service, cloud


MANIFEST_PACKAGES = [
    {
        "type": "git",
        "name": "mathlib",
        "url": "https://github.com/leanprover-community/mathlib4",
        "rev": "a" * 40,
        "scope": "leanprover-community",
        "inputRev": "master",
        "inherited": False,
    },
    {"type": "path", "name": "sibling", "dir": "../sibling", "inherited": False},
    {"type": "path", "name": "nested", "dir": "vendor/nested", "inherited": False},
]


def lake_project(root):
    """A Lake project with a sibling and a nested path dependency, never built here."""
    project = root / "project"
    (project / "vendor" / "nested" / ".lake" / "build").mkdir(parents=True)
    (project / "vendor" / "nested" / "Nested.lean").write_text("def nested := 1")
    (project / "vendor" / "nested" / ".lake" / "build" / "Nested.olean").write_bytes(b"x")
    (root / "sibling").mkdir()
    (root / "sibling" / "Sibling.lean").write_text("def sibling := 2")
    (project / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    (project / "lakefile.toml").write_text('name = "project"\n')
    (project / "lake-manifest.json").write_text(
        json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
    )
    (project / "Main.lean").write_text("example : True := by trivial")
    return project


def test_lake_inputs_are_read_without_lake_and_every_input_changes_the_request(tmp_path):
    project = lake_project(tmp_path)
    first = project_inputs(project / "vendor")
    # A Lake project's libraries are its manifest's: core Lean alone is for plain files.
    with pytest.raises(ProjectError, match="plain Lean files"):
        project_inputs(project / "vendor", mathlib=False)
    # ...refused before the session sends anything.
    with api() as (service, cloud):
        with pytest.raises(ProjectError, match="plain Lean files"):
            ProjectSession(cloud, project).connect(mathlib=False)
        assert service.requests == []
    request = first.request
    assert request["lakefile"]["name"] == "lakefile.toml"
    assert [tree["dir"] for tree in request["path_trees"]] == ["../sibling", "vendor/nested"]
    # A path dependency's whole source tree is named by content; build output is not.
    nested = json.loads(first.blobs[request["path_trees"][1]["sha256"]])
    assert [entry["path"] for entry in nested["files"]] == ["Nested.lean"]
    digests = {first.digest}
    # Changing only a locked pin, or only its effective override, changes the request.
    pinned = [{**MANIFEST_PACKAGES[0], "rev": "b" * 40}, *MANIFEST_PACKAGES[1:]]
    (project / "lake-manifest.json").write_text(
        json.dumps({"version": "1.1.0", "packages": pinned})
    )
    digests.add(project_inputs(project).digest)
    (project / "lake-manifest.json").write_text(
        json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
    )
    (project / ".lake").mkdir()
    (project / ".lake" / "package-overrides.json").write_text(
        json.dumps({"version": "1.1.0", "packages": [{**MANIFEST_PACKAGES[0], "rev": "c" * 40}]})
    )
    digests.add(project_inputs(project).digest)
    (tmp_path / "sibling" / "Sibling.lean").write_text("def sibling := 3")
    digests.add(project_inputs(project).digest)
    # So does a dependency's library to build beside its default ones, in any order.
    selected = project_inputs(project, libraries=["mathlib/Archive", "batteries/BatteriesTest"])
    assert selected.request["libraries"] == ["batteries/BatteriesTest", "mathlib/Archive"]
    assert project_inputs(project, libraries=["mathlib/Archive"] * 2).request["libraries"] == [
        "mathlib/Archive"
    ]
    digests.add(selected.digest)
    assert len(digests) == 5
    for refused, root in (("Archive", project), ("mathlib/A/B", project), ("a/B", tmp_path)):
        with pytest.raises(ProjectError, match=r"package/Target|Lake project"):
            project_inputs(root, libraries=[refused], default_toolchain=lambda: TOOLCHAIN)
    # One the lock or the dependency's checkout shows is none of its libraries is
    # refused before a build; one with no checkout here is left to the build.
    (project / "vendor" / "nested" / "lakefile.lean").write_text(
        "import Lake\nopen Lake DSL\npackage nested\nlean_lib «Nested» where\n"
        'lean_lib/- Lake reads this too -/Gap\nlean_lib "Quoted-Name"\n'
    )
    # A name Lean's open syntax may declare, or a package only the overrides lock.
    overrides = project / ".lake" / "package-overrides.json"
    held = overrides.read_bytes()
    overrides.write_text(
        json.dumps(
            {
                "version": "1.1.0",
                "packages": [
                    {"type": "path", "name": "extra", "dir": "../extra", "inherited": False}
                ],
            }
        )
    )
    refuse_unknown_libraries(
        project,
        ["nested/Nested", "nested/Gap", "nested/«Quoted-Name»", "mathlib/Archive", "extra/X"],
    )
    overrides.write_bytes(held)
    for refused, named in (
        ("nested/Nope", "declares Nested, Quoted-Name$"),
        ("other/X", "no dependency other"),
    ):
        with pytest.raises(ProjectError, match=named) as unknown:
            refuse_unknown_libraries(project, [refused])
        assert unknown.value.code == "unknown_library"
    # A file whose bytes are another tree's listing still waits for that listing's
    # files: every blob is uploaded after each digest it names.
    nested_listing = project_inputs(project).blobs[
        project_inputs(project).request["path_trees"][1]["sha256"]
    ]
    (tmp_path / "sibling" / "Listing.json").write_bytes(nested_listing)
    inputs = project_inputs(project)
    order = list(inputs.blobs)
    for tree in inputs.request["path_trees"]:
        for item in json.loads(inputs.blobs[tree["sha256"]])["files"]:
            assert order.index(item["sha256"]) < order.index(tree["sha256"])
    # A filesystem git dependency: Lake's checkout of it, at the locked commit (here
    # through a branch in the packed refs), is uploaded whole, never its repository.
    (project / ".lake" / "package-overrides.json").unlink()
    rev = "e" * 40
    checkout = project / ".lake" / "packages" / "mine"
    (checkout / ".git").mkdir(parents=True)
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (checkout / ".git" / "packed-refs").write_text(f"# pack-refs\n{rev} refs/heads/main\n")
    (checkout / ".lake").mkdir()
    (checkout / ".lake" / "Mine.olean").write_bytes(b"built")
    (checkout / "Mine.lean").write_text("def mine := 1")
    local = {"type": "git", "name": "mine", "url": "/home/me/mine", "rev": rev, "scope": ""}
    (project / "lake-manifest.json").write_text(
        json.dumps({"version": "1.1.0", "packages": [*MANIFEST_PACKAGES, local]})
    )
    inputs = project_inputs(project)
    (tree,) = [item for item in inputs.request["path_trees"] if item["dir"].startswith(".lake")]
    assert tree["dir"] == ".lake/packages/mine"
    listed = json.loads(inputs.blobs[tree["sha256"]])["files"]
    assert [item["path"] for item in listed] == ["Mine.lean"]
    for url in ("../mine", "./repos/mine"):
        packages = [*MANIFEST_PACKAGES, {**local, "url": url}]
        (project / "lake-manifest.json").write_text(
            json.dumps({"version": "1.1.0", "packages": packages})
        )
        assert tree in project_inputs(project).request["path_trees"]
    # A submodule's own `.git` file is repository metadata too, never uploaded.
    (checkout / "sub").mkdir()
    (checkout / "sub" / ".git").write_text("gitdir: ../.git/modules/sub\n")
    (checkout / "sub" / "Sub.lean").write_text("def sub := 1")
    inputs = project_inputs(project)
    (tree,) = [item for item in inputs.request["path_trees"] if item["dir"].startswith(".lake")]
    listed = json.loads(inputs.blobs[tree["sha256"]])["files"]
    assert [item["path"] for item in listed] == ["Mine.lean", "sub/Sub.lean"]
    # Lake writes an escaped name in the lock, and keeps the checkout unescaped.
    (project / "lake-manifest.json").write_text(
        json.dumps(
            {"version": "1.1.0", "packages": [*MANIFEST_PACKAGES, {**local, "name": "«mine»"}]}
        )
    )
    assert ".lake/packages/mine" in {
        item["dir"] for item in project_inputs(project).request["path_trees"]
    }
    # A lock entry's name is one path component: it never leads a read elsewhere.
    for name in ("../../elsewhere", "a/b", ".."):
        (project / "lake-manifest.json").write_text(
            json.dumps(
                {"version": "1.1.0", "packages": [*MANIFEST_PACKAGES, {**local, "name": name}]}
            )
        )
        with pytest.raises(ProjectError, match="name"):
            project_inputs(project)
    # A copied path dependency is Lake's copy, which Lake keeps using whatever
    # becomes of the original: that copy is what is uploaded.
    copied = {"type": "path", "name": "cpy", "dir": "../gone", "copy": True, "scope": ""}
    (project / ".lake" / "packages" / "cpy").mkdir()
    (project / ".lake" / "packages" / "cpy" / "Cpy.lean").write_text("def cpy := 1")
    (project / "lake-manifest.json").write_text(
        json.dumps({"version": "1.1.0", "packages": [*MANIFEST_PACKAGES, local, copied]})
    )
    inputs = project_inputs(project)
    trees = {item["dir"]: item["sha256"] for item in inputs.request["path_trees"]}
    assert "../gone" not in trees
    assert [
        item["path"] for item in json.loads(inputs.blobs[trees[".lake/packages/cpy"]])["files"]
    ] == ["Cpy.lean"]
    # Checked out at another commit than the lock pins: Lake must update it first.
    (checkout / ".git" / "HEAD").write_text("f" * 40 + "\n")
    with pytest.raises(ProjectError, match="another commit"):
        project_inputs(project)


def test_lake_inputs_refuse_what_lake_would_not_build_from(tmp_path, monkeypatch):
    project = lake_project(tmp_path)
    (project / "vendor" / "nested" / "Link.lean").symlink_to(project / "Main.lean")
    with pytest.raises(ProjectError, match="is a link"):
        project_inputs(project)
    (project / "vendor" / "nested" / "Link.lean").unlink()
    # A credential in a package URL never leaves the machine, from either document
    # sent as read, a path dependency's own manifest, nor any lakefile; the refusal
    # never repeats it.
    manifest = project / "lake-manifest.json"
    overrides = project / ".lake" / "package-overrides.json"
    overrides.parent.mkdir()
    own = tmp_path / "sibling" / "lake-manifest.json"
    secret = "s3cr3t-placeholder"
    for url in (
        f"https://user:{secret}@github.com/o/r",
        f"https://{secret}@github.com/o/r",
        f"https://github.com/o/r?token={secret}",
        f"ssh://git:{secret}@github.com/o/r",
        f"git:{secret}@github.com:o/r",
    ):
        for document, label in (
            (manifest, "lake-manifest.json"),
            (overrides, ".lake/package-overrides.json"),
            (own, "../sibling/lake-manifest.json"),
        ):
            packages = [{**MANIFEST_PACKAGES[0], "url": url}, *MANIFEST_PACKAGES[1:]]
            document.write_text(json.dumps({"version": "1.1.0", "packages": packages}))
            with pytest.raises(ProjectError, match="mathlib a URL with a credential") as error:
                project_inputs(project)
            assert str(error.value).startswith(f"{label} gives") and secret not in str(error.value)
            document.write_text(
                json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
            )
    # A key repeated in either document: the request sends the value JSON would drop.
    for document in (manifest, overrides):
        document.write_text(
            '{"version": "1.1.0", "packages": [{"type": "git", "name": "m", '
            f'"url": "https://user:{secret}@github.com/o/r", "url": "https://github.com/o/r"'
            ', "rev": "' + "a" * 40 + '"}]}'
        )
        with pytest.raises(ProjectError, match="not valid JSON") as error:
            project_inputs(project)
        assert document.name in str(error.value)
        document.write_text(
            json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
        )
    for url in ("ssh://git@github.com/o/r", "git@github.com:o/r", "https://github.com/o/r#a?b"):
        packages = [{**MANIFEST_PACKAGES[0], "url": url}, *MANIFEST_PACKAGES[1:]]
        manifest.write_text(json.dumps({"version": "1.1.0", "packages": packages}))
        assert project_inputs(project).request["manifest"] == manifest.read_text()
    overrides.unlink()
    lakefile = project / "lakefile.toml"
    dependency = tmp_path / "sibling" / "lakefile.toml"
    # A dependency inside another, whose own rules leave its Lake files out: the
    # enclosing tree uploads them, so they are checked there.
    inner = tmp_path / "sibling" / "inner"
    custom = inner / "config" / "Build.lean"
    custom.parent.mkdir(parents=True)
    # And the lakefile one names in a nested tree, which only that tree uploads.
    (inner / ".gitignore").write_text("/lake-manifest.json\n")
    (tmp_path / "sibling" / ".gitignore").write_text("/inner/config/\n")
    named = {**MANIFEST_PACKAGES[1], "configFile": "../sibling/inner/config/Build.lean"}
    inner_entry = {"type": "path", "name": "inner", "dir": "../sibling/inner"}
    packages = [MANIFEST_PACKAGES[0], named, MANIFEST_PACKAGES[2], inner_entry]
    manifest.write_text(json.dumps({"version": "1.1.0", "packages": packages}))
    for url in (
        f"https://user:{secret}@github.com/o/r",
        f"http://{secret}@github.com/o/r",
        f"https://user:it's-{secret}@github.com/o/r",
        # A token in the query, with every manifest clean.
        f"https://github.com/o/r?token={secret}",
    ):
        # The project's lakefile, and a path dependency's, under the name its lock
        # entry gives too, which its tree uploads; and its manifest, if not one.
        for written, label in (
            (lakefile, "lakefile.toml"),
            (dependency, "../sibling/lakefile.toml"),
            (custom, "../sibling/inner/config/Build.lean"),
            (own, "../sibling/lake-manifest.json"),
            (inner / "lake-manifest.json", "../sibling/inner/lake-manifest.json"),
        ):
            written.write_text(f'name = "project"\n[[require]]\nname = "x"\ngit = "{url}"\n')
            with pytest.raises(ProjectError, match=re.escape(f"{label} has a URL")) as error:
                project_inputs(project)
            assert "on line 4" in str(error.value) and secret not in str(error.value)
            written.write_text('name = "project"\n')
    # Nested too deep to parse, it is still scanned as text.
    own.write_text("[" * 100_000 + f'"https://user:{secret}@github.com/o/r"')
    with pytest.raises(ProjectError, match=re.escape("../sibling/lake-manifest.json has a URL")):
        project_inputs(project)
    # Named as the lakefile too, the manifest still gets its per-package check.
    packages[1] = {**named, "configFile": "lake-manifest.json"}
    manifest.write_text(json.dumps({"version": "1.1.0", "packages": packages}))
    query = [{**MANIFEST_PACKAGES[0], "url": f"https://user:{secret}@github.com/o/r"}]
    own.write_text(json.dumps({"version": "1.1.0", "packages": query}))
    with pytest.raises(ProjectError, match=re.escape("../sibling/lake-manifest.json gives")):
        project_inputs(project)
    # An absolute configFile is the file it names, however its root is spelled.
    own.write_text(
        json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
    )
    packages[1] = {**named, "configFile": f"/{custom}"}
    manifest.write_text(json.dumps({"version": "1.1.0", "packages": packages}))
    custom.write_text(f'git = "https://user:{secret}@github.com/o/r"\n')
    with pytest.raises(ProjectError, match=re.escape(f"{custom} has a URL")):
        project_inputs(project)
    shutil.rmtree(inner)
    for written in (dependency, own, tmp_path / "sibling" / ".gitignore"):
        written.unlink()
    manifest.write_text(
        json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
    )
    # Nothing outside the declared trees is read: not an absolute path, not a link.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Secret.lean").write_text("secret")
    (project / "vendor" / "linked").symlink_to(outside, target_is_directory=True)
    for directory, message in (
        (str(outside), "must be a relative directory"),
        ("vendor/linked", "through a link"),
    ):
        path = [{"type": "path", "name": "x", "dir": directory, "inherited": False}]
        manifest.write_text(json.dumps({"version": "1.1.0", "packages": path}))
        with pytest.raises(ProjectError, match=message):
            project_inputs(project)
    # A tree that changes while it is read is refused, not half captured.
    manifest.write_text(
        json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
    )
    real = environment_module._walk
    sibling = tmp_path / "sibling"

    def same_size_edit():
        # Same size and time, new bytes: a change only the inode change time shows.
        path = sibling / "Sibling.lean"
        times = os.stat(path)
        path.write_text("def sibling := 9")
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))

    def replaced_directory():
        # The declared directory is swapped for an identical copy between the walks.
        (sibling / "Sibling.lean").rename(tmp_path / "Moved.lean")
        sibling.rename(tmp_path / "old-sibling")
        sibling.mkdir()
        (tmp_path / "Moved.lean").rename(sibling / "Sibling.lean")

    def pin_edit():
        # The lock changes while a dependency is captured: nothing of the old one is sent.
        manifest.write_text(manifest.read_text().replace("a" * 40, "f" * 40))

    def unsearchable_lake():
        # The overrides' directory can no longer be searched: a project error.
        (project / ".lake").chmod(0)

    (project / ".lake").mkdir(exist_ok=True)
    for change, during in (
        (unsearchable_lake, "capture"),
        (pin_edit, "capture"),
        (same_size_edit, "capture"),
        (replaced_directory, "capture"),
        # Swapped once the second walk holds its own descriptor: the final reopen
        # finds another directory at the declared path.
        (replaced_directory, "verification"),
    ):

        def racing(
            descriptor, prefix, dependency, found, captured, *rest, change=change, during=during
        ):
            real(descriptor, prefix, dependency, found, captured, *rest)
            walk = "capture" if captured is not None else "verification"
            if walk == during and dependency == "../sibling" and not prefix:
                # Kernels without fine-grained timestamps stamp at their clock tick:
                # let one pass, so an edit never shares the time of what it changes.
                time.sleep(0.05)
                change()

        monkeypatch.setattr(environment_module, "_walk", racing)
        try:
            with pytest.raises(ProjectError, match="changed"):
                project_inputs(project)
        finally:
            (project / ".lake").chmod(0o755)
    # An ignore file that leaves itself out still holds both walks to one set of
    # rules: rewritten between them with the same bytes, it shows.
    rules = sibling / ".gitignore"
    rules.write_text(".gitignore\n")

    def rules_rewritten(descriptor, prefix, dependency, found, captured, *rest):
        real(descriptor, prefix, dependency, found, captured, *rest)
        if captured is not None and dependency == "../sibling" and not prefix:
            time.sleep(0.05)
            rules.write_text(".gitignore\n")

    monkeypatch.setattr(environment_module, "_walk", rules_rewritten)
    with pytest.raises(ProjectError, match="changed"):
        project_inputs(project)
    rules.unlink()
    # Where file times are coarse (one tick for a whole connect), a same-size edit of
    # a configuration file leaves its stamp unchanged; its content still differs.
    real_identity = environment_module._identity
    monkeypatch.setattr(
        environment_module,
        "_identity",
        lambda status: real_identity(status)._replace(modified_ns=0, changed_ns=0),
    )

    def same_size_pin_edit(descriptor, prefix, dependency, found, captured, *rest):
        real(descriptor, prefix, dependency, found, captured, *rest)
        if captured is not None and dependency == "../sibling" and not prefix:
            manifest.write_text(manifest.read_text().replace("a" * 40, "b" * 40))

    manifest.write_text(
        json.dumps({"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES})
    )
    assert "a" * 40 in manifest.read_text()
    monkeypatch.setattr(environment_module, "_walk", same_size_pin_edit)
    with pytest.raises(ProjectError, match="changed"):
        project_inputs(project)
    monkeypatch.undo()
    # No component of the path is followed through a link, ancestors included.
    (tmp_path / "linked-project").symlink_to(project, target_is_directory=True)
    with pytest.raises(ProjectError, match="through a link"):
        environment_module._open_path((tmp_path / "linked-project").parts[1:], "the project")
    (project / "lake-manifest.json").unlink()
    # A lakefile that requires nothing gets the lock Lake would write for it.
    (project / "lakefile.toml").write_text('name = "project"\n')
    inputs = project_inputs(project)
    assert json.loads(inputs.request["manifest"]) == {
        "version": "1.1.0",
        "packagesDir": ".lake/packages",
        "packages": [],
        "name": "project",
        "lakeDir": ".lake",
    }
    assert "the lock Lake would write" in inputs.notes[0]
    (project / "lakefile.toml").write_text('name = "project"\n[[require]]\nname = "batteries"\n')
    with pytest.raises(ProjectError, match="Ask the project maintainer"):
        project_inputs(project)
    # Plain files outside any Lake project run on the newest supported toolchain.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "Main.lean").write_text("example : True := by trivial")
    assert project_inputs(plain, default_toolchain=lambda: TOOLCHAIN).request == {
        "lean_toolchain": TOOLCHAIN
    }
    # Or, chosen explicitly and never from their imports, on core Lean alone.
    assert project_inputs(plain, default_toolchain=lambda: TOOLCHAIN, mathlib=False).request == {
        "lean_toolchain": TOOLCHAIN,
        "mathlib": False,
    }
    with pytest.raises(ProjectError, match="lean-toolchain"):
        project_inputs(plain)
    assert (
        newest_toolchain(
            ["leanprover/lean4:v4.9.0", "leanprover/lean4:v4.34.10", "leanprover/lean4:nightly"]
        )
        == "leanprover/lean4:v4.34.10"
    )


def test_cancel_ends_only_this_project_s_build_and_stop_leaves_it_running(
    tmp_path, monkeypatch, capsys
):
    project = lake_project(tmp_path)
    monkeypatch.setattr(session_module, "_LOCK_WAIT_SECONDS", 0)
    with api() as (service, cloud):
        monkeypatch.setattr(cli, "load_client", lambda **_: nullcontext(cloud))
        other = {**service.environment, "environment_id": "other", "state": "building"}
        service.other_environments = [other]
        service.environment = {**service.environment, "state": "building", "phase": "compiling"}
        cancelled: list[dict[str, Any]] = []

        def poll(_seconds):
            # From a second terminal, while connect holds the project and waits.
            if not cancelled:
                cancelled.append(ProjectSession(cloud, project).cancel())

        monkeypatch.setattr(time, "sleep", poll)
        # Even `--retry` stops there: a build it saw run was cancelled, not failed.
        assert cli.main(["--project", str(project), "connect", "--retry"]) == 2
        refused = json.loads(capsys.readouterr().out)
        assert not any(r.url.path.endswith("/retry") for r in service.requests)
        # This project's build, by the attempt connect waits on; never the other one.
        (asked,) = [r for r in service.requests if r.url.path.endswith("/cancel")]
        assert asked.url.path.endswith("/environments/e/cancel")
        assert json.loads(asked.content) == {"attempt_id": "a"}
        # Accepted, said plainly, whatever state the build shows while it ends.
        assert cancelled[0]["status"] == "cancel_requested"
        assert "accepted the cancel" in cancelled[0]["message"]
        assert cancelled[0]["environment"]["state"] == "cancelled"
        # Connect says so plainly, with a code of its own.
        assert refused["error"] == "build_cancelled"
        assert refused["message"] == (
            "the environment is cancelled: its build was cancelled, so nothing was connected; "
            "`leanwarp connect --retry` builds it again"
        )
        # Ended, the build is noted no more: another project's build is named, and nothing
        # is cancelled, as which is meant is not certain. A finished one is never cancelled.
        for noted in (None, {"environment_id": "e", "attempt_id": "a"}):
            if noted is not None:
                (project / ".leanwarp" / "build.json").write_text(json.dumps(noted))
            assert cli.main(["--project", str(project), "cancel"]) == 2
            shown = json.loads(capsys.readouterr().out)
            assert "builds that run for this account: other (no base, started" in (shown["message"])
        assert len([r for r in service.requests if r.url.path.endswith("/cancel")]) == 1
        # With none running, the refusal is the one it always was.
        service.other_environments = []
        with pytest.raises(SessionError, match=r"^this project has not submitted an operation$"):
            ProjectSession(cloud, project).cancel()
        # Stop, with the noted build ended, finds a folder that is not connected; while
        # that build runs, there is no worker yet, and the build, shared, keeps running.
        assert json.loads((project / ".leanwarp" / "build.json").read_text()) == noted
        assert cli.main(["--project", str(project), "stop"]) == 2
        assert "this project is not connected" in json.loads(capsys.readouterr().out)["message"]
        service.environment = {**service.environment, "state": "building"}
        sent = len(service.requests)
        assert cli.main(["--project", str(project), "stop"]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "status": "no_worker",
            "note": "LeanWarp is still building this project's environment, so there is no "
            "worker to stop. The build keeps running, and the same `leanwarp connect` rejoins "
            "it; `leanwarp cancel` ends it for every folder of this account that waits on it",
        }
        # Only the build was read.
        assert [r.url.path for r in service.requests[sent:]] == ["/v1/leanwarp/environments/e"]

        # Ctrl-C while connect waits stops only the waiting: no traceback, and how to
        # rejoin the build or end it.
        def interrupt(_seconds):
            raise KeyboardInterrupt

        monkeypatch.setattr(time, "sleep", interrupt)
        assert cli.main(["--project", str(project), "connect"]) == 130
        assert json.loads(capsys.readouterr().out) == {
            "error": "interrupted",
            "message": "interrupted: the build this connect waited for, if any, keeps running; "
            "the same `leanwarp connect` rejoins it, and `leanwarp cancel` ends it",
        }
        assert len([r for r in service.requests if r.url.path.endswith("/cancel")]) == 1
        # The build stays noted, so `leanwarp cancel` finds it.
        assert json.loads((project / ".leanwarp" / "build.json").read_text()) == noted
        # Cancelled while it cleans up, as the tester saw it: accepted, though it shows
        # `building`. One that already failed and cleans up is not cancelled: it says so.
        retiring = {**service.environment, "state": "building", "phase": "retiring"}
        for error, status in ((None, "cancel_requested"), ({"code": "x"}, "already_failed")):
            service.environment = {**retiring, "error": error}
            assert cli.main(["--project", str(project), "cancel"]) == 0
            shown = json.loads(capsys.readouterr().out)
            assert (shown["status"], shown["environment"]["error"]) == (status, error)
            if error is not None:
                assert shown["message"].startswith(
                    "nothing was cancelled: the build had already failed with `x`, and is "
                    "finishing its cleanup"
                )
        service.environment = {k: v for k, v in retiring.items() if k != "error"}
        # A build already cancelled when it starts is what `--retry` builds again, also
        # while its cleanup still runs, as the service shows it: building, then cancelled.
        service.environment = {**service.environment, "state": "building", "phase": "retiring"}

        def cleaned_up(_seconds):
            service.environment = {**service.environment, "state": "cancelled", "phase": None}

        monkeypatch.setattr(time, "sleep", cleaned_up)
        assert cli.main(["--project", str(project), "connect", "--retry"]) == 0
        assert [r.url.path for r in service.requests if r.url.path.endswith("/retry")] == [
            "/v1/leanwarp/environments/e/retry"
        ]


def test_cli_reports_a_long_build_on_stderr_without_a_terminal(tmp_path, monkeypatch, capsys):
    project = lake_project(tmp_path)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(session_module, "_LOCK_WAIT_SECONDS", 0)
    with api() as (service, cloud):
        monkeypatch.setattr(cli, "load_client", lambda **_: nullcontext(cloud))
        example = ProjectSession(cloud, project).doctor()["build_example"]
        assert session_module.check_project(project, cloud.versions())["build_example"] == example
        # The project's own Lean files, not its path dependencies', and no cost.
        assert example.startswith("This project has 1 Lean file (0.0 MB). A base build is")
        assert "not an estimate" in example and "--no-build" in example and "$" not in example
        # The time from start to ready, and what it waits for besides compiling.
        assert "also waits for a worker, fetches the project's dependencies and saves" in example
        assert "took 9 minutes from start to ready, 5 to 6 of them compiling" in example
        assert "This project is larger" not in example
        larger = session_module.build_example(3_176, 26_000_000)
        assert larger.startswith("This project has 3,176 Lean files (26.0 MB).")
        assert "This project is larger." in larger
        # More readers than exclusions: the base can keep exact readers.
        failed = {
            "modules": 6,
            "built": 1,
            "excluded": 3,
            "readers": 4,
            "failed": ["Nested/A.lean", "Nested/B.lean"],
        }
        ready = {**service.environment, "project": failed}
        service.environment = {**service.environment, "state": "building", "phase": "compiling"}
        busy: list[SessionError] = []

        # Each poll is four minutes apart; the build is ready after sixteen.
        def poll(_seconds):
            if not busy:
                # Another command on the project meanwhile is told the build holds it.
                with pytest.raises(SessionError) as raised:
                    ProjectSession(cloud, project).status()
                busy.append(raised.value)
            now[0] += 4 * 60
            if now[0] >= 1000 + 16 * 60:
                service.environment = ready

        monkeypatch.setattr(time, "sleep", poll)
        used = {"account_workspaces": {"used": 97, "limit": 100}}
        monkeypatch.setattr(cloud, "workspace_usage", lambda _, **quick: used)
        assert cli.main(["--project", str(project), "connect"]) == 0
        output = capsys.readouterr()
        # Python and MCP get the same note in connect's result; five more workspaces are
        # no news.
        session = ProjectSession(cloud, project)
        assert session._quiet_workspaces_left("w") == (
            "this account can hold 3 more workspace(s); `leanwarp workspaces` lists them and "
            "`leanwarp delete --confirm ID` deletes one no longer needed"
        )
        used["account_workspaces"]["used"] = 95
        assert session._quiet_workspaces_left("w") is None
    assert busy[0].code == "project_busy" and busy[0].message == (
        "LeanWarp is preparing this project, uploading its files or building its "
        "environment, which can take a while; let it finish. `leanwarp environments` shows "
        "a build's progress"
    )
    # An agent's shell is no terminal: it is told too, once per phase and again every
    # minute the phase lasts, of modules the base was built without, and of an account
    # near its workspaces' limit, while stdout keeps the one JSON result.
    assert output.err.splitlines() == [
        f"leanwarp: {example}",
        "leanwarp: checking this project's 6 files (0.0 MB) and uploading those LeanWarp lacks",
        *(
            f"leanwarp: building this project's environment e (compiling, {minutes} min waited)"
            for minutes in (0, 4, 8, 12)
        ),
        "leanwarp: the base holds 1 of the project's 6 modules. 3 compiled with dependencies "
        "the base could not track. Each workspace rebuilds them as needed. Across the whole "
        "build, 4 read other project files. This count includes readers the base kept. "
        "2 failed to build "
        "(Nested/A.lean, Nested/B.lean): run `leanwarp check-files` on them to see the errors",
        "leanwarp: this account can hold 3 more workspace(s); `leanwarp workspaces` lists "
        "them and `leanwarp delete --confirm ID` deletes one no longer needed",
    ]
    assert json.loads(output.out)["environment"]["environment_id"] == ready["environment_id"]
    # LeanWarp names the first 20 that failed; the count is of them all.
    names = [f"M{index}.lean" for index in range(20)]
    for project_build, said in (
        ({"modules": 40, "built": 5, "readers": 0, "failed": names}, "35 failed to build"),
        ({"modules": 40, "built": 40, "excluded": 0, "readers": 0, "failed": []}, None),
    ):
        note = left_out_note({"project": project_build})
        assert (said in note and ", M9.lean and 25 more)" in note) if said else note is None
    # A configuration's reads are each named wherever they are, in the project or not,
    # but only those here: Lake asks after paths that are not too.
    beside = [f"../{index}" for index in range(11)]
    for name in beside:
        (project / name).mkdir()
    sent = ["lakefile.toml", *beside]
    asked = ["lakefile.lean", sent[0], "https:", *beside, "../absent"]
    progress = cli._build_progress(project)
    progress({"environment_id": "e", "phase": "loading", "input_requests": asked})
    assert capsys.readouterr().err == (
        "leanwarp: building this project's environment e (loading, 0 min waited); "
        f"sending what its configuration reads from this machine: {', '.join(sent)}\n"
    )
    progress({"environment_id": "e", "phase": "loading", "input_requests": ["https:"]})
    assert capsys.readouterr().err == (
        "leanwarp: building this project's environment e (loading, 0 min waited)\n"
    )
    # Other paths that are not here change nothing it says: no line repeats.
    progress({"environment_id": "e", "phase": "loading", "input_requests": ["../absent"]})
    assert capsys.readouterr().err == ""


def test_a_path_dependency_pinned_unlike_the_project_is_named_before_the_upload(tmp_path, capsys):
    # FLT's Verso blueprint: a Lake project inside FLT that requires FLT at `..`, pinned
    # to an older Lean and Mathlib than FLT's own.
    parent, nested = tmp_path / "flt", tmp_path / "flt" / "blueprint"
    nested.mkdir(parents=True)
    mathlib, flt = MANIFEST_PACKAGES[0], {"type": "path", "name": "FLT", "dir": ".."}
    batteries = {**mathlib, "name": "batteries", "rev": "c" * 40}
    for folder, toolchain, packages in (
        (parent, "leanprover/lean4:v4.35.0", [{**mathlib, "rev": "b" * 40}, batteries]),
        (nested, TOOLCHAIN, [mathlib, batteries, flt]),
    ):
        (folder / "lean-toolchain").write_text(toolchain + "\n")
        (folder / "lakefile.toml").write_text(f'name = "{folder.name}"\n')
        manifest = {"version": "1.1.0", "name": folder.name, "packages": packages}
        (folder / "lake-manifest.json").write_text(json.dumps(manifest))
    (parent / "FLT.lean").write_text("def flt := 1")
    (nested / "Blueprint.lean").write_text("import FLT")
    note = (
        "the path dependency at .. pins other versions than this project: its "
        f"lean-toolchain is leanprover/lean4:v4.35.0, not {TOOLCHAIN}; its "
        "lake-manifest.json locks mathlib at bbbbbbbbbbbb, not aaaaaaaaaaaa. Lake builds "
        "it with this project's Lean and locks, where it may fail to build: align the two "
        "projects' pins"
    )
    assert project_inputs(nested).notes == (note,)
    # Only what differs is named, and nothing where nothing does.
    (parent / "lean-toolchain").write_text(TOOLCHAIN)
    assert project_inputs(nested).notes == (
        note.replace(f"lean-toolchain is leanprover/lean4:v4.35.0, not {TOOLCHAIN}; its ", ""),
    )
    assert project_inputs(lake_project(tmp_path)).notes == ()
    (parent / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    with api() as (_, cloud):
        seen: list[Mapping[str, Any]] = []
        cloud.connect_environment(nested, poll_seconds=0, progress=seen.append)
    assert seen[1]["phase"] == "uploading" and seen[1]["notes"] == (note,)
    cli._build_progress(nested)(seen[1])
    assert capsys.readouterr().err.splitlines()[1:] == [f"leanwarp: {note}"]


def test_cli_rejoins_a_long_build_after_its_first_wait_expires(tmp_path, monkeypatch, capsys):
    project = lake_project(tmp_path)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    with api() as (service, cloud):
        monkeypatch.setattr(cli, "load_client", lambda **_: nullcontext(cloud))
        ready = service.environment
        service.environment = {**ready, "state": "building", "phase": "compiling"}
        # The first call elects to leave after one second.
        monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
        argv = ["--project", str(project), "connect", "--library", "mathlib/Archive"]
        assert cli.main([*argv, "--timeout", "1"]) == 3
        outcome = json.loads(capsys.readouterr().out)
        assert outcome["error"] == "connect_timeout" and "connect again" in outcome["message"]
        assert "operation_id" not in outcome
        assert now[0] == 1001

        # The same project rejoins. The shared build finishes after 102 minutes.
        def finish(_seconds):
            now[0] += 102 * 60
            service.environment = ready

        monkeypatch.setattr(time, "sleep", finish)
        assert cli.main(argv) == 0
        assert (
            json.loads(capsys.readouterr().out)["environment"]["environment_id"]
            == ready["environment_id"]
        )
        assert all(body == service.environment_requests[0] for body in service.environment_requests)
        assert not any(r.url.path.endswith(("/retry", "/cancel")) for r in service.requests)
        # The library it named is built beside the default ones; connecting again
        # without naming any keeps it, and naming others needs a new connection.
        assert service.environment_requests[0]["libraries"] == ["mathlib/Archive"]
        assert cli.main(argv[:3]) == 0
        capsys.readouterr()
        assert cli.main([*argv[:3], "--library", "mathlib/Counterexamples"]) != 0
        assert "other libraries" in json.loads(capsys.readouterr().out)["message"]


def test_connect_uploads_only_missing_inputs_and_waits_for_a_build(tmp_path):
    project = lake_project(tmp_path)
    # Its build may read the project's parent: the owner names it.
    (project / ".leanwarpread").write_text("# read by the lakefile\n..\n")
    with api() as (service, cloud):
        building = {**service.environment, "state": "building", "phase": "compiling"}
        polls = iter([building, building, service.environment])
        ready = service.environment
        service.environment = building

        def advance(request):
            nonlocal ready
            if request.method == "GET" and "/environments/" in request.url.path:
                service.environment = next(polls)
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(advance)
        seen: list[Mapping[str, Any]] = []
        result = cloud.connect_environment(project, poll_seconds=0, progress=seen.append)
        assert result["state"] == "ready" and result["environment_id"] == ready["environment_id"]
        # The waiting caller is told the upload, then each change in the build once,
        # not each poll.
        assert [item["phase"] for item in seen] == ["build_cost", "uploading", "compiling"]
        assert seen[0]["build_example"].startswith("This project has 1 Lean file (0.0 MB).")
        # Different reads asked in the same phase are a change too; an observer that
        # fails changes nothing about the connect.
        asked = [{**building, "input_requests": [path]} for path in ("../a.json", "../b.json")]
        polls = iter([*asked, ready])
        service.environment = building
        reports: list[tuple[str, ...]] = []

        def observer(environment):
            reports.append(environment["input_requests"])
            # Read-only all the way down: nothing it does reaches the exchange.
            with pytest.raises((TypeError, AttributeError)):
                environment["dependencies"].append({"name": "x"})
            raise RuntimeError("the observer failed")

        def answering(request):
            if request.url.path.endswith("/inputs"):
                reply = next(polls)
                if reply is ready:
                    service.environment = ready
                return httpx.Response(202, json=reply)
            if request.method == "GET" and "/environments/" in request.url.path:
                service.environment = next(polls)
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(answering)
        assert cloud.connect_environment(project, poll_seconds=0, progress=observer)["state"] == (
            "ready"
        )
        assert ("../a.json",) in reports and ("../b.json",) in reports
        sent = service.environment_requests[0]
        inputs = project_inputs(project)
        files = [(project / "Main.lean").read_bytes()]
        assert set(service.blobs) == {
            *inputs.blobs,
            *(hashlib.sha256(data).hexdigest() for data in files),
            sent["project"]["sha256"],
        }
        # Each listing is stored after the files it names.
        order = list(service.blobs)
        for tree in sent["path_trees"]:
            named = json.loads(service.blobs[tree["sha256"]])["files"]
            assert all(order.index(item["sha256"]) < order.index(tree["sha256"]) for item in named)
        service.environment = {
            **ready,
            "state": "failed",
            "error": {"code": "dependency_build_failed", "package": "sibling"},
        }
        with pytest.raises(EnvironmentBuildError, match="package sibling"):
            cloud.connect_environment(project, poll_seconds=0)
        service.environment["phase"] = "retiring"
        with pytest.raises(EnvironmentBuildError, match=r"package sibling.*waits for it") as raised:
            cloud.connect_environment(project, poll_seconds=0)
        # Fixing the project, not a retry, is what it needs.
        assert not raised.value.retryable
        service.environment["phase"] = None
        # The service's own explanation, when it sends one, says what to do.
        service.environment["error"] = {
            **service.environment["error"],
            "message": "A dependency failed to build with this toolchain.",
        }
        with pytest.raises(EnvironmentBuildError, match=r"sibling\)\. A dependency failed"):
            cloud.connect_environment(project, poll_seconds=0)
        # The build reads files outside the project: the project's own copies answer,
        # without following links or naming credential locations.
        config = project.parent / "config.json"
        config.write_bytes(b'{"flag": 1}')
        answers, blobs = project_answers(project, ["../config.json", "../missing", ".."])
        assert answers["../config.json"] == {
            "kind": "file",
            "sha256": hashlib.sha256(b'{"flag": 1}').hexdigest(),
            "size": 11,
        }
        assert answers["../missing"] == {"kind": "absent"}
        assert ["config.json", "file"] in answers[".."]["entries"]
        assert list(blobs.values()) == [b'{"flag": 1}']
        (project.parent / "linked.json").symlink_to(config)
        for refused in (
            "../linked.json",
            "../.ssh/id",
            ".lake/x",
            "../project/.lake/x",
            "../" * 9 + "x",
        ):
            with pytest.raises(ProjectError):
                project_answers(project, [refused])
        # Outside the project, only path dependencies and what .leanwarpread names.
        (project / ".leanwarpread").unlink()
        with pytest.raises(ProjectError, match=r"\.\./config\.json.*\.leanwarpread"):
            project_answers(project, ["../config.json"])
        (tmp_path / "sibling" / "extra.json").write_text("{}")
        assert (
            project_answers(project, ["../sibling/extra.json"])[0]["../sibling/extra.json"]["kind"]
            == "file"
        )
        (tmp_path / "sibling" / "extra.json").unlink()
        # Inside a declared directory is no further up, and its parent is not in it.
        (project / ".leanwarpread").write_text("../sibling\n")
        for outside in ("..", "../../x"):
            with pytest.raises(ProjectError, match=r"\.leanwarpread"):
                project_answers(project, [outside])
        # A declared directory's parent must already be reachable: one of the
        # project's own parents.
        (project / ".leanwarpread").write_text("../sibling/tools\n")
        with pytest.raises(ProjectError, match=r"\.\./sibling\b"):
            project_answers(project, ["../sibling/extra.json"])
        for named in ("/etc", "../.ssh", "../" * 9):
            (project / ".leanwarpread").write_text(named + "\n")
            with pytest.raises(ProjectError, match=r"\.leanwarpread"):
                project_answers(project, ["../sibling/extra.json"])
        (project / ".leanwarpread").write_text("..\n")
        answered: list[dict] = []
        submitted: list[dict] = []
        asking = {**building, "input_requests": ["../config.json"], "input_token": "c" * 64}
        service.environment = asking

        def exchange(request):
            if request.url.path.endswith("/inputs"):
                answered.append(json.loads(request.content))
                if len(answered) == 1:
                    # The build moved on since it was read: read it again.
                    return httpx.Response(
                        409, json={"error": {"code": "stale_attempt", "message": "moved on"}}
                    )
                # A build shared with another waiter: its answer's reply is ready.
                service.environment = ready
                return httpx.Response(202, json=ready)
            if request.method == "POST" and request.url.path.endswith("/environments"):
                submitted.append(json.loads(request.content))
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(exchange)
        assert cloud.connect_environment(project, poll_seconds=0)["state"] == "ready"
        # Each answer echoes the token its reads were asked under.
        assert answered == 2 * [
            {
                "attempt_id": building["attempt_id"],
                "request_token": "c" * 64,
                "answers": {"../config.json": answers["../config.json"]},
            }
        ]
        # Whoever's answers it read, a set built while this waited is replayed.
        assert len(submitted) == 2
        # An answer the build was given that changes before it is ready refuses the
        # connect, before a replay could start another build from the edit.
        answered.clear()
        service.environment = asking

        def edited_live(request):
            response = exchange(request)
            if request.url.path.endswith("/inputs"):
                config.write_bytes(str(len(answered)).encode())
            return response

        cloud._client._transport = httpx.MockTransport(edited_live)
        with pytest.raises(ProjectError, match="commit"):
            cloud.connect_environment(project, poll_seconds=0)
        config.write_bytes(b'{"flag": 1}')
        # Nor is what it was given read again from another folder put in its place
        # as the build became ready.
        answered.clear()
        service.environment = asking
        aside, reread = tmp_path / "aside", []

        def replaced(request):
            response = exchange(request)
            if service.environment is ready and not aside.exists():
                project.rename(aside)
                shutil.copytree(aside, project)
            return response

        def rereading(*args: Any, **kwargs: Any) -> Any:
            reread.append(args)
            return []

        cloud._client._transport = httpx.MockTransport(replaced)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(client_module, "changed_answers", rereading)
            with pytest.raises(ProjectError, match="appeared, moved or went away"):
                cloud.connect_environment(project, poll_seconds=0)
        assert reread == []
        shutil.rmtree(project)
        aside.rename(project)
        # Nor does a replay that starts another build, given the edited copy: every
        # build this connect answered must have read the same files.
        replayed: list[dict] = []
        second = {**asking, "attempt_id": "b2", "input_token": "d" * 64}

        def rebuilt(request):
            if request.url.path.endswith("/inputs"):
                body = json.loads(request.content)
                replayed.append(body)
                service.environment = ready
                return httpx.Response(202, json=ready)
            if (
                request.method == "POST"
                and request.url.path.endswith("/environments")
                and len(replayed) == 1
            ):
                config.write_bytes(b'{"flag": 5}')
                service.environment = second
                return httpx.Response(202, json=second)
            return service.handle(request)

        service.environment = asking
        cloud._client._transport = httpx.MockTransport(rebuilt)
        with pytest.raises(ProjectError, match="commit"):
            cloud.connect_environment(project, poll_seconds=0)
        config.write_bytes(b'{"flag": 1}')
        # An answer the service refused as stale was read by no build: a later
        # epoch's ask is answered with what the file holds then.
        refused: list[dict] = []

        def stale_then_edited(request):
            if request.url.path.endswith("/inputs"):
                refused.append(json.loads(request.content))
                if len(refused) == 1:
                    config.write_bytes(b'{"flag": 7}')
                    return httpx.Response(
                        409, json={"error": {"code": "stale_attempt", "message": "moved on"}}
                    )
                service.environment = ready
                return httpx.Response(202, json=ready)
            return service.handle(request)

        service.environment = asking
        cloud._client._transport = httpx.MockTransport(stale_then_edited)
        assert cloud.connect_environment(project, poll_seconds=0)["state"] == "ready"
        assert refused[1]["answers"]["../config.json"]["sha256"] == (
            hashlib.sha256(b'{"flag": 7}').hexdigest()
        )
        config.write_bytes(b'{"flag": 1}')
        service.environment = ready
        # A committed helper a build read is answered from its commit again in the
        # replay, whatever its working copy holds since, and after a commit of another
        # file.
        ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
        for argv in (["init", "-q"], ["add", "config.json"], ["commit", "-qm", "a"]):
            subprocess.run(["git", "-C", str(tmp_path), *ident, *argv], check=True)  # noqa: S603, S607
        replays: list[dict] = []

        def committed_replay(request):
            if request.url.path.endswith("/inputs"):
                service.environment = ready
                return httpx.Response(202, json=ready)
            if request.method == "POST" and request.url.path.endswith("/environments"):
                replays.append(json.loads(request.content))
                if len(replays) == 2:
                    config.write_bytes(b'{"flag": 8}')
                    (tmp_path / "note.md").write_text("x")
                    for argv in (["add", "note.md"], ["commit", "-qm", "b"]):
                        subprocess.run(["git", "-C", str(tmp_path), *ident, *argv], check=True)  # noqa: S603, S607
                    return httpx.Response(
                        409,
                        json={
                            "error": {
                                "code": "inputs_required",
                                "message": "a",
                                "paths": ["../config.json"],
                            }
                        },
                    )
            return service.handle(request)

        service.environment = asking
        cloud._client._transport = httpx.MockTransport(committed_replay)
        # Keep the connected project journal separate from the later fresh-connect cases.
        connected_project = shutil.copytree(project, tmp_path / "connected-project")
        connected = ProjectSession(cloud, connected_project)
        connected.connect()
        assert connected.doctor()["compatible"]
        assert connected.connect()["workspace_id"]
        assert replays[-1]["inputs"]["../config.json"] == answers["../config.json"]
        shutil.rmtree(tmp_path / ".git")
        config.write_bytes(b'{"flag": 1}')
        service.environment = ready
        # A resend refused as stale does not undo an earlier send whose reply was lost.
        sends: list[dict] = []

        def lost_then_stale(request):
            if request.url.path.endswith("/inputs"):
                sends.append(json.loads(request.content))
                if len(sends) == 1:
                    raise httpx.ReadTimeout("reply lost", request=request)
                if len(sends) == 2:
                    config.write_bytes(b'{"flag": 9}')
                    return httpx.Response(
                        409, json={"error": {"code": "stale_attempt", "message": "moved on"}}
                    )
                service.environment = ready
                return httpx.Response(202, json=ready)
            return service.handle(request)

        resending = LeanWarpCloud(
            "secret", base_url="https://api.example", retries=1,
            transport=httpx.MockTransport(lost_then_stale),
        )  # fmt: skip
        service.environment = asking
        with resending, pytest.raises(ProjectError, match="commit"):
            resending.connect_environment(project, poll_seconds=0, timeout=30)
        config.write_bytes(b'{"flag": 1}')
        service.environment = ready
        # A failed build and its retry within one connect read the same files too.
        failed = {**asking, "state": "failed", "input_requests": [],
                  "error": {"code": "dependency_build_failed"}}  # fmt: skip
        retried = {**asking, "attempt_id": "r2", "input_token": "e" * 64}

        def retrying(request):
            if request.url.path.endswith("/inputs"):
                if json.loads(request.content)["attempt_id"] == "r2":
                    service.environment = ready
                    return httpx.Response(202, json=ready)
                service.environment = failed
                return httpx.Response(202, json=failed)
            if request.url.path.endswith("/retry"):
                config.write_bytes(b'{"flag": 6}')
                service.environment = retried
                return httpx.Response(202, json=retried)
            return service.handle(request)

        service.environment = asking
        cloud._client._transport = httpx.MockTransport(retrying)
        with pytest.raises(ProjectError, match="commit"):
            ProjectSession(cloud, project).connect(retry=True, timeout=30)
        config.write_bytes(b'{"flag": 1}')
        service.environment = ready
        # A ready set whose build read those files is reused only with the project's answers.
        submissions: list[dict] = []

        def replay(request):
            if request.method == "POST" and request.url.path.endswith("/environments"):
                submissions.append(json.loads(request.content))
                if len(submissions) == 1:
                    return httpx.Response(
                        409,
                        json={
                            "error": {
                                "code": "inputs_required",
                                "message": "answer",
                                "paths": ["../config.json"],
                            }
                        },
                    )
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(replay)
        assert cloud.connect_environment(project, poll_seconds=0)["state"] == "ready"
        assert submissions[1]["inputs"] == {"../config.json": answers["../config.json"]}

        # An answer changed after it was read, before attaching, refuses the connect;
        # a committed one is read from its commit, which only a new commit changes.
        def git(*argv: str) -> None:
            identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run(["git", "-C", str(tmp_path), *identity, *argv], check=True)  # noqa: S603, S607

        def late(edit: Callable[[], None]) -> Callable[[httpx.Request], httpx.Response]:
            def handle(request: httpx.Request) -> httpx.Response:
                response = replay(request)
                if len(submissions) == 2 and request.url.path.endswith("/environments"):
                    edit()
                return response

            return handle

        def plain() -> None:
            git("init", "-q")
            git("add", "config.json")
            git("commit", "-qm", "a")

        def linked() -> None:
            # A linked worktree or submodule: its .git is a file naming the repository.
            git("init", "-q", f"--separate-git-dir={tmp_path / 'repository'}")
            git("add", "config.json")
            git("commit", "-qm", "a")

        def symlink() -> None:
            # The commit holds a link whose target's text is the file's bytes.
            config.unlink()
            config.symlink_to('{"flag": 1}')
            plain()
            config.unlink()

        edited = lambda: config.write_bytes(b'{"flag": 3}')  # noqa: E731
        for setup, edit, refused in (
            (None, edited, True),
            # Written back with the very same bytes: the file still changed after it
            # was read, so the answers cannot be shown to have held together.
            (None, lambda: config.write_bytes(config.read_bytes()), True),
            (plain, edited, False),
            (linked, edited, False),
            (symlink, edited, True),
            (plain, lambda: (config.write_bytes(b"{}"), git("commit", "-qam", "b")), True),
        ):
            config.write_bytes(b'{"flag": 1}')
            if setup is not None:
                setup()
                config.write_bytes(b'{"flag": 1}')
            submissions.clear()
            cloud._client._transport = httpx.MockTransport(late(edit))
            if refused:
                with pytest.raises(ProjectError, match="commit"):
                    cloud.connect_environment(project, poll_seconds=0)
            else:
                assert cloud.connect_environment(project, poll_seconds=0)["state"] == "ready"
            if setup is plain and refused is False:
                # A name git would read as a pathspec is matched literally.
                (tmp_path / ":config.json").write_bytes(b'{"flag": 1}')
                magic: dict = {}
                project_answers(project, ["../:config.json"], committed=magic)
                assert magic == {}
                (tmp_path / ":config.json").unlink()
            for made in (tmp_path / ".git", tmp_path / "repository"):
                if made.is_dir() and not made.is_symlink():
                    shutil.rmtree(made)
                else:
                    made.unlink(missing_ok=True)
        config.write_bytes(b'{"flag": 1}')
        # An answer an edit invalidated between two batches starts the exchange over:
        # the set is attached only with answers that held together.
        submissions.clear()

        def refuse(paths: list[str]) -> httpx.Response:
            return httpx.Response(
                409, json={"error": {"code": "inputs_required", "message": "a", "paths": paths}}
            )

        def edited(request):
            if request.method == "POST" and request.url.path.endswith("/environments"):
                submissions.append(json.loads(request.content))
                given = submissions[-1].get("inputs", {})
                if len(submissions) == 2:
                    config.write_bytes(b'{"flag": 2}')
                if "../config.json" not in given:
                    return refuse(["../config.json"])
                if "../other.json" not in given:
                    return refuse(["../other.json"])
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(edited)
        assert cloud.connect_environment(project, poll_seconds=0)["state"] == "ready"
        assert [sorted(item.get("inputs", {})) for item in submissions] == [
            [],
            ["../config.json"],
            [],
            ["../config.json"],
            ["../config.json", "../other.json"],
        ]
        assert submissions[-1]["inputs"]["../config.json"]["sha256"] == (
            hashlib.sha256(b'{"flag": 2}').hexdigest()
        )
        # One budget for the whole connect: files that keep changing are reported
        # after a few restarts, and replay honours the connect's deadline.
        submissions.clear()

        def changing(request):
            if request.method == "POST" and request.url.path.endswith("/environments"):
                submissions.append(json.loads(request.content))
                # Every batch asks something new while the config keeps changing.
                config.write_bytes(str(len(submissions)).encode())
                return refuse(["../config.json", f"../p{len(submissions)}.json"])
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(changing)
        with pytest.raises(LeanWarpCloudError, match="kept changing"):
            cloud.connect_environment(project, poll_seconds=0)
        cloud._client._transport = httpx.MockTransport(replay)
        submissions.clear()
        with pytest.raises(ConnectTimeout):
            cloud.connect_environment(project, timeout=0, poll_seconds=0)
        assert len(submissions) == 1
        # Nor does an upload outlast it: only the first request is exempt.
        uploads: list[str] = []

        def uploading(request):
            if request.method == "POST" and request.url.path.endswith("/environments"):
                return httpx.Response(
                    409, json={"error": {"code": "upload_required", "message": "upload"}}
                )
            uploads.append(request.url.path)
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(uploading)
        with pytest.raises(ConnectTimeout):
            cloud.connect_environment(project, timeout=0, poll_seconds=0)
        assert uploads == []


def test_doctor_reports_the_connection_without_writes(tmp_path):
    (tmp_path / "Main.lean").write_text("example : True := by trivial")
    (tmp_path / "lean-toolchain").write_text(TOOLCHAIN)
    with api() as (service, cloud):
        session = ProjectSession(cloud, tmp_path)
        session.connect()
        before = session.path.read_bytes()
        service.requests.clear()
        report = session.doctor()
        assert report["compatible"] is True
        assert "build_example" not in report
        assert report["environment"]["environment_id"] == "e"
        assert all(request.method == "GET" for request in service.requests)
        assert session.path.read_bytes() == before
        (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.34.1")
        assert "changed" in session.doctor()["message"]


def test_doctor_requires_recovery_for_uncertain_creation(tmp_path):
    (tmp_path / "Main.lean").write_text("example : True := by trivial")
    (tmp_path / "lean-toolchain").write_text(TOOLCHAIN)
    with api() as (service, cloud):
        service.lose = "/workspaces"
        session = ProjectSession(cloud, tmp_path)
        with pytest.raises(LeanWarpTransportError):
            session.connect()
        before = session.path.read_bytes()
        report = session.doctor()
        assert report["recovery_required"] and not report["compatible"]
        assert session.path.read_bytes() == before
        assert service.workspace_count == 1


@pytest.mark.parametrize("mathlib", [True, False])
def test_plain_project_can_sync_deletion_of_its_last_file(tmp_path, monkeypatch, mathlib):
    source = tmp_path / "Main.lean"
    source.write_text("example : True := by trivial")
    chosen = {} if mathlib else {"mathlib": False}
    with api() as (service, cloud):
        monkeypatch.setattr(cli, "load_client", lambda **_: nullcontext(cloud))
        flag = [] if mathlib else ["--no-mathlib"]
        assert cli.main(["--project", str(tmp_path), "connect", *flag]) == 0
        assert service.environment_requests == [{"lean_toolchain": TOOLCHAIN, **chosen}]
        session = ProjectSession(cloud, tmp_path)
        # The choice is the connection's: switching it means connecting again.
        with pytest.raises(SessionError, match="disconnect"):
            session.connect(mathlib=not mathlib)
        session.sync()
        source.unlink()
        session.sync()
        assert service.sources == {}
        assert service.revision == 2
        assert session.doctor()["connected"] is True


def test_mcp_offers_toolchains_environments_and_connect_without_selection(tmp_path):
    from leanwarp_cloud.mcp_server import create_server

    with api() as (service, cloud):
        server = create_server(cloud, str(tmp_path))

        async def call():
            tools = {tool.name: tool for tool in await server.list_tools()}
            assert {"versions", "environments", "doctor", "connect"} <= set(tools)
            assert "environment" not in json.dumps(tools["connect"].inputSchema["properties"])
            assert "libraries" in tools["connect"].inputSchema["properties"]
            result = await server.call_tool("versions", {})
            blocks = result[0] if isinstance(result, tuple) else result
            assert json.loads(blocks[0].text)["toolchains"][0]["lean_toolchain"] == TOOLCHAIN
            # Core Lean alone is asked for by name, and reaches the environment request.
            (tmp_path / "Main.lean").write_text("example : True := by trivial")
            await server.call_tool("connect", {"mathlib": False})
            assert service.environment_requests[-1] == {
                "lean_toolchain": TOOLCHAIN,
                "mathlib": False,
            }

        asyncio.run(call())


def test_a_connect_makes_no_request_past_its_deadline(tmp_path, monkeypatch):
    """Once the first request is made, every later one, a resend, an upload's blob
    or a poll after its sleep included, waits on the connect's own deadline. Time
    passes only when the client sleeps or a step below spends it."""
    project = lake_project(tmp_path)
    now = [1000.0]
    monkeypatch.setattr(client_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        client_module.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
    )
    with api() as (service, cloud):
        cloud._retries = None  # resend as the default client would
        sent: list[tuple[str, str]] = []

        def busy(paths: tuple[str, ...]):
            def handle(request):
                sent.append((request.method, request.url.path))
                if request.url.path.endswith(paths):
                    assert request.extensions["leanwarp_deadline"] == now[0] + 1
                    assert request.extensions["timeout"]["read"] <= 1
                    # Spends the connect's budget, then asks to be retried.
                    now[0] += 5
                    return httpx.Response(
                        503,
                        headers={"Retry-After": "2"},
                        json={"error": {"code": "service_unavailable", "message": "busy"}},
                    )
                return service.handle(request)

            return handle

        # A resend of the first submission waits on the deadline: one attempt only.
        cloud._client._transport = httpx.MockTransport(busy(("/environments",)))
        with pytest.raises(ConnectTimeout):
            cloud.connect_environment(project, timeout=1, poll_seconds=0)
        assert [method for method, _ in sent] == ["POST"]

        # An upload receipt that spends the budget is followed by no blob and no resend.
        sent.clear()

        def upload_first(request):
            if request.method == "POST" and request.url.path.endswith("/environments"):
                sent.append(("POST", "environments"))
                return httpx.Response(
                    409, json={"error": {"code": "upload_required", "message": "upload"}}
                )
            return busy(("/environment-uploads",))(request)

        cloud._client._transport = httpx.MockTransport(upload_first)
        with pytest.raises((LeanWarpCloudError, ConnectTimeout)):
            cloud.connect_environment(project, timeout=1, poll_seconds=0)
        assert [method for method, _ in sent] == ["POST", "POST"]
        assert sent[-1][1].endswith("/environment-uploads")

        # A poll whose sleep crosses the deadline makes no read.
        sent.clear()
        service.environment = {**service.environment, "state": "building", "phase": "compiling"}

        def building(request):
            sent.append((request.method, request.url.path))
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(building)
        began = now[0]
        with pytest.raises(ConnectTimeout):
            cloud.connect_environment(project, timeout=1, poll_seconds=5)
        # It reached the poll (submitted, and found the build running), then read nothing.
        assert sent[-1][0] == "POST" and sent[-1][1].endswith("/environments")
        assert not any(method == "GET" for method, _ in sent)
        # Its sleep ran to the deadline, no further.
        assert now[0] - began == 1


def test_snapshot_and_helper_reads_share_credential_exclusions(tmp_path, capsys):
    project = lake_project(tmp_path)
    package = tmp_path / "sibling"
    (package / ".aws").mkdir()
    (package / ".kube").mkdir()
    sentinel = b"non-secret test sentinel"
    for name in (
        ".aws/credentials",
        ".netrc",
        ".env.local",
        ".npmrc",
        ".kube/config",
        "id_ed25519",
        "Server.PEM",
    ):
        (package / name).write_bytes(sentinel)
        with pytest.raises(ProjectError, match="never sends"):
            project_answers(project, ["../sibling/" + name])
    # The tree is what a clone of it holds: its own ignore files apply, and a file
    # in an ignored directory stays out even if a later rule names it.
    (package / ".gitignore").write_text("secrets/\n!secrets/Keep.lean\n*.log\n")
    (package / ".leanwarpignore").write_text("Draft.lean\n")
    (package / "secrets").mkdir()
    for name in ("secrets/Keep.lean", "build.log", "Draft.lean"):
        (package / name).write_bytes(sentinel)
    (package / "id_ed25519.pub").write_text("public")
    inputs = project_inputs(project)
    assert sentinel not in inputs.blobs.values()
    sibling, nested = inputs.request["path_trees"]
    listed = [item["path"] for item in json.loads(inputs.blobs[sibling["sha256"]])["files"]]
    assert listed == [".gitignore", ".leanwarpignore", "Sibling.lean", "id_ed25519.pub"]
    # What the tree leaves out, the build cannot ask for later: refused, never absent.
    (package / "link.log").symlink_to(package / "Sibling.lean")
    for name in (
        "secrets/Keep.lean",
        "secrets",
        "build.log",
        "missing.log",
        "link.log",
        "Draft.lean",
    ):
        refused = re.escape(f"read ../sibling/{name}, which the path dependency ../sibling")
        with pytest.raises(ProjectError, match=refused):
            project_answers(project, ["../sibling/" + name])
    answers = project_answers(project, ["../sibling", "../sibling/Sibling.lean"])[0]
    assert ["secrets", "directory"] in answers["../sibling"]["entries"]
    assert answers["../sibling/Sibling.lean"]["kind"] == "file"
    # A directory where an ignore file would be is none, and can itself be ignored.
    (project / "vendor" / "nested" / ".gitignore").mkdir()
    (project / "vendor" / "nested" / ".leanwarpignore").write_text(".gitignore/\n")
    inputs = project_inputs(project)
    nested = inputs.request["path_trees"][1]
    assert [item["path"] for item in json.loads(inputs.blobs[nested["sha256"]])["files"]] == [
        ".leanwarpignore",
        "Nested.lean",
    ]
    with pytest.raises(ProjectError, match="dependency vendor/nested"):
        project_answers(project, ["vendor/nested/.gitignore"])
    # `files --dependencies` previews exactly what connect sends, with no key.
    assert cli.main(["--project", str(project), "files", "--dependencies"]) == 0
    preview = json.loads(capsys.readouterr().out)["dependencies"]
    assert [tree["dir"] for tree in preview] == ["../sibling", "vendor/nested"]
    assert preview[1]["files"] == [
        {"path": ".leanwarpignore", "bytes": 12},
        {"path": "Nested.lean", "bytes": 15},
    ]
    assert [(item["path"], item["bytes"]) for item in preview[0]["files"]] == [
        (path, (package / path).stat().st_size) for path in listed
    ]
    assert cli.main(["--project", str(project), "files"]) == 0
    assert "dependencies" not in json.loads(capsys.readouterr().out)
    manifest = project / "lake-manifest.json"
    manifest.write_text(manifest.read_text().replace("../sibling", "../sibling/.aws"))
    with pytest.raises(ProjectError, match="credential location"):
        project_inputs(project)


def test_upload_receipts_split_by_both_byte_and_file_limits(monkeypatch):
    monkeypatch.setattr(client_module, "_UPLOAD_BATCH", 2)
    monkeypatch.setattr(client_module, "_UPLOAD_RECEIPT_BYTES", 5)
    blobs = {"a": b"123", "b": b"456", "c": b"78", "d": b""}
    assert list(
        client_module._upload_batches({name: len(data) for name, data in blobs.items()})
    ) == [
        {"a": 3},
        {"b": 3, "c": 2},
        {"d": 0},
    ]


def test_resumed_workspace_rechecks_helpers_used_to_select_its_environment(tmp_path):
    project = lake_project(tmp_path)
    helper = project / "dependency.txt"
    helper.write_text("first")
    with api() as (service, cloud):
        ready = service.environment
        service.environment = {
            **ready,
            "state": "building",
            "input_requests": ["dependency.txt"],
            "input_token": "c" * 64,
        }

        def answer(request):
            if request.url.path.endswith("/inputs"):
                service.environment = ready
                return httpx.Response(202, json=ready)
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(answer)
        ProjectSession(cloud, project).connect()
        resumed = ProjectSession(cloud, project)
        assert resumed.connect()["workspace_id"]
        helper.write_text("second")
        with pytest.raises(SessionError, match="changed"):
            resumed.connect()
        assert resumed.doctor()["compatible"] is False


@contextmanager
def environment_api(paths, selected=None):
    """A ready set requires the project's observations before it can be attached.
    With ``selected``, the reply names the paths the selected set read, as a
    service does that chose among sets with different reads."""
    with api() as (service, cloud):

        def handle(request):
            if request.method == "POST" and request.url.path.endswith("/environments"):
                answers = json.loads(request.content).get("inputs", {})
                if set(paths) - answers.keys():
                    return httpx.Response(
                        409, json={"error": {"code": "inputs_required", "paths": paths}}
                    )
                if selected is not None:
                    reply = service.handle(request)
                    return httpx.Response(
                        reply.status_code, json={**reply.json(), "observed_paths": selected}
                    )
            if request.method in {"POST", "PUT"} and request.url.path.endswith(("/files", "/run")):
                body = json.loads(request.content)
                if set(body["files"]) & set(paths if selected is None else selected):
                    return httpx.Response(
                        409, json={"error": {"code": "sealed_configuration_path"}}
                    )
            return service.handle(request)

        cloud._client._transport = httpx.MockTransport(handle)
        yield service, cloud


@pytest.mark.parametrize("command", ["sync", "submit"])
def test_first_source_update_keeps_configuration_sources_out_of_source_sync(tmp_path, command):
    project = lake_project(tmp_path)
    (project / "Config.lean").write_text("def selected := true\n")
    source = project / "Main.lean"
    source.write_text("example : True := by trivial\n")
    with environment_api(["Config.lean"]) as (service, cloud):
        session = ProjectSession(cloud, project)
        session.connect()
        assert json.loads(session.path.read_text())["files"] == {}
        source.write_text("example : True := trivial\n")
        if command == "sync":
            session.sync()
        else:
            session.submit("check", {"file": "Main.lean"})
        # Only the edit: the base has the rest, and the environment what its build read.
        assert service.sources == {"Main.lean": source.read_text()}
        updates = [r for r in service.requests if r.url.path.endswith(("/files", "/run"))]
        assert len(updates) == 1
        assert updates[0].url.path.endswith("/files" if command == "sync" else "/run")
        assert json.loads(updates[0].content)["files"] == service.sources
        assert set(json.loads(session.path.read_text())["files"]) == {"Main.lean"}
        revision = service.revision
        session.sync()
        assert service.revision == revision
        source.write_text("example : False := by sorry\n")
        session.submit("check", {"file": "Main.lean"})
        assert service.sources == {"Main.lean": source.read_text()}
        assert service.revision == revision + 1


@pytest.mark.parametrize("command", ["sync", "submit"])
@pytest.mark.parametrize("change", ["edit", "delete", "add"])
def test_changed_environment_file_requires_reconnect_before_first_update(tmp_path, command, change):
    project = lake_project(tmp_path)
    helper = project / "Config.lean"
    helper.write_text("def selected := true\n")
    (project / "Main.lean").write_text("example : True := by trivial\n")
    # A library without a file yet, and a package's name Lake looks for as a path.
    (project / "Q").mkdir()
    named = r"Config\.lean"
    with environment_api(["Config.lean", "Q", "aesop"]) as (service, cloud):
        session = ProjectSession(cloud, project)
        session.connect()
        if change == "edit":
            helper.write_text("def selected := false\n")
        elif change == "add":
            (project / "Q/A.lean").write_text("def a := 1\n")
            (project / "aesop").mkdir()
            named = r"Q \(an empty folder when .*\), aesop \(not there when the base was built\)"
        else:
            helper.unlink()
        before = session.path.read_bytes()
        service.requests.clear()
        # It names what changed and the way to a new base.
        with pytest.raises(SessionError, match=named + r".*connect --new-base") as error:
            if command == "sync":
                session.sync()
            else:
                session.submit("check", {"file": "Main.lean"})
        assert error.value.code == "base.changed"
        assert service.requests == []
        assert session.path.read_bytes() == before


@pytest.mark.parametrize("selected", [None, ["Config.lean"]])
def test_only_the_selected_sets_reads_are_left_out_of_sources(tmp_path, selected):
    project = lake_project(tmp_path)
    (project / "Config.lean").write_text("def selected := true\n")
    # Read only by a ready set the answers ruled out.
    extra = project / "Extra.lean"
    extra.write_text("def extra := 1\n")
    (project / "Main.lean").write_text("import Extra\n")
    with environment_api(["Config.lean", "Extra.lean"], selected) as (service, cloud):
        session = ProjectSession(cloud, project)
        session.connect()
        session.sync()
        assert service.sources == {}
        if selected is None:
            # A service that does not name the selected set's reads: all are its own.
            extra.write_text("def extra := 2\n")
            with pytest.raises(SessionError, match=r"Extra\.lean"):
                session.sync()
            return
        # It is an ordinary source: an edit syncs, never a configuration change.
        extra.write_text("def extra := 2\n")
        session.submit("check", {"file": "Main.lean"})
        assert service.sources["Extra.lean"] == extra.read_text()


def test_environment_files_count_against_no_upload_limit(tmp_path, monkeypatch):
    from leanwarp_cloud.session import project_upload_plan

    project = lake_project(tmp_path)
    helpers = ["HelperA.lean", "HelperB.lean"]
    for helper in helpers:
        (project / helper).write_text("-- " + "x" * 550 * 1024 + "\n")
    source = project / "Main.lean"
    with environment_api(helpers) as (service, cloud):
        session = ProjectSession(cloud, project)
        session.connect()
        source.write_text("example : True := by trivial\n")
        report = session.doctor()
        assert (report["compatible"], report["upload"]["file_count"]) == (True, 1)
        session.sync()
        assert service.sources == {"Main.lean": source.read_text()}
        assert set(project_upload_plan(project).sizes) == {"Main.lean"}
        assert session.reconcile()["upload"] == []

        # Files the environment's build read are still base files the workspace holds:
        # each is checked.
        def check_chunk(kind, payload, **kwargs):
            assert (kind, payload["files"]) == ("check_files", [*helpers, "Main.lean"])
            return {"state": "cancelled", "kind": kind, "operation_id": "cancelled"}

        monkeypatch.setattr(session, "submit_and_wait", check_chunk)
        assert session.check_all()["files"] == 3
        # A file whose path is no module is in the base and can be changed, never checked.
        (project / "no-module.lean").write_text("-- a script\n")
        report = session.check_all()
        assert (report["files"], report["not_checked"]) == (4, 4)
        assert report["cannot_check"] == ["no-module.lean"]
        with pytest.raises(ProjectError, match=r"no-module\.lean cannot be checked"):
            session.submit("check", {"file": "no-module.lean"})
        session.sync()
        assert "no-module.lean" in service.sources
        # Connected and ready, a source its next sync refuses still makes it not ready.
        (project / "Big.lean").write_bytes(b"x" * (8 * 1024 * 1024 + 1))
        report = session.doctor()
        assert report["compatible"] is False
        assert report["message"].startswith("Big.lean is larger than")


@pytest.mark.parametrize(
    ("issue", "named"),
    [
        ("oversize", "Big.lean is larger than"),
        ("path", r"'Bad\nName.lean' cannot be uploaded"),
        ("ignored import", "imports Hidden"),
        ("secret", "has a URL with a credential"),
        ("link", "Linked.lean cannot be read; symlinked"),
    ],
)
def test_doctor_refuses_a_file_no_base_may_hold(tmp_path, issue, named):
    from leanwarp_cloud.session import check_project

    project = lake_project(tmp_path)
    # Neither is the project's own: its configuration, and a path dependency's file.
    (project / "lakefile.lean").write_text("import Lake\npackage p\n")
    (project / "vendor" / "nested" / "Bad\nName.lean").write_text("")
    if issue == "oversize":
        (project / "Big.lean").write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    elif issue == "path":
        (project / "Bad\nName.lean").write_text("")
    elif issue == "ignored import":
        (project / "Main.lean").write_text("import Hidden\n")
        (project / "Hidden.lean").write_text("def hidden := 1\n")
        (project / ".leanwarpignore").write_text("Hidden.lean\n")
        # No Git package, whose locked commit might supply the import.
        manifest = {"version": "1.1.0", "name": "project", "packages": MANIFEST_PACKAGES[1:]}
        (project / "lake-manifest.json").write_text(json.dumps(manifest))
    elif issue == "secret":
        (project / "inner").mkdir()
        (project / "inner" / "lakefile.lean").write_text('"https://u:p@example.com/x"\n')
    else:
        (project / "Linked.lean").symlink_to(project / "Main.lean")
    with environment_api([]) as (service, cloud):
        report = check_project(project, cloud.versions())
        assert report["compatible"] is False
        assert named in report["message"]
        service.requests.clear()
        with pytest.raises(ProjectError):
            ProjectSession(cloud, project).connect()
        sent = [r for r in service.requests if not r.url.path.endswith("/account")]
        assert sent == []


@pytest.mark.parametrize("delivered", [False, True])
def test_a_session_runs_from_a_lake_projects_main_folder(tmp_path, monkeypatch, capsys, delivered):
    """From a folder inside it, names are not Lake's: `import B` was the folder's own B,
    so a proof Lake refuses could pass. It is refused before anything is sent."""
    from leanwarp_cloud.mcp_server import create_server
    from mcp.server.fastmcp.exceptions import ToolError

    project = lake_project(tmp_path)
    sub = project / "sub"
    sub.mkdir()
    (project / "B.lean").write_text("def p : Nat := 1\n")
    (sub / "B.lean").write_text("def p : Nat := 2\n")
    (sub / "A.lean").write_text("import B\ntheorem t : p = 2 := by rfl\n")
    with api() as (service, cloud):
        # A connection an earlier SDK made there, with a request it never settled.
        session = ProjectSession(cloud, sub)
        with monkeypatch.context() as earlier:
            earlier.setattr(session_module, "subfolder_problem", lambda root: None, raising=False)
            session.connect()
            session.sync()
            if delivered:
                service.lose = "/operations"
            else:

                def offline(*args, **kwargs):
                    raise LeanWarpTransportError("offline before delivery")

                earlier.setattr(cloud, "submit", offline)
            with pytest.raises(LeanWarpTransportError):
                session.submit("check", {"file": "A.lean"})
        before = session.path.read_bytes()
        assert json.loads(before)["pending"]["method"] == "submit"
        service.requests.clear()
        for refused in (
            session.connect,
            lambda: session.connect(workspace_id="another"),
            session.sync,
            session.apply,
            session.reconcile,
            session.check_all,
            session.wait,
            session.cancel,
            session.disconnect,
            lambda: session.submit("check", {"file": "A.lean"}),
            lambda: session.submit_and_wait("check", {"file": "A.lean"}, wait_seconds=0),
        ):
            with pytest.raises(ProjectError) as problem:
                refused()
            for told in (f"run LeanWarp from {project}", "sub/Main.lean", "leanwarp stop"):
                assert told in str(problem.value)
        # Not even the unsettled request was sent again.
        assert service.requests == [] and session.path.read_bytes() == before

        server = create_server(cloud, str(sub))
        for tool, arguments in (("connect", {}), ("check", {"file": "A.lean"}), ("apply", {})):
            with pytest.raises(ToolError, match="run LeanWarp from"):
                asyncio.run(server.call_tool(tool, arguments))
        assert service.requests == [] and session.path.read_bytes() == before

        # What only reports says so too, signed in or not.
        monkeypatch.setattr(cli, "load_client", lambda **_: nullcontext(cloud))
        monkeypatch.setattr(cli, "LeanWarpCloud", lambda *_, **__: nullcontext(cloud))
        for signed_in in (True, False):
            monkeypatch.setattr(cli, "signed_in", lambda known=signed_in: known)
            assert cli.main(["--project", str(sub), "doctor"]) == 1
            report = json.loads(capsys.readouterr().out)
            assert report["compatible"] is False
            assert f"run LeanWarp from {project}" in report["message"]
        assert cli.main(["--project", str(sub), "files"]) == 1
        assert f"run LeanWarp from {project}" in json.loads(capsys.readouterr().out)["problems"][0]

        # The old connection is still readable, recoverable and stoppable.
        assert session.recover()["state"] == "completed"
        assert session.status()["operation"]["state"] == "completed"
        assert session.wait()["state"] == "completed"
        # Even with no pending request, no prune preview or old confirmation may
        # compare workspace paths with the legacy subfolder's paths.
        recovered = session.path.read_bytes()
        service.requests.clear()
        for token in (None, "previous-token"):
            with pytest.raises(ProjectError, match="run LeanWarp from"):
                session.prune(confirm=token)
        assert service.requests == [] and session.path.read_bytes() == recovered
        stopped = {"workspace_id": "w", "state": "stopped", "generation": 1}
        monkeypatch.setattr(cloud, "stop", lambda *_, **__: stopped)
        monkeypatch.setattr(cloud, "workspace", lambda _: stopped)
        assert session.stop() == stopped
        assert session.disconnect() == {"status": "disconnected", "workspace_id": "w"}

        # The main folder is accepted however it is named, and so is a folder with a
        # lakefile of its own, or one outside any Lake project.
        (tmp_path / "link").symlink_to(project)
        monkeypatch.chdir(sub)
        named = [project, f"{project}/", "..", "../", "../sub/..", tmp_path / "link"]
        (sub / "own").mkdir()
        (sub / "own" / "lakefile.toml").write_text('name = "own"\n')
        (tmp_path / "plain").mkdir()
        for accepted in (*named, sub / "own", tmp_path / "plain"):
            assert session_module.subfolder_problem(accepted) is None, accepted
        # A link to the folder inside is that folder.
        (tmp_path / "inside").symlink_to(sub)
        for refused in (".", "./", tmp_path / "inside", f"{project}/sub/"):
            assert session_module.subfolder_problem(refused), refused


def test_environment_directory_listing_keeps_existing_source_bytes_mutable(tmp_path):
    project = lake_project(tmp_path)
    directory = project / "Sources"
    directory.mkdir()
    source = directory / "Main.lean"
    source.write_text("example : True := by trivial\n")
    with environment_api(["Sources"]) as (service, cloud):
        session = ProjectSession(cloud, project)
        session.connect()
        session.submit("check", {"file": "Sources/Main.lean"})
        source.write_text("example : False := by sorry\n")
        session.submit("check", {"file": "Sources/Main.lean"})
        assert service.sources["Sources/Main.lean"] == source.read_text()
        (directory / "New.lean").write_text("def added := 1\n")
        service.requests.clear()
        with pytest.raises(SessionError, match=r"Sources.*connect --new-base"):
            session.submit("check", {"file": "Sources/Main.lean"})
        assert service.requests == []


def test_committed_environment_file_keeps_its_build_bytes_until_reconnect(tmp_path, capsys):
    project = lake_project(tmp_path)
    helper = project / "Config.lean"
    helper.write_text("def selected := true\n")

    def git(*args):
        subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "-C",
                str(project),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("add", "Config.lean")
    git("commit", "-qm", "configuration")
    with environment_api(["Config.lean"]) as (service, cloud):
        told: list[str] = []
        session = ProjectSession(cloud, project, warn=told.append)
        assert "notices" not in session.connect()
        observed = json.loads(session.path.read_text())["input_observations"]
        assert observed["Config.lean"].startswith("gitblob:")
        assert "notices" not in session.submit("check", {"file": "Main.lean"})
        assert told == []
        # A build answered from Git stays bound to that commit, even when its
        # working copy changes. Never overlay the dirty copy onto what the build read,
        # but say so wherever a result is read: checks read the committed version.
        helper.write_text("def selected := false\n")
        (notice,) = session.submit("check", {"file": "Main.lean"})["notices"]
        assert service.sources == {}
        assert notice.startswith("Config.lean differs from the committed version the base")
        assert "checks read that version" in notice
        assert "commit it and run `leanwarp connect --new-base`" in notice
        several = session_module.pinned_note(["a.bib", "b.bib", "c.bib", "d.bib"])
        assert several is not None
        assert several.startswith("a.bib, b.bib, c.bib and 1 more differ from the committed")
        assert "checks read those versions" in several and "commit them and run" in several
        from leanwarp_cloud.mcp_server import create_server
        from leanwarp_cloud.session import project_upload_plan

        server = create_server(cloud, str(project))

        async def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            content, _ = await server.call_tool(name, arguments)
            return json.loads(content[0].text)

        for results in (
            [session.sync(), session.status(), project_upload_plan(project).public()],
            [asyncio.run(tool(name, {})) for name in ("status", "files")],
            [asyncio.run(tool("check", {"file": "Main.lean"}))],
        ):
            # Once in each, though the session also tells its callback.
            assert all(result["notices"] == [notice] for result in results)
        assert told == [notice] * 3
        # A terminal shows the notice once: on stderr, not again in the rendered status.
        from leanwarp_cloud.terminal import render

        assert notice not in render(session.status())
        # A blocking check's submission and its wait both say it; the CLI writes it once.
        # A note that is true each time it is said, as a second rebuild's, is said again.
        said = cli._SAID.set(set())
        try:
            for note in (notice, notice, "a rebuild has started", "a rebuild has started"):
                cli._warn(note)
        finally:
            cli._SAID.reset(said)
        rebuild = "leanwarp: a rebuild has started\n"
        assert capsys.readouterr().err == f"leanwarp: {notice}\n" + rebuild * 2
        helper.write_text("def selected := true\n")
        assert "notices" not in session.status()
        helper.write_text("def selected := false\n")
        # Commits that keep the build-read file's committed bytes keep the session.
        git("commit", "-q", "--allow-empty", "-m", "nothing")
        git("add", "Main.lean")
        git("commit", "-qm", "a proof")
        session.submit("check", {"file": "Main.lean"})
        # A committed edit or deletion of it needs a reconnect; committing its
        # built bytes again does not.
        changes = [
            (("commit", "-qam", "edit"), False),
            (("commit", "-qam", "back"), True),
            (("rm", "-q", "--cached", "Config.lean"), False),
        ]
        for change, kept in changes:
            if kept:
                helper.write_text("def selected := true\n")
            git(*change)
            git("commit", "-q", "--allow-empty", "-m", "change")
            service.requests.clear()
            if kept:
                session.submit("check", {"file": "Main.lean"})
                continue
            with pytest.raises(SessionError, match=r"Config\.lean.*connect --new-base"):
                session.submit("check", {"file": "Main.lean"})
            assert service.requests == []


def test_each_file_the_base_read_from_git_is_compared_alone(tmp_path):
    from leanwarp_cloud.environment import _blob_fingerprint, uncommitted_reads

    project = lake_project(tmp_path)
    texts = {
        "data/a.bib": b"@a\n",
        "data/big.bin": b"x" * (1 << 20) + b"\n",
        "b.bib": b"@b\n",
        # Git passes over an empty `.git` folder: the project's repository holds it.
        "notes/c.txt": b"c\n",
    }
    for path, data in texts.items():
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_bytes(data)
    (project / "notes" / ".git").mkdir()

    def git(*args):
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "data")
    top = git("rev-parse", "--show-toplevel")
    saved = {
        path: _blob_fingerprint(str(project / path), top, git("rev-parse", f"HEAD:{path}"))
        for path in texts
    }
    assert uncommitted_reads(project, saved) == []
    # A `.git` linked to its folder is the repository, as git takes it, even inside
    # another one.
    (project / ".git").rename(tmp_path / "separate.git")
    (project / ".git").symlink_to(tmp_path / "separate.git")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)  # noqa: S603, S607
    assert uncommitted_reads(project, saved) == []
    # A large file is compared whole; git is asked of a pipe, never waiting on it.
    (project / "data/big.bin").write_bytes(b"y" * (1 << 20) + b"\n")
    (project / "b.bib").unlink()
    os.mkfifo(project / "b.bib")
    assert uncommitted_reads(project, saved) == ["b.bib", "data/big.bin"]
    # Committed, it is still not what the base read.
    git("add", "data/big.bin")
    git("commit", "-qm", "big")
    assert uncommitted_reads(project, saved) == ["b.bib", "data/big.bin"]
    # A folder gone takes its files with it, and leaves the others their notices.
    shutil.rmtree(project / "data")
    assert uncommitted_reads(project, saved) == ["b.bib", "data/a.bib", "data/big.bin"]


def test_a_finished_build_is_attached_while_every_read_still_holds(tmp_path):
    project = lake_project(tmp_path)

    def git(*args):
        subprocess.run(  # noqa: S603
            ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("add", "lakefile.toml", "lean-toolchain", "lake-manifest.json")
    git("commit", "-qm", "configuration")
    # Lake's own reads of a project with a lakefile.toml and a git dependency: the
    # lakefile it tries first, the dependency's URL as a path, the package's name.
    asked = ["lakefile.lean", "https:", "project", "lakefile.toml"]

    def edit(path, text):
        (project / path).parent.mkdir(exist_ok=True)
        (project / path).write_text(text)

    cases = [
        # A scratch file beside them, while the build runs: each is still absent.
        (lambda: edit("Scratch.lean", "example : True := trivial"), None),
        # A commit of another file: the commit holds the read files as they were.
        (lambda: (edit("docs/a.md", "x"), git("add", "docs"), git("commit", "-qm", "a")), None),
        # One of them appears, or a commit changes what the build read.
        (lambda: (project / "https:").mkdir(), r"https: \(absent\) changed"),
        (
            lambda: (edit("lakefile.toml", 'name = "other"\n'), git("commit", "-qam", "lake")),
            r"lakefile\.toml \(file\) changed",
        ),
    ]
    with api() as (service, cloud):
        ready = service.environment
        for change, refused in cases:
            building = {
                **ready,
                "state": "building",
                "phase": "loading",
                "input_requests": asked,
                "input_token": "c" * 64,
            }
            service.environment = building

            def answering(request, change=change):
                if request.url.path.endswith("/inputs"):
                    # Kernels without fine-grained timestamps stamp at their clock
                    # tick: let one pass, so the change shows in the stamps.
                    time.sleep(0.05)
                    change()
                    service.environment = ready
                    return httpx.Response(202, json=ready)
                return service.handle(request)

            cloud._client._transport = httpx.MockTransport(answering)
            if refused is None:
                assert cloud.connect_environment(project, poll_seconds=0)["state"] == "ready"
                continue
            with pytest.raises(ProjectError, match=refused) as raised:
                cloud.connect_environment(project, poll_seconds=0)
            # The finished build is kept, and connect again may attach to it; committing
            # helps only a file.
            assert raised.value.retryable
            assert "build finished and is kept" in str(raised.value)
            assert ("Commit a file" in str(raised.value)) == (r"\(file\)" in refused)
    # A still absent path holds through its directory's writes only if every read
    # path is the same in two reads after them: so all held together at one instant.
    (project / "https:").rmdir()
    stamps: dict = {}
    answered = project_answers(project, ["https:", "Main.lean"], stamps=stamps)[0]
    # Its directory written since it was read, whatever the clock's resolution: on
    # coarse file times, a write within the same tick leaves the stamp as it was.
    stamps["https:"] = (*stamps["https:"][:3], -1, -1)
    reads = []

    def rewritten_between(*args, **kwargs):
        reads.append(args)
        if len(reads) == 2:
            edit("Main.lean", "example : 1 = 1 := rfl")
        return project_answers(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(environment_module, "project_answers", rewritten_between)
        assert environment_module.changed_answers(project, answered, {}, stamps) == ["Main.lean"]
    assert len(reads) == 2


@pytest.mark.parametrize("mathlib,expected", [(True, "4.36.0"), (False, "4.37.0")])
def test_plain_connect_selects_newest_stable_compatible_with_requested_libraries(
    tmp_path, monkeypatch, mathlib, expected
):
    from leanwarp_cloud.session import check_project

    prefix = "leanprover/lean4:v"
    versions = {
        "toolchains": [
            {"lean_toolchain": prefix + version, "public_mathlib_commits": commits}
            for version, commits in [
                ("4.36.0", ["a" * 40]),
                ("4.37.0", []),
                ("4.38.0-rc1", ["b" * 40]),
            ]
        ]
    }
    (tmp_path / "Main.lean").write_text("example : True := by trivial")
    with api() as (service, cloud):
        monkeypatch.setattr(cloud, "versions", lambda: versions)
        assert check_project(tmp_path, versions)["project"]["lean_toolchain"] == prefix + "4.36.0"
        ProjectSession(cloud, tmp_path).connect(mathlib=mathlib)
        assert service.environment_requests[0]["lean_toolchain"] == prefix + expected
    (tmp_path / "lean-toolchain").write_text(prefix + "4.37.0")
    report = check_project(tmp_path, versions)
    assert report["compatible"] is False
    assert report["project"]["lean_toolchain"] == prefix + "4.37.0"
