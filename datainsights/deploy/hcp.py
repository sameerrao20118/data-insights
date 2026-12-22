"""
A minimal HCP Terraform (app.terraform.io) API client: just what the
one-click platform needs -- find a workspace, set a variable, queue an
apply or destroy run that applies itself, and wait for it.

Standard library only, so it runs anywhere the workflow does. Auth is an
HCP Terraform API token in TF_API_TOKEN (user or team token that can queue
runs and edit variables in the project). The token is sent only to the
HCP Terraform host and never printed.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

API = os.environ.get("TFE_ADDRESS", "https://app.terraform.io").rstrip("/") + "/api/v2"

# run statuses after which nothing more will happen
DONE_OK = {"applied", "planned_and_finished"}
DONE_BAD = {"errored", "discarded", "canceled", "force_canceled", "policy_soft_failed"}


class HcpError(RuntimeError):
    pass


class Hcp:
    def __init__(self, organization: str, token: str | None = None, *, opener=None, poll_seconds: float = 15,
                 log=print):
        self.org = organization
        self._token = token or os.environ.get("TF_API_TOKEN") or ""
        if not self._token:
            raise HcpError("TF_API_TOKEN is not set (HCP Terraform API token)")
        self._open = opener or urllib.request.urlopen
        self.poll, self.log = poll_seconds, log

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(API + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {self._token}",
                                              "Content-Type": "application/vnd.api+json"})
        try:
            with self._open(req) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise HcpError(f"{method} {path}: HTTP {exc.code} {exc.read()[:300]!r}") from None
        return json.loads(raw) if raw else {}

    def workspace(self, name: str) -> dict:
        return self._call("GET", f"/organizations/{self.org}/workspaces/{name}")["data"]

    def set_var(self, workspace_id: str, key: str, value: str) -> None:
        for v in self._call("GET", f"/workspaces/{workspace_id}/vars")["data"]:
            if v["attributes"]["key"] == key and v["attributes"]["category"] == "terraform":
                self._call("PATCH", f"/workspaces/{workspace_id}/vars/{v['id']}",
                           {"data": {"type": "vars", "id": v["id"], "attributes": {"value": value}}})
                return
        self._call("POST", f"/workspaces/{workspace_id}/vars", {"data": {"type": "vars", "attributes": {
            "key": key, "value": value, "category": "terraform", "hcl": False}}})

    def run(self, workspace_id: str, message: str, *, destroy: bool = False) -> str:
        """Queue a run that applies itself (no Confirm click) and return its id."""
        return self._call("POST", "/runs", {"data": {"type": "runs", "attributes": {
            "message": message, "is-destroy": destroy, "auto-apply": True},
            "relationships": {"workspace": {"data": {"type": "workspaces", "id": workspace_id}}}}})["data"]["id"]

    def wait(self, run_id: str, *, timeout_seconds: float = 5400) -> str:
        deadline, last = time.monotonic() + timeout_seconds, None
        while True:
            status = self._call("GET", f"/runs/{run_id}")["data"]["attributes"]["status"]
            if status != last:
                self.log(f"    run {run_id}: {status}")
                last = status
            if status in DONE_OK:
                return status
            if status in DONE_BAD:
                raise HcpError(f"run {run_id} ended {status} -- open it in HCP Terraform for the log")
            if time.monotonic() > deadline:
                raise HcpError(f"run {run_id} still {status} after {timeout_seconds}s")
            time.sleep(self.poll)

    def apply(self, workspace_name: str, message: str, *, destroy: bool = False) -> str:
        ws = self.workspace(workspace_name)
        verb = "destroy" if destroy else "apply"
        if destroy and not ws["attributes"].get("resource-count"):
            self.log(f"  {workspace_name}: nothing to destroy")
            return "empty"
        self.log(f"  {workspace_name}: {verb}")
        return self.wait(self.run(ws["id"], message, destroy=destroy))
