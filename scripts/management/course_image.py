"""Build a course-image wrapper that can clone one safe cohort base."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .console import success
from .course_config import ConfigError


def course_image_settings(resolved: dict[str, Any]) -> dict[str, str] | None:
  """Validate optional course-image configuration for a resolved target."""
  raw = resolved.get("course_image")
  if raw is None:
    return None
  if not isinstance(raw, dict):
    raise ConfigError("course_image must be a mapping")
  if raw.get("enabled", True) is False:
    return None

  required = ("base_image", "repository")
  missing = [name for name in required if not isinstance(raw.get(name), str) or not raw[name].strip()]
  if missing:
    raise ConfigError("course_image requires: " + ", ".join(missing))
  tag = raw.get("tag", resolved.get("cohort_slug"))
  if not isinstance(tag, str) or not tag.strip():
    raise ConfigError("course_image.tag must be a non-empty string")
  platforms = raw.get("platforms", "linux/amd64,linux/arm64")
  if not isinstance(platforms, str) or not platforms.strip():
    raise ConfigError("course_image.platforms must be a non-empty string")
  return {
    "base_image": raw["base_image"].strip(),
    "repository": raw["repository"].strip(),
    "tag": tag.strip(),
    "platforms": platforms.strip(),
  }


def _run(command: list[str], *, cwd: Path | None = None) -> None:
  try:
    subprocess.run(command, cwd=cwd, check=True)
  except FileNotFoundError as exc:
    raise ConfigError(f"Required command not found: {command[0]}") from exc
  except subprocess.CalledProcessError as exc:
    raise ConfigError(f"Command failed ({exc.returncode}): {' '.join(command)}") from exc


def publish_course_image(
  source_root: Path,
  resolved: dict[str, Any],
  base_repo: Any,
  branch: str,
) -> str:
  """Create a read-only deploy key and publish the wrapper image.

  The private key exists only in the temporary build context and the resulting
  image. Anyone able to pull that image can read the cohort base.
  """
  settings = course_image_settings(resolved)
  if settings is None:
    raise ConfigError("course_image is not configured for this target")
  addon_root = source_root / "docker" / "course-access"
  if not (addon_root / "Dockerfile").is_file() or not (addon_root / "get-course-repo").is_file():
    raise ConfigError("Course-image add-on files are missing from docker/course-access")

  image = f"{settings['repository']}:{settings['tag']}"
  key_title = f"course-image:{resolved['target']}:{settings['tag']}"
  with tempfile.TemporaryDirectory(prefix="course-image-") as raw_tempdir:
    context = Path(raw_tempdir)
    private_key = context / "deploy_key"
    _run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private_key)])
    public_key = private_key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    deploy_key = base_repo.create_key(key_title, public_key, read_only=True)
    try:
      shutil.copy2(addon_root / "Dockerfile", context / "Dockerfile")
      shutil.copy2(addon_root / "get-course-repo", context / "get-course-repo")
      _run([
        "docker", "buildx", "build",
        "--platform", settings["platforms"],
        "--build-arg", f"BASE_IMAGE={settings['base_image']}",
        "--build-arg", f"COURSE_REPO_SSH_URL=git@github.com:{resolved['github_org']}/{resolved['base_repo_name']}.git",
        "--build-arg", f"COURSE_REPO_NAME={resolved['base_repo_name']}",
        "--build-arg", f"COURSE_REPO_BRANCH={branch}",
        "--tag", image,
        "--push",
        str(context),
      ])
    except Exception:
      deploy_key.delete()
      raise

  # Superseded keys remain usable credentials. Prune only keys this feature
  # owns, and only after the replacement image successfully reaches the registry.
  for old_key in base_repo.get_keys():
    if old_key.id != deploy_key.id and str(old_key.title).startswith(f"course-image:{resolved['target']}:"):
      old_key.delete()
  success(f"Published course image {image}")
  return image
