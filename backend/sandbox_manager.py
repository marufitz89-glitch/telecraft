"""HTTPS client for a separately deployed BotHive sandbox worker."""
import os
import httpx

class SandboxError(RuntimeError):
    pass

class SandboxManager:
    def __init__(self):
        self.url = os.getenv('WORKER_API_URL', '').rstrip('/')
        self.secret = os.getenv('WORKER_SHARED_SECRET', '')
        self.timeout = float(os.getenv('WORKER_REQUEST_TIMEOUT', '40'))

    async def run_python(self, job_id: str, source: str, timeout_seconds: int = 10):
        if not self.url or not self.secret:
            raise SandboxError('Sandbox worker is not configured.')
        if not source or len(source.encode('utf-8')) > 65536:
            raise SandboxError('Source is empty or exceeds 64 KiB.')
        if not 1 <= timeout_seconds <= 30:
            raise SandboxError('Timeout must be between 1 and 30 seconds.')
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    self.url + '/internal/run',
                    json={'job_id': job_id, 'source': source, 'timeout_seconds': timeout_seconds},
                    headers={'X-Worker-Secret': self.secret},
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as exc:
            raise SandboxError('Sandbox worker request failed.') from exc
