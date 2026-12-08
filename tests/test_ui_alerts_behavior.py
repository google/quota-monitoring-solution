# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Client-side JavaScript & DOM behavioral tests for dashboard/static/alerts.js.

Executes the real ``dashboard/static/alerts.js`` inside Node.js against a
hermetic DOM/fetch/AbortController harness covering UI-1 through UI-4, async
race conditions, HTTP 409 reconciliation, in-place channel patching, and SEC-4
stored XSS / console URL validation.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ALERTS_JS_PATH = REPO_ROOT / "dashboard" / "static" / "alerts.js"
ALERTS_CSS_PATH = REPO_ROOT / "dashboard" / "static" / "alerts.css"
INDEX_HTML_PATH = REPO_ROOT / "dashboard" / "templates" / "index.html"
BASE_HTML_PATH = REPO_ROOT / "dashboard" / "templates" / "base.html"


def _run_node_harness(script_body: str, *, load_alerts_js: bool = True) -> dict:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not installed")
    load_snippet = (
        f"const code = fs.readFileSync({json.dumps(str(ALERTS_JS_PATH))}, 'utf8');\n"
        "vm.runInContext(code, vmContext, { filename: 'alerts.js' });"
        if load_alerts_js
        else f"const ALERTS_JS_SOURCE = fs.readFileSync({json.dumps(str(ALERTS_JS_PATH))}, 'utf8');"
    )
    full_script = f"""
const fs = require('fs');
const vm = require('vm');

function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    contains: (c) => set.has(c),
    toggle: (c, force) => {{
      if (force === undefined) {{
        if (set.has(c)) {{ set.delete(c); return false; }}
        set.add(c); return true;
      }}
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    }},
  }};
}}

function makeEl(id, extra = {{}}) {{
  const {{ classes = [], dataset = {{}}, tagName = 'DIV', innerHTML = '', ...rest }} = extra;
  let _innerHTML = String(innerHTML);
  const el = {{
    id,
    tagName: String(tagName).toUpperCase(),
    textContent: '',
    dataset: {{ ...dataset }},
    classList: makeClassList(classes),
    attributes: {{}},
    children: [],
    parentNode: null,
    scrolled: false,
    writeCount: 0,
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    getAttribute(k) {{ return this.attributes[k] ?? null; }},
    scrollIntoView() {{ this.scrolled = true; }},
    appendChild(child) {{
      if (child && child._isFragment) {{
        for (const c of child.children) this.appendChild(c);
        return child;
      }}
      if (child) {{
        child.parentNode = this;
        this.children.push(child);
      }}
      return child;
    }},
    closest(sel) {{
      let cur = this;
      while (cur) {{
        if (sel === 'tr' && cur.tagName === 'TR') return cur;
        if (sel === '.alerts-pop-item' && cur.classList && cur.classList.contains('alerts-pop-item')) return cur;
        cur = cur.parentNode || null;
      }}
      return null;
    }},
    querySelector(sel) {{
      if (rest.querySelector) return rest.querySelector(sel);
      for (const child of this.children) {{
        if (sel === '[data-row-alert-slot]' && child._isRowAlertSlot) return child;
        if (sel === '[data-alert-coverage-slot]' && child._isBellCoverageSlot) return child;
        if (sel === '.sort-indicator' && child.classList && child.classList.contains('sort-indicator')) return child;
        const nested = typeof child.querySelector === 'function' ? child.querySelector(sel) : null;
        if (nested) return nested;
      }}
      return null;
    }},
    ...rest,
  }};
  Object.defineProperty(el, 'innerHTML', {{
    get() {{ return _innerHTML; }},
    set(v) {{
      el.writeCount++;
      _innerHTML = String(v);
      if (_innerHTML === '') el.children = [];
    }},
    enumerable: true,
    configurable: true,
  }});
  return el;
}}

function makeAlertContext(overrides = {{}}) {{
  const proj = overrides.project_id || 'proj-a';
  const metric = overrides._metric || 'm';
  const limit = overrides.current_limit_value || 100;
  const base = {{
    quota_key: overrides.quota_key || 'qkey-1',
    project_id: proj,
    threshold: 0.8,
    allowed_thresholds: [0.5, 0.7, 0.8, 0.9, 0.95],
    creation_enabled: true,
    can_create: true,
    creatable: true,
    existing_policy: null,
    limit_drifted: false,
    current_limit_value: limit,
    channels: [],
    advisories: {{ is_unlimited: false, is_fixed_limit: false, is_quota_adjuster_auto: false }},
    promql: `(${{metric}} / ${{limit}}) >= 0.80`,
    policy_payload: {{ displayName: `[QMS] ${{proj}} 80%` }},
    gcloud_command_prefix: `gcloud monitoring policies create --project="${{proj}}" --policy-from-file=-`,
    gcloud_command: `gcloud monitoring policies create --project="${{proj}}" --policy-from-file=- <<'EOF'\\n{{}}\\nEOF`,
    threshold_previews: {{
      '0.80': {{ threshold: 0.8, threshold_pct: 80, promql: `(${{metric}} / ${{limit}}) >= 0.80`, policy_payload: {{ displayName: `[QMS] ${{proj}} 80%` }} }},
    }},
  }};
  return {{ ...base, ...overrides }};
}}

const elementsById = new Map();
const bellItems = [];
const riskRowsList = [];
const moverRowsList = [];
const domListeners = new Map();

function ensureTabPanels() {{
  if (!elementsById.has('tab-risk')) {{
    elementsById.set('tab-risk', makeEl('tab-risk', {{
      classes: ['tab-panel'],
      dataset: {{ alertTab: '' }},
      querySelectorAll(sel) {{
        if (sel === 'tbody tr[data-quota-key]') {{
          return _extractDynamicRowsFromTbody().filter((r) => r.dataset && r.dataset.quotaKey !== undefined);
        }}
        return [];
      }},
    }}));
  }}
  if (!elementsById.has('tab-movers')) {{
    elementsById.set('tab-movers', makeEl('tab-movers', {{
      classes: ['tab-panel', 'hidden'],
      dataset: {{ alertTab: '' }},
      querySelectorAll(sel) {{
        if (sel === 'tbody tr[data-quota-key]') {{
          return moverRowsList.filter((r) => r.dataset && r.dataset.quotaKey !== undefined);
        }}
        return [];
      }},
    }}));
  }}
  if (!elementsById.has('tab-hierarchy')) {{
    elementsById.set('tab-hierarchy', makeEl('tab-hierarchy', {{ classes: ['tab-panel', 'hidden'] }}));
  }}
  if (!elementsById.has('tab-quality')) {{
    elementsById.set('tab-quality', makeEl('tab-quality', {{ classes: ['tab-panel', 'hidden'] }}));
  }}
}}

function makeTableRow({{
  table = 'risk',
  project = 'proj-a',
  service = 'compute.googleapis.com',
  metric = 'compute.googleapis.com/cpus',
  limit = 'CPUS',
  location = 'us-central1',
  quotaKey = 'qkey-1',
  adjuster = undefined,
  hidden = false,
}} = {{}}) {{
  const ds = {{ project, service, metric, limit, location }};
  if (quotaKey !== undefined && quotaKey !== null) ds.quotaKey = quotaKey;
  if (adjuster !== undefined) {{
    ds.adjuster = adjuster;
    ds.autoAdjustable = 'UNKNOWN';
    ds.allowsQir = 'UNKNOWN';
  }} else if (table === 'risk') {{
    ds.adjuster = 'ENABLED';
    ds.autoAdjustable = 'UNKNOWN';
    ds.allowsQir = 'UNKNOWN';
  }}
  const tr = makeEl('', {{
    tagName: 'TR',
    classes: hidden ? ['clickable-row', 'hidden'] : ['clickable-row'],
    dataset: ds,
  }});
  const slot = makeEl('', {{
    tagName: 'TD',
    classes: ['cell-alert'],
    dataset: {{ alertState: 'none' }},
    _isRowAlertSlot: true,
    innerHTML: '<button type="button" class="btn-row-alert" onclick="QmsAlerts.openRowAlert(this, event)" title="Set up GCP Cloud Monitoring alert for this quota">Set Up</button>',
  }});
  slot.writeCount = 0;
  const btn = makeEl('', {{ tagName: 'BUTTON', classes: ['btn-row-alert'] }});
  slot.appendChild(btn);
  tr.appendChild(slot);
  if (table === 'movers') moverRowsList.push(tr);
  else riskRowsList.push(tr);
  return {{ tr, slot, btn }};
}}

function makeBellItem({{
  project = 'proj-a',
  service = 'compute.googleapis.com',
  metric = 'compute.googleapis.com/cpus',
  limit = 'CPUS',
  location = 'us-central1',
  quotaKey = 'qkey-1',
}} = {{}}) {{
  const item = makeEl('', {{
    tagName: 'DIV',
    classes: ['alerts-pop-item'],
    dataset: {{ project, service, metric, limit, location, quotaKey }},
  }});
  const slot = makeEl('', {{
    tagName: 'SPAN',
    dataset: {{ alertState: 'none' }},
    _isBellCoverageSlot: true,
    innerHTML: '<button type="button" class="btn-mini btn-row-alert" onclick="QmsAlerts.openRowAlert(this, event)" title="Set up GCP Cloud Monitoring alert for this quota">Set Up</button>',
  }});
  slot.writeCount = 0;
  const btn = makeEl('', {{ tagName: 'BUTTON', classes: ['btn-mini', 'btn-row-alert'] }});
  slot.appendChild(btn);
  item.appendChild(slot);
  bellItems.push(item);
  return {{ item, slot, btn }};
}}

function _extractDynamicRowsFromTbody() {{
  const tbody = elementsById.get('risk-body');
  if (!tbody || tbody.children.length === 0) return riskRowsList;
  return tbody.children;
}}

const document = {{
  body: {{
    appendChild(el) {{ if (el.id) elementsById.set(el.id, el); return el; }},
  }},
  createElement(tag) {{
    const el = makeEl('', {{ tagName: String(tag || 'DIV').toUpperCase() }});
    // When inline index.html sets tr.innerHTML containing data-row-alert-slot,
    // expose a structural slot node for querySelector('[data-row-alert-slot]').
    const origDesc = Object.getOwnPropertyDescriptor(el, 'innerHTML');
    Object.defineProperty(el, 'innerHTML', {{
      get() {{ return origDesc.get.call(this); }},
      set(v) {{
        origDesc.set.call(this, v);
        const s = String(v);
        if (el.tagName === 'TR' && s.includes('data-row-alert-slot')) {{
          el.children = [];
          const tdMatches = s.match(/<td\\b[^>]*>[\\s\\S]*?<\\/td>/g) || [];
          for (const tdHtml of tdMatches) {{
            const isSlot = tdHtml.includes('data-row-alert-slot');
            const sortMatch = tdHtml.match(/data-sort="([^"]*)"/);
            const stateMatch = tdHtml.match(/data-alert-state="([^"]*)"/);
            const td = makeEl('', {{
              tagName: 'TD',
              dataset: {{
                ...(sortMatch ? {{ sort: sortMatch[1] }} : {{}}),
                ...(stateMatch ? {{ alertState: stateMatch[1] }} : {{}}),
              }},
              _isRowAlertSlot: isSlot,
            }});
            td.innerHTML = tdHtml.replace(/^<td[^>]*>/, '').replace(/<\\/td>$/, '');
            td.writeCount = 0;
            el.appendChild(td);
          }}
        }}
      }},
      enumerable: true,
      configurable: true,
    }});
    return el;
  }},
  createDocumentFragment() {{
    return {{
      _isFragment: true,
      children: [],
      appendChild(c) {{ this.children.push(c); return c; }},
    }};
  }},
  getElementById(id) {{ return elementsById.get(id) || null; }},
  addEventListener(type, fn) {{
    if (!domListeners.has(type)) domListeners.set(type, []);
    domListeners.get(type).push(fn);
  }},
  dispatchEvent(type) {{
    for (const fn of (domListeners.get(type) || [])) fn({{ type }});
  }},
  querySelectorAll(sel) {{
    if (sel === '#alerts-pop-list .alerts-pop-item') return bellItems;
    if (sel === '#risk-body tr[data-quota-key]') {{
      return _extractDynamicRowsFromTbody().filter((r) => r.dataset && r.dataset.quotaKey !== undefined);
    }}
    if (sel === '#risk-body tr') {{
      return _extractDynamicRowsFromTbody();
    }}
    if (sel === '#tab-movers tbody tr[data-quota-key]') {{
      return moverRowsList.filter((r) => r.dataset && r.dataset.quotaKey !== undefined);
    }}
    if (sel === '.tab-panel') {{
      return ['tab-risk', 'tab-movers', 'tab-hierarchy', 'tab-quality']
        .map((id) => elementsById.get(id))
        .filter(Boolean);
    }}
    if (sel === '.tab-panel[data-alert-tab]') {{
      return ['tab-risk', 'tab-movers', 'tab-hierarchy', 'tab-quality']
        .map((id) => elementsById.get(id))
        .filter((el) => el && el.dataset && el.dataset.alertTab !== undefined);
    }}
    if (sel === '.tab-btn' || sel === '.dd-menu' || sel === '.seg-btn[data-min]' || sel === '#risk-table thead th.sortable') {{
      return [];
    }}
    return [];
  }},
}};

// Deterministic controllable clock for 30s cooldown tests (zero real-time sleeps).
let mockNowMs = 1700000000000;
function setNow(ms) {{ mockNowMs = ms; }}
function advanceNow(deltaMs) {{ mockNowMs += deltaMs; }}
const RealDate = Date;
function MockDate(...args) {{
  if (args.length === 0) return new RealDate(mockNowMs);
  return new RealDate(...args);
}}
MockDate.now = () => mockNowMs;
MockDate.UTC = RealDate.UTC;
MockDate.parse = RealDate.parse;
MockDate.prototype = RealDate.prototype;

const window = {{}};
const vmContext = {{
  window,
  document,
  Date: MockDate,
  URLSearchParams,
  AbortController,
  setTimeout,
  clearTimeout,
  console,
  location: {{ hash: '#risk', reload() {{}} }},
  history: {{ replaceState(_s, _t, url) {{ vmContext.location.hash = String(url || ''); }} }},
  navigator: {{ clipboard: {{ writeText: async () => {{}} }} }},
  fetch: async () => {{ throw new Error('unmocked fetch'); }},
}};
vmContext.globalThis = vmContext;
vm.createContext(vmContext);
{load_snippet}

(async () => {{
  {script_body}
}})().then((res) => {{
  process.stdout.write(JSON.stringify(res || {{ ok: true }}));
  process.exit(0);
}}).catch((err) => {{
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
}});
"""
    proc = subprocess.run(  # noqa: S603
        [node_bin, "-e", full_script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, (
        f"Node harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_ui1_open_from_element_dom_hit_api_quota_fallback_error_toast_and_abort_race() -> None:
    """UI-1: In-DOM hit, /api/quota fallback, 404 toast, and aborting stale /api/quota lookup races."""
    result = _run_node_harness(
        """
        elementsById.set('alerts-popover', makeEl('alerts-popover', { classes: ['open'] }));
        const opened = [];
        window.openQuotaDrawer = async (meta, opts) => { opened.push({ meta, opts }); };

        let fetchCalls = 0;
        let resolveSlowA;
        let slowAAborted = false;

        vmContext.fetch = async (url, opts) => {
          fetchCalls++;
          if (url.includes('slow_metric_a')) {
            if (opts && opts.signal) {
              opts.signal.addEventListener('abort', () => { slowAAborted = true; });
            }
            return new Promise((res) => { resolveSlowA = res; });
          }
          if (url.includes('missing_metric')) {
            return { ok: false, status: 404, json: async () => ({ detail: 'Quota not found in warehouse.' }) };
          }
          return {
            ok: true,
            status: 200,
            json: async () => ({
              quota: {
                project_id: 'proj-far',
                service: 'storage.googleapis.com',
                quota_metric: 'storage.googleapis.com/buckets',
                limit_name: 'BucketsPerProject',
                location: 'us-east1',
                adjuster: 'ENABLED',
                has_active_recommendation: true,
                is_auto_adjustable: 'TRUE',
                allows_quota_increase_request: 'FALSE',
              },
            }),
          };
        };

        window.findRiskRowInDom = (p) => {
          if (p.project === 'proj-dom' && p.metric === 'compute.googleapis.com/cpus' && p.location === 'us-central1') {
            return { ...p, adjuster: 'ENABLED' };
          }
          return null;
        };

        // 1. In-DOM hit: 0 /api/quota fetches
        await window.QmsAlerts.openFromElement(
          { dataset: { project: 'proj-dom', service: 'compute.googleapis.com', metric: 'compute.googleapis.com/cpus', limit: 'CPUS', location: 'us-central1' } },
          false
        );
        const fetchAfterDomHit = fetchCalls;

        // 2. Outside 500-row DOM -> falls back to GET /api/quota and sets focusAlert=true
        await window.QmsAlerts.openFromElement(
          { dataset: { project: 'proj-far', service: 'storage.googleapis.com', metric: 'storage.googleapis.com/buckets', limit: 'BucketsPerProject', location: 'us-east1' } },
          true
        );

        // 3. Race: Slow /api/quota lookup for A cancelled when Drawer closes/another quota opens
        const pSlowA = window.QmsAlerts.openFromElement(
          { dataset: { project: 'proj-a', service: 's', metric: 'slow_metric_a', limit: '', location: 'global' } },
          true
        );
        window.QmsAlerts.cancelPendingQuotaLookup();
        // Even if the slow promise resolves late (without throwing AbortError), it must NOT open Drawer!
        resolveSlowA({
          ok: true,
          status: 200,
          json: async () => ({
            quota: { project_id: 'proj-a', service: 's', quota_metric: 'slow_metric_a', limit_name: '', location: 'global' },
          }),
        });
        await pSlowA;

        // 4. /api/quota 404 shows toast error
        await window.QmsAlerts.openFromElement(
          { dataset: { project: 'proj-far', service: 'storage.googleapis.com', metric: 'missing_metric', limit: '', location: 'global' } },
          true
        );
        const toast = elementsById.get('qms-toast-error');
        return {
          popoverClosed: !elementsById.get('alerts-popover').classList.contains('open'),
          fetchAfterDomHit,
          totalFetches: fetchCalls,
          slowAAborted,
          opened,
          toastText: toast ? toast.textContent : '',
          toastVisible: toast ? !toast.classList.contains('hidden') : false,
        };
        """
    )
    assert result["popoverClosed"] is True
    assert result["fetchAfterDomHit"] == 0
    assert result["totalFetches"] == 3
    assert result["slowAAborted"] is True
    assert len(result["opened"]) == 2
    assert result["opened"][0]["meta"]["project"] == "proj-dom"
    assert result["opened"][0]["opts"]["focusAlert"] is False
    assert result["opened"][1]["meta"]["project"] == "proj-far"
    assert result["opened"][1]["meta"]["allowsQir"] == "FALSE"
    assert result["opened"][1]["opts"]["focusAlert"] is True
    assert "Quota not found" in result["toastText"]
    assert result["toastVisible"] is True


def test_ui2_async_race_protection_drawer_switch_threshold_and_inflight_post() -> None:
    """UI-2: drawerSeq + AbortController discard stale context & mid-POST switches (pure behavioral)."""
    result = _run_node_harness(
        """
        const actionsEl = makeEl('drawer-console-actions');
        elementsById.set('drawer-console-actions', actionsEl);
        const slotB = makeEl('slot-b');
        bellItems.push({
          dataset: { quotaKey: 'key-b' },
          querySelector: (sel) => (sel === '[data-alert-coverage-slot]' ? slotB : null),
        });

        let resolveA, resolvePostB;
        let signalAAborted = false;
        let lastPostBody = null;

        function makeCtx(proj, metric, qkey) {
          return {
            quota_key: qkey,
            project_id: proj,
            threshold: 0.8,
            allowed_thresholds: [0.5, 0.7, 0.8, 0.9, 0.95],
            creation_enabled: true,
            can_create: true,
            creatable: true,
            existing_policy: null,
            limit_drifted: false,
            current_limit_value: 100,
            channels: [],
            advisories: { is_unlimited: false, is_fixed_limit: false, is_quota_adjuster_auto: false },
            promql: `(${metric} / 100) >= 0.80`,
            policy_payload: { displayName: `[QMS] ${proj} 80%`, conditions: [] },
            gcloud_command_prefix: `gcloud monitoring policies create --project="${proj}" --policy-from-file=-`,
            gcloud_command: `gcloud monitoring policies create --project="${proj}" --policy-from-file=- <<'EOF'\\n{}\\nEOF`,
            threshold_previews: {
              '0.70': { threshold: 0.7, threshold_pct: 70, promql: `(${metric} / 100) >= 0.70`, policy_payload: { displayName: `[QMS] ${proj} 70%` } },
              '0.80': { threshold: 0.8, threshold_pct: 80, promql: `(${metric} / 100) >= 0.80`, policy_payload: { displayName: `[QMS] ${proj} 80%` } },
              '0.90': { threshold: 0.9, threshold_pct: 90, promql: `(${metric} / 100) >= 0.90`, policy_payload: { displayName: `[QMS] ${proj} 90%` } },
            },
          };
        }

        vmContext.fetch = (url, opts) => {
          if (url.startsWith('/api/alerts/context') && url.includes('proj-a')) {
            if (opts && opts.signal) {
              opts.signal.addEventListener('abort', () => { signalAAborted = true; });
            }
            return new Promise((res) => { resolveA = res; });
          }
          if (url.startsWith('/api/alerts/context') && url.includes('proj-b')) {
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => makeCtx('proj-b', 'metric-b', 'key-b'),
            });
          }
          if (url === '/api/alerts/policies') {
            lastPostBody = JSON.parse(opts.body);
            return new Promise((res) => { resolvePostB = res; });
          }
          throw new Error('unexpected ' + url);
        };

        // 1. Slow Quota A -> Fast Quota B: Quota A aborted and stale resolution ignored
        const pA = window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-a', service: 's', metric: 'metric-a', limit: '', location: 'global' });
        const pB = window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-b', service: 's', metric: 'metric-b', limit: '', location: 'global' });
        await pB;
        resolveA({ ok: true, status: 200, json: async () => makeCtx('proj-a', 'metric-a', 'key-a') });
        await pA;

        // Rapid threshold switch 70% -> 90%
        window.QmsAlerts.setThreshold(0.7);
        window.QmsAlerts.setThreshold(0.9);
        const afterSwitchHtml = actionsEl.innerHTML;

        // 2. Submit createPolicy on Quota B, switch Drawer to Quota C while POST is in flight!
        const postPromise = window.QmsAlerts.createPolicy();
        vmContext.fetch = async (url) => ({
          ok: true, status: 200,
          json: async () => makeCtx('proj-c', 'metric-c', 'key-c'),
        });
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-c', service: 's', metric: 'metric-c', limit: '', location: 'global' });
        resolvePostB({
          ok: true,
          status: 201,
          json: async () => ({
            policy: {
              name: 'projects/proj-b/alertPolicies/77',
              display_name: '[QMS] proj-b',
              enabled: true,
              qms_quota_key: 'key-b',
              console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/77?project=proj-b',
            },
          }),
        });
        await postPromise;

        return {
          signalAAborted,
          postedThreshold: lastPostBody ? lastPostBody.threshold : null,
          postedProject: lastPostBody ? lastPostBody.project_id : null,
          hasMetricB90: afterSwitchHtml.includes('(metric-b / 100) &gt;= 0.90'),
          hasMetricA: afterSwitchHtml.includes('metric-a'),
          quotaCStillClean: actionsEl.innerHTML.includes('(metric-c / 100) &gt;= 0.80') && !actionsEl.innerHTML.includes('GCP Alert Active'),
          quotaBRecordedInBell: slotB.innerHTML.includes('Exists &#8599;') && slotB.innerHTML.includes('alert-cov-pill active'),
          noPrivateExports: window.QmsAlerts._state === undefined && window.QmsAlerts._coverage === undefined,
        };
        """
    )
    assert result["signalAAborted"] is True
    assert result["postedProject"] == "proj-b"
    assert result["postedThreshold"] == 0.9
    assert result["hasMetricB90"] is True
    assert result["hasMetricA"] is False
    assert result["quotaCStillClean"] is True
    assert result["quotaBRecordedInBell"] is True
    assert result["noPrivateExports"] is True


def test_ui3_inplace_channel_toggle_persistence_and_server_prefix_gcloud_sync() -> None:
    """UI-3: toggleChannel patches warning & CLI in place without full rebuild; refresh prunes deleted channels."""
    result = _run_node_harness(
        """
        const actionsEl = makeEl('drawer-console-actions');
        const warnEl = makeEl('qms-zero-channel-warn');
        const gcloudPreEl = makeEl('drawer-gcloud-pre');
        elementsById.set('drawer-console-actions', actionsEl);
        elementsById.set('qms-zero-channel-warn', warnEl);
        elementsById.set('drawer-gcloud-pre', gcloudPreEl);

        let refreshCount = 0;
        let lastPostBody = null;
        const ch1 = { name: 'projects/proj-a/notificationChannels/1', display_name: 'Email SRE', channel_type: 'email', target_summary: 'sre@example.com' };
        const ch2 = { name: 'projects/proj-a/notificationChannels/2', display_name: 'Slack', channel_type: 'slack', target_summary: '#alerts' };

        vmContext.fetch = async (url, opts) => {
          if (url === '/api/alerts/policies') {
            lastPostBody = JSON.parse(opts.body);
            return { ok: false, status: 400, json: async () => ({ detail: 'dry check' }) };
          }
          if (url.includes('refresh_channels=true')) refreshCount++;
          const channels = refreshCount > 0 ? [ch1] : [ch1, ch2];
          return {
            ok: true, status: 200,
            json: async () => ({
              quota_key: 'key-1',
              project_id: 'proj-a',
              threshold: 0.8,
              allowed_thresholds: [0.5, 0.7, 0.8, 0.9, 0.95],
              creation_enabled: true,
              can_create: true,
              creatable: true,
              existing_policy: null,
              channels,
              advisories: { is_unlimited: false, is_fixed_limit: false, is_quota_adjuster_auto: false },
              promql: '(m / 100) >= 0.80',
              policy_payload: { displayName: '[QMS] 80%' },
              gcloud_command_prefix: 'gcloud monitoring policies create --project="proj-a" --policy-from-file=-',
              gcloud_command: 'gcloud monitoring policies create --project="proj-a" --policy-from-file=- <<\\'EOF\\'\\n{"displayName": "[QMS] 80%"}\\nEOF',
              threshold_previews: {
                '0.80': { threshold: 0.8, threshold_pct: 80, promql: '(m / 100) >= 0.80', policy_payload: { displayName: '[QMS] 80%' } },
                '0.95': { threshold: 0.95, threshold_pct: 95, promql: '(m / 100) >= 0.95', policy_payload: { displayName: '[QMS] 95%' } },
              },
            }),
          };
        };

        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-a', service: 's', metric: 'm', limit: '', location: 'global' });
        const htmlBeforeToggle = actionsEl.innerHTML;
        const warnRenderedInitially = htmlBeforeToggle.includes('id="qms-zero-channel-warn" class="qms-alert-banner warning"');

        // Toggle ch1 and ch2 -> MUST patch #qms-zero-channel-warn and #drawer-gcloud-pre in place without overwriting actionsEl.innerHTML!
        window.QmsAlerts.toggleChannel(ch1.name, true);
        window.QmsAlerts.toggleChannel(ch2.name, true);
        const inplacePreservedDom = actionsEl.innerHTML === htmlBeforeToggle;
        const warnHiddenInPlace = warnEl.classList.contains('hidden');
        const gcloudPatchedInPlace =
          gcloudPreEl.textContent.startsWith('gcloud monitoring policies create --project="proj-a"') &&
          gcloudPreEl.textContent.includes('notificationChannels/1') &&
          gcloudPreEl.textContent.includes('notificationChannels/2');

        // Switch threshold to 95% -> both channels remain selected & CLI reflects 95% + both channels
        window.QmsAlerts.setThreshold(0.95);
        const html95 = actionsEl.innerHTML;

        // Refresh channels (ch2 deleted server-side) -> ch1 preserved, ch2 pruned cleanly
        await window.QmsAlerts.loadDrawerAlertContext(
          { project: 'proj-a', service: 's', metric: 'm', limit: '', location: 'global' },
          { refreshChannels: true }
        );
        await window.QmsAlerts.createPolicy();

        return {
          warnRenderedInitially,
          inplacePreservedDom,
          warnHiddenInPlace,
          gcloudPatchedInPlace,
          cliAt95Has95AndBoth: html95.includes('[QMS] 95%') && html95.includes('notificationChannels/1') && html95.includes('notificationChannels/2'),
          channelsSubmittedAfterRefresh: lastPostBody ? lastPostBody.notification_channels : null,
        };
        """
    )
    assert result["warnRenderedInitially"] is True
    assert result["inplacePreservedDom"] is True
    assert result["warnHiddenInPlace"] is True
    assert result["gcloudPatchedInPlace"] is True
    assert result["cliAt95Has95AndBoth"] is True
    assert result["channelsSubmittedAfterRefresh"] == ["projects/proj-a/notificationChannels/1"]


def test_ui4_and_sec4_create_lifecycle_inflight_locks_and_xss_escaping() -> None:
    """UI-4 & SEC-4: Controls locked during POST (incl. Refresh channels), 201->Active, XSS escaping."""
    result = _run_node_harness(
        """
        const actionsEl = makeEl('drawer-console-actions');
        const covNoteEl = makeEl('alerts-pop-coverage-note', { classes: ['hidden'] });
        elementsById.set('drawer-console-actions', actionsEl);
        elementsById.set('alerts-pop-coverage-note', covNoteEl);

        const slotEl = makeEl('slot-1');
        bellItems.push({
          dataset: { quotaKey: 'qkey-1' },
          querySelector: (sel) => (sel === '[data-alert-coverage-slot]' ? slotEl : null),
        });

        let resolvePost;
        let postCalls = 0;
        let contextCalls = 0;

        vmContext.fetch = (url) => {
          if (url === '/api/alerts/coverage') {
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: 10,
                attempted_projects: 10,
                total_alert_projects: 14,
                truncated: true,
                policies_by_key: {},
              }),
            });
          }
          if (url.startsWith('/api/alerts/context') && url.includes('proj-create')) {
            contextCalls++;
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => ({
                quota_key: 'qkey-1',
                project_id: 'proj-create',
                threshold: 0.8,
                allowed_thresholds: [0.5, 0.7, 0.8, 0.9, 0.95],
                creation_enabled: true,
                can_create: true,
                creatable: true,
                existing_policy: null,
                limit_drifted: false,
                current_limit_value: 100,
                channels: [
                  {
                    name: 'projects/proj-create/notificationChannels/1',
                    display_name: '<img src=x onerror=alert(1)>',
                    channel_type: 'webhook_tokenauth',
                    target_summary: 'https://hooks.slack.com',
                  },
                ],
                monitoring_error: '<script>steal()</script>',
                advisories: { is_unlimited: false, is_fixed_limit: false, is_quota_adjuster_auto: false },
                promql: '(m / 100) >= 0.80',
                policy_payload: { displayName: '[QMS] 80%' },
                gcloud_command_prefix: 'gcloud monitoring policies create --project="proj-create" --policy-from-file=-',
                threshold_previews: {
                  '0.80': { threshold: 0.8, threshold_pct: 80, promql: '(m / 100) >= 0.80', policy_payload: { displayName: '[QMS] 80%' } },
                },
                notifications_console_url: 'javascript:alert(1)',
                alerting_console_url: 'https://evil.example.com/phish',
              }),
            });
          }
          if (url === '/api/alerts/policies') {
            postCalls++;
            return new Promise((res) => { resolvePost = res; });
          }
          throw new Error('unexpected ' + url);
        };

        await window.QmsAlerts.loadAlertsBellCoverage(true);
        const truncationShown = !covNoteEl.classList.contains('hidden') && covNoteEl.textContent.includes('10 of 14');

        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-create', service: 's', metric: 'm', limit: '', location: 'global' });
        const xssDrawerHtml = actionsEl.innerHTML;

        // Start POST -> Refresh channels, threshold switch, channel toggle, and duplicate submit MUST all be blocked!
        const pCreate = window.QmsAlerts.createPolicy();
        const inFlightHtml = actionsEl.innerHTML;
        window.QmsAlerts.refreshChannels();
        window.QmsAlerts.setThreshold(0.95);
        window.QmsAlerts.toggleChannel('projects/proj-create/notificationChannels/1', true);
        await window.QmsAlerts.createPolicy();

        resolvePost({
          ok: true, status: 201,
          json: async () => ({
            policy: {
              name: 'projects/proj-create/alertPolicies/99',
              display_name: '[QMS] Created',
              enabled: true,
              qms_quota_key: 'qkey-1',
              threshold_pct: 80,
              limit_value: 100,
              channel_count: 0,
              console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/99?project=proj-create',
            },
          }),
        });
        await pCreate;

        return {
          truncationShown,
          postCalls,
          contextCalls,
          inFlightHtml,
          activeHtml: actionsEl.innerHTML,
          bellSlotAfter201: slotEl.innerHTML,
          xssDrawerHtml,
        };
        """
    )
    assert result["truncationShown"] is True
    assert result["postCalls"] == 1
    assert result["contextCalls"] == 1  # mid-POST refreshChannels() did NOT fire a second fetch
    # Verify create button, refresh button, threshold button, and checkbox are disabled in flight
    in_flight_html = result["inFlightHtml"]
    assert re.search(r'<button[^>]*id="btn-create-gcp-alert"[^>]*\bdisabled\b', in_flight_html)
    assert re.search(r'<button[^>]*id="btn-refresh-channels"[^>]*\bdisabled\b', in_flight_html)
    assert re.search(
        r'<button[^>]*class="[^"]*drawer-thresh-btn[^"]*"[^>]*\bdisabled\b', in_flight_html
    )
    assert re.search(r'<input[^>]*type="checkbox"[^>]*\bdisabled\b', in_flight_html)
    # 201 transitions to GCP Alert Active AND clears prior stale monitoring_error banner
    assert "GCP Alert Active" in result["activeHtml"]
    assert "Cloud Monitoring lookup degraded" not in result["activeHtml"]
    assert "Exists &#8599;" in result["bellSlotAfter201"]
    assert "alert-cov-pill active" in result["bellSlotAfter201"]
    # Stored XSS escaped & non-Console URLs dropped
    assert "<img src=x" not in result["xssDrawerHtml"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in result["xssDrawerHtml"]
    assert "<script>steal()" not in result["xssDrawerHtml"]
    assert "javascript:alert(1)" not in result["xssDrawerHtml"]
    assert "evil.example.com" not in result["xssDrawerHtml"]


def test_ui_409_drift_reconciliation_and_bell_coverage_retention_and_retry() -> None:
    """Regression: 409 recomputes drift & clears error; local Exists (Off) badge survives truncated Bell load."""
    result = _run_node_harness(
        """
        const actionsEl = makeEl('drawer-console-actions');
        const covNoteEl = makeEl('alerts-pop-coverage-note', { classes: ['hidden'] });
        elementsById.set('drawer-console-actions', actionsEl);
        elementsById.set('alerts-pop-coverage-note', covNoteEl);

        const slotEl = makeEl('slot-11');
        bellItems.push({
          dataset: { quotaKey: 'qkey-11' },
          querySelector: (sel) => (sel === '[data-alert-coverage-slot]' ? slotEl : null),
        });

        let covCalls = 0;

        vmContext.fetch = async (url) => {
          if (url.startsWith('/api/alerts/context')) {
            return {
              ok: true, status: 200,
              json: async () => ({
                quota_key: 'qkey-11',
                project_id: 'proj-11',
                threshold: 0.8,
                allowed_thresholds: [0.5, 0.7, 0.8, 0.9, 0.95],
                creation_enabled: true,
                can_create: true,
                creatable: true,
                existing_policy: null,
                limit_drifted: false,
                current_limit_value: 200,
                channels: [],
                monitoring_error: 'transient timeout during initial load',
                advisories: { is_unlimited: false, is_fixed_limit: false, is_quota_adjuster_auto: false },
                promql: '(m / 200) >= 0.80',
                policy_payload: { displayName: '[QMS] 80%' },
                gcloud_command_prefix: 'gcloud monitoring policies create --project="proj-11" --policy-from-file=-',
                threshold_previews: {},
              }),
            };
          }
          if (url === '/api/alerts/policies') {
            return {
              ok: false, status: 409,
              json: async () => ({
                detail: 'Duplicate policy',
                existing_policy: {
                  name: 'projects/proj-11/alertPolicies/409',
                  display_name: '"><script>evil()</script>',
                  enabled: false,
                  qms_quota_key: 'qkey-11',
                  threshold_pct: 80,
                  limit_value: 100,
                  channel_count: 1,
                  console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/409?project=proj-11',
                },
              }),
            };
          }
          if (url === '/api/alerts/coverage') {
            covCalls++;
            if (covCalls === 1) {
              // Partial timeout failure: only 8 of 14 succeeded (and qkey-11 is omitted!)
              return {
                ok: true, status: 200,
                json: async () => ({
                  enabled: true,
                  checked_projects: 8,
                  attempted_projects: 10,
                  total_alert_projects: 14,
                  truncated: true,
                  policies_by_key: {},
                }),
              };
            }
            // Retry succeeds across full 10-project cap (still omits proj-11)
            return {
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: 10,
                attempted_projects: 10,
                total_alert_projects: 14,
                truncated: true,
                policies_by_key: {},
              }),
            };
          }
          throw new Error('unexpected ' + url);
        };

        // 1. Degraded context -> click Create -> 409 returns disabled policy with drifted limit (100 vs 200)
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-11', service: 's', metric: 'm', limit: '', location: 'global' });
        await window.QmsAlerts.createPolicy();
        const htmlAfter409 = actionsEl.innerHTML;

        // 2. Open Alerts Bell (partial failure: 8 of 14) -> local badge MUST NOT revert to "Set Up"
        await window.QmsAlerts.loadAlertsBellCoverage(false);
        const noteAfterPartial = covNoteEl.textContent;
        const slotAfterPartial = slotEl.innerHTML;

        // 3. Reopening Bell retries because previous load had < min(total, 10) succeeded projects!
        await window.QmsAlerts.loadAlertsBellCoverage(false);
        const covCallsAfterRetry = covCalls;
        // 4. Subsequent open uses cached coverage (10 of 14 cleanly succeeded)
        await window.QmsAlerts.loadAlertsBellCoverage(false);

        return {
          htmlAfter409,
          noteAfterPartial,
          slotAfterPartial,
          slotAfterRetry: slotEl.innerHTML,
          covCallsAfterRetry,
          covCallsFinal: covCalls,
        };
        """
    )
    assert "GCP Alert Disabled" in result["htmlAfter409"]
    assert "Limit changed" in result["htmlAfter409"]
    assert "100" in result["htmlAfter409"] and "200" in result["htmlAfter409"]
    assert "Cloud Monitoring lookup degraded" not in result["htmlAfter409"]
    assert "<script>evil()" not in result["htmlAfter409"]
    assert "&quot;&gt;&lt;script&gt;evil()&lt;/script&gt;" in result["htmlAfter409"]
    # Local policy badge retained even when truncated /api/alerts/coverage omits proj-11
    assert "Exists (Off) &#8599;" in result["slotAfterPartial"]
    assert "Set Up" not in result["slotAfterPartial"]
    assert "Exists (Off) &#8599;" in result["slotAfterRetry"]
    assert "8 of 14" in result["noteAfterPartial"]
    # Partial failure remained retryable, then stabilized once 10/10 succeeded
    assert result["covCallsAfterRetry"] == 2
    assert result["covCallsFinal"] == 2


def test_ui_create_aborts_pending_refresh_and_on_drawer_close_resets_state() -> None:
    """Regression: createPolicy aborts pending refreshChannels; onDrawerClose aborts & resets state."""
    result = _run_node_harness(
        """
        const actionsEl = makeEl('drawer-console-actions');
        const builderEl = makeEl('drawer-alert-builder');
        elementsById.set('drawer-console-actions', actionsEl);
        elementsById.set('drawer-alert-builder', builderEl);

        let resolveRefresh, resolveCloseCtx;
        let refreshAborted = false;
        let closeCtxAborted = false;
        let postCalls = 0;

        vmContext.fetch = (url, opts) => {
          if (url.startsWith('/api/alerts/context') && url.includes('refresh_channels=true')) {
            if (opts && opts.signal) {
              opts.signal.addEventListener('abort', () => { refreshAborted = true; });
            }
            return new Promise((res) => { resolveRefresh = res; });
          }
          if (url.startsWith('/api/alerts/context') && url.includes('proj-close')) {
            if (opts && opts.signal) {
              opts.signal.addEventListener('abort', () => { closeCtxAborted = true; });
            }
            return new Promise((res) => { resolveCloseCtx = res; });
          }
          if (url.startsWith('/api/alerts/context')) {
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => makeAlertContext({ project_id: 'proj-race', quota_key: 'qk-race' }),
            });
          }
          if (url === '/api/alerts/policies') {
            postCalls++;
            if (postCalls === 1) {
              return Promise.resolve({
                ok: true, status: 201,
                json: async () => ({
                  policy: {
                    name: 'projects/proj-race/alertPolicies/1',
                    display_name: '[QMS] Created',
                    enabled: true,
                    qms_quota_key: 'qk-race',
                    threshold_pct: 80,
                    limit_value: 100,
                    channel_count: 0,
                    console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-race',
                  },
                }),
              });
            }
            return Promise.resolve({ ok: false, status: 400, json: async () => ({ detail: 'stale error banner' }) });
          }
          throw new Error('unexpected ' + url);
        };

        // 1. Slow refreshChannels() followed by createPolicy() -> refresh aborted/discarded, Active preserved
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-race', service: 's', metric: 'm', limit: '', location: 'global' });
        window.QmsAlerts.refreshChannels();
        await window.QmsAlerts.createPolicy();
        // Force stale refresh response to resolve late (without throwing AbortError)
        resolveRefresh({
          ok: true, status: 200,
          json: async () => makeAlertContext({ project_id: 'proj-race', quota_key: 'qk-race', existing_policy: null }),
        });
        await new Promise((r) => setTimeout(r, 0));
        const htmlAfterStaleRefresh = actionsEl.innerHTML;

        // 2. Close Drawer during slow /api/alerts/context with focusAlert:true -> aborted, no scrollIntoView
        const pClose = window.QmsAlerts.loadDrawerAlertContext(
          { project: 'proj-close', service: 's', metric: 'm', limit: '', location: 'global' },
          { focusAlert: true }
        );
        const htmlAtClose = actionsEl.innerHTML;
        window.QmsAlerts.onDrawerClose();
        resolveCloseCtx({
          ok: true, status: 200,
          json: async () => makeAlertContext({ project_id: 'proj-close', quota_key: 'qk-close' }),
        });
        await pClose;
        const postCloseMutatedDom = actionsEl.innerHTML !== htmlAtClose;
        const postCloseScrolled = builderEl.scrolled;

        // 3. Error feedback on Quota X -> onDrawerClose() -> reopening Quota X clears stale feedback
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-err', service: 's', metric: 'm', limit: '', location: 'global' });
        await window.QmsAlerts.createPolicy(); // returns HTTP 400 -> renders 'stale error banner'
        const hadErrorBeforeClose = actionsEl.innerHTML.includes('stale error banner');
        window.QmsAlerts.onDrawerClose();
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-err', service: 's', metric: 'm', limit: '', location: 'global' });
        const hadErrorAfterReopen = actionsEl.innerHTML.includes('stale error banner');

        return {
          refreshAborted,
          activeIntactAfterStaleRefresh: htmlAfterStaleRefresh.includes('GCP Alert Active') && !htmlAfterStaleRefresh.includes('btn-create-gcp-alert'),
          closeCtxAborted,
          postCloseMutatedDom,
          postCloseScrolled,
          hadErrorBeforeClose,
          hadErrorAfterReopen,
        };
        """
    )
    assert result["refreshAborted"] is True
    assert result["activeIntactAfterStaleRefresh"] is True
    assert result["closeCtxAborted"] is True
    assert result["postCloseMutatedDom"] is False
    assert result["postCloseScrolled"] is False
    assert result["hadErrorBeforeClose"] is True
    assert result["hadErrorAfterReopen"] is False


def test_index_template_drawer_scoping_and_cleanup_contracts() -> None:
    """UI-1 / IT-6: Toolbar seg-btn selector is scoped, closeDrawer uses onDrawerClose, dead attrs removed."""
    index_html = INDEX_HTML_PATH.read_text()
    assert ".seg-btn[data-min]" in index_html
    assert "onDrawerClose" in index_html
    assert "data-qclass" not in index_html
    assert "data-interval" not in index_html


# ---------------------------------------------------------------------------
# Semantic Alert Column: Frontend Behavioral & Template Boot-Order Tests
# (Quality Plan UI-1 through UI-4, TS-1, TST-1, TST-3, SA-2)
# ---------------------------------------------------------------------------


def test_semantic_ui1_table_hydration_render_sig_skip_guard_unified_revert_and_readonly() -> (
    None
):
    """UI-1: Risk/Movers Exists/Exists (Off) patching, full render-sig skip guard, unified revert, read-only."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        const pop = makeEl('alerts-popover', { dataset: { creationEnabled: 'false' } });
        elementsById.set('alerts-popover', pop);

        const riskActive = makeTableRow({ table: 'risk', project: 'proj-a', quotaKey: 'k-act' });
        const riskOff = makeTableRow({ table: 'risk', project: 'proj-a', quotaKey: 'k-off' });
        const moverActive = makeTableRow({ table: 'movers', project: 'proj-a', quotaKey: 'k-act' });
        const bellItem = makeBellItem({ project: 'proj-a', quotaKey: 'k-act' });

        let fetchCalls = 0;
        let policyVersion = 1;

        vmContext.fetch = async (url) => {
          fetchCalls++;
          if (url.startsWith('/api/alerts/policies?')) {
            return {
              ok: true,
              status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: ['proj-a'],
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project: {
                  'proj-a': {
                    'k-act': {
                      name: 'projects/proj-a/alertPolicies/1',
                      display_name: '[QMS] CPUs >= 80%',
                      enabled: true,
                      qms_quota_key: 'k-act',
                      threshold_pct: 80,
                      channel_count: 1,
                      console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-a',
                    },
                    'k-off': {
                      name: 'projects/proj-a/alertPolicies/2',
                      display_name: '[QMS] Disks',
                      enabled: false,
                      qms_quota_key: 'k-off',
                      threshold_pct: 90,
                      channel_count: 2,
                      console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/2?project=proj-a',
                    },
                  },
                },
              }),
            };
          }
          if (url.startsWith('/api/alerts/context?')) {
            if (policyVersion === 2) {
              // Same console_url, updated channel_count & display_name -> MUST update tooltip!
              return {
                ok: true,
                status: 200,
                json: async () => makeAlertContext({
                  project_id: 'proj-a',
                  quota_key: 'k-act',
                  existing_policy: {
                    name: 'projects/proj-a/alertPolicies/1',
                    display_name: '[QMS] CPUs Updated',
                    enabled: true,
                    qms_quota_key: 'k-act',
                    threshold_pct: 80,
                    channel_count: 3,
                    console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-a',
                  },
                }),
              };
            }
            // External deletion -> existing_policy: null -> revert both Risk & Movers to Set Up!
            return {
              ok: true,
              status: 200,
              json: async () => makeAlertContext({
                project_id: 'proj-a',
                quota_key: 'k-act',
                creation_enabled: true,
                monitoring_error: null,
                existing_policy: null,
              }),
            };
          }
          if (url.startsWith('/api/quota?')) {
            return {
              ok: true,
              status: 200,
              json: async () => ({
                quota: {
                  project_id: 'proj-a',
                  service: 'compute.googleapis.com',
                  quota_metric: 'compute.googleapis.com/cpus',
                  limit_name: 'CPUS',
                  location: 'us-central1',
                  adjuster: 'DISABLED',
                },
              }),
            };
          }
          throw new Error('unexpected ' + url);
        };

        // (d1) data-creation-enabled="false" -> 0 fetches.
        await window.QmsAlerts.loadRowAlertCoverage();
        const fetchesWhileDisabled = fetchCalls;

        // Enable feature & hydrate active + disabled rows across Risk & Movers.
        pop.dataset.creationEnabled = 'true';
        await window.QmsAlerts.loadRowAlertCoverage();
        const riskActHtml = riskActive.slot.innerHTML;
        const riskOffHtml = riskOff.slot.innerHTML;
        const moverActHtml = moverActive.slot.innerHTML;
        const writesAfterHydrate = riskActive.slot.writeCount;

        // (b1) Calling applyCoverageToTableRows() with unchanged signature performs 0 DOM writes.
        window.QmsAlerts.applyCoverageToTableRows();
        const writesAfterNoop = riskActive.slot.writeCount;

        // (b2) Updating tooltip metadata (display_name / channel_count) on SAME URL updates DOM!
        policyVersion = 2;
        await window.QmsAlerts.loadDrawerAlertContext({
          project: 'proj-a', service: 'compute.googleapis.com', metric: 'compute.googleapis.com/cpus', limit: 'CPUS', location: 'us-central1',
        });
        const writesAfterTooltipChange = riskActive.slot.writeCount;
        const riskActUpdatedHtml = riskActive.slot.innerHTML;

        // (c) External deletion reverts BOTH Risk & Movers to unified Set Up button cleanly.
        policyVersion = 3;
        await window.QmsAlerts.loadDrawerAlertContext({
          project: 'proj-a', service: 'compute.googleapis.com', metric: 'compute.googleapis.com/cpus', limit: 'CPUS', location: 'us-central1',
        });
        const riskRevertedHtml = riskActive.slot.innerHTML;
        const moverRevertedHtml = moverActive.slot.innerHTML;
        const riskDatasetAfterRevert = {
          alertState: riskActive.slot.dataset.alertState,
          hasPolicyUrlKey: Object.prototype.hasOwnProperty.call(riskActive.slot.dataset, 'policyUrl'),
          hasAlertSigKey: Object.prototype.hasOwnProperty.call(riskActive.slot.dataset, 'alertSig'),
        };

        // Verify unified QmsAlerts.openRowAlert(btn, ev) across Risk (direct openQuotaDrawer),
        // Movers (openFromElement -> /api/quota), and Bell (openFromElement).
        const drawerCalls = [];
        window.openQuotaDrawer = async (target, opts) => { drawerCalls.push({ isRow: Boolean(target && target.tagName === 'TR'), project: target.dataset ? target.dataset.project : target.project, opts }); };
        let stopCount = 0;
        const fakeEv = { stopPropagation() { stopCount++; } };
        window.QmsAlerts.openRowAlert(riskActive.btn, fakeEv);
        window.QmsAlerts.openRowAlert(moverActive.btn, fakeEv);
        await new Promise((r) => setTimeout(r, 0));
        window.QmsAlerts.openRowAlert(bellItem.btn, fakeEv);
        await new Promise((r) => setTimeout(r, 0));

        // (d2) Server returning enabled=false stops subsequent row coverage fetches.
        const disabledProjRow = makeTableRow({ table: 'risk', project: 'proj-server-off', quotaKey: 'k-srv-off' });
        let serverOffCalls = 0;
        vmContext.fetch = async (url) => {
          if (url.startsWith('/api/alerts/policies?')) {
            serverOffCalls++;
            return {
              ok: true, status: 200,
              json: async () => ({ enabled: false, checked_projects: [], forbidden_projects: [], failed_projects: [], policies_by_project: {} }),
            };
          }
          throw new Error('unexpected ' + url);
        };
        await window.QmsAlerts.loadRowAlertCoverage();
        await window.QmsAlerts.loadRowAlertCoverage();

        return {
          fetchesWhileDisabled,
          riskActHtml,
          riskOffHtml,
          moverActHtml,
          writesAfterHydrate,
          writesAfterNoop,
          writesAfterTooltipChange,
          riskActUpdatedHtml,
          riskRevertedHtml,
          moverRevertedHtml,
          riskDatasetAfterRevert,
          stopCount,
          drawerCalls,
          serverOffCalls,
          disabledRowStillSetUp: disabledProjRow.slot.innerHTML.includes('Set Up'),
        };
        """
    )
    assert result["fetchesWhileDisabled"] == 0
    for html in (result["riskActHtml"], result["moverActHtml"]):
        assert "Exists &#8599;" in html
        assert 'class="alert-cov-pill alert-row-link active"' in html
        assert 'target="_blank"' in html
        assert 'rel="noopener noreferrer"' in html
        assert 'onclick="event.stopPropagation()"' in html
        assert "[QMS] CPUs &gt;= 80%" in html
        assert "1 channel" in html
    assert "Exists (Off) &#8599;" in result["riskOffHtml"]
    assert 'class="alert-cov-pill alert-row-link disabled"' in result["riskOffHtml"]
    assert "2 channels" in result["riskOffHtml"]
    assert "Currently disabled in Cloud Monitoring" in result["riskOffHtml"]
    # Render-signature skip guard
    assert result["writesAfterNoop"] == result["writesAfterHydrate"]
    assert result["writesAfterTooltipChange"] == result["writesAfterHydrate"] + 1
    assert "[QMS] CPUs Updated" in result["riskActUpdatedHtml"]
    assert "3 channels" in result["riskActUpdatedHtml"]
    # Unified revert across both Risk & Movers
    for reverted in (result["riskRevertedHtml"], result["moverRevertedHtml"]):
        assert "QmsAlerts.openRowAlert(this, event)" in reverted
        assert ">Set Up</button>" in reverted
    assert result["riskDatasetAfterRevert"] == {
        "alertState": "none",
        "hasPolicyUrlKey": False,
        "hasAlertSigKey": False,
    }
    # Unified openRowAlert click dispatch
    assert result["stopCount"] == 3
    assert len(result["drawerCalls"]) == 3
    assert result["drawerCalls"][0]["isRow"] is True
    assert result["drawerCalls"][0]["opts"] == {"focusAlert": True}
    assert result["drawerCalls"][1]["isRow"] is False
    assert result["drawerCalls"][1]["opts"] == {"focusAlert": True}
    assert result["drawerCalls"][2]["opts"] == {"focusAlert": True}
    # Server enabled=false stops subsequent fetches
    assert result["serverOffCalls"] == 1
    assert result["disabledRowStillSetUp"] is True


def test_semantic_ui2_active_tab_scoping_bounded_batching_rescan_and_cooldowns() -> None:
    """UI-2: Movers not starved by hidden Risk, single-flight >15 batching, last-batch rescan, 403 & 30s cooldowns."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));

        // Populate 25 Risk projects + 2 Movers projects (proj-m1, proj-m2).
        const riskEntries = [];
        for (let i = 0; i < 25; i++) {
          riskEntries.push(makeTableRow({ table: 'risk', project: `proj-r${i}`, quotaKey: `kr-${i}` }));
        }
        const mover1 = makeTableRow({ table: 'movers', project: 'proj-m1', quotaKey: 'km-1' });
        const mover2 = makeTableRow({ table: 'movers', project: 'proj-m2', quotaKey: 'km-2' });

        const batchesSeen = [];
        let activeFetches = 0;
        let maxConcurrent = 0;

        vmContext.fetch = async (url) => {
          activeFetches++;
          maxConcurrent = Math.max(maxConcurrent, activeFetches);
          const qs = url.split('?')[1] || '';
          const pids = new URLSearchParams(qs).getAll('project_id');
          batchesSeen.push(pids);
          await new Promise((r) => setTimeout(r, 0));
          activeFetches--;
          const policies_by_project = {};
          for (const pid of pids) {
            policies_by_project[pid] = {
              [pid.startsWith('proj-m') ? `km-${pid.slice(6)}` : `kr-${pid.slice(6)}`]: {
                name: `projects/${pid}/alertPolicies/1`,
                display_name: `[QMS] ${pid}`,
                enabled: true,
                console_url: `https://console.cloud.google.com/monitoring/alerting/policies/1?project=${pid}`,
              },
            };
          }
          return {
            ok: true, status: 200,
            json: async () => ({
              enabled: true,
              checked_projects: pids,
              forbidden_projects: [],
              failed_projects: [],
              policies_by_project,
            }),
          };
        };

        // (a) Active tab is #tab-movers (#tab-risk hidden): MUST fetch Movers without Risk starvation!
        elementsById.get('tab-risk').classList.add('hidden');
        elementsById.get('tab-movers').classList.remove('hidden');
        await window.QmsAlerts.loadRowAlertCoverage();
        const moversOnlyBatch = [...batchesSeen];

        // Non-alert tab (#tab-hierarchy active -> both risk & movers hidden) issues 0 fetches.
        elementsById.get('tab-movers').classList.add('hidden');
        elementsById.get('tab-hierarchy').classList.remove('hidden');
        await window.QmsAlerts.loadRowAlertCoverage();
        const countAfterHierarchy = batchesSeen.length;

        // (b) Switch to #tab-risk (25 visible projects) -> sequential single-flight 15 + 10 batches!
        elementsById.get('tab-hierarchy').classList.add('hidden');
        elementsById.get('tab-risk').classList.remove('hidden');
        const p1 = window.QmsAlerts.loadRowAlertCoverage();
        const p2 = window.QmsAlerts.loadRowAlertCoverage(); // concurrent trigger coalesced!
        await Promise.all([p1, p2]);
        const riskBatches = batchesSeen.slice(countAfterHierarchy);

        // (b2) Verify final-batch (5th batch) tab-switch rescan follow-up is NOT dropped!
        // Add 75 new Risk projects (5 full batches) + 1 new Mover project; switch to Movers during batch 5.
        for (let i = 100; i < 175; i++) {
          makeTableRow({ table: 'risk', project: `proj-big-${i}`, quotaKey: `kb-${i}` });
        }
        const moverLate = makeTableRow({ table: 'movers', project: 'proj-mover-late', quotaKey: 'kml-1' });
        let bigBatchIdx = 0;
        const lateBatches = [];
        vmContext.fetch = async (url) => {
          const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
          lateBatches.push(pids);
          bigBatchIdx++;
          if (bigBatchIdx === 5) {
            // While 5th (final) batch is in flight, user switches to #tab-movers!
            elementsById.get('tab-risk').classList.add('hidden');
            elementsById.get('tab-movers').classList.remove('hidden');
            window.QmsAlerts.loadRowAlertCoverage();
          }
          await new Promise((r) => setTimeout(r, 0));
          return {
            ok: true, status: 200,
            json: async () => ({
              enabled: true,
              checked_projects: pids,
              forbidden_projects: [],
              failed_projects: [],
              policies_by_project: Object.fromEntries(pids.map((p) => [p, {}])),
            }),
          };
        };
        await window.QmsAlerts.loadRowAlertCoverage();

        // (c, d, e) Test 403 session suppression, failed_projects / omitted / 5xx / network cooldowns via stubbed Date.now!
        elementsById.get('tab-movers').classList.add('hidden');
        elementsById.get('tab-risk').classList.remove('hidden');
        // Hide earlier risk rows so only error-test rows are visible.
        for (const r of riskRowsList) r.classList.add('hidden');

        makeTableRow({ table: 'risk', project: 'proj-403', quotaKey: 'ke-403' });
        makeTableRow({ table: 'risk', project: 'proj-fail', quotaKey: 'ke-fail' });
        makeTableRow({ table: 'risk', project: 'proj-omit', quotaKey: 'ke-omit' });

        setNow(1000000);
        const retryCalls = [];
        let mode = 'mixed';
        vmContext.fetch = async (url) => {
          const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
          retryCalls.push({ at: Date.now(), pids });
          if (mode === 'mixed') {
            return {
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: [],
                forbidden_projects: ['proj-403'],
                failed_projects: ['proj-fail'],
                // proj-omit silently dropped by server -> must also enter 30s cooldown!
                policies_by_project: {},
              }),
            };
          }
          if (mode === 'http500') {
            return { ok: false, status: 500, json: async () => ({ detail: 'boom' }) };
          }
          if (mode === 'network') {
            throw new Error('ECONNRESET');
          }
          return {
            ok: true, status: 200,
            json: async () => ({
              enabled: true,
              checked_projects: pids,
              forbidden_projects: [],
              failed_projects: [],
              policies_by_project: Object.fromEntries(pids.map((p) => [p, {}])),
            }),
          };
        };

        await window.QmsAlerts.loadRowAlertCoverage(); // t = 1,000,000 -> 403, fail, omit
        advanceNow(29999); // t = 1,029,999 -> still within 30s cooldown: 0 calls
        await window.QmsAlerts.loadRowAlertCoverage();
        const callsBeforeExpiry = retryCalls.length;

        advanceNow(1); // t = 1,030,000 -> cooldown expired; proj-403 MUST remain suppressed!
        mode = 'http500';
        await window.QmsAlerts.loadRowAlertCoverage(); // HTTP 500 -> releases inFlight & sets new 30s cooldown
        advanceNow(15000);
        await window.QmsAlerts.loadRowAlertCoverage(); // still cooling down -> 0 calls
        const callsDuring500Cooldown = retryCalls.length;

        advanceNow(15000); // t = 1,060,000 -> expires -> network error releases inFlight & sets new 30s cooldown
        mode = 'network';
        await window.QmsAlerts.loadRowAlertCoverage();
        advanceNow(30000); // t = 1,090,000 -> expires -> succeeds!
        mode = 'ok';
        await window.QmsAlerts.loadRowAlertCoverage();

        // Advance 1 hour and re-trigger -> proj-403 STILL never re-queried!
        advanceNow(3600000);
        await window.QmsAlerts.loadRowAlertCoverage();

        return {
          moversOnlyBatch,
          mover1Hydrated: mover1.slot.innerHTML.includes('Exists &#8599;'),
          mover2Hydrated: mover2.slot.innerHTML.includes('Exists &#8599;'),
          countAfterHierarchy,
          riskBatchSizes: riskBatches.map((b) => b.length),
          riskRow24Hydrated: riskEntries[24].slot.innerHTML.includes('Exists &#8599;'),
          maxConcurrent,
          lateBatches,
          moverLateSeen: lateBatches.some((b) => b.includes('proj-mover-late')),
          callsBeforeExpiry,
          callsDuring500Cooldown,
          retryCalls,
        };
        """
    )
    assert result["moversOnlyBatch"] == [["proj-m1", "proj-m2"]]
    assert result["mover1Hydrated"] is True
    assert result["mover2Hydrated"] is True
    assert result["countAfterHierarchy"] == 1
    assert result["riskBatchSizes"] == [15, 10]
    assert result["riskRow24Hydrated"] is True
    assert result["maxConcurrent"] == 1
    assert result["moverLateSeen"] is True
    assert result["callsBeforeExpiry"] == 1
    assert result["callsDuring500Cooldown"] == 2
    assert len(result["retryCalls"]) == 4
    # First call requested all 3; subsequent retries NEVER included proj-403 (session-suppressed).
    assert result["retryCalls"][0]["pids"] == ["proj-403", "proj-fail", "proj-omit"]
    for call in result["retryCalls"][1:]:
        assert call["pids"] == ["proj-fail", "proj-omit"]


def test_semantic_ui3_multisurface_sync_bell_separation_and_async_race_safety() -> None:
    """UI-3: Zero checkedProjects collision, 201/409 mid-switch sync, deletion revert, stale GET guards."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));
        const actionsEl = makeEl('drawer-console-actions');
        const covNoteEl = makeEl('alerts-pop-coverage-note', { classes: ['hidden'] });
        elementsById.set('drawer-console-actions', actionsEl);
        elementsById.set('alerts-pop-coverage-note', covNoteEl);

        // Quota 1 appears on Risk, Movers, AND Alerts Bell (beyond Bell's 10-project cap: proj-11).
        const risk1 = makeTableRow({ table: 'risk', project: 'proj-11', quotaKey: 'k-11' });
        const mover1 = makeTableRow({ table: 'movers', project: 'proj-11', quotaKey: 'k-11' });
        const bell1 = makeBellItem({ project: 'proj-11', quotaKey: 'k-11' });

        // Quota 2 for 409 & stale GET overwrite race.
        const risk2 = makeTableRow({ table: 'risk', project: 'proj-12', quotaKey: 'k-12' });
        const mover2 = makeTableRow({ table: 'movers', project: 'proj-12', quotaKey: 'k-12' });
        const bell2 = makeBellItem({ project: 'proj-12', quotaKey: 'k-12' });

        let resolveStalePoliciesGet, resolvePost201, resolveStaleBellGet;
        let policiesGetMode = 'stale-empty';

        vmContext.fetch = (url, opts) => {
          if (url.startsWith('/api/alerts/policies?')) {
            if (policiesGetMode === 'stale-empty') {
              return new Promise((res) => { resolveStalePoliciesGet = res; });
            }
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: ['proj-11'],
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project: {
                  'proj-11': {
                    'k-11': {
                      name: 'projects/proj-11/alertPolicies/old',
                      display_name: '[QMS] Stale Server',
                      enabled: true,
                      console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/old?project=proj-11',
                    },
                  },
                },
              }),
            });
          }
          if (url === '/api/alerts/coverage') {
            return new Promise((res) => { resolveStaleBellGet = res; });
          }
          if (url.startsWith('/api/alerts/context?') && url.includes('proj-11')) {
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => makeAlertContext({ project_id: 'proj-11', quota_key: 'k-11' }),
            });
          }
          if (url.startsWith('/api/alerts/context?') && url.includes('proj-12')) {
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => makeAlertContext({ project_id: 'proj-12', quota_key: 'k-12' }),
            });
          }
          if (url.startsWith('/api/alerts/context?') && url.includes('proj-other')) {
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => makeAlertContext({ project_id: 'proj-other', quota_key: 'k-other' }),
            });
          }
          if (url === '/api/alerts/policies' && opts && opts.method === 'POST') {
            const body = JSON.parse(opts.body);
            if (body.project_id === 'proj-11') {
              return new Promise((res) => { resolvePost201 = res; });
            }
            // proj-12 returns HTTP 409 disabled duplicate
            return Promise.resolve({
              ok: false, status: 409,
              json: async () => ({
                detail: 'duplicate',
                existing_policy: {
                  name: 'projects/proj-12/alertPolicies/409',
                  display_name: '[QMS] Dup Disabled',
                  enabled: false,
                  qms_quota_key: 'k-12',
                  console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/409?project=proj-12',
                },
              }),
            });
          }
          throw new Error('unexpected ' + url);
        };

        // 1. Start slow GET /api/alerts/policies (fetchStartSeq=0) & slow GET /api/alerts/coverage.
        const pStaleTable = window.QmsAlerts.loadRowAlertCoverage();
        const pStaleBell = window.QmsAlerts.loadAlertsBellCoverage(true);

        // 2. While BOTH GETs are in flight: create policy on proj-11 (201) AND switch Drawer to proj-other mid-POST!
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-11', service: 's', metric: 'm', limit: '', location: 'global' });
        const pPost = window.QmsAlerts.createPolicy();
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-other', service: 's', metric: 'm', limit: '', location: 'global' });
        resolvePost201({
          ok: true, status: 201,
          json: async () => ({
            policy: {
              name: 'projects/proj-11/alertPolicies/201',
              display_name: '[QMS] Fresh 201',
              enabled: true,
              qms_quota_key: 'k-11',
              console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/201?project=proj-11',
            },
          }),
        });
        await pPost;

        // Also reconcile HTTP 409 on proj-12!
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-12', service: 's', metric: 'm', limit: '', location: 'global' });
        await window.QmsAlerts.createPolicy();

        // 3. Now resolve the OLDER in-flight GET /api/alerts/policies with EMPTY snapshots for proj-11 & proj-12!
        // Monotonic mutationSeq MUST prevent stale GET from overwriting the newer 201 / 409 policies!
        resolveStalePoliciesGet({
          ok: true, status: 200,
          json: async () => ({
            enabled: true,
            checked_projects: ['proj-11', 'proj-12'],
            forbidden_projects: [],
            failed_projects: [],
            policies_by_project: { 'proj-11': {}, 'proj-12': {} },
          }),
        });
        await pStaleTable;

        // 4. Resolve Bell coverage with partial 8/14 (omitting proj-11 & proj-12):
        // (a) zero checkedProjects TypeError/collision; numeric note accurate!
        // (f) Bell does NOT wipe table rows AND Bell reflects proj-11 & proj-12 via project-scoped cache!
        resolveStaleBellGet({
          ok: true, status: 200,
          json: async () => ({
            enabled: true,
            checked_projects: 8,
            attempted_projects: 10,
            total_alert_projects: 14,
            truncated: true,
            policies_by_key: {},
          }),
        });
        await pStaleBell;

        const afterStaleResolve = {
          risk1: risk1.slot.innerHTML,
          mover1: mover1.slot.innerHTML,
          bell1: bell1.slot.innerHTML,
          risk2: risk2.slot.innerHTML,
          mover2: mover2.slot.innerHTML,
          bell2: bell2.slot.innerHTML,
          bellNote: covNoteEl.textContent,
        };

        // 5. External-deletion resurrection race: start a slow GET /api/alerts/policies for a new project
        // that resolves WITH an old policy AFTER loadDrawerAlertContext clears it externally!
        const riskDel = makeTableRow({ table: 'risk', project: 'proj-del', quotaKey: 'k-del' });
        const moverDel = makeTableRow({ table: 'movers', project: 'proj-del', quotaKey: 'k-del' });
        const bellDel = makeBellItem({ project: 'proj-del', quotaKey: 'k-del' });
        let resolveResurrectGet;
        vmContext.fetch = (url) => {
          if (url.startsWith('/api/alerts/policies?')) {
            return new Promise((res) => { resolveResurrectGet = res; });
          }
          if (url.startsWith('/api/alerts/context?') && url.includes('proj-del')) {
            return Promise.resolve({
              ok: true, status: 200,
              json: async () => makeAlertContext({
                project_id: 'proj-del',
                quota_key: 'k-del',
                creation_enabled: true,
                monitoring_error: null,
                existing_policy: null,
              }),
            });
          }
          throw new Error('unexpected ' + url);
        };
        const pDelGet = window.QmsAlerts.loadRowAlertCoverage();
        // External deletion confirmed via Drawer while GET is in flight!
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-del', service: 's', metric: 'm', limit: '', location: 'global' });
        resolveResurrectGet({
          ok: true, status: 200,
          json: async () => ({
            enabled: true,
            checked_projects: ['proj-del'],
            forbidden_projects: [],
            failed_projects: [],
            policies_by_project: {
              'proj-del': {
                'k-del': {
                  name: 'projects/proj-del/alertPolicies/zombie',
                  display_name: '[QMS] Zombie',
                  enabled: true,
                  console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/zombie?project=proj-del',
                },
              },
            },
          }),
        });
        await pDelGet;

        // Also confirm deleting proj-11 reverts Risk, Movers, AND Bell to Set Up!
        vmContext.fetch = async (url) => ({
          ok: true, status: 200,
          json: async () => makeAlertContext({
            project_id: 'proj-11',
            quota_key: 'k-11',
            creation_enabled: true,
            monitoring_error: null,
            existing_policy: null,
          }),
        });
        await window.QmsAlerts.loadDrawerAlertContext({ project: 'proj-11', service: 's', metric: 'm', limit: '', location: 'global' });

        return {
          afterStaleResolve,
          zombieBlocked: {
            risk: riskDel.slot.innerHTML.includes('Set Up') && !riskDel.slot.innerHTML.includes('Exists'),
            mover: moverDel.slot.innerHTML.includes('Set Up') && !moverDel.slot.innerHTML.includes('Exists'),
            bell: bellDel.slot.innerHTML.includes('Set Up') && !bellDel.slot.innerHTML.includes('Exists'),
          },
          deletedProj11: {
            risk: risk1.slot.innerHTML.includes('>Set Up</button>'),
            mover: mover1.slot.innerHTML.includes('>Set Up</button>'),
            bell: bell1.slot.innerHTML.includes('>Set Up</button>'),
          },
        };
        """
    )
    snap = result["afterStaleResolve"]
    assert "Exists &#8599;" in snap["risk1"]
    assert "Exists &#8599;" in snap["mover1"]
    assert "Exists &#8599;" in snap["bell1"]
    assert "Exists (Off) &#8599;" in snap["risk2"]
    assert "Exists (Off) &#8599;" in snap["mover2"]
    assert "Exists (Off) &#8599;" in snap["bell2"]
    assert "8 of 14 projects" in snap["bellNote"]
    assert "[object Set]" not in snap["bellNote"]
    assert result["zombieBlocked"] == {"risk": True, "mover": True, "bell": True}
    assert result["deletedProj11"] == {"risk": True, "mover": True, "bell": True}


def test_semantic_ui4_security_cross_project_xss_url_allowlist_tooltips_prototype_and_exports() -> (
    None
):
    """UI-4: Cross-project isolation, XSS escaping, URL allowlist, null-safe tooltips, prototype safety, exports."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));

        const rowA = makeTableRow({ table: 'risk', project: 'proj-a', quotaKey: 'k-b' });
        const rowB = makeTableRow({ table: 'risk', project: 'proj-b', quotaKey: 'k-b' });
        const rowXss = makeTableRow({ table: 'risk', project: 'proj-xss', quotaKey: 'k-xss' });
        const rowJsUrl = makeTableRow({ table: 'risk', project: 'proj-url', quotaKey: 'k-js' });
        const rowDataUrl = makeTableRow({ table: 'risk', project: 'proj-url', quotaKey: 'k-data' });
        const rowEvilHost = makeTableRow({ table: 'risk', project: 'proj-url', quotaKey: 'k-evil' });
        const rowHttp = makeTableRow({ table: 'risk', project: 'proj-url', quotaKey: 'k-http' });
        const rowNullMeta = makeTableRow({ table: 'risk', project: 'proj-meta', quotaKey: 'k-null' });
        const rowZeroCh = makeTableRow({ table: 'risk', project: 'proj-meta', quotaKey: 'k-ch0' });
        const rowOneCh = makeTableRow({ table: 'risk', project: 'proj-meta', quotaKey: 'k-ch1' });
        const rowTwoCh = makeTableRow({ table: 'risk', project: 'proj-meta', quotaKey: 'k-ch2' });
        const rowProto1 = makeTableRow({ table: 'risk', project: 'toString', quotaKey: 'constructor' });
        const rowProto2 = makeTableRow({ table: 'risk', project: '__proto__', quotaKey: '__proto__' });
        const rowProto3 = makeTableRow({ table: 'risk', project: 'proj-a', quotaKey: 'toString' });
        // Valid standard GCP project ID that collides with Object.prototype.constructor.
        const rowProtoValid = makeTableRow({ table: 'risk', project: 'constructor', quotaKey: 'valueOf' });

        const requestedPids = [];
        vmContext.fetch = async (url) => {
          const qs = new URLSearchParams(url.split('?')[1] || '');
          requestedPids.push(...qs.getAll('project_id'));
          return {
          ok: true, status: 200,
          json: async () => ({
            enabled: true,
            checked_projects: ['proj-a', 'proj-b', 'proj-xss', 'proj-url', 'proj-meta', 'constructor'],
            forbidden_projects: [],
            failed_projects: [],
            policies_by_project: {
              'constructor': {},
              // (a) Spoofed k-b inside proj-a must NEVER flip proj-b!
              'proj-a': {
                'k-b': {
                  name: 'projects/proj-a/alertPolicies/spoof',
                  display_name: '[QMS] Spoof',
                  enabled: true,
                  console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/spoof?project=proj-a',
                },
              },
              'proj-b': {},
              // (b) Malicious display_name & quote-injection in console_url
              'proj-xss': {
                'k-xss': {
                  name: 'projects/proj-xss/alertPolicies/1',
                  display_name: '"><img src=x onerror=alert(1)><script>evil()</script>',
                  enabled: true,
                  threshold_pct: 80,
                  channel_count: 1,
                  console_url: 'https://console.cloud.google.com/p?" onclick="alert(1)',
                },
              },
              // (c) Non-Console URLs MUST render non-clickable <span> without href
              'proj-url': {
                'k-js': { name: 'p1', display_name: 'JS', enabled: true, console_url: 'javascript:alert(1)' },
                'k-data': { name: 'p2', display_name: 'Data', enabled: true, console_url: 'data:text/html,<script>alert(1)</script>' },
                'k-evil': { name: 'p3', display_name: 'Evil', enabled: true, console_url: 'https://console.cloud.google.com.evil.com/p' },
                'k-http': { name: 'p4', display_name: 'HTTP', enabled: false, console_url: 'http://console.cloud.google.com/p' },
              },
              // (d) Null/missing metadata tooltips
              'proj-meta': {
                'k-null': { name: 'm0', display_name: '', enabled: true, threshold_pct: null, channel_count: undefined, console_url: 'https://console.cloud.google.com/p/0' },
                'k-ch0': { name: 'm1', display_name: 'ZeroCh', enabled: true, threshold_pct: undefined, channel_count: 0, console_url: 'https://console.cloud.google.com/p/1' },
                'k-ch1': { name: 'm2', display_name: 'OneCh', enabled: true, threshold_pct: 85, channel_count: 1, console_url: 'https://console.cloud.google.com/p/2' },
                'k-ch2': { name: 'm3', display_name: 'TwoCh', enabled: false, threshold_pct: 90, channel_count: 2, console_url: 'https://console.cloud.google.com/p/3' },
              },
            },
          }),
          };
        };

        await window.QmsAlerts.loadRowAlertCoverage();

        return {
          requestedPids,
          rowAFlipped: rowA.slot.innerHTML.includes('Exists &#8599;'),
          rowBStayedSetUp: rowB.slot.innerHTML.includes('>Set Up</button>') && !rowB.slot.innerHTML.includes('Exists'),
          xssHtml: rowXss.slot.innerHTML,
          unsafeUrlHtmls: [
            rowJsUrl.slot.innerHTML,
            rowDataUrl.slot.innerHTML,
            rowEvilHost.slot.innerHTML,
            rowHttp.slot.innerHTML,
          ],
          metaHtmls: [
            rowNullMeta.slot.innerHTML,
            rowZeroCh.slot.innerHTML,
            rowOneCh.slot.innerHTML,
            rowTwoCh.slot.innerHTML,
          ],
          protoStayedSetUp: [
            rowProto1.slot.innerHTML.includes('>Set Up</button>') && !rowProto1.slot.innerHTML.includes('Exists'),
            rowProto2.slot.innerHTML.includes('>Set Up</button>') && !rowProto2.slot.innerHTML.includes('Exists'),
            rowProto3.slot.innerHTML.includes('>Set Up</button>') && !rowProto3.slot.innerHTML.includes('Exists'),
            rowProtoValid.slot.innerHTML.includes('>Set Up</button>') && !rowProtoValid.slot.innerHTML.includes('Exists'),
          ],
          protoPolluted: Object.prototype.polluted !== undefined,
          publicExports: Object.keys(window.QmsAlerts).sort(),
        };
        """
    )
    assert result["rowAFlipped"] is True
    assert result["rowBStayedSetUp"] is True
    # XSS escaping
    assert "<img src=x" not in result["xssHtml"]
    assert "<script>evil()" not in result["xssHtml"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in result["xssHtml"]
    assert "&quot; onclick=&quot;alert(1)" in result["xssHtml"]
    # Non-Console URLs render <span> without href
    for unsafe_html in result["unsafeUrlHtmls"]:
        assert unsafe_html.startswith("<span ")
        assert "href=" not in unsafe_html
        assert "javascript:" not in unsafe_html
        assert "data:text/html" not in unsafe_html
        assert "evil.com" not in unsafe_html
    # Null-safe tooltips with zero undefined/NaN
    for meta_html in result["metaHtmls"]:
        assert "undefined" not in meta_html
        assert "NaN" not in meta_html
    assert "Existing GCP Cloud Monitoring alert policy" in result["metaHtmls"][0]
    assert "0 channels" in result["metaHtmls"][1]
    assert "1 channel" in result["metaHtmls"][2] and "1 channels" not in result["metaHtmls"][2]
    assert "2 channels" in result["metaHtmls"][3]
    # Prototype safety & project-ID syntax filtering
    assert result["protoStayedSetUp"] == [True, True, True, True]
    assert "constructor" in result["requestedPids"]
    assert "toString" not in result["requestedPids"]
    assert "__proto__" not in result["requestedPids"]
    assert result["protoPolluted"] is False
    # Encapsulation check: private internal store/state must not leak onto window.QmsAlerts.
    for leaked in (
        "PolicyStore",
        "bellCoverageState",
        "drawerAlertState",
        "policiesByProject",
        "checkedProjectIds",
    ):
        assert leaked not in result["publicExports"]
    for required_api in (
        "openRowAlert",
        "loadRowAlertCoverage",
        "scheduleRowHydration",
        "applyCoverageToTableRows",
        "loadAlertsBellCoverage",
        "applyCoverageToAlertsBell",
        "loadDrawerAlertContext",
        "createPolicy",
    ):
        assert required_api in result["publicExports"]


def _extract_index_inline_script(*, tracked_total: int = 0) -> str:
    """Render real dashboard/templates/index.html via Jinja2 and return its page inline <script>."""
    from dashboard.app import templates

    rendered = templates.get_template("index.html").render(
        request=None,
        summary={"tracked": tracked_total},
        facets=[],
        risk=[],
        movers=[],
        hierarchy=[],
        quality=[],
        freshness={},
        alerts=[],
        alert_threshold=0.8,
        alert_creation_enabled=True,
        authz=None,
        min_ratio=0.0,
        recommended_only=False,
        host_project="example-host-project",
        dataset="quota_monitoring",
        error=None,
    )
    scripts = [
        s
        for s in re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", rendered, re.DOTALL)
        if s.strip()
    ]
    # base.html contributes the global header script; index.html's {% block scripts %} is the last one.
    assert len(scripts) >= 2, f"expected base + index inline scripts, found {len(scripts)}"
    index_js = scripts[-1]
    assert "scheduleRowHydration" in index_js
    return index_js


@pytest.mark.parametrize("initial_hash", ["#risk", "#movers"])
def test_ts1_defer_script_boot_order_dynamic_risk_row_and_sort_hydration(
    initial_hash: str,
) -> None:
    """TS-1: Real index.html inline script executes before deferred alerts.js; DOMContentLoaded hydrates."""
    inline_js = _extract_index_inline_script()
    result = _run_node_harness(
        f"""
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', {{ dataset: {{ creationEnabled: 'true' }} }}));
        const tbody = makeEl('risk-body', {{ tagName: 'TBODY' }});
        elementsById.set('risk-body', tbody);
        vmContext.location.hash = {json.dumps(initial_hash)};

        // Seed 1 SSR Risk row and 1 SSR Movers row BEFORE inline script runs.
        const ssrRisk = makeTableRow({{ table: 'risk', project: 'proj-ssr-risk', quotaKey: 'k-ssr-r' }});
        tbody.appendChild(ssrRisk.tr);
        const ssrMover = makeTableRow({{ table: 'movers', project: 'proj-ssr-mover', quotaKey: 'k-ssr-m' }});

        const fetchLog = [];
        const fetchWaiters = [];
        function waitForFetchCount(target) {{
          if (fetchLog.length >= target) return Promise.resolve();
          return new Promise((resolve) => fetchWaiters.push({{ target, resolve }}));
        }}
        function flushMicrotasks() {{
          return Promise.resolve().then(() => Promise.resolve()).then(() => Promise.resolve());
        }}

        vmContext.fetch = async (url) => {{
          fetchLog.push(url);
          if (url.startsWith('/api/alerts/policies?')) {{
            const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
            const policies_by_project = {{}};
            for (const p of pids) {{
              if (p === 'proj-ssr-risk') {{
                policies_by_project[p] = {{
                  'k-ssr-r': {{
                    name: 'projects/proj-ssr-risk/alertPolicies/1',
                    display_name: '[QMS] SSR Risk',
                    enabled: true,
                    console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-ssr-risk',
                  }},
                  'k-dyn-cached': {{
                    name: 'projects/proj-ssr-risk/alertPolicies/2',
                    display_name: '[QMS] Dynamic Cached',
                    enabled: true,
                    console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/2?project=proj-ssr-risk',
                  }},
                }};
              }} else if (p === 'proj-ssr-mover') {{
                policies_by_project[p] = {{
                  'k-ssr-m': {{
                    name: 'projects/proj-ssr-mover/alertPolicies/3',
                    display_name: '[QMS] SSR Mover',
                    enabled: true,
                    console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/3?project=proj-ssr-mover',
                  }},
                }};
              }} else {{
                policies_by_project[p] = {{}};
              }}
            }}
            const resp = {{
              ok: true, status: 200,
              json: async () => ({{
                enabled: true,
                checked_projects: pids,
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project,
              }}),
            }};
            for (const w of fetchWaiters.splice(0)) {{
              if (fetchLog.length >= w.target) w.resolve();
              else fetchWaiters.push(w);
            }}
            return resp;
          }}
          throw new Error('unexpected ' + url);
        }};

        // Phase 1: Execute index.html inline <script> while window.QmsAlerts is UNDEFINED!
        const inlineSource = {json.dumps(inline_js)};
        const qmsUndefinedDuringInline = window.QmsAlerts === undefined;
        vm.runInContext(inlineSource, vmContext, {{ filename: 'index.html' }});
        const fetchesBeforeDefer = fetchLog.length;

        // Phase 2: Load deferred /static/alerts.js, then fire DOMContentLoaded!
        vm.runInContext(ALERTS_JS_SOURCE, vmContext, {{ filename: 'alerts.js' }});
        const bootDone = waitForFetchCount(1);
        document.dispatchEvent('DOMContentLoaded');
        await bootDone;
        await flushMicrotasks();

        const activeTabAfterBoot =
          !elementsById.get('tab-movers').classList.contains('hidden') ? 'movers' : 'risk';

        // Phase 3: Build a dynamic /api/risk row via real buildRiskRowElement()!
        const dynTr = vmContext.buildRiskRowElement({{
          project_id: 'proj-ssr-risk',
          service: 'compute.googleapis.com',
          quota_metric: 'compute.googleapis.com/gpus',
          limit_name: 'GPUS',
          location: 'us-central1',
          qms_quota_key: 'k-dyn-cached',
          adjuster: 'ENABLED',
          has_active_recommendation: false,
          is_auto_adjustable: 'FALSE',
          allows_quota_increase_request: 'TRUE',
          is_unlimited: false,
          limit_value: 8,
          limit_fmt: '8',
          peak_usage_7d: 6,
          peak7_fmt: '6',
          peak_ratio_7d: 0.75,
          pct7_fmt: '75.0%',
          sev7: 'elevated',
          peak_ratio_30d: 0.80,
          pct30_fmt: '80.0%',
          sev30: 'warning',
        }});
        const dynInitialHtml = dynTr.innerHTML;
        const dynQuotaKey = dynTr.dataset.quotaKey;
        const dynSlot = dynTr.querySelector('[data-row-alert-slot]');
        const dynInitialSlotState = dynSlot ? dynSlot.dataset.alertState : null;

        // Appending dynamic row for ALREADY-CACHED proj-ssr-risk hydrates synchronously with 0 extra fetch!
        tbody.appendChild(dynTr);
        const fetchesBeforeDynApply = fetchLog.length;
        window.QmsAlerts.applyCoverageToTableRows();
        const fetchesAfterDynApply = fetchLog.length;
        const dynHydratedHtml = dynSlot ? dynSlot.innerHTML : '';

        // Phase 4: Switch to #risk and add an uncached row, then trigger sortRiskTable() -> hydrates immediately!
        const expectedBeforeSort = fetchLog.length + (activeTabAfterBoot === 'movers' ? 1 : 0);
        const tabSwitchDone = waitForFetchCount(expectedBeforeSort);
        vmContext.showTab('risk');
        await tabSwitchDone;
        await flushMicrotasks();

        const sortTr = vmContext.buildRiskRowElement({{
          project_id: 'proj-sort-new',
          service: 'compute.googleapis.com',
          quota_metric: 'compute.googleapis.com/cpus',
          limit_name: 'CPUS',
          location: 'us-central1',
          qms_quota_key: 'k-sort-new',
          adjuster: 'ENABLED',
          limit_value: 100,
          limit_fmt: '100',
          peak7_fmt: '50',
          pct7_fmt: '50.0%',
          sev7: 'elevated',
          pct30_fmt: '50.0%',
          sev30: 'elevated',
        }});
        tbody.appendChild(sortTr);
        const sortDone = waitForFetchCount(fetchLog.length + 1);
        vmContext.sortRiskTable(0, 'str');
        await sortDone;
        await flushMicrotasks();

        return {{
          qmsUndefinedDuringInline,
          fetchesBeforeDefer,
          activeTabAfterBoot,
          fetchLog,
          ssrRiskHydrated: ssrRisk.slot.innerHTML.includes('Exists &#8599;'),
          ssrMoverHydrated: ssrMover.slot.innerHTML.includes('Exists &#8599;'),
          dynQuotaKey,
          dynInitialSlotState,
          dynHasSetUpAndUnifiedHandler:
            dynInitialHtml.includes('data-row-alert-slot') &&
            dynInitialHtml.includes('data-alert-state="none"') &&
            dynInitialHtml.includes('QmsAlerts.openRowAlert(this, event)') &&
            dynInitialHtml.includes('>Set Up</button>'),
          dynSyncHydratedWithoutFetch:
            fetchesAfterDynApply === fetchesBeforeDynApply &&
            dynHydratedHtml.includes('Exists &#8599;'),
          sortTriggeredHydration: fetchLog.some((u) => u.includes('proj-sort-new')),
        }};
        """,
        load_alerts_js=False,
    )
    assert result["qmsUndefinedDuringInline"] is True
    assert result["fetchesBeforeDefer"] == 0
    if initial_hash == "#risk":
        assert result["activeTabAfterBoot"] == "risk"
        assert result["ssrRiskHydrated"] is True
        assert result["dynSyncHydratedWithoutFetch"] is True
    else:
        assert result["activeTabAfterBoot"] == "movers"
        assert result["ssrMoverHydrated"] is True
        assert result["fetchLog"][0] == "/api/alerts/policies?project_id=proj-ssr-mover"
    assert result["dynQuotaKey"] == "k-dyn-cached"
    assert result["dynInitialSlotState"] == "none"
    assert result["dynHasSetUpAndUnifiedHandler"] is True
    assert result["sortTriggeredHydration"] is True


def test_jump_to_project_and_server_filtered_rows_hydrate_only_target_project() -> None:
    """Regression: jumpToProject from #hierarchy & fetchServerFilteredRows hydrate only filtered slice."""
    inline_js = _extract_index_inline_script(tracked_total=600)
    result = _run_node_harness(
        f"""
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', {{ dataset: {{ creationEnabled: 'true' }} }}));
        const tbody = makeEl('risk-body', {{ tagName: 'TBODY' }});
        elementsById.set('risk-body', tbody);
        vmContext.location.hash = '#hierarchy';

        // Seed 16 unrelated projects in #risk-body while #hierarchy is active (unhydrated).
        for (let i = 0; i < 16; i++) {{
          const r = makeTableRow({{ table: 'risk', project: `proj-other-${{i}}`, quotaKey: `k-o-${{i}}` }});
          tbody.appendChild(r.tr);
        }}

        const policyCalls = [];
        let resolvePolicyFetch;
        const policyFetchDone = new Promise((r) => {{ resolvePolicyFetch = r; }});
        vmContext.fetch = async (url) => {{
          if (url.startsWith('/api/risk?')) {{
            return {{
              ok: true, status: 200,
              json: async () => ({{
                count: 1,
                rows: [{{
                  project_id: 'proj-target',
                  service: 'compute.googleapis.com',
                  quota_metric: 'compute.googleapis.com/cpus',
                  limit_name: 'CPUS',
                  location: 'us-central1',
                  qms_quota_key: 'k-target',
                  adjuster: 'ENABLED',
                  has_active_recommendation: false,
                  is_auto_adjustable: 'FALSE',
                  allows_quota_increase_request: 'TRUE',
                  is_unlimited: false,
                  limit_value: 100,
                  limit_fmt: '100',
                  peak_usage_7d: 85,
                  peak7_fmt: '85',
                  peak_ratio_7d: 0.85,
                  pct7_fmt: '85.0%',
                  sev7: 'warning',
                  peak_ratio_30d: 0.85,
                  pct30_fmt: '85.0%',
                  sev30: 'warning',
                }}],
              }}),
            }};
          }}
          if (url.startsWith('/api/alerts/policies?')) {{
            const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
            policyCalls.push(pids);
            const resp = {{
              ok: true, status: 200,
              json: async () => ({{
                enabled: true,
                checked_projects: pids,
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project: {{
                  'proj-target': {{
                    'k-target': {{
                      name: 'projects/proj-target/alertPolicies/t1',
                      display_name: '[QMS] Target Alert',
                      enabled: true,
                      console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/t1?project=proj-target',
                    }},
                  }},
                }},
              }}),
            }};
            resolvePolicyFetch();
            return resp;
          }}
          throw new Error('unexpected ' + url);
        }};

        vm.runInContext({json.dumps(inline_js)}, vmContext, {{ filename: 'index.html' }});
        vm.runInContext(ALERTS_JS_SOURCE, vmContext, {{ filename: 'alerts.js' }});
        document.dispatchEvent('DOMContentLoaded');
        await Promise.resolve();

        const policyCallsOnHierarchy = policyCalls.length;
        vmContext.jumpToProject('proj-target');
        await policyFetchDone;
        await Promise.resolve().then(() => Promise.resolve()).then(() => Promise.resolve());

        const targetRow = tbody.children[0];
        const targetSlot = targetRow ? targetRow.querySelector('[data-row-alert-slot]') : null;
        return {{
          policyCallsOnHierarchy,
          policyCalls,
          targetHydrated: Boolean(targetSlot && targetSlot.innerHTML.includes('Exists &#8599;')),
        }};
        """,
        load_alerts_js=False,
    )
    assert result["policyCallsOnHierarchy"] == 0
    # Must query ONLY proj-target (never wasted 15-project unfiltered batch!).
    assert result["policyCalls"] == [["proj-target"]]
    assert result["targetHydrated"] is True


def test_drawer_stale_context_get_cannot_erase_overlapping_post_create() -> None:
    """Regression: stale GET /api/alerts/context resolving after POST 201 keeps policy across all surfaces."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));
        elementsById.set('drawer-console-actions', makeEl('drawer-console-actions'));
        const riskRow = makeTableRow({ table: 'risk', project: 'proj-race', quotaKey: 'k-race' });
        const moverRow = makeTableRow({ table: 'movers', project: 'proj-race', quotaKey: 'k-race' });
        const bell = makeBellItem({ project: 'proj-race', quotaKey: 'k-race' });

        let resolvePost;
        let resolveStaleCtx;
        let ctxCalls = 0;

        vmContext.fetch = async (url, opts) => {
          if (url.startsWith('/api/alerts/context?')) {
            ctxCalls++;
            if (ctxCalls === 1) {
              return {
                ok: true, status: 200,
                json: async () => makeAlertContext({
                  project_id: 'proj-race', quota_key: 'k-race', existing_policy: null,
                }),
              };
            }
            // Second context fetch (reopen) starts BEFORE POST commits and resolves AFTER POST 201!
            return new Promise((res) => { resolveStaleCtx = res; });
          }
          if (url === '/api/alerts/policies' && opts && opts.method === 'POST') {
            return new Promise((res) => { resolvePost = res; });
          }
          throw new Error('unexpected ' + url);
        };

        const meta = { project: 'proj-race', service: 'compute.googleapis.com', metric: 'compute.googleapis.com/cpus', limit: 'CPUS', location: 'us-central1' };
        await window.QmsAlerts.loadDrawerAlertContext(meta, { focusAlert: true });

        // 1. Click Create -> POST in flight.
        const postPromise = window.QmsAlerts.createPolicy();

        // 2. User closes Drawer and immediately reopens same quota -> GET /api/alerts/context #2 starts.
        window.QmsAlerts.onDrawerClose();
        const reopenPromise = window.QmsAlerts.loadDrawerAlertContext(meta, { focusAlert: true });

        // 3. POST resolves FIRST with HTTP 201 -> records new policy across Risk, Movers, Bell.
        const createdPolicy = {
          name: 'projects/proj-race/alertPolicies/new1',
          display_name: '[QMS] Created While Reopening',
          enabled: true,
          qms_quota_key: 'k-race',
          threshold_pct: 80,
          limit_value: 100,
          channel_count: 1,
          console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/new1?project=proj-race',
        };
        resolvePost({ ok: true, status: 201, json: async () => ({ policy: createdPolicy }) });
        await postPromise;

        // 4. Stale GET /api/alerts/context #2 resolves AFTER POST 201 with pre-create existing_policy=null.
        resolveStaleCtx({
          ok: true, status: 200,
          json: async () => makeAlertContext({
            project_id: 'proj-race', quota_key: 'k-race', existing_policy: null,
          }),
        });
        await reopenPromise;

        const drawerHtml = elementsById.get('drawer-console-actions').innerHTML;
        return {
          riskStillExists: riskRow.slot.innerHTML.includes('Exists &#8599;'),
          moverStillExists: moverRow.slot.innerHTML.includes('Exists &#8599;'),
          bellStillExists: bell.slot.innerHTML.includes('Exists &#8599;'),
          drawerReconciledToActive: drawerHtml.includes('GCP Alert Active') && !drawerHtml.includes('btn-create-gcp-alert'),
        };
        """
    )
    assert result["riskStillExists"] is True
    assert result["moverStillExists"] is True
    assert result["bellStillExists"] is True
    assert result["drawerReconciledToActive"] is True


def test_tst3_and_sa2_inline_script_syntax_css_tokens_and_template_parity() -> None:
    """TST-3 & SA-2: node --check on alerts.js + Jinja-rendered index.html script, CSS cascade & token audit."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not installed")

    # 1. Syntax check dashboard/static/alerts.js.
    chk_alerts = subprocess.run(  # noqa: S603
        [node_bin, "--check", str(ALERTS_JS_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert chk_alerts.returncode == 0, chk_alerts.stderr

    # 2. Syntax check real Jinja-rendered inline script from dashboard/templates/index.html.
    inline_js = _extract_index_inline_script()
    chk_inline = subprocess.run(  # noqa: S603
        [node_bin, "--check"],
        input=inline_js,
        capture_output=True,
        text=True,
        check=False,
    )
    assert chk_inline.returncode == 0, chk_inline.stderr

    # 3. Essential boot/layout contract parity across base.html, index.html, and alerts.css.
    index_html = INDEX_HTML_PATH.read_text()
    base_html = BASE_HTML_PATH.read_text()
    alerts_css = ALERTS_CSS_PATH.read_text()

    assert '<script defer src="/static/alerts.js?v={{ asset_version }}"></script>' in base_html
    assert 'data-alert-coverage-slot data-alert-state="none"' in base_html
    assert '<template id="qms-set-up-btn-tpl">' in base_html
    assert ">Set alert</button>" not in base_html
    assert "function openRowAlert(" not in index_html
    assert ">Alert</button>" not in index_html
    assert index_html.count("data-alert-tab") >= 2
    assert index_html.count('<col class="col-alert">') >= 2

    # CSS cascade & design-token parity: .alert-cov-pill.alert-row-link MUST appear after
    # .alert-cov-pill so its padding/font-size/line-height match .btn-row-alert without override.
    pos_pill = alerts_css.index(".alert-cov-pill {")
    pos_row_link = alerts_css.index(".alert-cov-pill.alert-row-link {")
    assert pos_row_link > pos_pill
    assert "--alert-col-width: 112px;" in alerts_css
    assert "col.col-alert {" in alerts_css
    assert ".btn-row-alert.btn-mini {" in alerts_css
    assert ".console-table tbody tr td.cell-alert {" in alerts_css
    assert "min-width: var(--alert-col-width);" in alerts_css
    assert "var(--sev-ok-bg)" in alerts_css
    assert "var(--sev-unknown-bg)" in alerts_css
    assert "var(--brand-blue)" in alerts_css


def test_legacy_domain_scoped_project_id_does_not_poison_valid_row_batch() -> None:
    """Regression: legacy domain-scoped BigQuery project ID never poisons /api/alerts/policies batch."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));

        const legacyRow = makeTableRow({ table: 'risk', project: 'example.com:legacy-app', quotaKey: 'k-legacy' });
        const validRows = [];
        for (let i = 1; i <= 19; i++) {
          const pid = `proj-${String(i).padStart(2, '0')}`;
          validRows.push(makeTableRow({ table: 'risk', project: pid, quotaKey: `k-${i}` }));
        }

        const batches = [];
        vmContext.fetch = async (url) => {
          const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
          batches.push(pids);
          if (pids.some((p) => p.includes(':'))) {
            return { ok: false, status: 400, json: async () => ({ detail: 'invalid project id' }) };
          }
          const byProject = {};
          for (const p of pids) {
            const num = parseInt(p.split('-')[1], 10);
            byProject[p] = {
              [`k-${num}`]: {
                name: `projects/${p}/alertPolicies/1`,
                display_name: `[QMS] ${p}`,
                enabled: true,
                console_url: `https://console.cloud.google.com/monitoring/alerting/policies/1?project=${p}`,
              },
            };
          }
          return {
            ok: true, status: 200,
            json: async () => ({
              enabled: true,
              checked_projects: pids,
              forbidden_projects: [],
              failed_projects: [],
              policies_by_project: byProject,
            }),
          };
        };

        await window.QmsAlerts.loadRowAlertCoverage();

        return {
          batchSizes: batches.map((b) => b.length),
          sentLegacyId: batches.flat().includes('example.com:legacy-app'),
          legacyStayedSetUp: legacyRow.slot.innerHTML.includes('>Set Up</button>'),
          allValidHydrated: validRows.every((r) => r.slot.innerHTML.includes('Exists &#8599;')),
        };
        """
    )
    assert result["sentLegacyId"] is False
    assert result["batchSizes"] == [15, 4]
    assert result["legacyStayedSetUp"] is True
    assert result["allValidHydrated"] is True


def test_tab_switch_rescan_runs_after_transient_batch_failure() -> None:
    """Regression: switching to #tab-movers while #tab-risk batch fails still hydrates #tab-movers."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));

        const riskRow = makeTableRow({ table: 'risk', project: 'proj-risk-fail', quotaKey: 'k-rf' });
        const moverRow = makeTableRow({ table: 'movers', project: 'proj-mover-ok', quotaKey: 'k-mo' });

        let releaseRiskFailure;
        const batches = [];
        vmContext.fetch = async (url) => {
          const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
          batches.push(pids);
          if (pids.includes('proj-risk-fail')) {
            return new Promise((res) => { releaseRiskFailure = res; });
          }
          return {
            ok: true, status: 200,
            json: async () => ({
              enabled: true,
              checked_projects: pids,
              forbidden_projects: [],
              failed_projects: [],
              policies_by_project: {
                'proj-mover-ok': {
                  'k-mo': {
                    name: 'projects/proj-mover-ok/alertPolicies/1',
                    display_name: '[QMS] Mover OK',
                    enabled: true,
                    console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-mover-ok',
                  },
                },
              },
            }),
          };
        };

        const runPromise = window.QmsAlerts.loadRowAlertCoverage();
        await Promise.resolve();

        // While Risk batch is in flight, switch to Movers and request hydration.
        elementsById.get('tab-risk').classList.add('hidden');
        elementsById.get('tab-movers').classList.remove('hidden');
        window.QmsAlerts.loadRowAlertCoverage();

        // Risk batch fails with HTTP 500 -> coalesced Movers rescan must still run.
        releaseRiskFailure({ ok: false, status: 500, json: async () => ({ detail: 'boom' }) });
        await runPromise;

        return {
          batches,
          riskStayedSetUp: riskRow.slot.innerHTML.includes('>Set Up</button>'),
          moverHydrated: moverRow.slot.innerHTML.includes('Exists &#8599;'),
        };
        """
    )
    assert result["batches"] == [["proj-risk-fail"], ["proj-mover-ok"]]
    assert result["riskStayedSetUp"] is True
    assert result["moverHydrated"] is True


def test_stale_bell_policy_reverts_after_newer_empty_project_snapshot() -> None:
    """Regression: newer empty GET /api/alerts/policies supersedes stale Bell cache, and vice versa."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));

        const riskRow = makeTableRow({ table: 'risk', project: 'proj-sync', quotaKey: 'k-sync' });
        const bellItem = makeBellItem({ project: 'proj-sync', quotaKey: 'k-sync' });

        let bellPol = {
          name: 'projects/proj-sync/alertPolicies/1',
          display_name: '[QMS] Sync Alert',
          enabled: true,
          qms_quota_key: 'k-sync',
          console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-sync',
        };
        let rowPolicies = {};

        vmContext.fetch = async (url) => {
          if (url === '/api/alerts/coverage') {
            return {
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: 1,
                attempted_projects: 1,
                total_alert_projects: 1,
                truncated: false,
                policies_by_key: bellPol ? { 'k-sync': bellPol } : {},
              }),
            };
          }
          if (url.startsWith('/api/alerts/policies?')) {
            return {
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: ['proj-sync'],
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project: { 'proj-sync': rowPolicies },
              }),
            };
          }
          throw new Error('unexpected ' + url);
        };

        // 1. Bell opens on #tab-hierarchy caching pol1.
        await window.QmsAlerts.loadAlertsBellCoverage(false);
        const bellAfterInitial = bellItem.slot.innerHTML.includes('Exists &#8599;');

        // 2. Policy deleted externally; user switches to #tab-risk -> empty project snapshot supersedes stale Bell!
        await window.QmsAlerts.loadRowAlertCoverage();
        const riskAfterEmpty = riskRow.slot.innerHTML.includes('>Set Up</button>');
        const bellAfterEmpty = bellItem.slot.innerHTML.includes('>Set Up</button>');

        // 3. Policy re-created externally; forced Bell refresh (newer bellSnapshotSeq) restores Bell badge!
        await window.QmsAlerts.loadAlertsBellCoverage(true);
        const bellAfterNewerRefresh = bellItem.slot.innerHTML.includes('Exists &#8599;');

        return {
          bellAfterInitial,
          riskAfterEmpty,
          bellAfterEmpty,
          bellAfterNewerRefresh,
        };
        """
    )
    assert result["bellAfterInitial"] is True
    assert result["riskAfterEmpty"] is True
    assert result["bellAfterEmpty"] is True
    assert result["bellAfterNewerRefresh"] is True


def test_jump_to_project_falls_back_and_hydrates_on_risk_api_500() -> None:
    """Regression: HTTP 500 from /api/risk after jumpToProject still filters DOM and hydrates target."""
    inline_js = _extract_index_inline_script(tracked_total=600)
    result = _run_node_harness(
        f"""
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', {{ dataset: {{ creationEnabled: 'true' }} }}));
        const tbody = makeEl('risk-body', {{ tagName: 'TBODY' }});
        elementsById.set('risk-body', tbody);
        vmContext.location.hash = '#hierarchy';

        const otherRow = makeTableRow({{ table: 'risk', project: 'proj-other', quotaKey: 'k-other' }});
        const targetRow = makeTableRow({{ table: 'risk', project: 'proj-target', quotaKey: 'k-target' }});
        tbody.appendChild(otherRow.tr);
        tbody.appendChild(targetRow.tr);

        const policyCalls = [];
        let resolvePolicyFetch;
        const policyFetchDone = new Promise((r) => {{ resolvePolicyFetch = r; }});
        vmContext.fetch = async (url) => {{
          if (url.startsWith('/api/risk?')) {{
            return {{ ok: false, status: 500, json: async () => ({{ detail: 'warehouse error' }}) }};
          }}
          if (url.startsWith('/api/alerts/policies?')) {{
            const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
            policyCalls.push(pids);
            const resp = {{
              ok: true, status: 200,
              json: async () => ({{
                enabled: true,
                checked_projects: pids,
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project: {{
                  'proj-target': {{
                    'k-target': {{
                      name: 'projects/proj-target/alertPolicies/t500',
                      display_name: '[QMS] Target Fallback',
                      enabled: true,
                      console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/t500?project=proj-target',
                    }},
                  }},
                }},
              }}),
            }};
            resolvePolicyFetch();
            return resp;
          }}
          throw new Error('unexpected ' + url);
        }};

        vm.runInContext({json.dumps(inline_js)}, vmContext, {{ filename: 'index.html' }});
        vm.runInContext(ALERTS_JS_SOURCE, vmContext, {{ filename: 'alerts.js' }});
        document.dispatchEvent('DOMContentLoaded');
        await Promise.resolve();

        let resolveTargetPatched;
        const targetPatched = new Promise((r) => {{ resolveTargetPatched = r; }});
        const origSlotDesc = Object.getOwnPropertyDescriptor(targetRow.slot, 'innerHTML');
        Object.defineProperty(targetRow.slot, 'innerHTML', {{
          get() {{ return origSlotDesc.get.call(this); }},
          set(v) {{
            origSlotDesc.set.call(this, v);
            if (String(v).includes('Exists &#8599;')) resolveTargetPatched();
          }},
          enumerable: true,
          configurable: true,
        }});

        vmContext.jumpToProject('proj-target');
        await policyFetchDone;
        await targetPatched;

        return {{
          policyCalls,
          otherHidden: otherRow.tr.classList.contains('hidden'),
          targetHydrated: targetRow.slot.innerHTML.includes('Exists &#8599;'),
        }};
        """,
        load_alerts_js=False,
    )
    assert result["policyCalls"] == [["proj-target"]]
    assert result["otherHidden"] is True
    assert result["targetHydrated"] is True


def test_reopened_drawer_reconciles_when_overlapping_post_resolves_after_fast_context_get() -> (
    None
):
    """Regression: fast GET /api/alerts/context resolving before slower POST 201/409 updates open Drawer."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));
        elementsById.set('drawer-console-actions', makeEl('drawer-console-actions'));
        const riskRow = makeTableRow({ table: 'risk', project: 'proj-rev', quotaKey: 'k-rev' });

        let resolvePost;
        let postStatus = 201;
        vmContext.fetch = async (url, opts) => {
          if (url.startsWith('/api/alerts/context?')) {
            return {
              ok: true, status: 200,
              json: async () => makeAlertContext({
                project_id: 'proj-rev', quota_key: 'k-rev', existing_policy: null,
              }),
            };
          }
          if (url === '/api/alerts/policies' && opts && opts.method === 'POST') {
            return new Promise((res) => { resolvePost = res; });
          }
          throw new Error('unexpected ' + url);
        };

        const meta = { project: 'proj-rev', service: 'compute.googleapis.com', metric: 'compute.googleapis.com/cpus', limit: 'CPUS', location: 'us-central1' };
        await window.QmsAlerts.loadDrawerAlertContext(meta, { focusAlert: true });

        // 1. Click Create -> slow POST starts.
        const postPromise = window.QmsAlerts.createPolicy();

        // 2. Close Drawer and immediately reopen same quota -> fast GET resolves FIRST with existing_policy=null.
        window.QmsAlerts.onDrawerClose();
        await window.QmsAlerts.loadDrawerAlertContext(meta, { focusAlert: true });
        const drawerBeforePost = elementsById.get('drawer-console-actions').innerHTML;

        // 3. Slower POST 201 resolves AFTER reopened GET -> open Drawer must flip to Active (no Create button).
        const createdPolicy = {
          name: 'projects/proj-rev/alertPolicies/rev201',
          display_name: '[QMS] Created Late',
          enabled: true,
          qms_quota_key: 'k-rev',
          threshold_pct: 80,
          limit_value: 100,
          channel_count: 1,
          console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/rev201?project=proj-rev',
        };
        resolvePost({ ok: true, status: postStatus, json: async () => ({ policy: createdPolicy }) });
        await postPromise;
        const drawerAfterPost201 = elementsById.get('drawer-console-actions').innerHTML;

        return {
          hadCreateBeforePost: drawerBeforePost.includes('btn-create-gcp-alert'),
          drawerReconciledToActive:
            drawerAfterPost201.includes('GCP Alert Active') &&
            !drawerAfterPost201.includes('btn-create-gcp-alert'),
          riskHydrated: riskRow.slot.innerHTML.includes('Exists &#8599;'),
        };
        """
    )
    assert result["hadCreateBeforePost"] is True
    assert result["drawerReconciledToActive"] is True
    assert result["riskHydrated"] is True


def test_newer_bell_snapshot_supersedes_older_non_empty_project_cache() -> None:
    """Regression: newer Bell /api/alerts/coverage snapshot (enabled->disabled) supersedes older project cache."""
    result = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));

        const riskRow = makeTableRow({ table: 'risk', project: 'proj-edit', quotaKey: 'k-edit' });
        const bellItem = makeBellItem({ project: 'proj-edit', quotaKey: 'k-edit' });

        vmContext.fetch = async (url) => {
          if (url.startsWith('/api/alerts/policies?')) {
            return {
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: ['proj-edit'],
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project: {
                  'proj-edit': {
                    'k-edit': {
                      name: 'projects/proj-edit/alertPolicies/1',
                      display_name: '[QMS] Enabled v1',
                      enabled: true,
                      qms_quota_key: 'k-edit',
                      console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-edit',
                    },
                  },
                },
              }),
            };
          }
          if (url === '/api/alerts/coverage') {
            return {
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: 1,
                attempted_projects: 1,
                total_alert_projects: 1,
                truncated: false,
                policies_by_key: {
                  'k-edit': {
                    name: 'projects/proj-edit/alertPolicies/1',
                    display_name: '[QMS] Disabled v2',
                    enabled: false,
                    qms_quota_key: 'k-edit',
                    console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/1?project=proj-edit',
                  },
                },
              }),
            };
          }
          throw new Error('unexpected ' + url);
        };

        // 1. Risk hydrates enabled v1 (projectSnapshotSeq = 1).
        await window.QmsAlerts.loadRowAlertCoverage();
        const bellAfterRow = bellItem.slot.innerHTML;

        // 2. Policy disabled externally; Bell opens & fetches newer disabled v2 (bellSnapshotSeq = 2).
        await window.QmsAlerts.loadAlertsBellCoverage(false);
        const bellAfterBellRefresh = bellItem.slot.innerHTML;

        return {
          riskEnabled: riskRow.slot.innerHTML.includes('Exists &#8599;'),
          bellWasEnabled: bellAfterRow.includes('Exists &#8599;'),
          bellUpdatedToDisabled:
            bellAfterBellRefresh.includes('Exists (Off) &#8599;') &&
            bellAfterBellRefresh.includes('[QMS] Disabled v2'),
        };
        """
    )
    assert result["riskEnabled"] is True
    assert result["bellWasEnabled"] is True
    assert result["bellUpdatedToDisabled"] is True


def test_tab_switch_during_tenth_batch_still_hydrates_movers_and_outage_halts_after_one_batch() -> (
    None
):
    """Regression: batch #10 tab switch still gets 1 bounded follow-up; 100% failed_projects stops after 1 batch."""
    # Part 1: 100% failed_projects across 30 projects stops after 1 batch (no 5-batch outage amplification).
    outage_res = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));
        for (let i = 0; i < 32; i++) {
          makeTableRow({ table: 'risk', project: `proj-out-${String(i).padStart(2, '0')}`, quotaKey: `ko-${i}` });
        }
        let batchCalls = 0;
        vmContext.fetch = async (url) => {
          batchCalls++;
          const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
          return {
            ok: true, status: 200,
            json: async () => ({
              enabled: true,
              checked_projects: [],
              forbidden_projects: [],
              failed_projects: pids,
              policies_by_project: {},
            }),
          };
        };
        await window.QmsAlerts.loadRowAlertCoverage();
        return { batchCalls };
        """
    )
    assert outage_res["batchCalls"] == 1

    # Part 2: Coalesced tab switch to #tab-movers during batch #10 still hydrates #tab-movers.
    cap_res = _run_node_harness(
        """
        ensureTabPanels();
        elementsById.set('alerts-popover', makeEl('alerts-popover', { dataset: { creationEnabled: 'true' } }));
        for (let i = 0; i < 160; i++) {
          makeTableRow({ table: 'risk', project: `proj-cap-${String(i).padStart(3, '0')}`, quotaKey: `kc-${i}` });
        }
        const moverRow = makeTableRow({ table: 'movers', project: 'proj-mover-10', quotaKey: 'km-10' });

        let batchCalls = 0;
        const moverBatches = [];
        vmContext.fetch = async (url) => {
          batchCalls++;
          const pids = new URLSearchParams(url.split('?')[1] || '').getAll('project_id');
          // Trigger a filter rescan on batch #5 so loop advances to batch #10.
          if (batchCalls === 5) {
            window.QmsAlerts.loadRowAlertCoverage();
          }
          // On batch #10 (hard cap), user switches to #tab-movers!
          if (batchCalls === 10) {
            elementsById.get('tab-risk').classList.add('hidden');
            elementsById.get('tab-movers').classList.remove('hidden');
            window.QmsAlerts.loadRowAlertCoverage();
          }
          if (pids.includes('proj-mover-10')) {
            moverBatches.push(pids);
            return {
              ok: true, status: 200,
              json: async () => ({
                enabled: true,
                checked_projects: pids,
                forbidden_projects: [],
                failed_projects: [],
                policies_by_project: {
                  'proj-mover-10': {
                    'km-10': {
                      name: 'projects/proj-mover-10/alertPolicies/m10',
                      display_name: '[QMS] Mover 10',
                      enabled: true,
                      console_url: 'https://console.cloud.google.com/monitoring/alerting/policies/m10?project=proj-mover-10',
                    },
                  },
                },
              }),
            };
          }
          return {
            ok: true, status: 200,
            json: async () => ({
              enabled: true,
              checked_projects: pids,
              forbidden_projects: [],
              failed_projects: [],
              policies_by_project: Object.fromEntries(pids.map((p) => [p, {}])),
            }),
          };
        };

        await window.QmsAlerts.loadRowAlertCoverage();
        return {
          batchCalls,
          moverBatches,
          moverHydrated: moverRow.slot.innerHTML.includes('Exists &#8599;'),
        };
        """
    )
    assert cap_res["batchCalls"] == 11
    assert cap_res["moverBatches"] == [["proj-mover-10"]]
    assert cap_res["moverHydrated"] is True
