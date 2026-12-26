package main

import (
	"encoding/json"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"
)

const (
	v2Target  = "/api/v2/layers/landsat/2900/4400/13?period=MONTH&year=2020&month=7&visparam=landsat-tvi-false"
	v2Allowed = `{"person":"pessoa","imagesPerMinute":100,"unlimited":false,"tokenSeconds":300,"layers":{"landsat":` +
		`{"years":{"start":1985,"end":2026},"periods":["MONTH","WET"],"visParams":["landsat-tvi-false"]}}}`
)

func newV2Fixture(t *testing.T) *fixture {
	f := newFixture(t)
	f.target = v2Target
	f.grant.Store(v2Allowed)
	f.seed([]byte("png"))
	return f
}

func TestV2EntregaComOsCabecalhosDaAPIDeTiles(t *testing.T) {
	f := newV2Fixture(t)
	response, body := f.get(v2Target, "Origin", "https://exemplo.org")
	if response.StatusCode != 200 || body != "png" || f.apiCalls.Load() != 0 || f.tilesCalls.Load() != 0 {
		t.Fatalf("esperava acerto; veio %d %q", response.StatusCode, body)
	}
	want := map[string]string{"Content-Type": "image/png", "Cache-Control": "private, no-store", "X-Cache": "HIT",
		"Vary": "Origin", "Access-Control-Allow-Origin": "https://exemplo.org", "Set-Cookie": ""}
	for name, value := range want {
		if got := response.Header.Get(name); got != value {
			t.Errorf("%s = %q", name, got)
		}
	}
	if path := f.lastAsk.Load().URL.Path; path != "/api/v2/tile-grant" {
		t.Errorf("perguntou em %s", path)
	}
	if response, _ := f.get(v2Target); response.Header.Get("Vary") != "" {
		t.Errorf("sem origem, Vary = %q", response.Header.Get("Vary"))
	}
}

func TestV2SemCertezaVaiParaAAPIDeTiles(t *testing.T) {
	cases := map[string]struct {
		target, header, grant string
		status                int32
	}{
		"outro provedor":           {target: v2Target + "&provider=stac&campaign_id=x"},
		"miniatura":                {target: v2Target + "&lon=-49&lat=-16"},
		"mediana":                  {target: v2Target + "&compositeMode=MEDIAN"},
		"imagem a refazer":         {header: "X-Tile-Refresh"},
		"camada desconhecida":      {target: strings.Replace(v2Target, "landsat/", "outra/", 1)},
		"camada fora da permissão": {target: "/api/v2/layers/s2_harmonized/2900/4400/13?period=WET&year=2020&visparam=tvi-red"},
		"zoom alto":                {target: strings.Replace(v2Target, "/13?", "/19?", 1)},
		"coluna fora do mundo":     {target: strings.Replace(v2Target, "2900", "8192", 1)},
		"visualização omitida":     {target: strings.Replace(v2Target, "&visparam=landsat-tvi-false", "", 1)},
		"ano fora":                 {target: strings.Replace(v2Target, "2020", "1984", 1)},
		"outra rota da V2":         {target: "/api/v2/capabilities/"},
		"permissão pela borda":     {target: "/api/v2/tile-grant?x=1"},
		"token recusado":           {status: 401},
		"versão sem permissão":     {status: 403},
		"API com erro":             {status: 500},
		"permissão sem limite":     {grant: strings.Replace(v2Allowed, `"imagesPerMinute":100,`, "", 1)},
		"permissão sem camadas":    {grant: `{"person":"p","imagesPerMinute":1}`},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			f := newV2Fixture(t)
			f.refusal.Store(c.status)
			if c.grant != "" {
				f.grant.Store(c.grant)
			}
			target, headers := v2Target, []string{}
			if c.target != "" {
				target = c.target
			}
			if c.header != "" {
				headers = []string{c.header, "1"}
			}
			response, body := f.get(target, headers...)
			if response.StatusCode != http.StatusTeapot || body != "tiles:" || f.tilesCalls.Load() != 1 || f.apiCalls.Load() != 0 {
				t.Errorf("veio %d %q", response.StatusCode, body)
			}
			if got := f.lastTiles.Load().URL.RequestURI(); got != target {
				t.Errorf("repassou %s", got)
			}
		})
	}
}

func TestContaSemCamadasNaoEPerguntadaDeNovo(t *testing.T) {
	f := newV2Fixture(t)
	f.later(0)
	f.grant.Store(`{"person":"p","imagesPerMinute":1,"layers":{}}`)
	for range 2 {
		if response, _ := f.get(v2Target); response.StatusCode != http.StatusTeapot {
			t.Errorf("veio %d", response.StatusCode)
		}
		f.later(2 * grantRetry)
	}
	if f.asked.Load() != 1 {
		t.Errorf("%d perguntas", f.asked.Load())
	}
}

func TestV2DesligadaSegueParaAAPIDoTVI(t *testing.T) {
	f := newV2Fixture(t)
	f.edge.tiles = nil
	f.wantAPI("V2 desligada")
}

func TestV2UsaAsMesmasChavesDaPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/contract.json")
	if err != nil {
		t.Fatal(err)
	}
	var c contract
	if err := json.Unmarshal(raw, &c); err != nil {
		t.Fatal(err)
	}
	for _, item := range c.Tiles {
		place, query, _ := strings.Cut(item.Path, "?")
		zxy := strings.Split(place, "/")
		parsed, from, ok := parseV2Tile(tileRequest("/api/v2/layers/" + item.Layer + "/" + zxy[1] + "/" + zxy[2] + "/" + zxy[0] + "?" + query))
		given := permission{VisParams: []string{parsed.visparam}, Periods: []string{"WET", "DRY", "MONTH"}}
		given.Years.End = 2100
		parsed, permitted := parsed.allowed(&grant{Layers: map[string]permission{item.Layer: given}})
		if !ok || !permitted || from != "/api/v2" || parsed.key() != item.Key {
			t.Errorf("%s: %s, esperava %s", item.Path, parsed.key(), item.Key)
		}
	}
}

func TestV2LimitaAPessoaENaoAContaDeServico(t *testing.T) {
	f := newV2Fixture(t)
	f.grant.Store(strings.Replace(v2Allowed, ":100", ":1", 1))
	f.wantHit([]byte("png"))
	response, body := f.get(v2Target)
	if response.StatusCode != http.StatusTooManyRequests || response.Header.Get("Retry-After") == "" ||
		response.Header.Get("Cache-Control") != "private, no-store" || body != `{"error":"Rate limit exceeded: 1 per 1 minute"}` {
		t.Errorf("resposta %d %v %s", response.StatusCode, response.Header, body)
	}
	f.grant.Store(strings.Replace(strings.Replace(v2Allowed, ":100", ":1", 1), `"unlimited":false`, `"unlimited":true`, 1))
	for range 3 {
		if response, _ := f.get(v2Target, "Authorization", "Bearer conta.de.servico"); response.StatusCode != 200 {
			t.Errorf("conta de serviço limitada: %d", response.StatusCode)
		}
	}
}

func TestPermissaoNaoPassaDoToken(t *testing.T) {
	f := newV2Fixture(t)
	f.later(0)
	f.grant.Store(strings.Replace(v2Allowed, `"tokenSeconds":300`, `"tokenSeconds":1.5`, 1))
	f.wantHit([]byte("png"))
	f.refusal.Store(401)
	f.later(1499 * time.Millisecond)
	f.wantHit([]byte("png"))
	f.later(time.Millisecond)
	if response, _ := f.get(v2Target); response.StatusCode != http.StatusTeapot {
		t.Errorf("token vencido atendido: %d", response.StatusCode)
	}
}

func TestPermissaoERenovadaSemEspera(t *testing.T) {
	f := newV2Fixture(t)
	f.later(0)
	f.wantHit([]byte("png"))
	f.delay.Store(int64(300 * time.Millisecond))
	f.later(grantRenew)
	started := time.Now()
	for range 5 {
		f.wantHit([]byte("png"))
	}
	if time.Since(started) > 250*time.Millisecond {
		t.Errorf("esperou %s pela renovação", time.Since(started))
	}
	time.Sleep(400 * time.Millisecond)
	f.later(grantTTL - grantRenew) // a primeira permissão já venceu
	f.wantHit([]byte("png"))
	if f.asked.Load() != 2 {
		t.Errorf("%d perguntas", f.asked.Load())
	}
}

func TestRenovacaoComFalhaMantemAPermissaoAteOPrazo(t *testing.T) {
	f := newV2Fixture(t)
	f.later(0)
	f.wantHit([]byte("png"))
	f.refusal.Store(500)
	f.later(grantRenew)
	f.wantHit([]byte("png"))
	time.Sleep(100 * time.Millisecond)
	f.wantHit([]byte("png"))
	f.later(grantTTL - grantRenew)
	if response, _ := f.get(v2Target); response.StatusCode != http.StatusTeapot {
		t.Errorf("permissão vencida atendida: %d", response.StatusCode)
	}
}

func TestRecusaNaRenovacaoValeNaHora(t *testing.T) {
	f := newV2Fixture(t)
	f.later(0)
	f.wantHit([]byte("png"))
	f.refusal.Store(403)
	f.later(grantRenew)
	f.wantHit([]byte("png"))
	time.Sleep(100 * time.Millisecond)
	if response, _ := f.get(v2Target); response.StatusCode != http.StatusTeapot {
		t.Errorf("acesso retirado e ainda atendido: %d", response.StatusCode)
	}
}

func TestConfiguracaoDaV2(t *testing.T) {
	t.Setenv("EDGE_LAYERS", "")
	if c, err := loadConfig(); err != nil || c.tilesUpstream != nil {
		t.Errorf("a V2 só liga com endereço: %v", err)
	}
	t.Setenv("EDGE_TILES_UPSTREAM", "http://tile:8080")
	if c, err := loadConfig(); err != nil || c.tilesUpstream.Host != "tile:8080" {
		t.Errorf("endereço válido recusado: %v", err)
	}
	t.Setenv("EDGE_TILES_UPSTREAM", "tile:8080")
	if _, err := loadConfig(); err == nil {
		t.Error("aceitou endereço sem http")
	}
}
