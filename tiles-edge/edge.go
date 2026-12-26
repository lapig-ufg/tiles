package main

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"regexp"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// Valores que a API também usa. testdata/contract.json, gerado a partir do código Python,
// quebra os testes dos dois lados se um deles mudar sozinho.
const (
	tileCacheControl = "public, max-age=2592000, immutable"
	exposedHeaders   = "X-Response-Time, X-Cache-Status, Retry-After, X-Error-Reason, X-Cache, X-Render-Ms, X-Range-Requests, X-Origin-Bytes"
	originPattern    = `^https:\/\/(?:\w+\.)?lapig\.iesa\.ufg\.br$|^https:\/\/lapig-ufg\.github\.io$`
)

var allowedOrigin = regexp.MustCompile(originPattern)

type edge struct {
	layers  []string
	origins []string
	lookup  time.Duration
	catalog *catalog
	store   *store
	proxy   http.Handler
	metrics *metrics
	log     *throttledLog
}

func (e *edge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	started := time.Now()
	// O caminho é validado antes: o rótulo das métricas nunca recebe texto do cliente.
	t, ok := parseTile(r)
	if !ok || !slices.Contains(e.layers, t.layer) || !e.catalog.allows(t) {
		e.metrics.requests.WithLabelValues("other", "bypass").Inc()
		e.proxy.ServeHTTP(w, r)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), e.lookup)
	data, local, err := e.store.get(ctx, t.key())
	cancel()
	if err != nil {
		result := "miss"
		if !errors.Is(err, errMiss) && r.Context().Err() == nil {
			result = "error"
			e.log.warn("consulta ao cache falhou; requisição repassada à API", err)
		}
		e.metrics.requests.WithLabelValues(t.layer, result).Inc()
		e.proxy.ServeHTTP(w, r)
		return
	}
	result := "hit_storage"
	if local {
		result = "hit_memory"
	}
	elapsed := time.Since(started)
	e.metrics.requests.WithLabelValues(t.layer, result).Inc()
	e.metrics.duration.WithLabelValues(result).Observe(elapsed.Seconds())

	h := w.Header()
	h.Set("Content-Type", "image/png")
	h.Set("Content-Length", strconv.Itoa(len(data)))
	h.Set("Cache-Control", tileCacheControl)
	h.Set("X-Cache", "HIT")
	h.Set("X-Response-Time", strconv.FormatFloat(elapsed.Seconds(), 'f', 3, 64))
	h.Set("X-Request-ID", requestID(r))
	e.cors(h, r)
	w.Write(data)
}

// cors repete o CORSMiddleware da API para respostas simples. O preflight vai para a API.
func (e *edge) cors(h http.Header, r *http.Request) {
	origin := r.Header.Get("Origin")
	if origin == "" {
		return
	}
	h.Set("Access-Control-Allow-Credentials", "true")
	h.Set("Access-Control-Expose-Headers", exposedHeaders)
	if allowedOrigin.MatchString(origin) || slices.Contains(e.origins, origin) {
		h.Set("Access-Control-Allow-Origin", origin)
		h.Add("Vary", "Origin")
	}
}

// Mesmo formato aceito por app/middleware/request_id.py.
var validRequestID = regexp.MustCompile(`^[\w.:-]{1,128}$`)

func requestID(r *http.Request) string {
	if id := r.Header.Get("X-Request-ID"); validRequestID.MatchString(id) {
		return id
	}
	var b [16]byte
	rand.Read(b[:])
	b[6], b[8] = b[6]&0x0f|0x40, b[8]&0x3f|0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[:4], b[4:6], b[6:8], b[8:10], b[10:])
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
			// ReverseProxy remove estes cabeçalhos; quem os define é o Traefik.
			for _, name := range []string{"Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto"} {
				if values, ok := p.In.Header[name]; ok {
					p.Out.Header[name] = values
				}
			}
			if ip, _, err := net.SplitHostPort(p.In.RemoteAddr); err == nil {
				if chain := p.Out.Header.Get("X-Forwarded-For"); chain != "" {
					ip = chain + ", " + ip
				}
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
			(&edge{origins: c.origins}).cors(h, r)
			w.WriteHeader(http.StatusServiceUnavailable)
		},
	}
}

func newTransport() *http.Transport {
	return &http.Transport{
		DialContext:         (&net.Dialer{Timeout: 3 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		MaxIdleConns:        512,
		MaxIdleConnsPerHost: 256,
		// O balanceamento do Swarm é por conexão: conexões ociosas curtas redistribuem a carga.
		IdleConnTimeout:    30 * time.Second,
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
			Help: "Requisições por camada e resultado: hit_memory, hit_storage, miss, error ou bypass.",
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
