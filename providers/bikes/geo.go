package main

import (
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

const earthRadiusMetres = 6_371_000.0

// parsePosition reads a v1:sub:bikes member, "<latitude>,<longitude>" ("40.7580,-73.9855"). Its errors never quote
// the member: positions aren't logged.
func parsePosition(member string) (countdownapi.BikePosition, error) {
	latitude, longitude, ok := strings.Cut(member, ",")
	if !ok {
		return countdownapi.BikePosition{}, errors.New("not a latitude and a longitude joined by a comma")
	}
	lat, err := parseDegrees(latitude, 90)
	if err != nil {
		return countdownapi.BikePosition{}, fmt.Errorf("latitude: %w", err)
	}
	lon, err := parseDegrees(longitude, 180)
	if err != nil {
		return countdownapi.BikePosition{}, fmt.Errorf("longitude: %w", err)
	}
	return countdownapi.BikePosition{Latitude: lat, Longitude: lon}, nil
}

func parseDegrees(s string, limit float64) (float64, error) {
	degrees, err := strconv.ParseFloat(s, 64)
	if err != nil || math.IsNaN(degrees) || degrees < -limit || degrees > limit {
		return 0, fmt.Errorf("not a number of degrees from -%g to %g", limit, limit)
	}
	return degrees, nil
}

// somewhere is whether a feed's position is on the map, and not 0, 0, where a feed puts what it has no position for.
func somewhere(lat, lon float64) bool {
	return lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180 && (lat != 0 || lon != 0)
}

// distanceMetres is the great-circle distance between two positions (haversine), in whole metres.
func distanceMetres(from, to countdownapi.BikePosition) int {
	lat1, lat2 := radians(from.Latitude), radians(to.Latitude)
	dLat := lat2 - lat1
	dLon := radians(to.Longitude - from.Longitude)
	h := math.Pow(math.Sin(dLat/2), 2) + math.Cos(lat1)*math.Cos(lat2)*math.Pow(math.Sin(dLon/2), 2)
	return int(math.Round(2 * earthRadiusMetres * math.Asin(math.Sqrt(min(h, 1)))))
}

func radians(degrees float64) float64 {
	return degrees * math.Pi / 180
}
