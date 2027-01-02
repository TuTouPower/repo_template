"""spec front matter（v4 双键 slug/status + task.progress spec 单向声明）与 finish 闭环契约。"""

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_persistence.markdown import write_front_matter
from repo_services.finalization import check_finalization
from repo_services.specs import (
    SpecError,
    active_specs,
    build_spec,
    load_specs,
    parse_spec_slug_list,
    parse_spec_text,
    render_spec_text,
    spec_tasks_map,
    validate_specs,
)

pytestmark = pytest.mark.contract


def _spec(root: Path, slug: str, status: str = "active", body: str = "# Spec\n") -> Path:
    directory = root / "docs/specs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{slug}.md"
    path.write_text(f"---\nslug: {slug}\nstatus: {status}\n---\n\n{body}", encoding="utf-8")
    return path


def _root(tmp_path: Path, *, spec_ref: str = "", spec=None) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    if spec is not None:
        _spec(root, *spec)
    task_dir = root / "docs/tasks/t0001_alpha"
    task_dir.mkdir(parents=True)
    write_front_matter(
        task_dir / "progress.md",
        {"tid": "t0001", "slug": "alpha", "status": "active", "spec": spec_ref},
        "# Task 进展\n",
    )
    (task_dir / "task.md").write_text("# Task spec\n", encoding="utf-8")
    return root, task_dir


def test_load_active_spec(tmp_path):
    root, _ = _root(tmp_path, spec_ref="feature", spec=("feature", "active"))
    specs = active_specs(root)
    assert specs[0]["slug"] == "feature"
    assert specs[0]["status"] == "active"
    assert specs[0]["title"] == "Spec"
    assert spec_tasks_map(root) == {"feature": ["t0001"]}


def test_retired_spec_is_excluded_from_active(tmp_path):
    root, _ = _root(tmp_path, spec=("old", "retired"))
    assert active_specs(root) == []
    assert load_specs(root)[0]["status"] == "retired"


@pytest.mark.parametrize("slug,status,keyword", [
    ("feature", "blocked", "status"),
    ("BadSlug", "active", "slug"),
])
def test_invalid_spec_reports_error(tmp_path, slug, status, keyword):
    root = tmp_path / "repo"
    _spec(root, slug, status)
    with pytest.raises(SpecError, match=keyword):
        load_specs(root)
    assert validate_specs(root)


def test_slug_must_match_filename(tmp_path):
    root = tmp_path / "repo"
    path = _spec(root, "feature")
    path.write_text(path.read_text(encoding="utf-8").replace("slug: feature", "slug: other"), encoding="utf-8")
    with pytest.raises(SpecError, match="文件名一致"):
        load_specs(root)


def test_valid_spec_ref_passes_finalization(tmp_path):
    root, task_dir = _root(tmp_path, spec_ref="feature", spec=("feature", "active"))
    check_finalization(root, "t0001", task_dir)


def test_empty_spec_ref_passes_finalization_without_not_applicable_note(tmp_path):
    root, task_dir = _root(tmp_path, spec_ref="")
    check_finalization(root, "t0001", task_dir)


def test_unknown_spec_ref_fails_finalization(tmp_path):
    root, task_dir = _root(tmp_path, spec_ref="missing_spec")
    with pytest.raises(ValueError, match="missing_spec"):
        check_finalization(root, "t0001", task_dir)


def test_retired_spec_ref_fails_finalization(tmp_path):
    root, task_dir = _root(tmp_path, spec_ref="old", spec=("old", "retired"))
    with pytest.raises(ValueError, match="old"):
        check_finalization(root, "t0001", task_dir)


EXTRA_FIELD_TEXT = (
    "---\nslug: feature\nstatus: active\ntasks: [t0001]\n---\n\n# Feature\n"
)


def test_extra_front_matter_field_including_legacy_tasks_is_rejected(tmp_path):
    root = tmp_path / "repo"
    (root / "docs/specs").mkdir(parents=True)
    (root / "docs/specs/feature.md").write_text(EXTRA_FIELD_TEXT, encoding="utf-8")
    with pytest.raises(SpecError, match="多余字段|只允许"):
        load_specs(root)
    problems = validate_specs(root)
    assert problems and any("多余字段" in item or "只允许" in item for item in problems)


def test_finish_rejects_extra_front_matter_field(tmp_path):
    root, task_dir = _root(tmp_path)
    (root / "docs/specs").mkdir(parents=True)
    (root / "docs/specs/feature.md").write_text(EXTRA_FIELD_TEXT, encoding="utf-8")
    with pytest.raises(ValueError, match="spec 校验失败"):
        check_finalization(root, "t0001", task_dir)


def test_parse_spec_text_is_public_codec():
    text = render_spec_text("feature", "active", "# Feature\n")
    record = parse_spec_text(
        text, source="docs/specs/feature.md", path=Path("docs/specs/feature.md"),
    )
    assert record["slug"] == "feature"
    assert record["status"] == "active"
    assert record["body"].strip() == "# Feature"
    assert record["title"] == "Feature"


@pytest.mark.parametrize("text,keyword", [
    ("---\nslug: feature\n---\n\n# F\n", "status"),
    ("---\nstatus: active\n---\n\n# F\n", "slug"),
    ("---\nslug: feature\nstatus: bogus\n---\n\n# F\n", "status"),
    ("---\nslug: other\nstatus: active\n---\n\n# F\n", "文件名一致"),
    (EXTRA_FIELD_TEXT, "多余字段"),
])
def test_parse_spec_text_rejects_invalid(text, keyword):
    with pytest.raises(SpecError, match=keyword):
        parse_spec_text(text, source="docs/specs/feature.md", path=Path("docs/specs/feature.md"))


@pytest.mark.parametrize("front,body", [
    ("---\nslug: feature\nstatus: active\n---\n", "\n# Feature\n"),
    ("---\nslug: feature\n\nstatus: active\n---\n", "# Feature\n\n正文\n"),
])
def test_formatting_is_not_part_of_contract(tmp_path, front, body):
    root = tmp_path / "repo"
    (root / "docs/specs").mkdir(parents=True)
    (root / "docs/specs/feature.md").write_text(front + "\n" + body, encoding="utf-8")
    assert validate_specs(root) == []
    spec = load_specs(root)[0]
    assert spec["slug"] == "feature"
    assert spec["title"] == "Feature"


@pytest.mark.parametrize("text,keyword", [
    ("---\nslug: feature\nstatus: active\n", "未闭合"),
    ("---\nslug: feature\nslug: feature\nstatus: active\n---\n", "重复键"),
    ("---\nslug: feature\nstatus active\n---\n", "缺冒号"),
])
def test_malformed_front_matter_uses_spec_error_boundary(tmp_path, text, keyword):
    with pytest.raises(SpecError, match=keyword):
        parse_spec_text(text, source="docs/specs/feature.md")
    root = tmp_path / "repo"
    path = _spec(root, "feature")
    path.write_text(text, encoding="utf-8")
    problems = validate_specs(root)
    assert len(problems) == 1 and keyword in problems[0]
    assert "feature.md" in problems[0]


def test_build_spec_validates_fields_without_text_roundtrip():
    record = build_spec(
        "feature", "active", "# Feature\n\n正文保留。\n",
        source="docs/specs/feature.md", path=Path("docs/specs/feature.md"),
    )
    assert record["slug"] == "feature"
    assert record["status"] == "active"
    assert record["title"] == "Feature"
    assert record["body"] == "# Feature\n\n正文保留。\n"
    assert record["path"] == Path("docs/specs/feature.md")


@pytest.mark.parametrize("slug,status,keyword", [
    ("bad-slug", "active", "slug"),
    ("feature", "bogus", "status"),
])
def test_build_spec_rejects_invalid_fields(slug, status, keyword):
    with pytest.raises(SpecError, match=keyword):
        build_spec(slug, status, "# Feature\n", source="docs/specs/feature.md")


def test_parse_spec_slug_list_dedup_and_validation():
    assert parse_spec_slug_list("", source="t0001.spec") == []
    assert parse_spec_slug_list("auth, billing", source="t0001.spec") == ["auth", "billing"]
    with pytest.raises(SpecError, match="重复"):
        parse_spec_slug_list("auth, auth", source="t0001.spec")
    with pytest.raises(SpecError, match="非法"):
        parse_spec_slug_list("Bad-Slug", source="t0001.spec")


def test_missing_spec_front_matter_diagnosis_names_spec():
    with pytest.raises(SpecError, match="docs/specs/feature.md:1: 必须") as error:
        parse_spec_text("# Feature\n", source="docs/specs/feature.md")
    assert "progress.md" not in str(error.value)


@pytest.mark.parametrize("raw_val", [",", "auth,,billing", "auth,", ",auth", ["auth", ""]])
def test_parse_spec_slug_list_rejects_empty_tokens(raw_val):
    with pytest.raises(SpecError, match="空项"):
        parse_spec_slug_list(raw_val, source="t0001.spec")


def test_load_spec_rejects_symlink_out_of_tree_and_bad_utf8(tmp_path):
    root = tmp_path / "repo"
    specs_dir = root / "docs/specs"
    specs_dir.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("---\nslug: linked\nstatus: active\n---\n\n# Out\n", encoding="utf-8")
    link = specs_dir / "linked.md"
    link.symlink_to(outside)
    with pytest.raises(SpecError, match="软链"):
        load_specs(root)
    link.unlink()

    bad_utf8 = specs_dir / "bad_enc.md"
    bad_utf8.write_bytes(b"\xff\xfeinvalid")
    with pytest.raises(SpecError, match="无法读取"):
        load_specs(root)


def test_validate_specs_collects_all_per_file_errors(tmp_path):
    root = tmp_path / "repo"
    _spec(root, "aaa", "active")
    (root / "docs/specs/aaa.md").write_text(
        "---\nslug: aaa\nstatus: active\ntasks: [t0001]\n---\n\n# A\n", encoding="utf-8"
    )
    (root / "docs/specs/bbb.md").write_text(
        "---\nslug: bbb\nstatus: bogus\n---\n\n# B\n", encoding="utf-8"
    )
    errors = validate_specs(root)
    assert len(errors) == 2
    assert any("aaa.md" in e and "tasks" in e for e in errors)
    assert any("bbb.md" in e and "status" in e for e in errors)


def test_spec_tasks_map_without_git_ignores_staging_tmp(tmp_path):
    root, _ = _root(tmp_path, spec_ref="feature", spec=("feature", "active"))
    staging = root / "docs/tasks/.tmp_t0002_beta_12345678"
    staging.mkdir()
    write_front_matter(
        staging / "progress.md",
        {"tid": "t0002", "slug": "beta", "status": "draft", "spec": "feature"},
        "# Task 进展\n",
    )
    assert spec_tasks_map(root) == {"feature": ["t0001"]}
