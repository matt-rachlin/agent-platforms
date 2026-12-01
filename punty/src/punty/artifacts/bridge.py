"""Security boundary and state bridge for untrusted interactive HTML artifacts."""

from __future__ import annotations

import json


def inject_artifact_bridge(document: str, token: str) -> str:
    """Inject a narrow postMessage bridge without granting the artifact app origin."""
    token_json = json.dumps(token)
    script = f"""<script>
(() => {{
  'use strict';
  const channel = 'punty.artifact';
  const token = {token_json};
  let state = {{}};
  const send = payload => parent.postMessage({{channel, token, ...payload}}, '*');
  const valueOf = element => {{
    if (element.type === 'checkbox') return element.checked;
    if (element.type === 'radio') return element.checked ? element.value : undefined;
    if (element.type === 'number' || element.type === 'range') return Number(element.value);
    return element.value;
  }};
  const apply = values => {{
    document.querySelectorAll('[data-punty-bind], input[name], select[name], textarea[name]').forEach(element => {{
      const key = element.dataset.harnessBind || element.name || element.id;
      if (!key || !(key in values)) return;
      if (element.type === 'checkbox') element.checked = Boolean(values[key]);
      else if (element.type === 'radio') element.checked = element.value === values[key];
      else element.value = String(values[key] ?? '');
    }});
  }};
  window.punty = Object.freeze({{
    getState: () => structuredClone(state),
    setState: (patch, interaction = {{type: 'programmatic'}}) => {{
      if (!patch || typeof patch !== 'object' || Array.isArray(patch)) return;
      state = {{...state, ...patch}};
      send({{type: 'patch', patch, interaction}});
    }},
    emit: (name, value) => send({{type: 'patch', patch: {{[name]: value}}, interaction: {{type: 'event', name}}}}),
  }});
  addEventListener('message', event => {{
    const message = event.data;
    if (event.source !== parent || !message || message.channel !== channel || message.token !== token || message.type !== 'state') return;
    state = message.state && typeof message.state === 'object' ? message.state : {{}};
    apply(state);
    dispatchEvent(new CustomEvent('punty:state', {{detail: structuredClone(state)}}));
  }});
  addEventListener('DOMContentLoaded', () => {{
    document.addEventListener('change', event => {{
      const element = event.target;
      if (!(element instanceof HTMLInputElement || element instanceof HTMLSelectElement || element instanceof HTMLTextAreaElement)) return;
      const key = element.dataset.harnessBind || element.name || element.id;
      const value = valueOf(element);
      if (!key || value === undefined) return;
      window.punty.setState({{[key]: value}}, {{type: 'control', control: key}});
    }});
    send({{type: 'ready'}});
  }});
}})();
</script>"""
    marker = "</head>"
    if marker in document.lower():
        index = document.lower().index(marker)
        return document[:index] + script + document[index:]
    return script + document


ARTIFACT_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; "
    "form-action 'none'; base-uri 'none'; sandbox allow-scripts"
)
