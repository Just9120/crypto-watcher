"""Conservative CI selector; unknown paths require full validation."""

import argparse
import os
import subprocess

# These files control validation only. CI still exercises changes to them.
VALIDATION_ONLY = {
    ".github/workflows/ci.yml",
    ".github/workflows/tiered-radar-validation.yml",
    "tests/test_delivery.py",
    ".github/workflows/full-regression.yml",
    "scripts/impact.py",
    "tests/test_full_validation.py",
}


def code_required(paths: list[str]) -> bool:
    return not paths or any(
        not (path.endswith(".md") and ("/" not in path or path.startswith("docs/"))) for path in paths
    )


def deploy_required(paths: list[str]) -> bool:
    if not paths:
        return True
    return any(path not in VALIDATION_ONLY and code_required([path]) for path in paths)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    args = parser.parse_args()
    paths = subprocess.check_output(
        ["git", "diff", "--no-renames", "--name-only", args.base, args.head], text=True
    ).splitlines()
    deploy_push = os.getenv("GITHUB_EVENT_NAME") == "push" and os.getenv("GITHUB_WORKFLOW") == "Deploy"
    required = deploy_required(paths) if deploy_push else code_required(paths)
    print(f"code={'true' if required else 'false'}")


if __name__ == "__main__":
    main()
