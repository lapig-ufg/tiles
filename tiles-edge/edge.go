package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"maps"
	"math"
	"net"
	"net/http"
	"net/http/httputil"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// Os mesmos da imagem que a API do TVI devolve.
const (
	tileCacheControl = "private, max-age=3600"
	tileVary         = "Origin, Authorization"
)

// forwarded são os cabeçalhos com que o proxy da frente identifica o cliente. A API precisa
// recebê-los como chegaram: contar este serviço como mais um proxy trocaria o endereço da pessoa.
var forwarded = []string{"Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-Ip"}

type edge struct {
	layers  []string
	lookup  time.Duration
	grants  *grants
	limiter *limiter
	store   *store
	proxy   http.Handler
	metrics *metrics
	log     *throttledLog
}

func (e *edge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	started := time.Now()
	t, source, ok := parseTile(r)
	if !ok || len(e.layers) == 0 {
		e.pass(w, r, "other", "bypass")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), e.lookup)
	defer cancel()
	given, err := e.grants.get(ctx, r, source)
	if err != nil {
		if !errors.Is(err, errRefused) && r.Context().Err() == nil {
			e.log.warn("permissão não consultada; requisição repassada à API", err)
		}
		e.pass(w, r, "other", "no_grant")
		return
	}
	// A camada é conferida antes: o rótulo das métricas nunca recebe texto do cliente.
	t, ok = t.allowed(given)
	if !ok || !slices.Contains(e.layers, t.layer) {
		e.pass(w, r, "other", "bypass")
		return
	}
	h := w.Header()
	if wait := e.limiter.wait(given.Person, given.ImagesPerMinute); wait > 0 {
		e.metrics.requests.WithLabelValues(t.layer, "limited").Inc()
		maps.Copy(h, given.headers)
		h.Set("Content-Type", "application/json; charset=utf-8")
		h.Set("Cache-Control", "no-store")
		h.Set("Retry-After", strconv.Itoa(int(math.Ceil(wait.Seconds()))))
		w.WriteHeader(http.StatusTooManyRequests)
		io.WriteString(w, `{"statusCode":429,"code":"common.too_many_requests",`+
			`"message":"Muitos pedidos em pouco tempo. Espere um minuto e tente de novo"}`)
		return
	}
	data, local, err := e.store.get(ctx, t.key())
	if err != nil {
		result := "miss"
		if !errors.Is(err, errMiss) && r.Context().Err() == nil {
			result = "error"
			e.log.warn("consulta ao cache falhou; requisição repassada à API", err)
		}
		e.pass(w, r, t.layer, result)
		return
	}
	result := "hit_storage"
	if local {
		result = "hit_memory"
	}
	e.metrics.requests.WithLabelValues(t.layer, result).Inc()
	e.metrics.duration.WithLabelValues(result).Observe(time.Since(started).Seconds())

	maps.Copy(h, given.headers)
	h.Set("Content-Type", "image/png")
	h.Set("Content-Length", strconv.Itoa(len(data)))
	h.Set("Cache-Control", tileCacheControl)
	h.Set("Vary", tileVary)
	h.Set("X-Cache", "HIT")
	w.Write(data)
}

func (e *edge) pass(w http.ResponseWriter, r *http.Request, layer, result string) {
	e.metrics.requests.WithLabelValues(layer, result).Inc()
	e.proxy.ServeHTTP(w, r)
}

// newProxy repassa a requisição como chegou. Não há prazo para a resposta: gerar um tile
// no Earth Engine demora, e quem desiste é o cliente.
func newProxy(c config, transport http.RoundTripper, m *metrics, log *throttledLog) http.Handler {
	return &httputil.ReverseProxy{
		Transport:     transport,
		FlushInterval: -1,
		Rewrite: func(p *httputil.ProxyRequest) {
			p.Out.URL.Scheme, p.Out.URL.Host = c.upstream.Scheme, c.upstream.Host
			p.Out.URL.RawQuery = p.In.URL.RawQuery
			p.Out.Host = p.In.Host
			for _, name := range forwarded {
				if values, ok := p.In.Header[name]; ok {
					p.Out.Header[name] = values
				}
			}
			if ip, _, err := net.SplitHostPort(p.In.RemoteAddr); err == nil && p.Out.Header.Get("X-Forwarded-For") == "" {
				p.Out.Header.Set("X-Forwarded-For", ip)
			}
		},
		ErrorLog: slog.NewLogLogger(slog.Default().Handler(), slog.LevelWarn),
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			if r.Context().Err() != nil {
				return // o cliente desistiu; não há a quem responder
			}
			m.upstreamErrors.Inc()
			log.warn("API indisponível", err)
			h := w.Header()
			h.Set("Cache-Control", "no-store, must-revalidate")
			h.Set("Retry-After", "2")
			h.Set("X-Error-Reason", "api_unavailable")
			w.WriteHeader(http.StatusServiceUnavailable)
		},
	}
}

func newTransport() *http.Transport {
	return &http.Transport{
		DialContext:         (&net.Dialer{Timeout: 3 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		MaxIdleConns:        512,
		MaxIdleConnsPerHost: 256,
		// O Node encerra a conexão ociosa em 5 segundos; largá-la antes evita usá-la nesse instante.
		IdleConnTimeout:    4 * time.Second,
		DisableCompression: true,
	}
}

type metrics struct {
	registry       *prometheus.Registry
	requests       *prometheus.CounterVec
	duration       *prometheus.HistogramVec
	upstreamErrors prometheus.Counter
}

func newMetrics() *metrics {
	m := &metrics{
		registry: prometheus.NewRegistry(),
		requests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "tiles_edge_requests_total",
			Help: "Requisições por camada e resultado: hit_memory, hit_storage, miss, error, limited, no_grant ou bypass.",
		}, []string{"layer", "result"}),
		duration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "tiles_edge_hit_seconds",
			Help:    "Tempo até o tile em cache estar pronto para envio.",
			Buckets: []float64{.0005, .001, .0025, .005, .01, .025, .05, .1, .25, .5, 1, 3},
		}, []string{"result"}),
		upstreamErrors: prometheus.NewCounter(prometheus.CounterOpts{
			Name: "tiles_edge_upstream_errors_total",
			Help: "Repasses em que a API não respondeu.",
		}),
	}
	m.registry.MustRegister(m.requests, m.duration, m.upstreamErrors)
	return m
}

// throttledLog registra cada mensagem no máximo uma vez a cada dez segundos: com o Valkey
// fora do ar, toda requisição produziria a mesma linha.
type throttledLog struct {
	mu   sync.Mutex
	last map[string]time.Time
}

func (l *throttledLog) warn(message string, err error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if time.Since(l.last[message]) < 10*time.Second {
		return
	}
	if l.last == nil {
		l.last = map[string]time.Time{}
	}
	l.last[message] = time.Now()
	slog.Warn(message, "erro", err)
}
