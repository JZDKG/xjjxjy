(() => {
  "use strict";

  const state = { tokenVersion: 0 };

  function targetFor(trigger) {
    const spec = trigger.getAttribute("hx-target");
    if (!spec) return trigger;
    if (spec.startsWith("closest ")) return trigger.closest(spec.slice(8)) || trigger;
    return document.querySelector(spec) || trigger;
  }

  function formDataFor(trigger) {
    const include = trigger.getAttribute("hx-include");
    const form = include
      ? document.querySelector(include)
      : trigger.matches("form")
        ? trigger
        : trigger.closest("form");
    const data = new URLSearchParams(form ? new FormData(form) : undefined);
    const rawValues = trigger.getAttribute("hx-vals");
    if (rawValues) {
      try {
        Object.entries(JSON.parse(rawValues)).forEach(([key, value]) => data.set(key, value));
      } catch (error) {
        console.warn("Invalid hx-vals", error);
      }
    }
    return data;
  }

  function updateTokens(response) {
    const version = Number(response.headers.get("X-CourseBot-Token-Version") || 0);
    if (!version || version <= state.tokenVersion) return;
    const access = response.headers.get("X-CourseBot-Access-Token");
    const refresh = response.headers.get("X-CourseBot-Refresh-Token");
    const accessInput = document.querySelector("#access-token-input");
    const refreshInput = document.querySelector("#refresh-token-input");
    if (access && accessInput) accessInput.value = access;
    if (refresh && refreshInput) refreshInput.value = refresh;
    state.tokenVersion = version;
  }

  async function request(trigger) {
    const postUrl = trigger.getAttribute("hx-post");
    const getUrl = trigger.getAttribute("hx-get");
    if (!postUrl && !getUrl) return;
    const target = targetFor(trigger);
    const indicator = trigger.getAttribute("hx-indicator");
    const indicatorElement = indicator ? document.querySelector(indicator) : null;
    const url = new URL(postUrl || getUrl, window.location.origin);
    if (url.pathname === "/api/course/progress") {
      url.searchParams.set("token_version", String(state.tokenVersion));
    }
    trigger.classList.add("htmx-request");
    if (indicatorElement) indicatorElement.classList.add("htmx-request");
    try {
      const options = { method: postUrl ? "POST" : "GET", credentials: "same-origin" };
      if (postUrl) {
        options.headers = { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" };
        options.body = formDataFor(trigger).toString();
      }
      const response = await fetch(url, options);
      updateTokens(response);
      target.innerHTML = await response.text();
      bindTriggers(target);
    } catch (error) {
      target.innerHTML = `<p class="text-red-600">本地请求失败：${String(error.message || error)}</p>`;
    } finally {
      trigger.classList.remove("htmx-request");
      if (indicatorElement) indicatorElement.classList.remove("htmx-request");
    }
  }

  function bindPolling(element) {
    if (element.dataset.coursebotPolling) return;
    const trigger = element.getAttribute("hx-trigger") || "";
    if (!trigger) return;
    element.dataset.coursebotPolling = "1";
    if (trigger.includes("load")) queueMicrotask(() => request(element));
    const every = trigger.match(/every\s+(\d+(?:\.\d+)?)\s*(ms|s)/i);
    if (every) {
      const milliseconds = Number(every[1]) * (every[2].toLowerCase() === "s" ? 1000 : 1);
      const timer = window.setInterval(() => {
        if (!element.isConnected) return window.clearInterval(timer);
        request(element);
      }, milliseconds);
    }
  }

  function bindTriggers(root = document) {
    if (root.matches && root.matches("[hx-trigger]")) bindPolling(root);
    root.querySelectorAll?.("[hx-trigger]").forEach(bindPolling);
  }

  function postLifecycle(path, values) {
    const body = new URLSearchParams(values).toString();
    return fetch(path, {
      method: "POST",
      keepalive: true,
      credentials: "same-origin",
      headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
      body,
    }).catch(() => undefined);
  }

  function activeTaskId() {
    return document.querySelector("[data-course-task-id]")?.dataset.courseTaskId;
  }

  document.addEventListener("submit", (event) => {
    const form = event.target.closest("form[hx-post]");
    if (!form) return;
    event.preventDefault();
    request(form);
  });

  document.addEventListener("click", (event) => {
    const trigger = event.target.closest("[hx-post], [hx-get]");
    if (!trigger || trigger.matches("form")) return;
    event.preventDefault();
    request(trigger);
  });

  window.addEventListener("beforeunload", () => {
    const taskId = activeTaskId();
    if (taskId) postLifecycle("/api/course/lifecycle", { task_id: taskId, action: "unload" });
  });

  window.CourseBot = { request };
  document.addEventListener("DOMContentLoaded", () => bindTriggers(document));
})();
