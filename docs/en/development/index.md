---
search:
  exclude: true
---

# Developer documentation

[Developer documentation](1.1-developer-guide.md)

<script>
(() => {
  const base = new URL(location.href);
  base.pathname = base.pathname.replace(/(?:\/index\.html|\/)?$/, "/");
  const link = document.currentScript.previousElementSibling.querySelector("a");
  const target = new URL(link.getAttribute("href"), base);
  target.search = location.search;
  if (location.hash !== "#developer-documentation") target.hash = location.hash;
  location.replace(target);
})();
</script>
