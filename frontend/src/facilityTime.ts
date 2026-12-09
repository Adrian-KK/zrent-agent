export const propertyZone = "America/New_York";
const propertyClock = new Intl.DateTimeFormat("en-CA", {
  timeZone: propertyZone, year:"numeric", month:"2-digit", day:"2-digit", hour:"2-digit", hourCycle:"h23",
});

// Convert a property-local boundary to UTC. The timetable boundaries avoid the DST transition hour.
function boundary(day: string, hour: number): string {
  const target = Date.parse(day + "T00:00:00Z") + hour * 3600000;
  const guess = target + 5 * 3600000;
  const fields = Object.fromEntries(propertyClock.formatToParts(guess).map(p => [p.type, p.value]));
  const observed = Date.UTC(+fields.year, +fields.month - 1, +fields.day, +fields.hour);
  return new Date(guess + target - observed).toISOString();
}

export function facilityWindow(day: string, period: string): [string, string] {
  const start = period === "late" ? 16 : period === "day" ? 8 : 0;
  const end = period === "early" ? 8 : period === "day" ? 16 : 24;
  return [boundary(day, start), boundary(day, end)];
}
