"""Job facade; call only after authenticating the user and checking quotas."""
import uuid
from sandbox_manager import SandboxManager

class WorkerManager:
    def __init__(self):
        self.sandbox = SandboxManager()

    async def execute_source(self, source: str, timeout_seconds: int = 10):
        job_id = uuid.uuid4().hex
        result = await self.sandbox.run_python(job_id, source, timeout_seconds)
        return {'job_id': job_id, **result}
