(() => {
  const script = document.currentScript;
  const siteBasePath = script?.src ? new URL("../../", script.src).pathname : "/";

  const trimSlashes = (value) => value.replace(/^\/+|\/+$/g, "");
  const withTrailingSlash = (value) => value.endsWith("/") ? value : `${value}/`;
  const normalizePagePath = (pathname) => {
    const decoded = decodeURI(pathname)
      .replace(/\/index\.html$/, "/")
      .replace(/\.html$/, "/");
    return withTrailingSlash(decoded);
  };
  const sitePath = (relativePath) => {
    const clean = trimSlashes(relativePath);
    return `${siteBasePath}${clean ? `${clean}/` : ""}`.replace(/\/{2,}/g, "/");
  };
  const currentRelativePath = () => {
    const pathname = normalizePagePath(window.location.pathname);
    return pathname.startsWith(siteBasePath)
      ? trimSlashes(pathname.slice(siteBasePath.length))
      : trimSlashes(pathname);
  };
  const localeFromPath = (path) => {
    if (path === "zh" || path.startsWith("zh/")) {
      return "zh";
    }
    if (!path || path === "en" || path.startsWith("en/")) {
      return "en";
    }
    return null;
  };
  const currentLocale = (path) => {
    const pageLocale = localeFromPath(path);
    const selectedLocale = new URLSearchParams(window.location.search).get("lang");
    const explicitLocale = pageLocale ?? (["en", "zh"].includes(selectedLocale) ? selectedLocale : null);
    const preferenceKey = `${siteBasePath}docs-navigation-language`;
    try {
      if (explicitLocale) {
        window.sessionStorage.setItem(preferenceKey, explicitLocale);
        return explicitLocale;
      }
      return window.sessionStorage.getItem(preferenceKey) === "zh" ? "zh" : "en";
    } catch {
      return explicitLocale ?? "en";
    }
  };
  const sharedDeveloperRelative = (path) => path === "development" ? ""
      : path.startsWith("development/") ? path.slice("development/".length)
      : path.startsWith("architecture/") || path === "reference/rest-api" ? path
      : null;
  const chineseDeveloperPath = (relative) => /^(architecture|reference)\//.test(relative)
    ? relative : `development/${relative}`;
  const languageTarget = (current, language) => {
    const sharedDeveloper = sharedDeveloperRelative(current);
    if (sharedDeveloper !== null && language === "en") {
      return sitePath(`en/development/${sharedDeveloper}`) + window.location.hash;
    }
    if ((current === "en/development" || current.startsWith("en/development/")) && language === "zh") {
      const relative = current.slice("en/development".length).replace(/^\//, "");
      return sitePath(chineseDeveloperPath(relative));
    }
    if (!localeFromPath(current)) {
      const target = new URL(window.location.href);
      target.pathname = sitePath(current);
      target.searchParams.set("lang", language);
      return `${target.pathname}${target.search}${target.hash}`;
    }

    if (language === "en") {
      if (!current || current === "zh/home") {
        return sitePath("");
      }
      if (current === "zh") {
        return sitePath("en");
      }
      if (current.startsWith("zh/")) {
        return sitePath(`en/${current.slice(3)}`);
      }
      return sitePath(current);
    }

    if (language === "zh") {
      if (!current) {
        return sitePath("zh/home");
      }
      if (current === "en") {
        return sitePath("zh");
      }
      if (current.startsWith("en/")) {
        return sitePath(`zh/${current.slice(3)}`);
      }
      return sitePath(current);
    }

    return sitePath("");
  };
  const siteRelativeFromHref = (href) => {
    if (!href || href.startsWith("#")) {
      return null;
    }
    const url = new URL(href, window.location.href);
    if (url.origin !== window.location.origin) {
      return null;
    }
    const pathname = normalizePagePath(url.pathname);
    if (!pathname.startsWith(siteBasePath)) {
      return null;
    }
    return trimSlashes(pathname.slice(siteBasePath.length));
  };
  const localePath = (relativePath, locale) => {
    if (locale === "en") {
      const shared = sharedDeveloperRelative(relativePath);
      if (shared !== null) return `en/development/${shared}`;
    }
    if (locale === "zh" && (relativePath === "en/development" || relativePath.startsWith("en/development/"))) {
      return chineseDeveloperPath(relativePath.slice("en/development".length).replace(/^\//, ""));
    }
    if (locale === "zh") {
      if (!relativePath) {
        return "zh/home";
      }
      if (relativePath === "en") {
        return "zh";
      }
      if (relativePath.startsWith("en/")) {
        return `zh/${relativePath.slice(3)}`;
      }
      return relativePath;
    }
    if (relativePath === "zh/home") {
      return "";
    }
    if (relativePath === "zh") {
      return "en";
    }
    if (relativePath.startsWith("zh/")) {
      return `en/${relativePath.slice(3)}`;
    }
    return relativePath;
  };
  const zhTextByEnglish = new Map([
    ["Use and Integration", "使用与集成"],
    ["Quick start", "快速开始"],
    ["SQLite tutorial", "SQLite 分析教程"],
    ["Scenario examples", "场景案例"],
    ["Scenario overview", "选择案例并准备示例数据"],
    ["Dedicated NL2SQL queries", "用自然语言查订单并导出 CSV"],
    ["Parent and subagent analysis", "比较各地区销售额并生成报告"],
    ["Deploy and configure", "部署与配置"],
    ["Install and start", "安装与启动"],
    ["Choose an installation path", "选择安装方式"],
    ["Configure capabilities", "配置与能力接入"],
    ["Configuration essentials", "配置模型并验证首次调用"],
    ["Configuration loading and merging", "配置加载顺序与覆盖规则"],
    ["Install and use Skills", "Skill 安装与使用"],
    ["Install and enable plugins", "插件安装、启用与配置"],
    ["Built-in plugin parameters", "内置插件与参数"],
    ["Write plugins", "编写插件"],
    ["Write Skills", "编写 Skill"],
    ["Develop tools", "编写可供 Agent 调用的工具"],
    ["Write Hooks", "编写 Hook"],
    ["Develop subagents", "开发子代理"],
    ["Implement human interaction", "实现人工交互与恢复"],
    ["de-agent policy example", "示例：为 de-agent 的 SQL 任务加入人工复核"],
    ["HTTP and AG-UI integration", "用 HTTP 发起对话并接收 AG-UI 事件"],
    ["HTTP and protocol adapters", "HTTP 与协议适配"],
    ["Developer guide", "开发者导读：从扩展到源码"],
    ["de-agent SQL delivery", "根据元数据生成建表与加列 SQL"],
    ["Source deployment", "源码部署"],
    ["Choose a source deployment path", "选择部署方式"],
    ["Managed Linux deployment", "Linux 一键部署"],
    ["Manual source deployment", "手动源码部署"],
    ["Package deployment", "独立包部署"],
    ["Custom mirrors", "自定义下载源部署"],
    ["Operations", "运维与排障"],
    ["Home files", "查找 Home 目录与运行文件"],
    ["Logs and diagnostics", "查看日志并定位请求"],
    ["Session records and SQLite", "用 SQLite 检查会话记录"],
    ["Troubleshooting", "故障排查"],
    ["Trace export", "执行轨迹导出"],
    ["Trace evaluation", "执行轨迹评测"],
    ["Trace files and evaluation", "用执行轨迹对接评测框架"],
    ["OTLP live export", "实时导出执行轨迹"],
    ["Work with DataAgent", "日常使用"],
    ["Web workbench", "通过 Web 使用 DataAgent"],
    ["TUI", "通过 TUI终端使用 DataAgent"],
    ["Data inputs", "选择数据来源"],
    ["Sessions and outputs", "查找会话产物与恢复会话"],
    ["Integrate and extend", "集成与扩展"],
    ["Application integration", "应用接入"],
    ["Service integration", "服务接入"],
    ["Basic configuration", "基础配置"],
    ["Optional service configuration", "可选服务配置"],
    ["Extension development", "扩展开发"],
    ["Human interaction", "人工交互（HITL）"],
    ["Interaction and recovery", "接入与恢复"],
    ["de-agent feedback example", "de-agent 场景"],
    ["SemanticLayer integration", "连接语义层服务"],
    ["API and configuration reference", "API 与配置参考"],
    ["Protocol reference", "协议参考"],
    ["Plugin and extension configuration", "插件与扩展配置参考"],
    ["Choose an integration path", "选择接入方式"],
    ["Use the Python SDK", "用 Python SDK 调用 Agent"],
    ["Extension guides", "扩展指南"],
    ["Choose an extension", "选择扩展开发方式"],
    ["Skills", "Skill"],
    ["Tools", "工具"],
    ["Hooks", "Hook"],
    ["Subagents", "子代理"],
    ["Semantic service", "语义层服务"],
    ["Human feedback", "人工交互"],
    ["de-agent human feedback", "de-agent 人工交互"],
    ["Plugins", "插件"],
    ["MCP integration", "连接 MCP 服务"],
    ["Reference", "参考手册"],
    ["Configuration", "配置"],
    ["Configuration fields", "配置字段速查"],
    ["CLI and environment", "命令与环境变量"],
    ["AG-UI integration", "AG-UI 接入"],
    ["A2A integration", "用 A2A 连接 Agent 并管理任务"],
    ["A2A protocol", "A2A 参考"],
    ["Extension schema", "扩展声明"],
    ["MCP configuration", "MCP 配置参考"],
    ["Overview", "了解 DataAgent"],
    ["Product overview", "产品概览"],
    ["Capabilities", "支持的能力与启用条件"],
    ["Architecture overview", "客户端、服务与数据如何连接"],
    ["Security", "安全说明"],
    ["Community", "社区"],
    ["Submit a scenario", "提交案例"],
    ["Developer Docs", "开发者文档"],
    ["Development setup", "开发环境"],
    ["Testing", "测试"],
    ["Architecture", "架构"],
    ["Bootstrap", "服务启动流程"],
    ["Execution", "一轮任务如何执行"],
    ["Context management", "上下文与提示"],
    ["Extension lifecycle", "扩展生命周期"],
    ["Home layout", "路径解析与会话绑定"],
    ["State and storage", "状态与存储"],
    ["Observability", "可观测性"],
    ["Execution traces", "执行轨迹与 OTLP 文件格式"],
    ["Security boundaries", "安全边界实现"],
    ["HTTP implementation", "HTTP 实现"],
    ["HTTP implementation and testing", "HTTP 实现与测试"],
    ["Core maintenance", "Core 维护"],
    ["Build and release", "构建与发布"],
    ["Legacy migration", "从 main_legacy 迁移配置与任务"],
    ["Getting started", "入门指南"],
    ["Ask your first question", "完成第一次提问"],
    ["Documentation guide", "文档快速入口"],
    ["About DataAgent", "了解 DataAgent"],
    ["Installation and deployment", "安装部署"],
    ["Configuration and startup", "配置启动"],
    ["Data analysis and examples", "数据分析与案例"],
    ["Connect data and services", "连接数据与服务"],
    ["Install Skills and plugins", "安装 Skill 与插件"],
    ["End-to-end examples", "完整案例"],
    ["System administration and operations", "系统管理与运维"],
    ["Command and configuration reference", "命令与配置参考"],
    ["Runtime directories, sessions and migration", "运行目录、会话与迁移"],
    ["Troubleshooting and execution traces", "故障排查与执行轨迹"],
    ["Application integration and extension development", "应用接入与扩展开发"],
    ["Integrate DataAgent", "接入DataAgent"],
    ["Choose an integration method", "选择调用方式：Python、HTTP 或 A2A"],
    ["API and protocol reference", "API 与协议参考"],
    ["Python API", "Python SDK"],
    ["Python SDK", "Python SDK"],
    ["REST API", "REST API 参考"],
    ["Contributing to DataAgent", "参与DataAgent项目开发"],
    ["Development, testing and releases", "开发、测试与发布"],
    ["Source architecture", "源码架构"],
    ["Source architecture overview", "源码架构总览"],
    ["Context compression", "上下文压缩机制"],
    ["Community and contributions", "社区与贡献"],
    ["Contact and contribute", "联系、反馈与参与贡献"]
  ]);
  const replaceOwnText = (element, value) => {
    for (const node of element.childNodes) {
      if (node.nodeType === Node.TEXT_NODE && node.textContent.trim()) {
        const prefix = node.textContent.match(/^\s*/)?.[0] ?? "";
        const suffix = node.textContent.match(/\s*$/)?.[0] ?? "";
        node.textContent = `${prefix}${value}${suffix}`;
        return;
      }
    }
    if (element.children.length === 0) {
      element.textContent = value;
    }
  };
  const localizeNavigationText = (element, locale) => {
    if (locale !== "zh") {
      return;
    }
    const normalizedText = element.textContent.trim().replace(/\s+/g, " ");
    const translated = zhTextByEnglish.get(normalizedText);
    if (translated) {
      replaceOwnText(element, translated);
    }
  };
  const rewriteInternalNavigationLinks = (locale) => {
    for (const link of document.querySelectorAll(".md-tabs__link, .md-nav--primary a.md-nav__link, .md-footer a")) {
      const relativePath = siteRelativeFromHref(link.getAttribute("href"));
      if (relativePath === null) {
        continue;
      }
      link.setAttribute("href", sitePath(localePath(relativePath, locale)));
    }
  };
  const normalizeNavigationSections = () => {
    for (const item of document.querySelectorAll(".md-nav--primary .md-nav__item--nested")) {
      if (item.querySelector(":scope > .md-nav")) {
        item.classList.add("md-nav__item--section");
      }
    }
  };
  const markActiveNavigationLinks = () => {
    const currentPath = normalizePagePath(window.location.pathname);
    for (const link of document.querySelectorAll(".md-tabs__link, .md-nav--primary a.md-nav__link")) {
      const url = new URL(link.getAttribute("href"), window.location.href);
      const targetPath = normalizePagePath(url.pathname);
      if (targetPath !== currentPath) {
        continue;
      }
      link.classList.add("md-nav__link--active");
      link.closest(".md-nav__item")?.classList.add("md-nav__item--active");
      link.closest(".md-tabs__item")?.classList.add("md-tabs__item--active");
      let ancestor = link.closest(".md-nav__item");
      while (ancestor) {
        ancestor.classList.add("md-nav__item--active");
        const toggle = ancestor.querySelector(":scope > .md-nav__toggle");
        const nav = ancestor.querySelector(":scope > .md-nav");
        if (toggle instanceof HTMLInputElement) {
          toggle.checked = true;
        }
        nav?.setAttribute("aria-expanded", "true");
        const parent = ancestor.parentElement?.closest(".md-nav__item");
        if (!parent) {
          const firstPage = ancestor.querySelector("a.md-nav__link");
          for (const tab of document.querySelectorAll(".md-tabs__link")) {
            if (firstPage && tab.href === firstPage.href) {
              tab.closest(".md-tabs__item").classList.add("md-tabs__item--active");
              tab.setAttribute("aria-current", "true");
            }
          }
        }
        ancestor = parent;
      }
    }
  };
  const applyLocalizedNavigation = (locale) => {
    rewriteInternalNavigationLinks(locale);
    normalizeNavigationSections();
    for (const element of document.querySelectorAll(
      ".md-tabs__link, .md-tabs .md-ellipsis, .md-nav--primary .md-nav__link, .md-nav--primary .md-nav__title, .md-nav--primary .md-ellipsis, .md-footer .md-ellipsis"
    )) {
      localizeNavigationText(element, locale);
    }
    markActiveNavigationLinks();
  };
  const applyLanguageTargets = (path) => {
    for (const link of document.querySelectorAll('a[hreflang="en"], a[hreflang="zh"]')) {
      const language = link.getAttribute("hreflang");
      link.setAttribute("href", languageTarget(path, language));
    }
  };
  const applyPageUi = () => {
    const path = currentRelativePath();
    applyLanguageTargets(path);
    applyLocalizedNavigation(currentLocale(path));
  };

  if (window.document$?.subscribe) {
    window.document$.subscribe(applyPageUi);
  } else {
    document.addEventListener("DOMContentLoaded", applyPageUi);
    applyPageUi();
  }
})();
