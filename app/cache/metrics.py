from prometheus_client import Counter, Gauge, Histogram


cache_reads_total = Counter(
    "tile_cache_reads_total", "Resultados da leitura do cache", ("result",)
)
cache_uploads_total = Counter(
    "tile_cache_uploads_total", "Resultados da persistência de tiles", ("result",)
)
cache_pending_uploads = Gauge(
    "tile_cache_pending_uploads", "Uploads admitidos aguardando conclusão"
)
cache_pending_bytes = Gauge(
    "tile_cache_pending_bytes", "Bytes dos uploads admitidos aguardando conclusão"
)
cache_uploads_active = Gauge(
    "tile_cache_uploads_active", "Uploads em execução"
)
cache_upload_seconds = Histogram(
    "tile_cache_upload_seconds", "Duração da persistência de tiles", ("result",)
)
cache_queue_wait_seconds = Histogram(
    "tile_cache_queue_wait_seconds", "Espera por uma posição de upload"
)
cache_locks_total = Counter(
    "tile_cache_locks_total", "Resultados da aquisição e manutenção de locks", ("result",)
)
cache_lock_wait_seconds = Histogram(
    "tile_cache_lock_wait_seconds", "Espera pela aquisição de lock"
)

stac_results = Counter('tiles_stac_results', 'Resultados de quadrículas STAC', ['layer', 'outcome'])
stac_duration = Histogram('tiles_stac_seconds', 'Tempo de atendimento STAC', ['traffic'])
stac_requests = Counter('tiles_stac_requests', 'Chamadas às origens STAC', ['origin', 'traffic', 'status'])
stac_reserved = Counter('tiles_stac_reserved_bytes', 'Bytes reservados por origem', ['origin', 'traffic'])
stac_received = Counter('tiles_stac_received_bytes', 'Bytes recebidos das origens', ['origin', 'traffic'])
stac_inflight = Gauge('tiles_stac_inflight', 'Conexões STAC locais', ['origin', 'traffic'], multiprocess_mode='livesum')
stac_waits = Counter('tiles_stac_waits', 'Restrições de admissão STAC', ['origin', 'traffic', 'reason'])
stac_pauses = Histogram('tiles_stac_pause_seconds', 'Pausas impostas por origem', ['origin'],
                        buckets=(1, 30, 60, 120, 300, 900, 1800, 3600, 86400))
stac_pending = Counter('tiles_stac_deferrals', 'Quadrículas adiadas ou bloqueadas', ['reason'])
