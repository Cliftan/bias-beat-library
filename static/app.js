// Song previews: one shared <audio> element, so only one preview plays
// at a time. Like osu!, a preview starts ~25% into the track (usually
// the chorus) and stops after 30 seconds; short tracks play in full.
(function () {
  var buttons = document.querySelectorAll(".preview-btn[data-preview]");
  if (!buttons.length) return;
  var audio = new Audio();
  audio.preload = "metadata";
  var current = null;      // button owning the loaded preview
  var startAt = 0, stopAt = Infinity, loadToken = 0;

  function render(btn, playing) {
    btn.classList.toggle("playing", playing);
    btn.setAttribute("aria-pressed", playing ? "true" : "false");
    btn.setAttribute("aria-label",
      (playing ? "Pause" : "Play") + " preview of " + (btn.dataset.title || "this beatmap"));
    btn.querySelector(".preview-icon").textContent = playing ? "⏸" : "▶";
    btn.querySelector(".preview-label").textContent = playing ? "Pause" : "Preview";
  }
  function reset(btn) {
    render(btn, false);
    btn.querySelector(".preview-progress span").style.width = "0";
  }
  function stopCurrent() {
    loadToken++;
    audio.pause();
    if (current) reset(current);
    current = null;
  }

  audio.addEventListener("timeupdate", function () {
    if (!current) return;
    if (audio.currentTime >= stopAt) { stopCurrent(); return; }
    var span = Math.max(1, Math.min(stopAt, audio.duration || stopAt) - startAt);
    var pct = Math.min(100, Math.max(0, (audio.currentTime - startAt) / span * 100));
    current.querySelector(".preview-progress span").style.width = pct + "%";
  });
  audio.addEventListener("ended", stopCurrent);
  audio.addEventListener("error", stopCurrent);
  window.addEventListener("pagehide", function () { audio.pause(); });

  buttons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (current === btn && !audio.paused) {          // pause
        audio.pause();
        render(btn, false);
        return;
      }
      if (current === btn && audio.src) {              // resume
        audio.play();
        render(btn, true);
        return;
      }
      stopCurrent();                                   // start fresh
      current = btn;
      var token = ++loadToken;
      startAt = 0; stopAt = Infinity;
      audio.src = btn.dataset.preview;
      render(btn, true);
      audio.addEventListener("loadedmetadata", function seek() {
        audio.removeEventListener("loadedmetadata", seek);
        if (token !== loadToken) return;
        if (isFinite(audio.duration) && audio.duration > 35) {
          startAt = audio.duration * 0.25;
          stopAt = Math.min(audio.duration, startAt + 30);
          audio.currentTime = startAt;
        }
      });
      var p = audio.play();
      if (p && p.catch) p.catch(function () { if (token === loadToken) stopCurrent(); });
    });
  });
})();

// Drag-over styling for the upload dropzone; everything else is server-rendered.
document.querySelectorAll(".dropzone").forEach(function (zone) {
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
