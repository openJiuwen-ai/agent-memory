"""Task management and durable checkpoints for host-authorized AutoSwarm sessions."""

import hashlib
import json
import os
import tempfile

from jiuwen_memory.api import (
    Context,
    ContinuityWrite,
    Scope,
    TaskRequest,
    ValidationError,
)
from jiuwen_memory_entry.core.api_contract import to_jsonable


class TaskContinuity:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)

    def _path(self, install, session, key):
        value = json.dumps([install.install_id, session, key], sort_keys=True)
        return self.directory / (hashlib.sha256(value.encode()).hexdigest() + ".json")

    @staticmethod
    def _read(path):
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    @staticmethod
    def _save(path, value):
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _operation(self, install, session, identity, request, execute):
        path = self._path(install, session, identity)
        record = self._read(path)
        if record is not None:
            if {k: v for k, v in record["request"].items() if k != "expected_revision"} != {
                k: v for k, v in request.items() if k != "expected_revision"
            }:
                raise ValidationError("Task operation content changed; retain the original request")
            if "result" in record:
                return record["result"]
            request = record["request"]
        else:
            self._save(path, {"request": request})
        result = to_jsonable(execute(request))
        self._save(path, {"request": request, "result": result})
        return result

    @staticmethod
    def _scope(install):
        return Scope(org=install.actor.org, space=install.project)

    def _call(self, api, security, install, operation, **fields):
        return api.continuity_task(
            self._scope(install), TaskRequest(operation, **fields), security=security,
        )

    def _get(self, api, security, install, task_id):
        return self._call(api, security, install, "get", task_id=task_id)

    @staticmethod
    def _binding(task, install, session):
        matches = []
        for item in task.get("bindings", []):
            if not item.get("active") or item.get("connector_id") != install.connector_id:
                continue
            if item.get("context_id") == session:
                matches.append(item)
        if len(matches) != 1:
            raise ValidationError("No unique active binding for this AutoSwarm conversation")
        return matches[0]["binding_id"]

    def active(self, api, security, install, session):
        result = self._call(
            api, security, install, "find", connector_id=install.connector_id,
            context_id=session,
        )
        tasks = result.get("tasks", [])
        if len(tasks) > 1:
            raise ValidationError("Multiple tasks are bound; unbind before selecting another")
        if not tasks:
            return None
        task = self._get(api, security, install, tasks[0]["task_id"])
        return task if task.get("state") == "open" else None

    def manage(self, api, security, install, session, turn, request):
        if not isinstance(request, dict):
            raise ValidationError("Task request must be an object")
        if request.get("operation") in {"get", "find"}:
            return self._manage(api, security, install, session, turn, request)
        identity = "manage-" + hashlib.sha256(
            json.dumps([turn, request], sort_keys=True).encode()
        ).hexdigest()
        result = self._operation(
            install, session, identity, request,
            lambda frozen: self._manage(api, security, install, session, turn, frozen),
        )
        if result.get("task_id"):
            task = self._get(api, security, install, result["task_id"])
            if result.get("status") == "bound":
                result = dict(result)
                background = self.recall(
                    api, security, install, session, task.get("description", ""), recover=False,
                )
                result["task_context"] = (
                    background if background and background["task_id"] == task["task_id"] else None
                )
        return result

    def _manage(self, api, security, install, session, turn, request):
        if not isinstance(request, dict):
            raise ValidationError("Task request must be an object")
        operation = request.get("operation")
        allowed = {
            "find": {"query"}, "get": {"task_id"},
            "create": {"title", "description"}, "bind": {"task_id"},
            "unbind": {"task_id"}, "close": {"task_id", "reason"},
        }
        if operation not in allowed or request.keys() - (allowed[operation] | {"operation"}):
            raise ValidationError("Unsupported task operation or arguments")
        if any(not isinstance(value, str) or len(value) > 4000 for value in request.values()):
            raise ValidationError("Task arguments must be strings of at most 4000 characters")
        if operation == "find":
            fields = {"query": request["query"]} if request.get("query", "").strip() else {
                "connector_id": install.connector_id, "context_id": session,
            }
            return self._call(api, security, install, "find", **fields)
        if operation == "get":
            return self._get(api, security, install, request.get("task_id", ""))
        intent_path = self._path(install, session, "completion")
        intent = self._read(intent_path)
        if intent and operation != "close":
            raise ValidationError("Complete the pending task checkpoint before changing bindings")
        identity = "task-" + hashlib.sha256(
            json.dumps([turn, request], sort_keys=True).encode()
        ).hexdigest()
        if operation == "create":
            if not request.get("title", "").strip() or not request.get("description", "").strip():
                raise ValidationError("Task title and description are required")
            if self.active(api, security, install, session) and not self._read(
                self._path(install, session, identity),
            ):
                raise ValidationError("Unbind the current task before creating another")
            created = self._operation(
                install, session, identity, request,
                lambda frozen: self._call(
                    api, security, install, "create", title=frozen["title"],
                    description=frozen["description"], request_id=identity,
                ),
            )
            task_id = created["task_id"]
            task = self._get(api, security, install, task_id)
            operation = "bind"
        else:
            task_id = request.get("task_id", "")
            task = self._get(api, security, install, task_id)
        if operation == "unbind":
            # A committed unbind has no active binding. Replay the frozen request
            # before checking the live binding, including a response lost after commit.
            prior = self._read(self._path(install, session, identity + "-unbind"))
            if prior:
                result = self._operation(
                    install, session, identity + "-unbind", prior["request"],
                    lambda frozen: self._call(api, security, install, "unbind", **frozen),
                )
                return {"status": "unbound", "task_id": task_id, "task": result}
        if operation == "bind":
            current = self.active(api, security, install, session)
            if current and current["task_id"] != task_id:
                raise ValidationError("Unbind the current task before binding another")
            if current:
                return {"status": "bound", "task_id": task_id, "task": current}
            fields = {"task_id": task_id, "connector_id": install.connector_id,
                      "context_id": session, "expected_revision": task["revision"],
                      "request_id": identity + "-bind"}
        else:
            binding = self._binding(task, install, session)
            if operation == "close":
                if not request.get("reason", "").strip():
                    raise ValidationError("A task completion reason is required")
                value = {"task_id": task_id, "binding_id": binding,
                         "reason": request["reason"], "turn": turn, "request_id": identity}
                if intent and intent != value and intent["turn"] == turn:
                    raise ValidationError("A different task completion is already pending")
                if intent and intent["task_id"] != task_id:
                    raise ValidationError("Another task completion is pending")
                self._save(intent_path, value)
                return {"status": "completion_pending", "task_id": task_id,
                        "message": "Final task memory will be confirmed before the task is closed."}
            fields = {"task_id": task_id, "binding_id": binding,
                      "expected_revision": task["revision"], "request_id": identity}
        result = self._operation(
            install, session, identity + "-" + operation, fields,
            lambda frozen: self._call(api, security, install, operation, **frozen),
        )
        return {"status": "bound" if operation == "bind" else "unbound",
                "task_id": task_id, "task": result}

    def recall(self, api, security, install, session, query, *, recover=True):
        if recover:
            self._recover(api, security, install, session)
        task = self.active(api, security, install, session)
        if not task:
            return None
        result = api.search(
            query, Context(self._scope(install)), security=security,
            task_id=task["task_id"], top_k=8,
        )
        return {"task_id": task["task_id"], "title": task.get("title", ""),
                "description": task.get("description", ""),
                "items": [{"content": item.content} for item in result.items]}

    def checkpoint(self, api, security, install, session, turn, prompt, answer):
        self._recover(api, security, install, session)
        task = self.active(api, security, install, session)
        if not task:
            return {"status": "unbound"}
        binding = self._binding(task, install, session)
        pending_path = self._path(install, session, "checkpoint")
        frozen = {"task_id": task["task_id"], "binding_id": binding, "turn": turn,
                  "content": f"Request: {prompt[:2000]}\nProgress: {answer[:6000]}"}
        prior = self._read(self._path(
            install, session, "checkpoint-" + turn + "-" + task["task_id"],
        ))
        if prior and prior["request"] != frozen:
            raise ValidationError("The checkpoint for this turn already has different content")
        self._save(pending_path, frozen)
        return self._recover(api, security, install, session)

    def _recover(self, api, security, install, session):
        path = self._path(install, session, "checkpoint")
        frozen = self._read(path)
        if not frozen:
            return {"status": "idle"}
        identity = "checkpoint-" + frozen["turn"] + "-" + frozen["task_id"]

        def write_checkpoint(original):
            units = api.add(
                original["content"], self._scope(install), security=security,
                continuity=ContinuityWrite(
                    original["task_id"], original["binding_id"], identity,
                ),
                system_metadata={"source_app": "autoswarm", "project": install.project},
            )
            return {"status": "committed", "unit_ids": [unit.id for unit in units]}

        result = self._operation(install, session, identity, frozen, write_checkpoint)
        intent_path = self._path(install, session, "completion")
        intent = self._read(intent_path)
        if intent and intent["turn"] == frozen["turn"] and intent["task_id"] == frozen["task_id"]:
            if not result.get("unit_ids"):
                raise ValidationError("Final task memory has no confirmed references")
            task = self._get(api, security, install, intent["task_id"])
            if task.get("state") != "closed":
                self._binding(task, install, session)
                fields = {
                    key: intent[key] for key in ("task_id", "binding_id", "reason", "request_id")
                }
                fields["expected_revision"] = task["revision"]
                result = self._operation(
                    install, session, intent["request_id"] + "-close", fields,
                    lambda original: self._call(api, security, install, "close", **original),
                )
            result = {"status": "closed", "task_id": intent["task_id"]}
            intent_path.unlink()
        path.unlink()
        return result
