---
search:
  exclude: true
---

# TUI

See the [TUI guide](4.3-tui.md) for startup, connecting a backend, shortcuts, session resume, and terminal troubleshooting.

<script>
{
  const link = document.currentScript.previousElementSibling.querySelector("a[href]");
  const target = new URL(link.href);
  target.search = location.search;
  if (location.hash !== "#tui") target.hash = location.hash || target.hash;
  location.replace(target);
}
</script>
