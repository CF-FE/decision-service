"""Refresh and consume the audit scope from one trusted native Multica workspace."""

import argparse
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

PAGE_SIZE = 100


def project_uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Expected a canonical UUID")
    return value


class Project(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    name: str = Field(min_length=1, max_length=1000)

    _project_uuid = field_validator("project_id")(project_uuid)

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, name):
        if not name.strip():
            raise ValueError("Missing project name")
        return name


class Directory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    source_user_id: str
    fetched_at: StrictInt
    projects: list[Project]

    _scope_uuids = field_validator("workspace_id", "source_user_id")(project_uuid)

    @model_validator(mode="after")
    def unique_projects(self):
        if len({project.project_id for project in self.projects}) != len(self.projects):
            raise ValueError("Duplicate directory project")
        return self


def load_directory(path, workspace_id, max_age_seconds):
    try:
        snapshot = Directory.model_validate_json(path.read_bytes())
        age = datetime.now(timezone.utc) - datetime.fromtimestamp(snapshot.fetched_at, timezone.utc)
        if snapshot.workspace_id == workspace_id and timedelta(seconds=-5) <= age <= timedelta(seconds=max_age_seconds):
            return {project.project_id: project.name for project in snapshot.projects}
    except (OSError, ValueError, OverflowError):
        return None
    return None


def list_native_projects(client, workspace_id):
    projects = {}
    total = None
    offset = 0
    while True:
        response = client.get("/api/projects", params={"limit": PAGE_SIZE, "offset": offset})
        response.raise_for_status()
        page = response.json()
        items, count, more = page["projects"], page["total"], page["has_more"]
        if (not isinstance(items, list) or type(count) is not int or count < 0 or type(more) is not bool
                or len(items) != min(PAGE_SIZE, max(0, count - offset))
                or (total is not None and total != count)):
            raise ValueError("Inconsistent Multica directory page")
        total = count
        for item in items:
            if item["workspace_id"] != workspace_id:
                raise ValueError("Directory returned a different workspace")
            project = Project(project_id=item["id"], name=item["title"])
            if project.project_id in projects:
                raise ValueError("Duplicate directory project")
            projects[project.project_id] = project
        offset += len(items)
        if offset > total or more != (offset < total) or (more and not items):
            raise ValueError("Incomplete Multica directory")
        if not more:
            return projects


def refresh(origin, workspace_id, expected_user_id, credential, output, *, allow_private_http=False, transport=None):
    origin = origin.rstrip("/")
    url = urlsplit(origin)
    if (not url.hostname or url.scheme not in {"http", "https"} or url.path
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("Invalid trusted Multica origin")
    if url.scheme == "http" and not (allow_private_http and ip_address(url.hostname).is_private):
        raise ValueError("HTTP directory requires a pinned private IP")
    project_uuid(workspace_id)
    project_uuid(expected_user_id)
    if not credential or any(not 33 <= ord(char) <= 126 for char in credential):
        raise ValueError("Missing or invalid native directory credential")
    headers = {"Authorization": f"Bearer {credential}", "X-Workspace-ID": workspace_id}
    with httpx.Client(base_url=origin, headers=headers, timeout=20, follow_redirects=False,
                      trust_env=False, transport=transport) as client:
        identity = client.get("/api/me").raise_for_status().json()
        if identity["id"] != expected_user_id:
            raise ValueError("Multica directory identity did not match")
        workspace = client.get(f"/api/workspaces/{workspace_id}").raise_for_status().json()
        if workspace["id"] != workspace_id:
            raise ValueError("Multica directory workspace did not match")
        first = list_native_projects(client, workspace_id)
        second = list_native_projects(client, workspace_id)
        if first != second:
            raise ValueError("Multica directory changed during refresh")
    snapshot = Directory(workspace_id=workspace_id, source_user_id=expected_user_id,
                         fetched_at=int(datetime.now(timezone.utc).timestamp()),
                         projects=[second[key] for key in sorted(second)])
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, mode="w", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(snapshot.model_dump_json() + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o640)
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"workspace_id": workspace_id, "source_user_id": expected_user_id,
            "projects": len(snapshot.projects), "fetched_at": snapshot.fetched_at}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--expected-user-id", required=True)
    parser.add_argument("--credential-file", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--allow-private-http", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = refresh(args.origin, args.workspace_id, args.expected_user_id,
                         args.credential_file.read_text().rstrip("\r\n"), args.output,
                         allow_private_http=args.allow_private_http)
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError) as exc:
        # Response and exception details may contain private upstream data.
        parser.exit(1, f"Multica directory refresh failed ({type(exc).__name__})\n")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
