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
