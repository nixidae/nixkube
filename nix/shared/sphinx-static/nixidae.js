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

document.addEventListener("DOMContentLoaded", () => {
  nixidaeInternalOptions();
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
