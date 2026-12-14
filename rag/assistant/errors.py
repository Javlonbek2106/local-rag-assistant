"""A request the orchestrator refuses before it has an answer to give. `status` is the HTTP status of the API."""


class AssistantError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status
