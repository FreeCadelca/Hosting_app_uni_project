-- Only export structured fields. Unstructured logs retain source, time and severity.
function safe(tag, ts, r)
    local pod, name = string.match(r.filename or "", "/([^/]+)_hosting_(.-)%-%x+%.log$")
    if not name or name == "client" or name == "wait" then return -1, ts, r end
    local level = r.level or "info"
    local raw = string.lower(r.log or "")
    if string.find(raw, "error") or string.find(raw, "fatal") then level = "error"
    elseif string.find(raw,"warn") then level = "warning" end
    local out = {pod=pod, component=name, event="container", level=level, time=r.timestamp}
    if name == "edge" or name == "auth" or name == "management" or name == "product"
        or name == "payment" or name == "provisioning" or name == "haproxy" or name == "k6" then
        for _,k in ipairs({"event","request_id","order_id","server_id","user_id","role_id","client_ip",
                            "method","path","status","rule_id","route","reason","server","requests","rps","errors","p95_ms"}) do
            if r[k] ~= nil then out[k] = r[k] end
        end
    end
    if string.find(raw, "ready to accept connections") then out.event="ready"
    elseif string.find(raw, "shutdown") then out.event="shutdown"
    elseif string.find(raw, "replication") then out.event="replication" end
    return 2, ts, out
end
