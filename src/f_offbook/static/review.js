(() => {
  'use strict';
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const body = document.body;
  const scan = Number(body.dataset.scan);
  const status = document.getElementById('status');
  const rows = () => Array.from(document.querySelectorAll('tr.friend-row'));
  let focus = -1;

  const say = (message, bad) => {
    status.textContent = message;
    status.className = bad ? 'error' : 'ok';
  };

  async function post(path, payload, raw) {
    const headers = { 'X-CSRF-Token': csrf };
    if (!raw) headers['Content-Type'] = 'application/json';
    const res = await fetch(path, {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: raw ? payload : JSON.stringify(payload),
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* non-JSON error body */ }
    if (!res.ok) throw new Error(data.error || 'request failed (' + res.status + ')');
    return data;
  }

  function setCounts(counts) {
    for (const key of ['total', 'undecided', 'keep', 'remove', 'non_targetable']) {
      const el = document.getElementById('count-' + key);
      if (el) el.textContent = counts[key];
    }
    const whitelist = counts.undecided + counts.remove;
    body.dataset.whitelistCount = String(whitelist);
    const label = document.getElementById('wl-count');
    if (label) label.textContent = whitelist;
  }

  const picked = () => rows().filter((r) => {
    const box = r.querySelector('input.pick');
    return box && box.checked;
  });

  const updateSelected = () => {
    const chosen = picked().length;
    const boxes = rows()
      .map((r) => r.querySelector('input.pick'))
      .filter((b) => b);
    document.getElementById('selected-count').textContent = chosen;
    const selN = document.getElementById('sel-n');
    if (selN) selN.textContent = chosen;
    document.querySelectorAll('.sel-act, #sel-clear').forEach((b) => {
      b.disabled = !chosen;
    });
    const all = document.getElementById('pick-page');
    if (all) {
      all.checked = chosen > 0 && chosen === boxes.length;
      all.indeterminate = chosen > 0 && chosen < boxes.length;
    }
  };

  function paint(row, state) {
    row.dataset.state = state;
    row.querySelector('.state').textContent = state;
  }

  function setFocus(index) {
    const list = rows();
    if (!list.length) return;
    focus = Math.max(0, Math.min(list.length - 1, index));
    list.forEach((r, i) => r.classList.toggle('focused', i === focus));
    list[focus].scrollIntoView({ block: 'nearest' });
  }

  async function applyTo(targets, state) {
    targets = targets.filter((r) => r.dataset.targetable === '1');
    if (!targets.length) return say('Select or focus a targetable row first.', true);
    try {
      const data = await post('/api/decide', {
        scan, ids: targets.map((r) => r.dataset.id), state,
      });
      targets.forEach((r) => paint(r, state));
      setCounts(data.counts);
      say(data.changed + ' changed to ' + state + '.');
    } catch (err) {
      say(err.message, true);
    }
  }

  function apply(state) {
    const chosen = picked();
    return applyTo(chosen.length || focus < 0 ? chosen : [rows()[focus]], state);
  }

  async function undo() {
    try {
      const data = await post('/api/undo', { scan });
      say(data.reverted ? 'Undid ' + data.reverted + ' change(s); reloading.' : 'Nothing to undo.');
      if (data.reverted) setTimeout(() => location.reload(), 400);
    } catch (err) {
      say(err.message, true);
    }
  }

  async function bulk(state) {
    const n = Number(body.dataset.matchCount);
    if (!n) return;
    if (!window.confirm('Mark ALL ' + n + ' matching friends (every page) as ' + state + '?')) return;
    if (state === 'remove' && window.prompt('Type ' + n + ' to confirm') !== String(n)) {
      return say('Cancelled.', true);
    }
    try {
      const data = await post('/api/decide-filtered', {
        scan, q: body.dataset.q, list_state: body.dataset.listState, state, expected_count: n,
      });
      say(data.changed + ' changed to ' + state + '; reloading.');
      setTimeout(() => location.reload(), 400);
    } catch (err) {
      say(err.message, true);
    }
  }

  async function whitelist() {
    const n = Number(body.dataset.whitelistCount);
    const phrase = document.getElementById('wl-confirm').value;
    if (!window.confirm('Mark ' + n + ' friends who are not Keep as Remove?')) return;
    try {
      const data = await post('/api/whitelist', { scan, confirm: phrase, expected_count: n });
      say(data.changed + ' marked Remove; reloading.');
      setTimeout(() => location.reload(), 400);
    } catch (err) {
      say(err.message, true);
    }
  }

  async function importFile(file) {
    const format = file.name.toLowerCase().endsWith('.csv') ? 'csv' : 'json';
    try {
      const data = await post('/api/import?scan=' + scan + '&format=' + format, await file.text(), true);
      say('Imported: ' + data.applied + ' applied, ' + data.unchanged + ' unchanged, '
        + data.not_in_scan + ' not in this scan, ' + data.invalid + ' invalid; reloading.');
      setTimeout(() => location.reload(), 1200);
    } catch (err) {
      say(err.message, true);
    }
  }

  document.addEventListener('click', (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const row = target.closest('tr.friend-row');
    if (row) setFocus(rows().indexOf(row));
    if (target.matches('button.act')) {
      applyTo([row], target.dataset.state);
    } else if (target.matches('button.bulk')) {
      bulk(target.dataset.state);
    } else if (target.matches('.sel-act')) {
      applyTo(picked(), target.dataset.state);
    } else if (target.id === 'sel-clear') {
      rows().forEach((r) => {
        const box = r.querySelector('input.pick');
        if (box) box.checked = false;
      });
      updateSelected();
    } else if (target.id === 'undo') {
      undo();
    } else if (target.id === 'wl-go') {
      whitelist();
    }
  });

  document.addEventListener('change', (event) => {
    const target = event.target;
    if (target.id === 'pick-page') {
      rows().forEach((r) => {
        const box = r.querySelector('input.pick');
        if (box) box.checked = target.checked;
      });
    }
    if (target.id === 'import-file' && target.files.length) importFile(target.files[0]);
    updateSelected();
  });

  document.addEventListener('keydown', (event) => {
    const tag = event.target instanceof Element ? event.target.tagName : '';
    if (['INPUT', 'SELECT', 'TEXTAREA'].includes(tag) && event.key !== 'Escape') return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    switch (event.key) {
      case 'ArrowDown': event.preventDefault(); setFocus(focus + 1); break;
      case 'ArrowUp': event.preventDefault(); setFocus(focus - 1); break;
      case ' ': {
        event.preventDefault();
        const box = focus >= 0 ? rows()[focus].querySelector('input.pick') : null;
        if (box) { box.checked = !box.checked; updateSelected(); }
        break;
      }
      case 'a': {
        const all = document.getElementById('pick-page');
        if (all) { all.checked = !all.checked; all.dispatchEvent(new Event('change', { bubbles: true })); }
        break;
      }
      case 'k': apply('keep'); break;
      case 'r': apply('remove'); break;
      case 'u': apply('undecided'); break;
      case 'z': undo(); break;
      case '/': event.preventDefault(); document.getElementById('search').focus(); break;
      case 'Escape': if (document.activeElement) document.activeElement.blur(); break;
      default: break;
    }
  });
  for (const [id, action] of [['run-pause', 'pause'], ['run-stop', 'stop']]) {
    const btn = document.getElementById(id);
    if (btn) {
      btn.addEventListener('click', async () => {
        try {
          const res = await fetch('/api/execution/control', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
            body: JSON.stringify({ action }),
          });
          if (!res.ok) {
            const detail = (await res.json()).detail || res.statusText;
            say(`Execution control failed: ${detail}`, true);
            return;
          }
          say(`Execution ${action} requested; takes effect before the next removal.`);
          document.getElementById('run-banner')?.remove();
        } catch {
          say('Execution control request failed.', true);
        }
      });
    }
  }
})();
