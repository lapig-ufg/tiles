package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const (
	// Retirar o acesso de alguém ou desativar uma fonte leva até este tempo para valer aqui.
	grantTTL = 5 * time.Second
	// A partir daqui a permissão é renovada em segundo plano: a demora da API não segura quem já a tem.
	grantRenew   = 3 * time.Second
	grantRetry   = time.Second
	grantTimeout = 3 * time.Second
	maxGrants    = 10000
)

// errRefused: a API não liberou a fonte para este serviço. A resposta ao cliente é dela.
var errRefused = errors.New("fonte não liberada pela API")

var errFull = errors.New("permissões demais na memória")

// permission é o que pode ser visto em uma camada.
type permission struct {
	VisParams       []string `json:"visParams"`
	DefaultVisParam string   `json:"defaultVisParam"`
	Years           struct {
		Start int `json:"start"`
		End   int `json:"end"`
	} `json:"years"`
	Periods []string `json:"periods"`
}

// grant é o que uma API libera a quem pede. A do TVI responde por uma fonte de imagem, que tem uma
// camada; a de tiles, por todas as camadas que o token alcança.
type grant struct {
	Layer string `json:"layer"`
	permission
	Layers map[string]permission `json:"layers"`

	Person          string `json:"person"`
	ImagesPerMinute int    `json:"imagesPerMinute"`
	Unlimited       bool   `json:"unlimited"`
	// TokenSeconds é quanto resta do token; a API do TVI não informa.
	TokenSeconds *float64 `json:"tokenSeconds"`

	headers http.Header
}

type grantEntry struct {
	done         chan struct{}
	renew, until time.Time
	next         *grantEntry // a renovação em curso ou que falhou
	grant        *grant
	err          error
}

// settled diz se a resposta chegou e é definitiva: liberação ou recusa, não uma falha ao perguntar.
func (e *grantEntry) settled() bool {
	select {
	case <-e.done:
		return e.err == nil || errors.Is(e.err, errRefused)
	default:
		return false
	}
}

// grants pergunta a uma API quem pode ver o quê e lembra a resposta por instantes. Um ponto pede
// centenas de imagens de uma vez: todas esperam a mesma pergunta.
type grants struct {
	client   *http.Client
	upstream *url.URL
	now      func() time.Time

	mu      sync.Mutex
	entries map[[sha256.Size]byte]*grantEntry
	swept   time.Time
}

func newGrants(upstream *url.URL, transport http.RoundTripper) *grants {
	return &grants{
		upstream: upstream, now: time.Now, entries: map[[sha256.Size]byte]*grantEntry{},
		client: &http.Client{
			Transport: transport, Timeout: grantTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}
}

func (g *grants) get(ctx context.Context, r *http.Request, source string) (*grant, error) {
	// O token entra só como resumo: não fica guardado na memória.
	id := sha256.Sum256([]byte(strings.Join([]string{r.Header.Get("Authorization"), r.Header.Get("Origin"), r.Host, source}, "\x00")))
	now := g.now()
	g.mu.Lock()
	entry := g.entries[id]
	if entry != nil && entry.next != nil && (entry.next.settled() || !entry.until.After(now)) {
		entry = entry.next
		g.entries[id] = entry
	}
	switch {
	case entry == nil || !entry.until.After(now):
		if entry == nil && !g.hasRoom(now) {
			g.mu.Unlock()
			return nil, errFull
		}
		entry = g.start(r, source, now)
		g.entries[id] = entry
	case entry.next == nil && !entry.renew.After(now) && entry.settled() && entry.err == nil:
		entry.next = g.start(r, source, now)
	}
	g.mu.Unlock()
	select {
	case <-entry.done:
		return entry.grant, entry.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// start pergunta sem o contexto do cliente: a desistência de quem perguntou não pode falhar os que
// esperam.
func (g *grants) start(r *http.Request, source string, now time.Time) *grantEntry {
	entry := &grantEntry{done: make(chan struct{}), renew: now.Add(grantRenew), until: now.Add(grantTTL)}
	go g.ask(entry, g.request(r, source), now)
	return entry
}

// hasRoom descarta o que venceu, no máximo uma vez por segundo. Cheio, quem já tem permissão a
// mantém e os demais seguem para a API: tokens inventados não derrubam o acesso de ninguém.
func (g *grants) hasRoom(now time.Time) bool {
	if len(g.entries) < maxGrants {
		return true
	}
	if now.Sub(g.swept) < time.Second {
		return false
	}
	g.swept = now
	for id, entry := range g.entries {
		if !entry.until.After(now) {
			delete(g.entries, id)
		}
	}
	return len(g.entries) < maxGrants
}

func (g *grants) request(r *http.Request, source string) *http.Request {
	address := *g.upstream
	address.Path = strings.TrimSuffix(address.Path, "/") + source + "/tile-grant"
	request := &http.Request{
		Method: http.MethodGet, URL: &address, Host: r.Host,
		Header: http.Header{"Accept": {"application/json"}},
	}
	for _, name := range append([]string{"Authorization", "Origin", "User-Agent"}, forwarded...) {
		if values := r.Header.Values(name); len(values) > 0 {
			request.Header[http.CanonicalHeaderKey(name)] = values
		}
	}
	return request
}

func (g *grants) ask(entry *grantEntry, request *http.Request, asked time.Time) {
	entry.grant, entry.err = g.read(request)
	g.mu.Lock()
	if entry.err != nil && !errors.Is(entry.err, errRefused) {
		entry.until = g.now().Add(grantRetry)
	} else if entry.err == nil && entry.grant.TokenSeconds != nil {
		// Comparado em segundos: um token de duração enorme estouraria time.Duration.
		if left := max(0, *entry.grant.TokenSeconds); left < grantTTL.Seconds() {
			entry.until = asked.Add(time.Duration(left * float64(time.Second)))
		}
	}
	g.mu.Unlock()
	close(entry.done)
}

func (g *grants) read(request *http.Request) (*grant, error) {
	response, err := g.client.Do(request)
	if err != nil {
		return nil, fmt.Errorf("permissão: %w", err)
	}
	defer response.Body.Close()
	if response.StatusCode >= 400 && response.StatusCode < 500 && response.StatusCode != http.StatusTooManyRequests {
		return nil, errRefused
	}
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("permissão: status %d", response.StatusCode)
	}
	given := &grant{headers: inherited(response.Header)}
	if err := json.NewDecoder(io.LimitReader(response.Body, 1<<20)).Decode(given); err != nil {
		return nil, fmt.Errorf("permissão: %w", err)
	}
	if (given.Layer == "" && given.Layers == nil) || given.Person == "" || (given.ImagesPerMinute <= 0 && !given.Unlimited) {
		return nil, errors.New("permissão: resposta incompleta")
	}
	return given, nil
}

// inherited separa os cabeçalhos de CORS e de segurança que a API põe em toda resposta, para que
// a imagem servida daqui saia com os mesmos.
func inherited(h http.Header) http.Header {
	out := http.Header{}
	for name, values := range h {
		switch {
		case strings.HasPrefix(name, "Access-Control-"), strings.HasPrefix(name, "Cross-Origin-"),
			name == "Content-Security-Policy", name == "Origin-Agent-Cluster", name == "Referrer-Policy",
			name == "Strict-Transport-Security", name == "Vary", strings.HasPrefix(name, "X-Content-Type"),
			name == "X-Dns-Prefetch-Control", name == "X-Download-Options", name == "X-Frame-Options",
			name == "X-Permitted-Cross-Domain-Policies", name == "X-Xss-Protection":
			out[name] = values
		}
	}
	return out
}

type window struct {
	until time.Time
	count int
}

// limiter repete o limite de imagens por pessoa da API, que não vê os pedidos atendidos aqui.
type limiter struct {
	mu     sync.Mutex
	people map[string]*window
	now    func() time.Time
}

func newLimiter() *limiter { return &limiter{people: map[string]*window{}, now: time.Now} }

// wait devolve quanto falta para a pessoa voltar a pedir; zero libera o pedido.
func (l *limiter) wait(person string, perMinute int) time.Duration {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	w := l.people[person]
	if w == nil || !w.until.After(now) {
		if len(l.people) >= maxGrants {
			for name, old := range l.people {
				if !old.until.After(now) {
					delete(l.people, name)
				}
			}
		}
		w = &window{until: now.Add(time.Minute)}
		l.people[person] = w
	}
	if w.count >= perMinute {
		return w.until.Sub(now)
	}
	w.count++
	return 0
}
