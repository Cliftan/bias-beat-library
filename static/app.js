// Song previews: one shared <audio> element, so only one preview
// plays at a time. Most listings serve a pre-cut ~30s clip starting
// ~25% into the track (data-clip), which plays immediately with no
// seeking. Fallback (non-MP3 / clip not cut yet): stream the full
// audio, seek to 25% BEFORE pressing play, stop after 30 seconds.
//
// Loading state matters: on the free tier a cold preview can take
// seconds to arrive. The button must say "Loading…" (not "Pause")
// until sound actually starts, or a second click pauses the pending
// load and the preview never plays.
(function () {
  var buttons = document.querySelectorAll(".preview-btn[data-preview]");
  if (!buttons.length) return;
  var audio = new Audio();
  audio.preload = "metadata";
  var current = null;      // button owning the loaded preview
  var state = "idle";      // idle | loading | playing | paused
  var startAt = 0, stopAt = Infinity, loadToken = 0;

  function render(btn, label, playing) {
    btn.classList.toggle("playing", playing);
    btn.classList.toggle("loading", label === "Loading…");
    btn.setAttribute("aria-pressed", playing ? "true" : "false");
    btn.setAttribute("aria-label",
      (playing ? "Pause" : "Play") + " preview of " +
      (btn.dataset.title || "this beatmap"));
    btn.querySelector(".preview-icon").textContent =
      playing ? "⏸" : label === "Loading…" ? "⏳" : "▶";
    btn.querySelector(".preview-label").textContent = label;
  }
  function reset(btn) {
    render(btn, "Preview", false);
    btn.querySelector(".preview-progress span").style.width = "0";
  }
  function stopCurrent() {
    loadToken++;
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    if (current) reset(current);
    current = null;
    state = "idle";
  }
  function fail(btn, token) {
    if (token !== loadToken) return;
    stopCurrent();
    render(btn, "Preview failed", false);
    setTimeout(function () {
      if (current !== btn) reset(btn);
    }, 2500);
  }
  function tryPlay(btn, token) {
    var p = audio.play();
    if (p && p.catch) p.catch(function (err) {
      // AbortError = interrupted by pause()/new load; not a failure.
      if (err && err.name === "AbortError") return;
      fail(btn, token);
    });
  }

  audio.addEventListener("playing", function () {
    if (!current) return;
    state = "playing";
    render(current, "Pause", true);
  });
  audio.addEventListener("timeupdate", function () {
    if (!current) return;
    if (audio.currentTime >= stopAt) { stopCurrent(); return; }
    var span = Math.max(1, Math.min(stopAt, audio.duration || stopAt) - startAt);
    var pct = Math.min(100, Math.max(0, (audio.currentTime - startAt) / span * 100));
    current.querySelector(".preview-progress span").style.width = pct + "%";
  });
  audio.addEventListener("ended", stopCurrent);
  audio.addEventListener("error", function () {
    if (current && state === "loading") fail(current, loadToken);
  });
  window.addEventListener("pagehide", function () { audio.pause(); });

  buttons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (current === btn && state === "playing") {   // pause
        audio.pause();
        state = "paused";
        render(btn, "Preview", false);
        return;
      }
      if (current === btn && state === "paused") {    // resume
        state = "loading";
        render(btn, "Loading…", false);
        tryPlay(btn, loadToken);
        return;
      }
      if (current === btn && state === "loading") {   // cancel load
        stopCurrent();
        return;
      }
      stopCurrent();                                   // start fresh
      current = btn;
      state = "loading";
      var token = ++loadToken;
      startAt = 0; stopAt = Infinity;
      render(btn, "Loading…", false);
      audio.src = btn.dataset.preview;
      if (btn.dataset.clip) {
        // Pre-cut clip: just play it.
        tryPlay(btn, token);
        return;
      }
      // Full-audio fallback: seek first, play after the seek lands.
      var seeked = false;
      function playAfterSeek() {
        if (seeked || token !== loadToken) return;
        seeked = true;
        tryPlay(btn, token);
      }
      audio.addEventListener("loadedmetadata", function onMeta() {
        audio.removeEventListener("loadedmetadata", onMeta);
        if (token !== loadToken) return;
        if (isFinite(audio.duration) && audio.duration > 35) {
          startAt = audio.duration * 0.25;
          stopAt = Math.min(audio.duration, startAt + 30);
          audio.addEventListener("seeked", function onSeek() {
            audio.removeEventListener("seeked", onSeek);
            playAfterSeek();
          });
          audio.currentTime = startAt;
          setTimeout(playAfterSeek, 2000);  // seek event may not fire
        } else {
          playAfterSeek();
        }
      });
    });
  });
})();

// Drag-over styling for the upload dropzone; everything else is server-rendered.
// The bulk dropzone manages its own file list below.
document.querySelectorAll(".dropzone:not([data-bulk-dropzone])").forEach(function (zone) {
  ["dragenter", "dragover"].forEach(function (ev) {
    zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.add("drag"); });
  });
  ["dragleave", "drop"].forEach(function (ev) {
    zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.remove("drag"); });
  });
  zone.addEventListener("drop", function (e) {
    var input = zone.querySelector('input[type="file"]');
    if (input && e.dataTransfer.files.length) input.files = e.dataTransfer.files;
  });
});

// Bulk upload: maintain a removable file list, then send files one
// request at a time (progress per file, no giant request body, and a
// failure mid-batch keeps what already published — identical files
// are skipped and changed packages update your own listings
// server-side, so re-running is safe). Without JS the form
// still posts all files at once to the same endpoint.
(function () {
  var form = document.getElementById("bulk-form");
  if (!form) return;
  var input = document.getElementById("bulk-files");
  var zone = form.querySelector("[data-bulk-dropzone]");
  var list = document.getElementById("bulk-list");
  var summary = document.getElementById("bulk-summary");
  var submit = document.getElementById("bulk-submit");
  var resultsBox = document.getElementById("bulk-results");
  var selected = [];   // [{file, li, statusEl}]
  var uploading = false;
  var MAX_FILES = 20, MAX_BYTES = 250 * 1024 * 1024;

  function fmtSize(bytes) {
    return bytes >= 1024 * 1024
      ? (bytes / (1024 * 1024)).toFixed(1) + " MB"
      : Math.max(1, Math.round(bytes / 1024)) + " KB";
  }
  function renderSummary() {
    if (!selected.length) { summary.textContent = ""; return; }
    var total = selected.reduce(function (n, e) { return n + e.file.size; }, 0);
    summary.textContent = selected.length + " file(s), " + fmtSize(total) + " total" +
      (selected.length > MAX_FILES ? " — over the " + MAX_FILES + "-file batch limit" : "") +
      (total > MAX_BYTES ? " — over the 250 MB batch limit" : "");
  }
  function addFiles(fileList) {
    Array.prototype.forEach.call(fileList, function (file) {
      var dupe = selected.some(function (e) {
        return e.file.name === file.name && e.file.size === file.size;
      });
      if (dupe) return;
      var li = document.createElement("li");
      li.className = "bulk-item";
      var name = document.createElement("span");
      name.className = "bulk-name";
      name.textContent = file.name + " (" + fmtSize(file.size) + ")";
      var status = document.createElement("span");
      status.className = "bulk-status";
      var remove = document.createElement("button");
      remove.type = "button";
      remove.className = "linkbtn danger";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", "Remove " + file.name);
      var entry = { file: file, li: li, statusEl: status };
      remove.addEventListener("click", function () {
        if (uploading) return;
        selected = selected.filter(function (e) { return e !== entry; });
        li.remove();
        renderSummary();
      });
      li.appendChild(name);
      li.appendChild(status);
      li.appendChild(remove);
      list.appendChild(li);
      selected.push(entry);
    });
    renderSummary();
  }

  input.addEventListener("change", function () {
    addFiles(input.files);
    input.value = "";  // allow re-picking; `selected` is the source of truth
  });
  ["dragenter", "dragover"].forEach(function (ev) {
    zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.add("drag"); });
  });
  ["dragleave", "drop"].forEach(function (ev) {
    zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.remove("drag"); });
  });
  zone.addEventListener("drop", function (e) { addFiles(e.dataTransfer.files); });

  function setStatus(entry, text, cls) {
    entry.li.className = "bulk-item" + (cls ? " " + cls : "");
    entry.statusEl.textContent = text;
  }

  form.addEventListener("submit", function (e) {
    if (!selected.length) return;  // let the server flash the error
    e.preventDefault();
    if (uploading) return;
    if (!form.querySelector('[name="rights"]').checked) {
      summary.textContent = "Please confirm you have the rights to share this content.";
      return;
    }
    uploading = true;
    submit.disabled = true;
    submit.textContent = "Publishing…";
    resultsBox.textContent = "";
    var counts = { published: 0, updated: 0, skipped: 0, error: 0 };
    var queue = selected.slice();

    function next() {
      var entry = queue.shift();
      if (!entry) {
        uploading = false;
        submit.disabled = false;
        submit.textContent = "Publish all";
        var p = document.createElement("p");
        p.textContent = counts.published + " published · " + counts.updated +
          " updated · " + counts.skipped + " skipped as duplicates · " +
          counts.error + " failed. ";
        var a = document.createElement("a");
        a.href = "/";
        a.textContent = "Browse the catalog";
        p.appendChild(a);
        resultsBox.appendChild(p);
        return;
      }
      setStatus(entry, "⏳ Uploading…", "");
      var data = new FormData();
      data.append("csrf_token", form.querySelector('[name="csrf_token"]').value);
      data.append("category", form.querySelector('[name="category"]').value);
      data.append("tags", form.querySelector('[name="tags"]').value);
      data.append("rights", "on");
      data.append("files", entry.file);
      fetch(form.action, {
        method: "POST",
        body: data,
        headers: { "Accept": "application/json" },
        credentials: "same-origin"
      }).then(function (resp) {
        return resp.json().catch(function () { return null; }).then(function (json) {
          return { ok: resp.ok, json: json };
        });
      }).then(function (r) {
        var results = (r.json && r.json.results) || [];
        if (!results.length) {
          counts.error++;
          setStatus(entry, "❌ " + ((r.json && r.json.error) || "Upload failed."), "error");
          return;
        }
        // One selected file can be a .zip bundle -> many results.
        entry.statusEl.textContent = "";
        var tally = { published: 0, updated: 0, skipped: 0, error: 0 };
        results.forEach(function (result) {
          counts[result.status]++;
          tally[result.status]++;
          if (results.length > 1 ||
              (result.status !== "published" && result.status !== "updated")) {
            var line = document.createElement("div");
            line.className = "bulk-detail";
            var icon = result.status === "published" ? "✅"
              : result.status === "updated" ? "🔄"
              : result.status === "skipped" ? "⏭️" : "❌";
            line.textContent = icon + " " + result.file_name +
              (result.status === "published" ? " — published"
               : " — " + result.message) + " ";
            if (result.url) {
              var link = document.createElement("a");
              link.href = result.url;
              link.textContent = result.status === "skipped"
                ? "View existing" : "View";
              line.appendChild(link);
            }
            entry.statusEl.appendChild(line);
          }
        });
        if (results.length === 1 &&
            (results[0].status === "published" ||
             results[0].status === "updated")) {
          var done = results[0].status === "updated";
          setStatus(entry, done ? "🔄 Updated existing listing" : "✅ Published",
                    results[0].status);
          if (results[0].url) {
            var link = document.createElement("a");
            link.href = results[0].url;
            link.textContent = "View";
            entry.statusEl.appendChild(document.createTextNode(" — "));
            entry.statusEl.appendChild(link);
          }
        } else {
          entry.li.className = "bulk-item " +
            (tally.error && !tally.published && !tally.updated ? "error"
             : tally.published ? "published"
             : tally.updated ? "updated" : "skipped");
          entry.statusEl.insertBefore(
            document.createTextNode(
              tally.published + " published · " + tally.updated +
              " updated · " + tally.skipped +
              " skipped · " + tally.error + " failed"),
            entry.statusEl.firstChild);
        }
      }).catch(function () {
        counts.error++;
        setStatus(entry, "❌ Network error — re-running the batch is safe.", "error");
      }).then(next);
    }
    next();
  });
})();

// Admin: loop the R2 migration batch endpoint until no blob-only
// packages remain. Each request migrates a few packages server-side
// (PUT + verify), so progress survives even if this tab closes.
(function () {
  var form = document.getElementById("r2-migrate-form");
  if (!form) return;
  var btn = document.getElementById("r2-migrate-btn");
  var status = document.getElementById("r2-migration-status");
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    btn.disabled = true;
    var totals = { uploaded: 0, already_ok: 0, errors: 0, blocked: 0 };
    function step() {
      var body = new FormData(form);
      body.set("format", "json");
      fetch(form.action, { method: "POST", body: body,
                           headers: { "Accept": "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (s) {
          if (s.error) throw new Error(s.error);
          ["uploaded", "already_ok", "errors", "blocked"].forEach(
            function (k) { totals[k] += s[k] || 0; });
          status.textContent = "Package migration: " + s.keyed +
            " of " + s.total + " package(s) in R2 · " + s.remaining +
            " still blob-only. This run: " + totals.uploaded +
            " uploaded, " + totals.already_ok + " already in R2, " +
            totals.errors + " errors, " + totals.blocked + " blocked.";
          if (s.remaining > 0 && !s.errors && !s.blocked &&
              (s.uploaded + s.already_ok) > 0) {
            step();
          } else {
            btn.disabled = s.remaining === 0;
            btn.textContent = s.remaining === 0
              ? "All packages in R2 ✓" : "Migrate existing packages to R2";
          }
        })
        .catch(function (err) {
          status.textContent = "R2 migration stopped: " + err.message +
            " (already-migrated packages stay migrated; safe to retry.)";
          btn.disabled = false;
        });
    }
    step();
  });
})();
