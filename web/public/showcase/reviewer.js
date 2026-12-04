/* Classic script so the same controls work on file:// and in the local workbench. */
(function () {
  "use strict";

  function mount(root) {
    const events = new AbortController();
    const options = { signal: events.signal };
    const media = Array.from(root.querySelectorAll("audio,video"));
    const tabs = Array.from(root.querySelectorAll(".case-tabs a"));
    const panels = tabs.map(tab => root.querySelector(tab.hash));
    const tablist = root.querySelector(".case-tabs");
    const status = root.querySelector("#playback-status");
    let sequence = null;

    function endSequence(pause) {
      if (!sequence) return;
      const previous = sequence;
      sequence = null;
      previous.button.textContent = "Play both clips";
      previous.button.setAttribute("aria-pressed", "false");
      if (pause) previous.players.forEach(player => player.pause());
    }

    function select(index, { focus = false, updateUrl = false } = {}) {
      if (panels[index].hidden) {
        endSequence(true);
        panels.forEach(panel => panel.querySelectorAll("audio,video").forEach(player => player.pause()));
      }
      tabs.forEach((tab, i) => {
        tab.setAttribute("aria-selected", String(i === index));
        tab.tabIndex = i === index ? 0 : -1;
        panels[i].hidden = i !== index;
      });
      if (focus) tabs[index].focus({ preventScroll: true });
      // Keep the selected tab visible in its own scroller without moving the page.
      const tabBox = tabs[index].getBoundingClientRect();
      const listBox = tablist.getBoundingClientRect();
      if (tabBox.left < listBox.left) tablist.scrollLeft += tabBox.left - listBox.left;
      if (tabBox.right > listBox.right) tablist.scrollLeft += tabBox.right - listBox.right;
      if (updateUrl && location.hash !== tabs[index].hash) history.pushState(null, "", tabs[index].hash);
    }

    function followHash() {
      const index = tabs.findIndex(tab => tab.hash === location.hash);
      if (index !== -1) {
        select(index);
        panels[index].scrollIntoView({ block: "start" });
      } else if (location.hash) {
        const target = document.getElementById(location.hash.slice(1));
        if (root.contains(target) && target.tagName === "DETAILS") target.open = true;
      }
    }

    tablist.setAttribute("role", "tablist");
    tabs.forEach((tab, index) => {
      const panel = panels[index];
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-controls", panel.id);
      panel.setAttribute("role", "tabpanel");
      panel.setAttribute("aria-labelledby", tab.id);
      tab.addEventListener("click", event => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        select(index, { updateUrl: true });
      }, options);
      tab.addEventListener("keydown", event => {
        const next = {
          ArrowLeft: (index + tabs.length - 1) % tabs.length,
          ArrowRight: (index + 1) % tabs.length,
          Home: 0, End: tabs.length - 1,
        }[event.key];
        if (next === undefined) return;
        event.preventDefault();
        select(next, { focus: true, updateUrl: true });
      }, options);
    });
    select(0);
    followHash();
    window.addEventListener("hashchange", followHash, options);
    window.addEventListener("popstate", followHash, options);
    // Jump links to the currently selected case can still name a hidden panel
    // after Back, or have the same fragment without firing a new hashchange.
    root.addEventListener("click", event => {
      const link = event.target.closest("a[href^='#']");
      if (!link || tablist.contains(link) || event.defaultPrevented || event.ctrlKey || event.metaKey) return;
      const index = tabs.findIndex(tab => tab.hash === link.hash);
      if (index !== -1) select(index);
    }, options);

    function playNext(run) {
      const player = run.players[run.index];
      player.currentTime = 0;
      player.play().catch(() => {
        if (sequence === run) {
          endSequence(true);
          status.textContent = "The browser could not start the clip. Use the audio player to hear it.";
        }
      });
    }
    panels.forEach(panel => {
      const button = panel.querySelector(".sequence");
      if (!button) return;
      button.hidden = false;
      button.addEventListener("click", () => {
        if (sequence && sequence.button === button) {
          endSequence(true);
          return;
        }
        endSequence(true);
        const players = Array.from(panel.querySelectorAll("audio[data-sequence-clip]"));
        media.forEach(player => player.pause());
        sequence = { button, players, index: 0 };
        button.textContent = "Stop both clips";
        button.setAttribute("aria-pressed", "true");
        status.textContent = "";
        playNext(sequence);
      }, options);
    });
    media.forEach(player => {
      player.addEventListener("play", () => {
        if (player.paused) return;
        if (sequence && sequence.players[sequence.index] !== player) endSequence(true);
        media.forEach(other => { if (other !== player && !other.paused) other.pause(); });
      }, options);
      player.addEventListener("pause", () => {
        if (sequence && sequence.players[sequence.index] === player && player.paused && !player.ended) endSequence(false);
      }, options);
      player.addEventListener("ended", () => {
        if (!sequence || sequence.players[sequence.index] !== player) return;
        sequence.index += 1;
        if (sequence.index < sequence.players.length) playNext(sequence);
        else endSequence(false);
      }, options);
      player.addEventListener("error", () => {
        if (sequence && sequence.players[sequence.index] === player) {
          endSequence(true);
          status.textContent = "The audio could not be loaded.";
        }
      }, options);
    });
    return () => {
      events.abort();
      endSequence(true);
      media.forEach(player => player.pause());
    };
  }

  window.voiceBatteryReviewer = { mount };
  if (document.currentScript && document.currentScript.hasAttribute("data-file-view")) {
    const root = document.querySelector("[data-reviewer]");
    if (root) mount(root);
  }
})();
