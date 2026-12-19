import os
from pathlib import Path

import pytest
from leanwarp_cloud import collect_lean_sources, plan_upload
from leanwarp_cloud import sources as sources_module
from leanwarp_cloud.errors import ProjectError
from leanwarp_cloud.project import (
    ProjectLeanOptions,
    manifest_without_requires,
    project_lean_options,
    unread_options_note,
)
from leanwarp_cloud.sources import ChangeLimits, read_sources

# What Lake 4.26 wrote for a Mathlib project (manifest format 1.1.0).
LAKE_1_1_MANIFEST = Path(__file__).parent / "fixtures/lake-manifest-1.1.0.json"
# What Lake 4.34.1 wrote, retained independently of hosted environments.
LAKE_1_2_MANIFEST = Path(__file__).parent / "fixtures/lake-manifest-1.2.0.json"


def test_uploads_only_project_lean_sources(tmp_path: Path) -> None:
    (tmp_path / "Proof.lean").write_text("example : True := by trivial")
    (tmp_path / ".env").write_text("API_KEY=secret")
    (tmp_path / "lakefile.lean").write_text("import Lake")
    (tmp_path / ".lake").mkdir()
    (tmp_path / ".lake" / "Dependency.lean").write_text("should not upload")
    (tmp_path / ".secrets").mkdir()
    (tmp_path / ".secrets" / "Private.lean").write_text("secret")
    assert collect_lean_sources(tmp_path) == {"Proof.lean": "example : True := by trivial"}
    # A file the environment supplies is neither read nor sent.
    assert collect_lean_sources(tmp_path, environment_files=["Proof.lean"]) == {}


def test_rejects_symlink_to_secret_outside_project(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "secret").write_text("secret")
    (root / "Proof.lean").symlink_to(tmp_path / "secret")
    with pytest.raises(ProjectError, match=r"Proof\.lean cannot be read; symlinked"):
        collect_lean_sources(root)


def test_rejects_symlinked_source_directory(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "outside").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinked"):
        collect_lean_sources(root)


def test_limits_include_encoded_unicode_and_total_upload(tmp_path: Path) -> None:
    # The stored JSON is what counts, so this name and its quotes do too.
    room = ChangeLimits().bytes - len('{"A.lean": ""}')
    for over in (False, True):
        (tmp_path / "A.lean").write_text("∀" * (room // 3) + "x" * (room % 3 + over))
        if not over:
            assert list(collect_lean_sources(tmp_path)) == ["A.lean"]
            continue
        with pytest.raises(ProjectError, match=r"bytes of changes: 4,194,305.*limit") as error:
            collect_lean_sources(tmp_path)
        assert error.value.code == "changes.too_large"
        # Plain files hear what they can do, and how their size is counted.
        assert str(error.value).startswith("these plain files are more than one workspace")
        assert "a line break or a quote takes two bytes" in str(error.value)
        assert ".leanwarpignore" in str(error.value) and "base" not in str(error.value)


def test_directory_without_lean_files_is_reported_as_the_wrong_directory(tmp_path):
    from leanwarp_cloud.environment import project_inputs
    from leanwarp_cloud.project import ProjectError

    (tmp_path / "notes.txt").write_text("not Lean")
    with pytest.raises(ProjectError, match="no Lean files") as error:
        project_inputs(tmp_path, default_toolchain=lambda: "leanprover/lean4:v4.26.0")
    assert "--project" in str(error.value)
    (tmp_path / "Algebra").mkdir()
    (tmp_path / "Algebra" / "Basic.lean").write_text("example : True := trivial")
    assert project_inputs(tmp_path, default_toolchain=lambda: "leanprover/lean4:v4.26.0").plain


def test_real_manifest_ignores_root_name_format_and_dependency_order():
    import json

    from leanwarp_cloud.project import dependency_fingerprint

    original = LAKE_1_1_MANIFEST.read_bytes()
    manifest = json.loads(original)
    manifest["name"] = "researchers_project"
    manifest["lakeDir"] = "custom-cache"
    manifest["packages"].reverse()
    manifest["packages"][0]["inputRev"] = "other-ref-at-same-commit"
    assert dependency_fingerprint(original) == dependency_fingerprint(json.dumps(manifest).encode())


@pytest.mark.parametrize(
    "field,value",
    [
        ("rev", "f" * 40),
        ("url", "https://example.test/fork"),
        ("configFile", "other.lean"),
        ("subDir", "other"),
    ],
)
def test_real_manifest_preserves_execution_relevant_dependency_identity(field, value):
    import json

    from leanwarp_cloud.project import dependency_fingerprint

    original = LAKE_1_1_MANIFEST.read_bytes()
    manifest = json.loads(original)
    manifest["packages"][0][field] = value
    assert dependency_fingerprint(original) != dependency_fingerprint(json.dumps(manifest).encode())


def test_lean_4_34_manifest_format_names_the_same_dependencies():
    import json

    from leanwarp_cloud.project import dependency_fingerprint

    original = LAKE_1_2_MANIFEST.read_bytes()
    manifest = json.loads(original)
    assert manifest["version"] == "1.2.0"
    # The 1.2.0 toolchain flag is project metadata, not a dependency.
    manifest["fixedToolchain"] = True
    assert dependency_fingerprint(original) == dependency_fingerprint(json.dumps(manifest).encode())
    manifest["version"] = "1.1.0"
    manifest.pop("fixedToolchain")
    assert dependency_fingerprint(original) == dependency_fingerprint(json.dumps(manifest).encode())


def test_existing_manifests_keep_their_dependency_identity():
    from leanwarp_cloud.project import dependency_fingerprint

    examples = Path(__file__).parents[1] / "examples"
    # Environments are matched by these values; a manifest's identity never moves.
    assert dependency_fingerprint(LAKE_1_1_MANIFEST.read_bytes()) == (
        "570e9e2f0c3733cf95fb9e5d850039e7951d5f744c94b4301c2a1c4631c4e86a"
    )
    assert dependency_fingerprint(LAKE_1_2_MANIFEST.read_bytes()) == (
        "333ab9f3506c066b22e37afafc08dd35a801fa6616fac2062e6b7eeae08148b3"
    )
    # Lake 4.35 writes manifest format 1.3.0.
    assert dependency_fingerprint((examples / "lean-4.35/lake-manifest.json").read_bytes()) == (
        "add56e10c6a537813428f251b356d069c8cd53ac3b2c2cc9a8e746cfdba3db36"
    )


def test_any_lake_release_manifest_names_the_same_dependencies():
    import json

    from leanwarp_cloud.project import dependency_fingerprint

    original = LAKE_1_2_MANIFEST.read_bytes()
    manifest = json.loads(original)
    # Lake 4.35 writes format 1.3.0; later releases may add root-level fields.
    manifest["version"] = "1.3.0"
    manifest["futureRootField"] = {"anything": True}
    assert dependency_fingerprint(original) == dependency_fingerprint(json.dumps(manifest).encode())


def test_unknown_package_fields_still_distinguish_dependencies():
    import json

    from leanwarp_cloud.project import dependency_fingerprint

    original = LAKE_1_2_MANIFEST.read_bytes()
    manifest = json.loads(original)
    manifest["packages"][0]["futurePackageField"] = "value"
    assert dependency_fingerprint(original) != dependency_fingerprint(json.dumps(manifest).encode())


def test_path_dependencies_and_libraries_other_than_mathlib_are_identified():
    import json

    from leanwarp_cloud.project import dependency_fingerprint

    def manifest(*packages):
        return json.dumps({"version": "1.3.0", "packages": list(packages)}).encode()

    batteries = {
        "type": "git",
        "name": "batteries",
        "url": "https://github.com/leanprover-community/batteries",
        "rev": "a" * 40,
        "scope": "leanprover-community",
        "manifestFile": "lake-manifest.json",
        "configFile": "lakefile.toml",
        "inherited": False,
    }
    private = {"type": "path", "name": "internal", "dir": "./vendor/internal", "inherited": False}
    alone = dependency_fingerprint(manifest(batteries))
    with_private = dependency_fingerprint(manifest(batteries, private))
    moved = dependency_fingerprint(manifest(batteries, {**private, "dir": "./elsewhere"}))
    assert len({alone, with_private, moved}) == 3


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b'{"version":"1.1.0","packages":[],"packages":[]}',
        b'{"version":"","packages":[]}',
        b'{"version":[],"packages":[]}',
        b'{"version":{},"packages":[]}',
        b'{"version":null,"packages":[]}',
        b'{"version":true,"packages":[]}',
        b'{"version":12,"packages":[]}',
        b'{"version":"1.3.0","packages":{}}',
        b'{"version":"1.3.0","packages":[{"type":"git","name":"a","url":"u","rev":"main"}]}',
        b'{"version":"1.3.0","packages":[{"type":"path","name":"a"}]}',
        b'{"version":"1.3.0","packages":[{"type":"other","name":"a"}]}',
        b'{"version":"1.3.0","packages":[{"type":"path","name":"a","dir":"x"},'
        b'{"type":"path","name":"a","dir":"y"}]}',
    ],
)
def test_ambiguous_or_unpinned_manifest_fails_closed(raw):
    from leanwarp_cloud.project import ProjectError, dependency_fingerprint

    with pytest.raises(ProjectError):
        dependency_fingerprint(raw)


def test_ignore_files_exclude_an_archive_that_could_not_be_uploaded(tmp_path: Path) -> None:
    (tmp_path / "Main.lean").write_text("theorem main : True := trivial\n")
    archive = tmp_path / "archive-2024"
    archive.mkdir()
    (archive / "Old\nDraft.lean").write_text("-- not a path\n")
    with pytest.raises(ProjectError, match=r"exclude it in \.leanwarpignore"):
        collect_lean_sources(tmp_path)

    (tmp_path / ".leanwarpignore").write_text("archive-2024/\n")
    assert collect_lean_sources(tmp_path) == {"Main.lean": "theorem main : True := trivial\n"}


def test_gitignore_is_honoured_and_leanwarpignore_can_override_it(tmp_path: Path) -> None:
    (tmp_path / "Main.lean").write_text("import Generated.Data\n")
    (tmp_path / "Scratch.lean").write_text("-- scratch\n")
    generated = tmp_path / "Generated"
    generated.mkdir()
    (generated / "Data.lean").write_text("def data := 1\n")
    (tmp_path / ".gitignore").write_text("Scratch.lean\n/Generated/*.lean\n")
    # Leaving out a file that an uploaded file imports would only fail on the worker.
    with pytest.raises(ProjectError, match=r"Main\.lean imports Generated\.Data, but an ignore"):
        collect_lean_sources(tmp_path)

    (tmp_path / ".leanwarpignore").write_text("!/Generated/Data.lean\n")
    assert set(collect_lean_sources(tmp_path)) == {"Main.lean", "Generated/Data.lean"}


def test_upload_plan_lists_files_and_every_problem(tmp_path: Path) -> None:
    (tmp_path / "Main.lean").write_text("theorem main : True := trivial\n")
    (tmp_path / "Ignored.lean").write_text("-- ignored\n")
    (tmp_path / "Bad-Name.lean").write_text("-- bad\n")
    (tmp_path / "Latin1.lean").write_bytes(b"-- caf\xe9\n")
    (tmp_path / "Batteries").mkdir()
    (tmp_path / "Batteries" / "Demo.lean").write_text("-- reserved\n")
    # A left-out directory's files count as ignored too, however deep.
    legacy = tmp_path / "Legacy" / "Old"
    legacy.mkdir(parents=True)
    (tmp_path / "Legacy" / "A.lean").write_text("-- ignored\n")
    (legacy / "B.lean").write_text("-- ignored\n")
    (legacy / "notes.txt").write_text("not Lean\n")
    (tmp_path / ".leanwarpignore").write_text("Ignored.lean\n/Legacy/\n")

    plan = plan_upload(tmp_path).public()

    # Outside a Lake project the service holds only modules it can check.
    assert [file["path"] for file in plan["files"]] == ["Main.lean"]
    assert plan["file_count"] == plan["project_files"] == 1
    assert plan["limits"] == {
        "for": "the project's files",
        "files": 1024,
        "bytes": 4 * 1024 * 1024,
    }
    assert plan["ignored_lean_files"] == 3
    assert plan["ignore_files"] == [".leanwarpignore"]
    assert len(plan["problems"]) == 3
    assert plan["problems"][0].startswith("Bad-Name.lean cannot be uploaded: outside a Lake")
    assert plan["problems"][1] == "Latin1.lean is not UTF-8 text"
    assert plan["problems"][2].startswith("Batteries/Demo.lean cannot be uploaded: outside")
    # A caller may bound the files more tightly than the service does.
    assert plan_upload(tmp_path, max_file_bytes=30).problems[-1] == (
        "Main.lean is 31 bytes, over the 30 asked for"
    )
    # Its total counts each path with its text, 9 + 31 bytes here.
    bounded = plan_upload(tmp_path, max_total_bytes=39)
    assert bounded.problems[-1] == "the files and their paths are 40 bytes, over the 39 asked for"
    # The plan reports that bound beside the service's.
    assert bounded.max_total_bytes == bounded.public()["limits"]["asked_bytes"] == 39
    assert len(plan_upload(tmp_path, max_total_bytes=40).problems) == 3


def test_ignored_count_takes_only_what_the_walk_would(tmp_path: Path) -> None:
    (tmp_path / "Main.lean").write_text("-- main\n")
    legacy = tmp_path / "Legacy"
    for folder in ("Dep", "Locked", ".hidden"):
        (legacy / folder).mkdir(parents=True)
    (legacy / "A.lean").write_text("-- ignored\n")
    # Plain files never upload a lakefile, a path dependency's files nor hidden ones.
    (legacy / "lakefile.lean").write_text("-- not a source\n")
    (legacy / "Dep" / "B.lean").write_text("-- a path dependency's\n")
    (legacy / ".hidden" / "C.lean").write_text("-- hidden\n")
    (legacy / "Locked" / "D.lean").write_text("-- unreadable\n")
    (tmp_path / ".leanwarpignore").write_text("/Legacy/\n")
    (legacy / "Locked").chmod(0)
    try:
        plan = plan_upload(tmp_path, directories=["Legacy/Dep"]).public()
    finally:
        (legacy / "Locked").chmod(0o700)
    assert [file["path"] for file in plan["files"]] == ["Main.lean"]
    assert plan["ignored_lean_files"] == 1
    # A folder it cannot read leaves the count partial, and says so; nothing fails.
    assert plan["notes"] == [
        "Legacy holds a folder that cannot be read, so ignored_lean_files leaves out its files"
    ]


def test_too_many_files_names_the_measure_and_the_ignore_file(tmp_path: Path) -> None:
    for index in range(1024):
        (tmp_path / f"File{index}.lean").write_text("-- x\n")
    assert len(collect_lean_sources(tmp_path)) == 1024
    (tmp_path / "Last.lean").write_text("-- x\n")
    with pytest.raises(ProjectError, match=r"changed paths: 1,025.*\.leanwarpignore"):
        collect_lean_sources(tmp_path)
    assert plan_upload(tmp_path).public()["file_count"] == 1025


def test_imports_from_an_ignored_directory_are_reported(tmp_path: Path) -> None:
    main = "module\n\npublic import Vendor.Util\n\ntheorem t : True := trivial\n"
    (tmp_path / "Main.lean").write_text(main)
    vendor = tmp_path / "Vendor"
    vendor.mkdir()
    (vendor / "Util.lean").write_text("def util := 1\n")
    (tmp_path / ".leanwarpignore").write_text("Vendor/\n")
    problems = plan_upload(tmp_path).problems
    assert problems == (
        "Main.lean imports Vendor.Util, but an ignore rule in .gitignore or .leanwarpignore "
        "leaves out Vendor/Util.lean. Change the rule so it is uploaded; `leanwarp files` "
        "shows the result",
    )


def test_a_reused_read_still_finds_an_ignored_import_made_since(tmp_path: Path) -> None:
    (tmp_path / "Main.lean").write_text("import Vendor.Util\n\ntheorem t : True := trivial\n")
    (tmp_path / "Vendor").mkdir()
    (tmp_path / ".leanwarpignore").write_text("/Vendor/\n")
    first = read_sources(tmp_path, lake=False)
    assert first.problems == []
    assert read_sources(tmp_path, lake=False, previous=first) is first
    # No file the walk takes changed, but the import now names one a rule leaves out.
    (tmp_path / "Vendor" / "Util.lean").write_text("def util := 1\n")
    again = read_sources(tmp_path, lake=False, previous=first)
    assert again is not first and "leaves out Vendor/Util.lean" in again.problems[0]
    # An import another uploaded file may be is no problem, and the read is reused.
    (tmp_path / "Lib" / "Vendor").mkdir(parents=True)
    (tmp_path / "Lib" / "Vendor" / "Util.lean").write_text("def util := 2\n")
    held = read_sources(tmp_path, lake=False)
    assert held.problems == [] and held.left_out
    assert read_sources(tmp_path, lake=False, previous=held) is held


def test_a_read_after_an_edit_reads_only_that_file_and_finds_what_a_full_one_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "Main.lean").write_text("import Vendor.Util\n\ntheorem t : True := trivial\n")
    (tmp_path / "Other.lean").write_text("def other := 1\n")
    for name in ("Vendor", "Lib/Vendor"):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "Util.lean").write_text("def util := 1\n")
    (tmp_path / ".leanwarpignore").write_text("/Vendor/\n")
    # Every file is older than a timestamp can trail a write: its status is enough.
    monkeypatch.setattr(sources_module, "_TIMESTAMP_STEP_NS", 0)
    first = read_sources(tmp_path, lake=False)
    (tmp_path / "Other.lean").write_text("def other := 22\n")
    reads: list[str] = []
    read = sources_module._read

    def counted(relative: str, *rest: object) -> object:
        reads.append(relative)
        return read(relative, *rest)

    monkeypatch.setattr(sources_module, "_read", counted)
    # Even a short first read must keep the complete changed text.
    raw_read = os.read
    with monkeypatch.context() as short:
        short.setattr(os, "read", lambda fd, size: raw_read(fd, min(size, 3)))
        again = read_sources(tmp_path, lake=False, previous=first)
    assert again is not first and set(reads) == {"Other.lean"}
    full = read_sources(tmp_path, lake=False)
    for name in ("files", "changes", "texts", "ignorable", "left_out", "problems"):
        assert getattr(again, name) == getattr(full, name), name
    assert again.stored_bytes == full.stored_bytes and again.left_out


def test_a_read_names_the_files_that_read_data_files(tmp_path: Path) -> None:
    from leanwarp_cloud.sources import data_file_note, read_sources

    read = 'include_str "a.txt"'
    named = {
        "Plain.lean": f"def a := {read}\n",
        "Bytes.lean": "def a := include_bytes (path / name)\n",
        "AfterComment.lean": f"/- /- b -/ -/ def a := {read} -- c\n",
        "Strings.lean": f'def a := ("a", s!"{{id}} -- ")\ndef b := {read}\n',
        "OneOfTwo.lean": f'def a := include_str "B.lean"\ndef b := {read}\n',
    }
    unnamed = {
        "Comment.lean": f"-- {read}\n/- /- b -/ {read} -/\n/-- {read} -/\ndef a := 1\n",
        "String.lean": 'def a := "include_str"\n',
        "Longer.lean": "def include_str_a := 1\ndef b := a.include_str\ndef «include_str» := 1\n",
        # A .lean file is uploaded.
        "Lean.lean": 'def a := include_str "B.lean"\ndef b := include_str (".." / "B.lean")\n',
        # Read two ways, or never closed: no warning it could be wrong about.
        "Doubtful.lean": f"def a := 1 <-- {read}\n",
        "Unclosed.lean": f"/- {read}\n",
        "Interpolated.lean": f'def a := s!"{{id "}}" -- "}}" {read}\n',
        "Verso.lean": f"set_option doc.verso true\n/-- {read} -/\ndef a := 1\n",
    }
    for name, text in {**named, **unnamed}.items():
        (tmp_path / name).write_text(text)
    first = read_sources(tmp_path)
    assert first.data_readers == named.keys()
    (tmp_path / "Plain.lean").write_text("def a := 1\n")
    assert read_sources(tmp_path, previous=first).data_readers == named.keys() - {"Plain.lean"}

    assert data_file_note(()) is None
    assert data_file_note(named) == (
        "5 file(s) read a data file with include_str or include_bytes (AfterComment.lean, "
        "Bytes.lean, OneOfTwo.lean and 2 more). Data files are not supported yet: LeanWarp "
        "uploads only .lean files, so checking these fails. Put the data in a .lean file "
        "instead"
    )


def test_unreadable_files_say_why(tmp_path: Path) -> None:
    locked = tmp_path / "Locked.lean"
    locked.write_text("-- private\n")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running with permission to read any file")
        assert plan_upload(tmp_path).problems == ("Locked.lean cannot be read: Permission denied",)
    finally:
        locked.chmod(0o600)


def test_size_problems_state_the_limits_in_force(tmp_path: Path) -> None:
    (tmp_path / "Big.lean").write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    assert plan_upload(tmp_path).problems == (
        "Big.lean is larger than the 8 MiB limit for one file",
    )


@pytest.mark.parametrize(
    "header",
    [
        "/- Copyright /- nested -/ notice -/\nimport Aux\n",
        "import\n  Aux\n",
        "import /- comment -/ Aux -- note\n",
        "import «Aux»\n",
        "module\nmeta import all Aux\n",
    ],
)
def test_ignored_dependencies_are_found_through_lean_header_whitespace(tmp_path, header):
    (tmp_path / "Aux.lean").write_text("def aux := 1\n")
    (tmp_path / ".leanwarpignore").write_text("Aux.lean\n")
    (tmp_path / "Main.lean").write_text(header + "example : True := trivial\n")
    with pytest.raises(ProjectError, match=r"Main\.lean imports Aux"):
        collect_lean_sources(tmp_path)


def test_comment_words_are_not_imports_and_body_import_text_is_not_a_header(tmp_path):
    (tmp_path / "Aux.lean").write_text("def aux := 1\n")
    (tmp_path / ".leanwarpignore").write_text("Aux.lean\n")
    main = 'import Init -- Aux\n/- import Aux -/\ndef text := "import Aux"\n'
    (tmp_path / "Main.lean").write_text(main)
    assert collect_lean_sources(tmp_path) == {"Main.lean": main}


def test_lowercase_module_imports_are_checked(tmp_path):
    (tmp_path / "aux.lean").write_text("def aux := 1\n")
    (tmp_path / ".leanwarpignore").write_text("aux.lean\n")
    (tmp_path / "Main.lean").write_text("import aux\nexample : True := trivial\n")
    with pytest.raises(ProjectError, match=r"Main\.lean imports aux"):
        collect_lean_sources(tmp_path)


def test_preview_keeps_complete_metadata_without_retaining_oversized_source_bodies(tmp_path):
    from dataclasses import asdict

    source = "-- " + "x" * (64 * 1024)
    for index in range(300):
        (tmp_path / f"File{index}.lean").write_text(source)
    plan = plan_upload(tmp_path)
    assert plan.public()["file_count"] == 300
    assert plan.total_bytes > 18 * 1024 * 1024
    assert "bytes of changes" in plan.problems[0]
    assert "sources" not in asdict(plan)
    assert source not in repr(asdict(plan))
    with pytest.raises(ProjectError, match="bytes of changes"):
        collect_lean_sources(tmp_path)


def test_quoted_and_unicode_imports_do_not_hide_later_ignored_modules(tmp_path):
    vendor = tmp_path / "Foo"
    vendor.mkdir()
    (vendor / "Bar.lean").write_text("def bar := 1\n")
    (tmp_path / ".leanwarpignore").write_text("Foo/Bar.lean\n")
    (tmp_path / "Main.lean").write_text(
        "import «外部»\nimport Foo.«Bar»\nexample : True := trivial\n"
    )
    assert "Main.lean imports Foo.Bar" in plan_upload(tmp_path).problems[0]


def test_repeated_imports_produce_one_actionable_problem_per_file(tmp_path):
    (tmp_path / "Aux.lean").write_text("def aux := 1\n")
    (tmp_path / ".leanwarpignore").write_text("Aux.lean\n")
    (tmp_path / "Main.lean").write_text("import Aux\n" * 1000)
    assert len(plan_upload(tmp_path).problems) == 1


def _options(root: Path, name: str, text: str) -> ProjectLeanOptions:
    (root / name).write_text(text)
    return project_lean_options(root)


def test_reads_a_toml_lakefiles_options_as_lake_does(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.toml",
        'name = "FLT"\n[leanOptions]\npp.unicode.fun = true\nautoImplicit = false\n'
        "maxSynthPendingDepth = 3\nweak.linter.flexible = true\nwarn.sorry = false\n"
        '[[lean_lib]]\nname = "FLT"\n',
    )
    assert options.applied == {
        "pp.unicode.fun": True,
        "autoImplicit": False,
        "maxSynthPendingDepth": 3,
        "weak.linter.flexible": True,
    }
    assert options.ignored == ("warn.sorry",)


def test_reads_literal_options_from_a_lean_lakefile(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.lean",
        "abbrev opts : Array LeanOption := #[\n  ⟨`pp.unicode.fun, (true : Bool)⟩,\n"
        "  ⟨`autoImplicit, false⟩, ⟨`maxRecDepth, ( 2000 : Nat )⟩,\n"
        "  ⟨`maxSynthPendingDepth, .ofNat 3⟩,\n  ⟨`debug.skipKernelTC, true⟩]\n"
        "package p where\n  leanOptions := opts\n",
    )
    assert options.applied == {
        "pp.unicode.fun": True,
        "autoImplicit": False,
        "maxRecDepth": 2000,
        "maxSynthPendingDepth": 3,
    }
    assert options.ignored == ("debug.skipKernelTC",)
    # A value whose written type is not its own is no option Lake reads.
    for value in ("(true : Nat)", '("2000" : Nat)', "(2000 : Bool)", "(2000 : Int)"):
        assert _options(
            tmp_path,
            "lakefile.lean",
            f"package p where\n  leanOptions := #[⟨`maxRecDepth, {value}⟩]\n",
        ) == ProjectLeanOptions({}, ("leanOptions",))


def test_says_how_to_write_options_it_cannot_read(tmp_path):
    assert unread_options_note(tmp_path).startswith(
        "LeanWarp could not read the Lean options the lakefile sets"
    )
    (tmp_path / "lakefile.toml").write_text('name = "p"\n')
    assert "lakefile.toml sets" in unread_options_note(tmp_path)
    assert "under [leanOptions] as `name = value`" in unread_options_note(tmp_path)
    (tmp_path / "lakefile.lean").write_text("package p\n")
    assert "lakefile.lean sets" in unread_options_note(tmp_path)
    assert "#[⟨`autoImplicit, false⟩, ⟨`maxRecDepth, 2000⟩]" in unread_options_note(tmp_path)


@pytest.mark.parametrize(
    ("name", "text", "package"),
    [
        ("lakefile.toml", 'name = "f_pkg"\n[[lean_lib]]\nname = "F"\n', "f_pkg"),
        ("lakefile.toml", 'name = "f_pkg"\n[[require]]\nname = "batteries"\n', None),
        ("lakefile.toml", 'name = "f-pkg"\n', None),
        ("lakefile.toml", 'name = "f_pkg"\npackagesDir = "deps"\n', None),
        ("lakefile.toml", "name = [", None),
        (
            "lakefile.lean",
            "import Lake\nopen Lake DSL\n-- no require here\npackage «f_pkg» where\n"
            "  leanOptions := #[⟨`autoImplicit, false⟩]\n@[default_target]\nlean_lib F\n",
            "f_pkg",
        ),
        ("lakefile.lean", "import Lake\nopen Lake DSL\npackage f_pkg\nlean_lib F\n", "f_pkg"),
        (
            "lakefile.lean",
            'import Lake\nopen Lake DSL\npackage p\nrequire batteries from git "u" @ "main"\n',
            None,
        ),
        ("lakefile.lean", "import Lake\nopen Lake DSL\npackage «f.pkg»\n", None),
        (
            "lakefile.lean",
            'import Lake\nopen Lake DSL\npackage f_pkg where\n  packagesDir := "deps"\n',
            None,
        ),
        ("lakefile.lean", "import Lake\nopen Lake DSL\n  package p\n", None),
        ("lakefile.lean", "import Lake\nopen Lake DSL\npackage p\npackage q\n", None),
        ("lakefile.lean", 'package p\ndef s := "\\n"\n', None),
    ],
)
def test_a_lakefile_that_requires_nothing_has_the_lock_lake_would_write(name, text, package):
    written = manifest_without_requires(name, text.encode())
    if package is None:
        assert written is None
        return
    assert (
        written
        == (
            '{"version": "1.1.0",\n "packagesDir": ".lake/packages",\n "packages": [],\n'
            f' "name": "{package}",\n "lakeDir": ".lake"}}\n'
        ).encode()
    )


def test_reads_the_lakefile_lake_selects_when_both_exist(tmp_path):
    (tmp_path / "lakefile.toml").write_text('name = "p"\nleanOptions = { autoImplicit = true }\n')
    options = _options(
        tmp_path, "lakefile.lean", "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
    )
    assert options.applied == {"autoImplicit": False} and options.ignored == ()
    # An active lakefile the SDK cannot read never falls back to the inactive one.
    (tmp_path / "lakefile.lean").write_bytes(b"\xff")
    assert project_lean_options(tmp_path) == ProjectLeanOptions({}, ("leanOptions",))


def test_reports_lean_options_it_cannot_read(tmp_path):
    options = _options(tmp_path, "lakefile.lean", "package p where\n  leanOptions := computed\n")
    assert options.applied == {} and options.ignored == ("leanOptions",)


def test_an_option_two_libraries_disagree_on_is_reported(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.toml",
        'name = "p"\n[[lean_lib]]\nname = "A"\n'
        "leanOptions = { autoImplicit = false, maxRecDepth = 9 }\n"
        '[[lean_lib]]\nname = "B"\nleanOptions = { autoImplicit = true }\n',
    )
    assert options.applied == {}
    assert options.ignored == ("autoImplicit", "maxRecDepth")


def test_one_librarys_option_never_reaches_another(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.toml",
        'name = "p"\nleanOptions = { maxRecDepth = 9 }\n'
        '[[lean_lib]]\nname = "A"\nleanOptions = { autoImplicit = false }\n'
        '[[lean_lib]]\nname = "B"\n',
    )
    assert options.applied == {"maxRecDepth": 9} and options.ignored == ("autoImplicit",)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "lakefile.toml",
            'name = "p"\n[[lean_lib]]\nname = "A"\nleanOptions = { autoImplicit = false }\n'
            '[[lean_exe]]\nname = "b"\nroot = "B"\n',
        ),
        (
            "lakefile.lean",
            "lean_lib A where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
            "lean_exe b where\n  root := `B\n",
        ),
    ],
    ids=["toml", "lean"],
)
def test_an_executable_builds_with_its_own_options(tmp_path, name, text):
    options = _options(tmp_path, name, text)
    assert options.applied == {} and options.ignored == ("autoImplicit",)
    # What an executable does is nothing to work on the libraries' modules.
    assert options.of_libraries() == ProjectLeanOptions({"autoImplicit": False}, ())


def test_a_file_is_checked_with_the_options_of_the_library_that_holds_it(tmp_path):
    toml = """name = "p"
srcDir = "src"
leanOptions = { maxRecDepth = 9 }
[[lean_lib]]
name = "P"
globs = ["P", "Extra.+"]
leanOptions = { autoImplicit = false }
[[lean_lib]]
name = "Q"
roots = ["Q.Deep"]
srcDir = "q"
leanOptions = { autoImplicit = true, warn.sorry = false }
[[lean_lib]]
name = "Shared"
globs = ["Extra.Both", "Shared.*"]
[[lean_exe]]
name = "run-it"
root = "Main"
"""
    lean = """package p where
  srcDir := "src"
  leanOptions := #[⟨`maxRecDepth, .ofNat 9⟩]
lean_lib P where
  globs := #[.one `P, `Extra.+]
  leanOptions := #[⟨`autoImplicit, false⟩]
@[default_target]
lean_lib «Q» where
  roots := #[`Q.Deep]
  srcDir := "q"
  leanOptions := #[⟨`autoImplicit, true⟩, ⟨`warn.sorry, false⟩]
lean_lib Shared where
  globs := #[`Extra.Both, Glob.andSubmodules `Shared]
lean_exe «run-it» where
  root := `Main
"""
    none = {"maxRecDepth": 9}
    p, q = {**none, "autoImplicit": False}, {**none, "autoImplicit": True}
    dropped = ("autoImplicit", "warn.sorry")
    for name, text in (("lakefile.toml", toml), ("lakefile.lean", lean)):
        options = _options(tmp_path, name, text)
        assert (options.applied, options.ignored) == (none, dropped)
        assert {
            path: (options.of(path).applied, options.of(path).ignored)
            for path in (
                "src/P.lean",
                "src/P/Below.lean",
                "src/Extra/One.lean",
                "src/Extra.lean",
                "src/Extra/Both.lean",
                "src/q/Q/Deep.lean",
                "src/q/Q/Deep/Er.lean",
                "src/q/Q.lean",
                "src/Shared/A.lean",
                "src/Main.lean",
                "src/Main/Not.lean",
                "P.lean",
            )
        } == {
            "src/P.lean": (p, ()),
            # Lake builds what is below a root its globs select.
            "src/P/Below.lean": (p, ()),
            "src/Extra/One.lean": (p, ()),
            "src/Extra.lean": (none, dropped),
            # Two libraries that build it differently.
            "src/Extra/Both.lean": (none, dropped),
            "src/q/Q/Deep.lean": (q, ("warn.sorry",)),
            "src/q/Q/Deep/Er.lean": (q, ("warn.sorry",)),
            "src/q/Q.lean": (none, dropped),
            "src/Shared/A.lean": (none, ()),
            "src/Main.lean": (none, ()),
            # An executable holds its root alone, and none is outside `src`.
            "src/Main/Not.lean": (none, dropped),
            "P.lean": (none, dropped),
        }
    # A library whose modules this reader cannot tell is never taken to hold a file, and
    # may hold any: «A.B» is one name, whose file is `A.B.lean`.
    for unread in ("  globs := computed", "  globs := #[.one `P, `Extra.+] ++ more"):
        options = _options(
            tmp_path, "lakefile.lean", lean.replace("  globs := #[.one `P, `Extra.+]", unread)
        )
        for path in ("src/Main.lean", "src/P.lean", "src/Loose.lean"):
            assert (options.of(path).applied, options.of(path).ignored) == (none, dropped)
    options = _options(
        tmp_path, "lakefile.lean", lean.replace("«Q» where\n  roots := #[`Q.Deep]", "«A.B» where")
    )
    assert options.of("src/q/A/B.lean").applied == none


def test_a_library_overrides_the_packages_option_as_lake_does(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.toml",
        'name = "p"\nleanOptions = { autoImplicit = true }\n'
        '[[lean_lib]]\nname = "A"\nleanOptions = { autoImplicit = false }\n',
    )
    assert options.applied == {"autoImplicit": False} and options.ignored == ()


def test_a_project_without_a_lakefile_sets_no_options(tmp_path):
    assert project_lean_options(tmp_path) == ProjectLeanOptions({}, ())


@pytest.mark.parametrize(
    "form",
    ['[["maxRecDepth", 9]]', '[{ name = "maxRecDepth", value = 9 }]'],
)
def test_reads_the_array_forms_lake_accepts(tmp_path, form):
    options = _options(tmp_path, "lakefile.toml", f'name = "p"\nleanOptions = {form}\n')
    assert options.applied == {"maxRecDepth": 9} and options.ignored == ()


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_lean_lakefile_reads_only_the_options_its_targets_set(tmp_path, newline):
    options = _options(
        tmp_path,
        "lakefile.lean",
        (
            "import Lake\nopen Lake DSL\n\n"
            "-- ⟨`autoImplicit, true⟩ is how Lean defaults\n"
            "/- An older setting: #[⟨`maxRecDepth, 1⟩] /- nested -/ -/\n"
            # Never used, so never read: Lean takes 001 as 1, JSON refuses it.
            "abbrev unused : Array LeanOption := #[⟨`maxRecDepth, .ofNat 001⟩]\n"
            "abbrev shared : Array LeanOption := #[⟨`autoImplicit, false⟩, -- trailing note\n"
            "  ⟨`maxSynthPendingDepth, (.ofNat 3)⟩]\n"
            "package p where\n  leanOptions := shared\n"
            "@[default_target]\nlean_lib P where\n  roots := #[`P]\n"
        ).replace("\n", newline),
    )
    assert options.applied == {"autoImplicit": False, "maxSynthPendingDepth": 3}
    assert options.ignored == ()


def test_a_lean_lakefile_reports_options_it_must_run_code_to_read(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.lean",
        "abbrev linters : Array LeanOption := #[⟨`linter.style.header, true⟩]\n"
        "abbrev opts : Array LeanOption := #[⟨`autoImplicit, false⟩] ++\n"
        "  linters.map fun s ↦ { s with name := `weak ++ s.name }\n"
        "package p\nlean_lib P where\n  leanOptions := opts\n",
    )
    assert options.applied == {} and options.ignored == ("leanOptions",)


def test_a_multiline_option_list_closing_at_the_fields_indent_is_read(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.lean",
        "package p where\n  leanOptions := #[\n    ⟨`autoImplicit, false⟩,\n"
        "    ⟨`pp.unicode.fun, true⟩\n  ]\n  moreLinkArgs := #[]\n",
    )
    assert options.applied == {"autoImplicit": False, "pp.unicode.fun": True}
    assert options.ignored == ()


UNREADABLE_LAKEFILES = {
    "inline field": (
        "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
        "lean_lib P where leanOptions := #[⟨`autoImplicit, true⟩]\n"
    ),
    "computed library list": (
        "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
        "lean_lib P where\n  leanOptions := (#[⟨`autoImplicit, true⟩] : Array LeanOption).map id\n"
    ),
    "namespaced definitions": (
        "abbrev opts : Array LeanOption := #[⟨`autoImplicit, false⟩]\n"
        "namespace Internal\nabbrev opts : Array LeanOption := #[⟨`autoImplicit, true⟩]\n"
        "end Internal\npackage p where\n  leanOptions := opts\n"
    ),
    "another open": (
        "import Lake\nopen Lake DSL\nopen Internal\n"
        "abbrev opts : Array LeanOption := #[⟨`autoImplicit, false⟩]\n"
        "package p where\n  leanOptions := opts\n"
    ),
    "a later definition": (
        "import Lake\nopen Lake DSL\npackage p where\n  leanOptions := opts\n"
        "abbrev opts : Array LeanOption := #[⟨`autoImplicit, false⟩]\n"
    ),
    # Lean reads a name only from an earlier declaration.
    "a definition naming a later one": (
        "import Lake\nopen Lake DSL\nabbrev a : Array LeanOption := b\n"
        "abbrev b : Array LeanOption := #[⟨`autoImplicit, false⟩]\npackage p where\n"
        "  leanOptions := a\n"
    ),
    "an untyped definition": (
        "abbrev opts := #[⟨`autoImplicit, false⟩]\npackage p where\n  leanOptions := opts\n"
    ),
    "a -D argument": (
        "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
        '  moreLeanArgs := #["-DautoImplicit=true"]\n'
    ),
    "a computed argument": (
        "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
        '  moreLeanArgs := #["-" ++ "DautoImplicit=true"]\n'
    ),
    "an indented library": (
        "lean_lib A where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n  lean_lib B\n"
    ),
    "a clustered -D argument": (
        "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
        '  moreLeanArgs := #["-qDautoImplicit=true"]\n'
    ),
}


def test_a_comment_separates_a_target_from_its_name(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.lean",
        "lean_lib A where\n  leanOptions := #[⟨`autoImplicit, false⟩]\nlean_lib/- gap -/B\n",
    )
    assert options.applied == {} and options.ignored == ("autoImplicit",)


def test_literal_lean_arguments_without_options_keep_the_options(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.lean",
        "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
        '  moreLeanArgs := #["--tstack=100000"]\n',
    )
    assert options.applied == {"autoImplicit": False} and options.ignored == ()


@pytest.mark.parametrize("text", UNREADABLE_LAKEFILES.values(), ids=UNREADABLE_LAKEFILES)
def test_an_option_that_cannot_be_read_withholds_every_option(tmp_path, text):
    options = _options(tmp_path, "lakefile.lean", text)
    assert options.applied == {} and "leanOptions" in options.ignored


def test_configuration_inside_a_string_is_not_read(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.lean",
        'def note := "\npackage fake where\n  leanOptions := #[⟨`autoImplicit, true⟩]\n"\n'
        "package p where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n",
    )
    assert options.applied == {"autoImplicit": False} and options.ignored == ()


def test_a_toml_lakefile_with_a_d_argument_applies_nothing(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.toml",
        'name = "p"\nleanOptions = { autoImplicit = false }\n'
        '[[lean_lib]]\nname = "P"\nmoreLeanArgs = ["-DautoImplicit=true"]\n',
    )
    assert options.applied == {} and options.ignored == ("autoImplicit", "leanOptions")


def test_a_lean_lakefiles_conflicting_literals_are_reported(tmp_path):
    options = _options(
        tmp_path,
        "lakefile.lean",
        "lean_lib A where\n  leanOptions := #[⟨`autoImplicit, false⟩]\n"
        "lean_lib B where\n  leanOptions := #[⟨`autoImplicit, true⟩]\n",
    )
    assert options.applied == {} and options.ignored == ("autoImplicit",)
