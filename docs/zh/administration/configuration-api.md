---
search:
  exclude: true
---

# 配置速查

首次配置模型和修改已有实例都从[配置操作](../getting-started/4.1-configuration.md)开始。

<a name="files-to-edit"></a>

## 要改的文件

见[选择配置文件](../getting-started/4.1-configuration.md#files-to-edit)。

## 最少的模型

见[首次配置模型](../getting-started/4.1-configuration.md#minimum-model)。

## 只读目录

见[配置数据输入](../data-analysis/1.1-data-sources.md#read-only-workspaces)。

## 更多配置

查阅[配置字段](1.2-configuration-fields.md)和[命令与环境变量](1.1-cli-and-environment.md)。

<script>
{
  const article = document.currentScript.closest("article");
  const section = decodeURIComponent(location.hash.slice(1));
  const anchors = {
    "files-to-edit": "files-to-edit",
    "最少的模型": "minimum-model",
    "_2": "minimum-model",
    "只读目录": "read-only-workspaces",
    "_3": "read-only-workspaces",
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
