package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
)

type contract struct {
	Tiles []struct{ Layer, Path, Key string }
}

func tileRequest(target string) *http.Request {
	request := httptest.NewRequest(http.MethodGet, target, nil)
	request.Header.Set("Authorization", "Bearer a.b.c")
	return request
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
	if len(c.Tiles) < 500 {
		t.Fatalf("contrato incompleto: %d casos", len(c.Tiles))
	}
	for _, item := range c.Tiles {
		parsed, from, ok := parseTile(tileRequest(source + "/tiles/" + item.Path))
		given := &grant{Layer: item.Layer, permission: permission{VisParams: []string{parsed.visparam}, Periods: []string{"WET", "DRY", "MONTH"}}}
		given.Years.End = 2100
		parsed, permitted := parsed.allowed(given)
		if !ok || !permitted || from != source {
			t.Errorf("%s não reconhecido", item.Path)
		} else if key := parsed.key(); key != item.Key {
			t.Errorf("%s\n go     %s\n python %s", item.Path, key, item.Key)
		}
	}
}

func TestVisualizacaoOmitidaUsaADaFonte(t *testing.T) {
	parsed, _, ok := parseTile(tileRequest(source + "/tiles/13/2900/4400?period=DRY&year=2020"))
	given := &grant{Layer: "s2_harmonized", permission: permission{VisParams: []string{"tvi-red"}, DefaultVisParam: "tvi-red", Periods: []string{"DRY"}}}
	given.Years.Start, given.Years.End = 2020, 2020
	parsed, permitted := parsed.allowed(given)
	if !ok || !permitted || parsed.visparam != "tvi-red" || parsed.mode != "" {
		t.Errorf("%+v", parsed)
	}
	given.DefaultVisParam = ""
	parsed.visparam = ""
	if _, permitted := parsed.allowed(given); permitted {
		t.Error("sem visualização padrão, quem decide é a API")
	}
	composed, _, _ := parseTile(tileRequest(source + "/tiles/13/2900/4400?period=DRY&year=2020&compositeMode=MOSAIC&visparam=tvi-red"))
	if _, permitted := composed.allowed(given); permitted {
		t.Error("só a camada Landsat tem composição")
	}
}

func TestSoReconheceAFormaExata(t *testing.T) {
	const base = source + "/tiles/13/2900/4400"
	const query = "?period=MONTH&year=2020&month=7&visparam=landsat-tvi-false"
	if _, _, ok := parseTile(tileRequest(base + query)); !ok {
		t.Fatal("forma do aplicativo não reconhecida")
	}
	refused := map[string]string{
		"ponto de inspeção":     base + query + "&pointId=6f1d3c1e-0b5a-4a53-9c0e-0d8a4f0b7a11",
		"mediana":               base + query + "&compositeMode=MEDIAN",
		"rota pública antiga":   "/api/layers/landsat/2900/4400/13" + query,
		"rota do tiles":         "/api/v2/layers/landsat/2900/4400/13" + query,
		"cenas":                 source + "/scenes/13/2900/4400" + query,
		"Earth Engine":          source + "/gee-tiles/13/2900/4400" + query,
		"permissão":             source + "/tile-grant",
		"campanha inválida":     "/api/v1/campaigns/x/sources/0b9c2f7e-6a51-4c0d-8f34-2f1f0a6f2b10/tiles/13/2900/4400" + query,
		"caminho em caixa alta": "/API/v1" + base[len("/api/v1"):] + query,
		"parâmetro novo":        base + query + "&token=abc",
		"parâmetro repetido":    base + query + "&year=2021",
		"parâmetro vazio":       base + "?period=WET&year=2020&visparam=",
		"sem ano":               base + "?period=MONTH&month=7&visparam=v",
		"sem período":           base + "?year=2020&month=7&visparam=v",
		"mensal sem mês":        base + "?period=MONTH&year=2020&visparam=v",
		"mês 13":                base + "?period=MONTH&year=2020&month=13&visparam=v",
		"ano com sinal":         base + "?period=MONTH&year=%2B2020&month=7&visparam=v",
		"período desconhecido":  base + "?period=YEAR&year=2020&month=7&visparam=v",
		"composição inválida":   base + query + "&compositeMode=X",
		"zoom baixo":            source + "/tiles/5/1/1" + query,
		"zoom alto":             source + "/tiles/19/1/1" + query,
		"coluna fora do mundo":  source + "/tiles/13/8192/4400" + query,
		"coluna negativa":       source + "/tiles/13/-1/4400" + query,
		"zero à esquerda":       source + "/tiles/13/02900/4400" + query,
		"barra final":           base + "/" + query,
		"barra codificada":      source + "/tiles/13%2F2900/4400" + query,
		"consulta malformada":   base + query + "&%zz",
		"ponto e vírgula":       base + query + ";x=1",
	}
	for name, target := range refused {
		request := tileRequest("/")
		parsed, err := request.URL.Parse(target)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		request.URL = parsed
		if _, _, ok := parseTile(request); ok {
			t.Errorf("%s: %s deveria ir para a API", name, target)
		}
	}
	post := tileRequest(base + query)
	post.Method = http.MethodPost
	anonymous := tileRequest(base + query)
	anonymous.Header.Del("Authorization")
	double := tileRequest(base + query)
	double.Header.Add("Authorization", "Bearer d.e.f")
	basic := tileRequest(base + query)
	basic.Header.Set("Authorization", "Basic eA==")
	for name, request := range map[string]*http.Request{"POST": post, "sem token": anonymous, "dois tokens": double, "outro esquema": basic} {
		if _, _, ok := parseTile(request); ok {
			t.Errorf("%s deveria ir para a API", name)
		}
	}
}
