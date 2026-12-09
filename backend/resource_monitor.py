"""Basic API-process resource snapshot (Linux)."""
import os
import resource

def get_resource_snapshot():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return {
        'pid': os.getpid(),
        'max_rss_mb': round(usage.ru_maxrss / 1024, 2),
        'user_cpu_seconds': round(usage.ru_utime, 3),
        'system_cpu_seconds': round(usage.ru_stime, 3),
    }
