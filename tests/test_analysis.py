"""`leanwarp analyze` against a stand-in service that answers two modules a page."""

from __future__ import annotations

import base64
import gzip
import json
from typing import Any

import httpx
import pytest
from leanwarp_cloud import LeanWarpCloud, ProjectSession, SessionError, analysis, cli
from leanwarp_cloud.mcp_server import create_server

from .test_mcp import call
from .test_session import Service, project  # noqa: F401 - a fixture.

KEY = "lw_test_" + "a" * 43
NAMES = [f"P.{letter}" for letter in "ABCDE"]


class Analyses(Service):
    def __init__(self) -> None:
        super().__init__()
        self.asked: list[dict[str, Any]] = []
        self.version = "a"
        self.statuses = dict.fromkeys(NAMES, "ok")
        # How an operation ends, and what its row says beside its result.
        self.ends: list[dict[str, Any]] = []
        self.refusal: dict[str, Any] | None = None
        self.text = "é"
        self.per_page = 2
        self.answers: dict[str, dict[str, Any]] = {}
        self.result_for = self.page

    def handle(self, request: httpx.Request) -> httpx.Response:
        _, found, name = request.url.path.rpartition("/operations/")
        if found and request.method == "DELETE":
            del self.answers[name]
            return httpx.Response(204)
        if found and name and name != self.operation["operation_id"]:
            return httpx.Response(200, json=self.answers[name])
        return super().handle(request)

    def _submit(self, body: dict[str, Any]) -> dict[str, Any]:
        operation = super()._submit(body)
        if self.ends:
            ended = self.ends.pop(0)
            operation.update(ended)
        self.answers[operation["operation_id"]] = (
            self._completion if self.pending_polls else operation
        )
        return operation

    def page(self, body: dict[str, Any]) -> dict[str, Any]:
        if body["kind"] != "analyze":
            return {"status": "ok"}
        asked = body["payload"]
        self.asked.append(asked)
        answer = {"identity": self.version * 64, "modules_total": len(NAMES)}
        if self.refusal is not None:
            return {**answer, "status": "failed", "error": self.refusal}
        if asked.get("identity") not in (None, answer["identity"]):
            changed = {"kind": "analysis_changed", "message": "It has changed."}
            return {**answer, "status": "failed", "error": changed}
        wanted = asked.get("only") or [name for name in NAMES if name > asked.get("after", "")]
        rows = []
        packed = b""
        for name in wanted[: self.per_page]:
            status = self.statuses[name]
            count = 2 if status == "ok" else 0
            rows.append({"module": name, "status": status, "ms": 1, "records": count})
            for number in range(count):
                record = {"version": self.version, "number": number, "text": self.text}
                line = json.dumps({"module": name, "record": record}, ensure_ascii=False)
                packed += gzip.compress(line.encode() + b"\n")
        remains = len(wanted) > self.per_page
        return {
            **answer,
            "status": "partial" if remains else "complete",
            "next": wanted[self.per_page - 1] if remains and self.per_page else None,
            "modules": rows,
            "records_gzip": base64.b64encode(packed).decode(),
            "metrics": {"analyze_ms": 1},
        }


@pytest.fixture
def served(project):  # noqa: F811
    root, _, _, _ = project
    service = Analyses()
    with LeanWarpCloud(
        KEY,
        base_url="https://api.example",
        retries=0,
        transport=httpx.MockTransport(lambda request: service.handle(request)),
    ) as cloud:
        session = ProjectSession(cloud, root)
        session.connect()
        yield service, session


def whole(run: analysis.Analysis) -> None:
    """Every module's records are in the file once, and its row says where."""
    assert run.path is not None
    data = run.path.read_bytes()
    found = json.loads(run.path.with_name("analysis.json").read_text())["modules"]
    assert [row["module"] for row in found] == NAMES
    ends = [(row["offset"], row["offset"] + row["bytes"]) for row in found if row["records"]]
    assert sorted(ends)[0][0] == 0 and sorted(ends)[-1][1] == len(data)
    for row, (start, end) in zip((row for row in found if row["records"]), ends, strict=True):
        lines = [json.loads(line) for line in data[start:end].splitlines()]
        assert [(line["module"], line["record"]["number"]) for line in lines] == [
            (row["module"], 0),
            (row["module"], 1),
        ]


@pytest.mark.parametrize("at", ["noted", "answered", "read", "submitted"])
def test_an_analysis_ended_anywhere_goes_on_without_a_gap_or_a_repeat(
    served, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    service, session = served

    class Killed(BaseException):
        pass

    def killed(*_: Any, **__: Any) -> Any:
        raise Killed

    where = {"read": (ProjectSession, "_read_analysis"), "submitted": (analysis, "_ended")}
    with monkeypatch.context() as patched:
        if at in ("noted", "answered"):
            # The second operation is accepted and not yet kept in the folder, or its
            # records are written and its rows are not.
            kept = analysis._Store._keep
            calls: list[None] = []

            def second(self: Any) -> None:
                calls.append(None)
                if len(calls) == {"noted": 3, "answered": 4}[at]:
                    raise OSError(28, "No space left on device") if at == "noted" else Killed
                kept(self)

            patched.setattr(analysis._Store, "_keep", second)
        else:
            patched.setattr(*where[at], killed)
        with pytest.raises(OSError if at == "noted" else Killed):
            session.analyze("exports", ["P.*"])
    # Asked with what is another request to send, it still reads the one sent.
    run = session.analyze("exports", ["P.*"], timeout=60)
    assert (run.status, run.exit_code, run.record_count) == ("complete", 0, 10)
    assert run.modules == {"total": 5, "finished": 5, "saved": 5, "failed": 0}
    whole(run)
    # The answer it was ended over was read, not asked for and paid for again.
    assert [asked.get("after", "") for asked in service.asked] == ["", "P.B", "P.D"]
    # Once complete, it only confirms that nothing has changed.
    assert session.analyze("exports", ["P.*"]).status == "complete"
    assert service.asked[-1]["after"] == "P.E"


def test_a_changed_source_starts_the_analysis_again_in_its_folder(
    served, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, session = served
    first = session.analyze("exports", ["P.*"])
    service.version = "b"

    class Killed(BaseException):
        pass

    with monkeypatch.context() as patched:
        # Ended once what it had is kept, on a drive without hard links.
        crossed = OSError(18, "Invalid cross-device link")
        patched.setattr(analysis.os, "link", lambda *_: (_ for _ in ()).throw(crossed))
        set_aside = analysis._Store._set_aside

        def ended(self: Any, identity: str) -> None:
            set_aside(self, identity)
            raise Killed

        patched.setattr(analysis._Store, "_set_aside", ended)
        with pytest.raises(Killed):
            session.analyze("exports", ["P.*"])
    second = session.analyze("exports", ["P.*"])
    assert first.path == second.path
    whole(second)
    assert {record["version"] for _, record in second.records()} == {"b"}
    # What it had, paid for, is kept below it.
    assert second.path is not None
    kept = second.path.parent / "aaaaaaaa"
    lines = [json.loads(line) for line in (kept / "records.jsonl").read_text().splitlines()]
    assert len(lines) == 10 and {line["record"]["version"] for line in lines} == {"a"}
    assert json.loads((kept / "analysis.json").read_text())["identity"] == "a" * 64
    assert [path.name for path in kept.parent.iterdir() if path.is_dir()] == [kept.name]
    # Another request is another analysis.
    assert session.analyze("exports", ["P.A"]).name not in (None, first.name)
    # A folder of the caller's holds one analysis, and nothing else's records.
    chosen = session.root / "data"
    assert session.analyze("exports", ["P.*"], output=chosen).path == chosen / "records.jsonl"
    with pytest.raises(analysis.UsageError, match="holds another analysis"):
        session.analyze("exports", ["P.A"], output=chosen)
    (chosen / "analysis.json").unlink()
    with pytest.raises(analysis.UsageError, match="choose another folder"):
        session.analyze("exports", ["P.*"], output=chosen)


def start(service: Analyses, session: ProjectSession, **options: Any) -> analysis.Analysis:
    """A call that ends while its operation runs, which then ends by itself."""
    service.pending_polls = 1_000
    run = session.analyze("exports", ["P.*"], wait_seconds=0, **options)
    service.pending_polls = 1
    session.wait(timeout=5)
    return run


def test_an_answer_not_read_yet_is_read_in_its_own_folder(
    served, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    service, session = served
    chosen = session.root / "data"
    service.statuses.update({"P.A": "timeout", "P.E": "timeout"})
    session.analyze("exports", ["P.*"])
    for saved in (0, 2):
        assert start(service, session, output=chosen).modules["saved"] == saved
    assert service.asked[-1]["after"] == "P.B"
    start(service, session, retry_failed=True)
    assert service.asked[-1]["only"] == ["P.A", "P.E"]
    session.submit("check", {"file": "Main.lean"})
    # Each folder reads its own answer, which is never asked for again.
    ran = len(service.asked)
    other = session.analyze("exports", ["P.*"], output=chosen)
    assert [asked["after"] for asked in service.asked[ran:]] == ["P.D"]
    whole(other)
    # Read by a retry with another time for each module, which then runs its own.
    again = session.analyze("exports", ["P.*"], retry_failed=True, timeout=300)
    assert service.asked[-1] == {**service.asked[ran - 1], "timeout": 300}
    assert again.status == "complete" and len(again.failed) == 2
    assert session.analyze("exports", ["P.*"], retry_failed=True).status == "complete"
    # Lines a cut-off page left after the records are none of them.
    with other.path.open("ab") as lines:
        lines.write(b'{"module": "P.A", "rec')
    assert len(list(other.records())) == other.record_count == 6
    # An answer to the sources as they were is read, and the analysis starts again.
    start(service, session, output=chosen)
    (session.root / "Main.lean").write_text("theorem changed : True := trivial\n")
    service.version = "b"
    ran = len(service.asked)
    changed = session.analyze("exports", ["P.*"], output=chosen)
    assert [asked.get("after", "") for asked in service.asked[ran:]] == ["P.E", "", "P.B", "P.D"]
    assert {record["version"] for _, record in changed.records()} == {"b"}
    whole(changed)
    # A resend keeps its answer in the folder it was sent for, wherever a link points.
    links = tmp_path_factory.mktemp("links")
    link = links / "link"
    link.symlink_to(chosen)
    with monkeypatch.context() as patched:
        patched.setattr(analysis, "sent", lambda *_: (_ for _ in ()).throw(OSError(28, "full")))
        with pytest.raises(OSError):
            session.analyze("exports", ["P.*"], output=link)
    link.unlink()
    link.symlink_to(links / "elsewhere", target_is_directory=True)
    ran = len(service.asked)
    assert session.analyze("exports", ["P.*"], output=chosen).status == "complete"
    assert len(service.asked) == ran and not (links / "elsewhere").exists()
    # Another project's command may be writing to the same folder.
    with analysis._alone(chosen), pytest.raises(SessionError, match="running an analysis"):
        session.analyze("exports", ["P.*"], output=chosen)
    with pytest.raises(analysis.UsageError, match="LeanWarp's own"):
        session.analyze("exports", ["P.*"], output=other.path.parent / ".leanwarp")


def test_a_retry_runs_what_failed_again_once(served, monkeypatch: pytest.MonkeyPatch) -> None:
    service, session = served
    service.statuses.update({"P.A": "timeout", "P.C": "error", "P.D": "crashed"})
    run = session.analyze("exports", ["P.*"])
    assert (run.status, run.exit_code, run.record_count) == ("complete", 1, 4)
    assert [row["module"] for row in run.failed] == ["P.A", "P.C", "P.D"]
    service.statuses.update({"P.A": "ok", "P.D": "ok"})
    ran = len(service.asked)
    # The first builds the project's modules, which the operation's timing says.
    built = {"local_imports_ms": 40, "local_imports_rebuilt": 3}
    service.ends = [{"timing": {"total_ms": 50, **built}}, {"timing": {"total_ms": 5}}]
    run = session.analyze("exports", ["P.*"], retry_failed=True, timeout=300)
    assert [asked["only"] for asked in service.asked[ran:]] == [["P.A", "P.C", "P.D"], ["P.D"]]
    assert {asked["timeout"] for asked in service.asked[ran:]} == {300}
    assert (run.status, run.record_count, run.modules["failed"]) == ("complete", 8, 1)
    # Of the whole call, not its last page.
    assert run.metrics == {"analyze_ms": 2, **built}
    assert [row["module"] for row in run.failed] == ["P.C"]
    whole(run)
    # Over as many calls as it takes, though all fail again, and by requests that fit.
    service.version = "b"
    service.statuses.update(dict.fromkeys(NAMES, "timeout"))
    session.analyze("exports", ["P.*"])
    size = len(json.dumps({**service.asked[0], "identity": "b" * 64, "only": NAMES[:4]}))
    monkeypatch.setattr(analysis, "_MAX_RETRY_BYTES", size + 2)
    for _ in range(2):
        ran = len(service.asked)
        for _ in range(3):
            start(service, session, retry_failed=True)
            # A call without it, which takes the retry's answer, ends the retry no sooner.
            session.analyze("exports", ["P.*"], wait_seconds=0)
        run = session.analyze("exports", ["P.*"], retry_failed=True)
        assert run.status == "complete" and len(run.failed) == 5
        asked = [asked.get("only") for asked in service.asked[ran:]]
        assert asked == [NAMES[:4], NAMES[2:], NAMES[4:], None]
    # One retry at a time: the same time a module, named or not, goes on with it, and
    # another starts over what still fails.
    monkeypatch.undo()
    start(service, session, retry_failed=True)
    session.analyze("exports", ["P.*"], wait_seconds=0)
    # One with another time that LeanWarp refuses leaves it as it was, and so does one
    # that ends before a module of it is here.
    with monkeypatch.context() as patched:
        refused = analysis.UsageError("refused")
        patched.setattr(ProjectSession, "submit", lambda *_, **__: (_ for _ in ()).throw(refused))
        with pytest.raises(analysis.UsageError):
            session.analyze("exports", ["P.*"], retry_failed=True, timeout=300)
    service.per_page, service.ends = 0, [{"state": "cancelled"}]
    stopped = session.analyze("exports", ["P.*"], retry_failed=True, timeout=300)
    assert stopped.status == "interrupted"
    service.per_page = 2
    ran = len(service.asked)
    assert session.analyze("exports", ["P.*"], retry_failed=True, timeout=60).status == "complete"
    start(service, session, retry_failed=True, timeout=300)
    session.analyze("exports", ["P.*"], wait_seconds=0)
    assert session.analyze("exports", ["P.*"], retry_failed=True).status == "complete"
    asked = [asked.get("only") for asked in service.asked[ran:]]
    assert asked == [NAMES[2:], NAMES[4:], NAMES, NAMES, NAMES[2:], NAMES[4:]]


def test_the_command_says_how_the_analysis_ended(served, monkeypatch, capsys) -> None:
    service, session = served
    monkeypatch.setattr(cli, "load_client", lambda *, interface: session.cloud)
    monkeypatch.setattr(LeanWarpCloud, "close", lambda self: None)

    def ran(*arguments: str) -> tuple[int, dict[str, Any]]:
        code = cli.main(["--project", str(session.root), "analyze", *arguments])
        return code, json.loads(capsys.readouterr().out)

    service.refusal = {"kind": "analyzer_invalid", "message": "no ToJson Edge"}
    code, shown = ran("Main.lean", "P.*")
    assert (code, shown["status"], shown["error"]) == (1, "failed", service.refusal)
    service.refusal = None
    # The worker is lost once the first page is here: what that cost is said.
    counts = {"total": 5, "finished": 4, "failed": 0, "lost": 2}
    lost = {
        "state": "failed",
        "result": None,
        "error_code": "runtime_unavailable",
        "error_message": "The worker was lost.",
        "execution": {"modules": counts},
    }
    service.ends = [{}, lost]
    code, shown = ran("exports", "P.*")
    assert (code, shown["status"]) == (4, "interrupted")
    assert shown["modules"] == {"total": 5, "finished": 4, "saved": 2, "failed": 0, "lost": 2}
    assert shown["message"] == (
        "The worker was lost. 2 of 5 modules are saved; 2 more had finished and were lost. "
        "The same command continues from there."
    )
    # A Lean version that cannot run it fails: the same command would fail again.
    service.ends = [
        {"state": "failed", "error_code": "analyze_unsupported", "error_message": "No."}
    ]
    code, shown = ran("exports", "P.*")
    assert (code, shown["status"], "message" in shown) == (1, "failed", False)
    assert shown["error"] == {"kind": "analyze_unsupported", "message": "No."}
    # A cancelled operation's page is kept too.
    service.ends = [{"state": "cancelled"}]
    code, shown = ran("exports", "P.*")
    assert (code, shown["modules"]["saved"]) == (4, 4)
    service.statuses["P.E"] = "error"
    code, shown = ran("exports", "P.*")
    assert (code, shown["status"], shown["records"]) == (1, "complete", 8)
    # No answer of an analysis reads as a verdict on a proof.
    assert not {"success", "decided", "verified", "passed", "receipt"} & shown.keys()
    assert cli.main(["analyze", "exports", "--source"]) == 0
    assert "def analyze (module : Name)" in capsys.readouterr().out


def test_an_agent_reads_huge_records_a_little_at_a_time(served) -> None:
    service, session = served
    server = create_server(session.cloud, str(session.root))
    # Five records fit in 16 KiB, but not as the indented JSON an agent is sent.
    service.text = "ő" * 1595
    again = {"analyzer": "exports", "modules": ["P.*"]}
    service.pending_polls = 2
    assert call(server, "analyze", {**again, "wait_seconds": 0})["status"] == "running"
    # The same call goes on with the one that is running.
    shown = call(server, "analyze", again)
    assert [asked.get("after", "") for asked in service.asked] == ["", "P.B", "P.D"]
    assert (shown["status"], shown["records"], len(shown["samples"])) == ("complete", 10, 3)
    assert len(json.dumps(shown, ensure_ascii=False).encode()) < 16 * 1024
    asked = {"analysis": shown["analysis"], "contains": "ő"}
    found: list[str] = []
    cursor: int | None = 0
    while cursor is not None:
        page = call(server, "analysis_records", {**asked, "cursor": cursor})
        # As the agent is sent it.
        assert len(json.dumps(page, ensure_ascii=False, indent=2).encode()) <= 16 * 1024
        found += [record["module"] for record in page["records"]]
        cursor = page["next_cursor"]
    assert found == [name for name in NAMES for _ in range(2)]

    def signed_out() -> LeanWarpCloud:
        raise AssertionError("reading records needs no account")

    offline = create_server(signed_out, str(session.root))
    one = call(offline, "analysis_records", {**asked, "module": "P.C"})
    assert [record["record"]["number"] for record in one["records"]] == [0, 1]
    # One larger than any answer has its beginning.
    service.version, service.text = "b", '"' * 40_000
    shown = call(server, "analyze", again)
    page = call(server, "analysis_records", {"analysis": shown["analysis"]})
    assert page["records"][0]["characters"] > 40_000
    assert len(json.dumps(page, indent=2).encode()) <= 16 * 1024
