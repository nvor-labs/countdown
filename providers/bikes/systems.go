package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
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
}

// snapshot is what a system has at a time: its stations and vehicles, with no distances yet.
type snapshot struct {
	at       time.Time
	stations []countdownapi.BikeStation
	vehicles []countdownapi.BikeVehicle
}

// due is whether to read the system this cycle: one not read yet, one whose information is due again, or one with
// anything near enough to a position to matter.
func (s *system) due(positions []countdownapi.BikePosition, now time.Time) bool {
	if s.latest == nil || now.Sub(s.infoAt) >= infoEvery {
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
// and is tried again next cycle.
func (s *system) refresh(ctx context.Context, client *http.Client, now time.Time) error {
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

func (s *system) get(ctx context.Context, client *http.Client, url string, into any) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", userAgent)
	for name, value := range s.config.Headers {
		req.Header.Set(name, value)
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("%s: %s", url, resp.Status)
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, maxFeedBytes)).Decode(into); err != nil {
		return fmt.Errorf("%s: %w", url, err)
	}
	return nil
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
