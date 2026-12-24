// Иконки окон в одном стиле: контур 1.7 px, скруглённые концы, сетка 24×24.
"use strict";

window.ICONS = (() => {
  const svg = (body, filled = false) =>
    `<svg viewBox="0 0 24 24" aria-hidden="true" class="${filled ? "filled" : ""}">${body}</svg>`;
  return {
    pause: svg('<rect x="6.5" y="5" width="3.8" height="14" rx="1.3"/><rect x="13.7" y="5" width="3.8" height="14" rx="1.3"/>', true),
    play: svg('<path d="M8 5.6v12.8c0 .8.9 1.3 1.6.9l10-6.4c.6-.4.6-1.4 0-1.8l-10-6.4C8.9 4.3 8 4.8 8 5.6z"/>', true),
    book: svg('<path d="M4 5.5C4 4.7 4.7 4 5.5 4H10c1.1 0 2 .9 2 2v13c0-.8-.7-1.5-1.5-1.5h-5C4.7 17.5 4 16.8 4 16z"/><path d="M20 5.5c0-.8-.7-1.5-1.5-1.5H14c-1.1 0-2 .9-2 2v13c0-.8.7-1.5 1.5-1.5h5c.8 0 1.5-.7 1.5-1.5z"/>'),
    sliders: svg('<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>'),
    gear: svg('<path d="M10.3 3.6a1.8 1.8 0 0 1 3.4 0l.3.9a1.8 1.8 0 0 0 2.5 1l.8-.4a1.8 1.8 0 0 1 2.4 2.4l-.4.8a1.8 1.8 0 0 0 1 2.5l.9.3a1.8 1.8 0 0 1 0 3.4l-.9.3a1.8 1.8 0 0 0-1 2.5l.4.8a1.8 1.8 0 0 1-2.4 2.4l-.8-.4a1.8 1.8 0 0 0-2.5 1l-.3.9a1.8 1.8 0 0 1-3.4 0l-.3-.9a1.8 1.8 0 0 0-2.5-1l-.8.4a1.8 1.8 0 0 1-2.4-2.4l.4-.8a1.8 1.8 0 0 0-1-2.5l-.9-.3a1.8 1.8 0 0 1 0-3.4l.9-.3a1.8 1.8 0 0 0 1-2.5l-.4-.8a1.8 1.8 0 0 1 2.4-2.4l.8.4a1.8 1.8 0 0 0 2.5-1z"/><circle cx="12" cy="12" r="3"/>'),
    autoreply: svg('<path d="M5 6.5C5 5.7 5.7 5 6.5 5h11c.8 0 1.5.7 1.5 1.5v8c0 .8-.7 1.5-1.5 1.5H10l-4 3v-3h.5c-.8 0-1.5-.7-1.5-1.5z"/><path d="M12.8 7.3 10.3 11h3.4l-2.5 3.7"/>'),
    close: svg('<path d="M7 7l10 10M17 7L7 17"/>'),
    copy: svg('<rect x="8.5" y="8.5" width="11" height="11" rx="2.2"/><path d="M15.5 8.5V6.2c0-1-.8-1.7-1.7-1.7H6.2c-1 0-1.7.8-1.7 1.7v7.6c0 1 .8 1.7 1.7 1.7h2.3"/>'),
    check: svg('<path d="M5 12.5l4.5 4.5L19 7.5"/>'),
    reopen: svg('<path d="M8.5 5 4.5 9l4 4"/><path d="M4.5 9h9.5a5.5 5.5 0 0 1 0 11H9"/>'),
    chevron: svg('<path d="M9.5 6l6 6-6 6"/>'),
    reask: svg('<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3"/><path d="M19.5 4.5v4h-4"/>'),
    move: svg('<path d="M12 3v18M3 12h18"/><path d="M9 6l3-3 3 3M9 18l3 3 3-3M6 9l-3 3 3 3M18 9l3 3-3 3"/>'),
    glass: svg('<path d="M4 20l1.2-4.2L15.6 5.4a2 2 0 0 1 2.8 0l.2.2a2 2 0 0 1 0 2.8L8.2 18.8z"/><path d="M13.5 7.5l3 3"/><circle cx="19" cy="19" r="1.4" class="dot"/>'),
    rec: svg('<circle cx="12" cy="12" r="7.5"/><circle cx="12" cy="12" r="3.6" class="dot"/>'),
    lines: svg('<path d="M5 7h14M5 12h14M5 17h9"/>'),
    history: svg('<path d="M4.5 12a7.5 7.5 0 1 0 2.2-5.3"/><path d="M4.5 4.5v3.8h3.8"/><path d="M12 8.2V12l2.6 1.6"/>'),
    chat: svg('<path d="M5 6.5C5 5.7 5.7 5 6.5 5h11c.8 0 1.5.7 1.5 1.5v8c0 .8-.7 1.5-1.5 1.5H10l-4 3v-3h0.5c-.8 0-1.5-.7-1.5-1.5z"/>'),
    upload: svg('<path d="M12 15.5V4.5"/><path d="M7.5 9 12 4.5 16.5 9"/><path d="M5 15.5v2.3c0 .9.8 1.7 1.7 1.7h10.6c.9 0 1.7-.8 1.7-1.7v-2.3"/>'),
    sparkle: svg('<path d="M12 3.5l1.9 5.1 5.1 1.9-5.1 1.9L12 17.5l-1.9-5.1L5 10.5l5.1-1.9z"/>'),
  };
})();

// <span data-icon="copy"></span> → иконка; вызывается и для разметки, добавленной позже
window.applyIcons = (root = document) => {
  for (const el of root.querySelectorAll("[data-icon]")) el.innerHTML = window.ICONS[el.dataset.icon] || "";
};
window.applyIcons();
