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
	target = "/api/layers/landsat/2900/4400/13?period=MONTH&year=2020&month=7&visparam=landsat-tvi-false"
	key    = "landsat_MONTH_2020_7_landsat-tvi-false_BEST_IMAGE/"
)

type object struct {
	data    []byte
	expires string
}

// fixture sobe um Valkey, um S3 e uma API falsos em volta do serviço real.
type fixture struct {
	t        *testing.T
	redis    *miniredis.Miniredis
	mu       sync.Mutex
	objects  map[string]object
	s3Reads  atomic.Int32
	s3Status atomic.Int32
	apiCalls atomic.Int32
	catalog  atomic.Int32 // status de /api/capabilities/; zero responde o catálogo
	lastAPI  atomic.Pointer[http.Request]
	api      *httptest.Server
	edge     *edge
	server   *httptest.Server
}

func newFixture(t *testing.T, layers ...string) *fixture {
	t.Helper()
	f := &fixture{t: t, redis: miniredis.RunT(t), objects: map[string]object{}}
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
	f.api = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/capabilities/" {
			if status := f.catalog.Load(); status != 0 {
				w.WriteHeader(int(status))
				return
			}
			io.WriteString(w, `{"collections":[{"name":"landsat","year":[2020],"period":["MONTH","WET"],"visparam":["landsat-tvi-false"]}]}`)
			return
		}
		f.apiCalls.Add(1)
		f.lastAPI.Store(r.Clone(context.Background()))
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("X-Error-Reason", "da_api")
		w.WriteHeader(http.StatusTeapot)
		fmt.Fprintf(w, "api:%s", body)
	}))
	t.Cleanup(f.api.Close)

	upstream, _ := url.Parse(f.api.URL)
	endpoint, _ := url.Parse(s3.URL)
	c := config{
		upstream: upstream, layers: layers, redisURL: "redis://" + f.redis.Addr(), s3Endpoint: endpoint,
		s3Bucket: "cache", s3AccessKey: "k", s3SecretKey: "s", cacheBytes: 1 << 20, maxTileBytes: 1 << 16,
		lookup: 2 * time.Second, origins: []string{"http://localhost:4200"},
	}
	store, err := newStore(c)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.redis.Close() })
	m, log, transport := newMetrics(), &throttledLog{}, newTransport()
	f.edge = &edge{layers: layers, origins: c.origins, lookup: c.lookup, metrics: m, log: log, store: store,
		catalog: newCatalog(upstream, &http.Client{Transport: transport}), proxy: newProxy(c, transport, m, log)}
	if err := f.edge.catalog.refresh(t.Context()); err != nil {
		t.Fatal(err)
	}
	f.server = httptest.NewServer(f.edge)
	t.Cleanup(f.server.Close)
	return f
}

func (f *fixture) tileKey() string {
	parsed, ok := parseTile(httptest.NewRequest(http.MethodGet, target, nil))
	if !ok || !strings.HasPrefix(parsed.key(), key) {
		f.t.Fatal("requisição de teste não reconhecida")
	}
	return parsed.key()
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
	response, body := f.get(target)
	if response.StatusCode != 200 || body != string(data) || response.Header.Get("X-Cache") != "HIT" {
		f.t.Fatalf("esperava acerto; veio %d %q", response.StatusCode, body)
	}
	return response
}

func (f *fixture) wantAPI(reason string) {
	f.t.Helper()
	before := f.apiCalls.Load()
	response, body := f.get(target)
	if response.StatusCode != http.StatusTeapot || body != "api:" || f.apiCalls.Load() != before+1 {
		f.t.Fatalf("%s: deveria ir para a API; veio %d %q", reason, response.StatusCode, body)
	}
}

func TestAcertoVemDoS3EDepoisDaMemoria(t *testing.T) {
	f := newFixture(t, "landsat")
	png := []byte("\x89PNG\r\n\x1a\nconteudo\n")
	f.seed(png)
	response := f.wantHit(png)
	f.wantHit(png)
	if f.s3Reads.Load() != 1 || f.apiCalls.Load() != 0 {
		t.Errorf("leituras S3 %d, chamadas à API %d", f.s3Reads.Load(), f.apiCalls.Load())
	}
	want := map[string]string{"Content-Type": "image/png", "Cache-Control": tileCacheControl, "Content-Length": strconv.Itoa(len(png))}
	for name, value := range want {
		if got := response.Header.Get(name); got != value {
			t.Errorf("%s = %q", name, got)
		}
	}
	if len(response.Header.Get("X-Request-ID")) != 36 || response.Header.Get("Access-Control-Allow-Credentials") != "" {
		t.Errorf("cabeçalhos inesperados: %v", response.Header)
	}
}

func TestIndiceMandaMesmoComBytesNaMemoria(t *testing.T) {
	f := newFixture(t, "landsat")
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
		"sem índice":           func(f *fixture) { f.redis.Del(name(f)) },
		"índice expirado":      func(f *fixture) { f.redis.HSet(name(f), "expires_at", unix(-time.Second)) },
		"índice sem validade":  func(f *fixture) { f.redis.HDel(name(f), "expires_at") },
		"validade inválida":    func(f *fixture) { f.redis.HSet(name(f), "expires_at", "nan") },
		"conteúdo divergente":  func(f *fixture) { f.redis.HSet(name(f), "content_sha256", digest([]byte("outro"))) },
		"ausência registrada":  func(f *fixture) { f.redis.Set("absence:"+f.tileKey(), "{}") },
		"objeto apagado":       func(f *fixture) { delete(f.objects, "tiles/ab/x.png") },
		"objeto expirado":      func(f *fixture) { f.objects["tiles/ab/x.png"] = object{[]byte("png"), unix(-time.Second)} },
		"objeto grande demais": func(f *fixture) { f.seed(bytes.Repeat([]byte("x"), 1<<16+1)) },
		"objeto vazio":         func(f *fixture) { f.seed(nil) },
		"S3 com erro":          func(f *fixture) { f.s3Status.Store(500) },
		"S3 negando acesso":    func(f *fixture) { f.s3Status.Store(403) },
		"Valkey fora do ar":    func(f *fixture) { f.redis.Close() },
		"visparam desativado": func(f *fixture) {
			f.edge.catalog.current.Store(&map[string]capability{"landsat": {Year: []int{2020}, Period: []string{"MONTH"}}})
		},
		"catálogo não carregado": func(f *fixture) { f.edge.catalog.current.Store(nil) },
		"camada não liberada":    func(f *fixture) { f.edge.layers = []string{"s2_harmonized"} },
		"nenhuma camada":         func(f *fixture) { f.edge.layers = nil },
	}
	for reason, change := range cases {
		t.Run(reason, func(t *testing.T) {
			t.Parallel()
			f := newFixture(t, "landsat")
			f.seed([]byte("png"))
			change(f)
			f.wantAPI(reason)
		})
	}
}

func TestIndiceSemDigestNaoUsaMemoria(t *testing.T) {
	f := newFixture(t, "landsat")
	f.seed([]byte("png"))
	f.redis.HDel("tile:"+f.tileKey(), "content_sha256")
	f.wantHit([]byte("png"))
	f.wantHit([]byte("png"))
	if f.s3Reads.Load() != 2 {
		t.Errorf("leituras S3: %d", f.s3Reads.Load())
	}
}

func TestCORSIgualAoDaAPI(t *testing.T) {
	f := newFixture(t, "landsat")
	f.seed([]byte("png"))
	for origin, allowed := range map[string]bool{
		"https://tvi.lapig.iesa.ufg.br": true, "https://lapig.iesa.ufg.br": true,
		"https://lapig-ufg.github.io": true, "http://localhost:4200": true,
		"https://lapig.iesa.ufg.br.exemplo.com": false, "http://tvi.lapig.iesa.ufg.br": false, "null": false,
	} {
		response, _ := f.get(target, "Origin", origin)
		got := response.Header.Get("Access-Control-Allow-Origin")
		if (got == origin) != allowed || (!allowed && got != "") {
			t.Errorf("%s: Allow-Origin %q", origin, got)
		}
		if response.Header.Get("Access-Control-Expose-Headers") != exposedHeaders {
			t.Errorf("%s: sem Expose-Headers", origin)
		}
	}
}

func TestRepassePreservaARequisicao(t *testing.T) {
	f := newFixture(t, "landsat")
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
		got.Header.Get("X-Forwarded-For") != "200.1.2.3, 127.0.0.1" || got.Header.Get("X-Forwarded-Proto") != "https" ||
		got.Header.Get("Authorization") != "Basic eA==" || got.Header.Get("X-Request-ID") != "abc" {
		t.Errorf("requisição alterada: host %s, consulta %s, %v", got.Host, got.URL.RawQuery, got.Header)
	}
}

func TestAPIForaDoArNaoDerrubaOCache(t *testing.T) {
	f := newFixture(t, "landsat")
	f.seed([]byte("png"))
	f.api.Close()
	f.wantHit([]byte("png"))
	response, _ := f.get("/api/outra", "Origin", "http://localhost:4200")
	if response.StatusCode != http.StatusServiceUnavailable || response.Header.Get("X-Error-Reason") != "api_unavailable" ||
		!strings.HasPrefix(response.Header.Get("Cache-Control"), "no-store") || response.Header.Get("Access-Control-Allow-Origin") == "" {
		t.Errorf("resposta %d %v", response.StatusCode, response.Header)
	}
}

func TestAPIQueFechaAsRotasFechaOCache(t *testing.T) {
	f := newFixture(t, "landsat")
	f.seed([]byte("png"))
	f.wantHit([]byte("png"))
	for _, status := range []int32{401, 403, 404, 410} {
		f.catalog.Store(status)
		if f.edge.catalog.refresh(t.Context()) == nil {
			t.Fatalf("status %d aceito como catálogo", status)
		}
		f.wantAPI(fmt.Sprintf("capacidades com status %d", status))
		f.catalog.Store(0)
		if err := f.edge.catalog.refresh(t.Context()); err != nil {
			t.Fatal(err)
		}
		f.wantHit([]byte("png"))
	}
	f.catalog.Store(503) // falha passageira não apaga o último catálogo
	f.edge.catalog.refresh(t.Context())
	f.wantHit([]byte("png"))
}

func TestTileRegravadoNaMesmaChave(t *testing.T) {
	f := newFixture(t, "landsat")
	f.seed([]byte("antes"))
	f.wantHit([]byte("antes"))
	f.wantHit([]byte("antes"))
	f.seed([]byte("depois"))
	f.wantHit([]byte("depois"))
}

func TestRequestIDForaDoFormatoETrocado(t *testing.T) {
	f := newFixture(t, "landsat")
	f.seed([]byte("png"))
	for id, keep := range map[string]bool{"abc-1:2.3_4": true, "a b": false, strings.Repeat("x", 129): false, "é": false} {
		response, _ := f.get(target, "X-Request-ID", id)
		if got := response.Header.Get("X-Request-ID"); (got == id) != keep || got == "" {
			t.Errorf("%q virou %q", id, got)
		}
	}
}

func TestMemoriaRespeitaOLimite(t *testing.T) {
	cache := newLRU(10)
	cache.put("a", "1", []byte("aaaa"))
	cache.put("b", "1", []byte("bbbb"))
	cache.get("a", "1")
	cache.put("c", "1", []byte("cccc"))
	if cache.get("b", "1") != nil || cache.get("a", "1") == nil || cache.bytes() != 8 {
		t.Errorf("descartou o item errado; %d bytes", cache.bytes())
	}
	cache.put("d", "1", make([]byte, 11))
	if cache.get("a", "2") != nil || cache.bytes() != 4 {
		t.Errorf("digest antigo mantido; %d bytes", cache.bytes())
	}
}

func TestConfiguracao(t *testing.T) {
	for _, name := range []string{"S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_ACCESS_KEY_FILE", "S3_SECRET_KEY_FILE", "TILES_V1_PUBLIC"} {
		t.Setenv(name, "")
	}
	t.Setenv("EDGE_PUBLIC_LAYERS", "landsat, s2_harmonized")
	if _, err := loadConfig(); err == nil {
		t.Error("aceitou camadas públicas sem credencial do S3")
	}
	t.Setenv("S3_ACCESS_KEY", "k")
	t.Setenv("S3_SECRET_KEY", "s")
	if c, err := loadConfig(); err != nil || len(c.layers) != 2 {
		t.Errorf("configuração válida recusada: %v", err)
	}
	for value, layers := range map[string]int{"true": 2, "True": 2, "1": 2, "": 2, "false": 0, "0": 0, "talvez": 0} {
		t.Setenv("TILES_V1_PUBLIC", value)
		if c, err := loadConfig(); err != nil || len(c.layers) != layers {
			t.Errorf("TILES_V1_PUBLIC=%q: %d camadas, erro %v", value, len(c.layers), err)
		}
	}
	t.Setenv("TILES_V1_PUBLIC", "")
	t.Setenv("EDGE_PUBLIC_LAYERS", "v1")
	if _, err := loadConfig(); err == nil {
		t.Error("aceitou camada desconhecida")
	}
	t.Setenv("EDGE_PUBLIC_LAYERS", "")
	t.Setenv("S3_ACCESS_KEY", "")
	if c, err := loadConfig(); err != nil || len(c.layers) != 0 {
		t.Errorf("sem camadas o serviço deve só repassar: %v", err)
	}
}
