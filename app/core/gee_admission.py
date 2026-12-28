"""Admissão distribuída das chamadas ao Earth Engine."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache, partial
from urllib.parse import urlsplit

import httplib2
import redis
import requests

from app.caller import CallerShare, FairSlots, asked_at, current_caller
from app.core.config import REDIS_URL, logger, settings
from app.core.metrics import (
    gee_admission_rejected_total,
    gee_admission_wait_seconds,
    gee_external_active,
    gee_external_attempts_total,
    gee_restricted_events_total,
)


POLICY_KEY = 'gee:{admission}:policy'

# O Google não informa quantas chamadas simultâneas aceita de um projeto em modo restrito. O limite
# começa baixo, cai pela metade a cada recusa e sobe uma vaga a cada dez respostas aceitas por vaga.
PACE_INITIAL = 4
PACE_ACCEPTED_PER_SLOT = 10
PACE_BACKOFF_MS = 2_000
PACE_MAX_BACKOFF_MS = 60_000
PACE_LIFETIME_MS = 3_600_000
PACE_POLL_MS = 250

_ENTER_PACE = """
local function enter_pace(key, now, concurrency, wait)
    redis.call('HSET', key, 'limit', math.min(tonumber(PACE_INITIAL), concurrency), 'epoch', now,
               'ok', 0, 'streak', 0, 'until', now + wait, 'expires', now + PACE_LIFETIME_MS)
    redis.call('PEXPIRE', key, 2 * PACE_LIFETIME_MS)
end
""".replace('PACE_INITIAL', str(PACE_INITIAL)).replace('PACE_LIFETIME_MS', str(PACE_LIFETIME_MS))

_ACQUIRE = _ENTER_PACE + """
local policy = redis.call('GET', KEYS[#KEYS])
if (not policy and ARGV[9] == '1') or (policy and policy ~= ARGV[8]) then
    return {0, 1, 'policy_mismatch'}
end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local token, ttl = ARGV[1], tonumber(ARGV[2])
local concurrency, rate = tonumber(ARGV[3]), tonumber(ARGV[4])
local bg_concurrency, bg_rate = tonumber(ARGV[5]), tonumber(ARGV[6])
local background = ARGV[7] == '1'
local budgets = tonumber(ARGV[10])
local pace_key = KEYS[#KEYS-1]
local epoch, event, pace_limit = 0, '', 0
for i = 1, budgets, 5 do
    redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now)
    redis.call('ZREMRANGEBYSCORE', KEYS[i+1], '-inf', now-1000)
    redis.call('ZREMRANGEBYSCORE', KEYS[i+2], '-inf', now)
    redis.call('ZREMRANGEBYSCORE', KEYS[i+3], '-inf', now-1000)
    local pause = redis.call('PTTL', KEYS[i+4])
    local restricted = pause > 0 and redis.call('GET', KEYS[i+4]) == 'project_restricted'
    local paced = ARGV[15] == '1' and i == budgets - 4
    if pause > 0 and (background or not restricted or not paced) then
        return {0, pause, restricted and 'project_restricted' or 'cooldown'}
    end
    if paced then
        local pace = redis.call('HMGET', pace_key, 'limit', 'until', 'epoch', 'expires')
        if pace[1] and now >= tonumber(pace[4]) then
            redis.call('DEL', pace_key)
            if restricted then redis.call('DEL', KEYS[i+4]) end
            pace, event, restricted = {}, 'left', false
        end
        -- Pausa sem ritmo é a gravada por um processo da versão que parava o projeto inteiro.
        if not pace[1] and restricted then
            enter_pace(pace_key, now, concurrency, 0)
            pace, event = redis.call('HMGET', pace_key, 'limit', 'until', 'epoch'), 'entered'
        end
        if pace[1] then
            pace_limit, epoch = tonumber(pace[1]), pace[3]
            local active = redis.call('ZCARD', KEYS[i])
            if tonumber(pace[2]) > now then
                return {0, tonumber(pace[2]) - now, 'project_restricted', 0, event, pace_limit}
            end
            if background and (active >= pace_limit - 1 or redis.call('ZCARD', KEYS[i+2]) >= 1) then
                return {0, tonumber(ARGV[17]), 'project_restricted', 0, event, pace_limit}
            end
            if active >= pace_limit then
                return {0, tonumber(ARGV[16]), 'project_restricted', 0, event, pace_limit}
            end
        end
    end
    if redis.call('ZCARD', KEYS[i]) >= concurrency or
       (background and redis.call('ZCARD', KEYS[i+2]) >= bg_concurrency) then
        return {0, 50, 'concurrency', 0, event, pace_limit}
    end
    local rate_key = KEYS[i+1]
    if background and redis.call('ZCARD', KEYS[i+3]) >= bg_rate then
        rate_key = KEYS[i+3]
    elseif redis.call('ZCARD', rate_key) < rate then
        rate_key = nil
    end
    if rate_key then
        local oldest = redis.call('ZRANGE', rate_key, 0, 0, 'WITHSCORES')
        return {0, math.max(1, tonumber(oldest[2])+1000-now), 'rate', 0, event, pace_limit}
    end
end
local caller_active, caller_rate = KEYS[budgets+1], KEYS[budgets+2]
local owned = #KEYS > budgets + 2
if owned then
    redis.call('ZREMRANGEBYSCORE', caller_active, '-inf', now)
    redis.call('ZREMRANGEBYSCORE', caller_rate, '-inf', now-1000)
    if redis.call('ZCARD', caller_active) >= tonumber(ARGV[11]) and
       redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[12]) then
        return {0, 50, 'caller_share', 0, event, pace_limit}
    end
    if redis.call('ZCARD', caller_rate) >= tonumber(ARGV[13]) and
       redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[14]) then
        local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
        return {0, math.max(1, tonumber(oldest[2])+1000-now), 'caller_share', 0, event, pace_limit}
    end
    redis.call('ZADD', caller_active, now+ttl, token)
    redis.call('PEXPIRE', caller_active, ttl)
    redis.call('ZADD', caller_rate, now, token)
    redis.call('PEXPIRE', caller_rate, 1000)
end
for i = 1, budgets, 5 do
    redis.call('ZADD', KEYS[i], now+ttl, token)
    redis.call('PEXPIRE', KEYS[i], ttl)
    redis.call('ZADD', KEYS[i+1], now, token)
    redis.call('PEXPIRE', KEYS[i+1], 1000)
    if background then
        redis.call('ZADD', KEYS[i+2], now+ttl, token)
        redis.call('PEXPIRE', KEYS[i+2], ttl)
        redis.call('ZADD', KEYS[i+3], now, token)
        redis.call('PEXPIRE', KEYS[i+3], 1000)
    end
end
return {1, 0, 'admitted', epoch, event, pace_limit}
"""

_RELEASE = """
local budgets = tonumber(ARGV[2])
for i = 1, budgets, 5 do
    redis.call('ZREM', KEYS[i], ARGV[1])
    redis.call('ZREM', KEYS[i+2], ARGV[1])
end
if KEYS[budgets+1] then redis.call('ZREM', KEYS[budgets+1], ARGV[1]) end
return 1
"""

_RENEW = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local ttl = tonumber(ARGV[2])
local budgets = tonumber(ARGV[3])
for i = 1, budgets, 5 do
    local expires = redis.call('ZSCORE', KEYS[i], ARGV[1])
    if not expires or tonumber(expires) <= now then return 0 end
end
for i = 1, budgets, 5 do
    redis.call('ZADD', KEYS[i], now+ttl, ARGV[1])
    redis.call('PEXPIRE', KEYS[i], ttl)
    if redis.call('ZSCORE', KEYS[i+2], ARGV[1]) then
        redis.call('ZADD', KEYS[i+2], now+ttl, ARGV[1])
        redis.call('PEXPIRE', KEYS[i+2], ttl)
    end
end
if KEYS[budgets+1] then
    redis.call('ZADD', KEYS[budgets+1], now+ttl, ARGV[1])
    redis.call('PEXPIRE', KEYS[budgets+1], ttl)
end
return 1
"""

_REFUSED = _ENTER_PACE + """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local pause_key, pace_key = KEYS[1], KEYS[2]
local restricted, asked, pause = ARGV[1] == '1', tonumber(ARGV[2]), tonumber(ARGV[3])
local epoch, concurrency = ARGV[4], tonumber(ARGV[5])
local first, longest = tonumber(ARGV[6]), tonumber(ARGV[7])
if restricted and redis.call('PTTL', pause_key) < pause then
    redis.call('SET', pause_key, 'project_restricted', 'PX', pause)
end
local pace = redis.call('HMGET', pace_key, 'limit', 'epoch', 'streak', 'until')
if not pace[1] then
    if not restricted then
        if redis.call('PTTL', pause_key) < asked then redis.call('SET', pause_key, 'cooldown', 'PX', asked) end
        return {0, '', asked}
    end
    local wait = math.max(first, asked)
    enter_pace(pace_key, now, concurrency, wait)
    redis.call('HSET', pace_key, 'streak', 1)
    return {tonumber(redis.call('HGET', pace_key, 'limit')), 'entered', wait}
end
local limit, event, wait = tonumber(pace[1]), '', asked
if restricted then
    -- Só a etapa em que a chamada foi concedida reduz: as simultâneas contam como uma recusa.
    if pace[2] == epoch then
        local streak = tonumber(pace[3])
        wait = math.max(asked, math.min(longest, first * 2 ^ streak))
        limit, event = math.max(1, math.floor(limit / 2)), 'reduced'
        redis.call('HSET', pace_key, 'limit', limit, 'epoch', math.max(now, tonumber(epoch) + 1),
                   'ok', 0, 'streak', math.min(streak + 1, 10))
    end
    redis.call('HSET', pace_key, 'expires', now + PACE_LIFETIME_MS)
    redis.call('PEXPIRE', pace_key, 2 * PACE_LIFETIME_MS)
end
local ready = math.max(tonumber(pace[4]), now + wait)
redis.call('HSET', pace_key, 'until', ready)
return {limit, event, math.max(1, ready - now)}
""".replace('PACE_LIFETIME_MS', str(PACE_LIFETIME_MS))

_ACCEPTED = """
local pause_key, pace_key = KEYS[1], KEYS[2]
local pace = redis.call('HMGET', pace_key, 'limit', 'epoch')
if not pace[1] or pace[2] ~= ARGV[1] then return {0, ''} end
local limit = tonumber(pace[1])
redis.call('HSET', pace_key, 'streak', 0)
if redis.call('HINCRBY', pace_key, 'ok', 1) < tonumber(ARGV[3]) * limit then return {limit, ''} end
limit = limit + 1
if limit < tonumber(ARGV[2]) then
    redis.call('HSET', pace_key, 'limit', limit, 'ok', 0)
    return {limit, 'raised'}
end
redis.call('DEL', pace_key)
if redis.call('GET', pause_key) == 'project_restricted' then redis.call('DEL', pause_key) end
return {limit, 'left'}
"""


class GoogleAdmissionError(RuntimeError):
    def __init__(self, retry_after: float, reason: str = 'saturated', *, http_status=None):
        self.retry_after = _retry_after(retry_after, 1)
        self.reason = reason
        self.http_status = http_status
        self.transport_error = None
        super().__init__('Orçamento de chamadas ao Earth Engine indisponível')


@dataclass(frozen=True)
class AdmissionLimits:
    max_concurrent: int = 20
    rate_per_second: int = 50
    interactive_reserve: int = 15
    interactive_rate_reserve: int = 40
    wait_seconds: float = 8
    background_wait_seconds: float = 2
    lease_seconds: float = 60
    cooldown_seconds: float = 5
    restricted_cooldown_seconds: float = 900

    def __post_init__(self):
        for name in ('max_concurrent', 'rate_per_second', 'interactive_reserve',
                     'interactive_rate_reserve'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f'{name} deve ser inteiro')
        if not 0 <= self.interactive_reserve < self.max_concurrent:
            raise ValueError('Reserva interativa incompatível com a concorrência')
        if not 0 <= self.interactive_rate_reserve < self.rate_per_second:
            raise ValueError('Reserva interativa incompatível com a taxa')
        for name in ('wait_seconds', 'background_wait_seconds', 'lease_seconds', 'cooldown_seconds',
                     'restricted_cooldown_seconds'):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0 or (name not in ('wait_seconds', 'background_wait_seconds') and value == 0):
                raise ValueError(f'{name} inválido')


def configured_limits():
    return AdmissionLimits(**{
        field: settings.get('GEE_ADMISSION_' + field.upper(), default)
        for field, default in vars(AdmissionLimits()).items()
    })


def configured_share():
    default = CallerShare()
    return CallerShare(share=settings.get('GEE_ADMISSION_CALLER_SHARE', default.share),
                       reserve=settings.get('GEE_ADMISSION_CALLER_RESERVE', default.reserve))


def policy_signature(limits):
    values = {name: (int(value) if isinstance(value, int) and name in
              ('max_concurrent', 'rate_per_second', 'interactive_reserve', 'interactive_rate_reserve')
              else float(value)) for name, value in vars(limits).items()}
    encoded = json.dumps(['gee-admission-v1', values], sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def provision_policy(client, limits):
    signature = policy_signature(limits)
    if not client.set(POLICY_KEY, signature, nx=True) and client.get(POLICY_KEY) not in (signature, signature.encode()):
        raise GoogleAdmissionError(1, 'policy_mismatch')
    return signature


def _retry_after(value, fallback: float) -> float:
    if value is not None:
        try:
            seconds = float(value)
        except (ValueError, TypeError):
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                seconds = max(0, (date - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                seconds = fallback
        if math.isfinite(seconds) and seconds >= 0:
            return max(.001, seconds)
    return fallback


def _pace_key(keys):
    return keys[-1].removesuffix('pause') + 'pace'


def _labels(operation, background, own_quota=False):
    # `own` separa o que sai pela conta de quem paga do que consome a cota da instituição.
    return {
        'operation': operation if operation in {'download', 'map', 'compute', 'sdk'} else 'other',
        'traffic': 'own' if own_quota else 'background' if background else 'interactive',
    }


class RefusalLog:
    """Soma as recusas por motivo e registra no máximo uma linha por minuto."""

    def __init__(self, timer=threading.Timer):
        self._timer = timer
        self._counts = Counter()
        self._lock = threading.Lock()

    def add(self, reason):
        with self._lock:
            scheduled = bool(self._counts)
            self._counts[reason] += 1
        if not scheduled:
            timer = self._timer(60, self._flush)
            timer.daemon = True
            timer.start()

    def _flush(self):
        with self._lock:
            counts, self._counts = self._counts, Counter()
        logger.warning('Chamadas ao Earth Engine recusadas antes do envio: {}',
                       ' '.join(f'{name}={total}' for name, total in sorted(counts.items())))


_refusals = RefusalLog()


def _refuse(labels, reason):
    gee_admission_rejected_total.labels(**labels, reason=reason).inc()
    _refusals.add(reason)


_PACE_MESSAGES = {
    'entered': 'Projeto {} do Earth Engine em modo restrito; ritmo reduzido a {} chamadas simultâneas',
    'reduced': 'Projeto {} do Earth Engine recusou de novo; limite reduzido a {} chamadas simultâneas',
    'raised': 'Projeto {} do Earth Engine aceitou as chamadas; limite elevado a {} simultâneas',
    'left': 'Projeto {} do Earth Engine voltou ao ritmo normal',
}


def _observe_pace(pause_key, event, limit):
    event = event.decode('ascii') if isinstance(event, bytes) else event
    if not event:
        return
    gee_restricted_events_total.labels(event=event).inc()
    project = pause_key.split(':')[-2][:12]
    log = logger.warning if event in ('entered', 'reduced') else logger.info
    log(_PACE_MESSAGES[event], project, limit)


class RedisAdmission:
    def __init__(self, redis_client, limits: AdmissionLimits, *, require_policy=False,
                 share: CallerShare = CallerShare()):
        self.require_policy = require_policy
        self.redis = redis_client
        self.limits = limits
        self.share = share
        if share.reserve >= limits.max_concurrent:
            logger.warning('GEE_ADMISSION_CALLER_RESERVE ({}) cobre todas as {} vagas: cada pessoa fica limitada '
                           'a {} imagens simultâneas mesmo com o serviço livre',
                           share.reserve, limits.max_concurrent, share.share)
        self._pending = FairSlots(32, share)
        self._own_pending = FairSlots(32, share)
        # A espera por um projeto restrito é longa e não pode ocupar a fila das chamadas aos demais.
        self._paced_pending = FairSlots(32, share)

    def _wait_seconds(self, background):
        if background:
            return min(self.limits.background_wait_seconds, self.limits.wait_seconds)
        return self.limits.wait_seconds

    def _keys(self, project, own_quota=False):
        # O teto comum inclui chamadas sem projeto comprovado e evita somar sua cota à de REST.
        # Quem paga com o próprio projeto fica fora dele, para não atrasar a plataforma.
        if own_quota and not project:
            raise ValueError('own_quota exige o projeto')
        budgets = [] if own_quota else ['shared']
        if project:
            budgets.append(hashlib.sha256(str(project).encode()).hexdigest())
        return [f'gee:{{admission}}:{budget}:{suffix}' for budget in budgets
                for suffix in ('active', 'rate', 'active_bg', 'rate_bg', 'pause')]

    def _caller_keys(self, caller):
        return [f'gee:{{admission}}:caller:{caller}:{suffix}' for suffix in ('active', 'rate')] if caller else []

    @staticmethod
    def _is_paced(result):
        return result[2] in ('project_restricted', b'project_restricted')

    def _wait_apart(self, result, pending, caller):
        """Passa para a fila à parte quem vai esperar por um projeto restrito."""
        if pending is self._paced_pending or not self._is_paced(result):
            return pending
        if not self._paced_pending.acquire(caller):
            raise GoogleAdmissionError(1, 'project_restricted')
        pending.release(caller)
        return self._paced_pending

    def _waiter(self, project, caller, own_quota):
        """Quem ocupa a vaga de espera: na cota própria, o projeto, para um só não encher a fila dos demais."""
        if own_quota and not project:
            raise ValueError('own_quota exige o projeto')
        return hashlib.sha256(str(project).encode()).hexdigest() if own_quota else caller

    def acquire(self, *, project=None, operation='download', background=False, own_quota=False):
        caller = None if background or own_quota else current_caller()
        waiter = self._waiter(project, caller, own_quota)
        pending = self._own_pending if own_quota else self._pending
        keys = self._keys(project, own_quota)
        token = uuid.uuid4().hex
        labels = _labels(operation, background, own_quota)
        if not pending.acquire(waiter):
            _refuse(labels, 'local_queue')
            raise GoogleAdmissionError(1, 'local_queue')
        started = time.monotonic()
        deadline = _startup_deadline.get()
        if deadline is None or not _startup_wait.get():
            deadline = started + self._wait_seconds(background)
        # Quem monta mapas espera em fila dentro do processo: contar daqui somaria a espera de todos.
        asked = asked_at.get()
        paced_deadline = deadline if asked is None else min(deadline, asked + self._wait_seconds(background))
        try:
            while True:
                startup_remaining_seconds()
                result = self._attempt(keys, token, labels, background, caller)
                if isinstance(result, GoogleLease):
                    return result
                # A pausa da cota própria responde na hora: esperá-la prenderia o executor de quem explora.
                until = paced_deadline if self._is_paced(result) else deadline
                delay = self._delay(result, until, wait_pause=not own_quota)
                pending = self._wait_apart(result, pending, waiter)
                time.sleep(delay)
        except GoogleAdmissionError as exc:
            _refuse(labels, exc.reason)
            raise
        finally:
            pending.release(waiter)
            gee_admission_wait_seconds.labels(**labels).observe(time.monotonic() - started)

    def _attempt(self, keys, token, labels, background, caller=None):
        limits, share = self.limits, self.share
        caller_keys = self._caller_keys(caller if share.reserve else None)
        # A taxa segue a proporção das vagas: respostas rápidas ocupam poucas vagas e muita taxa.
        rate_share = math.ceil(limits.rate_per_second * share.share / limits.max_concurrent)
        rate_reserve = math.ceil(limits.rate_per_second * share.reserve / limits.max_concurrent)
        paced = not keys[-1].endswith(':shared:pause')
        try:
            result = self.redis.eval(
                _ACQUIRE, len(keys) + len(caller_keys) + 2, *keys, *caller_keys, _pace_key(keys), POLICY_KEY, token, math.ceil(limits.lease_seconds * 1000),
                limits.max_concurrent, limits.rate_per_second,
                limits.max_concurrent - limits.interactive_reserve,
                limits.rate_per_second - limits.interactive_rate_reserve, int(background), policy_signature(limits), int(self.require_policy),
                len(keys), share.share, limits.max_concurrent - share.reserve,
                rate_share, limits.rate_per_second - rate_reserve, int(paced), PACE_POLL_MS,
                math.ceil(limits.restricted_cooldown_seconds * 1000),
            )
        except redis.RedisError as exc:
            raise GoogleAdmissionError(1, 'coordinator_unavailable') from exc
        if len(result) > 3:
            _observe_pace(keys[-1], result[4], result[5])
        return GoogleLease(self, keys, token, labels, caller_keys[:1], result[3]) if result[0] else result

    @staticmethod
    def _delay(result, deadline, *, wait_pause=True):
        _, delay_ms, reason = result[:3]
        if reason in ('policy_mismatch', b'policy_mismatch'):
            raise GoogleAdmissionError(1, 'policy_mismatch')
        remaining = deadline - time.monotonic()
        delay = max(.001, delay_ms / 1000)
        if isinstance(reason, bytes):
            reason = reason.decode('ascii')
        paused = reason in ('cooldown', 'project_restricted')
        if remaining <= 0 or delay > remaining or (paused and not wait_pause):
            raise GoogleAdmissionError(delay, reason)
        return min(delay, .05, remaining) if reason in ('concurrency', 'caller_share') else min(delay, remaining)

    async def acquire_async(self, *, project=None, operation='download', background=False, own_quota=False):
        caller = None if background or own_quota else current_caller()
        waiter = self._waiter(project, caller, own_quota)
        labels = _labels(operation, background, own_quota)
        pending = self._own_pending if own_quota else self._pending
        if not pending.acquire(waiter):
            _refuse(labels, 'local_queue')
            raise GoogleAdmissionError(1, 'local_queue')
        started = time.monotonic()
        deadline = started + self._wait_seconds(background)
        keys, token = self._keys(project, own_quota), uuid.uuid4().hex
        try:
            while True:
                result = await _finish_thread(self._attempt, keys, token, labels, background, caller)
                if isinstance(result, GoogleLease):
                    return result
                delay = self._delay(result, deadline, wait_pause=not own_quota)
                pending = self._wait_apart(result, pending, waiter)
                await asyncio.sleep(delay)
        except GoogleAdmissionError as exc:
            _refuse(labels, exc.reason)
            raise
        finally:
            pending.release(waiter)
            gee_admission_wait_seconds.labels(**labels).observe(time.monotonic() - started)


class GoogleLease:
    def __init__(self, controller, keys, token, labels, caller_keys=(), epoch=0):
        self.controller = controller
        self.keys = keys
        self.caller_keys = list(caller_keys)
        self.token = token
        self.labels = labels
        self.epoch = epoch
        self.status = 'ok'
        self.retry_after = 0
        self._released = False
        self._release_lock = threading.Lock()
        self._stop = threading.Event()
        gee_external_active.labels(**labels).inc()
        self._heartbeat = threading.Thread(target=self._renew, daemon=True, name='gee-admission-lease')
        self._heartbeat.start()

    def _renew(self):
        interval = self.controller.limits.lease_seconds / 3
        while not self._stop.wait(interval):
            try:
                renewed = self.controller.redis.eval(
                    _RENEW, len(self.keys) + len(self.caller_keys), *self.keys, *self.caller_keys, self.token,
                    math.ceil(self.controller.limits.lease_seconds * 1000), len(self.keys),
                )
                if not renewed:
                    logger.error('Concessão de chamada ao Earth Engine expirada durante execução')
                    return
            except redis.RedisError:
                logger.warning('Renovação de concessão ao Earth Engine indisponível')

    def response(self, status: int, retry_after=None, *, content=None):
        self.status = '429' if status == 429 else f'{status // 100}xx'
        failure = _sdk_failure.get()
        if failure is not None and status >= 400:
            failure['http_status'] = status
        if status == 429:
            restricted = self._restricted(content)
            limits = self.controller.limits
            identified = not self.keys[-1].endswith(':shared:pause')
            paced = restricted and identified
            delay = _retry_after(retry_after, 0 if paced else limits.cooldown_seconds)
            pause = max(delay, limits.restricted_cooldown_seconds)
            try:
                limit, event, wait_ms = self.controller.redis.eval(
                    _REFUSED, 2, self.keys[-1], _pace_key(self.keys), int(paced), math.ceil(delay * 1000),
                    math.ceil(pause * 1000), self.epoch, limits.max_concurrent,
                    PACE_BACKOFF_MS, PACE_MAX_BACKOFF_MS)
                _observe_pace(self.keys[-1], event, limit)
                delay = max(delay, wait_ms / 1000)
                unavailable = None
            except redis.RedisError as exc:
                unavailable = exc
                if paced:
                    delay = max(delay, PACE_BACKOFF_MS / 1000)
            if paced and self.labels['traffic'] == 'background':
                delay = pause
            self.retry_after = delay
            if failure is not None:
                failure['retry_until'] = time.monotonic() + delay
            if unavailable:
                raise GoogleAdmissionError(delay, 'coordinator_unavailable', http_status=status) from unavailable
            if restricted:
                raise GoogleAdmissionError(delay, 'project_restricted', http_status=status)
        elif self.epoch and status < 500:
            try:
                limit, event = self.controller.redis.eval(
                    _ACCEPTED, 2, self.keys[-1], _pace_key(self.keys), self.epoch,
                    self.controller.limits.max_concurrent, PACE_ACCEPTED_PER_SLOT)
                _observe_pace(self.keys[-1], event, limit)
            except redis.RedisError:
                logger.warning('Contagem de respostas do projeto restrito indisponível')

    @staticmethod
    def _restricted(content):
        if not isinstance(content, (bytes, str)) or len(content) > 16384:
            return False
        try:
            message = json.loads(content).get('error', {}).get('message', '')
        except (ValueError, AttributeError, TypeError):
            return False
        return isinstance(message, str) and 'project is in restricted mode' in message.lower()

    async def aresponse(self, status: int, retry_after=None, *, content=None):
        await _finish_thread(self.response, status, retry_after, content=content)

    def release(self):
        with self._release_lock:
            if self._released:
                return
            self._released = True
            self._stop.set()
            try:
                self.controller.redis.eval(
                    _RELEASE, len(self.keys) + len(self.caller_keys), *self.keys, *self.caller_keys,
                    self.token, len(self.keys))
            except redis.RedisError:
                logger.warning('Liberação de concessão ao Earth Engine pendente de expiração')
            finally:
                gee_external_active.labels(**self.labels).dec()
                gee_external_attempts_total.labels(**self.labels, status=self.status).inc()


def get_admission_controller():
    return _controller_for_process(os.getpid())


@lru_cache(maxsize=1)
def _controller_for_process(pid):
    limits = configured_limits()
    client = redis.Redis.from_url(
        REDIS_URL, decode_responses=True, socket_connect_timeout=.25,
        socket_timeout=.25, retry_on_timeout=False,
    )
    return RedisAdmission(client, limits, share=configured_share())


async def _finish_thread(function, *args, **kwargs):
    # Cancelar a espera não interrompe a thread nem desfaz uma concessão já adquirida no Redis.
    task = asyncio.get_running_loop().run_in_executor(
        _redis_executor_for_process(os.getpid()), partial(function, *args, **kwargs),
    )
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        if isinstance(result, GoogleLease):
            await _finish_thread(result.release)
        raise asyncio.CancelledError
    return result


@contextmanager
def google_request(*, project=None, operation='download', background=False, own_quota=False):
    lease = get_admission_controller().acquire(
        project=project, operation=operation, background=background, own_quota=own_quota,
    )
    try:
        yield lease
    except BaseException:
        if lease.status in {'ok', '2xx'}:
            lease.status = 'error'
        raise
    finally:
        lease.release()


@asynccontextmanager
async def async_google_request(*, project=None, operation='download', background=False, own_quota=False):
    lease = await get_admission_controller().acquire_async(
        project=project, operation=operation, background=background, own_quota=own_quota,
    )
    try:
        yield lease
    except BaseException as exc:
        if lease.status in {'ok', '2xx'}:
            lease.status = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'error'
        raise
    finally:
        await _finish_thread(lease.release)


def call_gee(function, *args, project=None, operation='map', background=False, **kwargs):
    if _sdk_transport_installed:
        token = _sdk_operation.set((operation, background))
        failure = {}
        failure_token = _sdk_failure.set(failure)
        try:
            return function(*args, **kwargs)
        except GoogleAdmissionError as exc:
            exc.transport_error = exc.transport_error or failure.get('transport_error')
            if failure.get('http_status'):
                exc.http_status = exc.http_status or failure['http_status']
                exc.retry_after = max(exc.retry_after, failure.get('retry_until', 0) - time.monotonic())
            raise
        finally:
            _sdk_failure.reset(failure_token)
            _sdk_operation.reset(token)
    with google_request(project=project, operation=operation, background=background):
        return function(*args, **kwargs)


_startup_deadline = ContextVar('gee_startup_deadline', default=None)
_startup_wait = ContextVar('gee_startup_wait', default=True)


def startup_remaining_seconds():
    deadline = _startup_deadline.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GoogleAdmissionError(1, 'startup_timeout')
    return remaining


@contextmanager
def gee_startup(*, interactive=False):
    """Limita a conexão ao Earth Engine. A interativa atende quem já espera por uma resposta."""
    timeout = float(settings.get('GEE_STARTUP_TIMEOUT_SECONDS', 120))
    if interactive:
        timeout = min(timeout, 30)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('GEE_STARTUP_TIMEOUT_SECONDS deve ser positivo e finito')
    deadline_token = _startup_deadline.set(time.monotonic() + timeout)
    wait_token = _startup_wait.set(not interactive)
    operation_token = _sdk_operation.set(('sdk', not interactive))
    try:
        yield
    finally:
        _sdk_operation.reset(operation_token)
        _startup_wait.reset(wait_token)
        _startup_deadline.reset(deadline_token)


_sdk_transport_installed = False
_sdk_operation = ContextVar('gee_operation', default=('sdk', False))
_sdk_failure = ContextVar('gee_sdk_failure', default=None)
_EE_HOSTS = {'earthengine.googleapis.com', 'earthengine-highvolume.googleapis.com',
             'earthengine.google.com'}


@lru_cache(maxsize=1)
def _redis_executor_for_process(pid):
    return ThreadPoolExecutor(max_workers=8, thread_name_prefix='gee-admission')


def project_from_url(url):
    parsed = urlsplit(url)
    if parsed.hostname not in _EE_HOSTS:
        return None
    parts = parsed.path.split('/')
    for index, part in enumerate(parts[:-1]):
        if part == 'projects' and parts[index + 1]:
            return parts[index + 1]
    return None


class GoogleAdmissionTransport(httplib2.Http):
    def __init__(self):
        timeout = float(settings.get('GEE_HTTP_TIMEOUT_SECONDS', 60))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('GEE_HTTP_TIMEOUT_SECONDS deve ser positivo e finito')
        super().__init__(timeout=timeout)

    def request(self, uri, method='GET', body=None, headers=None,
                redirections=httplib2.DEFAULT_MAX_REDIRECTS, connection_type=None, **kwargs):
        if urlsplit(uri).hostname not in _EE_HOSTS:
            return self._request_once(uri, method, body, headers, **kwargs)
        project = next((value for key, value in (headers or {}).items()
                        if key.lower() == 'x-goog-user-project'), None) or project_from_url(uri)
        operation, background = _sdk_operation.get()
        with google_request(project=project, operation=operation, background=background) as lease:
            try:
                response, content = self._request_once(uri, method, body, headers, **kwargs)
            except (OSError, httplib2.ServerNotFoundError) as exc:
                failure = _sdk_failure.get()
                if failure is not None:
                    failure['transport_error'] = type(exc).__name__
                raise
            lease.response(response.status, response.get('retry-after'), content=content)
            return response, content

    def _request_once(self, uri, method, body, headers, **kwargs):
        # A admissão deve observar cada envio; retries e redirects do transporte não são permitidos.
        remaining = startup_remaining_seconds()
        timeout = min(self.timeout, remaining) if remaining is not None else self.timeout
        with requests.Session() as session:
            adapter = requests.adapters.HTTPAdapter(max_retries=0)
            session.mount('http://', adapter)
            session.mount('https://', adapter)
            try:
                with session.request(method, uri, data=body, headers=headers, timeout=timeout,
                                     allow_redirects=False, **kwargs) as response:
                    response_headers = dict(response.headers)
                    response_headers['status'] = response.status_code
                    return httplib2.Response(response_headers), response.content
            except requests.exceptions.Timeout as exc:
                raise TimeoutError('Prazo HTTP do Earth Engine excedido') from exc
            except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
                raise ConnectionError('Falha de conexão ao Earth Engine') from exc


def skip_deprecated_assets_lookup():
    """Dispensa a busca da lista de coleções descontinuadas em ee.Initialize.

    A earthengine-api 0.1.406 a baixa de storage.googleapis.com com urlopen sem prazo: quando o
    endereço aceita a conexão e não responde, a partida do worker nunca termina. A lista só alimenta
    avisos de depuração. Pode sair quando a biblioteca limitar o tempo dessa leitura. ee.Reset desfaz
    o efeito, por isso a chamada antecede cada ee.Initialize.
    """
    import ee

    ee.deprecation.deprecated_assets = {}


def initialize_gee_transport(credentials):
    import ee

    global _sdk_transport_installed
    project = (settings.get('GEE_CLOUD_PROJECT') or getattr(credentials, 'quota_project_id', None)
               or getattr(credentials, 'project_id', None))
    skip_deprecated_assets_lookup()
    ee.Initialize(credentials, project=project, http_transport=GoogleAdmissionTransport())
    _sdk_transport_installed = True
