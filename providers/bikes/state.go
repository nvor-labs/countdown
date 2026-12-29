package main

import (
	"context"
	"encoding/json"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"sync/atomic"
	"time"

	"github.com/eclipse/paho.golang/autopaho"
	"github.com/eclipse/paho.golang/paho"
	"github.com/nvor-labs/countdown-api/go/countdownapi"
	"github.com/nvor-labs/countdown-api/go/countdownapi/keys"
)

// How the provider is after each cycle, which it tells Mosquitto for the app Devi, as the Python providers do
// (countdown_providers/state.py and mqtt.py). It never says what it reads: no position or URL.

const (
	stateTopic = "v1/providers/bikes/state"
	// stateKept is how long Mosquitto keeps it, in seconds: 7 days, so that one of a provider that's gone doesn't stay.
	stateKept = 7 * 24 * 60 * 60
	mqttPort  = "1883"
	// mqttUser is every provider's: it may write their states and nothing else.
	mqttUser      = "providers"
	mqttKeepAlive = 60
)

// reconnectFirst and reconnectLongest are how long to wait at least and at most before connecting again.
var reconnectFirst, reconnectLongest = time.Second, time.Minute

// callCounts are calls to the systems by how each ended, a redirect being part of its call.
type callCounts struct {
	worked, throttled, refused, serverError, noAnswer int
}

// answered counts a call by its answer's status. A 404 worked: the API says that there's no such thing.
func (c *callCounts) answered(status int) {
	switch {
	case status == http.StatusTooManyRequests:
		c.throttled++
	case status < http.StatusBadRequest, status == http.StatusNotFound:
		c.worked++
	case status < http.StatusInternalServerError:
		c.refused++
	default:
		c.serverError++
	}
}

func (c callCounts) plus(other callCounts) callCounts {
	return callCounts{
		worked:      c.worked + other.worked,
		throttled:   c.throttled + other.throttled,
		refused:     c.refused + other.refused,
		serverError: c.serverError + other.serverError,
		noAnswer:    c.noAnswer + other.noAnswer,
	}
}

// cycleResult is what a cycle was. ranAt is zero if it couldn't read the positions.
type cycleResult struct {
	ranAt         time.Time
	took          time.Duration
	subscriptions int
	calls         callCounts
}

// noteRest notes until when it leaves the systems alone: if all it wanted this cycle are at rest, until the first may be
// asked again. One at rest while another is read is no rest. With none wanted it's as it was.
func (p *provider) noteRest(wanted []*system, now time.Time) {
	if len(wanted) == 0 {
		return
	}
	p.restUntil = time.Time{}
	first := wanted[0].restUntil
	for _, s := range wanted {
		if !s.atRest(now) {
			return
		}
		if s.restUntil.Before(first) {
			first = s.restUntil
		}
	}
	p.restUntil = first
}

// tell gives the connection to Mosquitto, if there is one, how the provider is after a cycle. It never waits: a state
// not sent yet is replaced. After a cycle that couldn't read the positions it says nothing, and the last one stands.
func (p *provider) tell(result cycleResult) {
	if p.states == nil || result.ranAt.IsZero() {
		return
	}
	p.calls = p.calls.plus(result.calls)
	source := string(keys.SourceBikes)
	state := countdownapi.ProviderState{
		Provider:      "bikes",
		Source:        &source,
		Subscriptions: &result.subscriptions,
		RanAt:         result.ranAt.UTC(),
		TookS:         float64(result.took.Round(time.Millisecond).Milliseconds()) / 1000,
		IntervalS:     every.Seconds(),
		Calls: countdownapi.APICalls{
			Since:       p.since.UTC(),
			Worked:      p.calls.worked,
			Throttled:   p.calls.throttled,
			Refused:     p.calls.refused,
			ServerError: p.calls.serverError,
			NoAnswer:    p.calls.noAnswer,
		},
	}
	state.API, state.WaitingUntil = p.apiAfter(result)
	select {
	case <-p.states:
	default:
	}
	p.states <- state
}

// apiAfter is how the systems are after a cycle, and until when they're left alone. It's the first of these that fits:
// backing off while they all are; as it was, if the cycle made no calls; failing if none of them worked; and ok.
func (p *provider) apiAfter(result cycleResult) (countdownapi.ProviderStateAPI, *time.Time) {
	ended := result.ranAt.Add(result.took)
	until := p.restUntil
	if until.After(result.ranAt) && !until.After(ended) {
		// A rest that was over before the cycle was: they aren't asked before the next.
		until = result.ranAt.Add(every)
	}
	if until.After(ended) {
		until = until.UTC()
		return countdownapi.ProviderStateAPIBackingOff, &until
	}
	switch {
	case result.calls == callCounts{}:
	case result.calls.worked == 0:
		p.api = countdownapi.ProviderStateAPIFailing
	default:
		p.api = countdownapi.ProviderStateAPIOk
	}
	return p.api, nil
}

// statesTo connects to the Mosquitto at MQTT_HOST, and returns where to put each state for it; nil without a host or
// without MQTT_PASSWORD.
func statesTo(ctx context.Context, getenv func(string) string, logger *slog.Logger) chan countdownapi.ProviderState {
	host, password := getenv("MQTT_HOST"), getenv("MQTT_PASSWORD")
	if host == "" {
		return nil
	}
	if password == "" {
		logger.Warn("No MQTT_PASSWORD: Mosquitto isn't told how the provider is")
		return nil
	}
	return publishStates(ctx, net.JoinHostPort(host, mqttPort), password, logger)
}

// publishStates publishes every state put on the channel it returns, until ctx is done. While there's no connection,
// which it makes again by itself, only the newest is kept.
func publishStates(
	ctx context.Context, address, password string, logger *slog.Logger,
) chan countdownapi.ProviderState {
	states := make(chan countdownapi.ProviderState, 1)
	var down atomic.Bool
	sayDown := func(why string) {
		// Once, not at each try.
		if down.CompareAndSwap(false, true) {
			logger.Warn("No connection to Mosquitto; how the provider is waits for it", "reason", why)
		}
	}
	// It connects in the background. The only error is for having no address.
	connection, err := autopaho.NewConnection(ctx, autopaho.ClientConfig{
		ServerUrls:                    []*url.URL{{Scheme: "mqtt", Host: address}},
		KeepAlive:                     mqttKeepAlive,
		CleanStartOnInitialConnection: true,
		ReconnectBackoff:              autopaho.NewExponentialBackoff(reconnectFirst, reconnectLongest, 2*reconnectFirst, 2),
		ConnectUsername:               mqttUser,
		ConnectPassword:               []byte(password),
		OnConnectionUp: func(*autopaho.ConnectionManager, *paho.Connack) {
			if down.CompareAndSwap(true, false) {
				logger.Info("Connected to Mosquitto again")
			}
		},
		OnConnectionDown: func() bool {
			sayDown("the connection was lost")
			return true
		},
		OnConnectError: func(err error) { sayDown(err.Error()) },
	})
	if err != nil {
		sayDown(err.Error())
		return nil
	}
	go sendStates(ctx, connection, states, logger)
	return states
}

func sendStates(
	ctx context.Context, connection *autopaho.ConnectionManager, states <-chan countdownapi.ProviderState,
	logger *slog.Logger,
) {
	kept := uint32(stateKept)
	for {
		var state countdownapi.ProviderState
		select {
		case <-ctx.Done():
			return
		case state = <-states:
		}
		if connection.AwaitConnection(ctx) != nil {
			return
		}
		select {
		case state = <-states: // a newer one came while it waited
		default:
		}
		payload, err := json.Marshal(state)
		if err == nil {
			_, err = connection.Publish(ctx, &paho.Publish{
				Topic: stateTopic, QoS: 1, Retain: true, Payload: payload,
				Properties: &paho.PublishProperties{MessageExpiry: &kept},
			})
		}
		// Not tried again: the next cycle's comes within a minute.
		if err != nil && ctx.Err() == nil {
			logger.Warn("Couldn't tell Mosquitto how the provider is", "error", err.Error())
		}
	}
}
