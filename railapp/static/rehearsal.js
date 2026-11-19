(() => {
  "use strict";

  const form = document.getElementById("rehearsal-form");
  const statusEl = document.getElementById("rehearsal-status");
  if (!form || !statusEl) return;

  const setStatus = (el, text, kind) => {
    el.textContent = text || "";
    el.className = "status" + (kind ? " " + kind : "");
  };

  async function errorText(response) {
    let payload = null;
    try {
      payload = await response.json();
    } catch (_) {
      /* ignore */
    }
    if (payload && payload.message) {
      let text = payload.message;
      const reasons = payload.details && payload.details.blocked_reasons;
      if (reasons && reasons.length) text += "\n" + reasons.join("\n");
      return text;
    }
    return `请求失败（HTTP ${response.status}）`;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const candidate = document.getElementById("candidate").value;
    const days = Array.from(form.querySelectorAll('input[name="day"]:checked')).map(
      (input) => input.value
    );
    if (!days.length) {
      setStatus(statusEl, "请至少选择一个已发布日期（最多 7 个）。", "bad");
      return;
    }
    setStatus(statusEl, "保存并逐日核验中…", "busy");
    try {
      const response = await fetch("/api/rehearsal", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ columns: candidate, days }),
      });
      if (!response.ok) {
        setStatus(statusEl, await errorText(response), "bad");
        return;
      }
      setStatus(statusEl, "核验完成，正在刷新…", "ok");
      window.location.reload();
    } catch (err) {
      setStatus(statusEl, "网络错误：" + err.message, "bad");
    }
  });

  const result = document.getElementById("rehearsal-result");
  if (!result) return;
  const actionStatus = document.getElementById("rehearsal-action-status");
  const enableButton = document.getElementById("enable-button");
  const reverifyAll = document.getElementById("reverify-all");

  async function call(url, label) {
    setStatus(actionStatus, label + "…", "busy");
    const response = await fetch(url, {
      method: "POST",
      headers: { Accept: "application/json" },
    });
    if (!response.ok) {
      setStatus(actionStatus, await errorText(response), "bad");
      return false;
    }
    setStatus(actionStatus, label + "完成，正在刷新…", "ok");
    window.location.reload();
    return true;
  }

  result.querySelectorAll(".reverify-day").forEach((button) => {
    button.addEventListener("click", () => {
      const day = button.dataset.day;
      const url =
        `/api/rehearsal/${encodeURIComponent(result.dataset.rehearsalId)}` +
        `/days/${encodeURIComponent(day)}/reverify`;
      button.disabled = true;
      call(url, `复验 ${day} `).then((ok) => {
        if (!ok) button.disabled = false;
      });
    });
  });

  if (reverifyAll) {
    reverifyAll.addEventListener("click", () => {
      reverifyAll.disabled = true;
      call(result.dataset.reverifyUrl, "全部重验").then((ok) => {
        if (!ok) reverifyAll.disabled = false;
      });
    });
  }

  if (enableButton) {
    enableButton.addEventListener("click", () => {
      if (!window.confirm("启用候选契约后，后续新发布将使用它；已发布文件不会改动。确定启用？")) {
        return;
      }
      enableButton.disabled = true;
      call(result.dataset.enableUrl, "启用候选契约").then((ok) => {
        if (!ok) enableButton.disabled = false;
      });
    });
  }
})();
