// tgdl web UI behaviour. No inline scripts (CSP: script-src 'self').
(function () {
  "use strict";

  function csrfToken() {
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute("content") : "";
  }

  // Send the CSRF token with every htmx request.
  document.addEventListener("htmx:configRequest", function (e) {
    e.detail.headers["X-CSRF-Token"] = csrfToken();
  });
  // Session expired during an htmx request.
  document.addEventListener("htmx:responseError", function (e) {
    if (e.detail.xhr && e.detail.xhr.status === 401) window.location.href = "/login";
  });

  // Confirmation dialogs: <form data-confirm="...">
  document.addEventListener("submit", function (e) {
    var msg = e.target.getAttribute && e.target.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) e.preventDefault();
  }, true);

  // Enter in a field with data-enter-next moves to that field (login: username
  // -> password) while it is still empty; otherwise the form submits as usual.
  // Enter that confirms an input-method composition (e.g. Bopomofo) is ignored.
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Enter" || e.isComposing || e.keyCode === 229) return;
    if (e.shiftKey || e.ctrlKey || e.altKey || e.metaKey) return;
    var sel = e.target.getAttribute && e.target.getAttribute("data-enter-next");
    if (!sel) return;
    var next = document.querySelector(sel);
    if (next && !next.value) {
      e.preventDefault();
      next.focus();
    }
  });

  // Rows-per-page selectors submit their (non-htmx) form on change.
  document.addEventListener("change", function (e) {
    if (e.target.matches && e.target.matches("select[data-autosubmit]") && e.target.form) {
      e.target.form.submit();
    }
  });

  // Chat picker (forwarding rules): [data-pick="source|target"] buttons add a
  // chip with a hidden input to #source-chips / #target-chips. Built with DOM
  // APIs only (chat names are untrusted text).
  function addChip(role, id, title) {
    var box = document.getElementById(role + "-chips");
    if (!box) return;
    var name = box.getAttribute("data-chip-name");
    var chips = box.querySelectorAll("[data-chip-id]");
    for (var i = 0; i < chips.length; i++) {
      if (chips[i].getAttribute("data-chip-id") === id) return;   // already selected
    }
    if (!box.hasAttribute("data-chip-multi")) box.textContent = "";
    var chip = document.createElement("span");
    chip.className = "chip";
    chip.setAttribute("data-chip-id", id);
    chip.appendChild(document.createTextNode(title + " "));
    var input = document.createElement("input");
    input.type = "hidden"; input.name = name; input.value = id;
    chip.appendChild(input);
    var rm = document.createElement("button");
    rm.type = "button"; rm.className = "chip-remove"; rm.textContent = "\u00d7";
    rm.setAttribute("aria-label", "remove");
    chip.appendChild(rm);
    box.appendChild(chip);
  }
  document.addEventListener("click", function (e) {
    var pick = e.target.closest && e.target.closest("[data-pick]");
    if (pick) {
      addChip(pick.getAttribute("data-pick"), pick.getAttribute("data-chat-id"), pick.getAttribute("data-chat-title"));
      return;
    }
    var rm = e.target.closest && e.target.closest(".chip-remove");
    if (rm && rm.parentNode) rm.parentNode.remove();
  });

  // "Use default" checkboxes disable the custom inputs: data-toggles="#id"
  function syncToggles(root) {
    (root || document).querySelectorAll("input[data-toggles]").forEach(function (cb) {
      var target = document.querySelector(cb.getAttribute("data-toggles"));
      if (!target) return;
      target.querySelectorAll("input, select, textarea").forEach(function (el) { el.disabled = cb.checked; });
      target.classList.toggle("muted", cb.checked);
    });
  }
  document.addEventListener("change", function (e) {
    if (e.target.matches && e.target.matches("input[data-toggles]")) syncToggles();
  });

  // Countdown for FloodWait banners: <span data-until="epoch seconds">
  function fmt(sec) {
    sec = Math.max(0, Math.round(sec));
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    var mm = (h ? String(m).padStart(2, "0") : String(m)), ss = String(s).padStart(2, "0");
    return h ? h + ":" + mm + ":" + ss : mm + ":" + ss;
  }
  var expiredRefresh = false;
  setInterval(function () {
    var now = Date.now() / 1000;
    document.querySelectorAll(".countdown[data-until]").forEach(function (el) {
      var left = parseFloat(el.getAttribute("data-until")) - now;
      el.textContent = fmt(left);
      if (left <= 0 && !expiredRefresh) { expiredRefresh = true; setTimeout(function () { refreshAll(); expiredRefresh = false; }, 1500); }
    });
  }, 1000);

  // Live regions: <div data-live-url="/partials/x" data-live-events="a,b" [data-live-select="#id"]>
  var pending = {};
  function refresh(el) {
    if (!window.htmx || !el.isConnected) return;
    var key = el.id || el.getAttribute("data-live-url");
    if (pending[key]) return;
    pending[key] = setTimeout(function () {
      delete pending[key];
      var sel = el.getAttribute("data-live-select");
      var opts = sel ? { target: el, swap: "outerHTML", select: sel } : { target: el, swap: "innerHTML" };
      window.htmx.ajax("GET", el.getAttribute("data-live-url"), opts);
    }, 1000);
  }
  function refreshAll() {
    document.querySelectorAll("[data-live-url]").forEach(refresh);
  }
  var source = null;
  function connect() {
    var regions = document.querySelectorAll("[data-live-url]");
    if (!regions.length || !window.EventSource) return;
    var wanted = {};
    regions.forEach(function (el) {
      (el.getAttribute("data-live-events") || "").split(",").forEach(function (t) { if (t) wanted[t] = true; });
    });
    source = new EventSource("/events");
    Object.keys(wanted).forEach(function (type) {
      source.addEventListener(type, function () {
        document.querySelectorAll("[data-live-url]").forEach(function (el) {
          var evs = "," + (el.getAttribute("data-live-events") || "") + ",";
          if (evs.indexOf("," + type + ",") !== -1) refresh(el);
        });
      });
    });
    source.addEventListener("logout", function () { window.location.href = "/login"; });
  }

  document.addEventListener("DOMContentLoaded", function () {
    syncToggles();
    connect();
  });
  window.addEventListener("beforeunload", function () { if (source) source.close(); });
})();
