import json
import math
import os
import random
import uuid

from redis.exceptions import RedisError

from app.cache.metrics import stac_inflight, stac_pauses, stac_reserved, stac_waits

from .errors import Deferred, Unavailable

MIB = 1024 * 1024
LIMITS = {
    'earth': (30, 2, 1),
    'aws': (120, 3, 6),
    'microsoft': (60, 2, 4),
    'cdse': (20, 2, 3),
}

_SCRIPT = """
local state, active, history = KEYS[1], KEYS[2], KEYS[3]
local op, token = ARGV[1], ARGV[2]
local time = redis.call('TIME')
local now = tonumber(time[1])*1000 + math.floor(tonumber(time[2])/1000)
local function get(field)
    return tonumber(redis.call('HGET', state, field)) or 0
end
local function set(field, value)
    redis.call('HSET', state, field, value)
end
local function alive(id)
    return (tonumber(redis.call('ZSCORE', active, id)) or 0) > now
end
if op == 'release' then
    redis.call('ZREM', active, token)
    if get('resume') == 0 or redis.call('HGET',state,'probe') ~= token then return 0 end
end
if op == 'pause' or op == 'release' then
    redis.call('HDEL',state,'probe')
    local failures = math.min(6, get('failures')+1)
    local delay = math.min(900000, 30000*2^(failures-1) + tonumber(ARGV[4]))
    local resume = math.max(now+delay, now+tonumber(ARGV[3]), get('resume'))
    set('resume', resume)
    set('failures', failures)
    set('recovery', resume)
    set('percent', math.max(1, math.floor((tonumber(redis.call('HGET',state,'percent')) or 100)/2)))
    return resume-now
end
if op == 'forbid' then
    redis.call('HDEL', state, 'auth_probe')
    set('blocked', 1)
    return 0
end
local auth = redis.call('HGET', state, 'auth_probe')
if op == 'check_cdse' then
    if auth and alive(auth) then return 1000 end
elseif get('blocked') > 0 and auth ~= token then
    return -1
end
if op == 'renew' or op == 'success' then
    if not alive(token) then return -1 end
    if op == 'renew' and get('resume') > now then return get('resume')-now end
    if op == 'success' and auth == token then
        redis.call('HDEL', state, 'blocked', 'auth_probe')
    end
    if op == 'success' and redis.call('HGET', state, 'probe') == token and get('resume') <= now then
        set('resume', 0)
        set('failures', 0)
    end
    redis.call('ZADD', active, now+30000, token)
    return 0
end

local policy, batch = ARGV[3], tonumber(ARGV[4])
local rpm, slots, bandwidth = tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local window, requests, bytes, cost = tonumber(ARGV[8]), tonumber(ARGV[9]), tonumber(ARGV[10]), tonumber(ARGV[11])
local size, price = tonumber(ARGV[12]), tonumber(ARGV[13])
local current = redis.call('HGET', state, 'policy')
if current and current ~= policy then return -1 end
if get('events') ~= redis.call('ZCARD', history) then return -1 end
if get('resume') > now then return get('resume')-now end
local probe = redis.call('HGET', state, 'probe')
if get('resume') > 0 and probe and alive(probe) then return 1000 end
redis.call('ZREMRANGEBYSCORE', active, '-inf', now)
if redis.call('ZCARD', active) >= slots then return 1000 end
if batch == 1 then
    for _,id in ipairs(redis.call('ZRANGE',active,0,-1)) do
        if string.sub(id,1,1) == 'b' then return 1000 end
    end
end

-- Os valores reservados permanecem na janela mesmo se a resposta falhar.
local expired = redis.call('ZRANGEBYSCORE',history,'-inf',now-window,'LIMIT',0,512)
for _,event in ipairs(expired) do
    local n,p = string.match(event,':(%d+):(%d+)$')
    redis.call('HINCRBY',state,'bytes',-tonumber(n))
    redis.call('HINCRBY',state,'cost',-tonumber(p))
    redis.call('ZREM',history,event)
    redis.call('HINCRBY',state,'events',-1)
end
if #expired == 512 and redis.call('ZCARD',history) > 0 then return 1000 end
if redis.call('ZCARD',history) >= requests or get('bytes')+size > bytes or get('cost')+price > cost then
    -- Uma única expiração pode liberar uma requisição sem liberar bytes suficientes.
    local count = redis.call('ZCARD',history)
    local volume, charge = get('bytes')+size, get('cost')+price
    local events = redis.call('ZRANGE',history,0,511,'WITHSCORES')
    for i=1,#events,2 do
        local n,p = string.match(events[i],':(%d+):(%d+)$')
        volume, charge = volume-tonumber(n), charge-tonumber(p)
        count = count-1
        if (count < requests and volume <= bytes and charge <= cost) or i+1 == #events then
            return {math.max(1,tonumber(events[i+1])+window-now),'budget'}
        end
    end
    return -1
end
local sent, background = 0, 0
for _,event in ipairs(redis.call('ZRANGEBYSCORE',history,'('..now-1000,'+inf')) do
    local amount = tonumber(string.match(event,':(%d+):'))
    sent = sent+amount
    if string.sub(event,1,1) == 'b' then background = background+amount end
end
if sent+size > bandwidth or (batch==1 and background+size > bandwidth/2) then return 1000 end
local wait = get('next')-now
if batch == 1 then wait = math.max(wait,get('batch')-now) end
if wait > 0 then return -wait-1 end
local percent = math.min(100,(tonumber(redis.call('HGET',state,'percent')) or 100)
    + 10*math.floor((now-get('recovery'))/300000))
if percent > get('percent') then
    set('percent',percent)
    set('recovery',now)
end
if op == 'check_cdse' then redis.call('HSET', state, 'auth_probe', token) end
set('policy',policy)
set('next',now+math.ceil(60000/rpm))
if batch == 1 then set('batch',now+math.ceil(12000000/(rpm*percent))) end
if get('resume') > 0 then set('probe',token) end
redis.call('ZADD',active,now+30000,token)
redis.call('ZADD',history,now,token..':'..ARGV[12]..':'..ARGV[13])
redis.call('HINCRBY',state,'events',1)
redis.call('HINCRBY',state,'bytes',size)
redis.call('HINCRBY',state,'cost',price)
return 0
"""


class Spacing(Deferred):
    def __init__(self, milliseconds):
        self.seconds = milliseconds / 1000
        super().__init__(math.ceil(self.seconds))


class Lease:
    def __init__(self, redis, origin, background, size, *, check_cdse=False):
        if check_cdse and origin != 'cdse':
            raise Unavailable()
        self.operation = 'check_cdse' if check_cdse else 'acquire'
        self.redis = redis
        self.origin = origin
        self.size = size
        self.traffic = 'background' if background else 'interactive'
        self.token = ('b' if background else 'i') + uuid.uuid4().hex
        self.keys = [f'stac:{{{origin}}}:{key}' for key in ('policy', 'active', 'history')]
        rpm, slots, bandwidth = LIMITS[origin]
        try:
            budget = json.loads(os.environ['STAC_BUDGETS'])[origin]
            ceilings = {'rpm': rpm, 'concurrency': slots, 'bytes_per_second': bandwidth * MIB}
            cost_keys = ('cost_micros', 'request_micros', 'mib_micros')
            allowed = {'window_seconds', 'requests', 'bytes', *ceilings, *cost_keys}
            if not isinstance(budget, dict) or budget.keys() - allowed:
                raise ValueError
            limits = []
            for key, maximum in ceilings.items():
                value = budget.get(key, maximum)
                if type(value) is not int or not 0 < value <= maximum:
                    raise ValueError
                limits.append(value)
            if background and limits[1] == 1:
                raise ValueError
            if not 0 <= size <= limits[2] // (2 if background else 1):
                raise ValueError
            window, requests, volume = (budget[k] for k in ('window_seconds', 'requests', 'bytes'))
            paid = origin == 'aws' or any(key in budget for key in cost_keys)
            cost, request, mib = tuple(budget[k] for k in cost_keys) if paid else (1, 0, 0)
            policy = [*limits, window, requests, volume, cost, request, mib]
            if any(type(n) is not int or not 0 < n < 2**52 for n in (policy if paid else policy[:-2])):
                raise ValueError
            price = request + (mib * size + MIB - 1) // MIB
            if window > 366 * 86400 or size > volume or price > cost:
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Unavailable() from None
        self.args = (
            json.dumps(policy),
            int(background),
            *limits,
            window * 1000,
            requests,
            volume,
            cost,
            size,
            price,
        )

    def _run(self, op, *args):
        try:
            reply = self.redis.eval(_SCRIPT, len(self.keys), *self.keys, op, self.token, *args)
            budget = isinstance(reply, list)
            result = int(reply[0] if budget else reply)
        except (RedisError, AttributeError, TypeError, ValueError, OSError):
            raise Unavailable() from None
        if result and op in ('acquire', 'check_cdse'):
            reason = 'budget' if budget else 'capacity'
            if result < 0:
                reason = 'policy' if result == -1 else 'spacing'
            stac_waits.labels(self.origin, self.traffic, reason).inc()
        if result > 0 and op in ('pause', 'release'):
            stac_pauses.labels(self.origin).observe(result / 1000)
        if result == -1:
            raise Unavailable()
        if result < 0:
            raise Spacing(-result - 1)
        if result:
            error = Unavailable if op in ('pause', 'release') else Deferred
            raise error(math.ceil(result / 1000))

    def __enter__(self):
        self._run(self.operation, *self.args)
        stac_reserved.labels(self.origin, self.traffic).inc(self.size)
        stac_inflight.labels(self.origin, self.traffic).inc()
        return self

    def __exit__(self, *exc):
        try:
            self._run('release', 0, random.randrange(5001))
        finally:
            stac_inflight.labels(self.origin, self.traffic).dec()

    def renew(self):
        self._run('renew')

    def success(self):
        self._run('success')

    def pause(self, seconds):
        self._run('pause', seconds * 1000, random.randrange(5001))

    def forbid(self):
        self._run('forbid')
