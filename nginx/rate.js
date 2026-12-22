// One worker, one synchronous update per main request. No eviction of active IPs.
function check(r) {
    const zone = ngx.shared.requests;
    const key = r.remoteAddress;
    const now = Date.now();
    try {
        const times = JSON.parse(zone.get(key) || "[]").filter(t => now - t < 60000);
        if (times.length >= 10) {
            return String(Math.ceil((times[0] + 60000 - now) / 1000));
        }
        times.push(now);
        zone.set(key, JSON.stringify(times));
        return "";
    } catch (error) {
        return "error";
    }
}
export default {check};
