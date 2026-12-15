---
search:
  exclude: true
---

# 调用方式总览

[调用方式总览](1.1-integration-overview.md)

<script>
(() => {
  const link = document.currentScript.previousElementSibling.querySelector("a");
  const target = new URL(link.href);
  target.search = location.search;
  target.hash = location.hash;
  location.replace(target);
})();
</script>
