package main

import (
	"fmt"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
)

// tile é uma requisição que a API Python responderia a partir de uma única chave canônica.
type tile struct {
	layer, period, visparam, mode string
	x, y, z, year, month          int
}

const tilePrefix = "/api/layers/"

var (
	integer  = regexp.MustCompile(`^(0|[1-9][0-9]{0,6})$`)
	fourYear = regexp.MustCompile(`^[1-9][0-9]{3}$`)
	twoMonth = regexp.MustCompile(`^(0?[1-9]|1[0-2])$`)
)

// parseTile só reconhece a forma exata que os clientes usam. Qualquer outra (parâmetro
// desconhecido ou repetido, `provider`, `campaign_id`, credencial, número fora do padrão)
// devolve false e segue para a API, que decide.
func parseTile(r *http.Request) (tile, bool) {
	var t tile
	if r.Method != http.MethodGet || r.Header.Get("Authorization") != "" || r.URL.RawPath != "" {
		return t, false
	}
	rest, ok := strings.CutPrefix(r.URL.Path, tilePrefix)
	parts := strings.Split(rest, "/")
	if !ok || len(parts) != 4 {
		return t, false
	}
	t.layer = parts[0]
	for i, target := range []*int{&t.x, &t.y, &t.z} {
		if !integer.MatchString(parts[i+1]) {
			return t, false
		}
		*target, _ = strconv.Atoi(parts[i+1])
	}
	if t.z < 6 || t.z > 18 || t.x >= 1<<t.z || t.y >= 1<<t.z {
		return t, false
	}
	query, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return t, false
	}
	for name, values := range query {
		if len(values) != 1 {
			return t, false
		}
		value := values[0]
		switch name {
		case "period":
			t.period = value
		case "visparam":
			t.visparam = value
		case "year":
			if !fourYear.MatchString(value) {
				return t, false
			}
			t.year, _ = strconv.Atoi(value)
		case "month":
			if !twoMonth.MatchString(value) {
				return t, false
			}
			t.month, _ = strconv.Atoi(value)
		case "compositeMode":
			if t.layer != "landsat" || (value != "BEST_IMAGE" && value != "MOSAIC") {
				return t, false
			}
			t.mode = value
		default:
			return t, false
		}
	}
	// Ano, período e visparam omitidos dependem de padrões da API; não são adivinhados aqui.
	if t.year == 0 || t.visparam == "" {
		return t, false
	}
	switch t.period {
	case "MONTH":
		if t.month == 0 {
			return t, false
		}
	case "WET", "DRY":
		t.month = 0 // a chave canônica das estações não depende do mês
	default:
		return t, false
	}
	if t.layer == "landsat" && t.mode == "" {
		t.mode = "BEST_IMAGE"
	}
	return t, true
}

// key reproduz build_tile_cache_keys(...).png, de app/cache/keys.py.
func (t tile) key() string {
	prefix := fmt.Sprintf("%s_%s_%d_%d_%s", t.layer, t.period, t.year, t.month, t.visparam)
	if t.layer == "landsat" {
		prefix += "_" + t.mode
	}
	lat, lon := t.corner()
	return fmt.Sprintf("%s/%s/%d/%d_%d.png", prefix, geohash3(lat, lon), t.z, t.x, t.y)
}

// corner reproduz tile2goehashBBOX, de app/services/tile.py, na mesma ordem de operações.
func (t tile) corner() (lat, lon float64) {
	n := math.Exp2(float64(t.z))
	lon = float64(t.x)/n*360 - 180
	lat = math.Atan(math.Sinh(math.Pi*(1-2*float64(t.y)/n))) * (180 / math.Pi)
	return lat, lon
}

const geohashAlphabet = "0123456789bcdefghjkmnpqrstuvwxyz"

func geohash3(lat, lon float64) string {
	latRange, lonRange := [2]float64{-90, 90}, [2]float64{-180, 180}
	var out [3]byte
	for i := range out {
		index := 0
		for bit := range 5 {
			bounds, value := &latRange, lat
			if (i*5+bit)%2 == 0 {
				bounds, value = &lonRange, lon
			}
			middle := (bounds[0] + bounds[1]) / 2
			index <<= 1
			if value >= middle {
				index |= 1
				bounds[0] = middle
			} else {
				bounds[1] = middle
			}
		}
		out[i] = geohashAlphabet[index]
	}
	return string(out[:])
}
