// Выступ над панелью: за него её перетаскивают. Само окно двигает главный процесс — он знает, где мышь.
"use strict";

const handle = document.getElementById("handle");
const send = (phase) => window.overlay.send("status-action", { action: "drag", phase });
let held = false;

handle.addEventListener("pointerdown", (event) => {
  if (event.button !== 0) return;
  held = true;
  handle.setPointerCapture(event.pointerId);
  handle.classList.add("held");
  send("start");
});
handle.addEventListener("pointermove", () => { if (held) send("move"); });
const release = () => {
  if (!held) return;
  held = false;
  handle.classList.remove("held");
  send("end");
};
handle.addEventListener("pointerup", release);
handle.addEventListener("pointercancel", release);
handle.addEventListener("lostpointercapture", release);

window.overlay.onMessage((message) => { if (message.type === "handle") handle.title = message.title || ""; });
