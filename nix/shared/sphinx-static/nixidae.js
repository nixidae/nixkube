// A copy button on every code block. nixidae_sphinx.py adds this file.
//
// A block of shell commands copies only the commands: lines that start with
// "$ " lose the prompt, and the output lines between them stay behind.
"use strict";

function nixidaeCopyText(pre) {
  const lines = pre.innerText.replace(/\n$/, "").split("\n");
  const commands = lines.filter((line) => line.startsWith("$ "));
  if (commands.length === 0) return lines.join("\n");
  return commands.map((line) => line.slice(2)).join("\n");
}

// Internal and hidden options (nixidae_options.py) are hidden until asked
// for, and shown when a link points at one.
function nixidaeInternalOptions() {
  const root = document.documentElement;
  if (!document.querySelector(".nix-internal")) return;
  root.classList.add("nixidae-hide-internal");
  const count = document.querySelectorAll(".nix-internal").length;
  const buttons = [];
  const label = () => {
    const hidden = root.classList.contains("nixidae-hide-internal");
    for (const button of buttons) {
      button.textContent = hidden ? `Show ${count} internal options` : "Hide internal options";
    }
  };
  const reveal = () => {
    const target = location.hash && document.getElementById(decodeURIComponent(location.hash.slice(1)));
    if (target && target.closest(".nix-internal")) {
      root.classList.remove("nixidae-hide-internal");
      label();
      // After the options are laid out again: the browser's own jump came
      // while the target was hidden.
      requestAnimationFrame(() => target.scrollIntoView());
    }
  };
  for (const toggle of document.querySelectorAll(".nix-internal-toggle")) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "nixidae-internal-button";
    button.addEventListener("click", () => {
      root.classList.toggle("nixidae-hide-internal");
      label();
    });
    buttons.push(button);
    toggle.replaceChildren(button);
  }
  label();
  window.addEventListener("hashchange", reveal);
  reveal();
}

// The other projects' docs, in the sidebar. The list comes from the site at
// run time, so a docs build does not depend on it; without it, nothing shows.
async function nixidaeProjects() {
  const box = document.querySelector(".nixidae-projects");
  if (!box) return;
  let data;
  try {
    const response = await fetch("/projects.json");
    if (!response.ok) return;
    data = await response.json();
  } catch {
    return;
  }
  const current = location.pathname.split("/")[1];
  const list = box.querySelector(".nixidae-projects-list");
  for (const group of data.groups) {
    const title = document.createElement("p");
    title.className = "nixidae-projects-group";
    title.textContent = group.title;
    const items = document.createElement("ul");
    for (const project of group.projects) {
      const link = document.createElement("a");
      link.href = `/${project.name}/`;
      link.textContent = project.name;
      link.title = project.tagline;
      if (project.name === current) link.setAttribute("aria-current", "page");
      const item = document.createElement("li");
      item.append(link);
      items.append(item);
    }
    list.append(title, items);
  }
  box.hidden = false;
}

// A module page sits under its package in the sidebar, so the entry shows
// only its own name: `drv_parser`, not `pynixd_store.drv_parser`.
function nixidaeShortModuleNames() {
  for (const link of document.querySelectorAll(".sidebar-tree li li > a.reference")) {
    const parent = link.parentElement.parentElement.closest("li")?.querySelector(":scope > a.reference");
    // A parent comes first in document order, so its full name is in its title.
    const prefix = parent ? `${parent.title || parent.textContent}.` : "";
    if (prefix && link.textContent.startsWith(prefix)) {
      link.title = link.textContent;
      link.textContent = link.textContent.slice(prefix.length);
    }
  }
}

// The terminal recordings (nixidae_recording.py). Each starts when asked to.
function nixidaeRecordings() {
  for (const box of document.querySelectorAll(".nixidae-recording > [data-cast]")) {
    AsciinemaPlayer.create(box.dataset.cast, box, { poster: box.dataset.poster, controls: true });
  }
}

document.addEventListener("DOMContentLoaded", () => {
  nixidaeRecordings();
  nixidaeInternalOptions();
  nixidaeShortModuleNames();
  nixidaeProjects();
  for (const block of document.querySelectorAll("article div.highlight")) {
    const pre = block.querySelector("pre");
    if (!pre) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "nixidae-copy";
    button.textContent = "Copy";
    button.setAttribute("aria-label", "Copy the code");
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(nixidaeCopyText(pre));
        button.textContent = "Copied";
      } catch {
        button.textContent = "Failed";
      }
      setTimeout(() => { button.textContent = "Copy"; }, 1500);
    });
    block.classList.add("nixidae-copyable");
    block.appendChild(button);
  }
});
