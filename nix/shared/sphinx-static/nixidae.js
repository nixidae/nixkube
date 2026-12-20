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

document.addEventListener("DOMContentLoaded", () => {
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
