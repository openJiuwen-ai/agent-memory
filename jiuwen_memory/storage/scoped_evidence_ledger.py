"""Schema-injected scoped CAS operations; compare the original bytes on every retry."""

from jiuwen_memory.common.errors import ConflictError, ValidationError


class ScopedEvidenceLedger:
    def __init__(self, kv, *, dumps, loads, ledger_key):
        if not kv.supports_compare_and_swap():
            raise ValidationError("audio evidence requires atomic KV compare_and_swap")
        self.kv, self.dumps, self.loads, self.ledger_key = kv, dumps, loads, ledger_key

    def get(self, scope, key):
        return self.loads(self.kv.get(scope, key), scope)

    def create(self, scope, key, value):
        if not self.kv.compare_and_swap(scope, key, None, self.dumps(value, scope)):
            if self.get(scope, key) != value:
                raise ConflictError("evidence", key, "existing record differs")
        return value

    def mutate_key(self, scope, key, change):
        for _ in range(32):
            expected = self.kv.get(scope, key)
            value = self.loads(expected, scope)
            change(value)
            if self.kv.compare_and_swap(scope, key, expected, self.dumps(value, scope)):
                return value
        raise ConflictError("evidence ledger", key, "conditional update contention")

    def mutate(self, scope, payload_id, change):
        return self.mutate_key(scope, self.ledger_key(payload_id), change)
