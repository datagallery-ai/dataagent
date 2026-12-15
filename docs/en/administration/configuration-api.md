---
search:
  exclude: true
---

# Configuration quick reference

Start with the [configuration guide](../getting-started/4.1-configuration.md) to configure the first model or change an existing instance.

<a name="files-to-edit"></a>

## Files to edit

See [Select the configuration files](../getting-started/4.1-configuration.md#files-to-edit).

## Minimum model

See [Configure the first model](../getting-started/4.1-configuration.md#minimum-model).

## Read-only directories

See [Configure data inputs](../data-analysis/1.1-data-sources.md#read-only-workspaces).

## More configuration topics

See the [configuration fields](1.2-configuration-fields.md) and the [CLI and environment reference](1.1-cli-and-environment.md).

<script>
{
  const article = document.currentScript.closest("article");
  const section = decodeURIComponent(location.hash.slice(1));
  const anchors = {
    "files-to-edit": "files-to-edit",
    "minimum-model": "minimum-model",
    "read-only-directories": "read-only-workspaces",
  };
  const anchor = Object.hasOwn(anchors, section) ? anchors[section] : null;
  const link = anchor ? article.querySelector('p a[href$="#' + anchor + '"]') : null;
  const more = ["更多配置", "_4", "more-configuration-topics"].includes(section);
  const fallback = more ? article.querySelector("p:last-of-type a[href]") : article.querySelector("p a[href]");
  const target = new URL((link || fallback).href);
  target.search = location.search;
  location.replace(target);
}
</script>
