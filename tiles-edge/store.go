package main

import (
	"container/list"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"
	"github.com/redis/go-redis/v9"
)

// errMiss: não há acerto certo. Não é falha; a API resolve (outra chave, recuperação do
// índice, ausência comprovada ou geração).
var errMiss = errors.New("sem acerto de cache")

// store lê o mesmo cache que a API Python escreve (app/cache/cache_hybrid.py). Só lê.
type store struct {
	redis    *redis.Client
	s3       *minio.Core
	bucket   string
	maxBytes int64
	reads    chan struct{}
	local    *lru
	now      func() time.Time
}

func newStore(c config) (*store, error) {
	options, err := redis.ParseURL(c.redisURL)
	if err != nil {
		return nil, fmt.Errorf("REDIS_URL: %w", err)
	}
	options.DialTimeout, options.ReadTimeout, options.WriteTimeout = time.Second, time.Second, time.Second
	options.PoolSize, options.MaxRetries = 100, 1
	s3, err := minio.NewCore(c.s3Endpoint.Host, &minio.Options{
		Creds:  credentials.NewStaticV4(c.s3AccessKey, c.s3SecretKey, ""),
		Secure: c.s3Endpoint.Scheme == "https",
		Region: "us-east-1", // evita uma consulta de região; o SeaweedFS a ignora
		Transport: &http.Transport{
			DialContext:           (&net.Dialer{Timeout: 2 * time.Second}).DialContext,
			ResponseHeaderTimeout: 5 * time.Second,
			MaxIdleConnsPerHost:   64,
			IdleConnTimeout:       60 * time.Second,
			DisableCompression:    true,
		},
	})
	if err != nil {
		return nil, fmt.Errorf("S3_ENDPOINT: %w", err)
	}
	return &store{
		redis: redis.NewClient(options), s3: s3, bucket: c.s3Bucket, maxBytes: c.maxTileBytes,
		reads: make(chan struct{}, 64), local: newLRU(c.cacheBytes), now: time.Now,
	}, nil
}

// get devolve o PNG e se ele veio da memória. O índice é consultado sempre, então apagar ou
// expirar um tile vale na hora, mesmo que os bytes ainda estejam aqui.
//
// Os registros gravados por versões antigas da API não trazem validade nem soma. Neles, como na API,
// a prova de validade é o prazo do próprio registro no Valkey.
func (s *store) get(ctx context.Context, key string) (data []byte, local bool, err error) {
	pipe := s.redis.Pipeline()
	index := pipe.HGetAll(ctx, "tile:"+key)
	absence := pipe.Exists(ctx, "absence:"+key)
	remaining := pipe.PTTL(ctx, "tile:"+key)
	if _, err := pipe.Exec(ctx); err != nil {
		return nil, false, fmt.Errorf("índice: %w", err)
	}
	meta := index.Val()
	now := s.now()
	expiry, ok := now.Add(remaining.Val()), remaining.Val() > 0
	if value, stated := meta["expires_at"]; stated {
		expiry, ok = parseExpiry(value)
	}
	// Com marca de ausência, a API valida a imagem antes de escolher entre as duas.
	if absence.Val() > 0 || meta["s3_key"] == "" || !ok || !expiry.After(now) {
		return nil, false, errMiss
	}
	digest := meta["content_sha256"]
	// A versão muda sempre que a imagem é regravada; sem ela, a memória não tem como saber.
	version := digest
	if created := meta["created"]; digest == "" && created != "" {
		version = strings.Join([]string{meta["s3_key"], meta["size"], created}, "\x00")
	}
	if version != "" {
		if data := s.local.get(key, version, now); data != nil {
			return data, true, nil
		}
	}
	data, until, err := s.download(ctx, meta["s3_key"])
	if err != nil {
		return nil, false, err
	}
	if digest != "" {
		if sum := sha256.Sum256(data); digest != hex.EncodeToString(sum[:]) {
			return nil, false, fmt.Errorf("objeto difere do índice")
		}
	}
	if version != "" {
		s.local.put(key, version, data, until)
	}
	return data, false, nil
}

// download devolve o objeto e até quando ele vale; sem validade gravada nele, vale a do índice.
func (s *store) download(ctx context.Context, name string) (data []byte, until time.Time, err error) {
	select {
	case s.reads <- struct{}{}:
		defer func() { <-s.reads }()
	case <-ctx.Done():
		return nil, until, ctx.Err()
	}
	body, info, _, err := s.s3.GetObject(ctx, s.bucket, name, minio.GetObjectOptions{})
	if err != nil {
		if minio.ToErrorResponse(err).StatusCode == http.StatusNotFound {
			return nil, until, errMiss
		}
		return nil, until, fmt.Errorf("armazenamento: %w", err)
	}
	defer body.Close()
	// A validade gravada no objeto também vale, como na API.
	for name, value := range info.UserMetadata {
		if strings.EqualFold(name, "expires_at") {
			var ok bool
			if until, ok = parseExpiry(value); !ok || !until.After(s.now()) {
				return nil, until, errMiss
			}
		}
	}
	if info.Size > s.maxBytes {
		return nil, until, errMiss
	}
	data, err = io.ReadAll(io.LimitReader(body, s.maxBytes+1))
	if err != nil {
		return nil, until, fmt.Errorf("armazenamento: %w", err)
	}
	if len(data) == 0 || int64(len(data)) > s.maxBytes || (info.Size >= 0 && int64(len(data)) != info.Size) {
		return nil, until, errMiss
	}
	return data, until, nil
}

func parseExpiry(value string) (time.Time, bool) {
	seconds, err := strconv.ParseFloat(value, 64)
	if err != nil || math.IsNaN(seconds) || math.IsInf(seconds, 0) || math.Abs(seconds) > 1e12 {
		return time.Time{}, false
	}
	return time.UnixMilli(int64(seconds * 1000)), true
}

type lruItem struct {
	key, version string
	data         []byte
	until        time.Time // zero: sem validade própria
}

// lru guarda os tiles usados há menos tempo, limitado pela soma dos bytes.
type lru struct {
	mu        sync.Mutex
	order     *list.List
	items     map[string]*list.Element
	size, max int64
}

func newLRU(max int64) *lru {
	return &lru{order: list.New(), items: map[string]*list.Element{}, max: max}
}

func (c *lru) get(key, version string, now time.Time) []byte {
	c.mu.Lock()
	defer c.mu.Unlock()
	element, ok := c.items[key]
	if !ok {
		return nil
	}
	item := element.Value.(*lruItem)
	if item.version != version || !item.until.IsZero() && !item.until.After(now) {
		c.remove(element)
		return nil
	}
	c.order.MoveToFront(element)
	return item.data
}

func (c *lru) put(key, version string, data []byte, until time.Time) {
	if int64(len(data)) > c.max {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if element, ok := c.items[key]; ok {
		c.remove(element)
	}
	c.items[key] = c.order.PushFront(&lruItem{key, version, data, until})
	c.size += int64(len(data))
	for c.size > c.max {
		c.remove(c.order.Back())
	}
}

func (c *lru) remove(element *list.Element) {
	item := c.order.Remove(element).(*lruItem)
	delete(c.items, item.key)
	c.size -= int64(len(item.data))
}

func (c *lru) bytes() int64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.size
}
