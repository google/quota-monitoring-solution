/*
 * Copyright 2026 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     https://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/* QMS Alert Builder, Alerts Bell Coverage, Table Row Hydration, and Quota Lookup Controller.
 *
 * All PromQL, AlertPolicy JSON, and GA gcloud CLI invocation prefixes originate
 * from the server (/api/alerts/context). When the user selects notification
 * channels or threshold presets locally, the client injects notificationChannels
 * into the server-generated policy_payload and formats it with the server-owned
 * gcloud_command_prefix. Every string from GCP Monitoring APIs or errors is
 * HTML-escaped before DOM insertion, and external links are strictly validated
 * against https://console.cloud.google.com/.
 *
 * Internal sections:
 *   1. Utilities & Shared Escaped Renderers
 *   2. PolicyStore (prototype-safe, mutation-sequenced cross-surface cache)
 *   3. DrawerController (quota lookup, alert builder, policy creation)
 *   4. BellCoverageController (header Alerts Bell popover coverage)
 *   5. TableHydrationController (active-tab single-flight row hydration)
 */
(function () {
  'use strict';

  const CONSOLE_ORIGIN_PREFIX = 'https://console.cloud.google.com/';
  const DEFAULT_THRESHOLDS = [0.5, 0.7, 0.8, 0.9, 0.95];
  const MAX_ROW_POLICY_PROJECTS = 15;
  const MAX_ROW_BATCHES_PER_PASS = 5;
  const MAX_TOTAL_BATCHES_PER_RUN = MAX_ROW_BATCHES_PER_PASS * 2;
  const FAILED_PROJECT_COOLDOWN_MS = 30000;
  const ROW_HYDRATE_DEBOUNCE_MS = 200;
  // Mirrors collector.bqnames.validate_project so legacy domain-scoped BigQuery
  // project IDs (e.g. "example.com:legacy-app") stay "Set Up" without triggering
  // HTTP 400 and poisoning valid projects in the same /api/alerts/policies batch.
  const STANDARD_PROJECT_ID_RE = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/;

  // =========================================================================
  // 1. Utilities & Shared Escaped Renderers
  // =========================================================================

  function escHtml(val) {
    return String(val ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function isSafeConsoleUrl(url) {
    return typeof url === 'string' && url.startsWith(CONSOLE_ORIGIN_PREFIX);
  }

  function isAlertCreationEnabled() {
    if (PolicyStore.isServerDisabled()) return false;
    const pop = document.getElementById('alerts-popover');
    return Boolean(pop && pop.dataset && pop.dataset.creationEnabled === 'true');
  }

  function quotaIdentityKey(meta) {
    return [
      meta.project || '',
      meta.service || '',
      meta.metric || '',
      meta.limit || '',
      meta.location || 'global',
    ].join('\u0000');
  }

  function _formatPolicyTooltip(pol) {
    const isEnabled = pol.enabled !== false;
    const parts = [];
    const name = typeof pol.display_name === 'string' ? pol.display_name.trim() : '';
    if (name) {
      parts.push(name);
    } else {
      parts.push(
        isEnabled
          ? 'Existing GCP Cloud Monitoring alert policy'
          : 'Disabled GCP Cloud Monitoring alert policy'
      );
    }
    if (
      pol.threshold_pct !== null &&
      pol.threshold_pct !== undefined &&
      Number.isFinite(Number(pol.threshold_pct))
    ) {
      parts.push(`≥ ${Number(pol.threshold_pct)}%`);
    }
    if (
      pol.channel_count !== null &&
      pol.channel_count !== undefined &&
      Number.isFinite(Number(pol.channel_count))
    ) {
      const chCount = Number(pol.channel_count);
      parts.push(chCount === 1 ? '1 channel' : `${chCount} channels`);
    }
    if (!isEnabled) {
      parts.push('Currently disabled in Cloud Monitoring');
    }
    return parts.join(' · ');
  }

  function _renderPolicyLinkHtml(pol, opts) {
    const options = opts || {};
    const isEnabled = pol.enabled !== false;
    const cls = isEnabled ? 'active' : 'disabled';
    const label = isEnabled ? 'Exists' : 'Exists (Off)';
    const extraClass = options.extraClass ? ` ${options.extraClass}` : '';
    const tooltip = options.tooltip || _formatPolicyTooltip(pol);
    if (isSafeConsoleUrl(pol.console_url)) {
      return `<a href="${escHtml(pol.console_url)}" target="_blank" rel="noopener noreferrer" class="alert-cov-pill${extraClass} ${cls}" onclick="event.stopPropagation()" title="${escHtml(tooltip)}">${escHtml(label)} &#8599;</a>`;
    }
    return `<span class="alert-cov-pill${extraClass} ${cls}" title="${escHtml(tooltip)}">${escHtml(label)}</span>`;
  }

  function _renderSetUpButtonHtml(extraClass) {
    const tpl = document.getElementById('qms-set-up-btn-tpl');
    if (tpl && tpl.content && tpl.content.firstElementChild) {
      const clone = tpl.content.firstElementChild.cloneNode(true);
      if (extraClass) {
        clone.classList.add(...extraClass.trim().split(/\s+/));
      }
      return clone.outerHTML;
    }
    const cls = extraClass ? `${extraClass} btn-row-alert` : 'btn-row-alert';
    return `<button type="button" class="${escHtml(cls)}" onclick="QmsAlerts.openRowAlert(this, event)" title="Set up GCP Cloud Monitoring alert for this quota">Set Up</button>`;
  }

  const _slotSignatures = new WeakMap();

  function _patchPolicySlot(slot, pol, opts) {
    const options = opts || {};
    if (pol) {
      const isEnabled = pol.enabled !== false;
      const state = isEnabled ? 'active' : 'disabled';
      const safeUrl = isSafeConsoleUrl(pol.console_url) ? pol.console_url : '';
      const tooltip = _formatPolicyTooltip(pol);
      const sig = `${state}|${safeUrl}|${tooltip}`;
      if (_slotSignatures.get(slot) === sig) return;

      slot.innerHTML = _renderPolicyLinkHtml(pol, {
        extraClass: options.linkExtraClass || '',
        tooltip,
      });
      if (slot.dataset) {
        slot.dataset.alertState = state;
      }
      _slotSignatures.set(slot, sig);
      return;
    }

    if (_slotSignatures.get(slot) === 'none') return;
    // Avoid rewriting identical SSR-rendered 'Set Up' slots on first pass.
    if (!_slotSignatures.has(slot) && slot.dataset && slot.dataset.alertState === 'none') {
      _slotSignatures.set(slot, 'none');
      return;
    }
    slot.innerHTML = _renderSetUpButtonHtml(options.buttonExtraClass || '');
    if (slot.dataset) {
      slot.dataset.alertState = 'none';
    }
    _slotSignatures.set(slot, 'none');
  }

  function showToastError(message) {
    let el = document.getElementById('qms-toast-error');
    if (!el) {
      el = document.createElement('div');
      el.id = 'qms-toast-error';
      el.className = 'qms-toast-error';
      el.setAttribute('role', 'alert');
      document.body.appendChild(el);
    }
    el.textContent = String(message || 'Request failed.');
    el.classList.remove('hidden');
    clearTimeout(el._hideTimer);
    el._hideTimer = setTimeout(() => {
      el.classList.add('hidden');
    }, 5000);
  }

  // =========================================================================
  // 2. PolicyStore (Separated Bell & Project-Scoped Table Cache)
  // =========================================================================
  // Alerts Bell pagination metadata lives in bellCoverageState (keeping numeric
  // checkedProjects/attemptedProjects), while project-scoped row policies live
  // in PolicyStore backed by Object.create(null) and monotonic mutation
  // sequence numbers so out-of-order GET responses cannot overwrite newer local
  // creations or resurrect externally deleted policies.

  const bellCoverageState = {
    loaded: false,
    loading: false,
    enabled: false,
    truncated: false,
    checkedProjects: 0,
    attemptedProjects: 0,
    totalAlertProjects: 0,
  };

  const PolicyStore = (function () {
    const policiesByProject = Object.create(null);
    const bellPoliciesByKey = Object.create(null);
    const mutationSeqByQuota = new Map();
    const checkedProjectIds = new Set();
    const forbiddenProjectIds = new Set();
    const failedProjectRetryAfter = new Map();
    const inFlightProjects = new Set();
    const projectSnapshotSeq = new Map();
    const listeners = new Set();
    let mutationCounter = 0;
    let snapshotCounter = 0;
    let bellSnapshotSeq = 0;
    let serverDisabled = false;

    function _notify() {
      listeners.forEach((fn) => fn());
    }

    function _quotaKey(projectId, qkey) {
      return `${projectId || ''}\u0000${qkey || ''}`;
    }

    function _latestMutationSeqForKey(qkey) {
      if (!qkey) return 0;
      const suffix = `\u0000${qkey}`;
      let latest = 0;
      for (const [key, seq] of mutationSeqByQuota.entries()) {
        if (key.endsWith(suffix) && seq > latest) {
          latest = seq;
        }
      }
      return latest;
    }

    function _ensureProjectBucket(projectId) {
      if (!policiesByProject[projectId]) {
        policiesByProject[projectId] = Object.create(null);
      }
      return policiesByProject[projectId];
    }

    function _applyServerProjectSnapshot(projectId, serverMap, fetchStartSeq) {
      if (!projectId) return;
      const prev = policiesByProject[projectId] || Object.create(null);
      const next = Object.create(null);

      // Preserve any policy written locally after this GET started.
      for (const qkey of Object.keys(prev)) {
        const mSeq = mutationSeqByQuota.get(_quotaKey(projectId, qkey)) || 0;
        if (mSeq > fetchStartSeq) {
          next[qkey] = prev[qkey];
        }
      }

      if (serverMap && typeof serverMap === 'object') {
        for (const qkey of Object.keys(serverMap)) {
          const mSeq = mutationSeqByQuota.get(_quotaKey(projectId, qkey)) || 0;
          if (mSeq > fetchStartSeq) continue;
          next[qkey] = serverMap[qkey];
        }
      }

      policiesByProject[projectId] = next;
      checkedProjectIds.add(projectId);
      failedProjectRetryAfter.delete(projectId);
      projectSnapshotSeq.set(projectId, ++snapshotCounter);
    }

    return {
      subscribe(fn) {
        if (typeof fn === 'function') listeners.add(fn);
      },
      currentMutationSeq() {
        return mutationCounter;
      },
      isServerDisabled() {
        return serverDisabled;
      },
      markServerDisabled() {
        serverDisabled = true;
      },
      needsProjectFetch(projectId, nowMs) {
        if (!projectId) return false;
        if (
          checkedProjectIds.has(projectId) ||
          forbiddenProjectIds.has(projectId) ||
          inFlightProjects.has(projectId)
        ) {
          return false;
        }
        const until = failedProjectRetryAfter.get(projectId);
        if (until !== undefined && until > nowMs) return false;
        if (until !== undefined) failedProjectRetryAfter.delete(projectId);
        return true;
      },
      markInFlight(projectIds) {
        for (const pid of projectIds) inFlightProjects.add(pid);
      },
      clearInFlight(projectIds) {
        for (const pid of projectIds) inFlightProjects.delete(pid);
      },
      markBatchFailed(projectIds, nowMs) {
        for (const pid of projectIds) {
          if (pid) failedProjectRetryAfter.set(pid, nowMs + FAILED_PROJECT_COOLDOWN_MS);
        }
      },
      applyRowBatchResponse(batch, data, fetchStartSeq, nowMs) {
        if (data && data.enabled === false) {
          serverDisabled = true;
          return false;
        }
        const checkedList = Array.isArray(data && data.checked_projects)
          ? data.checked_projects
          : [];
        const forbiddenList = Array.isArray(data && data.forbidden_projects)
          ? data.forbidden_projects
          : [];
        const byProject =
          data && data.policies_by_project && typeof data.policies_by_project === 'object'
            ? data.policies_by_project
            : {};

        const handled = new Set();
        for (const pid of checkedList) {
          handled.add(pid);
          const snap = Object.prototype.hasOwnProperty.call(byProject, pid)
            ? byProject[pid]
            : null;
          _applyServerProjectSnapshot(pid, snap, fetchStartSeq);
        }
        for (const pid of forbiddenList) {
          handled.add(pid);
          if (pid) {
            forbiddenProjectIds.add(pid);
            failedProjectRetryAfter.delete(pid);
          }
        }
        // Cooldown any project that explicitly failed, timed out, or was
        // silently dropped by server authorization so typing never retries
        // in a tight loop.
        this.markBatchFailed(
          batch.filter((pid) => !handled.has(pid)),
          nowMs
        );
        if (checkedList.length > 0) {
          _notify();
        }
        // Fail fast when 100% of requested projects failed/timed out so a
        // Cloud Monitoring outage stops after 1 batch instead of draining 5
        // sequential timeout waves; forbidden-only batches still advance.
        return batch.length === 0 || checkedList.length > 0 || forbiddenList.length > 0;
      },
      getProjectPolicy(projectId, qkey) {
        if (!projectId || !qkey) return null;
        const bucket = policiesByProject[projectId];
        return (bucket && bucket[qkey]) || null;
      },
      getBellPolicy(projectId, qkey) {
        if (!qkey) return null;
        if (projectId) {
          const projSeq = projectSnapshotSeq.get(projectId) || 0;
          const bellHit = bellPoliciesByKey[qkey] || null;
          if (bellHit && bellSnapshotSeq > projSeq) {
            return bellHit;
          }
          const projHit = this.getProjectPolicy(projectId, qkey);
          if (projHit) return projHit;
          // If a newer authoritative per-project snapshot confirmed no policy,
          // do not fall back to an older Alerts Bell coverage snapshot.
          if (projSeq > bellSnapshotSeq) {
            return null;
          }
        } else {
          // Project-less callers retain locally recorded policies (e.g. project #11+
          // beyond /api/alerts/coverage's 10-project cap).
          for (const pid of Object.keys(policiesByProject)) {
            if (policiesByProject[pid][qkey]) {
              return policiesByProject[pid][qkey];
            }
          }
        }
        return bellPoliciesByKey[qkey] || null;
      },
      applyBellSnapshot(serverMap, fetchStartSeq) {
        for (const k of Object.keys(bellPoliciesByKey)) {
          delete bellPoliciesByKey[k];
        }
        if (serverMap && typeof serverMap === 'object') {
          for (const qkey of Object.keys(serverMap)) {
            if (_latestMutationSeqForKey(qkey) > fetchStartSeq) continue;
            bellPoliciesByKey[qkey] = serverMap[qkey];
          }
        }
        bellSnapshotSeq = ++snapshotCounter;
      },
      recordLocalPolicy(projectId, qkey, policy) {
        if (!qkey || !policy) return;
        const seq = ++mutationCounter;
        mutationSeqByQuota.set(_quotaKey(projectId, qkey), seq);
        if (projectId) {
          const bucket = _ensureProjectBucket(projectId);
          bucket[qkey] = policy;
        }
        bellPoliciesByKey[qkey] = policy;
        _notify();
      },
      clearPolicy(projectId, qkey) {
        if (!qkey) return;
        const seq = ++mutationCounter;
        mutationSeqByQuota.set(_quotaKey(projectId, qkey), seq);
        if (projectId) {
          const bucket = policiesByProject[projectId];
          if (bucket) {
            delete bucket[qkey];
          }
        }
        delete bellPoliciesByKey[qkey];
        _notify();
      },
      reconcileContextResponse(projectId, qkey, data, fetchStartSeq) {
        if (!qkey || !data) {
          return { changed: false, effectivePolicy: (data && data.existing_policy) || null };
        }
        const mSeq = projectId ? mutationSeqByQuota.get(_quotaKey(projectId, qkey)) || 0 : 0;
        if (mSeq > fetchStartSeq) {
          const latestLocal = projectId ? this.getProjectPolicy(projectId, qkey) : null;
          return {
            changed: false,
            effectivePolicy: latestLocal || data.existing_policy || null,
          };
        }
        if (data.existing_policy) {
          this.recordLocalPolicy(projectId, qkey, data.existing_policy);
          return { changed: true, effectivePolicy: data.existing_policy };
        }
        if (data.creation_enabled && !data.monitoring_error) {
          this.clearPolicy(projectId, qkey);
          return { changed: true, effectivePolicy: null };
        }
        return { changed: false, effectivePolicy: null };
      },
    };
  })();

  function _recordLocalPolicy(projectId, qkey, policy) {
    if (!qkey || !policy) return;
    bellCoverageState.enabled = true;
    PolicyStore.recordLocalPolicy(projectId, qkey, policy);
  }

  // =========================================================================
  // 3. DrawerController (Quota Lookup, Alert Builder, Policy Creation)
  // =========================================================================

  let quotaLookupSeq = 0;
  let quotaLookupAbort = null;

  const drawerAlertState = {
    seq: 0,
    abortController: null,
    quotaKeyId: '',
    quotaMeta: null,
    threshold: 0.8,
    selectedChannels: new Set(),
    context: null,
    inFlight: false,
    feedback: null, // { kind: 'active'|'warning'|'error', text: string }
    detailsOpen: false,
  };

  function cancelPendingQuotaLookup() {
    quotaLookupSeq++;
    if (quotaLookupAbort) {
      quotaLookupAbort.abort();
      quotaLookupAbort = null;
    }
  }

  function onDrawerClose() {
    cancelPendingQuotaLookup();
    drawerAlertState.seq++;
    if (drawerAlertState.abortController) {
      drawerAlertState.abortController.abort();
      drawerAlertState.abortController = null;
    }
    drawerAlertState.quotaKeyId = '';
    drawerAlertState.quotaMeta = null;
    drawerAlertState.context = null;
    drawerAlertState.selectedChannels = new Set();
    drawerAlertState.feedback = null;
    drawerAlertState.detailsOpen = false;
    drawerAlertState.inFlight = false;
  }

  function _normalizeQuotaFromApi(item) {
    return {
      project: item.project_id || '',
      service: item.service || '',
      metric: item.quota_metric || '',
      limit: item.limit_name || '',
      location: item.location || 'global',
      adjuster: item.adjuster || 'UNKNOWN',
      recommended: item.has_active_recommendation === true,
      autoAdjustable: item.is_auto_adjustable || 'UNKNOWN',
      allowsQir: item.allows_quota_increase_request || 'UNKNOWN',
    };
  }

  async function _resolveFullQuotaMeta(partial, signal) {
    if (typeof window.findRiskRowInDom === 'function') {
      const domHit = window.findRiskRowInDom(partial);
      if (domHit) return domHit;
    }
    const params = new URLSearchParams({
      project_id: partial.project || '',
      service: partial.service || '',
      quota_metric: partial.metric || '',
      limit_name: partial.limit || '',
      location: partial.location || 'global',
    });
    const resp = await fetch('/api/quota?' + params.toString(), { signal });
    if (!resp.ok) {
      let detail = `Could not load quota details (HTTP ${resp.status}).`;
      try {
        const err = await resp.json();
        if (err && err.detail) detail = String(err.detail);
      } catch (_ignore) {
        // Use HTTP status fallback.
      }
      throw new Error(detail);
    }
    const data = await resp.json();
    if (!data || !data.quota) {
      throw new Error('Quota details not found.');
    }
    return _normalizeQuotaFromApi(data.quota);
  }

  function _metaFromDataset(el) {
    if (!el || !el.dataset) return null;
    return {
      project: el.dataset.project || '',
      service: el.dataset.service || '',
      metric: el.dataset.metric || '',
      limit: el.dataset.limit || '',
      location: el.dataset.location || 'global',
    };
  }

  async function openFromElement(el, focusAlert) {
    const partial = _metaFromDataset(el);
    if (!partial || !partial.project || !partial.metric) return;
    const pop = document.getElementById('alerts-popover');
    if (pop) pop.classList.remove('open');

    cancelPendingQuotaLookup();
    const reqSeq = quotaLookupSeq;
    const controller = new AbortController();
    quotaLookupAbort = controller;
    try {
      const fullMeta = await _resolveFullQuotaMeta(partial, controller.signal);
      if (reqSeq !== quotaLookupSeq) return;
      if (typeof window.openQuotaDrawer === 'function') {
        await window.openQuotaDrawer(fullMeta, { focusAlert: Boolean(focusAlert) });
      }
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (reqSeq !== quotaLookupSeq) return;
      showToastError(err && err.message ? err.message : 'Unable to open quota drawer.');
    } finally {
      if (quotaLookupAbort === controller) {
        quotaLookupAbort = null;
      }
    }
  }

  function _hasFullDrawerMeta(el) {
    // Risk table rows embed full governance metadata on dataset; Movers rows and
    // Alerts Bell items only carry quota identity and must hydrate via /api/quota.
    const ds = el && el.dataset;
    return Boolean(ds && ds.adjuster && ds.autoAdjustable && ds.allowsQir);
  }

  function openRowAlert(btn, ev) {
    if (ev && typeof ev.stopPropagation === 'function') {
      ev.stopPropagation();
    }
    const target =
      btn && typeof btn.closest === 'function'
        ? btn.closest('tr') || btn.closest('.alerts-pop-item')
        : null;
    if (!target) return;
    if (_hasFullDrawerMeta(target) && typeof window.openQuotaDrawer === 'function') {
      window.openQuotaDrawer(target, { focusAlert: true });
      return;
    }
    openFromElement(target, true);
  }

  function _activePreview() {
    const ctx = drawerAlertState.context;
    if (!ctx) return null;
    const key = drawerAlertState.threshold.toFixed(2);
    if (ctx.threshold_previews && ctx.threshold_previews[key]) {
      return ctx.threshold_previews[key];
    }
    return {
      threshold: ctx.threshold,
      threshold_pct: Math.round((ctx.threshold || 0.8) * 100),
      promql: ctx.promql || '',
      policy_payload: ctx.policy_payload || null,
    };
  }

  function _buildSyncedGcloudCommand() {
    const ctx = drawerAlertState.context;
    const preview = _activePreview();
    if (!ctx || !preview || !preview.policy_payload) return '';
    const selected = Array.from(drawerAlertState.selectedChannels);
    if (
      selected.length === 0 &&
      ctx.gcloud_command &&
      Math.abs(drawerAlertState.threshold - Number(ctx.threshold || 0.8)) < 1e-6
    ) {
      return ctx.gcloud_command;
    }
    const prefix =
      typeof ctx.gcloud_command_prefix === 'string' ? ctx.gcloud_command_prefix : '';
    if (!prefix) return '';
    const payloadCopy = JSON.parse(JSON.stringify(preview.policy_payload));
    if (selected.length > 0) {
      payloadCopy.notificationChannels = selected;
    } else {
      delete payloadCopy.notificationChannels;
    }
    return `${prefix} <<'EOF'\n${JSON.stringify(payloadCopy, null, 2)}\nEOF`;
  }

  function _renderGovernanceCard(meta) {
    const encProj = encodeURIComponent(meta.project || '');
    const quotasUrl = `${CONSOLE_ORIGIN_PREFIX}iam-admin/quotas?project=${encProj}`;
    const recommenderUrl = `${CONSOLE_ORIGIN_PREFIX}home/recommendations/list/QUOTAS_SERVICE_LIMIT?project=${encProj}`;

    const recStatusHtml = meta.recommended
      ? '<span class="sev-badge sev-warning qms-inline-badge">Active Recommendation</span>'
      : '<span class="sev-badge sev-unknown qms-inline-badge">None</span>';
    const autoAdjHtml = meta.autoAdjustable === 'TRUE'
      ? '<span class="sev-badge sev-ok qms-inline-badge">Eligible</span>'
      : (meta.autoAdjustable === 'FALSE'
        ? '<span class="sev-badge sev-unknown qms-inline-badge">Not Eligible</span>'
        : '<span class="qms-muted-dash">&mdash;</span>');
    const allowsQirHtml = meta.allowsQir === 'TRUE'
      ? '<span class="sev-badge sev-ok qms-inline-badge">Allowed</span>'
      : (meta.allowsQir === 'FALSE'
        ? '<span class="sev-badge sev-critical qms-inline-badge">Fixed Limit (QIR Not Allowed)</span>'
        : '<span class="qms-muted-dash">&mdash;</span>');

    return `
      <div class="table-card qms-gov-card">
        <div class="qms-gov-header">
          <span class="qms-gov-title">
            Active Assist Quota Recommender &amp; Governance
          </span>
          <div class="qms-btn-group-md">
            <a href="${escHtml(recommenderUrl)}" target="_blank" rel="noopener noreferrer" class="btn-mini qms-link-btn">
              Open Active Assist Recommender &#8599;
            </a>
            <a href="${escHtml(quotasUrl)}" target="_blank" rel="noopener noreferrer" class="btn-mini qms-link-btn">
              Manage Quota in Console &#8599;
            </a>
          </div>
        </div>
        <div class="qms-gov-grid">
          <div class="qms-gov-tile">
            <div class="qms-gov-tile-label">Active Assist Status</div>
            <div class="qms-gov-tile-value">${recStatusHtml}</div>
          </div>
          <div class="qms-gov-tile">
            <div class="qms-gov-tile-label">Quota Adjuster Eligible</div>
            <div class="qms-gov-tile-value">${autoAdjHtml}</div>
          </div>
          <div class="qms-gov-tile">
            <div class="qms-gov-tile-label">Quota Increase Request (QIR)</div>
            <div class="qms-gov-tile-value">${allowsQirHtml}</div>
          </div>
        </div>
      </div>`;
  }

  function _renderExistingPolicySection(ctx) {
    const pol = ctx.existing_policy;
    if (!pol) return '';
    const isEnabled = pol.enabled !== false;
    const bannerClass = isEnabled ? 'active' : 'disabled';
    const statusHeading = isEnabled ? 'GCP Alert Active' : 'GCP Alert Disabled';
    const pctText = pol.threshold_pct !== null && pol.threshold_pct !== undefined
      ? `&ge; ${escHtml(pol.threshold_pct)}%`
      : 'configured';
    const chCount = Number(pol.channel_count || 0);
    const chText = chCount === 1 ? '1 notification channel' : `${chCount} notification channels`;
    const consoleLinkHtml = isSafeConsoleUrl(pol.console_url)
      ? `<a href="${escHtml(pol.console_url)}" target="_blank" rel="noopener noreferrer" class="btn-mini qms-link-btn">Open Policy in Cloud Console &#8599;</a>`
      : '';

    let driftHtml = '';
    if (ctx.limit_drifted && pol.limit_value !== null && ctx.current_limit_value !== null) {
      const oldFmt = Number(pol.limit_value).toLocaleString();
      const newFmt = Number(ctx.current_limit_value).toLocaleString();
      driftHtml = `
        <div class="qms-alert-banner warning">
          <strong>Limit changed (${escHtml(oldFmt)} &rarr; ${escHtml(newFmt)}):</strong>
          This policy's PromQL still evaluates against the previous snapshot limit. Update the policy denominator in Cloud Console.
        </div>`;
    }

    return `
      <div class="qms-alert-banner ${bannerClass}">
        <div class="qms-existing-row">
          <div>
            <strong>${statusHeading}</strong> &middot; ${pctText} &middot; ${escHtml(chText)}
            <div class="mono qms-existing-name">${escHtml(pol.display_name || pol.name)}</div>
          </div>
          ${consoleLinkHtml}
        </div>
        <div class="qms-existing-note">
          QMS manages alerts as create-only to avoid overwriting edits. Use Cloud Console to modify thresholds, channels, or delete this policy.
        </div>
      </div>
      ${driftHtml}`;
  }

  function _renderChannelsPicker(ctx) {
    const channels = Array.isArray(ctx.channels) ? ctx.channels : [];
    const disabledAttr = drawerAlertState.inFlight ? 'disabled' : '';
    const notifLink = isSafeConsoleUrl(ctx.notifications_console_url)
      ? `<a href="${escHtml(ctx.notifications_console_url)}" target="_blank" rel="noopener noreferrer" class="btn-mini qms-link-btn">Manage Channels in Console &#8599;</a>`
      : '';

    let listHtml = '';
    if (channels.length === 0) {
      listHtml = `
        <div class="qms-channel-empty">
          No enabled notification channels found in <code class="mono">${escHtml(ctx.project_id)}</code>.
          Create an Email, Slack, or PagerDuty channel in Cloud Console, then click <strong>Refresh channels</strong>.
        </div>`;
    } else {
      const items = channels.map((ch) => {
        const checked = drawerAlertState.selectedChannels.has(ch.name) ? 'checked' : '';
        const targetText = ch.target_summary
          ? `${ch.channel_type} · ${ch.target_summary}`
          : ch.channel_type;
        return `
          <label class="qms-channel-item">
            <input type="checkbox" value="${escHtml(ch.name)}" ${checked} ${disabledAttr}
                   onchange="QmsAlerts.toggleChannel(this.value, this.checked)">
            <span class="qms-channel-meta">
              <span class="qms-channel-name">${escHtml(ch.display_name)}</span>
              <span class="qms-channel-target mono">${escHtml(targetText)}</span>
            </span>
          </label>`;
      });
      listHtml = `<div class="qms-channel-list">${items.join('')}</div>`;
    }

    const zeroHidden = drawerAlertState.selectedChannels.size > 0 ? ' hidden' : '';
    const zeroWarning = `
      <div id="qms-zero-channel-warn" class="qms-alert-banner warning${zeroHidden}">
        <strong>No notification channels selected:</strong> Incidents will appear in Cloud Monitoring UI only and will not email or page anyone.
      </div>`;

    return `
      <div class="qms-channel-box">
        <div class="qms-channel-header">
          <span class="qms-channel-label">Notification Channels (${channels.length})</span>
          <div class="qms-btn-group">
            <button type="button" id="btn-refresh-channels" class="btn-mini" ${disabledAttr} onclick="QmsAlerts.refreshChannels()">Refresh channels</button>
            ${notifLink}
          </div>
        </div>
        ${listHtml}
      </div>
      ${zeroWarning}`;
  }

  function _renderBuilderHtml(meta) {
    const ctx = drawerAlertState.context;
    const govHtml = _renderGovernanceCard(meta);

    if (!ctx) {
      return `
        ${govHtml}
        <div id="drawer-alert-builder" class="table-card qms-alert-card">
          <div class="qms-alert-title">GCP Cloud Monitoring Alert Setup</div>
          <div class="qms-alert-sub">Loading alert policy context for <span class="mono">${escHtml(meta.project)}</span>&hellip;</div>
        </div>`;
    }

    if (ctx._loadError) {
      return `
        ${govHtml}
        <div id="drawer-alert-builder" class="table-card qms-alert-card">
          <div class="qms-alert-title">GCP Cloud Monitoring Alert Setup</div>
          <div class="qms-alert-banner error">${escHtml(ctx._loadError)}</div>
        </div>`;
    }

    const adv = ctx.advisories || {};
    const preview = _activePreview();
    const pctLabel = Math.round(drawerAlertState.threshold * 100);
    const disabledAttr = drawerAlertState.inFlight ? 'disabled' : '';
    const thresholds = Array.isArray(ctx.allowed_thresholds) && ctx.allowed_thresholds.length
      ? ctx.allowed_thresholds
      : DEFAULT_THRESHOLDS;

    const threshBtns = thresholds.map((t) => {
      const active = Math.abs(t - drawerAlertState.threshold) < 0.001 ? 'active' : '';
      const pct = Math.round(t * 100);
      return `<button type="button" class="seg-btn drawer-thresh-btn ${active}" data-thresh="${t}" ${disabledAttr} onclick="QmsAlerts.setThreshold(${t})">${pct}%</button>`;
    }).join('');

    const existingHtml = _renderExistingPolicySection(ctx);
    const feedbackHtml = drawerAlertState.feedback
      ? `<div class="qms-alert-banner ${escHtml(drawerAlertState.feedback.kind)}">${escHtml(drawerAlertState.feedback.text)}</div>`
      : '';
    const monErrHtml = ctx.monitoring_error
      ? `<div class="qms-alert-banner warning">Cloud Monitoring lookup degraded: ${escHtml(ctx.monitoring_error)}. CLI fallback remains available below.</div>`
      : '';

    const advisoryBanners = [];
    if (adv.is_unlimited) {
      advisoryBanners.push(
        '<div class="qms-alert-banner error"><strong>Unlimited quota:</strong> Percentage-utilization alerting is disabled because this quota has no finite upper limit.</div>'
      );
    } else {
      if (adv.is_fixed_limit) {
        advisoryBanners.push(
          '<div class="qms-alert-banner warning"><strong>Fixed Limit advisory:</strong> Quota Increase Requests (QIR) are not allowed for this quota. Create an alert only if you want visibility into spikes.</div>'
        );
      }
      if (adv.is_quota_adjuster_auto) {
        advisoryBanners.push(
          '<div class="qms-alert-banner info"><strong>Quota Adjuster active:</strong> This quota is eligible for automatic scaling by Quota Adjuster in this project.</div>'
        );
      }
    }

    let createBlockHtml = '';
    if (!ctx.existing_policy && !adv.is_unlimited) {
      if (ctx.creation_enabled && ctx.can_create) {
        const btnText = drawerAlertState.inFlight
          ? 'Creating GCP Alert Policy…'
          : `Create GCP Alert Policy (≥ ${pctLabel}%)`;
        createBlockHtml = `
          ${_renderChannelsPicker(ctx)}
          <div class="qms-alert-actions">
            <button type="button" id="btn-create-gcp-alert" class="qms-btn-primary" ${disabledAttr} onclick="QmsAlerts.createPolicy()">
              ${escHtml(btnText)}
            </button>
          </div>`;
      } else if (!ctx.creation_enabled) {
        createBlockHtml = `
          <div class="qms-alert-banner info">
            Direct 1-click alert creation is disabled on this deployment (<code>enable_alert_creation = false</code>). Use the PromQL or <code>gcloud</code> CLI fallback below.
          </div>`;
      } else {
        createBlockHtml = `
          <div class="qms-alert-banner info">
            Read-only alert view: creating policies directly requires <code class="mono">${escHtml(ctx.required_permission || 'monitoring.alertPolicies.create')}</code> on <code class="mono">${escHtml(ctx.project_id)}</code>. Use the PromQL or <code>gcloud</code> CLI fallback below.
          </div>`;
      }
    }

    const alertingLink = isSafeConsoleUrl(ctx.alerting_console_url)
      ? `<a href="${escHtml(ctx.alerting_console_url)}" target="_blank" rel="noopener noreferrer" class="btn-mini qms-link-btn">Create Alert in Cloud Console &#8599;</a>`
      : '';

    const promqlText = preview ? preview.promql : (ctx.promql || '');
    const gcloudText = adv.is_unlimited ? '' : _buildSyncedGcloudCommand();
    const detailsOpenAttr = drawerAlertState.detailsOpen ? 'open' : '';

    const fallbackHtml = `
      <div class="qms-alert-actions">
        <button type="button" id="btn-copy-promql" class="btn-mini" onclick="QmsAlerts.copyPromql()">
          ${adv.is_unlimited ? 'Copy Usage PromQL' : `Copy PromQL (&ge; ${pctLabel}%)`}
        </button>
        ${gcloudText ? '<button type="button" id="btn-copy-gcloud" class="btn-mini" onclick="QmsAlerts.copyGcloud()">Copy gcloud Alert CLI</button>' : ''}
        ${alertingLink}
      </div>
      <div class="qms-section-label">PromQL Condition</div>
      <pre id="drawer-promql-pre" class="mono qms-alert-pre">${escHtml(promqlText)}</pre>
      ${gcloudText ? `
        <details id="drawer-gcloud-details" class="qms-gcloud-details" ${detailsOpenAttr} ontoggle="QmsAlerts.setDetailsOpen(this.open)">
          <summary class="qms-gcloud-summary">
            Show <code>gcloud monitoring policies create</code> command for this quota
          </summary>
          <pre id="drawer-gcloud-pre" class="mono qms-alert-pre">${escHtml(gcloudText)}</pre>
        </details>` : ''}`;

    const threshControlsHtml = (!ctx.existing_policy && !adv.is_unlimited)
      ? `<div class="segmented-group" role="group" aria-label="Per-quota alert threshold">${threshBtns}</div>`
      : '';

    return `
      ${govHtml}
      <div id="drawer-alert-builder" class="table-card qms-alert-card">
        <div class="qms-alert-header">
          <div>
            <div class="qms-alert-title">GCP Cloud Monitoring Alert Setup</div>
            <div class="qms-alert-sub">
              Create a single-quota PromQL alert policy (5m sustained, 24h auto-close) or export the GA CLI command.
            </div>
          </div>
          ${threshControlsHtml}
        </div>
        ${feedbackHtml}
        ${monErrHtml}
        ${existingHtml}
        ${advisoryBanners.join('')}
        ${createBlockHtml}
        ${fallbackHtml}
      </div>`;
  }

  function renderDrawerAlertBuilder() {
    const actionsEl = document.getElementById('drawer-console-actions');
    if (!actionsEl || !drawerAlertState.quotaMeta) return;
    actionsEl.innerHTML = _renderBuilderHtml(drawerAlertState.quotaMeta);
  }

  async function loadDrawerAlertContext(meta, opts) {
    const options = opts || {};
    const newId = quotaIdentityKey(meta);
    const sameQuota = drawerAlertState.quotaKeyId === newId;

    if (drawerAlertState.abortController) {
      drawerAlertState.abortController.abort();
    }
    const controller = new AbortController();
    const seq = ++drawerAlertState.seq;

    drawerAlertState.abortController = controller;
    drawerAlertState.quotaMeta = meta;
    drawerAlertState.quotaKeyId = newId;
    drawerAlertState.inFlight = false;
    if (!sameQuota) {
      drawerAlertState.threshold = 0.8;
      drawerAlertState.selectedChannels = new Set();
      drawerAlertState.feedback = null;
      drawerAlertState.detailsOpen = false;
      drawerAlertState.context = null;
    }
    renderDrawerAlertBuilder();

    const params = new URLSearchParams({
      project_id: meta.project || '',
      service: meta.service || '',
      quota_metric: meta.metric || '',
      limit_name: meta.limit || '',
      location: meta.location || 'global',
      threshold: drawerAlertState.threshold.toFixed(2),
      refresh_channels: options.refreshChannels ? 'true' : 'false',
    });

    const ctxFetchStartSeq = PolicyStore.currentMutationSeq();
    try {
      const resp = await fetch('/api/alerts/context?' + params.toString(), {
        signal: controller.signal,
      });
      if (seq !== drawerAlertState.seq) return;
      if (!resp.ok) {
        let detail = `Failed to load alert context (HTTP ${resp.status}).`;
        try {
          const err = await resp.json();
          if (err && err.detail) detail = String(err.detail);
        } catch (_ignore) {
          // Keep HTTP status message.
        }
        drawerAlertState.context = { _loadError: detail };
        renderDrawerAlertBuilder();
        return;
      }
      const data = await resp.json();
      if (seq !== drawerAlertState.seq) return;

      // Reconcile cross-surface PolicyStore state against overlapping POST mutations.
      const ctxProject = data.project_id || meta.project || '';
      const ctxQkey =
        (data.existing_policy && data.existing_policy.qms_quota_key) || data.quota_key || '';
      if (data.existing_policy) {
        bellCoverageState.enabled = true;
      }
      const { effectivePolicy } = PolicyStore.reconcileContextResponse(
        ctxProject,
        ctxQkey,
        data,
        ctxFetchStartSeq
      );
      if (effectivePolicy && !data.existing_policy) {
        data.existing_policy = effectivePolicy;
        data.creatable = false;
      }
      drawerAlertState.context = data;

      // Prune any previously checked channel that no longer exists after refresh.
      const validNames = new Set((data.channels || []).map((c) => c.name));
      for (const existingName of Array.from(drawerAlertState.selectedChannels)) {
        if (!validNames.has(existingName)) {
          drawerAlertState.selectedChannels.delete(existingName);
        }
      }
      renderDrawerAlertBuilder();
      if (options.focusAlert) {
        const builder = document.getElementById('drawer-alert-builder');
        if (builder && typeof builder.scrollIntoView === 'function') {
          builder.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
      }
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (seq !== drawerAlertState.seq) return;
      drawerAlertState.context = {
        _loadError: err && err.message ? err.message : 'Unable to reach alert context API.',
      };
      renderDrawerAlertBuilder();
    }
  }

  function setThreshold(ratio) {
    if (drawerAlertState.inFlight) return;
    const num = Number(ratio);
    if (!Number.isFinite(num)) return;
    drawerAlertState.threshold = num;
    drawerAlertState.feedback = null;
    renderDrawerAlertBuilder();
  }

  function toggleChannel(channelName, checked) {
    if (drawerAlertState.inFlight || !channelName) return;
    if (checked) {
      drawerAlertState.selectedChannels.add(channelName);
    } else {
      drawerAlertState.selectedChannels.delete(channelName);
    }
    // Patch dependent elements in place so channel-list scroll & focus stay intact.
    const warnEl = document.getElementById('qms-zero-channel-warn');
    if (warnEl) {
      warnEl.classList.toggle('hidden', drawerAlertState.selectedChannels.size > 0);
    }
    const gcloudPre = document.getElementById('drawer-gcloud-pre');
    if (gcloudPre) {
      gcloudPre.textContent = _buildSyncedGcloudCommand();
    }
  }

  function refreshChannels() {
    if (drawerAlertState.inFlight || !drawerAlertState.quotaMeta) return;
    drawerAlertState.feedback = null;
    loadDrawerAlertContext(drawerAlertState.quotaMeta, {
      focusAlert: false,
      refreshChannels: true,
    });
  }

  function setDetailsOpen(isOpen) {
    drawerAlertState.detailsOpen = Boolean(isOpen);
  }

  async function _copyText(text, btnId, copiedLabel) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      const btn = document.getElementById(btnId);
      if (btn) {
        const prev = btn.textContent;
        btn.textContent = copiedLabel;
        setTimeout(() => { btn.textContent = prev; }, 1800);
      }
    } catch (_err) {
      // Clipboard API may be unavailable in non-HTTPS contexts.
    }
  }

  function copyPromql() {
    const preview = _activePreview();
    const text = preview ? preview.promql : '';
    return _copyText(text, 'btn-copy-promql', 'Copied PromQL!');
  }

  function copyGcloud() {
    return _copyText(_buildSyncedGcloudCommand(), 'btn-copy-gcloud', 'Copied gcloud CLI!');
  }

  async function createPolicy() {
    const ctx = drawerAlertState.context;
    const meta = drawerAlertState.quotaMeta;
    if (!ctx || !meta || drawerAlertState.inFlight) return;
    if (drawerAlertState.abortController) {
      drawerAlertState.abortController.abort();
      drawerAlertState.abortController = null;
    }
    const submitSeq = ++drawerAlertState.seq;
    const submitQuotaKeyId = quotaIdentityKey(meta);
    drawerAlertState.inFlight = true;
    drawerAlertState.feedback = null;
    renderDrawerAlertBuilder();

    const body = {
      project_id: meta.project || '',
      service: meta.service || '',
      quota_metric: meta.metric || '',
      limit_name: meta.limit || '',
      location: meta.location || 'global',
      threshold: drawerAlertState.threshold,
      notification_channels: Array.from(drawerAlertState.selectedChannels),
    };

    try {
      const resp = await fetch('/api/alerts/policies', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-QMS-Requested-With': 'fetch',
        },
        body: JSON.stringify(body),
      });
      const data = await resp.json().catch(() => ({}));

      const sameOpenQuota = Boolean(
        drawerAlertState.quotaKeyId === submitQuotaKeyId &&
          drawerAlertState.context &&
          !drawerAlertState.context._loadError
      );

      if (resp.status === 201 && data.policy) {
        _recordLocalPolicy(
          ctx.project_id || meta.project || '',
          data.policy.qms_quota_key || ctx.quota_key,
          data.policy
        );
        if (submitSeq !== drawerAlertState.seq && !sameOpenQuota) return;
        drawerAlertState.context.existing_policy = data.policy;
        drawerAlertState.context.creatable = false;
        drawerAlertState.context.limit_drifted = false;
        drawerAlertState.context.monitoring_error = null;
        drawerAlertState.feedback = {
          kind: 'active',
          text: 'Alert policy created in Google Cloud Monitoring.',
        };
        if (submitSeq !== drawerAlertState.seq) renderDrawerAlertBuilder();
      } else if (resp.status === 409 && data.existing_policy) {
        _recordLocalPolicy(
          ctx.project_id || meta.project || '',
          data.existing_policy.qms_quota_key || ctx.quota_key,
          data.existing_policy
        );
        if (submitSeq !== drawerAlertState.seq && !sameOpenQuota) return;
        drawerAlertState.context.existing_policy = data.existing_policy;
        drawerAlertState.context.creatable = false;
        drawerAlertState.context.monitoring_error = null;
        const polLim = data.existing_policy.limit_value;
        const curLim = drawerAlertState.context.current_limit_value;
        drawerAlertState.context.limit_drifted =
          polLim !== null &&
          polLim !== undefined &&
          curLim !== null &&
          curLim !== undefined &&
          Number(polLim) !== Number(curLim);
        drawerAlertState.feedback = {
          kind: 'warning',
          text: 'A QMS alert policy already exists for this quota.',
        };
        if (submitSeq !== drawerAlertState.seq) renderDrawerAlertBuilder();
      } else {
        if (submitSeq !== drawerAlertState.seq) return;
        drawerAlertState.feedback = {
          kind: 'error',
          text: data.detail || `Alert creation failed (HTTP ${resp.status}).`,
        };
      }
    } catch (err) {
      if (submitSeq !== drawerAlertState.seq) return;
      drawerAlertState.feedback = {
        kind: 'error',
        text: err && err.message ? err.message : 'Network error creating alert policy.',
      };
    } finally {
      if (submitSeq === drawerAlertState.seq) {
        drawerAlertState.inFlight = false;
        renderDrawerAlertBuilder();
      }
    }
  }

  // =========================================================================
  // 4. BellCoverageController (Header Alerts Bell Popover)
  // =========================================================================

  function applyCoverageToAlertsBell() {
    const items = document.querySelectorAll('#alerts-pop-list .alerts-pop-item');
    items.forEach((item) => {
      const qkey = (item.dataset && item.dataset.quotaKey) || '';
      const project = (item.dataset && item.dataset.project) || '';
      const slot = item.querySelector('[data-alert-coverage-slot]');
      if (!slot) return;
      const pol = qkey ? PolicyStore.getBellPolicy(project, qkey) : null;
      _patchPolicySlot(slot, pol, { buttonExtraClass: 'btn-mini' });
    });

    const noteEl = document.getElementById('alerts-pop-coverage-note');
    if (noteEl) {
      if (bellCoverageState.enabled && bellCoverageState.truncated) {
        if (bellCoverageState.checkedProjects < bellCoverageState.attemptedProjects) {
          noteEl.textContent = `Showing live alert coverage for ${bellCoverageState.checkedProjects} of ${bellCoverageState.totalAlertProjects} projects (some lookups failed or timed out; reopen to retry).`;
        } else {
          noteEl.textContent = `Showing live alert coverage for the first ${bellCoverageState.checkedProjects} of ${bellCoverageState.totalAlertProjects} projects.`;
        }
        noteEl.classList.remove('hidden');
      } else {
        noteEl.classList.add('hidden');
      }
    }
  }

  async function loadAlertsBellCoverage(force) {
    if (PolicyStore.isServerDisabled() || bellCoverageState.loading) return;
    const pop = document.getElementById('alerts-popover');
    if (pop && pop.dataset && pop.dataset.creationEnabled !== 'true') return;
    if (bellCoverageState.loaded && !force) {
      applyCoverageToAlertsBell();
      return;
    }
    bellCoverageState.loading = true;
    const fetchStartSeq = PolicyStore.currentMutationSeq();
    try {
      const resp = await fetch('/api/alerts/coverage');
      if (!resp.ok) return;
      const data = await resp.json();
      if (data.enabled === false) {
        PolicyStore.markServerDisabled();
      }
      bellCoverageState.enabled = Boolean(data.enabled);
      bellCoverageState.truncated = Boolean(data.truncated);
      bellCoverageState.checkedProjects = Number(data.checked_projects || 0);
      bellCoverageState.attemptedProjects = Number(
        data.attempted_projects !== undefined && data.attempted_projects !== null
          ? data.attempted_projects
          : bellCoverageState.checkedProjects
      );
      bellCoverageState.totalAlertProjects = Number(data.total_alert_projects || 0);

      PolicyStore.applyBellSnapshot(data.policies_by_key || {}, fetchStartSeq);

      // Keep coverage retryable if any attempted project failed or timed out.
      bellCoverageState.loaded =
        !bellCoverageState.enabled ||
        bellCoverageState.checkedProjects >= bellCoverageState.attemptedProjects;
      applyCoverageToAlertsBell();
    } catch (_err) {
      // Non-critical enhancement; keep default 'Set Up' action buttons.
    } finally {
      bellCoverageState.loading = false;
    }
  }

  // =========================================================================
  // 5. TableHydrationController (Risk & Movers Tables)
  // =========================================================================

  let rowBatchRunning = false;
  let rowBatchRescanRequested = false;
  let rowAlertHydrateTimer = null;

  function _patchTableRowSlot(tr) {
    const qkey = (tr.dataset && tr.dataset.quotaKey) || '';
    const project = (tr.dataset && tr.dataset.project) || '';
    const slot = tr.querySelector('[data-row-alert-slot]');
    if (!slot || !qkey || !project) return;
    _patchPolicySlot(slot, PolicyStore.getProjectPolicy(project, qkey), {
      linkExtraClass: 'alert-row-link',
    });
  }

  function applyCoverageToTableRows() {
    document.querySelectorAll('.tab-panel[data-alert-tab]').forEach((panel) => {
      if (typeof panel.querySelectorAll === 'function') {
        panel.querySelectorAll('tbody tr[data-quota-key]').forEach(_patchTableRowSlot);
      }
    });
  }

  function _isHiddenEl(el) {
    return Boolean(el && el.classList && el.classList.contains('hidden'));
  }

  function _collectUncachedVisibleProjects() {
    // Scope strictly to the currently active alert-bearing tab panel so hidden
    // tabs never starve visible rows, and non-alert tabs issue zero RPCs.
    let activePanel = null;
    document.querySelectorAll('.tab-panel[data-alert-tab]').forEach((panel) => {
      if (!activePanel && !_isHiddenEl(panel)) activePanel = panel;
    });
    if (!activePanel || typeof activePanel.querySelectorAll !== 'function') return [];
    const rows = activePanel.querySelectorAll('tbody tr[data-quota-key]');

    const nowMs = Date.now();
    const out = [];
    const seen = new Set();
    rows.forEach((tr) => {
      if (out.length >= MAX_ROW_POLICY_PROJECTS) return;
      if (_isHiddenEl(tr)) return;
      const pid = (tr.dataset && tr.dataset.project) || '';
      if (!pid || !STANDARD_PROJECT_ID_RE.test(pid) || seen.has(pid)) return;
      if (!PolicyStore.needsProjectFetch(pid, nowMs)) return;
      seen.add(pid);
      out.push(pid);
    });
    return out;
  }

  async function _fetchAndApplyRowBatch(batch) {
    PolicyStore.markInFlight(batch);
    const fetchStartSeq = PolicyStore.currentMutationSeq();
    const params = new URLSearchParams();
    for (const pid of batch) {
      params.append('project_id', pid);
    }
    try {
      const resp = await fetch('/api/alerts/policies?' + params.toString());
      if (!resp.ok) {
        PolicyStore.markBatchFailed(batch, Date.now());
        return false;
      }
      const data = await resp.json();
      return PolicyStore.applyRowBatchResponse(batch, data, fetchStartSeq, Date.now());
    } catch (_err) {
      PolicyStore.markBatchFailed(batch, Date.now());
      return false;
    } finally {
      PolicyStore.clearInFlight(batch);
    }
  }

  async function loadRowAlertCoverage() {
    if (!isAlertCreationEnabled()) {
      return;
    }
    if (rowBatchRunning) {
      // Let the active single-flight loop re-check newly visible projects once
      // its current batch settles.
      rowBatchRescanRequested = true;
      return;
    }

    rowBatchRunning = true;
    try {
      // Drain up to MAX_ROW_BATCHES_PER_PASS batches sequentially without
      // spawning parallel requests. A coalesced tab-switch or filter rescan
      // still executes (including after a transient error or at batch #10 via
      // a single bounded post-cap slot).
      let batchesRun = 0;
      let remainingInPass = MAX_ROW_BATCHES_PER_PASS;
      let grantedPostCapRescan = false;
      while (batchesRun < MAX_TOTAL_BATCHES_PER_RUN && isAlertCreationEnabled()) {
        rowBatchRescanRequested = false;
        const batch = _collectUncachedVisibleProjects();
        if (batch.length === 0) break;
        const ok = await _fetchAndApplyRowBatch(batch);
        batchesRun++;
        remainingInPass--;
        if (rowBatchRescanRequested) {
          if (batchesRun >= MAX_TOTAL_BATCHES_PER_RUN && !grantedPostCapRescan) {
            grantedPostCapRescan = true;
            batchesRun = MAX_TOTAL_BATCHES_PER_RUN - 1;
          }
          remainingInPass = MAX_ROW_BATCHES_PER_PASS;
          continue;
        }
        if (!ok || remainingInPass <= 0) break;
      }
    } finally {
      rowBatchRunning = false;
      rowBatchRescanRequested = false;
    }
  }

  // Keep table rows and Alerts Bell synchronized whenever PolicyStore mutates.
  PolicyStore.subscribe(applyCoverageToTableRows);
  PolicyStore.subscribe(applyCoverageToAlertsBell);

  function scheduleRowHydration({ immediate = false } = {}) {
    applyCoverageToTableRows();
    if (rowAlertHydrateTimer) {
      clearTimeout(rowAlertHydrateTimer);
      rowAlertHydrateTimer = null;
    }
    if (immediate) {
      loadRowAlertCoverage();
    } else {
      rowAlertHydrateTimer = setTimeout(() => {
        rowAlertHydrateTimer = null;
        loadRowAlertCoverage();
      }, ROW_HYDRATE_DEBOUNCE_MS);
    }
  }

  window.QmsAlerts = {
    escHtml,
    isSafeConsoleUrl,
    cancelPendingQuotaLookup,
    onDrawerClose,
    loadDrawerAlertContext,
    setThreshold,
    toggleChannel,
    refreshChannels,
    setDetailsOpen,
    copyPromql,
    copyGcloud,
    createPolicy,
    openFromElement,
    openRowAlert,
    loadAlertsBellCoverage,
    applyCoverageToAlertsBell,
    loadRowAlertCoverage,
    scheduleRowHydration,
    applyCoverageToTableRows,
  };
})();
