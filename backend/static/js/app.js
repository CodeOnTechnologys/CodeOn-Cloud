// CodeOn Cloud front-end behaviour. Loaded with `defer` *before* Alpine so the
// components below are registered on `alpine:init`. Uses the Alpine CSP build:
// templates reference only properties/methods defined here (no inline eval).
(function () {
  "use strict";

  function refreshIcons() {
    if (window.lucide) window.lucide.createIcons();
  }

  // ------------------------------------------------------------------ Alpine
  document.addEventListener("alpine:init", function () {
    var Alpine = window.Alpine;

    Alpine.data("shell", function () {
      return {
        sidebarOpen: false,
        openSidebar: function () { this.sidebarOpen = true; },
        closeSidebar: function () { this.sidebarOpen = false; },
        get asideClass() { return this.sidebarOpen ? "translate-x-0" : ""; },
      };
    });

    Alpine.data("themeToggle", function () {
      return {
        dark: document.documentElement.classList.contains("dark"),
        toggle: function () {
          this.dark = !this.dark;
          document.documentElement.classList.toggle("dark", this.dark);
          try { localStorage.setItem("codeon-theme", this.dark ? "dark" : "light"); } catch (e) { /* ignore */ }
          document.dispatchEvent(new CustomEvent("codeon:theme-changed"));
        },
        get label() { return this.dark ? "Switch to light theme" : "Switch to dark theme"; },
      };
    });

    Alpine.data("dropdown", function () {
      return {
        open: false,
        toggle: function () { this.open = !this.open; },
        close: function () { this.open = false; },
      };
    });

    Alpine.data("flash", function () {
      return {
        visible: true,
        init: function () {
          var self = this;
          setTimeout(function () { self.visible = false; }, 6000);
        },
        dismiss: function () { this.visible = false; },
      };
    });

    Alpine.data("copyable", function () {
      return {
        copied: false,
        get label() { return this.copied ? "Copied" : "Copy"; },
        copy: function () {
          var self = this;
          var text = this.$refs.value.textContent.trim();
          if (!navigator.clipboard) return;
          navigator.clipboard.writeText(text).then(function () {
            self.copied = true;
            setTimeout(function () { self.copied = false; }, 2000);
          });
        },
      };
    });
  });

  // ------------------------------------------------------------------- HTMX
  document.addEventListener("htmx:afterSwap", refreshIcons);
  document.addEventListener("DOMContentLoaded", refreshIcons);

  // -------------------------------------------------- Live dashboard events
  function connectEvents(list) {
    var scheme = window.location.protocol === "https:" ? "wss" : "ws";
    var url = scheme + "://" + window.location.host + "/ws/dashboard/";
    var status = document.querySelector("[data-live-status]");
    var delay = 1000;

    function setStatus(state) {
      if (!status) return;
      status.dataset.state = state;
      status.textContent = state === "live" ? "Live" : state === "connecting" ? "Connecting…" : "Offline";
      status.className = state === "live" ? "badge-success" : state === "connecting" ? "badge-neutral" : "badge-warning";
    }

    function open() {
      setStatus("connecting");
      var socket = new WebSocket(url);
      socket.onopen = function () { delay = 1000; setStatus("live"); };
      socket.onmessage = function (msg) {
        var data;
        try { data = JSON.parse(msg.data); } catch (e) { return; }
        if (data.type !== "event" || typeof data.html !== "string") return;
        // HTML is rendered and escaped server-side by Django templates.
        var tpl = document.createElement("template");
        tpl.innerHTML = data.html.trim();
        var empty = list.querySelector("[data-empty]");
        if (empty) empty.remove();
        list.prepend(tpl.content);
        while (list.children.length > 15) list.lastElementChild.remove();
        refreshIcons();
      };
      socket.onclose = function (ev) {
        if (ev.code === 4401) { setStatus("offline"); return; } // not authenticated
        setStatus("offline");
        setTimeout(open, delay);
        delay = Math.min(delay * 2, 30000); // exponential backoff
      };
    }
    open();
  }

  // ---------------------------------------------------------------- Charts
  // kind "usage": CPU/memory/disk percentages; kind "network": bytes/s.
  function formatBytes(v) {
    var units = ["B", "KB", "MB", "GB", "TB"];
    var i = 0;
    while (Math.abs(v) >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v.toFixed(0) : v.toFixed(1)) + " " + units[i];
  }

  function renderChart(canvas, kind) {
    if (!window.Chart) return;
    var box = canvas.parentElement;
    var empty = box.querySelector("[data-usage-empty]");
    var err = box.querySelector("[data-usage-error]");
    fetch(canvas.dataset.src, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (data) {
        if (!data.labels.length) {
          canvas.classList.add("hidden");
          if (empty) empty.classList.remove("hidden");
          return;
        }
        var dark = document.documentElement.classList.contains("dark");
        var grid = dark ? "rgba(255,255,255,0.06)" : "rgba(0,0,0,0.06)";
        var text = dark ? "#a1a1aa" : "#71717a";
        var spansDays = new Date(data.labels[data.labels.length - 1]) - new Date(data.labels[0]) > 86400000;
        var labels = data.labels.map(function (iso) {
          var d = new Date(iso);
          return spansDays
            ? d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + d.toLocaleTimeString([], { hour: "2-digit" })
            : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        });
        function ds(label, values, color) {
          return { label: label, data: values, borderColor: color, backgroundColor: color, borderWidth: 2,
                   pointRadius: 0, tension: 0.35 };
        }
        var datasets, yScale;
        if (kind === "network") {
          datasets = [ds("Sent", data.net_sent, "#8b5cf6"), ds("Received", data.net_recv, "#06b6d4")];
          yScale = { min: 0, grid: { color: grid }, ticks: { color: text, callback: function (v) { return formatBytes(v) + "/s"; } } };
        } else {
          datasets = [ds("CPU %", data.cpu, "#337fff"), ds("Memory %", data.memory, "#10b981"), ds("Disk %", data.disk, "#f59e0b")];
          yScale = { min: 0, max: 100, grid: { color: grid }, ticks: { color: text } };
        }
        var chart = new window.Chart(canvas, {
          type: "line",
          data: { labels: labels, datasets: datasets },
          options: {
            responsive: true, maintainAspectRatio: false, animation: false,
            interaction: { mode: "index", intersect: false },
            scales: { y: yScale, x: { grid: { display: false }, ticks: { color: text, maxTicksLimit: 8 } } },
            plugins: { legend: { labels: { color: text, boxWidth: 10 } } },
          },
        });
        document.addEventListener("codeon:theme-changed", function () { chart.destroy(); renderChart(canvas, kind); }, { once: true });
      })
      .catch(function () {
        canvas.classList.add("hidden");
        if (err) err.classList.remove("hidden");
      });
  }

  // ------------------------------------------------ Live deployment progress
  // WebSocket first; falls back to polling the JSON log endpoint. Lines are
  // appended with textContent (never innerHTML), so log output cannot inject markup.
  var STAGE_ORDER = ["queued", "validating", "cloning", "building", "deploying", "starting",
                     "health_checking", "switching_traffic", "successful"];
  var TONES = { successful: "badge-success", failed: "badge-danger", rolled_back: "badge-warning",
                rolling_back: "badge-warning", cancelled: "badge-neutral", created: "badge-neutral" };

  function initDeployment(root) {
    var out = root.querySelector("[data-log-output]");
    var indicator = root.querySelector("[data-live-indicator]");
    var badge = root.querySelector("[data-status-badge]");
    var label = root.querySelector("[data-status-label]");
    var msg = root.querySelector("[data-progress-message]");
    var lastSeq = -1;
    var terminal = root.dataset.terminal === "1";
    var pollTimer = null;

    function append(lines) {
      var atBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
      lines.forEach(function (l) {
        var seq = l.seq !== undefined ? l.seq : l.sequence;
        if (seq <= lastSeq) return;
        lastSeq = seq;
        var line = document.createElement("div");
        var ts = (l.ts || l.timestamp || "").slice(11, 19);
        line.textContent = ts + "  " + l.message;
        if (l.level === "error") line.className = "text-red-400";
        else if (l.level === "warning") line.className = "text-amber-300";
        else if (l.stream === "system") line.className = "text-sky-300";
        out.appendChild(line);
      });
      if (atBottom) out.scrollTop = out.scrollHeight;
    }

    function setStatus(s) {
      if (!s || !s.status) return;
      label.textContent = s.label;
      badge.className = TONES[s.status] || "badge-info";
      if (msg && s.message !== undefined) msg.textContent = s.message || "";
      var idx = STAGE_ORDER.indexOf(s.status);
      root.querySelectorAll("[data-stage]").forEach(function (li) {
        var i = STAGE_ORDER.indexOf(li.dataset.stage);
        li.className = "flex items-center gap-2 " + (i < idx || s.status === "successful" ? "text-emerald-600 dark:text-emerald-400"
          : i === idx ? "font-medium text-brand-600 dark:text-brand-400" : "text-zinc-400");
      });
      if (s.terminal) {
        terminal = true;
        if (indicator) { indicator.textContent = "Finished"; indicator.className = "badge-neutral"; }
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      }
    }

    function poll() {
      fetch(root.dataset.pollUrl + "&after=" + lastSeq, { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          if (!data) return;
          append(data.lines);
          setStatus(data);
          if (data.lines.length === 500) poll(); // more pending
        })
        .catch(function () {});
    }

    function startPolling() {
      if (pollTimer || terminal) return;
      if (indicator) { indicator.textContent = "Polling"; indicator.className = "badge-neutral"; }
      pollTimer = setInterval(poll, 2000);
    }

    poll(); // initial backlog + current status
    if (terminal || !("WebSocket" in window)) { if (!terminal) startPolling(); return; }
    var scheme = window.location.protocol === "https:" ? "wss" : "ws";
    var socket = new WebSocket(scheme + "://" + window.location.host + root.dataset.wsPath);
    socket.onopen = function () { if (indicator) { indicator.textContent = "Live"; indicator.className = "badge-success"; } };
    socket.onmessage = function (event) {
      var data;
      try { data = JSON.parse(event.data); } catch (e) { return; }
      if (data.type === "logs") append(data.lines || []);
      else if (data.type === "status") { setStatus(data); if (data.terminal) setTimeout(poll, 500); }
    };
    socket.onclose = function () { if (!terminal) startPolling(); };
  }

  // ----------------------------------------- Method filter on project form
  function initMethodFilter() {
    var server = document.querySelector("[data-server-select]");
    var method = document.querySelector("[data-method-select]");
    if (!server || !method) return;
    function apply() {
      var opt = server.options[server.selectedIndex];
      var allowed = [];
      try { allowed = JSON.parse((opt && opt.dataset.methods) || "[]"); } catch (e) { allowed = []; }
      Array.prototype.forEach.call(method.options, function (o) {
        o.disabled = allowed.length > 0 && allowed.indexOf(o.value) === -1;
      });
      if (method.selectedOptions[0] && method.selectedOptions[0].disabled) method.value = "native";
    }
    server.addEventListener("change", apply);
    apply();
  }

  document.addEventListener("DOMContentLoaded", function () {
    var live = document.querySelector("[data-deployment-live]");
    if (live) initDeployment(live);
    initMethodFilter();
    var list = document.querySelector("[data-live-events]");
    if (list && "WebSocket" in window) connectEvents(list);
    document.querySelectorAll("[data-usage-chart]").forEach(function (c) { renderChart(c, "usage"); });
    document.querySelectorAll("[data-network-chart]").forEach(function (c) { renderChart(c, "network"); });
  });
})();
