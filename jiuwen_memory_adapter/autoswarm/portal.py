"""Portal reads use one bound space and the current installation identity."""

import json
import os
import tempfile
from pathlib import Path

from jiuwen_memory.api import (
    CAPABILITY_HOST,
    PERSONAL_OPERATOR_VIEW,
    Credentials,
    PermissionDeniedError,
    Scope,
    Surface,
    ValidationError,
    new_request_context,
)
from jiuwen_memory_entry.core.api_contract import to_jsonable
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.portal.hosting import _PortalServer, runtime_request
from jiuwen_memory_entry.portal.requests import invoke_browser_api

from .conversation import explicit_user_profile_fact
from .profile import DIMENSIONS, is_call_id


def _valid_portal_memory(payload, agent: str) -> bool:
    if not isinstance(payload, dict) or payload.keys() - {"content", "scope", "system_metadata"}:
        return False
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip() or len(content) > 12000:
        return False
    scope = payload.get("scope", {})
    if not isinstance(scope, dict) or scope.keys() - {"agent"}:
        return False
    if scope.get("agent", agent) != agent:
        return False
    metadata = payload.get("system_metadata", {})
    return isinstance(metadata, dict) and metadata.keys() <= {"project"}


def _validate_score_override(payload):
    if not isinstance(payload, dict) or payload.keys() != {"agent_id", "dimension", "score"}:
        raise ValidationError("Invalid Agent profile score override")
    if not is_call_id(payload["agent_id"]) or payload["dimension"] not in DIMENSIONS:
        raise ValidationError("Invalid Agent profile score override")
    score = payload["score"]
    if score is None:
        return
    numeric = isinstance(score, (int, float)) and not isinstance(score, bool)
    if not numeric or not 1 <= score <= 5 or round(score, 1) != score:
        raise ValidationError("Agent profile score must be between 1 and 5 with one decimal place")


class HTTPPortal(_PortalServer):
    def __init__(self, runtime, installation, storage_root):
        self.runtime = runtime
        self.installation = installation
        self.score_path = Path(storage_root) / "autoswarm-agent-profile-scores.json"
        self.score_lock = self.score_path.with_suffix(".lock")
        self.credentials = {}
        super().__init__(self.dispatch, port=0, agent_profile_enabled=True)

    def issue_launch_url(self, install, token, experience_space) -> str:
        self.credentials[install.install_id] = (install.actor, token)
        scope = Scope(org=install.actor.org, space=install.project)
        url = self.launch_url(
            {"install": install.install_id, "write_scope": scope,
             "experience_space": experience_space}, experience_bound=True,
        )
        return url.replace("/portal/#", "/portal/?hide_team_memory=1#")

    def dispatch(self, verb, payload, binding, peer):
        identity = binding.get("install") if isinstance(binding, dict) else None
        if identity not in self.credentials:
            raise PermissionDeniedError("Reopen memory management from AutoSwarm")
        current = self.installation(identity)
        if current is None:
            raise PermissionDeniedError("AutoSwarm installation is disconnected or unauthorized")
        install, token = current
        actor = self.credentials[identity][0]
        if (install.host != "autoswarm" or install.actor != actor
                or install.project != binding["write_scope"].space):
            raise PermissionDeniedError("HTTP installation binding changed")
        security = self.runtime.authenticate(Credentials(api_key=token))
        if security.auth.actor != actor:
            raise PermissionDeniedError("HTTP installation identity changed")
        if verb == "add":
            # Portal's generic add accepts human user identities. AutoSwarm's retained
            # principal is an Agent, so bind this explicit write to its project here.
            if not _valid_portal_memory(payload, actor.agent):
                raise ValidationError("Invalid AutoSwarm Portal memory")
            scope = binding["write_scope"]
            fact = explicit_user_profile_fact(payload["content"])
            if fact:
                import uuid
                from dataclasses import replace

                units = self.runtime.write_captured_user_profile(
                    fact, replace(actor, space=scope.space), security=security,
                    operation_id=uuid.uuid4().hex,
                )
            else:
                units = self.runtime.api.add(
                    payload["content"], scope, security=security,
                    system_metadata={"source_app": "portal", "project": scope.space,
                                     "message_role": "user", "infer": True},
                )
            return 200, to_jsonable(units)
        if verb == "video_resources":
            return 200, runtime_request(
                self.runtime, security.auth, verb, payload, binding["write_scope"], peer=peer,
                experience_space=binding["experience_space"],
            )
        scope = binding["write_scope"]
        target = payload.get("scope") or payload.get("selector", {}).get("scope")
        if target and (target.get("org"), target.get("space")) != (scope.org, scope.space):
            raise PermissionDeniedError("Portal record is outside its bound space")
        browser = new_request_context(
            security.auth, surface=Surface.HTTP, peer=peer,
            attributes={PERSONAL_OPERATOR_VIEW: "true", CAPABILITY_HOST: install.host},
        )
        return 200, invoke_browser_api(
            self.runtime.api, verb, payload, security=browser, write_scope=scope,
            experience_space=binding["experience_space"], configuration=self.runtime.configuration,
            task_memory_scope=scope,
            agent_profile_scores=self._agent_profile_scores,
        )

    def _agent_profile_scores(self, verb, payload, security, scope):
        if verb == "agent_profile_score_overrides":
            if payload:
                raise ValidationError("Agent profile score override read takes no fields")
            with file_lock(self.score_lock):
                data = self._read_score_overrides()
            return {"overrides": data.get(scope.space, {})}

        _validate_score_override(payload)
        score = payload["score"]

        with file_lock(self.score_lock):
            data = self._read_score_overrides()
            project = data.setdefault(scope.space, {})
            agent = project.setdefault(payload["agent_id"], {})
            if score is None:
                agent.pop(payload["dimension"], None)
                if not agent:
                    project.pop(payload["agent_id"], None)
                if not project:
                    data.pop(scope.space, None)
            else:
                agent[payload["dimension"]] = round(float(score), 1)
            self._write_score_overrides(data)
            return {"overrides": data.get(scope.space, {})}

    def _read_score_overrides(self):
        if not self.score_path.exists():
            return {}
        try:
            value = json.loads(self.score_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValidationError("Agent profile score overrides cannot be read") from error
        if (not isinstance(value, dict) or value.get("version") != 1
                or not isinstance(value.get("projects"), dict)):
            raise ValidationError("Agent profile score overrides are invalid")
        return value["projects"]

    def _write_score_overrides(self, projects):
        directory = self.score_path.parent
        directory.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix="autoswarm-agent-profile-", suffix=".tmp", dir=directory,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(
                    {"version": 1, "projects": projects}, stream, ensure_ascii=False, indent=2,
                )
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.score_path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
