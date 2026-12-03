from __future__ import annotations

from pathlib import Path
import subprocess

import pytest
from git import Repo
from github.GithubException import GithubException

import scripts.management.course_config as course_config
from scripts.management.course_config import (
  ConfigError,
  prune_tree,
  redact_tree,
  render_template,
  render_tree,
  resolve_mode,
  resolve_target,
)
from scripts.management.manage_course import build_parser
from scripts.management.course_image import course_image_settings
from scripts.management.student_repositories import (
  StudentRepository,
  _build_publication_tree,
  _add_team_maintainer,
  _initialize_student_repository,
  _sync_student_base_branch,
  _invite_email_to_team,
  instructor_repository,
  base_index_readme,
  publish_base,
  student_token,
  student_token_secret,
  instructor_github_username,
  repository_settings,
  staff_members,
  student_repositories,
)
from scripts.management.syllabus_sync import sync_syllabi


def test_prune_tree_uses_include_and_exclude(tmp_path: Path) -> None:
  (tmp_path / "materials").mkdir()
  (tmp_path / "materials" / "starter.c").write_text("starter", encoding="utf-8")
  (tmp_path / "materials" / "solution").mkdir()
  (tmp_path / "materials" / "solution" / "answer.c").write_text("answer", encoding="utf-8")
  (tmp_path / ".envrc").write_text("secret", encoding="utf-8")
  (tmp_path / "course-config.yaml").write_text("config", encoding="utf-8")
  (tmp_path / "instructor-notes.md").write_text("notes", encoding="utf-8")

  config = {
    "defaults": {
      "publish": {
        "include": ["materials/**", ".envrc", "course-config.yaml"],
        "exclude": ["**/solution/**", ".env*", "course-config.yaml"],
      },
    },
    "targets": {"course": {}},
  }

  prune_tree(tmp_path, config, "course")

  assert (tmp_path / "materials" / "starter.c").exists()
  assert not (tmp_path / "materials" / "solution").exists()
  assert not (tmp_path / ".envrc").exists()
  assert not (tmp_path / "course-config.yaml").exists()
  assert not (tmp_path / "instructor-notes.md").exists()


def test_python_redaction_stubs_functions_by_default(tmp_path: Path) -> None:
  source = tmp_path / "starter.py"
  source.write_text(
    """@decorator\ndef public(value: int) -> int:\n  \"\"\"Public API documentation.\"\"\"\n  secret = value + 1\n  return secret\n\nclass Worker:\n  def run(self) -> str:\n    \"\"\"Run the worker.\"\"\"\n    return \"secret\"\n\ndef outer() -> None:\n  def inner() -> None:\n    print(\"secret\")\n  inner()\n""",
    encoding="utf-8",
  )
  config = {
    "defaults": {"publish": {"redact": [{"path": "starter.py"}]}},
    "targets": {"course": {}},
  }

  redact_tree(tmp_path, config, "course")

  assert source.read_text(encoding="utf-8") == (
    """@decorator\ndef public(value: int) -> int:\n  \"\"\"Public API documentation.\"\"\"\n  raise NotImplementedError\n\nclass Worker:\n  def run(self) -> str:\n    \"\"\"Run the worker.\"\"\"\n    raise NotImplementedError\n\ndef outer() -> None:\n  raise NotImplementedError\n"""
  )


def test_python_redaction_supports_explicit_mode_and_compact_functions(tmp_path: Path) -> None:
  source = tmp_path / "starter.py"
  source.write_text("def public(): return 'secret'\n", encoding="utf-8")
  config = {
    "defaults": {
      "publish": {
        "redact": [{"path": "starter.py", "mode": "python-function-stubs"}],
      },
    },
    "targets": {"course": {}},
  }

  redact_tree(tmp_path, config, "course")

  assert source.read_text(encoding="utf-8") == "def public(): raise NotImplementedError\n"


def test_python_redaction_can_keep_marked_functions(tmp_path: Path) -> None:
  source = tmp_path / "starter.py"
  source.write_text(
    """# redaction: keep\ndef public():\n  return \"visible\"\n\n# redaction: keep\n@decorator\ndef decorated():\n  return \"also visible\"\n\ndef private():\n  return \"hidden\"\n""",
    encoding="utf-8",
  )
  config = {
    "defaults": {"publish": {"redact": [{"path": "starter.py"}]}},
    "targets": {"course": {}},
  }

  redact_tree(tmp_path, config, "course")

  assert source.read_text(encoding="utf-8") == (
    """# redaction: keep\ndef public():\n  return \"visible\"\n\n# redaction: keep\n@decorator\ndef decorated():\n  return \"also visible\"\n\ndef private():\n  raise NotImplementedError\n"""
  )


@pytest.fixture
def ctags_check_cache():
  course_config._require_ctags_json.cache_clear()
  yield
  course_config._require_ctags_json.cache_clear()


def test_ctags_json_check_runs_once_and_parses_functions(
  monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctags_check_cache,
) -> None:
  calls = []

  def run(command, **kwargs):
    calls.append(command)
    if command == ["ctags", "--list-features"]:
      output = "#NAME DESCRIPTION\nregex Regular expressions\njson JSON output\n"
    else:
      output = '{"_type":"tag","kind":"function","name":"f","line":1,"end":3}\n'
    return subprocess.CompletedProcess(command, 0, stdout=output)

  monkeypatch.setattr(course_config.subprocess, "run", run)
  for name in ("one.c", "two.c"):
    functions = course_config._parse_ctags_functions(tmp_path / name)
    assert functions[0]["name"] == "f"
  assert calls.count(["ctags", "--list-features"]) == 1
  assert len(calls) == 3


@pytest.mark.parametrize("failure", ["missing", "unsupported", "no-json"])
def test_ctags_check_rejects_incompatible_installations_before_parsing(
  monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctags_check_cache, failure: str,
) -> None:
  def run(command, **kwargs):
    assert command == ["ctags", "--list-features"]
    if failure == "missing":
      raise FileNotFoundError("ctags")
    if failure == "unsupported":
      raise subprocess.CalledProcessError(1, command, stderr="unknown option")
    return subprocess.CompletedProcess(command, 0, stdout="regex\n")

  monkeypatch.setattr(course_config.subprocess, "run", run)
  with pytest.raises(course_config.RedactionError, match="Universal Ctags with JSON support"):
    course_config._parse_ctags_functions(tmp_path / "starter.c")


def test_c_redaction_preserves_multiline_signature(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
  source = tmp_path / "starter.c"
  source.write_text(
    """static void scheduler__lifo__timer_interrupt_fires(
  SCHEDULER* scheduler, /* { ignored */
  const SCHEDULER_JOB_VIEW* current,
  float now
) {
  scheduler__default__timer_interrupt_fires(scheduler, current, now);
}
""",
    encoding="utf-8",
  )
  monkeypatch.setattr(course_config, "_parse_ctags_functions", lambda _: [{
    "name": "scheduler__lifo__timer_interrupt_fires",
    "line": 1,
    "end": 7,
    "typeref": "typename:void",
  }])

  course_config.redact_c_functions(source)

  assert source.read_text(encoding="utf-8") == (
    """static void scheduler__lifo__timer_interrupt_fires(
  SCHEDULER* scheduler, /* { ignored */
  const SCHEDULER_JOB_VIEW* current,
  float now
) {
  // todo
}
"""
  )


def test_templates_use_derived_common_student_repo_url(tmp_path: Path) -> None:
  (tmp_path / "README.md.j2").write_text(
    "git clone {{ student_repo_url }} {{ on_machine_repo_directory }}\n",
    encoding="utf-8",
  )
  config = {
    "defaults": {"github_org": "example-org", "on_machine_repo_directory": "CST334"},
    "targets": {"online": {"course_code": "CST334", "cohort_slug": "fall2026"}},
  }

  rendered = render_template(tmp_path, "README.md.j2", resolve_target(config, "online"))

  assert rendered == "git clone https://github.com/example-org/CST334-fall2026-base.git CST334\n"


def test_publish_base_cli_exposes_unified_workflow_flags() -> None:
  args = build_parser().parse_args([
    "publish-base",
    "--target",
    "fall2026",
    "--per-student-repos",
  ])

  assert args.per_student_repos
  assert not args.skip_add_students


def test_publish_base_cli_can_request_course_image() -> None:
  args = build_parser().parse_args([
    "publish-base",
    "--target",
    "fall2026",
    "--publish-course-image",
  ])

  assert args.publish_course_image


def test_course_image_settings_default_tag_to_cohort_slug() -> None:
  settings = course_image_settings({
    "cohort_slug": "cst334online",
    "course_image": {
      "base_image": "samogden/cst334:latest",
      "repository": "samogden/cst334",
    },
  })

  assert settings == {
    "base_image": "samogden/cst334:latest",
    "repository": "samogden/cst334",
    "tag": "cst334online",
    "platforms": "linux/amd64,linux/arm64",
  }


def test_instructor_github_username_is_optional_and_adds_team_maintainer() -> None:
  assert instructor_github_username({}) == ""
  assert instructor_github_username({"instructor_github_username": " sogden "}) == "sogden"

  class GitHub:
    def get_user(self, username: str) -> str:
      return username

  class Team:
    def __init__(self) -> None:
      self.memberships: list[tuple[str, str]] = []

    def add_membership(self, user: str, role: str) -> None:
      self.memberships.append((user, role))

  team = Team()
  _add_team_maintainer(GitHub(), team, "sogden")
  assert team.memberships == [("sogden", "maintainer")]


def test_instructor_repository_is_optional_and_uses_the_configured_slug() -> None:
  resolved = {
    "course_code": "CST463",
    "cohort_slug": "fall2026",
    "github_org": "example-org",
    "base_repo_name": "CST463-fall2026-base",
    "base_repo_url": "https://example.org/CST463-fall2026-base.git",
    "instructor_slug": "samogden",
  }

  repository = instructor_repository(resolved)

  assert repository == StudentRepository(
    None, "samogden", "CST463-fall2026-samogden", is_instructor=True
  )
  resolved.pop("instructor_slug")
  assert instructor_repository(resolved) is None


def test_publish_base_rejects_skipping_students_for_per_student_repositories(tmp_path: Path) -> None:
  with pytest.raises(ConfigError, match="cannot be used"):
    publish_base(
      tmp_path,
      {},
      "fall2026",
      source_branch="main",
      blank_slate=False,
      allow_dirty=False,
      dry_run=True,
      keep_temp=False,
      per_student_repos=True,
      skip_add_students=True,
    )


def test_shared_publication_omits_per_student_update_script(tmp_path: Path) -> None:
  scripts_dir = tmp_path / "scripts"
  scripts_dir.mkdir()
  (scripts_dir / "update_from_base.sh.j2").write_text(
    "git fetch {{ base_repo_url }} base\n",
    encoding="utf-8",
  )
  config = {
    "defaults": {
      "github_org": "example-org",
      "render_paths": ["scripts/update_from_base.sh.j2"],
      "publish": {"include": ["scripts/update_from_base.sh"]},
    },
    "targets": {"fall2026": {"course_code": "CST334", "cohort_slug": "fall2026"}},
  }

  _build_publication_tree(tmp_path, config, "fall2026", per_student_repos=False)

  assert not (scripts_dir / "update_from_base.sh").exists()
  assert not (scripts_dir / "update_from_base.sh.j2").exists()


def test_sync_syllabi_writes_commits_and_skips_unchanged(tmp_path: Path) -> None:
  source_root = tmp_path / "course"
  destination_root = tmp_path / "syllabi"
  source_root.mkdir()
  destination_root.mkdir()
  (source_root / "syllabus.md.j2").write_text(
    "# {{ course_name }}\n[Calendar](calendar.md)\n[Syllabus](syllabus.md)\n",
    encoding="utf-8",
  )
  (source_root / "calendar.md").write_text("# Calendar\n", encoding="utf-8")
  repo = Repo.init(destination_root)
  config = {
    "defaults": {},
    "targets": {
      "online": {
        "course_code": "CST334",
        "course_name": "Operating Systems Online",
        "published_course_code": "CST334-online",
      },
    },
  }

  changed = sync_syllabi(
    source_root,
    destination_root,
    config,
    ["online"],
    "Sync test",
    push=False,
  )

  syllabus_path = destination_root / "_active" / "CST334-online-syllabus.md"
  assert {path.as_posix() for path in changed} == {
    "_active/CST334-online-syllabus.md",
    "_active/CST334-online-calendar.md",
  }
  assert "CST334-online-calendar.html" in syllabus_path.read_text(encoding="utf-8")
  assert not (source_root / "syllabus.md").exists()
  first_commit = repo.head.commit.hexsha

  assert sync_syllabi(
    source_root,
    destination_root,
    config,
    ["online"],
    "Sync test",
    push=False,
  ) == []
  assert repo.head.commit.hexsha == first_commit


def test_sync_syllabi_renders_each_mode_without_cohort_targets(tmp_path: Path) -> None:
  source_root = tmp_path / "course"
  destination_root = tmp_path / "syllabi"
  source_root.mkdir()
  destination_root.mkdir()
  (source_root / "syllabus.md.j2").write_text("# {{ course_name }}\n", encoding="utf-8")
  Repo.init(destination_root)
  config = {
    "defaults": {},
    "modes": {
      "in-person": {
        "course_code": "CST334",
        "course_name": "Operating Systems",
      },
      "online": {
        "course_code": "CST334online",
        "course_name": "Operating Systems Online",
      },
    },
    "targets": {
      "fall2026": {"mode": "in-person", "cohort_slug": "fall2026"},
      "fall2026online": {"mode": "online", "cohort_slug": "fall2026online"},
    },
  }

  changed = sync_syllabi(
    source_root,
    destination_root,
    config,
    None,
    "Sync test",
    modes=["in-person", "online"],
    push=False,
  )

  assert {path.as_posix() for path in changed} == {
    "_active/CST334-syllabus.md",
    "_active/CST334online-syllabus.md",
  }
  assert "fall2026" not in (destination_root / "_active" / "CST334-syllabus.md").read_text(
    encoding="utf-8"
  )
  assert resolve_mode(config, "online")["mode"] == "online"


def test_sync_syllabi_dry_run_does_not_write(tmp_path: Path) -> None:
  source_root = tmp_path / "course"
  destination_root = tmp_path / "syllabi"
  source_root.mkdir()
  destination_root.mkdir()
  (source_root / "syllabus.md.j2").write_text("# {{ course_name }}\n", encoding="utf-8")
  Repo.init(destination_root)
  config = {
    "defaults": {},
    "targets": {"in-person": {"course_code": "CST334", "course_name": "Operating Systems"}},
  }

  changed = sync_syllabi(
    source_root,
    destination_root,
    config,
    ["in-person"],
    "Sync test",
    dry_run=True,
    push=False,
  )

  assert changed == [Path("_active/CST334-syllabus.md")]
  assert not (destination_root / "_active").exists()


def test_cohort_target_inherits_mode_and_derives_base_repository() -> None:
  config = {
    "defaults": {
      "github_org": "example-org",
      "per_student_repositories": {},
    },
    "modes": {
      "online": {
        "course_code": "CST334",
        "course_name": "Operating Systems Online",
        "staff": ["ta-one", "ta.two@example.edu"],
      },
    },
    "targets": {
      "fall2026online": {
        "mode": "online",
        "cohort_slug": "fall2026online",
        "student_list": "students.txt",
      },
    },
  }

  resolved = resolve_target(config, "fall2026online")

  assert resolved["mode"] == "online"
  assert resolved["base_repo_name"] == "CST334-fall2026online-base"
  assert resolved["base_repo_url"] == "https://github.com/example-org/CST334-fall2026online-base.git"
  assert repository_settings(resolved)["base_branch"] == "base"
  assert staff_members(resolved) == ["ta-one", "ta.two@example.edu"]


def test_student_repositories_use_normalized_email_local_parts() -> None:
  resolved = {
    "course_code": "CST334",
    "cohort_slug": "spring2026",
    "github_org": "example-org",
    "base_repo_name": "CST334-spring2026-base",
    "base_repo_url": "https://github.com/example-org/CST334-spring2026-base.git",
    "per_student_repositories": {},
  }

  students = student_repositories(resolved, ["Sogden@csumb.edu", "jane.doe+lab@csumb.edu"])

  assert [(student.slug, student.repository_name) for student in students] == [
    ("sogden", "CST334-spring2026-sogden"),
    ("jane-doe-lab", "CST334-spring2026-jane-doe-lab"),
  ]


def test_student_token_is_stable_scoped_and_normalizes_email() -> None:
  resolved = {
    "course_code": "CST334",
    "cohort_slug": "spring2026",
    "github_org": "example-org",
    "base_repo_name": "CST334-spring2026-base",
    "base_repo_url": "https://github.com/example-org/CST334-spring2026-base.git",
    "per_student_repositories": {"token_secret": "private course secret"},
  }

  token = student_token(resolved, " Sogden@CSUMB.edu ")

  assert token == student_token(resolved, "sogden@csumb.edu")
  assert token != student_token(resolved, "other@csumb.edu")
  assert len(token) == 64
  assert all(character in "0123456789abcdef" for character in token)

  other_cohort = dict(resolved, cohort_slug="fall2026")
  assert token != student_token(other_cohort, "sogden@csumb.edu")


@pytest.mark.parametrize("secret", [None, "", "CHANGE_ME", "replace-me"])
def test_student_token_requires_a_configured_secret(secret: object) -> None:
  resolved = {"per_student_repositories": {"token_secret": secret}}

  with pytest.raises(ConfigError, match="token_secret"):
    student_token_secret(resolved)


def test_student_repository_initialization_commits_root_env_file(tmp_path: Path) -> None:
  base_remote = tmp_path / "base.git"
  student_remote = tmp_path / "student.git"
  base_worktree = tmp_path / "base-worktree"
  Repo.init(base_remote, bare=True)
  Repo.init(student_remote, bare=True)

  base_repo = Repo.init(base_worktree)
  (base_worktree / "starter.txt").write_text("starter\n", encoding="utf-8")
  base_repo.git.add(A=True)
  base_repo.index.commit("Initial base")
  base_repo.git.branch("-M", "base")
  base_repo.git.push(base_remote.as_posix(), "base:base")

  _initialize_student_repository(
    base_remote.as_posix(),
    "base",
    student_remote.as_posix(),
    "test-token",
    {"targets": {"test": {}}},
    "test",
  )

  clone_root = tmp_path / "student-clone"
  student_repo = Repo.clone_from(student_remote.as_posix(), clone_root, branch="main")
  assert (clone_root / ".env").read_text(encoding="utf-8") == "STUDENT_TOKEN=test-token\n"
  assert student_repo.git.log("-1", "--format=%s") == "Add student usage token"
  student_repo.remotes.origin.fetch("base")
  assert student_repo.git.rev_parse("origin/base") == base_repo.head.commit.hexsha


def test_student_base_branch_can_be_synced_without_rewriting_main(tmp_path: Path) -> None:
  base_remote = tmp_path / "base.git"
  student_remote = tmp_path / "student.git"
  base_worktree = tmp_path / "base-worktree"
  Repo.init(base_remote, bare=True)
  Repo.init(student_remote, bare=True)

  base_repo = Repo.init(base_worktree)
  (base_worktree / "assignment.txt").write_text("first release\n", encoding="utf-8")
  base_repo.git.add(A=True)
  base_repo.index.commit("First base")
  base_repo.git.branch("-M", "base")
  base_repo.git.push(base_remote.as_posix(), "base:base")
  _initialize_student_repository(
    base_remote.as_posix(), "base", student_remote.as_posix(), "test-token", {}, "test"
  )

  student_worktree = tmp_path / "student-worktree"
  student_repo = Repo.clone_from(student_remote.as_posix(), student_worktree, branch="main")
  (student_worktree / "student.txt").write_text("my work\n", encoding="utf-8")
  student_repo.git.add(A=True)
  student_repo.index.commit("Student work")
  student_repo.git.push("origin", "main")
  student_main = student_repo.head.commit.hexsha

  (base_worktree / "assignment.txt").write_text("second release\n", encoding="utf-8")
  base_repo.git.add(A=True)
  base_repo.index.commit("Second base")
  base_repo.git.push(base_remote.as_posix(), "base:base")
  _sync_student_base_branch(base_remote.as_posix(), "base", student_remote.as_posix())

  student_repo.remotes.origin.fetch("base")
  assert student_repo.git.rev_parse("origin/base") == base_repo.head.commit.hexsha
  assert student_repo.git.rev_parse("main") == student_main


def test_student_repository_initialization_can_replace_an_existing_main_branch(tmp_path: Path) -> None:
  base_remote = tmp_path / "base.git"
  student_remote = tmp_path / "student.git"
  base_worktree = tmp_path / "base-worktree"
  Repo.init(base_remote, bare=True)
  Repo.init(student_remote, bare=True)

  base_repo = Repo.init(base_worktree)
  (base_worktree / "starter.txt").write_text("fresh base\n", encoding="utf-8")
  base_repo.git.add(A=True)
  base_repo.index.commit("Initial base")
  base_repo.git.branch("-M", "base")
  base_repo.git.push(base_remote.as_posix(), "base:base")

  _initialize_student_repository(
    base_remote.as_posix(),
    "base",
    student_remote.as_posix(),
    "old-token",
    {"targets": {"test": {}}},
    "test",
  )
  student_worktree = tmp_path / "student-worktree"
  student_repo = Repo.clone_from(student_remote.as_posix(), student_worktree, branch="main")
  (student_worktree / "student-work.txt").write_text("work\n", encoding="utf-8")
  student_repo.git.add(A=True)
  student_repo.index.commit("Student work")
  student_repo.git.push("origin", "main")

  _initialize_student_repository(
    base_remote.as_posix(),
    "base",
    student_remote.as_posix(),
    "new-token",
    {"targets": {"test": {}}},
    "test",
    force=True,
  )

  replacement_root = tmp_path / "replacement-clone"
  Repo.clone_from(student_remote.as_posix(), replacement_root, branch="main")
  assert (replacement_root / "starter.txt").read_text(encoding="utf-8") == "fresh base\n"
  assert not (replacement_root / "student-work.txt").exists()
  assert (replacement_root / ".env").read_text(encoding="utf-8") == "STUDENT_TOKEN=new-token\n"


def test_student_invitation_permission_error_includes_auth_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
  class Organization:
    login = "example-org"

  class Team:
    id = 123

  def fail_invitation(*args: object) -> None:
    raise GithubException(403, {"message": "You must be an admin"})

  monkeypatch.setattr(
    "scripts.management.student_repositories.invite_by_email",
    fail_invitation,
  )

  with pytest.raises(ConfigError, match="gh auth refresh.*admin:org"):
    _invite_email_to_team(Organization(), Team(), "student@example.edu")


def test_student_invitation_reports_when_invitation_already_exists(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  class Organization:
    pass

  class Team:
    id = 123

  def existing_invitation(*args: object) -> None:
    raise GithubException(422, {"message": "Invitee is already a member"})

  monkeypatch.setattr(
    "scripts.management.student_repositories.invite_by_email",
    existing_invitation,
  )

  assert not _invite_email_to_team(Organization(), Team(), "student@example.edu")


def test_base_index_readme_links_to_sorted_student_repositories() -> None:
  settings = {
    "course_code": "CST334",
    "cohort_slug": "per_student_test",
    "github_org": "CSUMB-SCD-assignments",
  }
  students = [
    StudentRepository("zoe@example.edu", "zoe", "CST334-per_student_test-zoe"),
    StudentRepository("amy@example.edu", "amy", "CST334-per_student_test-amy"),
  ]

  readme = base_index_readme(settings, students)

  assert "| Student | Repository |" in readme
  assert readme.index("| amy |") < readme.index("| zoe |")
  assert (
    "[GitHub repository](https://github.com/CSUMB-SCD-assignments/"
    "CST334-per_student_test-amy)"
  ) in readme


def test_student_update_script_renders_cohort_base_details(tmp_path: Path) -> None:
  (tmp_path / "update_from_base.sh.j2").write_text(
    "git fetch {{ base_repo_url }} base\n",
    encoding="utf-8",
  )
  config = {
    "defaults": {
      "github_org": "example-org",
    },
    "modes": {"in-person": {"course_code": "CST334"}},
    "targets": {"spring2026": {"mode": "in-person", "cohort_slug": "spring2026"}},
  }

  rendered = render_template(
    tmp_path,
    "update_from_base.sh.j2",
    resolve_target(config, "spring2026"),
  )

  assert rendered == "git fetch https://github.com/example-org/CST334-spring2026-base.git base\n"


def test_render_tree_preserves_executable_template_mode(tmp_path: Path) -> None:
  scripts_dir = tmp_path / "scripts"
  scripts_dir.mkdir()
  template_path = scripts_dir / "update_from_base.sh.j2"
  template_path.write_text("#!/usr/bin/env bash\necho {{ cohort_slug }}\n", encoding="utf-8")
  template_path.chmod(0o755)
  config = {
    "defaults": {"render_paths": ["scripts/update_from_base.sh.j2"]},
    "targets": {"spring2026": {"cohort_slug": "spring2026"}},
  }

  render_tree(tmp_path, config, "spring2026")

  output_path = scripts_dir / "update_from_base.sh"
  assert output_path.read_text(encoding="utf-8") == "#!/usr/bin/env bash\necho spring2026\n"
  assert output_path.stat().st_mode & 0o111


def test_render_tree_supports_recursive_render_path_globs(tmp_path: Path) -> None:
  (tmp_path / "README.md.j2").write_text("# {{ course_name }}\n", encoding="utf-8")
  lab_dir = tmp_path / "labs" / "lab1"
  lab_dir.mkdir(parents=True)
  (lab_dir / "README.md.j2").write_text("# Lab: {{ course_name }}\n", encoding="utf-8")
  config = {
    "defaults": {"render_paths": ["**/README.md.j2"]},
    "targets": {"spring2026": {"course_name": "Operating Systems"}},
  }

  rendered = render_tree(tmp_path, config, "spring2026")

  assert sorted(path.relative_to(tmp_path).as_posix() for path in rendered) == [
    "README.md",
    "labs/lab1/README.md",
  ]
  assert (lab_dir / "README.md").read_text(encoding="utf-8") == "# Lab: Operating Systems\n"


def test_student_repository_url_alias_is_common_base_url(tmp_path: Path) -> None:
  template_path = tmp_path / "README.md.j2"
  template_path.write_text("Clone {{ student_repo_url }}\n", encoding="utf-8")
  config = {
    "defaults": {"github_org": "example-org", "render_paths": ["README.md.j2"]},
    "targets": {"fall2026": {"course_code": "CST334", "cohort_slug": "fall2026"}},
  }

  render_tree(tmp_path, config, "fall2026")

  readme_path = tmp_path / "README.md"
  assert readme_path.read_text(encoding="utf-8") == (
    "Clone https://github.com/example-org/CST334-fall2026-base.git\n"
  )


def test_student_can_merge_a_new_base_release_without_rewriting_work(tmp_path: Path) -> None:
  base_remote = tmp_path / "base.git"
  base_worktree = tmp_path / "base-worktree"
  student_worktree = tmp_path / "student-worktree"
  Repo.init(base_remote, bare=True)

  base_repo = Repo.init(base_worktree)
  (base_worktree / "assignment.txt").write_text("starter\n", encoding="utf-8")
  base_repo.git.add(A=True)
  base_repo.index.commit("Initial safe base")
  base_repo.git.branch("-M", "base")
  base_repo.git.push(base_remote.as_posix(), "base:base")

  student_repo = Repo.clone_from(base_remote.as_posix(), student_worktree, branch="base")
  student_repo.git.branch("-M", "main")
  (student_worktree / "student.txt").write_text("student work\n", encoding="utf-8")
  student_repo.git.add(A=True)
  student_repo.index.commit("Student work")
  student_commit = student_repo.head.commit.hexsha

  base_repo.git.checkout("base")
  (base_worktree / "assignment.txt").write_text("updated starter\n", encoding="utf-8")
  base_repo.git.add(A=True)
  base_repo.index.commit("Safe base update")
  base_repo.git.push(base_remote.as_posix(), "base:base")
  base_commit = base_repo.head.commit.hexsha

  student_repo.create_remote("course-base", base_remote.as_posix())
  student_repo.remotes["course-base"].fetch("base")
  student_repo.git.merge("--no-edit", "course-base/base")

  assert student_repo.git.merge_base("--is-ancestor", student_commit, "HEAD") == ""
  assert student_repo.git.merge_base("--is-ancestor", base_commit, "HEAD") == ""
  assert (student_worktree / "student.txt").read_text(encoding="utf-8") == "student work\n"
  assert (student_worktree / "assignment.txt").read_text(encoding="utf-8") == "updated starter\n"
