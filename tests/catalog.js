import http from 'k6/http';
import {check,sleep} from 'k6';
export const options = {
  vus: Number(__ENV.VUS), duration: '60s',
  thresholds: {http_req_failed:['rate<0.01'],http_req_duration:['p(95)<500'],checks:['rate==1']},
};
export default function () {
  const res = http.get('http://haproxy:8080/api/products/plans');
  check(res, {catalog:r => r.status===200 && r.json().length===3 && r.json().map(p=>p.name).sort().join(',')==='VPS Basic,VPS Pro,VPS Standard'});
  sleep(1);
}
export function handleSummary(data) {
  const m = data.metrics;
  return {stdout: JSON.stringify({requests:m.http_reqs.values.count,rps:m.http_reqs.values.rate,
    median_ms:m.http_req_duration.values.med,p95_ms:m.http_req_duration.values['p(95)'],
    errors:m.http_req_failed.values.rate,checks:m.checks.values.rate})+'\n'};
}
