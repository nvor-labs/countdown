package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

// clientName is how countdown names itself to Entur (ET-Client-Name) and to Oslo Bysykkel (Client-Identifier).
const clientName = "nvorkinn-countdown"

const userAgent = "countdown-provider-bikes"

// infoEvery is how often a system's discovery, system_information, vehicle_types and station_information are read
// again; its station_status and vehicles are read every cycle it's near a position.
const infoEvery = time.Hour

const maxFeedBytes = 64 << 20

// maxDrainBytes is the most of an unread answer read to the end, so its connection can be used again.
const maxDrainBytes = 64 << 10

// defaultRest is how long a system that answers 429 is left alone when it doesn't say, and maxRest the longest.
const (
	defaultRest = 5 * time.Minute
	maxRest     = time.Hour
)

// systemConfig is a bike-share system to read: its GBFS feeds, from Discovery, or with BikePoints TfL's docks, from
// there. Name, Operator and Attribution, where set, stand in for what its system_information says.
type systemConfig struct {
	ID          string
	Discovery   string
	BikePoints  string
	Languages   []string
	Headers     map[string]string
	Name        string
	Operator    string
	Attribution string
}

// defaultSystems are the systems read. tflAppKey, TfL's API key, goes in a header: a failed request's URL is logged.
// Without one none is sent, as TfL refuses a key it doesn't know; it only limits requests harder.
func defaultSystems(tflAppKey string) []systemConfig {
	english := []string{"en"}
	norwegian := []string{"nb", "no", "nn", "en"}
	entur := map[string]string{"ET-Client-Name": clientName}
	tfl := map[string]string{}
	if tflAppKey != "" {
		tfl["app_key"] = tflAppKey
	}
	return []systemConfig{
		{ID: "lyft_nyc", Discovery: "https://gbfs.citibikenyc.com/gbfs/2.3/gbfs.json", Languages: english},
		{
			ID: "lime_new_york", Discovery: "https://data.lime.bike/api/partners/v2/gbfs/new_york/gbfs.json",
			Languages: english, Name: "Lime",
		},
		{ID: "bcycle_lametro", Discovery: "https://gbfs.bcycle.com/bcycle_lametro/gbfs.json", Languages: english},
		{
			ID: "oslobysykkel", Discovery: "https://gbfs.urbansharing.com/oslobysykkel.no/gbfs.json",
			Languages: norwegian, Headers: map[string]string{"Client-Identifier": clientName},
		},
		{
			ID: "voioslo", Discovery: "https://api.entur.io/mobility/v2/gbfs/v3/voioslo/gbfs",
			Languages: norwegian, Headers: entur, Name: "Voi",
		},
		{
			ID: "rydeoslo", Discovery: "https://api.entur.io/mobility/v2/gbfs/v3/rydeoslo/gbfs",
			Languages: norwegian, Headers: entur, Name: "Ryde",
		},
		{
			ID: "boltoslo", Discovery: "https://api.entur.io/mobility/v2/gbfs/v3/boltoslo/gbfs",
			Languages: norwegian, Headers: entur,
		},
		{
			ID: "tfl_london", BikePoints: "https://api.tfl.gov.uk/BikePoint", Headers: tfl,
			Name: "Santander Cycles", Operator: "Transport for London", Attribution: tflCredit,
		},
	}
}

// system is a bike-share system and what was last read from it.
type system struct {
	config systemConfig

	feeds    map[string]string
	info     countdownapi.BikeSystem
	types    map[string]vehicleType
	stations []stationInfo
	docking  map[string]bool
	infoAt   time.Time

	latest *snapshot
	reach  bounds

	cached    map[string]cachedFeed
	restUntil time.Time

	// calls are this cycle's.
	calls callCounts
}

// cachedFeed is a feed's last answer and its ETag, read again when the feed answers 304 Not Modified.
type cachedFeed struct {
	etag string
	body []byte
}

// tooManyRequests is a 429 Too Many Requests, with its Retry-After.
type tooManyRequests struct {
	url        string
	retryAfter string
}

func (e *tooManyRequests) Error() string {
	return fmt.Sprintf("%s: %d %s", e.url, http.StatusTooManyRequests, http.StatusText(http.StatusTooManyRequests))
}

// snapshot is what a system has at a time: its stations and vehicles, with no distances yet.
type snapshot struct {
	at       time.Time
	stations []countdownapi.BikeStation
	vehicles []countdownapi.BikeVehicle
}

// atRest is whether the system has asked to be left alone: it isn't read, wanted or not.
func (s *system) atRest(now time.Time) bool {
	return now.Before(s.restUntil)
}

// wanted is whether to read the system this cycle, unless it's at rest: one not read yet, one whose information is due
// again, one that had nothing, or one with anything near enough to a position to matter.
func (s *system) wanted(positions []countdownapi.BikePosition, now time.Time) bool {
	if s.latest == nil || !s.reach.ok || now.Sub(s.infoAt) >= infoEvery {
		return true
	}
	for _, p := range positions {
		if s.reach.within(p, maxDistance) {
			return true
		}
	}
	return false
}

// refresh reads the system's feeds. With its information read before, a failure to read it again leaves the old,
// and is tried again next cycle, or once a 429's Retry-After has passed.
func (s *system) refresh(ctx context.Context, client *http.Client, now time.Time) error {
	err := s.read(ctx, client, now)
	if limited, ok := errors.AsType[*tooManyRequests](err); ok {
		s.restUntil = now.Add(retryAfter(limited.retryAfter, now))
	}
	return err
}

// retryAfter is how long a Retry-After, in seconds or as a date, asks to wait, within reason.
func retryAfter(header string, now time.Time) time.Duration {
	wait := time.Duration(-1)
	if seconds, err := strconv.Atoi(header); err == nil {
		wait = time.Duration(seconds) * time.Second
	} else if at, err := http.ParseTime(header); err == nil {
		wait = at.Sub(now)
	}
	if wait <= 0 {
		return defaultRest
	}
	return min(wait, maxRest)
}

func (s *system) read(ctx context.Context, client *http.Client, now time.Time) error {
	if s.config.BikePoints != "" {
		return s.refreshBikePoints(ctx, client, now)
	}
	var infoErr error
	if s.infoAt.IsZero() || now.Sub(s.infoAt) >= infoEvery {
		infoErr = s.readInformation(ctx, client, now)
		if s.infoAt.IsZero() {
			return infoErr
		}
	}
	snap, err := s.readStatus(ctx, client, now)
	if err != nil {
		return errors.Join(infoErr, err)
	}
	s.latest = snap
	s.reach = reachOf(snap)
	return infoErr
}

func (s *system) readInformation(ctx context.Context, client *http.Client, now time.Time) error {
	var discovery envelope[json.RawMessage]
	if err := s.get(ctx, client, s.config.Discovery, &discovery); err != nil {
		return err
	}
	feeds, err := discoverFeeds(discovery.Data, s.config.Languages)
	if err != nil {
		return fmt.Errorf("%s: %w", s.config.Discovery, err)
	}
	if feeds["system_information"] == "" {
		return fmt.Errorf("%s: no system_information", s.config.Discovery)
	}
	var information envelope[systemInformation]
	if err := s.get(ctx, client, feeds["system_information"], &information); err != nil {
		return err
	}
	types := map[string]vehicleType{}
	if url := feeds["vehicle_types"]; url != "" {
		var feed envelope[vehicleTypes]
		if err := s.get(ctx, client, url, &feed); err != nil {
			return err
		}
		types = typesOf(feed.Data)
	}
	var stations []stationInfo
	if url := feeds["station_information"]; url != "" {
		var feed envelope[stationInformation]
		if err := s.get(ctx, client, url, &feed); err != nil {
			return err
		}
		stations = dockingStations(feed.Data)
	}
	s.feeds = feeds
	s.info = s.systemOf(information.Data)
	s.types = types
	s.stations = stations
	s.docking = make(map[string]bool, len(stations))
	for _, station := range stations {
		s.docking[station.ID] = true
	}
	s.infoAt = now
	return nil
}

func (s *system) systemOf(information systemInformation) countdownapi.BikeSystem {
	languages := s.config.Languages
	name := firstOf(s.config.Name, information.Name.in(languages), s.config.ID)
	var operator, attribution *string
	if o := firstOf(s.config.Operator, information.Operator.in(languages)); o != "" {
		operator = &o
	}
	if a := s.config.Attribution; a != "" {
		attribution = &a
	} else if organization := information.Attribution.in(languages); organization != "" {
		credit := "Data: " + organization
		attribution = &credit
	}
	return countdownapi.BikeSystem{ID: s.config.ID, Name: name, Operator: operator, Attribution: attribution}
}

func (s *system) readStatus(ctx context.Context, client *http.Client, now time.Time) (*snapshot, error) {
	snap := &snapshot{at: now}
	if url := s.feeds["station_status"]; url != "" && len(s.stations) > 0 {
		var feed envelope[stationStatusFeed]
		if err := s.get(ctx, client, url, &feed); err != nil {
			return nil, err
		}
		snap.stations = stationsOf(s.config.ID, s.config.Languages, s.stations, feed.Data, s.types)
	}
	url := s.feeds["vehicle_status"]
	if url == "" {
		url = s.feeds["free_bike_status"]
	}
	if url != "" {
		var feed envelope[vehicleStatusFeed]
		if err := s.get(ctx, client, url, &feed); err != nil {
			return nil, err
		}
		snap.vehicles = vehiclesOf(s.config.ID, feed.Data, s.types, s.docking)
	}
	return snap, nil
}

// get reads a feed into into. A feed that sent an ETag is asked whether it changed, and its last answer read again if
// it hasn't.
func (s *system) get(ctx context.Context, client *http.Client, rawURL string, into any) error {
	if u, err := url.Parse(rawURL); err != nil || u.Scheme != "https" {
		return fmt.Errorf("%s isn't an https URL", rawURL)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", userAgent)
	for name, value := range s.config.Headers {
		req.Header.Set(name, value)
	}
	last, cached := s.cached[rawURL]
	if cached {
		req.Header.Set("If-None-Match", last.etag)
	}
	resp, err := client.Do(req)
	if err != nil {
		s.calls.noAnswer++
		return err
	}
	defer func() {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, maxDrainBytes))
		_ = resp.Body.Close()
	}()
	var body []byte
	switch {
	case resp.StatusCode == http.StatusOK:
		body, err = io.ReadAll(io.LimitReader(resp.Body, maxFeedBytes+1))
		if err != nil {
			s.calls.noAnswer++
			return fmt.Errorf("%s: %w", rawURL, err)
		}
		s.calls.answered(resp.StatusCode)
		if len(body) > maxFeedBytes {
			return fmt.Errorf("%s: over %d bytes", rawURL, maxFeedBytes)
		}
		s.remember(rawURL, resp.Header.Get("ETag"), body)
	case resp.StatusCode == http.StatusNotModified && cached:
		s.calls.answered(resp.StatusCode)
		body = last.body
	case resp.StatusCode == http.StatusTooManyRequests:
		s.calls.answered(resp.StatusCode)
		return &tooManyRequests{url: rawURL, retryAfter: resp.Header.Get("Retry-After")}
	default:
		s.calls.answered(resp.StatusCode)
		return fmt.Errorf("%s: %s", rawURL, resp.Status)
	}
	if err := json.Unmarshal(body, into); err != nil {
		return fmt.Errorf("%s: %w", rawURL, err)
	}
	return nil
}

func (s *system) remember(rawURL, etag string, body []byte) {
	if etag == "" {
		delete(s.cached, rawURL)
		return
	}
	if s.cached == nil {
		s.cached = map[string]cachedFeed{}
	}
	s.cached[rawURL] = cachedFeed{etag: etag, body: body}
}

func firstOf(values ...string) string {
	for _, v := range values {
		if v != "" {
			return v
		}
	}
	return ""
}

// bounds is the area a system's stations and vehicles were in when last read.
type bounds struct {
	ok                             bool
	minLat, maxLat, minLon, maxLon float64
}

func reachOf(snap *snapshot) bounds {
	var b bounds
	extend := func(lat, lon float64) {
		if !b.ok {
			b = bounds{ok: true, minLat: lat, maxLat: lat, minLon: lon, maxLon: lon}
			return
		}
		b.minLat, b.maxLat = min(b.minLat, lat), max(b.maxLat, lat)
		b.minLon, b.maxLon = min(b.minLon, lon), max(b.maxLon, lon)
	}
	for _, st := range snap.stations {
		extend(st.Latitude, st.Longitude)
	}
	for _, v := range snap.vehicles {
		extend(v.Latitude, v.Longitude)
	}
	return b
}

// within is whether a position is within metres of the area.
func (b bounds) within(p countdownapi.BikePosition, metres int) bool {
	if !b.ok {
		return false
	}
	nearest := countdownapi.BikePosition{
		Latitude:  min(max(p.Latitude, b.minLat), b.maxLat),
		Longitude: min(max(p.Longitude, b.minLon), b.maxLon),
	}
	return distanceMetres(p, nearest) <= metres
}
