---
search:
  exclude: true
---

# Python 接口

[调用方式总览](1.1-integration-overview.md#integration-guide) · [Python 扩展接口](2.2.1-python-extension-api.md#extension-api) · [人工交互](2.2.2-python-hitl-api.md#hitl-api) · [Python 宿主与原生图接口](1.2.1-python-host-api.md#host-api) · [A2A 调用](1.4-a2a-integration.md#python-client)

<script>
{
  const links = document.currentScript.previousElementSibling;
  const section = location.hash.slice(1);
  let page = "integration-guide";
  if (/^(extension-api|agent-context|extension-models-and-services|semantic-client|sql-apis|_[1-4]|construction-and-ownership|methods-and-routes|parameter-conventions|scenario-views)$/.test(section)) page = "extension-api";
  if (section.startsWith("hitl-")) page = "hitl-api";
  if (/^(host-|lowlevel-api|a2a-server-api|explicit-hitl-assembly)/.test(section)) page = "host-api";
  if (section === "a2a-api") page = "python-client";
  const target = new URL(links.querySelector('a[href$="#' + page + '"]').href);
  target.search = location.search;
  if (page !== "integration-guide" && page !== "python-client") target.hash = location.hash;
  location.replace(target);
}
</script>
