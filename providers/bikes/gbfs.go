package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"slices"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

// The GBFS feeds this reads, as versions 1.1 to 3.0 write them. Only the fields it uses are decoded: no vehicle
// ids, which GBFS changes after every trip.

type envelope[T any] struct {
	Data T `json:"data"`
}

type feed struct {
	Name string `json:"name"`
	URL  string `json:"url"`
}

type systemInformation struct {
	Name        localized `json:"name"`
	Operator    localized `json:"operator"`
	Attribution localized `json:"attribution_organization_name"`
}

type vehicleTypes struct {
	VehicleTypes []struct {
		ID             string `json:"vehicle_type_id"`
		FormFactor     string `json:"form_factor"`
		PropulsionType string `json:"propulsion_type"`
	} `json:"vehicle_types"`
}

type stationInformation struct {
	Stations []stationInfo `json:"stations"`
}

type stationInfo struct {
	ID        string    `json:"station_id"`
	Name      localized `json:"name"`
	Lat       float64   `json:"lat"`
	Lon       float64   `json:"lon"`
	Capacity  *float64  `json:"capacity"`
	IsVirtual flexBool  `json:"is_virtual_station"`
}

type stationStatusFeed struct {
	Stations []stationStatus `json:"stations"`
}

type stationStatus struct {
	ID                    string             `json:"station_id"`
	NumBikesAvailable     *float64           `json:"num_bikes_available"`
	NumVehiclesAvailable  *float64           `json:"num_vehicles_available"`
	NumEbikesAvailable    *float64           `json:"num_ebikes_available"`
	BikesAvailableTypes   *bcycleBikeTypes   `json:"num_bikes_available_types"`
	VehicleTypesAvailable []vehicleTypeCount `json:"vehicle_types_available"`
	NumDocksAvailable     *float64           `json:"num_docks_available"`
	IsInstalled           flexBool           `json:"is_installed"`
	IsRenting             flexBool           `json:"is_renting"`
	IsReturning           flexBool           `json:"is_returning"`
	LastReported          flexTime           `json:"last_reported"`
}

// bcycleBikeTypes is BCycle's own count of a station's bikes by type, in its GBFS 1.1 feeds.
type bcycleBikeTypes struct {
	Electric *float64 `json:"electric"`
}

type vehicleTypeCount struct {
	ID    string  `json:"vehicle_type_id"`
	Count float64 `json:"count"`
}

// vehicleStatusFeed is free_bike_status (to 2.3), whose list is bikes, or vehicle_status (3.0), whose list is
// vehicles.
type vehicleStatusFeed struct {
	Bikes    []vehicleStatus `json:"bikes"`
	Vehicles []vehicleStatus `json:"vehicles"`
}

type vehicleStatus struct {
	Lat           float64  `json:"lat"`
	Lon           float64  `json:"lon"`
	IsReserved    flexBool `json:"is_reserved"`
	IsDisabled    flexBool `json:"is_disabled"`
	VehicleTypeID string   `json:"vehicle_type_id"`
	Range         *float64 `json:"current_range_meters"`
	StationID     string   `json:"station_id"`
}

// flexBool is a GBFS boolean, which GBFS 1.x, and some later feeds (Citi Bike's), write as 1 or 0. Anything else
// reads as false.
type flexBool bool

func (b *flexBool) UnmarshalJSON(data []byte) error {
	switch string(data) {
	case "true", "1":
		*b = true
	default:
		*b = false
	}
	return nil
}

// flexTime is a GBFS timestamp: POSIX seconds before 3.0, RFC 3339 from it. One that doesn't parse reads as zero,
// unknown, rather than failing its whole feed.
type flexTime struct {
	time.Time
}

func (t *flexTime) UnmarshalJSON(data []byte) error {
	t.Time = time.Time{}
	var text string
	if json.Unmarshal(data, &text) == nil {
		if parsed, err := time.Parse(time.RFC3339, text); err == nil {
			t.Time = parsed.UTC()
		}
		return nil
	}
	var seconds float64
	if json.Unmarshal(data, &seconds) == nil && seconds > 0 {
		t.Time = time.Unix(int64(seconds), 0).UTC()
	}
	return nil
}

// plausible is a reported time worth showing: Citi Bike reports a retired station at 86400 (1970-01-02).
func plausible(t flexTime) *time.Time {
	if t.Before(time.Date(2001, 1, 1, 0, 0, 0, 0, time.UTC)) {
		return nil
	}
	reported := t.Time
	return &reported
}

// localized is a GBFS text: a string before 3.0, and from it a list of translations.
type localized []translation

type translation struct {
	Text     string `json:"text"`
	Language string `json:"language"`
}

func (l *localized) UnmarshalJSON(data []byte) error {
	if bytes.HasPrefix(data, []byte(`"`)) {
		var text string
		if err := json.Unmarshal(data, &text); err != nil {
			return err
		}
		*l = localized{{Text: text}}
		return nil
	}
	var translations []translation
	if err := json.Unmarshal(data, &translations); err != nil {
		return err
	}
	*l = translations
	return nil
}

// in is the text in the first of the languages it has, else its first.
func (l localized) in(languages []string) string {
	for _, language := range languages {
		for _, t := range l {
			if t.Language == language && t.Text != "" {
				return t.Text
			}
		}
	}
	for _, t := range l {
		if t.Text != "" {
			return t.Text
		}
	}
	return ""
}

// discoverFeeds reads gbfs.json's feeds by name: data.feeds from 3.0, data.<language>.feeds before it, in the first
// of the languages it has, else English, else its first language alphabetically, so it's the same every time.
func discoverFeeds(data json.RawMessage, languages []string) (map[string]string, error) {
	var byKey map[string]json.RawMessage
	if err := json.Unmarshal(data, &byKey); err != nil {
		return nil, err
	}
	raw, ok := byKey["feeds"]
	if !ok {
		keys := make([]string, 0, len(byKey))
		for key := range byKey {
			keys = append(keys, key)
		}
		slices.Sort(keys)
		chosen := ""
		for _, language := range append(slices.Clone(languages), "en") {
			if _, ok := byKey[language]; ok {
				chosen = language
				break
			}
		}
		if chosen == "" && len(keys) > 0 {
			chosen = keys[0]
		}
		var inLanguage struct {
			Feeds json.RawMessage `json:"feeds"`
		}
		if chosen != "" {
			if err := json.Unmarshal(byKey[chosen], &inLanguage); err != nil {
				return nil, err
			}
		}
		raw = inLanguage.Feeds
	}
	var feeds []feed
	if len(raw) > 0 {
		if err := json.Unmarshal(raw, &feeds); err != nil {
			return nil, err
		}
	}
	urls := make(map[string]string, len(feeds))
	for _, f := range feeds {
		if f.Name != "" && f.URL != "" {
			urls[f.Name] = f.URL
		}
	}
	if len(urls) == 0 {
		return nil, errors.New("gbfs.json lists no feeds")
	}
	return urls, nil
}

// vehicleType is what the contract makes of a GBFS vehicle type.
type vehicleType struct {
	kind  countdownapi.VehicleKind
	car   bool
	human bool
}

func kindOf(formFactor, propulsionType string) vehicleType {
	human := propulsionType == "human"
	switch formFactor {
	case "bicycle":
		if human || propulsionType == "" {
			return vehicleType{kind: countdownapi.Bike, human: true}
		}
		return vehicleType{kind: countdownapi.Ebike}
	case "cargo_bicycle":
		return vehicleType{kind: countdownapi.CargoBike, human: human}
	case "scooter", "scooter_standing", "scooter_seated":
		return vehicleType{kind: countdownapi.Scooter, human: human}
	case "moped":
		return vehicleType{kind: countdownapi.Moped, human: human}
	case "car":
		return vehicleType{car: true}
	default:
		return vehicleType{kind: countdownapi.Other, human: human}
	}
}

func typesOf(feed vehicleTypes) map[string]vehicleType {
	types := make(map[string]vehicleType, len(feed.VehicleTypes))
	for _, t := range feed.VehicleTypes {
		types[t.ID] = kindOf(t.FormFactor, t.PropulsionType)
	}
	return types
}

// dockingStations are the stations a vehicle is docked at. A virtual station (Lime's, Voi's and Ryde's) is a
// parking area for free-floating vehicles, not a station: the vehicles parked there are vehicles.
func dockingStations(feed stationInformation) []stationInfo {
	var docking []stationInfo
	for _, s := range feed.Stations {
		if s.ID != "" && !s.IsVirtual {
			docking = append(docking, s)
		}
	}
	return docking
}

func stationsOf(systemID string, languages []string, infos []stationInfo, feed stationStatusFeed,
	types map[string]vehicleType) []countdownapi.BikeStation {
	statuses := make(map[string]stationStatus, len(feed.Stations))
	for _, s := range feed.Stations {
		statuses[s.ID] = s
	}
	stations := make([]countdownapi.BikeStation, 0, len(infos))
	for _, info := range infos {
		status, ok := statuses[info.ID]
		if !ok || !somewhere(info.Lat, info.Lon) {
			continue
		}
		name := info.Name.in(languages)
		if name == "" {
			name = info.ID
		}
		stations = append(stations, countdownapi.BikeStation{
			SystemID:       systemID,
			ID:             info.ID,
			Name:           name,
			Latitude:       info.Lat,
			Longitude:      info.Lon,
			Capacity:       count(info.Capacity),
			Available:      available(status, types),
			DocksAvailable: count(status.NumDocksAvailable),
			Renting:        bool(status.IsInstalled && status.IsRenting),
			Returning:      bool(status.IsInstalled && status.IsReturning),
			ReportedAt:     plausible(status.LastReported),
		})
	}
	return stations
}

// available counts a station's vehicles by kind: from vehicle_types_available where the feed has it, else (GBFS
// 1.x and 2.0) all as bikes, but its e-bikes where it says how many (Lyft's num_ebikes_available, BCycle's
// num_bikes_available_types).
func available(status stationStatus, types map[string]vehicleType) countdownapi.VehicleCounts {
	var counts countdownapi.VehicleCounts
	if status.VehicleTypesAvailable != nil {
		for _, c := range status.VehicleTypesAvailable {
			t, known := types[c.ID]
			if !known {
				t = vehicleType{kind: countdownapi.Other}
			}
			if !t.car {
				add(&counts, t.kind, whole(c.Count))
			}
		}
		return counts
	}
	total := status.NumBikesAvailable
	if total == nil {
		total = status.NumVehiclesAvailable
	}
	ebikes := status.NumEbikesAvailable
	if ebikes == nil && status.BikesAvailableTypes != nil {
		ebikes = status.BikesAvailableTypes.Electric
	}
	all := wholePtr(total)
	counts.Ebike = min(wholePtr(ebikes), all)
	counts.Bike = all - counts.Ebike
	return counts
}

func add(counts *countdownapi.VehicleCounts, kind countdownapi.VehicleKind, n int) {
	switch kind {
	case countdownapi.Bike:
		counts.Bike += n
	case countdownapi.Ebike:
		counts.Ebike += n
	case countdownapi.Scooter:
		counts.Scooter += n
	case countdownapi.CargoBike:
		counts.CargoBike += n
	case countdownapi.Moped:
		counts.Moped += n
	default:
		counts.Other += n
	}
}

// vehiclesOf are the vehicles to rent away from any docking station: not reserved, not disabled and not cars.
func vehiclesOf(systemID string, feed vehicleStatusFeed, types map[string]vehicleType,
	docking map[string]bool) []countdownapi.BikeVehicle {
	all := feed.Vehicles
	if all == nil {
		all = feed.Bikes
	}
	vehicles := make([]countdownapi.BikeVehicle, 0, len(all))
	for _, v := range all {
		if bool(v.IsReserved || v.IsDisabled) || docking[v.StationID] || !somewhere(v.Lat, v.Lon) {
			continue
		}
		t, known := types[v.VehicleTypeID]
		if !known {
			t = vehicleType{kind: countdownapi.Other}
		}
		if t.car {
			continue
		}
		var vehicleRange *int
		if !t.human {
			vehicleRange = count(v.Range)
		}
		vehicles = append(vehicles, countdownapi.BikeVehicle{
			SystemID:  systemID,
			Kind:      t.kind,
			Latitude:  v.Lat,
			Longitude: v.Lon,
			Range:     vehicleRange,
		})
	}
	return vehicles
}

// whole is a GBFS count as the contract's: a whole number, never below 0.
func whole(n float64) int {
	return max(int(math.Round(n)), 0)
}

func wholePtr(n *float64) int {
	if n == nil {
		return 0
	}
	return whole(*n)
}

func count(n *float64) *int {
	if n == nil {
		return nil
	}
	c := whole(*n)
	return &c
}
