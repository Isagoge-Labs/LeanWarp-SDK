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


@pytest.mark.parametrize("identity", ["identity-2", None])
def test_another_check_identity_reuses_nothing(chain, capsys, identity):
    root, service = chain
    run(root, capsys, "connect")
    run(root, capsys, "check", "--all")
    checked(service)
    service.check_identity = identity
    assert run(root, capsys, "check", "--all")[1]["cached"] == 0
    assert checked(service) == [sorted(CHAIN)]


def test_a_batch_whose_worker_named_another_identity_is_not_recorded(chain, capsys):
    root, service = chain
    run(root, capsys, "connect")
    # Mid-deploy: the workspace names the new build, but the batch ran on the old.
    service.worker_identity = "identity-0"
    assert run(root, capsys, "check", "--all")[1]["passed"] == 3
    assert CheckCache(root / ".leanwarp").read() == {}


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
        "Mentions.lean": "-- Not IO, only a comment naming it.\ntheorem m : True := trivial\n",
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
        changed = {**tree, **changes}
        return file_keys(
            identity,
            options,
            files,
            changed,
            # The copy here has the revision's digest unless the change says otherwise.
            lambda path: texts[path].encode() if path in texts else None,
        )

    leaf = keys()["Leaf.lean"]
    assert keys(**{"Other.lean": "1" * 64})["Leaf.lean"] == leaf
    for changed in ({"identity": "identity-2"}, {"options": {"strict": True, "x": 1}}):
        assert keys(**changed)["Leaf.lean"] != leaf
    # A closure file whose copy here is not the revision's, an import the header
    # reader cannot name, and one only the workspace holds: no key at all.
    assert keys(**{"Root.lean": "1" * 64}) == {}
    assert keys(files=("Primed.lean", "Squared.lean", "Far.lean")) == {}
    # A file that could read others while it is checked, or imports one that could:
    # none either, though a comment is all that names the way. Whole words only.
    unkeyed = ("Reads.lean", "Mentions.lean", "UsesReads.lean", "Command.lean")
    assert set(keys(files=(*unkeyed, "Words.lean"))) == {"Words.lean"}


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
