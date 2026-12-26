package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
)

const (
	source  = "/api/v1/campaigns/6f1d3c1e-0b5a-4a53-9c0e-0d8a4f0b7a11/sources/0b9c2f7e-6a51-4c0d-8f34-2f1f0a6f2b10"
	target  = source + "/tiles/13/2900/4400?period=MONTH&year=2020&month=7&visparam=landsat-tvi-false"
	key     = "landsat_MONTH_2020_7_landsat-tvi-false_BEST_IMAGE/"
	allowed = `{"layer":"landsat","visParams":["landsat-tvi-false"],"defaultVisParam":"landsat-tvi-false",` +
		`"years":{"start":1985,"end":2026},"periods":["MONTH","WET"],"person":"pessoa","imagesPerMinute":100}`
)

type object struct {
	data    []byte
	expires string
}

// fixture sobe um Valkey, um S3 e uma API falsos em volta do serviço real.
type fixture struct {
	t          *testing.T
	redis      *miniredis.Miniredis
	mu         sync.Mutex
	objects    map[string]object
	s3Reads    atomic.Int32
	s3Status   atomic.Int32
	apiCalls   atomic.Int32
	asked      atomic.Int32 // consultas de permissão
	refusal    atomic.Int32 // status da permissão; zero libera
	grant      atomic.Value // corpo da permissão
	delay      atomic.Int64
	lastAsk    atomic.Pointer[http.Request]
	lastAPI    atomic.Pointer[http.Request]
	tiles      *httptest.Server
	tilesCalls atomic.Int32
	lastTiles  atomic.Pointer[http.Request]
	target     string // pedido usado por wantHit e wantAPI
	api        *httptest.Server
	edge       *edge
	server     *httptest.Server
}

func newFixture(t *testing.T) *fixture {
	t.Helper()
	f := &fixture{t: t, target: target, redis: miniredis.RunT(t), objects: map[string]object{}}
	f.grant.Store(allowed)
	s3 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.s3Reads.Add(1)
		if status := f.s3Status.Load(); status != 0 {
			w.WriteHeader(int(status))
			return
		}
		f.mu.Lock()
		item, ok := f.objects[strings.TrimPrefix(r.URL.Path, "/cache/")]
		f.mu.Unlock()
		if !ok || !strings.HasPrefix(r.Header.Get("Authorization"), "AWS4-HMAC-SHA256 ") {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if item.expires != "" {
			w.Header().Set("X-Amz-Meta-Expires_at", item.expires)
		}
		w.Header().Set("ETag", `"x"`)
		w.Header().Set("Last-Modified", time.Now().UTC().Format(http.TimeFormat))
		w.Write(item.data)
	}))
	t.Cleanup(s3.Close)
	answer := func(name string, calls *atomic.Int32, last *atomic.Pointer[http.Request]) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if strings.HasSuffix(r.URL.Path, "/tile-grant") && r.URL.RawQuery == "" {
				f.answerGrant(w, r)
				return
			}
			calls.Add(1)
			last.Store(r.Clone(context.Background()))
			body, _ := io.ReadAll(r.Body)
			w.Header().Set("X-Error-Reason", "da_api")
			w.WriteHeader(http.StatusTeapot)
			fmt.Fprintf(w, "%s:%s", name, body)
		}
	}
	f.api = httptest.NewServer(answer("api", &f.apiCalls, &f.lastAPI))
	t.Cleanup(f.api.Close)
	f.tiles = httptest.NewServer(answer("tiles", &f.tilesCalls, &f.lastTiles))
	t.Cleanup(f.tiles.Close)

	upstream, _ := url.Parse(f.api.URL)
	tilesUpstream, _ := url.Parse(f.tiles.URL)
	endpoint, _ := url.Parse(s3.URL)
	c := config{
		upstream: upstream, tilesUpstream: tilesUpstream, layers: []string{"landsat"}, redisURL: "redis://" + f.redis.Addr(), s3Endpoint: endpoint,
		s3Bucket: "cache", s3AccessKey: "k", s3SecretKey: "s", cacheBytes: 1 << 20, maxTileBytes: 1 << 16,
		lookup: 2 * time.Second,
	}
	store, err := newStore(c)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.redis.Close() })
	f.edge = newEdge(c, store, newMetrics(), &throttledLog{}, newTransport())
	f.server = httptest.NewServer(f.edge)
	t.Cleanup(f.server.Close)
	return f
}

func (f *fixture) answerGrant(w http.ResponseWriter, r *http.Request) {
	f.asked.Add(1)
	f.lastAsk.Store(r.Clone(context.Background()))
	time.Sleep(time.Duration(f.delay.Load()))
	if status := f.refusal.Load(); status != 0 {
		w.WriteHeader(int(status))
		return
	}
	h := w.Header()
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("Set-Cookie", "a=1")
	if origin := r.Header.Get("Origin"); origin != "" {
		h.Set("Access-Control-Allow-Origin", origin)
		h.Set("Vary", "Origin")
	}
	io.WriteString(w, f.grant.Load().(string))
}

func (f *fixture) tileKey() string {
	request := httptest.NewRequest(http.MethodGet, target, nil)
	request.Header.Set("Authorization", "Bearer x")
	parsed, _, ok := parseTile(request)
	parsed.layer, parsed.mode = "landsat", "BEST_IMAGE"
	if !ok || !strings.HasPrefix(parsed.key(), key) {
		f.t.Fatal("requisição de teste não reconhecida")
	}
	return parsed.key()
}

// later avança o relógio das permissões.
func (f *fixture) later(d time.Duration) {
	now := f.edge.tvi.grants.now().Add(d)
	for _, o := range []*origin{f.edge.tvi, f.edge.tiles} {
		o.grants.now = func() time.Time { return now }
	}
}

func unix(d time.Duration) string {
	return strconv.FormatFloat(float64(time.Now().Add(d).UnixMilli())/1000, 'f', -1, 64)
}

func digest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func (f *fixture) seed(data []byte) {
	f.mu.Lock()
	f.objects["tiles/ab/x.png"] = object{data, unix(time.Hour)}
	f.mu.Unlock()
	f.redis.HSet("tile:"+f.tileKey(), "s3_key", "tiles/ab/x.png", "expires_at", unix(time.Hour), "content_sha256", digest(data))
}

func (f *fixture) get(path string, headers ...string) (*http.Response, string) {
	f.t.Helper()
	request, _ := http.NewRequest(http.MethodGet, f.server.URL+path, nil)
	request.Header.Set("Authorization", "Bearer cabecalho.corpo.assinatura")
	for i := 0; i < len(headers); i += 2 {
		request.Header.Set(headers[i], headers[i+1])
	}
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		f.t.Fatal(err)
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(response.Body)
	return response, string(body)
}

func (f *fixture) wantHit(data []byte) *http.Response {
	f.t.Helper()
	response, body := f.get(f.target)
	if response.StatusCode != 200 || body != string(data) || response.Header.Get("X-Cache") != "HIT" {
		f.t.Fatalf("esperava acerto; veio %d %q", response.StatusCode, body)
	}
	return response
}

func (f *fixture) wantAPI(reason string) {
	f.t.Helper()
	before := f.apiCalls.Load()
	response, body := f.get(f.target)
	if response.StatusCode != http.StatusTeapot || body != "api:" || f.apiCalls.Load() != before+1 {
		f.t.Fatalf("%s: deveria ir para a API; veio %d %q", reason, response.StatusCode, body)
	}
}

func TestAcertoVemDoS3EDepoisDaMemoria(t *testing.T) {
	f := newFixture(t)
	png := []byte("\x89PNG\r\n\x1a\nconteudo\n")
	f.seed(png)
	response := f.wantHit(png)
	f.wantHit(png)
	if f.s3Reads.Load() != 1 || f.apiCalls.Load() != 0 {
		t.Errorf("leituras S3 %d, chamadas à API %d", f.s3Reads.Load(), f.apiCalls.Load())
	}
	want := map[string]string{"Content-Type": "image/png", "Cache-Control": tileCacheControl, "Content-Length": strconv.Itoa(len(png)),
		"Vary": "Origin, Authorization", "X-Content-Type-Options": "nosniff", "Set-Cookie": "", "Access-Control-Allow-Origin": ""}
	for name, value := range want {
		if got := response.Header.Get(name); got != value {
			t.Errorf("%s = %q", name, got)
		}
	}
}

func TestIndiceMandaMesmoComBytesNaMemoria(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("antigo"))
	f.wantHit([]byte("antigo"))
	f.seed([]byte("novo"))
	f.wantHit([]byte("novo"))
	f.redis.Del("tile:" + f.tileKey())
	f.wantAPI("tile apagado")
}

func TestSemCertezaVaiParaAAPI(t *testing.T) {
	name := func(f *fixture) string { return "tile:" + f.tileKey() }
	cases := map[string]func(*fixture){
		"sem índice":                func(f *fixture) { f.redis.Del(name(f)) },
		"índice expirado":           func(f *fixture) { f.redis.HSet(name(f), "expires_at", unix(-time.Second)) },
		"índice sem validade":       func(f *fixture) { f.redis.HDel(name(f), "expires_at") },
		"validade inválida":         func(f *fixture) { f.redis.HSet(name(f), "expires_at", "nan") },
		"conteúdo divergente":       func(f *fixture) { f.redis.HSet(name(f), "content_sha256", digest([]byte("outro"))) },
		"ausência registrada":       func(f *fixture) { f.redis.Set("absence:"+f.tileKey(), "{}") },
		"objeto apagado":            func(f *fixture) { delete(f.objects, "tiles/ab/x.png") },
		"objeto expirado":           func(f *fixture) { f.objects["tiles/ab/x.png"] = object{[]byte("png"), unix(-time.Second)} },
		"objeto grande demais":      func(f *fixture) { f.seed(bytes.Repeat([]byte("x"), 1<<16+1)) },
		"objeto vazio":              func(f *fixture) { f.seed(nil) },
		"S3 com erro":               func(f *fixture) { f.s3Status.Store(500) },
		"S3 negando acesso":         func(f *fixture) { f.s3Status.Store(403) },
		"Valkey fora do ar":         func(f *fixture) { f.redis.Close() },
		"visualização não liberada": func(f *fixture) { f.grant.Store(strings.Replace(allowed, `["landsat-tvi-false"]`, `["outra"]`, 1)) },
		"período fora do catálogo":  func(f *fixture) { f.grant.Store(strings.Replace(allowed, `"MONTH",`, "", 1)) },
		"ano fora do catálogo":      func(f *fixture) { f.grant.Store(strings.Replace(allowed, "1985", "2021", 1)) },
		"camada desconhecida":       func(f *fixture) { f.grant.Store(strings.Replace(allowed, `"landsat"`, `"outra"`, 1)) },
		"permissão incompleta":      func(f *fixture) { f.grant.Store(`{"layer":"landsat"}`) },
		"permissão malformada":      func(f *fixture) { f.grant.Store("<html>") },
		"pessoa sem acesso":         func(f *fixture) { f.refusal.Store(403) },
		"token recusado":            func(f *fixture) { f.refusal.Store(401) },
		"API antiga, sem permissão": func(f *fixture) { f.refusal.Store(404) },
		"API ocupada":               func(f *fixture) { f.refusal.Store(429) },
		"API com erro":              func(f *fixture) { f.refusal.Store(500) },
		"API redirecionando":        func(f *fixture) { f.refusal.Store(302) },
		"camada não ligada":         func(f *fixture) { f.edge.layers = []string{"s2_harmonized"} },
		"nenhuma camada":            func(f *fixture) { f.edge.layers = nil },
	}
	for reason, change := range cases {
		t.Run(reason, func(t *testing.T) {
			t.Parallel()
			f := newFixture(t)
			f.seed([]byte("png"))
			change(f)
			f.wantAPI(reason)
		})
	}
}

// legacy regrava o registro como as versões antigas: sem validade nem soma, só com o prazo do Valkey.
func (f *fixture) legacy(data []byte, created string, ttl time.Duration) {
	name := "tile:" + f.tileKey()
	f.redis.Del(name)
	f.redis.HSet(name, "s3_key", "tiles/ab/x.png", "size", strconv.Itoa(len(data)), "created", created)
	if ttl > 0 {
		f.redis.SetTTL(name, ttl)
	}
	f.mu.Lock()
	f.objects["tiles/ab/x.png"] = object{data: data}
	f.mu.Unlock()
}

func TestRegistroAntigoValePeloPrazoDoValkey(t *testing.T) {
	f := newFixture(t)
	f.legacy([]byte("png"), "2026-01-01T00:00:00", time.Hour)
	f.wantHit([]byte("png"))
	f.wantHit([]byte("png"))
	if f.s3Reads.Load() != 1 {
		t.Errorf("leituras S3: %d", f.s3Reads.Load())
	}
	f.legacy([]byte("nov"), "2026-01-02T00:00:00", time.Hour)
	f.wantHit([]byte("nov"))
	f.legacy([]byte("nov"), "2026-01-02T00:00:00", 0)
	f.wantAPI("registro antigo sem prazo")
}

func TestRegistroSemDataNaoUsaMemoria(t *testing.T) {
	f := newFixture(t)
	f.legacy([]byte("png"), "", time.Hour)
	f.wantHit([]byte("png"))
	f.wantHit([]byte("png"))
	if f.s3Reads.Load() != 2 {
		t.Errorf("leituras S3: %d", f.s3Reads.Load())
	}
}

func TestValidadeDoObjetoValeTambemNaMemoria(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.objects["tiles/ab/x.png"] = object{[]byte("png"), unix(time.Minute)}
	f.wantHit([]byte("png"))
	f.edge.store.now = func() time.Time { return time.Now().Add(2 * time.Minute) }
	f.wantAPI("objeto vencido depois de guardado")
}

func TestUmaPerguntaPorFonte(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.delay.Store(int64(50 * time.Millisecond))
	var wait sync.WaitGroup
	for range 40 {
		wait.Go(func() {
			if response, _ := f.get(target); response.Header.Get("X-Cache") != "HIT" {
				t.Errorf("veio %d", response.StatusCode)
			}
		})
	}
	wait.Wait()
	if f.asked.Load() != 1 || f.apiCalls.Load() != 0 {
		t.Errorf("%d perguntas e %d repasses", f.asked.Load(), f.apiCalls.Load())
	}
	f.get(target, "Authorization", "Bearer outra.pessoa.x")
	if f.asked.Load() != 2 {
		t.Error("a permissão de um token não vale para outro")
	}
	response, _ := f.get(target, "Origin", "https://exemplo.org")
	if f.asked.Load() != 3 || response.Header.Get("Access-Control-Allow-Origin") != "https://exemplo.org" {
		t.Error("cada origem precisa da resposta da API")
	}
	if ask := f.lastAsk.Load(); ask.Header.Get("Authorization") != "Bearer cabecalho.corpo.assinatura" ||
		ask.Host != strings.TrimPrefix(f.server.URL, "http://") {
		t.Errorf("pergunta sem os dados do pedido: %s %v", ask.Host, ask.Header)
	}
}

func TestAcessoRetiradoValeEmCincoSegundos(t *testing.T) {
	f := newFixture(t)
	f.later(0) // congela o relógio
	f.seed([]byte("png"))
	f.wantHit([]byte("png"))
	f.refusal.Store(403)
	f.later(grantTTL - time.Millisecond)
	f.wantHit([]byte("png"))
	f.later(time.Millisecond)
	f.wantAPI("acesso retirado")
	asked := f.asked.Load()
	f.wantAPI("recusa lembrada")
	if f.asked.Load() != asked {
		t.Error("a recusa deveria ser lembrada pelo mesmo tempo")
	}
	f.refusal.Store(0)
	f.later(grantTTL)
	f.wantHit([]byte("png"))
}

func TestFalhaAoPerguntarNaoELembradaPorMuitoTempo(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.refusal.Store(503)
	f.wantAPI("API com falha")
	f.refusal.Store(0)
	f.later(grantRetry)
	f.wantHit([]byte("png"))
}

func TestClienteQueDesisteNaoFalhaOsDemais(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.delay.Store(int64(200 * time.Millisecond))
	ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
	defer cancel()
	request, _ := http.NewRequestWithContext(ctx, http.MethodGet, f.server.URL+target, nil)
	request.Header.Set("Authorization", "Bearer cabecalho.corpo.assinatura")
	if response, err := http.DefaultClient.Do(request); err == nil {
		response.Body.Close()
		t.Fatal("deveria ter desistido")
	}
	f.wantHit([]byte("png"))
	if f.asked.Load() != 1 {
		t.Errorf("%d perguntas", f.asked.Load())
	}
}

func TestLimitePorPessoa(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.grant.Store(strings.Replace(allowed, `"imagesPerMinute":100`, `"imagesPerMinute":2`, 1))
	now := time.Now()
	f.edge.tvi.limiter.now = func() time.Time { return now }
	f.wantHit([]byte("png"))
	f.wantHit([]byte("png"))
	// Outro token da mesma pessoa conta no mesmo limite.
	response, body := f.get(target, "Authorization", "Bearer renovado.x.y")
	if response.StatusCode != http.StatusTooManyRequests || response.Header.Get("Retry-After") != "60" ||
		!strings.Contains(body, "common.too_many_requests") || response.Header.Get("Cache-Control") != "no-store" {
		t.Errorf("resposta %d %v %s", response.StatusCode, response.Header, body)
	}
	now = now.Add(time.Minute)
	f.wantHit([]byte("png"))
}

func TestDemoraDaAPITambemELembrada(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.edge.tvi.grants.client.Timeout = 1200 * time.Millisecond
	f.delay.Store(int64(1500 * time.Millisecond))
	f.wantAPI("API lenta")
	started := time.Now()
	f.wantAPI("demora lembrada")
	if f.asked.Load() != 1 || time.Since(started) > 500*time.Millisecond {
		t.Errorf("%d perguntas; esperou %s", f.asked.Load(), time.Since(started))
	}
}

func TestPermissoesTemLimiteDeMemoria(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.later(0)
	f.wantHit([]byte("png"))
	entries := f.edge.tvi.grants.entries
	for i := len(entries); i < maxGrants; i++ {
		entries[sha256.Sum256([]byte(strconv.Itoa(i)))] = &grantEntry{until: f.edge.tvi.grants.now().Add(time.Second)}
	}
	response, _ := f.get(target, "Authorization", "Bearer mais.uma.pessoa")
	if response.StatusCode != http.StatusTeapot || f.asked.Load() != 1 || len(entries) != maxGrants {
		t.Errorf("sem espaço, a API decide: %d, %d perguntas, %d permissões", response.StatusCode, f.asked.Load(), len(entries))
	}
	f.wantHit([]byte("png")) // quem já tinha permissão não a perde
	f.later(time.Second)
	response, _ = f.get(target, "Authorization", "Bearer mais.uma.pessoa")
	if response.Header.Get("X-Cache") != "HIT" || len(entries) != 2 {
		t.Errorf("o que venceu deveria dar lugar: %d permissões", len(entries))
	}
}

func TestRepassePreservaARequisicao(t *testing.T) {
	f := newFixture(t)
	request, _ := http.NewRequest(http.MethodPost, f.server.URL+"/api/x?b=2&a=1;c&%zz", strings.NewReader("corpo"))
	request.Host = "tm1.lapig.iesa.ufg.br"
	for name, value := range map[string]string{"X-Forwarded-For": "200.1.2.3", "X-Forwarded-Proto": "https",
		"Authorization": "Basic eA==", "X-Request-ID": "abc"} {
		request.Header.Set(name, value)
	}
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(response.Body)
	got := f.lastAPI.Load()
	if response.StatusCode != http.StatusTeapot || string(body) != "api:corpo" || response.Header.Get("X-Error-Reason") != "da_api" {
		t.Errorf("resposta alterada: %d %q", response.StatusCode, body)
	}
	if got.Host != "tm1.lapig.iesa.ufg.br" || got.URL.RawQuery != "b=2&a=1;c&%zz" ||
		got.Header.Get("X-Forwarded-For") != "200.1.2.3" || got.Header.Get("X-Forwarded-Proto") != "https" ||
		got.Header.Get("Authorization") != "Basic eA==" || got.Header.Get("X-Request-ID") != "abc" {
		t.Errorf("requisição alterada: host %s, consulta %s, %v", got.Host, got.URL.RawQuery, got.Header)
	}
}

func TestSemEnderecoDoClienteUsaODaConexao(t *testing.T) {
	f := newFixture(t)
	f.get("/api/v1/campaigns")
	if got := f.lastAPI.Load().Header.Get("X-Forwarded-For"); got != "127.0.0.1" {
		t.Errorf("X-Forwarded-For = %q", got)
	}
}

func TestAPIForaDoAr(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("png"))
	f.wantHit([]byte("png"))
	f.api.Close()
	f.wantHit([]byte("png"))
	f.later(grantTTL)
	response, _ := f.get(target)
	if response.StatusCode != http.StatusServiceUnavailable || response.Header.Get("X-Error-Reason") != "api_unavailable" ||
		!strings.HasPrefix(response.Header.Get("Cache-Control"), "no-store") || response.Header.Get("Retry-After") != "2" {
		t.Errorf("resposta %d %v", response.StatusCode, response.Header)
	}
}

func TestTileRegravadoNaMesmaChave(t *testing.T) {
	f := newFixture(t)
	f.seed([]byte("antes"))
	f.wantHit([]byte("antes"))
	f.wantHit([]byte("antes"))
	f.seed([]byte("depois"))
	f.wantHit([]byte("depois"))
}

func TestMemoriaRespeitaOLimite(t *testing.T) {
	cache := newLRU(10)
	cache.put("a", "1", []byte("aaaa"), time.Time{})
	cache.put("b", "1", []byte("bbbb"), time.Time{})
	cache.get("a", "1", time.Now())
	cache.put("c", "1", []byte("cccc"), time.Time{})
	if cache.get("b", "1", time.Now()) != nil || cache.get("a", "1", time.Now()) == nil || cache.bytes() != 8 {
		t.Errorf("descartou o item errado; %d bytes", cache.bytes())
	}
	cache.put("d", "1", make([]byte, 11), time.Time{})
	if cache.get("a", "2", time.Now()) != nil || cache.bytes() != 4 {
		t.Errorf("digest antigo mantido; %d bytes", cache.bytes())
	}
}

func TestConfiguracao(t *testing.T) {
	for _, name := range []string{"S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_ACCESS_KEY_FILE", "S3_SECRET_KEY_FILE"} {
		t.Setenv(name, "")
	}
	t.Setenv("EDGE_LAYERS", "landsat, s2_harmonized")
	if _, err := loadConfig(); err == nil {
		t.Error("aceitou camadas sem credencial do S3")
	}
	t.Setenv("S3_ACCESS_KEY", "k")
	t.Setenv("S3_SECRET_KEY", "s")
	if c, err := loadConfig(); err != nil || len(c.layers) != 2 {
		t.Errorf("configuração válida recusada: %v", err)
	}
	t.Setenv("EDGE_LAYERS", "v1")
	if _, err := loadConfig(); err == nil {
		t.Error("aceitou camada desconhecida")
	}
	t.Setenv("EDGE_LAYERS", "")
	t.Setenv("S3_ACCESS_KEY", "")
	if c, err := loadConfig(); err != nil || len(c.layers) != 0 {
		t.Errorf("sem camadas o serviço deve só repassar: %v", err)
	}
}
