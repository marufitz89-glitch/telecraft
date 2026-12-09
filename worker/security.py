import os
from pydantic import BaseModel, Field, field_validator

MAX_SOURCE_BYTES = int(os.getenv('MAX_SOURCE_BYTES', '65536'))
MAX_TIMEOUT_SECONDS = int(os.getenv('MAX_TIMEOUT_SECONDS', '30'))

class RunRequest(BaseModel):
    job_id: str = Field(min_length=8, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')
    source: str = Field(min_length=1)
    timeout_seconds: int = Field(default=10, ge=1, le=MAX_TIMEOUT_SECONDS)

    @field_validator('source')
    @classmethod
    def validate_source(cls, value):
        if len(value.encode('utf-8')) > MAX_SOURCE_BYTES or '\x00' in value:
            raise ValueError('Invalid or oversized source.')
        return value

def docker_security_options():
    return {
        'mem_limit': os.getenv('SANDBOX_MEMORY_LIMIT', '128m'),
        'nano_cpus': int(os.getenv('SANDBOX_NANO_CPUS', '500000000')),
        'pids_limit': 64,
        'read_only': True,
        'network_mode': 'none',
        'cap_drop': ['ALL'],
        'security_opt': ['no-new-privileges:true'],
        'user': '10001:10001',
        'tmpfs': {'/tmp': 'rw,noexec,nosuid,size=16m'},
    }
