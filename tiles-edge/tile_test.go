package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
)

type contract struct {
	CacheControl  string `json:"cache_control"`
	ExposeHeaders string `json:"expose_headers"`
	OriginRegex   string `json:"origin_regex"`
	Tiles         []struct{ URL, Key string }
}

func TestContratoComAPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/contract.json")
	if err != nil {
		t.Fatal(err)
	}
	var c contract
	if err := json.Unmarshal(raw, &c); err != nil {
		t.Fatal(err)
	}
	if c.CacheControl != tileCacheControl || c.ExposeHeaders != exposedHeaders || c.OriginRegex != originPattern {
		t.Error("cabeçalhos ou origens divergem da API")
	}
	if len(c.Tiles) < 500 {
		t.Fatalf("contrato incompleto: %d casos", len(c.Tiles))
	}
	for _, item := range c.Tiles {
		parsed, ok := parseTile(httptest.NewRequest(http.MethodGet, item.URL, nil))
		if !ok {
			t.Errorf("%s não reconhecido", item.URL)
		} else if key := parsed.key(); key != item.Key {
			t.Errorf("%s\n go     %s\n python %s", item.URL, key, item.Key)
		}
	}
}

func TestSoReconheceAFormaExata(t *testing.T) {
	const base = "/api/layers/landsat/2900/4400/13"
	const query = "?period=MONTH&year=2020&month=7&visparam=landsat-tvi-false"
	refused := map[string]string{
		"provider stac":         base + query + "&provider=stac&campaign_id=x",
		"provider inspace":      base + query + "&provider=inspace&lon=-49&lat=-16&half_window=3",
		"composição da V2":      base + query + "&compositeMode=MEDIAN",
		"rota da V2":            "/api/v2/layers/landsat/2900/4400/13" + query,
		"parâmetro novo":        base + query + "&token=abc",
		"parâmetro repetido":    base + query + "&year=2021",
		"sem ano":               base + "?period=MONTH&month=7&visparam=v",
		"sem visparam":          base + "?period=MONTH&month=7&year=2020",
		"sem período":           base + "?year=2020&month=7&visparam=v",
		"mensal sem mês":        base + "?period=MONTH&year=2020&visparam=v",
		"mês 13":                base + "?period=MONTH&year=2020&month=13&visparam=v",
		"ano com sinal":         base + "?period=MONTH&year=%2B2020&month=7&visparam=v",
		"período desconhecido":  base + "?period=YEAR&year=2020&month=7&visparam=v",
		"composição inválida":   base + query + "&compositeMode=X",
		"composição no s2":      "/api/layers/s2_harmonized/2900/4400/13" + query + "&compositeMode=MOSAIC",
		"zoom baixo":            "/api/layers/landsat/1/1/5" + query,
		"zoom alto":             "/api/layers/landsat/1/1/19" + query,
		"coluna fora do mundo":  "/api/layers/landsat/8192/4400/13" + query,
		"coluna negativa":       "/api/layers/landsat/-1/4400/13" + query,
		"zero à esquerda":       "/api/layers/landsat/02900/4400/13" + query,
		"barra final":           base + "/" + query,
		"barra codificada":      "/api/layers/landsat%2F2900/4400/13" + query,
		"consulta malformada":   base + query + "&%zz",
		"outra rota":            "/api/capabilities/" + query,
		"ponto e vírgula":       base + query + ";x=1",
		"rota de mesmo formato": "/api/layers/stac/inspection/1/2" + query,
	}
	for name, target := range refused {
		request := httptest.NewRequest(http.MethodGet, "/", nil)
		parsed, err := request.URL.Parse(target)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		request.URL = parsed
		if got, ok := parseTile(request); ok && got.layer == "landsat" || ok && got.layer == "s2_harmonized" {
			t.Errorf("%s: %s deveria ir para a API", name, target)
		}
	}
	post := httptest.NewRequest(http.MethodPost, base+query, nil)
	logged := httptest.NewRequest(http.MethodGet, base+query, nil)
	logged.Header.Set("Authorization", "Bearer x")
	for name, request := range map[string]*http.Request{"POST": post, "com credencial": logged} {
		if _, ok := parseTile(request); ok {
			t.Errorf("%s deveria ir para a API", name)
		}
	}
}
