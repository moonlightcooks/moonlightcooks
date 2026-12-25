// Builds map/cities.json and map/zips.json, which turn a typed city, state, country or ZIP code into a spot on the map.
// Run it in an empty folder outside the repo:
//   npm i all-the-cities@3 zipcodes@8 && NODE_PATH=node_modules node /path/to/repo/tools/build-cities.js
// City data: GeoNames (CC BY 4.0), through all-the-cities. ZIP codes: the zipcodes package.
const fs = require("fs"), path = require("path");
const cities = require("all-the-cities"), {codes} = require("zipcodes");
const save = (file, data) => fs.writeFileSync(path.join(__dirname, "..", "map", file), JSON.stringify(data));
const round = (n, d) => +n.toFixed(d);

// Biggest first, so a name that several cities share means the biggest one. "US-CA" for the U.S., otherwise the country code.
const seen = new Set(), rows = [];
const keep = cities.filter(c => /^PPL(?!X|Q|H|W)/.test(c.featureCode) && c.population >= (c.country === "US" ? 2500 : 30000)).sort((a, b) => b.population - a.population);
let big = 0;
for (const c of keep) {
  const [lng, lat] = c.loc.coordinates, at = c.country === "US" ? "US-" + c.adminCode : c.country, id = c.name + at;
  if (seen.has(id)) continue;
  seen.add(id);
  rows.push([c.name, round(lat, 2), round(lng, 2), at]);
  if (c.population >= 50000) big = rows.length;
}
save("cities.json", {big, cities:rows});

// {"926": {"24": [33.46, -117.66]}}, flattened to "24,33.46,-117.66;..." for each first three digits
const zips = {};
for (const z of Object.values(codes)) if (z.country === "US" && /^\d{5}$/.test(z.zip) && z.latitude) (zips[z.zip.slice(0, 3)] ||= []).push(`${z.zip.slice(3)},${round(z.latitude, 2)},${round(z.longitude, 2)}`);
for (const k in zips) zips[k] = zips[k].join(";");
save("zips.json", zips);
console.log(rows.length, "cities,", big, "big ones");
