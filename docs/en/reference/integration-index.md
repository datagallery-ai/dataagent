---
search:
  exclude: true
---

# Application integration

[Application integration](1.1-integration-overview.md)

<script>
(() => {
  const base = new URL(location.href);
  base.pathname = base.pathname.replace(/(?:\/index\.html|\/)?$/, "/");
  const link = document.currentScript.previousElementSibling.querySelector("a");
  const target = new URL(link.getAttribute("href"), base);
  target.search = location.search;
  target.hash = location.hash;
  location.replace(target);
})();
</script>
