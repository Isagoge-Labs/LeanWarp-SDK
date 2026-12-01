import os
from pathlib import Path

import pytest
from leanwarp_cloud import collect_lean_sources, plan_upload
from leanwarp_cloud.project import ProjectError, ProjectLeanOptions, project_lean_options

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
    (tmp_path / "A.lean").write_text("∀" * 5)
    with pytest.raises(ValueError, match="limit"):
        collect_lean_sources(tmp_path, max_file_bytes=10)
    with pytest.raises(ValueError, match="limit"):
        collect_lean_sources(tmp_path, max_total_bytes=20)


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
    (archive / "Old Draft.lean").write_text("-- not a module path\n")
    with pytest.raises(ProjectError, match=r"Exclude it in \.leanwarpignore"):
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
    (tmp_path / ".leanwarpignore").write_text("Ignored.lean\n")

    plan = plan_upload(tmp_path).public()

    assert plan["files"] == [{"path": "Main.lean", "bytes": 31}]
    assert plan["file_count"] == 1
    assert plan["total_bytes"] == 31 + len("Main.lean")
    assert plan["limits"] == {"files": 256, "bytes": 1024 * 1024}
    assert plan["ignored_lean_files"] == 1
    assert plan["ignore_files"] == [".leanwarpignore"]
    assert len(plan["problems"]) == 3
    assert plan["problems"][0].startswith("Bad-Name.lean is not an uploadable Lean module path")
    assert plan["problems"][1] == "Latin1.lean is not UTF-8 text"
    assert plan["problems"][2].startswith("Batteries/Demo.lean is under Batteries, a module root")


def test_too_many_files_points_to_the_preview_and_the_ignore_file(tmp_path: Path) -> None:
    for index in range(257):
        (tmp_path / f"File{index}.lean").write_text("-- x\n")
    with pytest.raises(ProjectError, match=r"leanwarp files.*\.leanwarpignore"):
        collect_lean_sources(tmp_path)
    assert plan_upload(tmp_path).public()["file_count"] == 257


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
    (tmp_path / "Big.lean").write_text("-- " + "x" * 2048 + "\n")
    assert plan_upload(tmp_path, max_file_bytes=1024).problems == (
        "Big.lean is larger than the 1 KiB upload limit",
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
    assert "exceed the upload limit" in plan.problems[0]
    assert "sources" not in asdict(plan)
    assert source not in repr(asdict(plan))
    with pytest.raises(ProjectError, match="exceed the upload limit"):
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
        "abbrev opts : Array LeanOption := #[\n  ⟨`pp.unicode.fun, true⟩,\n"
        "  ⟨`autoImplicit, false⟩,\n"
        "  ⟨`maxSynthPendingDepth, .ofNat 3⟩,\n  ⟨`debug.skipKernelTC, true⟩]\n"
        "package p where\n  leanOptions := opts\n",
    )
    assert options.applied == {
        "pp.unicode.fun": True,
        "autoImplicit": False,
        "maxSynthPendingDepth": 3,
    }
    assert options.ignored == ("debug.skipKernelTC",)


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
