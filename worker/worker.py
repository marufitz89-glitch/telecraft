"""Private worker. Run only on a dedicated isolated Docker host."""
import hmac, os, time
import docker
from docker.errors import DockerException, ImageNotFound
from fastapi import FastAPI, Header, HTTPException
from security import RunRequest, docker_security_options

SECRET = os.getenv('WORKER_SHARED_SECRET', '')
IMAGE = os.getenv('SANDBOX_IMAGE', 'bothive-python-sandbox:3.12')
MAX_JOBS = int(os.getenv('MAX_CONCURRENT_JOBS', '2'))
app = FastAPI(title='BotHive Worker', docs_url=None, redoc_url=None)
docker_client = docker.from_env()
active = 0

@app.get('/health')
def health():
    return {'status': 'ok'}

@app.post('/internal/run')
def run(req: RunRequest, x_worker_secret: str | None = Header(default=None)):
    global active
    if not SECRET or not x_worker_secret or not hmac.compare_digest(SECRET, x_worker_secret):
        raise HTTPException(401, 'Unauthorized')
    if active >= MAX_JOBS:
        raise HTTPException(429, 'Worker busy')
    active += 1
    container = None
    started = time.monotonic()
    try:
        try:
            docker_client.images.get(IMAGE)
        except ImageNotFound:
            raise HTTPException(503, 'Sandbox image is not installed')
        container = docker_client.containers.create(
            IMAGE,
            command=['python', '-I', '-c', req.source],
            detach=True,
            labels={'app': 'bothive-sandbox', 'job_id': req.job_id},
            **docker_security_options(),
        )
        container.start()
        try:
            result = container.wait(timeout=req.timeout_seconds)
            exit_code = result.get('StatusCode', 1)
            state = 'completed' if exit_code == 0 else 'failed'
        except Exception:
            container.kill()
            exit_code, state = None, 'timeout'
        output = container.logs(stdout=True, stderr=True).decode('utf-8', 'replace')[-12000:]
        return {'job_id': req.job_id, 'status': state, 'exit_code': exit_code,
                'output': output, 'duration_seconds': round(time.monotonic()-started, 3)}
    except HTTPException:
        raise
    except DockerException as exc:
        raise HTTPException(502, f'Container runtime error: {str(exc)[:200]}')
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except DockerException:
                pass
        active = max(0, active - 1)
