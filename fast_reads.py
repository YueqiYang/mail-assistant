"""Bounded parallel reads with the caller's cancellation scope; no background writes."""
from concurrent.futures import ThreadPoolExecutor
from operation_control import current, operation_scope


def parallel_map(function, values, workers=6):
    values = list(values)
    if len(values) < 2:
        return [function(value) for value in values]
    control = current()
    def scoped(value):
        with operation_scope(control):
            return function(value)
    with ThreadPoolExecutor(max_workers=min(workers, len(values)), thread_name_prefix="assistant-read") as pool:
        return list(pool.map(scoped, values))
