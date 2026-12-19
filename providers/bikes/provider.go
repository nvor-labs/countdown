package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"sync"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
	"github.com/nvor-labs/countdown-api/go/countdownapi/keys"
	"github.com/redis/go-redis/v9"
)

const (
	every = time.Minute
	// minGap is the least time between two cycles when the subscriptions change, so a burst of saves is one cycle.
	minGap = 5 * time.Second
)

type store interface {
	SMembers(ctx context.Context, key string) *redis.StringSliceCmd
	Pipelined(ctx context.Context, fn func(redis.Pipeliner) error) ([]redis.Cmder, error)
}

type provider struct {
	rdb     store
	client  *http.Client
	systems []*system
	logger  *slog.Logger
	now     func() time.Time
}

func newProvider(rdb store, client *http.Client, configs []systemConfig, logger *slog.Logger) *provider {
	systems := make([]*system, len(configs))
	for i, c := range configs {
		systems[i] = &system{config: c}
	}
	return &provider{rdb: rdb, client: client, systems: systems, logger: logger, now: time.Now}
}

type wanted struct {
	member   string
	position countdownapi.BikePosition
}

// cycle reads the positions, reads the systems near them, and writes every position's value. Positions are never
// logged, nor put in an error: only how many.
func (p *provider) cycle(ctx context.Context) error {
	started := p.now()
	now := started.UTC().Truncate(time.Second)
	key := keys.Subscription(keys.SourceBikes)
	members, err := p.rdb.SMembers(ctx, key).Result()
	if err != nil {
		return fmt.Errorf("reading %s: %w", key, err)
	}
	var all []wanted
	for _, member := range members {
		position, err := parsePosition(member)
		if err != nil {
			continue
		}
		all = append(all, wanted{member: member, position: position})
	}
	if skipped := len(members) - len(all); skipped > 0 {
		p.logger.Warn("Skipped positions that aren't a latitude and a longitude", "skipped", skipped)
	}
	if len(all) == 0 {
		p.logger.Info("No bike-share positions to look around")
		return nil
	}
	positions := make([]countdownapi.BikePosition, len(all))
	for i, w := range all {
		positions[i] = w.position
	}

	read := p.read(ctx, positions, now)

	values := make([][]byte, len(all))
	for i, w := range all {
		values[i], err = json.Marshal(nearby(w.position, p.systems, now))
		if err != nil {
			return fmt.Errorf("encoding a position's value: %w", err)
		}
	}
	_, err = p.rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
		for i, w := range all {
			pipe.Set(ctx, keys.Bikes(w.member), values[i], keys.BikesTTL)
		}
		return nil
	})
	if err != nil {
		return fmt.Errorf("writing %d positions: %w", len(all), err)
	}
	p.logger.Info("Wrote the bike-share positions", "positions", len(all), "systems_read", read,
		"seconds", p.now().Sub(started).Round(time.Millisecond).Seconds())
	return nil
}

// read reads every system that's due, at once, and says how many it read. A system that fails is logged and keeps
// its last snapshot.
func (p *provider) read(ctx context.Context, positions []countdownapi.BikePosition, now time.Time) int {
	var wg sync.WaitGroup
	var mu sync.Mutex
	read := 0
	for _, s := range p.systems {
		if !s.due(positions, now) {
			continue
		}
		wg.Go(func() {
			if err := s.refresh(ctx, p.client, now); err != nil {
				p.logger.Warn("Couldn't read a bike-share system", "system", s.config.ID, "error", err.Error())
				return
			}
			mu.Lock()
			read++
			mu.Unlock()
		})
	}
	wg.Wait()
	return read
}

// run runs a cycle every minute, and soon after the subscriptions change, until ctx is done.
func (p *provider) run(ctx context.Context, changed <-chan struct{}) {
	for {
		started := p.now()
		if err := p.cycle(ctx); err != nil && ctx.Err() == nil {
			p.logger.Warn("A bike-share cycle failed; trying again next minute", "error", err.Error())
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(every - p.now().Sub(started)):
		case <-changed:
			select {
			case <-ctx.Done():
				return
			case <-time.After(minGap - p.now().Sub(started)):
			}
		}
	}
}

// listen tells changed whenever the broker says the subscriptions changed (keys.SubChanged).
func listen(ctx context.Context, rdb *redis.Client, changed chan<- struct{}, logger *slog.Logger) {
	sub := rdb.Subscribe(ctx, keys.SubChanged)
	defer func() { _ = sub.Close() }()
	forward(ctx, sub.Channel(), changed, logger)
}

func forward(ctx context.Context, messages <-chan *redis.Message, changed chan<- struct{}, logger *slog.Logger) {
	for {
		select {
		case <-ctx.Done():
			return
		case _, ok := <-messages:
			if !ok {
				if ctx.Err() == nil {
					logger.Warn("Stopped hearing of subscription changes; reading them every minute only",
						"channel", keys.SubChanged)
				}
				return
			}
			select {
			case changed <- struct{}{}:
			default:
			}
		}
	}
}
