package main

import (
	"cmp"
	"slices"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
	"github.com/nvor-labs/countdown-api/go/countdownapi/keys"
)

const (
	maxDistance = 1000
	maxStations = 30
	maxVehicles = 50
)

// maxSnapshotAge is how long a system's last read stands in when reading it fails: as long as a stored value
// would have lasted anyway.
const maxSnapshotAge = keys.BikesTTL

// nearby is a position's value: the stations and vehicles within maxDistance of it, nearest first, from the
// systems' latest snapshots. Its fetched_at is the oldest snapshot it uses, or now when it uses none.
func nearby(position countdownapi.BikePosition, systems []*system, now time.Time) countdownapi.StoredBikes {
	stations := []countdownapi.BikeStation{}
	vehicles := []countdownapi.BikeVehicle{}
	for _, s := range systems {
		if s.latest == nil || now.Sub(s.latest.at) > maxSnapshotAge {
			continue
		}
		for _, station := range s.latest.stations {
			station.Distance = distanceMetres(position, at(station.Latitude, station.Longitude))
			if station.Distance <= maxDistance {
				stations = append(stations, station)
			}
		}
		for _, vehicle := range s.latest.vehicles {
			vehicle.Distance = distanceMetres(position, at(vehicle.Latitude, vehicle.Longitude))
			if vehicle.Distance <= maxDistance {
				vehicles = append(vehicles, vehicle)
			}
		}
	}
	slices.SortFunc(stations, func(a, b countdownapi.BikeStation) int {
		return cmp.Or(cmp.Compare(a.Distance, b.Distance), cmp.Compare(a.SystemID, b.SystemID), cmp.Compare(a.ID, b.ID))
	})
	slices.SortFunc(vehicles, func(a, b countdownapi.BikeVehicle) int {
		return cmp.Or(
			cmp.Compare(a.Distance, b.Distance), cmp.Compare(a.SystemID, b.SystemID),
			cmp.Compare(a.Latitude, b.Latitude), cmp.Compare(a.Longitude, b.Longitude), cmp.Compare(a.Kind, b.Kind),
		)
	})
	stations = stations[:min(len(stations), maxStations)]
	vehicles = vehicles[:min(len(vehicles), maxVehicles)]

	used := map[string]bool{}
	for _, station := range stations {
		used[station.SystemID] = true
	}
	for _, vehicle := range vehicles {
		used[vehicle.SystemID] = true
	}
	value := countdownapi.StoredBikes{
		FetchedAt: now,
		Position:  position,
		Systems:   []countdownapi.BikeSystem{},
		Stations:  stations,
		Vehicles:  vehicles,
	}
	for _, s := range systems {
		if used[s.config.ID] {
			value.Systems = append(value.Systems, s.info)
			if s.latest.at.Before(value.FetchedAt) {
				value.FetchedAt = s.latest.at
			}
		}
	}
	return value
}

func at(latitude, longitude float64) countdownapi.BikePosition {
	return countdownapi.BikePosition{Latitude: latitude, Longitude: longitude}
}
