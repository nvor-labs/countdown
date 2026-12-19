package main

import (
	"context"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

// London's Santander Cycles have no GBFS feed. TfL's BikePoint answers every dock at once, where it is and what it
// has now, so one request a minute does for every position in London, and TfL is never told one.

// tflCredit is what the terms of TfL's Transport Data Service ask a reader to show with its data.
const tflCredit = "Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016 and " +
	"Geomni UK Map data © and database rights 2019"

// bikePoint is a docking station as TfL has it: what it has now is among its properties, every value a string.
type bikePoint struct {
	ID         string  `json:"id"`
	Name       string  `json:"commonName"`
	Lat        float64 `json:"lat"`
	Lon        float64 `json:"lon"`
	Properties []struct {
		Key   string `json:"key"`
		Value string `json:"value"`
	} `json:"additionalProperties"`
}

// refreshBikePoints reads every dock. An answer with none to use is an error, which keeps the last snapshot: without
// docks the system would reach nowhere, and not be read again for an hour.
func (s *system) refreshBikePoints(ctx context.Context, client *http.Client, now time.Time) error {
	var points []bikePoint
	if err := s.get(ctx, client, s.config.BikePoints, &points); err != nil {
		return err
	}
	stations := bikePointStations(s.config.ID, points)
	if len(stations) == 0 {
		return errors.New("TfL's BikePoint has no docks with counts")
	}
	s.info = s.systemOf(systemInformation{})
	s.infoAt = now
	s.latest = &snapshot{at: now, stations: stations}
	s.reach = reachOf(s.latest)
	return nil
}

// bikePointStations are the docks TfL has counts for. A dock's RemovalDate isn't read: some back in use still have
// one from 2018. Nor is when its counts were modified given as when it reported: a quiet dock's are hours old.
func bikePointStations(systemID string, points []bikePoint) []countdownapi.BikeStation {
	stations := make([]countdownapi.BikeStation, 0, len(points))
	for _, point := range points {
		properties := make(map[string]string, len(point.Properties))
		for _, p := range point.Properties {
			properties[p.Key] = p.Value
		}
		bikes := numberOf(properties["NbBikes"])
		if bikes == nil {
			continue
		}
		capacity := numberOf(properties["NbDocks"])
		// A dock out of use is locked, or has no docks at all.
		open := properties["Installed"] == "true" && properties["Locked"] != "true" &&
			(capacity == nil || *capacity > 0)
		stations = append(stations, countdownapi.BikeStation{
			SystemID:  systemID,
			ID:        point.ID,
			Name:      tidyName(point.Name),
			Latitude:  point.Lat,
			Longitude: point.Lon,
			Capacity:  count(capacity),
			Available: available(stationStatus{
				NumBikesAvailable:  bikes,
				NumEbikesAvailable: numberOf(properties["NbEBikes"]),
			}, nil),
			DocksAvailable: count(numberOf(properties["NbEmptyDocks"])),
			Renting:        open,
			Returning:      open,
		})
	}
	return stations
}

func numberOf(value string) *float64 {
	n, err := strconv.Atoi(value)
	if err != nil {
		return nil
	}
	number := float64(n)
	return &number
}

// tidyName is a dock's name without TfL's stray spaces ("River Street , Clerkenwell").
func tidyName(name string) string {
	return strings.ReplaceAll(strings.Join(strings.Fields(name), " "), " ,", ",")
}
