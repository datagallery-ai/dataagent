---
search:
  exclude: true
---

# Python SDK 调用 · 接口清单

[Python SDK 调用 · 接口清单](1.2-python-sdk.md#api-reference) · [Python 扩展接口](2.2.1-python-extension-api.md#extension-api) · [人工交互](2.2.2-python-hitl-api.md#hitl-api) · [Python 宿主与原生图接口](1.2.1-python-host-api.md#host-api) · [A2A Python 客户端](1.4-a2a-integration.md#python-client)

<script>
{
  const links = document.currentScript.previousElementSibling;
  const section = location.hash.slice(1);
  let page = "api-reference";
  if (/^(extension-api|agent-context|extension-models-and-services|semantic-client|sql-apis|_[1-4]|construction-and-ownership|methods-and-routes|parameter-conventions|scenario-views)$/.test(section)) page = "extension-api";
  if (section.startsWith("hitl-")) page = "hitl-api";
  if (/^(host-|lowlevel-api|a2a-server-api|explicit-hitl-assembly)/.test(section)) page = "host-api";
  if (section === "a2a-api") page = "python-client";
  const target = new URL(links.querySelector('a[href$="#' + page + '"]').href);
  target.search = location.search;
  const aliases = {
    "python-api": "api-reference",
    "public-sdk": "api-reference",
    "launch-options": "prepare-runtime-options-none",
    "prepare-runtime": "prepare-runtime-options-none",
    "create-agent": "create-agent-runtime",
    "agent": "continue-conversation",
    "sdk-errors": "exceptions",
    "a2a-api": "python-client",
  };
  target.hash = Object.hasOwn(aliases, section) ? aliases[section] : location.hash || target.hash;
  location.replace(target);
}
</script>
