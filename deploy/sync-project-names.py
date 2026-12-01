#!/usr/bin/env python3
"""Refresh Decision Service project names using an authenticated Multica CLI."""

import argparse
import json
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile
from uuid import UUID


def uuid(value):
    try:
        return str(UUID(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a project or workspace UUID") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=uuid)
    parser.add_argument("--project", required=True, action="append", type=uuid)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--multica", default="multica")
    args = parser.parse_args()
    names = {}
    try:
        for project in dict.fromkeys(args.project):
            result = subprocess.run(
                [args.multica, "--workspace-id", args.workspace, "project", "get", project, "--output", "json"],
                capture_output=True, check=True, text=True, encoding="utf-8", timeout=20,
            )
            row = json.loads(result.stdout)
            if (not isinstance(row, dict) or row.get("id") != project
                    or row.get("workspace_id") != args.workspace):
                raise ValueError("Multica returned a different project or workspace")
            name = row.get("title")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Multica project has no usable title")
            names[project] = name.strip()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(2, f"Project {project} could not be verified ({type(error).__name__}).\n")

    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent,
                            prefix=".project-names-", delete=False) as temporary:
        scratch = Path(temporary.name)
        try:
            json.dump(names, temporary, ensure_ascii=False, indent=2, sort_keys=True)
            temporary.write("\n")
            temporary.close()
            scratch.replace(args.output)
        finally:
            scratch.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
