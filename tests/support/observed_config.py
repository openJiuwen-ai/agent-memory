"""Configuration wrapper that retains the first public assembly context."""

from jiuwen_memory.config import AssemblyContext, Config


class ObservedConfig(Config):
    def __init__(self, data):
        super().__init__(data)
        self.context_value: AssemblyContext | None = None

    def context(self, known_top_names: set[str] | None = None) -> AssemblyContext:
        context = super().context(known_top_names=known_top_names)
        if self.context_value is None:
            self.context_value = context
        return context
