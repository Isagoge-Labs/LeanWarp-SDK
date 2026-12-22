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


@pytest.mark.parametrize("modules", [3, 4])
def test_a_base_with_failed_modules_reuses_a_pass_only_in_its_own_tree(chain, capsys, modules):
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
    }
    run(root, capsys, "connect")
    run(root, capsys, "check", "--all")
    checked(service)
    report = run(root, capsys, "check", "--all")[1]
    assert report["cached"] == 3 and not checked(service)
    failed = "1 of the base's 4 modules failed to build, so a recorded pass is reused only "
    assert (failed in report["note"]) is (modules == 4)
    # After any edit, a failed build cannot vouch for what an unchanged module reads.
    (root / "Leaf.lean").write_text(CHAIN["Leaf.lean"] + "-- edited\n")
    report = run(root, capsys, "check", "--all")[1]
    assert report["cached"] == (0 if modules == 4 else 2)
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


def test_a_check_over_unchecked_packages_is_never_recorded_as_a_pass(chain, capsys):
    root, service = chain
    run(root, capsys, "connect")

    def over_unchecked(body):
        result = service._results(body)
        for row in result.get("results", []):
            if row["file"] == "Leaf.lean":
                row.update(status="unchecked_packages", unchecked_packages={"packages": ["dep"]})
                result.update(status="unchecked_packages", passed=result["passed"] - 1)
                result["unchecked_packages"] = 1
        return result

    service.result_for = over_unchecked
    code, report = run(root, capsys, "check", "--all")
    assert (code, report["status"], report["unchecked_packages"]) == (1, "unchecked_packages", 1)
    assert checked(service) == [sorted(CHAIN)]
    # The others were passes; it is checked again.
    code, report = run(root, capsys, "check", "--all")
    assert (code, report["cached"], checked(service)) == (1, 2, [["Leaf.lean"]])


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
@pytest.mark.parametrize("options", ["", 'leanOptions = { "doc.verso" = true }\n'])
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
    assert run(root, capsys, "check", "--all")[1]["cached"] == (0 if options else 2)
    checked(service)
    (root / "Flag.lean").write_text("-- changed\n")
    assert run(root, capsys, "check", "--all")[1]["cached"] == 0
    assert checked(service) == [["Flag.lean", "Main.lean"]]
