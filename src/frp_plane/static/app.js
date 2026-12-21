/* frp-plane front-end helpers: no framework, progressive enhancement only. */
(function () {
  'use strict';

  // ---- 1. local-time rendering for <span class="ts" data-ts="...Z">
  function renderTs(el) {
    var iso = el.getAttribute('data-ts');
    if (!iso) return;
    var d = new Date(iso);
    if (isNaN(d.getTime())) return;
    var p = function (n) { return (n < 10 ? '0' : '') + n; };
    el.textContent = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
      + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
    el.title = d.toLocaleString();
  }
  function scanTs(root) { (root || document).querySelectorAll('.ts[data-ts]').forEach(renderTs); }

  // ---- 2. confirm dialog for dangerous actions (data-confirm / data-note / optional reason)
  // 原因说明：data-note=1 时必填（原生 required 拦截，服务端也强制校验）；
  // 否则可选填写，填了会随表单提交记入审计日志。
  var dlg = null;
  function ensureDialog() {
    if (dlg) return dlg;
    dlg = document.createElement('dialog');
    dlg.innerHTML =
      '<form method=dialog><div class="dlg-head">请确认</div>' +
      '<div class="dlg-msg"></div>' +
      '<div class="dlg-note" hidden><label>原因说明（会记入审计日志）<textarea rows="2"></textarea></label></div>' +
      '<div class="dlg-actions"><button class="btn" value=cancel formnovalidate>取消</button>' +
      '<button class="btn btn-primary" value=ok>确认执行</button></div></form>';
    document.body.appendChild(dlg);
    dlg.querySelector('form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      if (ev.submitter && ev.submitter.value === 'cancel') { dlg.close(); return; }
      var pf = dlg._form, trig = dlg._trigger;
      if (!pf) { dlg.close(); return; }
      var note = dlg.querySelector('.dlg-note textarea').value.trim();
      if (note) {
        var input = pf.querySelector('input[name=note]');
        if (!input) { input = document.createElement('input'); input.type = 'hidden'; input.name = 'note'; pf.appendChild(input); }
        if (!input.value) input.value = note;
      }
      pf.dataset.confirmed = '1';
      dlg.close();
      if (pf.requestSubmit) pf.requestSubmit(trig); else pf.submit();
    });
    return dlg;
  }
  function initConfirms(root) {
    (root || document).querySelectorAll('form').forEach(function (form) {
      if (form.dataset.confirmBound) return;
      var trigger = form.querySelector('[data-confirm]');
      if (!trigger) return;
      form.dataset.confirmBound = '1';
      form.addEventListener('submit', function (ev) {
        if (form.dataset.confirmed === '1') { delete form.dataset.confirmed; return; }
        ev.preventDefault();
        var d = ensureDialog();
        d.querySelector('.dlg-msg').textContent = trigger.getAttribute('data-confirm') || '确认执行该操作？';
        var noteMode = trigger.getAttribute('data-note') || '';
        var needNote = noteMode === '1';
        var noteWrap = d.querySelector('.dlg-note');
        noteWrap.hidden = !(needNote || noteMode === 'optional');
        noteWrap.querySelector('textarea').required = needNote;
        noteWrap.querySelector('textarea').value = '';
        var okBtn = d.querySelector('[value=ok]');
        okBtn.classList.remove('btn-primary');
        okBtn.classList.add(trigger.classList.contains('btn-danger') ? 'btn-danger' : 'btn-primary');
        d._form = form; d._trigger = trigger;
        d.showModal();
      });
    });
  }

  // ---- 3. copy buttons
  function initCopy(root) {
    (root || document).querySelectorAll('[data-copy]').forEach(function (btn) {
      if (btn.dataset.copyBound) return;
      btn.dataset.copyBound = '1';
      btn.addEventListener('click', function () {
        var el = document.querySelector(btn.getAttribute('data-copy'));
        if (!el) return;
        var text = (el.value !== undefined && el.tagName === 'INPUT') ? el.value : el.textContent.trim();
        function flash() {
          var old = btn.textContent; btn.textContent = '已复制';
          setTimeout(function () { btn.textContent = old; }, 1200);
        }
        function fallback() {
          // Plain-HTTP pages are not a secure context: navigator.clipboard is missing.
          // Select the text and let execCommand copy it (still works on http://<ip>).
          if (el.select) { el.focus(); el.select(); }
          else {
            var r = document.createRange(); r.selectNodeContents(el);
            var s = getSelection(); s.removeAllRanges(); s.addRange(r);
          }
          try { if (document.execCommand('copy')) flash(); } catch (e) { /* leave selection in place */ }
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(flash, fallback);
        } else {
          fallback();
        }
      });
    });
  }

  // ---- 3b. select-on-focus for one-time secrets (replaces inline onclick, blocked by CSP)
  function initSelect(root) {
    (root || document).querySelectorAll('[data-select]').forEach(function (el) {
      if (el.dataset.selectBound) return;
      el.dataset.selectBound = '1';
      el.addEventListener('focus', function () { el.select(); });
      el.addEventListener('click', function () { el.select(); });
    });
  }

  // ---- 4. tunnel form: show/hide field groups by kind + type
  var PROXY_TYPES = ['tcp', 'udp', 'http', 'https', 'stcp', 'sudp', 'xtcp', 'tcpmux'];
  function initTunnelForm(root) {
    var form = (root || document).querySelector('form select[name=kind]');
    if (!form) return;
    var container = form.closest('form');
    var kindSel = container.querySelector('select[name=kind]');
    var typeSel = container.querySelector('select[name=type]');
    function syncDocs() {
      var kind = kindSel.value, type = typeSel.value;
      document.querySelectorAll('details.typedoc[data-for]').forEach(function (d) {
        var want = d.getAttribute('data-for');
        var open = want === '_common' ? null : want === kind + '-' + type;
        if (open !== null) d.open = open;
      });
    }
    function syncTypes() {
      var kind = kindSel.value;
      typeSel.querySelectorAll('option').forEach(function (o) {
        o.hidden = o.getAttribute('data-kind') !== kind;
      });
      if (typeSel.selectedOptions.length === 0 || typeSel.selectedOptions[0].hidden) {
        var first = typeSel.querySelector('option:not([hidden])');
        if (first) { first.selected = true; typeSel.value = first.value; }
      }
      syncDeps();
    }
    function syncDeps() {
      var kind = kindSel.value, type = typeSel.value;
      container.querySelectorAll('fieldset.dep').forEach(function (fs) {
        var tokens = (fs.getAttribute('data-show') || '').split(/\s+/).filter(Boolean);
        var typeTokens = tokens.filter(function (t) { return t !== 'proxy' && t !== 'visitor'; });
        var show = tokens.indexOf(kind) !== -1 && (typeTokens.length === 0 || typeTokens.indexOf(type) !== -1);
        fs.hidden = !show;
      });
    }
    kindSel.addEventListener('change', function () { syncTypes(); syncDocs(); });
    typeSel.addEventListener('change', function () { syncDeps(); syncDocs(); });
    syncTypes();
    syncDocs();
  }

  // ---- 5. live panel polling (client detail)
  function initPoll(root) {
    var host = (root || document).querySelector('[data-poll]');
    if (!host || host.dataset.pollBound) return;
    host.dataset.pollBound = '1';
    var url = host.getAttribute('data-poll');
    var interval = parseInt(host.getAttribute('data-interval') || '10000', 10);
    var timer = null;
    function sessionExpired() {
      if (timer) { clearInterval(timer); timer = null; }
      // Don't leave the operator staring at stale content with a banner: go to the login page
      // directly, where /login?expired=1 shows the explanation.
      window.location.replace('/login?expired=1');
    }
    function tick() {
      fetch(url, { credentials: 'same-origin', headers: { 'Accept': 'text/html' }, redirect: 'follow' })
        .then(function (r) {
          // Page guards answer with 303 → /login; following the redirect yields the login page (200).
          if (r.redirected && /\/login(\?|$)/.test(new URL(r.url).pathname + '')) { sessionExpired(); return null; }
          return r.ok ? r.text() : Promise.reject(r.status);
        })
        .then(function (html) {
          if (html === null) return;
          var wasFocused = host.contains(document.activeElement);
          // Don't clobber an open <select>, and never swap the rows while a confirm dialog is open:
          // the dialog holds a reference to a form inside the host (dlg._form); replacing the host
          // would detach it and the confirmed action would silently do nothing.
          if (wasFocused || (dlg && dlg.open)) return;
          host.innerHTML = html;
          enhance(host);
        })
        .catch(function () { /* transient errors: keep last view */ });
    }
    timer = setInterval(function () { if (document.visibilityState === 'visible') tick(); }, interval);
  }

  // ---- 6. filter selects auto-submit on change
  function initAutoFilters(root) {
    (root || document).querySelectorAll('.filters form').forEach(function (form) {
      if (form.dataset.autoBound) return;
      form.dataset.autoBound = '1';
      form.querySelectorAll('select').forEach(function (sel) {
        sel.addEventListener('change', function () { form.submit(); });
      });
      var btn = form.querySelector('button[type=submit]');
      if (btn) btn.hidden = true;
    });
  }

  // ---- static dialogs rendered by the server (settings: change password).
  // data-open = show on load (after a validation error, or a forced password change);
  // data-required = Esc/取消 cannot dismiss it (server enforces the rule anyway).
  function initDialogs(root) {
    (root || document).querySelectorAll('dialog[data-dialog]').forEach(function (d) {
      if (d.dataset.dialogBound) return;
      d.dataset.dialogBound = '1';
      d.querySelectorAll('[data-close]').forEach(function (b) { b.addEventListener('click', function () { d.close(); }); });
      d.addEventListener('cancel', function (ev) { if (d.hasAttribute('data-required')) ev.preventDefault(); });
      if (d.hasAttribute('data-open') && typeof d.showModal === 'function') d.showModal();
    });
    (root || document).querySelectorAll('[data-open-dialog]').forEach(function (b) {
      if (b.dataset.openBound) return;
      b.dataset.openBound = '1';
      b.addEventListener('click', function () {
        var d = document.querySelector(b.getAttribute('data-open-dialog'));
        if (!d || typeof d.showModal !== 'function') return;
        d.showModal();
        var f = d.querySelector('input[type=password]');
        if (f) f.focus();
      });
    });
  }

  function enhance(root) {
    scanTs(root); initDialogs(root); initConfirms(root); initCopy(root); initSelect(root); initTunnelForm(root); initPoll(root); initAutoFilters(root);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { enhance(document); });
  else enhance(document);
})();
