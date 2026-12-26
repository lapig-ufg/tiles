package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"math"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// Os mesmos da imagem que cada API devolve.
const (
	tileCacheControl   = "private, max-age=3600"
	tileVary           = "Origin, Authorization"
	v2TileCacheControl = "private, no-store"
)

// forwarded são os cabeçalhos com que o proxy da frente identifica o cliente. A API precisa
// recebê-los como chegaram: contar este serviço como mais um proxy trocaria o endereço da pessoa.
var forwarded = []string{"Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-Ip"}

type edge struct {
	layers  []string
	lookup  time.Duration
	store   *store
	metrics *metrics
	log     *throttledLog
	tvi     *origin
	tiles   *origin // nil: a V2 da API de tiles não é atendida aqui
}

// origin é a API que está atrás de uma rota: diz quem pode ver o quê e responde ao que não sai daqui.
type origin struct {
	name    string
	parse   func(*http.Request) (t tile, source string, ok bool)
	grants  *grants
	limiter *limiter
	proxy   http.Handler
	// Cabeçalhos da imagem e recusa por excesso de pedidos, iguais aos da API.
	image, limited http.Header
	limitBody      func(perMinute int) string
}

func newEdge(c config, s *store, m *metrics, log *throttledLog, transport http.RoundTripper) *edge {
	behind := func(name string, upstream *url.URL) *origin {
		return &origin{
			name: name, grants: newGrants(upstream, transport), limiter: newLimiter(),
			proxy: newProxy(name, upstream, transport, m, log),
		}
	}
	e := &edge{layers: c.layers, lookup: c.lookup, store: s, metrics: m, log: log, tvi: behind("tvi", c.upstream)}
	e.tvi.parse = parseTile
	e.tvi.image = http.Header{"Cache-Control": {tileCacheControl}, "Vary": {tileVary}}
	e.tvi.limited = http.Header{"Cache-Control": {"no-store"}, "Content-Type": {"application/json; charset=utf-8"}}
	e.tvi.limitBody = func(int) string {
		return `{"statusCode":429,"code":"common.too_many_requests",` +
			`"message":"Muitos pedidos em pouco tempo. Espere um minuto e tente de novo"}`
	}
	if c.tilesUpstream != nil {
		e.tiles = behind("tiles", c.tilesUpstream)
		e.tiles.parse = parseV2Tile
		e.tiles.image = http.Header{"Cache-Control": {v2TileCacheControl}}
		e.tiles.limited = http.Header{"Cache-Control": {v2TileCacheControl}, "Content-Type": {"application/json"}}
		e.tiles.limitBody = func(perMinute int) string {
			return fmt.Sprintf(`{"error":"Rate limit exceeded: %d per 1 minute"}`, perMinute)
		}
	}
	return e
}

func (e *edge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	started := time.Now()
	o := e.tvi
	if e.tiles != nil && strings.HasPrefix(r.URL.Path, "/api/v2/") {
		o = e.tiles
	}
	t, source, ok := o.parse(r)
	if !ok || len(e.layers) == 0 {
		e.pass(w, r, o, "other", "bypass")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), e.lookup)
	defer cancel()
	given, err := o.grants.get(ctx, r, source)
	if err != nil {
		if !errors.Is(err, errRefused) && r.Context().Err() == nil {
			e.log.warn("permissão não consultada; requisição repassada à API", err)
		}
		e.pass(w, r, o, "other", "no_grant")
		return
	}
	// A camada é conferida antes: o rótulo das métricas nunca recebe texto do cliente.
	t, ok = t.allowed(given)
	if !ok || !slices.Contains(e.layers, t.layer) {
		e.pass(w, r, o, "other", "bypass")
		return
	}
	h := w.Header()
	if wait := o.wait(given); wait > 0 {
		e.metrics.requests.WithLabelValues(o.name, t.layer, "limited").Inc()
		maps.Copy(h, given.headers)
		maps.Copy(h, o.limited)
		h.Set("Retry-After", strconv.Itoa(int(math.Ceil(wait.Seconds()))))
		w.WriteHeader(http.StatusTooManyRequests)
		io.WriteString(w, o.limitBody(given.ImagesPerMinute))
		return
	}
	data, local, err := e.store.get(ctx, t.key())
	if err != nil {
		result := "miss"
		if !errors.Is(err, errMiss) && r.Context().Err() == nil {
			result = "error"
			e.log.warn("consulta ao cache falhou; requisição repassada à API", err)
		}
		e.pass(w, r, o, t.layer, result)
		return
	}
	result := "hit_storage"
	if local {
		result = "hit_memory"
	}
	e.metrics.requests.WithLabelValues(o.name, t.layer, result).Inc()
	e.metrics.duration.WithLabelValues(result).Observe(time.Since(started).Seconds())

	maps.Copy(h, given.headers)
	maps.Copy(h, o.image)
	h.Set("Content-Type", "image/png")
	h.Set("Content-Length", strconv.Itoa(len(data)))
	h.Set("X-Cache", "HIT")
	w.Write(data)
}

func (e *edge) pass(w http.ResponseWriter, r *http.Request, o *origin, layer, result string) {
	e.metrics.requests.WithLabelValues(o.name, layer, result).Inc()
	o.proxy.ServeHTTP(w, r)
}

// wait devolve quanto falta para quem pede poder pedir de novo; zero libera o pedido.
func (o *origin) wait(g *grant) time.Duration {
	if g.Unlimited {
		return 0
	}
	return o.limiter.wait(g.Person, g.ImagesPerMinute)
}

// newProxy repassa a requisição como chegou. Não há prazo para a resposta: gerar um tile
// no Earth Engine demora, e quem desiste é o cliente.
func newProxy(name string, upstream *url.URL, transport http.RoundTripper, m *metrics, log *throttledLog) http.Handler {
	return &httputil.ReverseProxy{
		Transport:     transport,
		FlushInterval: -1,
		Rewrite: func(p *httputil.ProxyRequest) {
			p.Out.URL.Scheme, p.Out.URL.Host = upstream.Scheme, upstream.Host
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
			m.upstreamErrors.WithLabelValues(name).Inc()
			log.warn("API indisponível: "+name, err)
			h := w.Header()
			h.Set("Cache-Control", "no-store, must-revalidate")
			h.Set("Retry-After", "2")
			h.Set("X-Error-Reason", "api_unavailable")
			w.WriteHeader(http.StatusServiceUnavailable)
		},
	}
}

const dialAttempts = 4

type dialFunc = func(ctx context.Context, network, address string) (net.Conn, error)

// retryRefused repete a conexão recusada. O endereço interno do Swarm não sabe quais réplicas já
// atendem, e cada conexão nova é entregue a outra. Recusada, nenhum pedido chegou a ser enviado.
func retryRefused(dial dialFunc) dialFunc {
	return func(ctx context.Context, network, address string) (conn net.Conn, err error) {
		for range dialAttempts {
			conn, err = dial(ctx, network, address)
			if !errors.Is(err, syscall.ECONNREFUSED) {
				break
			}
		}
		return conn, err
	}
}

func newTransport() *http.Transport {
	return &http.Transport{
		DialContext:         retryRefused((&net.Dialer{Timeout: 3 * time.Second, KeepAlive: 30 * time.Second}).DialContext),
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
	upstreamErrors *prometheus.CounterVec
}

func newMetrics() *metrics {
	m := &metrics{
		registry: prometheus.NewRegistry(),
		requests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "tiles_edge_requests_total",
			Help: "Requisições por API de destino, camada e resultado: hit_memory, hit_storage, miss, error, limited, no_grant ou bypass.",
		}, []string{"origin", "layer", "result"}),
		duration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "tiles_edge_hit_seconds",
			Help:    "Tempo até o tile em cache estar pronto para envio.",
			Buckets: []float64{.0005, .001, .0025, .005, .01, .025, .05, .1, .25, .5, 1, 3},
		}, []string{"result"}),
		upstreamErrors: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "tiles_edge_upstream_errors_total",
			Help: "Repasses em que a API não respondeu.",
		}, []string{"origin"}),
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
