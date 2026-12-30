"""check --all reuses a strict pass only while the file, its imports and the check
identity are unchanged."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from contextlib import suppress
from pathlib import Path

import pytest
from leanwarp_cloud import ProjectSession, UsageError, cli
from leanwarp_cloud import session as session_module
from leanwarp_cloud.check_cache import CACHE_NAME, CheckCache, file_keys

from .test_ci import project, run  # noqa: F401 - the fixture

CHAIN = {
    "Root.lean": "theorem root : True := trivial\n",
    "Middle.lean": "import Root\ntheorem middle : True := root\n",
    "Leaf.lean": "import Middle\ntheorem leaf : True := middle\n",
}


def checked(service) -> list[list[str]]:
    """The files of each batch sent since the last call."""
    batches = [
        sorted(json.loads(request.content)["payload"]["files"])
        for request in service.requests
        if request.method == "POST"
        and request.url.path.endswith(("/run", "/operations"))
        and json.loads(request.content)["kind"] == "check_files"
    ]
    service.requests.clear()
    return batches


@pytest.fixture
def chain(project):  # noqa: F811
    root, service = project
    (root / "Main.lean").unlink()
    for name, text in CHAIN.items():
        (root / name).write_text(text)
    service.check_identity = "identity-1"
    return root, service


@pytest.mark.parametrize(
    ("edited", "again"),
    [("Leaf.lean", ["Leaf.lean"]), ("Root.lean", ["Leaf.lean", "Middle.lean", "Root.lean"])],
)
def test_an_edit_checks_again_only_the_file_and_what_imports_it(chain, capsys, edited, again):
    root, service = chain
    run(root, capsys, "connect")
    assert run(root, capsys, "check", "--all")[1]["cached"] == 0
    assert checked(service) == [sorted(CHAIN)]
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and report["success"] is True and checked(service) == []
    assert (report["passed"], report["cached"]) == (3, 3)
    assert all(row["status"] == "ok" and row["cached"] is True for row in report["results"])
    assert [row["file"] for row in report["results"]] == sorted(CHAIN)
    (root / edited).write_text(CHAIN[edited] + "-- edited\n")
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and checked(service) == [again]
    assert (report["passed"], report["cached"]) == (3, 3 - len(again))


@pytest.mark.parametrize(
    ("modules", "built", "kept"),
    # The base names which modules built, all three or only Root, or does not.
    [(3, None, 2), (4, None, 0), (4, "4A==", 2), (4, "IA==", 1)],
)
def test_a_base_with_failed_modules_reuses_a_pass_only_in_its_own_tree(
    chain, capsys, modules, built, kept
):
    root, service = chain
    (root / "lakefile.toml").write_text('name = "Chain"\n')
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"Chain","packages":[]}')
    # The chain's three files are the modules it built; a fourth failed, or none did.
    service.environment["project"] = {
        "modules": modules,
        "built": 3,
        "excluded": 0,
        "readers": 0,
        "module_files": "4A==",
        # Null from an older base, as the service shows it.
        "built_files": built,
    }
    run(root, capsys, "connect")
    run(root, capsys, "check", "--all")
    checked(service)
    report = run(root, capsys, "check", "--all")[1]
    assert report["cached"] == 3 and not checked(service)
    which = "" if built is None else "of a file that is or imports one "
    failed = f"1 of the base's 4 modules failed to build, so a recorded pass {which}is reused "
    assert (failed in report["note"]) is (modules == 4)
    # After any edit, a failed build cannot vouch for what an unchanged module reads,
    # only for those it names as built.
    (root / "Leaf.lean").write_text(CHAIN["Leaf.lean"] + "-- edited\n")
    report = run(root, capsys, "check", "--all")[1]
    assert report["cached"] == kept
    assert (failed in report.get("note", "")) is (modules == 4)


@pytest.mark.parametrize("exact", [False, True])
def test_a_root_edit_and_restore_agree_with_no_cache(project, capsys, exact):  # noqa: F811
    root, service = project
    (root / "lakefile.toml").write_text('name = "FLT"\n[leanOptions]\nwarningAsError = true\n')
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"FLT","packages":[]}')
    (root / "FLT").mkdir()
    child = "FLT/Child.lean"
    (root / child).write_text("import Mathlib.Init\ntheorem fine : True := trivial\n")
    (root / "Main.lean").write_text("import FLT.Child\n")
    header = root / "FLT.lean"
    header.write_text("")
    service.environment["project"] = {
        "modules": 3,
        "built": 3,
        "readers": 1,
        "module_files": "4A==",
    }
    if exact:
        service.source_reads = {child: ["FLT.lean"]}
    service.check_identity = "same"
    assert run(root, capsys, "connect")[0] == 0
    passed = service.result_for

    def lint(body):
        result = passed(body)
        # The header linter reads the root. A warning can fail the child and its importer.
        if service.sources.get("FLT.lean"):
            for row in result["results"]:
                if row["file"] in (child, "Main.lean"):
                    row.update(status="error", diagnostics=["header warning"])
                    result["passed"] -= 1
                    result["failed"] += 1
                    result["status"] = "failed"
        return result

    service.result_for = lint
    assert run(root, capsys, "check", "--all")[1]["passed"] == 3
    checked(service)
    assert run(root, capsys, "check", "--all")[1]["cached"] == (3 if exact else 0)
    if exact:
        # check_all gets all its inputs in one read. The CLI's note reads, which
        # it never waits for, may or may not have been sent.
        reads = [
            request
            for request in service.requests
            if "capacity_note" not in request.url.params
            and not request.url.path.endswith("/budget")
        ]
        assert len(reads) == 1 and not checked(service)
        for incomplete in ({}, {"Unknown.lean": []}, {child: None}):
            service.source_reads = incomplete
            assert run(root, capsys, "check", "--all")[1]["cached"] == 0
            checked(service)
        service.source_reads = {child: ["FLT.lean"]}
        # A file unrelated to the reader changes. Only that file goes back.
        (root / "Main.lean").write_text("import FLT.Child\n-- proof edit\n")
        assert run(root, capsys, "check", "--all")[1]["cached"] == 2
        assert checked(service) == [["Main.lean"]]
        (root / "Main.lean").write_text("import FLT.Child\n")
    for text, failed in (("import FLT.Child\n", 2), ("", 0)):
        header.write_text(text)
        for flags in ((), ("--every-file",)):
            code, cached = run(root, capsys, "check", "--all", *flags)
            fresh_code, fresh = run(root, capsys, "check", "--all", "--no-cache", *flags)
            assert (
                (code, cached["failed"])
                == (fresh_code, fresh["failed"])
                == (int(bool(failed)), failed)
            )
            expected = 0 if not exact else (3 if not text else int(bool(flags)))
            assert cached["cached"] == expected
            assert [
                {key: value for key, value in row.items() if key not in ("cached", "operation_id")}
                for row in cached["results"]
            ] == [
                {key: value for key, value in row.items() if key != "operation_id"}
                for row in fresh["results"]
            ]


def test_a_saved_pass_with_a_warning_fails_where_its_library_sets_warning_as_error(
    project,  # noqa: F811
    capsys,
    monkeypatch,
):
    root, service = project
    (root / "lakefile.toml").write_text(
        'name = "P"\n[[lean_lib]]\nname = "Strict"\nleanOptions = { warningAsError = true }\n'
        '[[lean_lib]]\nname = "Main"\n'
    )
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"P","packages":[]}')
    (root / "Strict.lean").write_text("theorem strict : True := trivial\n")
    service.environment["project"] = {
        "modules": 2,
        "built": 2,
        "readers": 0,
        "module_files": "wA==",
    }
    service.check_identity = "same"
    assert run(root, capsys, "connect")[0] == 0
    passed = service.result_for

    def linted(body):
        result = passed(body)
        for row in result["results"]:
            row["diagnostics"] = [{"severity": "warning", "message": "unused variable `x`"}]
            row["trusted_packages"] = {"packages": ["dep"], "message": "trusted"}
        return result

    service.result_for = linted
    # Passes saved as an SDK without the rule saved them: the key does not name it.
    with monkeypatch.context() as earlier:
        earlier.setattr(
            session_module, "_treats_warnings_as_errors", lambda *_: False, raising=False
        )
        assert run(root, capsys, "check", "--all")[1]["passed"] == 2
    checked(service)
    # Each is judged again as it is read, with no new Lean run.
    code, report = run(root, capsys, "check", "--all")
    assert (code, report["passed"], report["failed"], report["cached"]) == (1, 1, 1, 1)
    assert checked(service) == []
    strict, plain = sorted(report["results"], key=lambda row: row["file"] != "Strict.lean")
    assert (strict["status"], strict["failure"]["kind"]) == ("rejected", "warning_as_error")
    assert plain["status"] == "ok" and "lean_options_ignored" not in strict
    assert "trusted_packages" not in strict and plain["trusted_packages"]["packages"] == ["dep"]
    # Checked again, both libraries share a batch, and a failed row is never saved.
    (root / ".leanwarp" / CACHE_NAME).unlink()
    code, report = run(root, capsys, "check", "--all")
    assert (code, report["status"], checked(service)) == (
        1,
        "failed",
        [["Main.lean", "Strict.lean"]],
    )
    assert [row["file"] for row in CheckCache(root / ".leanwarp").read().values()] == ["Main.lean"]


def test_a_read_is_a_digest_or_an_absence_and_never_imports_the_file():
    texts = {**CHAIN, "Other.lean": "import Leaf\n"}
    tree = {path: hashlib.sha256(text.encode()).hexdigest() for path, text in texts.items()}

    def keys(built=CHAIN, **changes):
        return file_keys(
            "same",
            {},
            CHAIN,
            {**tree, **changes},
            lambda p: texts[p].encode(),
            reads={"Middle.lean": ["Other.lean", "Missing.lean"]},
            base=tree,
            built=frozenset(built),
        )

    first = keys()
    assert first.keys() == CHAIN.keys()
    # --every-file may include a file Lake never tried. The build cannot
    # account for that file's own reads, even when its imports were built.
    built = {"Root.lean", "Middle.lean"}
    outside = keys(built)
    changed = keys(built, **{"Unrelated.lean": "a" * 64})
    assert {p for p in outside if changed[p] != outside[p]} == {"Leaf.lean"}
    assert keys(**{"Unrelated.lean": "a" * 64}) == first
    for path in ("Other.lean", "Missing.lean", "Missing.lean/Sub.lean"):
        after = keys(**{path: "a" * 64})
        assert {p for p in first if after[p] != first[p]} == {"Middle.lean", "Leaf.lean"}
        # After its inputs change a reader may look at new paths. That pass
        # only covers this tree until the original inputs return.
        later = keys(**{path: "a" * 64, "New.lean": "b" * 64})
        assert later["Middle.lean"] != after["Middle.lean"]


def test_a_file_a_source_reads_while_checked_keeps_it_checked_again(chain, capsys):
    root, service = chain
    (root / "data.txt").write_text("first\n")
    (root / "Data.lean").write_text('def data : String := include_str "data.txt"\n')
    run(root, capsys, "connect")
    run(root, capsys, "check", "--all")
    checked(service)
    # A pass may rest on bytes no key holds: it is checked again after they change.
    (root / "data.txt").write_text("second\n")
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and checked(service) == [["Data.lean"]]
    assert (report["passed"], report["cached"]) == (4, 3)


def test_a_draft_pass_is_never_recorded_or_reused(chain, capsys):
    root, service = chain
    run(root, capsys, "connect")
    for _ in range(2):
        assert run(root, capsys, "check", "--all", "--draft")[1]["cached"] == 0
        assert checked(service) == [sorted(CHAIN)]
    assert CheckCache(root / ".leanwarp").read() == {}


@pytest.mark.parametrize("identity", ["identity-2", None, "older"])
def test_another_check_identity_reuses_nothing_and_says_so(chain, capsys, identity):
    root, service = chain
    run(root, capsys, "connect")
    run(root, capsys, "check", "--all")
    checked(service)
    if identity == "older":
        # As an SDK before 0.2.20 recorded them: without the identity.
        record = root / ".leanwarp" / CACHE_NAME
        document = json.loads(record.read_text())
        for row in document["entries"].values():
            del row["check_identity"]
        record.write_text(json.dumps(document))
    service.check_identity = "identity-2" if identity == "older" else identity
    report = run(root, capsys, "check", "--all")[1]
    assert report["cached"] == 0
    assert checked(service) == [sorted(CHAIN)]
    if identity is None:
        # A workspace that names no identity keys nothing, so nothing is said.
        assert "cache_outdated" not in report and "note" not in report
        return
    if identity == "older":
        # Whether the files or LeanWarp changed cannot be told, and the note says so.
        assert "cache_outdated" not in report and report["cache_older_sdk"] == 3
        assert report["note"].startswith(
            "3 file(s) had passes recorded only by an SDK before 0.2.20, which did not note "
            "the check identity"
        )
        return
    assert "cache_older_sdk" not in report
    assert report["cache_outdated"] == 3
    assert report["note"].startswith(
        "3 file(s) had passes recorded only under another check identity"
    )
    # Once a file passed under this identity, an edit is why it is checked again.
    (root / "Leaf.lean").write_text(CHAIN["Leaf.lean"] + "-- edited\n")
    report = run(root, capsys, "check", "--all")[1]
    assert (report["cached"], checked(service)) == (2, [["Leaf.lean"]])
    assert "cache_outdated" not in report and not report["note"].startswith("1 file")
    # A cached row never shows the identity it was recorded with.
    assert all("check_identity" not in row for row in report["results"])


def test_a_batch_whose_worker_named_another_identity_is_not_recorded(chain, capsys):
    root, service = chain
    run(root, capsys, "connect")
    # Mid-deploy: the workspace names the new build, but the batch ran on the old.
    service.worker_identity = "identity-0"
    assert run(root, capsys, "check", "--all")[1]["passed"] == 3
    assert CheckCache(root / ".leanwarp").read() == {}


def test_a_pass_keeps_the_libraries_it_trusted_and_unchecked_packages_never_pass(chain, capsys):
    root, service = chain
    run(root, capsys, "connect")
    trusted = {"packages": ["dep"], "message": "taken as built"}

    def over_packages(body):
        result = service._results(body)
        for row in result.get("results", []):
            if row["file"] == "Leaf.lean":
                row.update(status="unchecked_packages", unchecked_packages={"packages": ["dep"]})
                result.update(status="unchecked_packages", passed=result["passed"] - 1)
                result["unchecked_packages"] = 1
            elif row["file"] == "Middle.lean" and "recheck_libraries" not in body["payload"]:
                row["trusted_packages"] = trusted
        return result

    service.result_for = over_packages
    code, report = run(root, capsys, "check", "--all")
    assert (code, report["status"], report["unchecked_packages"]) == (1, "unchecked_packages", 1)
    assert checked(service) == [sorted(CHAIN)]
    said = report["trusted_libraries"]
    command = f"`leanwarp --project {root} check --recheck-libraries --all` re-checks them."
    assert said.startswith("Trusted as built, not re-checked: dep,") and said.endswith(command)
    # The others were passes, and a reused one still says what it trusted; Leaf is
    # checked again.
    code, report = run(root, capsys, "check", "--all")
    assert (code, report["cached"], checked(service)) == (1, 2, [["Leaf.lean"]])
    rows = {row["file"]: row for row in report["results"]}
    assert rows["Middle.lean"]["cached"] and rows["Middle.lean"]["trusted_packages"] == trusted
    assert "trusted_packages" not in rows["Root.lean"]
    assert report["trusted_libraries"] == said
    # A pass that trusted libraries never answers a re-check; one that trusted none, or
    # re-checked them, answers both.
    code, report = run(root, capsys, "check", "--all", "--recheck-libraries")
    assert (report["cached"], checked(service)) == (1, [["Leaf.lean", "Middle.lean"]])
    assert "trusted_libraries" not in report
    code, report = run(root, capsys, "check", "--all")
    assert (report["cached"], checked(service)) == (2, [["Leaf.lean"]])
    assert "trusted_libraries" not in report


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="lists open files on Linux")
def test_a_run_lets_its_record_go_even_when_it_fails(chain, capsys):
    root, _ = chain
    run(root, capsys, "connect")
    for name in CHAIN:
        (root / name).unlink()
    with cli.load_client(interface="cli") as cloud, pytest.raises(UsageError) as raised:
        ProjectSession(cloud, root).check_all()
    # The failure, still held, keeps its frames, not the record's directory.
    assert raised.value and str(root / ".leanwarp") not in open_paths()


def open_paths() -> set[str]:
    paths = set()
    for fd in os.listdir("/proc/self/fd"):
        with suppress(OSError):  # The listing's own, closed since.
            paths.add(os.readlink(f"/proc/self/fd/{fd}"))
    return paths


def test_no_cache_checks_every_file_again_and_records_its_passes(chain, capsys):
    root, service = chain
    run(root, capsys, "connect")
    code, report = run(root, capsys, "check", "--all", "--no-cache")
    assert code == 0 and report["cached"] == 0 and checked(service) == [sorted(CHAIN)]
    assert "note" not in report
    # The next run reuses them. A report holding a cached pass says it is no gate,
    # and what is.
    cached = run(root, capsys, "check", "--all")[1]
    assert cached["cached"] == 3 and checked(service) == []
    assert "check --all --no-cache" in cached["note"]
    assert "verify" in cached["note"] and "gate CI on the whole project" in cached["note"]
    checked(service)
    code, report = run(root, capsys, "check", "--all", "--no-cache")
    assert code == 0 and report["cached"] == 0 and checked(service) == [sorted(CHAIN)]
    assert "note" not in report


@pytest.mark.parametrize("kind", ["not json", "deeply nested", "fifo"])
def test_an_unreadable_record_is_an_empty_one(chain, capsys, kind):
    root, service = chain
    run(root, capsys, "connect")
    path = root / ".leanwarp" / CACHE_NAME
    if kind == "fifo":
        os.mkfifo(path)
    else:
        path.write_text("{not json" if kind == "not json" else "[" * 200_000)
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and report["cached"] == 0 and checked(service) == [sorted(CHAIN)]
    # Replaced whole, it serves the next run.
    assert run(root, capsys, "check", "--all")[1]["cached"] == 3


def test_verify_and_one_files_check_never_read_the_record(chain, capsys):
    root, service = chain
    run(root, capsys, "connect")
    run(root, capsys, "check", "--all")
    checked(service)
    run(root, capsys, "check", "Leaf.lean")
    run(root, capsys, "verify", "Leaf.lean", "--declaration", "leaf", "--target", "True")
    kinds = [
        json.loads(request.content)["kind"]
        for request in service.requests
        if request.method == "POST" and request.url.path.endswith(("/run", "/operations"))
    ]
    assert kinds == ["check", "verify_target"]


def test_writer_opens_lock_created_by_a_concurrent_first_writer(tmp_path, monkeypatch):
    from leanwarp_cloud.check_cache import LOCK_NAME

    original = os.open

    def racing_open(path, flags, *args, **kwargs):
        if path == LOCK_NAME and flags & os.O_CREAT:
            (tmp_path / LOCK_NAME).touch()
            raise FileNotFoundError
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", racing_open)
    with CheckCache(tmp_path) as cache:
        row = {"file": "A.lean", "status": "ok", "operation_id": "o"}
        cache.record({"a": row})
        assert cache.read() == {"a": row}


def test_writers_at_once_keep_every_entry(tmp_path: Path):
    record, writers, each = CheckCache(tmp_path), 8, 25
    start = threading.Barrier(writers)

    def write(writer: int) -> None:
        start.wait()
        for number in range(each):
            key = f"{writer}-{number}"
            record.record({key: {"file": f"{key}.lean", "status": "ok", "operation_id": "o"}})

    threads = [threading.Thread(target=write, args=(writer,)) for writer in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(record.read()) == writers * each


def test_a_key_names_identity_options_and_the_import_closure_it_can_read():
    texts = {
        **CHAIN,
        "Other.lean": "theorem other : True := trivial\n",
        "Primed.lean": "import Foo'\ntheorem primed : True := trivial\n",
        "Squared.lean": "import Root²\ntheorem squared : True := trivial\n",
        "Foo'.lean": "theorem foo : True := trivial\n",
        "Far.lean": "import Remote\ntheorem far : True := trivial\n",
        "Reads.lean": 'def data : String := include_str "data.txt"\n',
        "Mentions.lean": 'def mention : String := "IO"\n',
        "UsesReads.lean": "import Reads\ntheorem uses : True := trivial\n",
        "Command.lean": (
            'syntax "#present" : command\n@[command_elab «#present»] def present : '
            'CommandElab := fun _ => do\n  if !(← (mkFilePath ["data"]).pathExists) then '
            'throwError "gone"\n'
        ),
        "Words.lean": "theorem elaborate : True := trivial -- IOs, macros, elaborated\n",
    }
    tree = {path: hashlib.sha256(text.encode()).hexdigest() for path, text in texts.items()}
    # Only the workspace holds it: this folder has no copy to read imports from.
    tree["Remote.lean"] = "0" * 64

    def keys(files=("Leaf.lean",), **changes):
        identity = changes.pop("identity", "identity-1")
        options = changes.pop("options", {"strict": True})
        lean_options = changes.pop("lean_options", {})
        changed = {**tree, **changes}
        return file_keys(
            identity,
            options,
            files,
            changed,
            # The copy here has the revision's digest unless the change says otherwise.
            lambda path: texts[path].encode() if path in texts else None,
            lean_options=lambda path: lean_options if path == "Leaf.lean" else {},
        )

    leaf = keys()["Leaf.lean"]
    assert keys(**{"Other.lean": "1" * 64})["Leaf.lean"] == leaf
    for changed in (
        {"identity": "identity-2"},
        {"options": {"strict": True, "x": 1}},
        {"lean_options": {"autoImplicit": False}},
    ):
        assert keys(**changed)["Leaf.lean"] != leaf
    # A closure file whose copy here is not the revision's, an import the header
    # reader cannot name, and one only the workspace holds: no key at all.
    assert keys(**{"Root.lean": "1" * 64}) == {}
    assert keys(files=("Primed.lean", "Squared.lean", "Far.lean")) == {}
    # A file that could read others while it is checked, or imports one that could:
    # none either, though a string is all that names the way. Whole words only.
    unkeyed = ("Reads.lean", "Mentions.lean", "UsesReads.lean", "Command.lean")
    assert set(keys(files=(*unkeyed, "Words.lean"))) == {"Words.lean"}


def keyed(texts: dict[str, str]) -> set[str]:
    tree = {path: hashlib.sha256(text.encode()).hexdigest() for path, text in texts.items()}
    return set(file_keys("same", {}, texts, tree, lambda path: texts[path].encode()))


def test_a_word_in_an_import_name_or_a_certain_comment_keeps_no_file_from_a_key():
    texts = {
        "Imports.lean": (
            "/- Not IO. -/\nmodule -- Tactic\npublic import Mathlib.Tactic.Ring\n"
            "public meta import Lean.Elab.Command -- Elab\nimport all Lean.Elab.Macro\n"
            "import «System».IO /- IO -/\npublic section\n"
        ),
        "Comments.lean": (
            "-- IO\ntheorem a : True := trivial -- metadata\n"
            '/- unsafe /- extern -/ b\n-/ /-- Elab, " -- -/ theorem b : True := a\n'
            "/-! macro -/\n"
        ),
        "Strings.lean": (
            'def a := "-- \\" /-" -- IO\ndef b := s! "a -- \\{" -- IO\ndef «c-d» := \'x\' -- IO\n'
        ),
        # In a moment: each mention is not a search of the whole file.
        "Many.lean": "-- IO, in a file with much commented out\n" * 20_000,
    }
    assert keyed(texts) == set(texts)


def test_what_lean_could_run_keeps_a_file_from_a_key_however_it_is_written():
    words = (
        "unsafe include_str include_bytes bv_check FilePath elab macro Elab Macro IO FS System "
        "Process Handle readFile readBinFile pathExists isDir readDir walkDir metadata #eval "
        "run_cmd run_meta run_tac initialize builtin_initialize implemented_by extern simproc "
        "dsimproc Tactic TacticM MetaM CoreM"
    )
    # But for a comment never closed, which it rejects, Lean can read a file in these.
    read = 'include_str "data.txt"\n'
    texts = {
        **{f"Word{n}.lean": f"/-! a -/\n{word} a\n" for n, word in enumerate(words.split())},
        "String.lean": f'def a := " -- " ++ {read}',
        "WordInString.lean": 'def a := " -- IO"\n',
        "Escaped.lean": f'def a := "\\" -- " ++ {read}',
        "Interpolated.lean": f'def a := s! "{{id " -- "}}" ++ {read}',
        "InterpolatedToken.lean": (
            f'notation:max "z}}" => ""\ndef a := s! "{{z}} ++ " -- " ++ {read.strip()}}}"\n'
        ),
        "Raw.lean": f'def a := r"\\" ++ " -- " ++ {read}',
        "RawHashes.lean": f'def a := r#"" -- "# ++ {read}',
        "Character.lean": f"""def a := ('"', " -- ", {read.strip()})\n""",
        "QuoteCharacters.lean": f"""def a := ('«', "»", " -- ", {read.strip()})\n""",
        "EscapedCharacter.lean": f"""def a := ('\\"', " -- ", {read.strip()})\n""",
        "Name.lean": f"def «a -- b» := {read}",
        "QuoteInName.lean": f'def «a"b» := (" -- ", {read.strip()})\n',
        "Token.lean": f'notation:50 a " <-- " b => (a, b)\ndef a := 1 <-- {read}',
        "QuoteToken.lean": (
            f'notation:max "q\\"" => (0 : Nat)\ndef a := (q", " -- " ++ {read.strip()})\n'
        ),
        "NameToken.lean": (
            f'notation:max "q«" => (0 : Nat)\ndef a := (q«, " » ", " -- ", {read.strip()})\n'
        ),
        "BlockToken.lean": f'notation a " //- " b => (a, b)\ndef a := 1 //- {read}-- -/\n',
        "GluedComment.lean": f'def a := (1)--"\ndef b := " -- " ++ {read}',
        "GluedBlock.lean": f'def a := (1)/- " -/\ndef b := " -- " ++ {read}',
        "Nested.lean": f"/- a /- b -/ c -/ def a := {read}",
        "Skipped.lean": f"/-/- one comment -/ def a := {read}-- -/\n",
        "Unclosed.lean": f"/- a\ndef a := {read}",
        "UnclosedOutside.lean": f"/- a /- b -/\ndef a := {read}",
        "Verso.lean": f"set_option doc.verso true\n/-- {{lean}}`{read.strip()}` -/\ndef a := 1\n",
        "VersoModule.lean": f"set_option doc.verso true\n/-! {{lean}}`{read.strip()}` -/\n",
        "VersoDocument.lean": f'#doc (Manual) "A" =>\nText -- {{lean}}`{read.strip()}`\n',
        "Jsx.lean": f"open scoped ProofWidgets.Jsx\ndef a := <p>b -- {{{read.strip()}}}</p>\n",
        "Certificate.lean": (
            "import Std.Tactic.BVDecide\ntheorem a (x y : BitVec 8) (h : x &&& y = 5#8) : "
            'y &&& x = 5#8 := by bv_check "proof.lrat"\n'
        ),
        # An import hides nothing: the project's file is read itself.
        "Import.lean": "import String\n",
        "ImportAll.lean": "module\nimport all String\n",
        "PublicImport.lean": "module\npublic import String\n",
        "MetaImport.lean": "module\nmeta import String\n",
        "PublicMetaImport.lean": "module\npublic meta import String\n",
        # `all` here is a command of the library imported, not a word of the header.
        "AllCommand.lean": f"import Lib\nall {read}",
        "CommentedImport.lean": "/-/- one comment -/ import /- a -/ String -- -/\n",
    }
    assert keyed(texts) == set()


@pytest.mark.parametrize("value", ["NaN", "1e400", '"\\ud800"'])
def test_a_record_reads_only_printable_json_and_only_its_own_directory(tmp_path: Path, value):
    directory = tmp_path / ".leanwarp"
    directory.mkdir()
    record = CheckCache(directory)
    row = {"file": "A.lean", "status": "ok", "operation_id": "o"}
    # Not finite UTF-8 JSON: the report it would go into could not be printed.
    entries = json.dumps({"k": row})[:-2] + f', "seconds": {value}}}}}'
    (directory / CACHE_NAME).write_text(f'{{"format": 1, "entries": {entries}}}')
    assert record.read() == {}
    record.record({"k": row})
    assert record.read() == {"k": row}
    # Another .leanwarp made at the path: neither read nor written.
    directory.rename(tmp_path / "moved")
    directory.mkdir()
    record.record({"other": row})
    assert not (directory / CACHE_NAME).exists()
    assert set(record.read()) == {"k", "other"}


def test_files_cut_off_go_again_in_smaller_batches_until_alone():
    from leanwarp_cloud.check_run import requeued

    files = [f"F{n}.lean" for n in range(5)]
    # Cut off after deciding some, the rest go as one batch, then in halves of the
    # batch; deciding none, in halves; alone, never again.
    assert requeued(files, files[1:], True, False) == [files[1:]]
    assert requeued(files[1:], files[2:], True, True) == [files[2:4], files[4:]]
    assert requeued(files[:3], files[:3], False, True) == [files[:2], files[2:3]]
    assert requeued(files[:1], files[:1], False, True) == []
    # A file's own timeout beside them is no verdict: the batch decided none.
    assert requeued(files, files[1:], False, False) == [files[1:3], files[3:]]
    # One file cut off beside others' own timeouts goes again alone, never with an
    # empty batch beside it.
    assert requeued(files[:3], files[2:3], False, False) == [files[2:3]]
    assert requeued(files[:3], files[2:3], False, True) == [files[2:3]]


def test_a_qualified_row_cannot_be_saved_or_read_as_an_independent_pass(tmp_path):
    keys = {"A.lean": "a" * 64}
    with CheckCache(tmp_path) as cache:
        row = {"file": "A.lean", "status": "ok", "unchecked_packages": {"packages": ["dep"]}}
        cache.record_passes(keys, [row], "earlier", "identity")
        assert cache.answers(keys, "identity") == ({}, 0, 0)
        cache.record({keys["A.lean"]: {**row, "operation_id": "earlier"}})
        assert cache.answers(keys, "identity") == ({}, 0, 0)
        # A row edited by hand, whatever its identity, is read as no row at all.
        cache.record({"b" * 64: {"file": "A.lean", "status": "ok", "operation_id": "x",
                                 "check_identity": ["edited"]}})  # fmt: skip
        assert cache.answers(keys, "identity") == ({}, 0, 0)


def test_a_new_package_command_can_read_files_even_when_the_base_had_no_readers():
    texts = {"Main.lean": b"import Helper\n#validateFlag\n", "Helper.lean": b"import Dep\n"}
    tree = {p: hashlib.sha256(text).hexdigest() for p, text in texts.items()}
    base = {**tree, "Helper.lean": "0" * 64, "Flag.lean": "1" * 64}

    def key(flag, *, built=frozenset(base)):
        return file_keys(
            "same",
            {},
            ["Main.lean"],
            {**tree, "Flag.lean": flag},
            texts.get,
            reads={},
            base=base,
            built=built,
        )["Main.lean"]

    assert key("1" * 64) != key("2" * 64)
    assert key("1" * 64, built=None) != key("2" * 64, built=None)
    base.update(tree)
    # A complete build observed the original closure and no reads.
    assert key("1" * 64) == key("2" * 64)


# A lakefile that elaborates documentation comments: one could read a file.
@pytest.mark.parametrize("options", ["", "leanOptions = { doc.verso = true }\n"])
def test_a_lake_check_with_no_previous_readers_rechecks_after_a_flag_edit(
    project,  # noqa: F811
    capsys,
    options,
):
    root, service = project
    (root / "lakefile.toml").write_text('name = "Trial"\n' + options)
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"Trial","packages":[]}')
    (root / "Flag.lean").write_text("-- ready\n")
    service.environment["project"] = {
        "modules": 2,
        "built": 2,
        "readers": 0,
        "module_files": "wA==",
    }
    service.check_identity = "same"
    assert run(root, capsys, "connect")[0] == 0
    (root / "Main.lean").write_text("import Dep\n#validateFlag\n")
    assert run(root, capsys, "check", "--all")[1]["passed"] == 2
    report = run(root, capsys, "check", "--all")[1]
    assert report["cached"] == (0 if options else 2)
    assert ("Verso" in report.get("note", "")) == bool(options)
    checked(service)
    (root / "Flag.lean").write_text("-- changed\n")
    assert run(root, capsys, "check", "--all")[1]["cached"] == 0
    assert checked(service) == [["Flag.lean", "Main.lean"]]


# Keys an SDK before saved header facts made for these files: a key is the same bytes
# hashed, or every recorded pass would be checked again.
PINNED = {
    "Root.lean": "theorem root : True := trivial\n",
    "Cycle/A.lean": "import Cycle.B\nimport Root\r\ntheorem a : True := trivial\r\n",
    "Cycle/B.lean": "import Cycle.A\ntheorem b : True := trivial\n",
    "Ünïcode/x y.lean": "import Cycle.A\n",
    "Leaf.lean": (
        "import «Ünïcode».«x y»\nimport Missing\nimport Lib.Thing\ntheorem leaf : True := trivial\n"
    ),
}


def pinned_keys(variant: str, facts=None, read=None, local=None) -> dict[str, str]:
    tree = {p: hashlib.sha256(t.encode()).hexdigest() for p, t in PINNED.items()}
    tree["Gone.lean/Sub.lean"] = "2" * 64
    options: dict = {"strict": True}
    changes: dict = {}
    if variant == "plain":
        options["environment_inputs"] = "e"
    elif variant == "base":
        reads = {"Cycle/B.lean": ["Data.lean", "Gone.lean", "Root.lean"]}
        changes = {"reads": reads, "base": tree, "built": frozenset(tree)}
    else:
        base = {**tree, "Root.lean": "0" * 64}
        changes = {"reads": {}, "base": base, "built": frozenset(tree)}
    return file_keys(
        "identity",
        options,
        sorted(PINNED),
        tree,
        read or (lambda p: PINNED[p].encode() if p in PINNED else None),
        lean_options=lambda _: {"autoImplicit": False, "pp": {"z": 1, "a": "é"}},
        facts=facts,
        local=local,
        **changes,
    )


PINNED_KEYS = {
    "plain": {
        "Cycle/A.lean": "3a297ebdd10fb114b1b0a57180d9e81422014908012a67d30be0b50df52e7db1",
        "Cycle/B.lean": "18eca2395cb4ea22ac8ba06da1dd03818906cceeff457e891637b3c712c3ae01",
        "Leaf.lean": "7304bd854c09ba3f8924236d51ce56db80933cbb749397ec375633ac3b3d2d37",
        "Root.lean": "a5154f23c5804056ad329a579763b621c144479f8f3ecefff2f97afb89636d17",
        "Ünïcode/x y.lean": "4e9c6750a5f1c4f7a818574f25f8da4e4e9bc06dca7199df43c44f93e9b79151",
    },
    "base": {
        "Cycle/A.lean": "20cd626dce64ff9efb951cd6d90c1820395fe4ed6f52c7812a52f12120ea1eff",
        "Cycle/B.lean": "2e64499638371ef87f1d3d826bdd86291f3282ff538c955dcbf883d278c00933",
        "Leaf.lean": "21a84fb799972ee588fa69757b69c667cfe83d154e404c933f50639ffa202e95",
        "Root.lean": "ddc529979dbf8439d7f61b73c2bb8a4e777052a3b911dd094e7402046a3fe777",
        "Ünïcode/x y.lean": "2f08db8bc7952f5fcfbfed96d6f0d748ba2e2be4108b5c4f5fb554edec379d60",
    },
    "revision": {
        "Cycle/A.lean": "ab47f5bfe91562bbe8434711dad5e14e1ab9f5bc9f193bf4fc4c8b0cdfe80385",
        "Cycle/B.lean": "6f215b1f7676cf9f513adda83979c5289a5e48951718dc6e8c0728b675e32c39",
        "Leaf.lean": "51d0c308d32889321fc4895c727edb4b6e56cde7eba36bd2a8b10924ddec668c",
        "Root.lean": "1f2f89243ebc9bc1ec95143fe2f3cc0a0a569bdd8ff6e71d4637080bc0c7fd1a",
        "Ünïcode/x y.lean": "3836d455d33e06027798d79fe3039fa01b783fd48bccb460514a912ebe5eeec4",
    },
}


def test_a_key_is_the_bytes_an_earlier_sdk_hashed(monkeypatch):
    from leanwarp_cloud import check_cache

    local = {p: hashlib.sha256(t.encode()).hexdigest() for p, t in PINNED.items()}
    for variant, expected in PINNED_KEYS.items():
        facts: dict = {}
        assert pinned_keys(variant, facts) == expected
        # From saved facts too, no file read.
        assert pinned_keys(variant, facts, lambda p: pytest.fail(f"read {p}"), local) == expected
        # With closures kept as bits, as a closure of more than `_SMALL` files is.
        with monkeypatch.context() as patched:
            patched.setattr(check_cache, "_SMALL", 0)
            assert pinned_keys(variant) == expected


def test_saved_header_facts_stand_for_reading_each_file_again(tmp_path: Path):
    from leanwarp_cloud.check_cache import FACTS_NAME

    directory = tmp_path / ".leanwarp"
    directory.mkdir()
    expected = pinned_keys("base")
    tree_digests = [hashlib.sha256(t.encode()).hexdigest() for t in PINNED.values()]
    with CheckCache(directory) as record:
        facts = record.facts()
        assert facts == {} and pinned_keys("base", facts) == expected
        record.keep_facts(facts, tree_digests)
    with CheckCache(directory) as record:
        facts = record.facts()
        assert set(facts) == set(tree_digests)
        # Nothing read: no file needed again, and nothing new to save.
        local = {p: hashlib.sha256(t.encode()).hexdigest() for p, t in PINNED.items()}
        assert (
            pinned_keys("base", facts, lambda path: pytest.fail(f"read {path}"), local) == expected
        )
        os.utime(directory / FACTS_NAME, (0, 0))
        record.keep_facts(facts, tree_digests)
        assert os.stat(directory / FACTS_NAME).st_mtime == 0


def test_header_facts_too_large_to_read_back_keep_the_current_ones(tmp_path: Path, monkeypatch):
    from leanwarp_cloud import check_cache

    directory = tmp_path / ".leanwarp"
    directory.mkdir()
    current = {f"{i + 1000:064x}": ["Root"] for i in range(3)}
    monkeypatch.setattr(check_cache, "MAX_FACTS_BYTES", 2000)
    with CheckCache(directory) as record:
        facts = record.facts()
        facts.update({f"{i:064x}": [f"Old{i}"] for i in range(200)})
        facts.update(current)
        record.keep_facts(facts, current)
    assert (directory / check_cache.FACTS_NAME).stat().st_size <= 2000
    with CheckCache(directory) as record:
        saved = record.facts()
    # The older half went until it fitted; the current ones stay.
    assert set(current) <= set(saved) and len(saved) < 100


def test_header_facts_of_other_code_or_damaged_are_none(tmp_path: Path, monkeypatch):
    from leanwarp_cloud import check_cache
    from leanwarp_cloud.check_cache import FACTS_NAME

    # The code they name is that of this SDK and Python as it was imported.
    assert check_cache._reader_code() == check_cache._READER_CODE
    with monkeypatch.context() as patched:
        patched.setattr(check_cache.sys, "version_info", (2, 7, 0))
        assert check_cache._reader_code() != check_cache._READER_CODE

    directory = tmp_path / ".leanwarp"
    directory.mkdir()
    path = directory / FACTS_NAME
    with CheckCache(directory) as record:
        facts = record.facts()
        pinned_keys("plain", facts)
        record.keep_facts(facts, ())
    document = json.loads(path.read_text())
    digest = next(iter(document["facts"]))
    damaged = {
        "damaged": path.read_bytes()[:-3].decode(),
        "other code": json.dumps({**document, "code": "0" * 64}),
        "older format": json.dumps({**document, "format": 0}),
        "bad digest": json.dumps({**document, "facts": {"A" * 64: []}}),
        "bad modules": json.dumps({**document, "facts": {digest: [["Root"]]}}),
    }
    (tmp_path / "elsewhere.json").write_text(path.read_text())
    for kind in [*damaged, "link", "folder"]:
        if kind in damaged:
            path.write_text(damaged[kind])
        elif kind == "link":
            path.unlink()
            path.symlink_to(tmp_path / "elsewhere.json")
        else:
            path.unlink()
            path.mkdir()
        with CheckCache(directory) as record:
            facts = record.facts()
            assert facts == {}, kind
            assert pinned_keys("plain", facts) == pinned_keys("plain")
            record.keep_facts(facts, ())
        if kind in damaged:
            # Replaced by this code's facts.
            assert json.loads(path.read_text())["facts"] == document["facts"]
    assert (tmp_path / "elsewhere.json").read_text() == json.dumps(document, separators=(",", ":"))


def test_a_check_saves_header_facts_and_an_edit_reads_only_the_edited_file(chain, capsys):
    from leanwarp_cloud import check_cache

    root, _ = chain
    run(root, capsys, "connect")
    assert run(root, capsys, "check", "--all")[1]["cached"] == 0
    assert (root / ".leanwarp" / check_cache.FACTS_NAME).is_file()
    parsed: list[bytes] = []
    original = check_cache._header_fact

    def counting(raw: bytes):
        parsed.append(raw)
        return original(raw)

    check_cache._header_fact = counting
    try:
        assert run(root, capsys, "check", "--all")[1]["cached"] == 3
        assert parsed == []
        (root / "Root.lean").write_text(CHAIN["Root.lean"] + "-- edited\n")
        code, report = run(root, capsys, "check", "--all")
        assert code == 0 and report["cached"] == 0
        assert parsed == [(CHAIN["Root.lean"] + "-- edited\n").encode()]
    finally:
        check_cache._header_fact = original


def test_a_saved_fact_stands_only_for_a_copy_read_with_its_digest():
    """Where this folder's copy is not the revision's, it has no key, as before facts
    were saved, even with the facts of the revision's bytes saved; whichever file
    comes first."""
    texts = {"A.lean": "theorem t : True := trivial\n", "B.lean": "theorem t : True := trivial\n"}
    tree = {p: hashlib.sha256(t.encode()).hexdigest() for p, t in texts.items()}
    edited = {"A.lean": texts["A.lean"].encode(), "B.lean": b"-- edited since\n"}
    found = {p: hashlib.sha256(raw).hexdigest() for p, raw in edited.items()}
    for order in (["A.lean", "B.lean"], ["B.lean", "A.lean"]):

        def keys(copies, facts, local=None, order=order):
            return file_keys("i", {}, order, tree, copies.get, facts=facts, local=local)

        facts: dict = {}
        every = keys({p: t.encode() for p, t in texts.items()}, facts)
        assert every.keys() == {"A.lean", "B.lean"}
        assert keys(edited, facts, found).keys() == {"A.lean"}
        # A read that found both as the revision has them: neither is read again.
        assert keys({}, facts, tree) == every
        assert keys({}, facts).keys() == set()


def test_a_closures_files_are_found_however_few_or_many_it_holds():
    import random

    from leanwarp_cloud.check_cache import _bits, _members

    rng = random.Random(0)  # noqa: S311 - a test's numbers
    assert _bits(b"") == 0 and list(_members(0)) == []
    for size in (1, 7, 64, 65, 300, 5000):
        for count in {1, 2, size // 64 + 1, size // 2, size}:
            chosen = sorted(rng.sample(range(size), k=min(count, size)))
            bits = sum(1 << index for index in chosen)
            assert list(_members(bits)) == chosen
            flags = bytearray(size)
            for index in chosen:
                flags[index] = 1
            assert _bits(flags) == bits
