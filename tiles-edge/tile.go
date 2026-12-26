package main

import (
	"fmt"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strconv"
)

// tile é uma imagem que a API de tiles responderia a partir de uma única chave canônica.
type tile struct {
	layer, period, visparam, mode string
	x, y, z, year, month          int
}

const uuidPattern = `[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}`

var (
	tilePath = regexp.MustCompile(`^(/api/v1/campaigns/` + uuidPattern + `/sources/` + uuidPattern + `)` +
		`/tiles/(0|[1-9][0-9]?)/(0|[1-9][0-9]{0,6})/(0|[1-9][0-9]{0,6})$`)
	v2Path   = regexp.MustCompile(`^/api/v2/layers/(landsat|s2_harmonized)/(0|[1-9][0-9]{0,6})/(0|[1-9][0-9]{0,6})/(0|[1-9][0-9]?)$`)
	bearer   = regexp.MustCompile(`^(?i:Bearer) [A-Za-z0-9._-]+$`)
	fourYear = regexp.MustCompile(`^[1-9][0-9]{3}$`)
	twoMonth = regexp.MustCompile(`^(0?[1-9]|1[0-2])$`)
)

// parseTile lê o pedido da inspeção do TVI e devolve também o caminho da fonte, em que se pergunta
// a permissão.
func parseTile(r *http.Request) (t tile, source string, ok bool) {
	parts := tilePath.FindStringSubmatch(r.URL.Path)
	if parts == nil {
		return t, "", false
	}
	t, ok = readTile(r, "", parts[3], parts[4], parts[2])
	return t, parts[1], ok
}

// parseV2Tile lê o pedido feito direto à API de tiles. X-Tile-Refresh pede que a imagem guardada seja
// refeita, o que só ela faz.
func parseV2Tile(r *http.Request) (t tile, source string, ok bool) {
	parts := v2Path.FindStringSubmatch(r.URL.Path)
	if parts == nil || len(r.Header.Values("X-Tile-Refresh")) > 0 {
		return t, "", false
	}
	t, ok = readTile(r, parts[1], parts[2], parts[3], parts[4])
	return t, "/api/v2", ok
}

// readTile só reconhece a forma exata que os clientes usam. Qualquer outra (parâmetro desconhecido
// ou repetido, ponto de inspeção, outro provedor, número fora do padrão, falta de token) devolve
// false e segue para a API, que decide.
func readTile(r *http.Request, layer, x, y, z string) (t tile, ok bool) {
	t.layer = layer
	if r.Method != http.MethodGet || r.URL.RawPath != "" {
		return t, false
	}
	if tokens := r.Header.Values("Authorization"); len(tokens) != 1 || !bearer.MatchString(tokens[0]) {
		return t, false
	}
	t.z, _ = strconv.Atoi(z)
	t.x, _ = strconv.Atoi(x)
	t.y, _ = strconv.Atoi(y)
	if t.z < 6 || t.z > 18 || t.x >= 1<<t.z || t.y >= 1<<t.z {
		return t, false
	}
	query, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return t, false
	}
	for name, values := range query {
		if len(values) != 1 || values[0] == "" {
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
			if value != "BEST_IMAGE" && value != "MOSAIC" {
				return t, false
			}
			t.mode = value
		default:
			return t, false
		}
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
	return t, t.year != 0
}

// allowed completa a imagem com o que a permissão define e confere se ela a alcança.
func (t tile) allowed(g *grant) (tile, bool) {
	given := g.permission
	if t.layer == "" {
		t.layer = g.Layer
	} else if permission, ok := g.Layers[t.layer]; ok {
		given = permission
	} else {
		return t, false
	}
	if t.visparam == "" {
		t.visparam = given.DefaultVisParam
	}
	if t.layer == "landsat" {
		if t.mode == "" {
			t.mode = "BEST_IMAGE"
		}
	} else if t.mode != "" {
		return t, false
	}
	return t, t.year >= given.Years.Start && t.year <= given.Years.End &&
		slices.Contains(given.Periods, t.period) && slices.Contains(given.VisParams, t.visparam)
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
